"""Validate entity commands and send approved actions through the XS mailbox."""

import time

from ...aoe2control.pipe import PipeError
from ..observation.farm_work import validate_farm_gather
from ..trials.feudal_goal import REJECTIONS as RESEARCH_REJECTIONS
from ..observation.game_observation import RESOURCE_QUANTITY, mark_site
from ..observation.production import town_center_targets, training_conditions
from ..observation.work_continuity import accepted_reassignment, recent_worker_queue_requests
from .action_feedback import ActionCheckError
from .economic_research import validate_economic_research
from .map_action_checks import REJECTIONS, check_villager_travel, require_available_workers
from .worker_queue import bind_current_gather, bind_worker_queue
from ..trials.records import append
from ..bridge.transport import publish
from ..bridge.xs_bridge import ACCEPTED_CODES, MAP_RESOURCES, command_verb, encode_command, receipt_matches, worker_dispatch_state
from ..trials.build_evidence import unfinished_building


ACCEPTED_FEEDBACK = {
    "train": ("training_accepted", "awaiting_birth_observation", "游戏接受训练请求，等待后续出生证据。"),
    "gather": ("gather_accepted", "awaiting_gather_observation", "游戏接受派工，等待核对村民当前目标。"),
    "queued_gather": ("queued_gather_attempted", "awaiting_queued_work",
                      "已请求追加采集，等待前序结束后观察村民是否接手。"),
    "worker_move": ("worker_move_attempted", "awaiting_group_arrival", "已下达村民移动，等待位置证据。"),
    "stop": ("worker_stop_attempted", "awaiting_worker_stop", "已对指定村民下达停止，等待状态证据。"),
    "queued_worker_move": ("queued_worker_move_attempted", "awaiting_queued_movement", "已追加移动，等待村民到达。"),
    "queued_build": ("queued_build_attempted", "awaiting_foundation_observation", "已追加建造，等待核对地基和施工。"),
    "build": ("build_attempted", "awaiting_foundation_observation", "已尝试下达建造，游戏是否落下地基仍待观察。"),
    "continue_build": ("foundation_work_attempted", "awaiting_construction_observation", "已向已有地基下达工作命令，等待施工证据。"),
    "research_feudal": ("research_accepted", "awaiting_research_observation", "游戏接受研发请求，等待队列和研发进度。"),
    "research_castle": ("research_accepted", "awaiting_research_observation", "游戏接受城堡研发请求，等待队列和研发进度。"),
    "research": ("research_accepted", "awaiting_research_observation", "游戏接受经济科技研发请求，等待观察队列和进度。"),
    "camera": ("camera_accepted", "awaiting_camera_observation", "游戏接受换镜头请求，等待新视野核对。"),
    "scout": ("scout_accepted", "awaiting_scout_observation", "已下达斥候移动命令，等待观察。"),
    "train_military": ("military_training_accepted", "awaiting_military_birth", "游戏接受军事训练，等待出生证据。"),
    "bring_livestock": ("herd_move_attempted", "awaiting_group_arrival", "已下达家畜移动命令，等待位置证据。"),
    "rally_army": ("army_move_attempted", "awaiting_group_arrival", "已下达部队集结命令，等待位置证据。"),
    "set_rally": ("rally_accepted", "awaiting_rally_readback", "游戏接受集结点设置，等待读回以及新单位后续行为。"),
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


def command_from(decision, observed, current, *, queue_predecessor=None, commands=()):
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
        return command_verb("train")
    if decision["action"] == "continue_build":
        if target is None or target["kind"] != decision["building"] or not unfinished_building(target):
            raise ActionCheckError("foundation_unavailable", "该地基已完工或不再可用，续建未发送。")
        reassign = decision["reassign"]
        require_available_workers(decision["actors"], observed, current, reassign)
        check_villager_travel(decision, current, target["position"])
        return command_verb("continue_build", reassign=reassign)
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
    actors = decision["actors"]
    queued = decision.get("queue")
    already_targeted = [actor for actor in actors
                        if (worker := current.entities.get(actor)) and worker.get("target") == target["id"]
                        and worker.get("action", -1) != -1 and worker_dispatch_state(worker) == "requires_reassign"]
    if not queued and already_targeted and len(already_targeted) == len(actors):
        raise ActionCheckError("gather_already_targeted", "游戏已记录这批村民的当前目标都是所选资源。采集进展以后续观察为准。",
                               details={"already_targeted": already_targeted, "current_target": target["id"]})
    if target["kind"] == "farm":
        validate_farm_gather(target["id"], decision["actors"], current, observed)
    if queued:
        if queue_predecessor is None:
            origins = bind_current_gather(decision, observed, current, recent_worker_queue_requests(current, commands))
            check_villager_travel(decision, current, target["position"], starts=origins)
        else:
            origin = bind_worker_queue(decision, current, queue_predecessor)
            check_villager_travel(decision, current, target["position"], start=origin)
        return command_verb("gather", queue=True)
    reassign = decision.get("reassign", False)
    require_available_workers(actors, observed, current, reassign, already_targeted=already_targeted)
    check_villager_travel(decision, current, target["position"])
    return command_verb("gather", reassign=reassign)


def resource_to_recheck(decision, observed):
    if decision["action"] == "build":
        return decision["resource_id"]
    if decision["action"] == "set_rally":
        return decision.get("rally_target")
    target = decision.get("target")
    if observed.entities.get(target, {}).get("kind") in MAP_RESOURCES:
        return target
    return None


def acknowledged_command(decision, receipt_frame, turn, commands, *, work_reassignment=None, receipt_elapsed_s=None):
    """Interpret a verified receipt identically during dispatch and journal recovery."""
    receipt = receipt_frame.receipt
    action = decision["action"]
    command = dict(decision, turn=turn, sequence=receipt["sequence"], game_s=receipt["game_s"], code=receipt["code"])
    if receipt.get("backend") == "aoe2control":
        command.update(receipt_observed_game_s=receipt_frame.game_s, backend="aoe2control")
    if decision.get("remaining_actors"):
        command["dispatch"] = partial_gather_dispatch(decision, sent=True, receipt_code=receipt["code"])
    if receipt_elapsed_s is not None:
        command["receipt_elapsed_s"] = receipt_elapsed_s
    accepted = receipt["code"] in ACCEPTED_CODES
    if accepted and work_reassignment is not None:
        command["work_reassignment"] = accepted_reassignment(work_reassignment, commands, turn)
    if accepted and decision["action"] == "train":
        command["player_villagers_created_at_receipt"] = receipt_frame.created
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
    if not accepted and action in ("bring_livestock", "rally_army", "worker_move"):
        rejected_reason = "XS 未能下达移动，请核对单位列表和当前视野。"
    if not accepted and action == "stop":
        rejected_reason = "XS 未能向指定村民下达停止。"
    if not accepted and decision.get("queue") and receipt["code"] == 19:
        rejected_reason = "XS 未能复核村民或关联的施工地基，追加指令未接受。"
    if not accepted and action == "set_rally":
        rejected_reason = {22: "所选生产建筑已不可用。", 23: "游戏未接受这个集结目标。"}.get(
            receipt["code"], "监听未接受集结点请求。请核对模组版本和当前视野。")
    if receipt["code"] == 3 and action == "gather":
        rejected_reason = "XS 未接受这批派工。资源目标或至少一名村民未通过检查，具体原因未知。"
    receipt_action = f"queued_{action}" if decision.get("queue") else action
    reason_code, awaiting, message = (ACCEPTED_FEEDBACK[receipt_action] if accepted else
                                      ("training_rejected" if action == "train" else "xs_rejected", None, rejected_reason))
    if accepted and action == "set_rally" and receipt.get("backend") == "aoe2control":
        awaiting = "awaiting_rally_arrival"
        message = "游戏接受地面集结点设置。坐标无法直接读回，可观察随后出产的单位是否到达。"
    command["reason_code"] = reason_code
    if awaiting is not None:
        command["awaiting_evidence"] = awaiting
    details = {"work_reassignment": command["work_reassignment"]} if "work_reassignment" in command else {}
    if receipt.get("backend") == "aoe2control":
        details["native_receipt"] = {key: receipt.get(key) for key in (
            "native_action_id", "native_status", "native_stage", "native_reason")}
        if training := receipt.get("training_queue"):
            details["training_queue"] = training
        if not accepted:
            reason_code = receipt.get("native_reason") or "backend_rejected"
            message = f"AoE2Control 回执拒绝了请求（{reason_code}）。"
            if training and reason_code == "already_satisfied":
                message = "执行时待出生队列已覆盖请求。本次未增加训练项。"
            command["reason_code"] = reason_code
    feedback = dict(current=receipt_frame, stage="receipt", decision=command, sequence=receipt["sequence"],
                    receipt_code=receipt["code"], receipt_game_s=receipt["game_s"], delivery="sent",
                    receipt_status="accepted" if accepted else "rejected", reason_code=reason_code, message=message,
                    awaiting_evidence=awaiting, details=details or None)
    return command, feedback


def dispatch_command(output, collector, sequence, verb, decision, view, *,
                     turn, log, commands, action_failures, feudal_trial, feedback=None, deadline=None,
                     work_reassignment=None, send_action=None):
    observed, image, annotated = view.snapshot, view.image, view.annotated
    submitted = time.monotonic()
    receipt_frame = None
    try:
        if send_action is None:
            packet = encode_command(collector.token, sequence, verb, decision)
            publish(collector.command_path, packet)
        else:
            timeout = 5 if deadline is None else min(5, deadline - time.monotonic())
            if timeout <= 0:
                raise ActionCheckError("time_budget", "本局执行预算已用完。")
            receipt_frame = send_action(sequence, verb, decision, observed, timeout=timeout)
    except ValueError as error:
        reason = getattr(error, "reason_code", "invalid_packet")
        if feedback is not None:
            feedback(current=observed, stage="dispatch", decision=decision, sequence=sequence,
                     reason_code=reason, message=str(error), details=getattr(error, "details", None))
        return dict(sequence=sequence, delivery="not_sent", receipt_status="not_applicable", receipt_code=None,
                    reason_code=reason, previous_error=str(error))
    except PipeError as error:
        delivery = "unknown" if error.may_have_sent else "not_sent"
        status = "unknown" if error.may_have_sent else "not_applicable"
        reason = "backend_receipt_unknown" if error.may_have_sent else "backend_unavailable"
        append(log, dict(turn=turn, sequence=sequence, verb=verb, delivery=delivery, command=decision,
                         error=str(error), observation_game_s=observed.game_s))
        if feedback is not None:
            feedback(current=observed, stage="dispatch", decision=decision, sequence=sequence,
                     reason_code=reason, message=str(error), delivery=delivery, receipt_status=status)
        return dict(sequence=sequence, delivery=delivery, receipt_status=status, receipt_code=None,
                    reason_code=reason, previous_error=str(error))
    except OSError:
        if feedback is not None:
            feedback(current=observed, stage="dispatch", decision=decision, sequence=sequence,
                     reason_code="mailbox_write_failed", message="写入 XS 命令文件失败，请先核对游戏状态。",
                     delivery="unknown", receipt_status="unknown")
        return dict(sequence=sequence, delivery="unknown", receipt_status="unknown", receipt_code=None,
                    reason_code="mailbox_write_failed", previous_error="mailbox_write_failed")
    if "dispatch" in decision:
        decision["dispatch"] = partial_gather_dispatch(decision, sent=True)
    submission = dict(turn=turn, sequence=sequence, verb=verb, submitted=True, command=decision,
                      observation_game_s=observed.game_s, view_request=observed.view_request)
    if work_reassignment is not None:
        submission["work_reassignment"] = work_reassignment
    append(log, submission)
    try:
        if decision["action"] == "build":
            annotated = annotated.copy()
            mark_site(annotated, observed, decision["point"], decision["building"])
            image.save(output / f"build-{sequence:02d}-scene.jpg", quality=85)
        annotated.save(output / f"command-{sequence:02d}.jpg", quality=85)
    except OSError as error:
        append(log, dict(turn=turn, sequence=sequence, screenshot_error=str(error)))
    if receipt_frame is None:
        try:
            remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError("No time remains to wait for the XS receipt")
            receipt_frame = collector.wait(lambda sample: receipt_matches(sample.receipt, sequence, verb, decision["target"]),
                                           timeout=remaining)
        except TimeoutError:
            if feedback is not None:
                feedback(current=collector.samples()[-1], stage="receipt", decision=decision, sequence=sequence,
                         reason_code="receipt_timeout", message="指令已发送，等待回执超时。请先核对后续观察。",
                         delivery="sent", receipt_status="unknown")
            return dict(sequence=sequence, delivery="sent", receipt_status="unknown", receipt_code=None,
                        reason_code="receipt_timeout", previous_error="receipt_timeout")
    receipt = receipt_frame.receipt
    command, response = acknowledged_command(decision, receipt_frame, turn, commands,
                                             work_reassignment=work_reassignment,
                                             receipt_elapsed_s=round(time.monotonic() - submitted, 3))
    if "dispatch" in command:
        decision["dispatch"] = command["dispatch"]
    append(log, dict(turn=turn, receipt=receipt, command=command))
    if feedback is not None:
        feedback(**response)
    if response["receipt_status"] == "accepted":
        commands.append(command)
        previous_error = None
    else:
        rejected_reason = response["message"]
        previous_error = dict(sequence=sequence, action=decision, code=receipt["code"], reason=rejected_reason)
        if feedback is not None:
            previous_error = None
        elif feudal_trial:
            record_action_failure(action_failures, log, turn, receipt["game_s"], decision,
                                  "game_rejected", rejected_reason, code=receipt["code"])
            previous_error = None
    return dict(sequence=sequence, delivery="sent", receipt_status=response["receipt_status"],
                receipt_code=receipt["code"], reason_code=response["reason_code"], previous_error=previous_error,
                **({"dispatch": command["dispatch"]} if "dispatch" in command else {}))
