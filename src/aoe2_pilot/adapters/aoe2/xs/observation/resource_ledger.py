"""Rolling stock and observed transactions for the four AoE2 resources."""

from collections import Counter

from ..trials.build_evidence import complete
from ..bridge.xs_bridge import SOURCES, STOCK_BY_SOURCE, constructing
from ..trials.placement_feedback import tile
from .receipt_evidence import RECEIPT_EFFECT_GAME_S, effect_window, observed_training_additions, receipt_indices


LEDGER_GAME_SECONDS = 180
DEBITS = {"train": (("food",), 2), "train_military": (tuple(SOURCES), 2), "research_feudal": (("food",), 9),
          "research_castle": (("food", "gold"), 9), "research": (tuple(SOURCES), 9),
          "build": (("wood",), 4)}


def stocks(snapshot):
    return dict(food=snapshot.food, wood=snapshot.wood, **snapshot.minerals)


def carried_drops(before, after, resource):
    changes = []
    for ident, old in before.records("worker").items():
        new = after.entities.get(ident)
        if new and new["kind"] == "worker" and resource in old and resource in new:
            delta = old[resource] - new[resource]
            if delta > 0:
                changes.append((old, new, delta))
    return changes


def confirmed_income_amount(opening, current, resource, changes):
    if resource not in opening or resource not in current:
        return 0
    observed_drop = sum(amount for _, _, amount in changes)
    return observed_drop if 0 < observed_drop <= current[resource] - opening[resource] else 0


def observed_debit(command, pair, resource, code, expected=None):
    if pair is None:
        return None
    before, after, drops = pair
    receipt = after.receipt
    if (not receipt or (receipt["sequence"], receipt["code"], receipt["target"])
            != (command["sequence"], code, command["target"]) or drops[resource]):
        return None
    prior, current = receipt.get(f"{resource}_before"), stocks(after).get(resource)
    if prior is None or current is None:
        return None
    paid = prior - current
    if paid <= 0 or (expected is not None and paid != expected):
        return None
    if command["action"] == "build":
        kind = command["building"]
        old = before.records(kind)
        if not any(ident not in old and tile(row["position"]) == tile(command["point"])
                   for ident, row in after.records(kind).items()):
            return None
    return paid


def control_costs(order, snapshot):
    action = order["action"]
    if action == "train":
        return {"food": snapshot.training_food}
    if action == "build":
        return {"wood": snapshot.building_cost(order["building"])}
    if action == "research_feudal":
        return {"food": snapshot.upgrade_food}
    if action == "research_castle":
        return dict(food=snapshot.castle_food_cost, gold=snapshot.castle_gold_cost)
    if action == "research":
        return order.get("research_cost") or snapshot.economic_techs.get(order["technology"], {}).get("cost")
    return order.get("training_cost") or snapshot.military_options.get(order["unit"], {}).get("cost")


def order_effect_quantity(order, before, after, receipt):
    action = order["action"]
    if action in ("train", "train_military"):
        return observed_training_additions(order, before, after, receipt)
    if action == "build":
        kind = order["building"]
        old = before.records(kind)
        return next((1 for ident, row in after.records(kind).items()
                     if ident not in old and tile(row["position"]) == tile(order["point"])), None)
    if action == "research":
        tech = after.economic_techs.get(order["technology"], {})
        return 1 if tech.get("state") in (2, 3, 4) else None
    age = "feudal" if action == "research_feudal" else "castle"
    return 1 if getattr(after, f"{age}_state") in (2, 3, 4) else None


def control_debit(order, window, receipt_sample, resource, expected):
    if receipt_sample is None:
        return None, None, None, "receipt_missing"
    if not window:
        return None, None, None, "effect_window_unobserved"
    receipt = receipt_sample.receipt
    before = window[0]
    observed_receipt = before is receipt_sample
    opening = stocks(before).get(resource) if observed_receipt else receipt.get(f"{resource}_before")
    if opening is None or expected is None:
        return None, None, None, "cost_or_stock_unknown"
    reason = "effect_unconfirmed"
    paid, debit_sample = None, None
    for earlier, after in zip(window, window[1:]):
        if carried_drops(earlier, after, resource):
            return None, None, None, "possible_delivery"
        current = stocks(after).get(resource)
        observed_debit_amount = opening - current if current is not None else None
        if observed_debit_amount != paid:
            # Game state can confirm the order after the stock has already decreased.
            paid, debit_sample = observed_debit_amount, after
        observed_receipt |= after is receipt_sample
        if not observed_receipt:
            continue
        quantity = order_effect_quantity(order, before, after, receipt)
        if quantity is None:
            continue
        if expected > 0 and paid == expected * quantity:
            return paid, debit_sample, after.game_s, None
        reason = "debit_unconfirmed"
    return None, None, None, reason


def spending_orders(commands, latest_s, *, after_s=None):
    orders = {}
    for command in commands:
        if command["action"] not in DEBITS:
            continue
        second = command["game_s"]
        if second <= latest_s and (after_s is None or second > after_s):
            orders.setdefault(command.get("sequence", id(command)), command)
    return sorted(orders.values(), key=lambda command: (command["game_s"], command.get("sequence", -1)))


