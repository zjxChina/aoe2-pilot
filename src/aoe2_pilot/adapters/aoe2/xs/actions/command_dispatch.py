"""Validate entity commands and send approved actions through the XS mailbox."""

import time

from ..observation.farm_work import validate_farm_gather
from ..trials.feudal_goal import REJECTIONS as RESEARCH_REJECTIONS
from ..observation.game_observation import RESOURCE_QUANTITY, mark_site
from ..observation.production import town_center_targets, training_conditions
from ..observation.work_continuity import accepted_reassignment
from .action_feedback import ActionCheckError
from .economic_research import validate_economic_research
from .map_action_checks import REJECTIONS, check_villager_travel, require_available_worker
from ..trials.records import append
from ..bridge.transport import publish
from ..bridge.xs_bridge import (
    ACCEPTED_CODES, CONTINUE_BUILD, CONTINUE_BUILD_REASSIGN, ECONOMIC_TECHS, MAP_RESOURCES, MILITARY_UNITS, encode,
)
from ..trials.build_evidence import unfinished_building


ACCEPTED_FEEDBACK = {
    "train": ("training_accepted", "awaiting_birth_observation", "游戏接受训练请求，等待后续出生证据。"),
    "gather": ("gather_accepted", "awaiting_gather_observation", "XS 接受派工，等待核对村民当前目标。"),
    "build": ("build_attempted", "awaiting_foundation_observation", "XS 已尝试下达建造，游戏是否落下地基仍待观察。"),
    "continue_build": ("foundation_work_attempted", "awaiting_construction_observation", "XS 已向已有地基下达工作命令，等待施工证据。"),
    "research_feudal": ("research_accepted", "awaiting_research_observation", "游戏接受研发请求，等待队列和研发进度。"),
    "research_castle": ("research_accepted", "awaiting_research_observation", "游戏接受城堡研发请求，等待队列和研发进度。"),
    "research": ("research_accepted", "awaiting_research_observation", "游戏接受经济科技研发请求，等待观察队列和进度。"),
    "camera": ("camera_accepted", "awaiting_camera_observation", "游戏接受换镜头请求，等待新视野核对。"),
    "scout": ("scout_accepted", "awaiting_scout_observation", "XS 已下达斥候移动命令，等待观察。"),
    "train_military": ("military_training_accepted", "awaiting_military_birth", "游戏接受军事训练，等待出生证据。"),
    "bring_livestock": ("herd_move_attempted", "awaiting_group_arrival", "XS 已下达家畜移动命令，等待位置证据。"),
    "rally_army": ("army_move_attempted", "awaiting_group_arrival", "XS 已下达部队集结命令，等待位置证据。"),
}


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
    if decision["action"] == "train":
        if (observed.entities.get(decision["target"], {}).get("kind") != "town_center"
                or not any(center["id"] == decision["target"] for center in town_center_targets(current.entities))):
            raise ActionCheckError("target_unavailable", "选中的城镇中心在最新采样中已不可用。")
        facts = training_conditions(current)
        blockers = facts["preflight_blockers"]
        if blockers:
            reasons = []
            if "population_full" in blockers:
                reasons.append(f"人口已满 {facts['population']}/{facts['capacity']}")
            if "insufficient_food" in blockers:
                reasons.append(f"食物 {facts['food']}，训练需要 {facts['villager_food_cost']:g}")
            raise ActionCheckError(blockers[0], "。".join(reasons) + "。")
        return 2
    if decision["action"] == "continue_build":
        if target is None or target["kind"] != decision["building"] or not unfinished_building(target):
            raise ActionCheckError("foundation_unavailable", "该地基已完工或不再可用，续建未发送。")
        reassign = decision["reassign"]
        for actor in decision["actors"]:
            require_available_worker(actor, observed, current, reassign)
        check_villager_travel(decision, current, target["position"])
        return CONTINUE_BUILD_REASSIGN if reassign else CONTINUE_BUILD
    if not target or target["kind"] != observed.entities[decision["target"]]["kind"]:
        raise ActionCheckError("target_unavailable", "Target no longer present")
    if decision["action"] == "research_feudal":
        from ..trials.feudal_goal import validate_research
        return validate_research(current)
    if decision["action"] == "research_castle":
        from ..trials.castle_goal import validate_castle_research
        return validate_castle_research(current)
    if decision["action"] == "research":
        return validate_economic_research(decision, current)
    if target["kind"] == "wood" and target["wood"] <= 0:
        raise ActionCheckError("resource_depleted", "Tree no longer has wood")
    if target["kind"] == "hunt" and target["food"] <= 0:
        raise ActionCheckError("resource_depleted", "猎物已无可采食物")
    quantity = RESOURCE_QUANTITY.get(target["kind"])
    if quantity is not None and target[quantity] <= 0:
        raise ActionCheckError("resource_depleted", "当前目标已无可采资源")
    if target["kind"] == "farm":
        validate_farm_gather(target["id"], decision["actors"], current, observed)
    reassign = decision.get("reassign", False)
    for actor in decision["actors"]:
        require_available_worker(actor, observed, current, reassign)
    check_villager_travel(decision, current, target["position"])
    return 5 if reassign else 1


