"""Normalize model replies and run a short sequence against one observation."""

from dataclasses import dataclass

from ..actions.action_feedback import action_outcome
from ..actions.action_protocol import action_id, require_decision_action
from ..actions.unit_orders import UNIT_ACTIONS


MAX_BATCH_ACTIONS = 3
BATCH_ACTIONS = {"gather", "assign_farm", "build", "continue_build", "train", "research_feudal", "research_castle", "research",
                 "scout", "camera", *UNIT_ACTIONS}
OPENING_ACTIONS = BATCH_ACTIONS | {"auto_scout", "cancel_villager", "observe"}


@dataclass(frozen=True)
class StepResult:
    status: str
    reason_code: str | None = None
    boundary: str | None = None


def decision_actions(answer, *, allow_batch=False):
    """Split a decision into this turn's actions and proposals beyond its budget."""
    action = require_decision_action(answer)
    if "queue" in answer:
        raise ValueError("queue:true 应写在批次中追加的采集动作上。")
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


def batch_dependencies(request, index, count):
    name = require_decision_action(request)
    if name not in BATCH_ACTIONS:
        raise ValueError(f"动作 {name} 不能放在批次中，请单独提交可用动作。")
    if name == "camera" and index != count:
        raise ValueError("camera 必须放在本轮排定动作的最后。请把需要新视野的动作留在待办。")
    dependencies = request.get("depends_on", [])
    if (not isinstance(dependencies, list)
            or any(type(step) is not int or not 1 <= step < index for step in dependencies)
            or len(set(dependencies)) != len(dependencies)):
        raise ValueError("depends_on 必须是本批前序动作的不重复序号列表，从 1 开始。")
    if "queue" in request and (name != "gather" or type(request["queue"]) is not bool):
        raise ValueError("只有 gather 可用布尔值 queue 来追加游戏内指令。")
    if request.get("queue") and len(dependencies) != 1:
        raise ValueError("追加采集须用 depends_on 指定本批前面的一项建造。")
    return dependencies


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
            dependencies = batch_dependencies(request, index, len(actions)) if is_batch else ()
        except ValueError as error:
            reason = "invalid_batch_action"
            skipped(request, ident, reason, validation_error=str(error))
            results[index] = StepResult("not_sent", reason)
            continue
        unmet = [dict(action_id=action_id(turn, step), status=results[step].status,
                      reason_code=results[step].reason_code)
                 for step in dependencies if results[step].status != "accepted"]
        if unmet:
            reason = "batch_dependency_unmet"
            skipped(request, ident, reason, dependencies=unmet)
            results[index] = StepResult("not_attempted", reason)
            continue
        outcome = execute(request, ident)
        results[index] = outcome
        boundary = outcome.boundary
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