def control_spending(history, orders, opening_sample):
    """Match earlier receipts as needed, then report debits inside the stock interval."""
    opening_s = opening_sample.game_s
    indices = receipt_indices(history)
    next_order, transactions = {}, []
    needed_since = dict.fromkeys(SOURCES, opening_s)
    for order in reversed(orders):
        resources, code = DEBITS[order["action"]]
        index = indices.get((order.get("sequence"), code, order["target"]))
        receipt_sample = history[index] if index is not None else None
        expected = control_costs(order, receipt_sample or history[-1]) or {}
        second = order["game_s"]
        latest_effect = (receipt_sample.game_s if receipt_sample is not None else second) + RECEIPT_EFFECT_GAME_S
        for resource in resources:
            amount = expected.get(resource, 0 if expected else None)
            if amount is not None and amount <= 0:
                continue
            stop = next_order.get(resource)
            next_order[resource] = second
            if latest_effect < needed_since[resource]:
                continue
            # An unresolved predecessor can still overlap a relevant order.
            needed_since[resource] = min(needed_since[resource], second)
            transactions.append((order, resource, amount, index, stop))
    unsettled = {}
    for order, resource, amount, index, stop in reversed(transactions):
        second = order["game_s"]
        category = f"build_{order['building']}" if order["action"] == "build" else order["action"]
        receipt_sample = history[index] if index is not None else None
        receipt_s = receipt_sample.game_s if receipt_sample else None
        if unsettled.get(resource, -1) >= second:
            paid, debit_sample, effect_s, reason = None, None, None, "overlapping_orders"
        else:
            window = effect_window(history, index, order, stop_before_s=stop) if index is not None else ()
            paid, debit_sample, effect_s, reason = control_debit(order, window, receipt_sample, resource, amount)
            if paid is None and index is not None:
                followup = effect_window(history, index, order, stop_before_s=stop, from_receipt=True)
                if len(followup) > 1:
                    paid, debit_sample, effect_s, reason = control_debit(order, followup, receipt_sample, resource, amount)
        if paid is None:
            unsettled[resource] = (receipt_s if receipt_s is not None else second) + RECEIPT_EFFECT_GAME_S
            if second <= opening_s:
                continue
        elif debit_sample.game_s < opening_s or debit_sample is opening_sample:
            continue
        yield dict(sequence=order.get("sequence"), action=category, resource=resource, amount=paid,
                   command_game_s=second, receipt_observed_game_s=receipt_s,
                   debit_game_s=debit_sample.game_s if debit_sample is not None else None,
                   effect_game_s=effect_s, reason=reason)


