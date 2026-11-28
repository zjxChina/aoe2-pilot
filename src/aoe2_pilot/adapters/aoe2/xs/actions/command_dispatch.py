"""Validate entity commands and send approved actions through the XS mailbox."""

import time

from ..observation.farm_work import validate_farm_gather
from ..trials.feudal_goal import REJECTIONS as RESEARCH_REJECTIONS
from ..observation.game_observation import RESOURCE_QUANTITY, mark_site
from .map_action_checks import REJECTIONS
from ..trials.records import append
from ..bridge.transport import publish
from ..bridge.xs_bridge import ACCEPTED_CODES, INBOX, MAP_RESOURCES, available_worker, encode


def partial_gather_dispatch(decision, *, sent=False, receipt_code=None):
    actors, remaining = decision["actors"], decision["remaining_actors"]
    if not sent:
        game_status = "not_sent"
    elif receipt_code is None:
        game_status = "unknown"
    else:
        game_status = "accepted" if receipt_code in ACCEPTED_CODES else "rejected"
    return dict(status="partially_sent" if sent else "not_sent", game_status=game_status,
                requested_actors=actors + remaining, sent_actors=actors if sent else [],
                unsent_actors=remaining if sent else actors + remaining)


def record_action_failure(failures, log, turn, game_s, decision, status, reason, *, code=None):
    failure = dict(game_s=game_s, action=decision["action"], target=decision["target"],
                   status=status, reason=reason)
    if decision["action"] == "gather":
        failure.update(actors=decision["actors"], resource=decision["resource"],
                       reassign=decision.get("reassign", False))
    if code is not None:
        failure["code"] = code
    if "dispatch" in decision:
        failure["dispatch"] = decision["dispatch"]
    failures.append(failure)
    append(log, dict(turn=turn, event="action_failure", **failure))


def command_from(decision, observed, current):
    if decision["action"] == "observe":
        return None
    target = current.entities.get(decision["target"])
    if not target or target["kind"] != observed.entities[decision["target"]]["kind"]:
        raise ValueError("Target no longer present")
    if decision["action"] == "train":
        if current.food < current.training_food or current.population >= current.cap:
            raise ValueError("Training currently lacks food or population room")
        return 2
    if decision["action"] == "research_feudal":
        from ..trials.feudal_goal import validate_research
        return validate_research(current)
    if target["kind"] == "wood" and target["wood"] <= 0:
        raise ValueError("Tree no longer has wood")
    if target["kind"] == "hunt" and target["food"] <= 0:
        raise ValueError("猎物已无可采食物")
    quantity = RESOURCE_QUANTITY.get(target["kind"])
    if quantity is not None and target[quantity] <= 0:
        raise ValueError("当前目标已无可采资源")
    if target["kind"] == "farm":
        validate_farm_gather(target["id"], decision["actors"], current, observed)
    reassign = decision.get("reassign", False)
    for actor in decision["actors"]:
        old = observed.entities.get(actor)
        latest = current.entities.get(actor)
        if not old or not latest or not all(available_worker(row, reassign) for row in (old, latest)):
            raise ValueError(f"Worker {actor} is not confirmed idle")
    return 5 if reassign else 1


def resource_to_recheck(decision, observed):
    if decision["action"] == "build":
        return decision["resource_id"]
    target = decision.get("target")
    if observed.entities.get(target, {}).get("kind") in MAP_RESOURCES:
        return target
    return None


def dispatch_command(profile, output, collector, sequence, verb, decision, view, *,
                     turn, log, commands, action_failures, feudal_trial):
    observed, image, annotated = view.snapshot, view.image, view.annotated
    submitted = time.monotonic()
    publish(profile / INBOX, encode(collector.token, sequence, verb, decision["target"], decision["actors"],
                                    decision.get("point")))
    if "dispatch" in decision:
        decision["dispatch"] = partial_gather_dispatch(decision, sent=True)
    append(log, dict(turn=turn, sequence=sequence, submitted=True, command=decision))
    if decision["action"] == "build":
        mark_site(annotated, observed, decision["point"], decision["building"])
        image.save(output / f"build-{sequence:02d}-scene.jpg", quality=85)
    annotated.save(output / f"command-{sequence:02d}.jpg", quality=85)
    receipt_frame = collector.wait(lambda sample: sample.receipt and sample.receipt["sequence"] == sequence,
                                   timeout=5)
    receipt = receipt_frame.receipt
    if "dispatch" in decision:
        decision["dispatch"] = partial_gather_dispatch(decision, sent=True, receipt_code=receipt["code"])
    command = dict(decision, sequence=sequence, game_s=receipt["game_s"], code=receipt["code"],
                   receipt_elapsed_s=round(time.monotonic() - submitted, 3))
    append(log, dict(turn=turn, receipt=receipt, command=command))
    if receipt["code"] in ACCEPTED_CODES:
        commands.append(command)
        previous_error = None
    else:
        previous_error = dict(sequence=sequence, action=decision, code=receipt["code"],
                              reason=RESEARCH_REJECTIONS.get(receipt["code"],
                                      REJECTIONS.get(receipt["code"], "游戏未接受指令，重新观察")))
        if feudal_trial:
            reason = previous_error["reason"]
            if receipt["code"] == 3 and decision["action"] == "gather":
                reason = "游戏未接受这批派工，未下达采集。资源目标或至少一名村民未通过检查，具体原因未知。"
            record_action_failure(action_failures, log, turn, receipt["game_s"], decision,
                                  "game_rejected", reason, code=receipt["code"])
            previous_error = None
    return previous_error
