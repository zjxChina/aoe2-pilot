"""Record an action decision and the evidence for its delivery and result."""

TRACKED_ACTIONS = ("train", "cancel_villager", "gather", "assign_farm", "build", "continue_build",
                   "research_feudal", "research_castle", "research", "camera",
                   "train_military", "bring_livestock", "rally_army")
ACTION_PARAMETERS = ("actors", "actor", "resource", "resource_id", "building", "point", "site", "direction",
                     "reassign", "training_intent", "additional_market_purpose", "unbound_purpose",
                     "technology", "research_cost", "depends_on", "unit", "training_cost")


class ActionCheckError(ValueError):
    def __init__(self, reason_code, message, *, stage=None, details=None):
        super().__init__(message)
        self.reason_code = reason_code
        self.stage = stage
        self.details = details


def record_action_feedback(recent, log, turn, frame_id, observed, request, facts_for_action, *, current, stage,
                           reason_code, message, decision=None, delivery="not_sent", receipt_status="not_applicable",
                           receipt_code=None, receipt_game_s=None, sequence=None, effect=None, details=None,
                           action_id=None):
    from ..trials.records import append

    resolved = decision or {}
    result = dict(turn=turn, frame=frame_id, observation_game_s=observed.game_s, view_request=observed.view_request,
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
    if effect is not None:
        result["effect"] = effect
    if action_id is not None:
        result["action_id"] = action_id
    if details is not None:
        result["details"] = details
    append(log, dict(event="action_feedback", **result))
    recent.append(result)
    return result