def resource_ledger(snapshot, samples, commands, *, window_game_s=LEDGER_GAME_SECONDS,
                    include_order_evidence=False, include_income_evidence=False):
    oldest = snapshot.game_s - window_game_s
    evidence_history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    history = [sample for sample in evidence_history if sample.game_s >= oldest]
    opening, current = stocks(history[0]), stocks(snapshot)
    incomes = {resource: Counter() for resource in SOURCES}
    costs = {resource: Counter() for resource in SOURCES}
    unconfirmed = {resource: Counter() for resource in SOURCES}
    known = {}
    pairs = {}
    farms_delivering = set()
    income_evidence = []

    for before, after in zip(history, history[1:]):
        for view in (before, after):
            known.update((row["id"], row["kind"]) for row in view.entities.values()
                         if row["kind"] in STOCK_BY_SOURCE)
        if not 0 < after.game_s - before.game_s <= 2:
            continue
        deposits = {resource: carried_drops(before, after, resource) for resource in SOURCES}
        pairs[after.game_s] = (before, after, deposits)
        left, right = stocks(before), stocks(after)
        for resource, changes in deposits.items():
            if not confirmed_income_amount(left, right, resource, changes):
                continue
            for old, new, amount in changes:
                source = old["target"]
                kind = known.get(source) if source == new["target"] else None
                source_kind = kind if kind in SOURCES[resource] else "source_unknown"
                incomes[resource][source_kind] += amount
                if include_income_evidence:
                    income_evidence.append(dict(game_s=after.game_s, resource=resource, source=source_kind,
                                                worker_id=old["id"], amount=amount))
                if resource == "food" and kind == "farm":
                    farms_delivering.add(source)

    order_evidence = []
    if snapshot.backend == "aoe2control":
        orders = spending_orders(commands, snapshot.game_s)
        for proof in control_spending(evidence_history, orders, history[0]):
            resource, category, paid = proof["resource"], proof["action"], proof["amount"]
            if paid is None:
                unconfirmed[resource][category] += 1
            else:
                costs[resource][category] += paid
            if include_order_evidence:
                order_evidence.append(proof)
        orders = ()
    else:
        orders = spending_orders(commands, snapshot.game_s, after_s=history[0].game_s)
    for command in orders:
        action, second = command["action"], command["game_s"]
        resources, code = DEBITS[action]
        category = f"build_{command['building']}" if action == "build" else action
        pair = pairs.get(second)
        units = 1
        if action == "train_military":
            receipt_observation = pair[1] if pair is not None else snapshot
            expected = command.get("training_cost", receipt_observation.military_options.get(command["unit"], {}).get("cost", {}))
            if "queue_total" in command:
                queue = (receipt_observation.receipt or {}).get("training_queue", {})
                left, right = queue.get("pending_before"), queue.get("pending_after")
                units = right - left if left is not None and right is not None else 0
                if units > command["queue_total"]:
                    units = 0
        else:
            expected = command.get("research_cost", {}) if action == "research" else None
        for resource in resources:
            amount = expected.get(resource, 0) if expected is not None else None
            if amount is not None and amount <= 0:
                continue
            total = amount * units if amount is not None else None
            paid = observed_debit(command, pair, resource, code, total) if units > 0 else None
            if paid is None:
                unconfirmed[resource][category] += 1
            else:
                costs[resource][category] += paid
            if include_order_evidence:
                order_evidence.append(dict(sequence=command.get("sequence"), action=category, resource=resource,
                                           amount=paid, command_game_s=second, debit_game_s=second if paid else None,
                                           effect_game_s=second if paid else None,
                                           reason="debit_unconfirmed" if paid is None else None))

    rows = {}
    for resource in SOURCES:
        start, balance = opening.get(resource), current.get(resource)
        incoming, outgoing = sum(incomes[resource].values()), sum(costs[resource].values())
        net = balance - start if balance is not None and start is not None else None
        rows[resource] = dict(opening_stock=start, current_stock=balance, net_change=net,
                              observed_income=incoming, observed_spending=outgoing,
                              income_by_source=dict(incomes[resource]), spending_by_action=dict(costs[resource]),
                              orders_without_confirmed_cost=dict(unconfirmed[resource]),
                              unattributed_net_change=None if net is None else net - incoming + outgoing)
    complete_farms = {ident for ident, row in snapshot.records("farm").items() if complete(row)}
    worked_farms = {row["target"] for row in snapshot.records("worker").values()
                    if row["target"] in complete_farms and not constructing(row)}
    return dict(window_game_s=snapshot.game_s - history[0].game_s, resources=rows,
                farms_with_current_worker=len(worked_farms), farms_with_observed_delivery=len(farms_delivering),
                **({"order_evidence": order_evidence} if include_order_evidence else {}),
                **({"income_evidence": income_evidence} if include_income_evidence else {}))


def food_budget(snapshot, ledger, reserve):
    row = ledger["resources"]["food"]
    return dict(window_game_s=ledger["window_game_s"], observed_income=row["observed_income"],
                observed_spending=row["observed_spending"], net_change=row["net_change"],
                shortfall=max(0, reserve - snapshot.food))


def planned_building_budget(snapshot, items):
    buildings = [kind for item in items for kind in item.get("planned_buildings", ())]
    if not buildings:
        return None
    total = sum(snapshot.building_cost(kind) for kind in buildings)
    return dict(wood_stock=snapshot.wood, total_wood=total, additional_wood=max(0, total - snapshot.wood))


def resource_comparison(ledger, allocation, planned_costs, *, stockpile_targets=None):
    """Put workforce and spending on the same scale without predicting future demand."""
    rows = {}
    for resource, balance in allocation["resources"].items():
        observed = ledger["resources"][resource]
        stock = balance["stock"]
        spent = observed["observed_spending"]
        work = dict(workers=balance["workers"], carried_unbanked=balance.get("carried_unbanked"),
                    source_status={state: len(ids) for state, ids in balance.get("worker_source_status", {}).items()})
        areas = allocation.get("work_areas", {}).get(resource, ())
        delivery = max((area["last_confirmed_delivery"] for area in areas if area.get("last_confirmed_delivery")),
                       key=lambda item: item["game_s"], default=None)
        if delivery is not None:
            work["last_confirmed_delivery"] = delivery
        row = dict(stock=stock, existing_work=work,
                   available_target_count=len(set(balance["current_targets"])
                                              - set(balance.get("recently_rejected_targets", ()))),
                   confirmed_income=observed["observed_income"], confirmed_spending=spent)
        if stock is not None and spent > 0:
            row["stock_as_multiple_of_confirmed_spending"] = round(stock / spent, 1)
        if observed["orders_without_confirmed_cost"]:
            row["orders_without_confirmed_cost"] = observed["orders_without_confirmed_cost"]
        if resource in planned_costs:
            row["known_plan_cost"] = planned_costs[resource]
            if stock is not None:
                row["known_plan_shortfall"] = max(0, planned_costs[resource] - stock)
        if stockpile_targets and resource in stockpile_targets:
            row["stockpile_target"] = stockpile_targets[resource]
            if stock is not None:
                row["stockpile_shortfall"] = max(0, stockpile_targets[resource] - stock)
        rows[resource] = row
    return dict(window_game_s=ledger["window_game_s"], resources=rows)
