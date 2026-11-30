"""Normalize model replies and run a short sequence against one observation."""

from ..actions.action_protocol import require_decision_action


MAX_BATCH_ACTIONS = 3
BATCH_ACTIONS = {"gather", "assign_farm", "build", "train", "research_feudal", "research_castle", "research", "scout", "camera"}
OPENING_ACTIONS = BATCH_ACTIONS | {"auto_scout", "cancel_villager", "observe"}


def decision_actions(answer, *, allow_batch=False):
    """Split a decision into this turn's actions and proposals beyond its budget."""
    action = require_decision_action(answer)
    if action != "batch":
        if allow_batch and action not in OPENING_ACTIONS:
            raise ValueError(f"未知动作 {action!r}，请提交本轮支持的动作或 observe。")
        return (answer,), ()
    if not allow_batch:
        raise ValueError("当前模式不支持批次，请提交单条动作。")
    actions = answer.get("actions")
    if not isinstance(actions, list) or not actions:
        raise ValueError("actions 必须是包含至少一条动作的列表。")
    scheduled = actions[:MAX_BATCH_ACTIONS]
    for index, request in enumerate(scheduled):
        name = require_decision_action(request)
        if name not in BATCH_ACTIONS:
            raise ValueError(f"第 {index + 1} 条动作 {name} 不能放在批次中，请单独提交。")
        if name == "camera" and index != len(scheduled) - 1:
            raise ValueError("camera 必须是本轮执行的最后一条。请把需要新视野的动作留在待办。")
    return tuple(scheduled), tuple(actions[MAX_BATCH_ACTIONS:])


def action_id(turn, index):
    return f"{turn}.{index}"


def run_batch(actions, turn, execute, skipped):
    """Continue independent steps unless the executor requests a fresh observation or stops."""
    boundary = None
    for index, request in enumerate(actions, 1):
        ident = action_id(turn, index)
        if boundary is not None:
            skipped(request, ident, boundary)
        else:
            boundary = execute(request, ident)
