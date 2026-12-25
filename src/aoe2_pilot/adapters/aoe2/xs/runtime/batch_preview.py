"""Check a proposed batch against one observation and a local budget."""

from collections import Counter
from dataclasses import replace

from ..actions.action_feedback import ActionCheckError
from ..actions.action_preflight import check_action_snapshot, check_batch_conflicts
from ..actions.action_protocol import action_id
from ..actions.map_action_checks import assess_build_site
from ..actions.production_orders import is_training_group, production_request, training_item
from ..bridge.xs_bridge import FEUDAL_BUILDINGS
from ..observation.dispatch_review import rejected_assignment
from ..observation.resource_ledger import stocks
from ..observation.work_continuity import preview_work_assignment
from ..trials.placement_feedback import pending_duplicate
from .action_batch import (MAX_BATCH_ACTIONS, StepResult, decision_actions, is_farm_group, run_batch, run_farm_group,
                           run_training_group)
from .action_planning import require_army_mode, resolve_action


def additional_training(order, pending_units):
    if "queue_total" not in order:
        return order.get("count", 1) if order["action"] == "train" else 1
    pending = pending_units.get(training_item(order))
    return None if pending is None else max(0, order["queue_total"] - pending)


def estimated_cost(request, snapshot):
    if not isinstance(request, dict):
        return None
    try:
        order = production_request(request)
    except (ActionCheckError, KeyError):
        return None
    action = order["action"]
    quantity = additional_training(order, snapshot.queued_units)
    if quantity is None:
        return None
    building = order.get("building")
    if action == "build":
        return dict(wood=snapshot.building_cost(building)) if isinstance(building, str) and building in FEUDAL_BUILDINGS else None
    if action == "train":
        return dict(food=snapshot.training_food * quantity)
    if action == "research_feudal":
        return dict(food=snapshot.upgrade_food)
    if action == "research_castle":
        if snapshot.castle_food_cost is not None and snapshot.castle_gold_cost is not None:
            return dict(food=snapshot.castle_food_cost, gold=snapshot.castle_gold_cost)
        return None
    if action in ("train_military", "research"):
        key = order.get("unit" if action == "train_military" else "technology")
        if not isinstance(key, str):
            return None
        options = snapshot.military_options if action == "train_military" else snapshot.economic_techs
        cost = options.get(key, {}).get("cost")
        return {resource: value * quantity for resource, value in cost.items() if value > 0} if cost is not None else None
    return {}


def budget_shortfall(cost, balance):
    return {resource: amount - balance[resource] if balance.get(resource) is not None else None
            for resource, amount in (cost or {}).items()
            if balance.get(resource) is None or balance[resource] < amount}


