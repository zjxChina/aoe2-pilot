"""Record an action decision and the evidence for its delivery and result."""

from ..bridge.xs_bridge import ACCEPTED_CODES

TRACKED_ACTIONS = ("train", "cancel_villager", "gather", "assign_farm", "assign_farms", "build", "continue_build",
                   "research_feudal", "research_castle", "research", "camera",
                   "train_military", "move", "worker_move", "stop", "bring_livestock", "rally_army", "set_rally", "production")
ACTION_PARAMETERS = ("actors", "actor", "farms", "resource", "resource_id", "building", "point", "site", "direction",
                     "reassign", "training_intent", "additional_market_purpose", "unbound_purpose",
                     "technology", "research_cost", "depends_on", "queue", "queue_after", "queue_after_targets", "queue_foundation_id",
                     "unit", "training_cost", "rally_target", "production_kind", "operation", "item", "production_order",
                     "queue_total", "count")


class ActionCheckError(ValueError):
    def __init__(self, reason_code, message, *, stage=None, details=None):
        super().__init__(message)
        self.reason_code = reason_code
        self.stage = stage
        self.details = details


def unsent_actors(record):
    dispatch = record.get("dispatch") or {}
    return record.get("remaining_actors") or dispatch.get("unsent_actors") or dispatch.get("remaining_actors") or ()


def action_outcome(record):
    """Interpret delivery, receipt, and partial dispatch identically in all views of an action."""
    delivery = record.get("delivery", "sent")
    code = record.get("code")
    receipt = record.get("receipt_status", "accepted" if code is None or code in ACCEPTED_CODES else "rejected")
    status = delivery if delivery in ("not_sent", "not_attempted") else receipt
    reason = record.get("reason_code")
    if status == "accepted" and unsent_actors(record):
        status, reason = "partial", "gather_partial"
    elif status == "accepted" and record.get("status") == "partial":
        status = "partial"
    return dict(status=status, delivery=delivery, receipt_status=receipt, reason_code=reason)


def action_feedback_entry(turn, frame_id, observed, request, facts_for_action, *, current, stage,
                          reason_code, message, decision=None, delivery="not_sent", receipt_status="not_applicable",
                          receipt_code=None, receipt_game_s=None, sequence=None, awaiting_evidence=None,
                          observed_effect=None, details=None, action_id=None, status=None, ignored_dependencies=()):
    resolved = decision or {}
    result = dict(turn=turn, frame=frame_id, observation_game_s=observed.game_s if observed is not None else None,
                  view_request=observed.view_request if observed is not None else None,
                  game_s=current.game_s, action=resolved.get("action", request["action"]), requested_target=request.get("target"),
                  target=resolved.get("target"), stage=stage, reason_code=reason_code, message=message,
                  delivery=delivery, receipt_status=receipt_status, facts=facts_for_action(resolved or request, current))
    if result["action"] != request["action"]:
        result["requested_action"] = request["action"]
    for name, source in (("requested_parameters", request), ("applied_parameters", resolved)):
        parameters = {key: source[key] for key in ACTION_PARAMETERS if key in source}
        if parameters:
            result[name] = parameters
    if "dispatch" in resolved:
        result["dispatch"] = resolved["dispatch"]
    if sequence is not None:
        result.update(sequence=sequence, receipt_code=receipt_code, receipt_game_s=receipt_game_s)
    if awaiting_evidence is not None:
        result["awaiting_evidence"] = awaiting_evidence
    if observed_effect is not None:
        result["observed_effect"] = observed_effect
    if action_id is not None:
        result["action_id"] = action_id
    if ignored_dependencies:
        details = {**(details or {}), "ignored_dependencies": ignored_dependencies}
    if details is not None:
        result["details"] = details
    if status is not None:
        result["status"] = status
    return result


def record_action_feedback(recent, log, turn, frame_id, observed, request, facts_for_action, **outcome):
    from ..trials.records import append

    result = action_feedback_entry(turn, frame_id, observed, request, facts_for_action, **outcome)
    append(log, dict(event="action_feedback", **result))
    recent.append(result)
    return result