def resource_to_recheck(decision, observed):
    if decision["action"] == "build":
        return decision["resource_id"]
    target = decision.get("target")
    if observed.entities.get(target, {}).get("kind") in MAP_RESOURCES:
        return target
    return None


def dispatch_command(output, collector, sequence, verb, decision, view, *,
                     turn, log, commands, action_failures, feudal_trial, feedback=None, deadline=None,
                     work_reassignment=None):
    observed, image, annotated = view.snapshot, view.image, view.annotated
    submitted = time.monotonic()
    try:
        tech_id = ECONOMIC_TECHS[decision["technology"]][0] if decision["action"] == "research" else None
        unit_id = MILITARY_UNITS[decision["unit"]][0] if decision["action"] == "train_military" else None
        packet = encode(collector.token, sequence, verb, decision["target"], decision["actors"], decision.get("point"),
                        tech_id=tech_id, unit_id=unit_id)
    except ValueError as error:
        if feedback is not None:
            feedback(current=observed, stage="dispatch", decision=decision, sequence=sequence,
                     reason_code="invalid_packet", message=str(error))
        return dict(sequence=sequence, delivery="not_sent", receipt_status="not_applicable", receipt_code=None,
                    effect=None, reason_code="invalid_packet", previous_error=str(error))
    try:
        publish(collector.command_path, packet)
    except OSError:
        if feedback is not None:
            feedback(current=observed, stage="dispatch", decision=decision, sequence=sequence,
                     reason_code="mailbox_write_failed", message="写入 XS 命令文件失败，请先核对游戏状态。",
                     delivery="unknown", receipt_status="unknown")
        return dict(sequence=sequence, delivery="unknown", receipt_status="unknown", receipt_code=None,
                    effect=None, reason_code="mailbox_write_failed", previous_error="mailbox_write_failed")
    if "dispatch" in decision:
        decision["dispatch"] = partial_gather_dispatch(decision, sent=True)
    append(log, dict(turn=turn, sequence=sequence, submitted=True, command=decision))
    action = decision["action"]
    try:
        if action == "build":
            annotated = annotated.copy()
            mark_site(annotated, observed, decision["point"], decision["building"])
            image.save(output / f"build-{sequence:02d}-scene.jpg", quality=85)
        annotated.save(output / f"command-{sequence:02d}.jpg", quality=85)
    except OSError as error:
        append(log, dict(turn=turn, sequence=sequence, screenshot_error=str(error)))
    try:
        remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("No time remains to wait for the XS receipt")
        receipt_frame = collector.wait(lambda sample: sample.receipt and sample.receipt["sequence"] == sequence,
                                       timeout=remaining)
    except TimeoutError:
        if feedback is not None:
            feedback(current=collector.samples()[-1], stage="receipt", decision=decision, sequence=sequence,
                     reason_code="receipt_timeout", message="指令已发送，等待回执超时。请先核对后续观察。",
                     delivery="sent", receipt_status="unknown")
        return dict(sequence=sequence, delivery="sent", receipt_status="unknown", receipt_code=None,
                    effect=None, reason_code="receipt_timeout", previous_error="receipt_timeout")
    receipt = receipt_frame.receipt
    if "dispatch" in decision:
        decision["dispatch"] = partial_gather_dispatch(decision, sent=True, receipt_code=receipt["code"])
    command = dict(decision, turn=turn, sequence=sequence, game_s=receipt["game_s"], code=receipt["code"],
                   receipt_elapsed_s=round(time.monotonic() - submitted, 3))
    accepted = receipt["code"] in ACCEPTED_CODES
    if accepted and work_reassignment is not None:
        command["work_reassignment"] = accepted_reassignment(work_reassignment, commands, turn)
    if accepted and decision["action"] == "train":
        command["player_villagers_created_at_receipt"] = receipt_frame.created
    append(log, dict(turn=turn, receipt=receipt, command=command))
    rejected_reason = RESEARCH_REJECTIONS.get(receipt["code"], REJECTIONS.get(receipt["code"], "XS 未接受请求。"))
    if not accepted and action == "research_castle":
        rejected_reason = {10: "游戏没有接受城堡时代研发，请核对队列和状态。",
                           11: "游戏当前未允许研发城堡时代，或已在研发队列。",
                           12: "下令时食物不足以研发城堡时代。",
                           14: "下令时黄金不足以研发城堡时代。"}.get(receipt["code"], rejected_reason)
    if not accepted and action == "research":
        rejected_reason = {10: "游戏未接受该建筑的科技研发，请核对建筑、队列和资源。",
                           11: "该科技已不可下令，请核对最新科技状态。"}.get(receipt["code"], rejected_reason)
    if receipt["code"] == 15 and action == "build":
        rejected_reason = "游戏报告这种建筑当前不可建，请核对时代和建筑前置。"
    if not accepted and action == "train":
        rejected_reason = "XS 回执未接受训练，具体原因未区分。"
    if not accepted and action == "continue_build":
        rejected_reason = {17: "该地基已完工或不再可用。", 18: "至少一名村民已不可用于此次续建。"}.get(
            receipt["code"], "XS 未接受该续建请求。")
    if not accepted and action == "train_military":
        rejected_reason = "游戏未接受军事训练，请核对建筑、兵种、队列和库存。"
    if not accepted and action in ("bring_livestock", "rally_army"):
        rejected_reason = "XS 未能下达移动，请核对单位列表和当前视野。"
    if receipt["code"] == 3 and action == "gather":
        rejected_reason = "XS 未接受这批派工。资源目标或至少一名村民未通过检查，具体原因未知。"
    reason_code, effect, message = (ACCEPTED_FEEDBACK[action] if accepted else
                                    ("training_rejected" if action == "train" else "xs_rejected", None, rejected_reason))
    if feedback is not None:
        details = {"work_reassignment": command["work_reassignment"]} if "work_reassignment" in command else None
        feedback(current=receipt_frame, stage="receipt", decision=decision, sequence=sequence,
                 receipt_code=receipt["code"], receipt_game_s=receipt["game_s"], delivery="sent",
                 receipt_status="accepted" if accepted else "rejected", reason_code=reason_code, message=message,
                 effect=effect, details=details)
    if accepted:
        commands.append(command)
        previous_error = None
    else:
        previous_error = dict(sequence=sequence, action=decision, code=receipt["code"], reason=rejected_reason)
        if feedback is not None:
            previous_error = None
        elif feudal_trial:
            record_action_failure(action_failures, log, turn, receipt["game_s"], decision,
                                  "game_rejected", rejected_reason, code=receipt["code"])
            previous_error = None
    return dict(sequence=sequence, delivery="sent", receipt_status="accepted" if accepted else "rejected",
                receipt_code=receipt["code"], effect=effect, reason_code=reason_code, previous_error=previous_error)
