"""Normalize model replies and run a short sequence against one observation."""

from dataclasses import dataclass
import re

from ..actions.action_feedback import ActionCheckError, action_outcome
from ..actions.action_protocol import action_id, appends_to_current_gather, require_decision_action
from ..actions.production_orders import production_request
from ..actions.unit_orders import UNIT_ACTIONS


MAX_BATCH_ACTIONS = 3
BATCH_ACTIONS = {"gather", "assign_farm", "assign_farms", "build", "continue_build", "train", "research_feudal", "research_castle", "research",
                 "move", "scout", "camera", "set_rally", "production", *UNIT_ACTIONS}
OPENING_ACTIONS = BATCH_ACTIONS | {"auto_scout", "cancel_villager", "observe"}


@dataclass(frozen=True)
class StepResult:
    status: str
    reason_code: str | None = None
    boundary: str | None = None


def run_training_group(request, group_id, execute):
    """Send the next training order only after the preceding receipt is accepted."""
    production_request(request)
    child = dict(request, count=1)
    rows = []
    first_failure = None
    for index in range(1, request["count"] + 1):
        ident = f"{group_id}.{index}"
        if first_failure is None:
            outcome = execute(child, ident)
            if outcome.status != "accepted":
                first_failure = outcome
        else:
            outcome = StepResult("not_attempted", first_failure.boundary or first_failure.reason_code)
        rows.append(dict(action_id=ident, status=outcome.status, reason_code=outcome.reason_code))

    if first_failure is None:
        return StepResult("accepted", "training_group_accepted"), rows
    status = first_failure.status
    if status != "unknown" and rows[0]["status"] == "accepted":
        status = "partial"
    return StepResult(status, first_failure.reason_code, first_failure.boundary), rows


def is_farm_group(request):
    actors = request.get("actors")
    return request["action"] == "assign_farms" or (
        request["action"] == "build" and request.get("building") == "farm"
        and isinstance(actors, list) and len(actors) > 1)


def farm_group_steps(request):
    """Validate the whole pairing before any dispatch. Live eligibility is checked per child."""
    actors = request.get("actors")
    if (not isinstance(actors, list) or not actors or any(type(actor) is not int for actor in actors)
            or len(set(actors)) != len(actors)):
        raise ActionCheckError("invalid_farm_group_workers", "请在 actors 为每块田指定不同的村民数字 ID。")
    if request.get("queue"):
        raise ActionCheckError("invalid_worker_queue", "批量农田动作每人独立下令。追加时请逐人提交。")
    if request["action"] == "build":
        if request.get("site") is None or request.get("point") is not None or request.get("resource_id") is not None:
            raise ActionCheckError("farm_group_needs_dropoff", "连续开田请用 site 指定同一个交粮点。手选田位可逐条提交。")
        return [dict(request, actors=[actor]) for actor in actors]

    farms = request.get("farms")
    if (not isinstance(farms, list) or len(farms) != len(actors)
            or any(key in request for key in ("actor", "target", "site", "point", "building", "resource_id"))
            or request.get("resource") not in (None, "food", "farm") or type(request.get("reassign", False)) is not bool):
        raise ActionCheckError("invalid_farm_pairs", "assign_farms 用等长的 actors 和 farms 按位置配对，改派在岗村民填 reassign:true。")
    tags = []
    for value in farms:
        if type(value) is int and value >= 0:
            value = f"P{value}"
        if not isinstance(value, str) or not re.fullmatch(r"P(0|[1-9][0-9]{0,10})", value):
            raise ActionCheckError("invalid_farm_pairs", "farms 请逐项使用本轮空田 P 编号或对应数字 ID。")
        tags.append(value)
    if len(set(tags)) != len(tags):
        raise ActionCheckError("duplicate_farm", "同一块田只能配给一人，请在 farms 指定不同的空田。")
    options = {k: v for k, v in request.items() if k != "farms"}
    return [dict(options, action="gather", actors=[actor], target=tag, resource="farm")
            for actor, tag in zip(actors, tags)]


def run_farm_group(request, group_id, limit, execute):
    """Apply the same per-worker checks, command budget and stop boundaries to both farm tools."""
    steps = farm_group_steps(request)

    results = []
    boundary = None
    for index, child in enumerate(steps, 1):
        ident = f"{group_id}.{index}"
        if boundary:
            outcome = StepResult("not_attempted", boundary)
        elif index > limit:
            outcome = StepResult("not_sent", "batch_budget_exceeded")
        else:
            outcome = execute(child, ident)
            boundary = outcome.boundary
        row = dict(action_id=ident, actor=child["actors"][0], status=outcome.status, reason_code=outcome.reason_code)
        if child["action"] == "gather":
            row["farm"] = child["target"]
        results.append(row)

    statuses = {row["status"] for row in results}
    if "unknown" in statuses:
        status = "unknown"
    elif statuses == {"accepted"}:
        status = "accepted"
    elif "accepted" in statuses:
        status = "partial"
    elif "rejected" in statuses:
        status = "rejected"
    else:
        status = "not_sent"
    group = "farm_assignment" if request["action"] == "assign_farms" else "farm_group"
    return StepResult(status, f"{group}_{status}", boundary), results