def batch_preview(request, view, context, samples, commands, *, turn, site_reviews, castle=False, army=False,
                  task_mode=False, match_tasks=None, task_profile=None, task_panel=None, staffing_plan=None):
    """Share parsing and preflight with dispatch without a collector or a mailbox."""
    try:
        actions, overflow = decision_actions(dict(action="batch", actions=request.get("actions")), allow_batch=True)
    except ValueError as error:
        return dict(status="invalid_query", sent_actions=0, message=str(error))
    snapshot = view.snapshot
    stock = {resource: amount for resource, amount in stocks(snapshot).items() if amount is not None}
    balance = dict(stock)
    projected_queues = dict(snapshot.queued_units)
    projected_training = []
    simulated = []
    rows = {}
    proposed = Counter()
    projected_spending = Counter()
    unpriced = []
    extra_farms = MAX_BATCH_ACTIONS - len(actions)

    def add_row(proposal, ident, *, estimate=True, include_requested_cost=True):
        row = dict(action_id=ident, action=proposal.get("action") if isinstance(proposal, dict) else None)
        if estimate:
            cost = estimated_cost(proposal, replace(snapshot, queued_units=projected_queues))
            row["estimated_cost"] = cost
            row["shortfall_against_projected_stock"] = budget_shortfall(cost, balance)
            if include_requested_cost:
                if cost is not None:
                    proposed.update(cost)
                else:
                    unpriced.append(ident)
        rows[ident] = row
        return row

    def blocked_preview(row, proposal, error, decision=None):
        reason = getattr(error, "reason_code", "invalid_parameters")
        row.update(status="blocked", reason_code=reason, message=str(error))
        details = dict(getattr(error, "details", None) or {})
        if check := rejected_assignment(view, context.allocation, proposal, decision, staffing_plan, simulated,
                                        blocked_farm=details.get("farm")):
            details["staffing_check"] = check
        if details:
            row["details"] = details
        return StepResult("not_sent", reason)

    def plan_one(proposal, ident, *, farm_group_id=None, training_group_id=None):
        row = add_row(proposal, ident, include_requested_cost=training_group_id is None)
        conditional = None
        decision = None
        try:
            decision, name, placements, construction = resolve_action(
                proposal, view, context, samples, commands, simulated,
                map_actions=True, castle=castle, task_mode=task_mode)
            require_army_mode(name, task_mode=task_mode, army=army)
            if match_tasks is not None and (matches := match_tasks(decision)) is not None:
                row["matched_tasks"] = matches
            decision.update(action_id=ident, game_s=snapshot.game_s)
            if farm_group_id is not None:
                decision["farm_group_id"] = farm_group_id
            if training_group_id is not None:
                decision["training_group_id"] = training_group_id
            dependencies = tuple(action_id(turn, step) for step in proposal.get("depends_on", ()))
            predecessor = check_batch_conflicts(decision, simulated, depends_on=dependencies)
            if name == "build" and pending_duplicate(snapshot, samples, commands, decision) is not None:
                raise ActionCheckError("placement_pending", "这名村民在同一地点的建造仍待确认。")
            current = replace(snapshot, food=balance["food"], wood=balance["wood"], queued_units=projected_queues,
                              minerals={resource: balance[resource] for resource in snapshot.minerals if resource in balance})
            try:
                check_action_snapshot(decision, view, current, samples=samples, placements=placements,
                                      queue_predecessor=predecessor,
                                      commands=[*commands, *projected_training] if projected_training else commands,
                                      task_profile=task_profile, task_panel=task_panel)
            except ActionCheckError as error:
                if error.reason_code != "queue_construction_unconfirmed":
                    raise
                conditional = dict(reason_code=error.reason_code, after=predecessor["action_id"],
                                   message="实际追加前需看到关联的施工地基，再核对后续执行条件。")
            row["resolved"] = {key: decision[key] for key in (
                "action", "actors", "target", "building", "point", "site", "resource", "resource_id", "unit", "technology",
                "queue", "queue_after_targets", "queue_total",
            ) if key in decision and decision[key] not in (None, [])}
            if row["shortfall_against_projected_stock"]:
                raise ActionCheckError("projected_budget_shortfall", "扣除本批前项预计支出后，当前库存无法覆盖此项。")
            if name == "build":
                review, _, blocked = assess_build_site(
                    decision, proposal, snapshot, view.capture_size, placements, construction, site_reviews,
                    resource_report=context.allocation["resource_report"])
                if review is not None:
                    row["site_review"] = dict(checks=review["checks"], requires_review=blocked)
                if blocked:
                    raise ActionCheckError("site_review_required", "当前选址需要复核。")
        except ValueError as error:
            return blocked_preview(row, proposal, error, decision)
        for resource, amount in (row["estimated_cost"] or {}).items():
            balance[resource] -= amount
            projected_spending[resource] += amount
        row["status"] = "requires_live_check" if conditional else "ready_to_attempt"
        if conditional:
            row["live_check"] = conditional
        if name == "camera":
            row["requires_new_view_after"] = True
        if name == "train":
            row["workforce_change"] = dict(pending_villagers_added=additional_training(decision, projected_queues))
            if snapshot.backend == "xs":
                projected_training.append(dict(decision, code=2, player_villagers_created_at_receipt=snapshot.created))
        elif change := preview_work_assignment(decision, snapshot, view.worker_jobs, prior=simulated):
            row["workforce_change"] = change
        if snapshot.backend == "aoe2control" and name in ("train", "train_military"):
            projected_queues[training_item(decision)] = decision.get("queue_total", 1)
        simulated.append(decision)
        # The batch scheduler needs a projected success when evaluating downstream dependencies.
        return StepResult("accepted")

    def plan_group(proposal, ident, *, ignored_dependencies=()):
        nonlocal extra_farms
        if snapshot.backend == "xs" and is_training_group(proposal):
            row = add_row(proposal, ident)
            if ignored_dependencies:
                row["ignored_dependencies"] = ignored_dependencies
            try:
                outcome, children = run_training_group(
                    proposal, ident, lambda child, key: plan_one(child, key, training_group_id=ident))
            except ActionCheckError as error:
                row.update(status="blocked", reason_code=error.reason_code, message=str(error))
                return StepResult("not_sent", error.reason_code)
            row["children"] = [rows.pop(child["action_id"], child) for child in children]
            ready = sum(child["status"] == "accepted" for child in children)
            row.update(status={"accepted": "ready_to_attempt", "partial": "partial_preview"}.get(outcome.status, "blocked"),
                       reason_code=outcome.reason_code, workforce_change=dict(pending_villagers_added=ready))
            return outcome
        if not is_farm_group(proposal):
            outcome = plan_one(proposal, ident)
            if ignored_dependencies:
                rows[ident]["ignored_dependencies"] = ignored_dependencies
            return outcome
        row = add_row(proposal, ident, estimate=False)
        if ignored_dependencies:
            row["ignored_dependencies"] = ignored_dependencies
        limit = 1 + extra_farms
        try:
            outcome, children = run_farm_group(proposal, ident, limit,
                                              lambda child, key: plan_one(child, key, farm_group_id=ident))
        except ActionCheckError as error:
            return blocked_preview(row, proposal, error)
        extra_farms -= min(limit, len(children)) - 1
        group = []
        for child in children:
            key = child["action_id"]
            group.append(dict(rows.pop(key, dict(action_id=key, status="outside_budget",
                                                 reason_code=child["reason_code"])), actor=child["actor"]))
            if "farm" in child:
                group[-1]["farm"] = child["farm"]
        if proposal["action"] == "assign_farms":
            changes = [child["workforce_change"]["resource_worker_delta_if_applied"]
                       for child in group if child["status"] == "ready_to_attempt"]
            delta = Counter()
            for change in changes:
                if change is not None:
                    delta.update(change)
            row["workforce_change"] = dict(resource_worker_delta_if_applied=None if None in changes else dict(delta))
        ready = all(child["status"] == "ready_to_attempt" for child in group)
        row.update(status="ready_to_attempt" if ready else "partial_preview" if outcome.status == "partial"
                   else "requires_live_check" if outcome.status == "accepted" else "blocked", children=group)
        return outcome

    def skipped(proposal, ident, reason, *, dependencies=(), validation_error=None):
        row = add_row(proposal, ident, estimate=reason != "camera_requires_new_view")
        if dependencies:
            row.update(status="dependency_unmet", prerequisite_actions=[item["action_id"] for item in dependencies])
        elif reason == "camera_requires_new_view":
            row["status"] = "not_attempted"
            validation_error = "换镜头后的动作需要新画面，请在下一轮根据观察重新提交。"
        else:
            row["status"] = "blocked"
        row.update(reason_code=reason, message=validation_error)

    run_batch(actions, turn, plan_group, skipped)
    for index, proposal in enumerate(overflow, len(actions) + 1):
        add_row(proposal, action_id(turn, index), estimate=False).update(
            status="outside_budget", reason_code="batch_budget_exceeded")
    return dict(status="previewed", sent_actions=0, observed_game_s=snapshot.game_s,
                budget=dict(current_stock=stock, estimated_requested_cost=dict(proposed),
                            requested_cost_shortfall=budget_shortfall(proposed, stock),
                            unknown_cost_steps=unpriced, estimated_cost_of_feasible_steps=dict(projected_spending),
                            projected_remaining=balance), actions=list(rows.values()))
