"""Rolling stock and observed transactions for the four AoE2 resources."""

from collections import Counter

from ..trials.build_evidence import complete
from ..bridge.xs_bridge import SOURCES, STOCK_BY_SOURCE
from ..trials.placement_feedback import tile


LEDGER_GAME_SECONDS = 180
DEBITS = {"train": (("food",), 2), "research_feudal": (("food",), 9),
          "research_castle": (("food", "gold"), 9), "build": (("wood",), 4)}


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


def observed_debit(command, pair, resource, code):
    if pair is None:
        return None
    before, after, drops = pair
    receipt = after.receipt
    if (not receipt or (receipt["sequence"], receipt["code"], receipt["target"])
            != (command["sequence"], code, command["target"]) or drops[resource]):
        return None
    paid = receipt.get(f"{resource}_before", 0) - stocks(after)[resource]
    if paid <= 0:
        return None
    if command["action"] == "build":
        kind = command["building"]
        old = before.records(kind)
        if not any(ident not in old and tile(row["position"]) == tile(command["point"])
                   for ident, row in after.records(kind).items()):
            return None
    return paid


def resource_ledger(snapshot, samples, commands, *, window_game_s=LEDGER_GAME_SECONDS):
    oldest = snapshot.game_s - window_game_s
    history = [sample for sample in samples if oldest <= sample.game_s < snapshot.game_s] + [snapshot]
    opening, current = stocks(history[0]), stocks(snapshot)
    incomes = {resource: Counter() for resource in SOURCES}
    costs = {resource: Counter() for resource in SOURCES}
    unconfirmed = {resource: Counter() for resource in SOURCES}
    known = {}
    pairs = {}
    farms_delivering = set()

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
            if resource not in left or resource not in right:
                continue
            gain = right[resource] - left[resource]
            matched_drop = sum(amount for _, _, amount in changes)
            if not 0 < matched_drop <= gain:
                continue
            for old, new, amount in changes:
                source = old["target"]
                kind = known.get(source) if source == new["target"] else None
                incomes[resource][kind if kind in SOURCES[resource] else "source_unknown"] += amount
                if resource == "food" and kind == "farm":
                    farms_delivering.add(source)

    for command in commands:
        action, second = command["action"], command["game_s"]
        if action not in DEBITS or not history[0].game_s < second <= snapshot.game_s:
            continue
        resources, code = DEBITS[action]
        category = f"build_{command['building']}" if action == "build" else action
        for resource in resources:
            paid = observed_debit(command, pairs.get(second), resource, code)
            if paid is None:
                unconfirmed[resource][category] += 1
            else:
                costs[resource][category] += paid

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
                    if row["target"] in complete_farms and row["order"] != 702}
    return dict(window_game_s=snapshot.game_s - history[0].game_s, resources=rows,
                farms_with_current_worker=len(worked_farms), farms_with_observed_delivery=len(farms_delivering))


def food_budget(snapshot, ledger, reserve):
    row = ledger["resources"]["food"]
    return dict(window_game_s=ledger["window_game_s"], observed_income=row["observed_income"],
                observed_spending=row["observed_spending"], net_change=row["net_change"],
                shortfall=max(0, reserve - snapshot.food))