def decision_actions(answer, *, allow_batch=False):
    """Split a decision into this turn's actions and proposals beyond its budget."""
    action = require_decision_action(answer)
    if "queue" in answer and not (allow_batch and appends_to_current_gather(answer)):
        raise ValueError("queue:true 可单独给正在采集的村民追加 gather，或在批次中接在前序村民动作后。")
    if action != "batch":
        if "depends_on" in answer:
            raise ValueError("depends_on 只能用于批次内的动作。")
        if allow_batch and action not in OPENING_ACTIONS:
            raise ValueError(f"未知动作 {action!r}，请提交本轮支持的动作或 observe。")
        return (answer,), ()
    if not allow_batch:
        raise ValueError("当前模式不支持批次，请提交单条动作。")
    if "depends_on" in answer:
        raise ValueError("depends_on 应写在批次内对应的动作上。")
    actions = answer.get("actions")
    if not isinstance(actions, list) or not actions:
        raise ValueError("actions 必须是包含至少一条动作的列表。")
    return tuple(actions[:MAX_BATCH_ACTIONS]), tuple(actions[MAX_BATCH_ACTIONS:])


def batch_dependencies(request, index):
    name = require_decision_action(request)
    if name not in BATCH_ACTIONS:
        raise ValueError(f"动作 {name} 不能放在批次中，请单独提交可用动作。")
    if name == "production" and request.get("operation") == "cancel":
        raise ValueError("取消生产队列会操作游戏面板，请单独提交。")
    dependencies = request.get("depends_on", [])
    if (not isinstance(dependencies, list)
            or any(type(step) is not int or not 1 <= step < index for step in dependencies)
            or len(set(dependencies)) != len(dependencies)):
        raise ValueError("depends_on 必须是本批前序动作的不重复序号列表，从 1 开始。")
    if "queue" in request and (name not in ("move", "worker_move", "gather", "build") or type(request["queue"]) is not bool):
        raise ValueError("村民移动、采集和建造可用布尔值 queue 来追加游戏内指令。")
    if request.get("queue") and len(dependencies) != 1 and not appends_to_current_gather(request):
        raise ValueError("追加动作须用 depends_on 指定本批同一村民的前一项安排。")
    return dependencies


def require_same_shift_worker(request, previous, step):
    actors = request.get("actors")
    if not isinstance(previous, dict) or not isinstance(actors, list) or len(actors) != 1 or type(actors[0]) is not int:
        return
    previous_actors = [previous.get("actor")] if previous.get("action") == "assign_farm" else previous.get("actors")
    if (isinstance(previous_actors, list) and all(type(actor) is int for actor in previous_actors)
            and actors[0] not in previous_actors):
        raise ValueError(
            f"Shift 只能追加给同一名村民。第 {step} 项没有指定村民 {actors[0]}。"
            "如果这项可以独立执行，请省略 queue 和 depends_on 后提交。"
            "如果要等前项完成，请写入待办，观察到结果后再下令。"
        )


def independent_construction(first, second):
    """Immediate housing and farming by separate workers can be checked independently."""
    if not isinstance(first, dict) or (first.get("building"), second.get("building")) not in (
            ("house", "farm"), ("farm", "house")):
        return False
    for request in (first, second):
        actors = request.get("actors")
        if (request.get("action") != "build" or request.get("queue", False) is not False or not isinstance(actors, list)
                or not actors or any(type(actor) is not int for actor in actors)):
            return False
    return set(first["actors"]).isdisjoint(second["actors"])


def run_batch(actions, turn, execute, skipped, *, is_batch=True):
    """Validate and run each step in order, preserving its original position."""
    boundary = None
    results = {}
    for index, request in enumerate(actions, 1):
        ident = action_id(turn, index)
        if boundary is not None:
            skipped(request, ident, boundary)
            results[index] = StepResult("not_attempted", boundary)
            continue
        try:
            dependencies = batch_dependencies(request, index) if is_batch else ()
            if dependencies and request.get("queue") is True:
                step = dependencies[0]
                require_same_shift_worker(request, actions[step - 1], step)
        except ValueError as error:
            reason = "invalid_batch_action"
            skipped(request, ident, reason, validation_error=str(error))
            results[index] = StepResult("not_sent", reason)
            continue
        unmet = []
        ignored = []
        for step in dependencies:
            prerequisite = results[step]
            if prerequisite.status == "accepted":
                continue
            details = dict(action_id=action_id(turn, step), status=prerequisite.status,
                           reason_code=prerequisite.reason_code)
            if prerequisite.status in ("not_sent", "rejected") and independent_construction(actions[step - 1], request):
                ignored.append(details)
            else:
                unmet.append(details)
        if unmet:
            reason = "batch_dependency_unmet"
            skipped(request, ident, reason, dependencies=unmet)
            results[index] = StepResult("not_attempted", reason)
            continue
        outcome = execute(request, ident, ignored_dependencies=ignored) if ignored else execute(request, ident)
        results[index] = outcome
        boundary = outcome.boundary or ("camera_requires_new_view" if request["action"] == "camera" else None)
    return results


def linked_step_outcomes(updates, turn, results=None, *, overflow=0, feedback=()):
    """Give linked steps a result even when the reply or batch budget kept them from running."""
    outcomes = {}
    recorded = {row.get("action_id"): row for row in feedback}
    for update in updates:
        step = update.get("action_step")
        if step is None:
            continue
        ident = action_id(turn, step)
        if ident in recorded:
            outcomes[ident] = action_outcome(recorded[ident])
            continue
        if results is None:
            outcome = StepResult("not_sent", "invalid_decision")
        elif step in results:
            outcome = results[step]
        elif step <= len(results) + overflow:
            outcome = StepResult("not_sent", "batch_budget_exceeded")
        else:
            outcome = StepResult("not_sent", "action_step_missing")
        delivery = outcome.status if outcome.status in ("not_sent", "not_attempted", "not_applicable", "unknown") else "sent"
        receipt = {"not_sent": "not_applicable", "not_attempted": "not_applicable", "partial": "accepted"}.get(
            outcome.status, outcome.status)
        outcomes[ident] = action_outcome(dict(status=outcome.status, delivery=delivery, receipt_status=receipt,
                                              reason_code=outcome.reason_code))
    return outcomes
