"""Run an autonomous opening against a supported offline game."""

from collections import deque
from contextlib import ExitStack
from dataclasses import asdict
import json
from functools import partial
import time

from ...aoe2control.pipe import MatchEnded, ObservationUnavailable
from ..bridge.installer import OPENING_SCENES
from ..trials.build_evidence import evaluate_build
from ..actions.action_feedback import ActionCheckError, TRACKED_ACTIONS, action_outcome, record_action_feedback
from ..actions.command_dispatch import dispatch_command, partial_gather_dispatch, record_action_failure
from ..actions.action_preflight import check_batch_conflicts, require_current_view, validate_action
from ..trials.records import append, cancellation_pending, model_usage_summary, resume_history, unconfirmed_cancellation
from ..bridge.xs_bridge import Collector, MAX_WATCHED_RESOURCES, VIEW_RESPONSE_TIMEOUT, prepared_token
from ..actions.action_protocol import action_id
from ..actions.build_preview import preview_build
from ..actions.production_orders import is_training_group, production_order
from ..observation.economy_knowledge import knowledge_choice
from ..observation.action_evidence import action_facts
from ..observation.action_lookup import inspect_action
from ..observation.dispatch_review import rejected_assignment
from ..observation.gather_after import gather_after_status, ready_gather_after
from ..observation.inspection import inspect_ledger, inspect_workers
from ..observation.resource_depletion import tracked_resources
from ..observation.resource_sites import inspect_site
from ..observation.task_build_feedback import build_feedback_history, remember_build_feedback
from ..observation.work_continuity import reassignment_review
from ..trials.smoke_trial import evaluate, smoke_prompt
from ..trials.task_mode import evaluate_tasks
from ..trials.task_profiles import selected_task_profile
from .knowledge_decision import KnowledgeDecision
from .action_batch import (MAX_BATCH_ACTIONS, StepResult, decision_actions, is_farm_group, linked_step_outcomes,
                           run_batch, run_farm_group, run_training_group)
from .action_planning import require_army_mode, resolve_action
from .batch_preview import batch_preview
from .diagnostics import runner_diagnostics
from .model_requests import ModelRequestBudget
from .observe_wait import OBSERVE_WAIT_SECONDS, read_wait_conditions, wait_for_observation


def window_matches(first, current):
    return (
        (first.handle, first.process_id, first.process, first.title, first.client_origin, first.client_size)
        == (current.handle, current.process_id, current.process, current.title, current.client_origin, current.client_size)
        and current.foreground
    )

def starting_workers(snapshot, *, feudal, expected_civ=None):
    if expected_civ is not None and snapshot.civ != expected_civ:
        raise ValueError(f"Expected civilization {expected_civ}, got {snapshot.civ}")
    workers = set(snapshot.records("worker"))
    if snapshot.civ <= 0 or not workers or not snapshot.records("town_center"):
        raise ValueError("Expected a player with villagers and a town center")
    if feudal and snapshot.age != 0:
        raise ValueError("Expected a Dark Age start for the Feudal objective")
    return workers


def play(args, collector, model, initial_snapshot, deadline, *,
         initial, sequence=0, first_turn=1, commands=None, last_model_choice=None, auto_scout_result=None,
         resource_views=(), restored_site_reviews=None, previous_work_areas=None, economy_start=None,
         knowledge_plan=None, recent_action_feedback=(), recent_decision_reasons=(), pending_items=None, pending_feedback=(),
         staffing_review_history=None, army_after_castle=True, uncertain_cancel=None, diagnostics=None,
         restored_task_panel=None, restored_build_feedback=None):
    from aoe2_pilot.adapters.aoe2.live_capture import capture_window
    from aoe2_pilot.core.clock import SystemClock
    from aoe2_pilot.core.model import ModelImage
    from aoe2_pilot.adapters.windows.capture import Win32CaptureBackend, WindowCapture, WindowSpec
    from aoe2_pilot.adapters.windows.input import DpiClicker
    from aoe2_pilot.adapters.windows.wgc import system_dpi_context
    from ..actions.auto_scout import enable_auto_scout
    from ..trials.build_goal import build_prompt, pending_dropoffs
    from ..trials.army_goal import evaluate_army
    from ..trials.task_mode import actions_for_tasks, decision_tasks, matched_tasks, task_progress, task_training_progress
    from ..actions.map_action_checks import assess_build_site, refresh_dropoff_review
    from ..actions.build_site import explain_footprint_conflict, nearby_build_option, same_area_build_option
    from ..actions.train_queue import cancel_villager
    from ..observation.economy_knowledge import BASE_ECONOMY_CARD, load_economy_knowledge
    from ..trials.feudal_economy import evaluate_economy
    from ..trials.castle_goal import evaluate_castle
    from ..trials.feudal_goal import evaluate_feudal, opening_instructions
    from ..observation.food_transition import food_continuity
    from ..observation.game_observation import VIEW_HISTORY_LIMIT, encoded_image, remember_decision_reason, retain_view_reason
    from ..observation.pending_item import (
        PENDING_ITEMS_SCHEMA, evaluate_pending_item, pending_sites, review_pending_items, settle_pending_actions, update_pending_items,
    )
    from ..observation.production import town_center_production
    from ..observation.staffing_review import StaffingReview
    from ..observation.site_review import site_review_key
    from ..observation.task_observation import read_task_panel, task_green_strikes, task_instructions, tutorial_panel
    from ..observation.task_result import observe_task_result
    from ..trials.placement_feedback import pending_duplicate
    from ..observation.turn_observation import (
        describe_feudal_turn, food_decision_facts, observe_turn, prepare_model_images, prepare_opening_prompt,
    )

    clock = SystemClock()
    backend = getattr(args, "backend", "xs")
    use_control = backend == "aoe2control"
    requests = ModelRequestBudget(model, getattr(args, "max_model_requests", None))
    building_trial = args.build_dropoffs
    army_trial = getattr(args, "first_army", False)
    task_profile = selected_task_profile(args)
    castle_trial = (army_trial or getattr(args, "castle", False)
                    or (task_profile is not None and task_profile.requires_castle))
    feudal_trial = args.feudal or castle_trial or task_profile is not None
    post_feudal = economy_start is not None
    economy_end = economy_start + args.post_feudal_game_seconds if post_feudal else None
    map_actions = building_trial or feudal_trial
    output = args.output
    game_window = None
    previous_error = None
    action_failures = deque(maxlen=3)
    action_feedback = deque(recent_action_feedback, maxlen=6)
    build_feedback = (dict(restored_build_feedback) if restored_build_feedback is not None
                      else build_feedback_history(recent_action_feedback))
    decision_reasons = deque(recent_decision_reasons, maxlen=VIEW_HISTORY_LIMIT)
    commands = [] if commands is None else list(commands)
    if uncertain_cancel is None:
        uncertain_cancel = unconfirmed_cancellation(action_feedback, commands)
    previous_work_areas = dict(previous_work_areas or {})
    current = initial_snapshot
    log = output / "actions.jsonl"
    assess = evaluate_build if building_trial else lambda samples, orders: evaluate(samples, orders, initial)
    staffing_review = None
    if feudal_trial:
        staffing_state, delivered_notices = staffing_review_history or (None, ())
        staffing_review = StaffingReview(staffing_state)
        staffing_review.acknowledge(delivered_notices)
    task_panel = restored_task_panel or {}
    if task_profile is not None:
        def assess(samples, orders):
            return evaluate_tasks(task_profile, samples, orders, panel=task_panel)

        instructions = task_instructions(task_profile)
    elif feudal_trial:
        assess = (partial(evaluate_army, after_castle=army_after_castle) if army_trial
                  else evaluate_castle if castle_trial else evaluate_feudal)
        instructions = opening_instructions(post_feudal=post_feudal, castle_trial=castle_trial,
                                            army_trial=army_trial, army_after_castle=army_after_castle)
    if feudal_trial:
        if use_control:
            instructions += (
                "\n本局使用 AoE2Control。村民可追加移动或采集，建造只接受立即下令。"
                "同兵种已有待出生单位时，先等该训练项完成再提交一单。"
            )
        knowledge_decision = KnowledgeDecision(load_economy_knowledge(), knowledge_plan,
                                               instructions=instructions, pinned_cards=(BASE_ECONOMY_CARD,))
    assessments = None
    model_timeouts = 0
    site_reviews = dict(restored_site_reviews or {})
    pending_items = dict(pending_items or {})
    resolver = WindowCapture(Win32CaptureBackend(), clock)
    stop = "time_budget"
    verified_status = "task_objectives_observed" if task_profile is not None else "verified"

    def capture(context, **options):
        if diagnostics is None:
            return capture_window(args, clock, **options)
        diagnostics("capture_started", **context)
        result = capture_window(args, clock, **options)
        diagnostics("capture_completed", frame=result[0].frame_id, **context)
        return result

    def enable_scout(target, frame_capture):
        if use_control:
            check_window()
            return dict(target=target, **collector.auto_scout(target, timeout=max(0, min(3, deadline - time.monotonic()))))
        return dict(target=target, client_size=list(frame_capture.window.client_size), **enable_auto_scout(
            collector, target, frame_capture, clock=clock, deadline=deadline,
            recapture=partial(capture, dict(capture_context, scope="auto_scout")), clicker=DpiClicker()))

    def recorder(request, ident, *, ignored_dependencies=()):
        def record(**outcome):
            stage = outcome.get("stage")
            if feudal_trial and (stage in ("parse", "preflight")
                                 or (stage == "receipt" and outcome.get("receipt_status") == "rejected")):
                details = outcome.get("details") or {}
                check = rejected_assignment(view, economy_observation.allocation, request, outcome.get("decision"),
                                            staffing_review.staffing_plan, sent, blocked_farm=details.get("farm"))
                if check:
                    outcome["details"] = dict(details, staffing_check=check)
            entry = record_action_feedback(action_feedback, log, turn, frame.frame_id, observed, request,
                                           action_facts, action_id=ident, ignored_dependencies=ignored_dependencies,
                                           **outcome)
            report = economy_observation.allocation["resource_report"] if economy_observation is not None else None
            remember_build_feedback(build_feedback, entry, resource_report=report)
            return entry

        return record

    def save_pending_items():
        append(log, dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, turn=turn,
                         game_s=observed.game_s, items=pending_items, feedback=pending_feedback))

    def record_pending_outcomes(results=None, *, overflow=0):
        nonlocal pending_items
        outcomes = linked_step_outcomes(pending_feedback, turn, results, overflow=overflow, feedback=action_feedback)
        updated = settle_pending_actions(pending_items, outcomes, commands=commands,
                                        feedback=(row for row in action_feedback if row["turn"] == turn))
        if updated is not pending_items:
            pending_items = updated
            save_pending_items()

    def skip_step(request, ident, reason, *, dependencies=(), validation_error=None):
        name = request.get("action") if isinstance(request, dict) else None
        if not isinstance(name, str) or not name.strip():
            request = dict(action="batch")
        if reason == "camera_requires_new_view":
            message = "本批到达换镜头步骤。此动作未发送，请根据新画面重报仍需要的动作。"
        else:
            message = validation_error or ("前序依赖未获完整接受，未尝试该动作。" if dependencies
                                           else "本批已停止，未尝试该动作。")
        recorder(request, ident)(current=collector.samples()[-1], stage="batch", reason_code=reason,
                                 message=message, delivery="not_sent" if validation_error else "not_attempted",
                                 details={"dependency_outcomes": dependencies} if dependencies else None)

    def check_window():
        with system_dpi_context():
            window = resolver.resolve(WindowSpec(handle=game_window.handle))
        if not window_matches(game_window, window):
            raise ActionCheckError("window_changed", "游戏窗口或客户区发生变化，请求未发送。")

    def acknowledge_staffing_review():
        if staffing_review is not None and (delivered := staffing_review.acknowledge()):
            append(log, dict(event="staffing_review_delivered", turn=turn, game_s=observed.game_s,
                             notice_ids=delivered))

    def match_remaining_tasks(decision, action_samples, *, snapshot=None):
        profile, panel = decision_tasks(task_profile, pending_items, task_panel)
        if profile is None:
            return None
        current = snapshot or action_samples[-1]
        progress = task_progress(profile, current, action_samples, panel=panel)
        training = None
        if decision["action"] == "train":
            production = town_center_production(current, action_samples, commands)
            training = task_training_progress(profile, production, progress)
        return matched_tasks(actions_for_tasks(profile, progress["remaining_tasks"], training_progress=training),
                             decision)

    def remember_task_panel(answer):
        nonlocal task_panel
        reading = read_task_panel(task_profile, answer, observed.game_s, green_strikes=task_green_marks)
        if reading is not None and reading != task_panel:
            task_panel = reading
            xs_progress = task_progress(task_profile, observed, samples, panel=task_panel, jobs=view.worker_jobs)["tasks"]
            append(log, dict(event="task_panel_read", turn=turn, frame=frame.frame_id,
                             panel=task_panel, xs_progress=xs_progress))

    def execute_step(request, ident, *, farm_group_id=None, training_group_id=None, ignored_dependencies=(), saved_gather=None):
        nonlocal sequence, previous_error, auto_scout_result, uncertain_cancel, assessments, stop, end_run
        name = request["action"]
        explicit_wait = name == "observe" and request.get("wait_for") is not None
        tracked = name in TRACKED_ACTIONS or (feudal_trial and (name == "scout" or explicit_wait))
        feedback = recorder(request, ident, ignored_dependencies=ignored_dependencies) if tracked else None
        decision = None
        action_samples = collector.samples()
        current = action_samples[-1]
        metadata = dict(turn=turn, action_id=ident, frame=frame.frame_id, game_s=observed.game_s,
                        elapsed_s=round(time.monotonic() - requested, 3), answer=request)
        if saved_gather is not None:
            metadata["source"] = "gather_after"
        standalone = farm_group_id is None and training_group_id is None
        if feudal_trial and standalone and saved_gather is None:
            remember_decision_reason(decision_reasons, request, turn, observed.game_s, action_id=ident)
            choices.append(knowledge_choice(request))
        try:
            require_current_view(observed, current)
            if time.monotonic() >= deadline or (post_feudal and current.game_s >= economy_end):
                raise ActionCheckError("time_budget", "本局执行预算已用完。")
            decision, name, placements, construction = resolve_action(
                request, view, economy_observation, samples, commands, sent, farm_failures=farm_failures,
                map_actions=map_actions, castle=castle_trial, task_mode=task_profile is not None)
            if feudal_trial:
                require_army_mode(name, task_mode=task_profile is not None, army=army_trial)
            if feudal_trial and (matches := match_remaining_tasks(decision, action_samples)) is not None:
                metadata["matched_tasks"] = matches
            acknowledge_staffing_review()
            decision["action_id"] = ident
            if order := production_order(decision):
                decision["production_order"] = order
            if farm_group_id is not None:
                decision["farm_group_id"] = farm_group_id
            if training_group_id is not None:
                decision["training_group_id"] = training_group_id
            if decision.get("remaining_actors"):
                decision["dispatch"] = partial_gather_dispatch(decision)
            if feudal_trial:
                if standalone and saved_gather is None:
                    choices[-1] = knowledge_choice(request, decision)
                decision = retain_view_reason(decision, request)
            if name == "observe":
                conditions = read_wait_conditions(request.get("wait_for"), observed)
                if conditions:
                    decision["wait_for"] = conditions
                append(log, dict(metadata, decision=decision))
                remaining = max(0, deadline - time.monotonic())
                if conditions:
                    started = time.monotonic()
                    result = wait_for_observation(collector, observed, conditions, min(OBSERVE_WAIT_SECONDS, remaining))
                    append(log, dict(event="observe_wait", turn=turn, game_s=observed.game_s, wait_for=conditions,
                                     elapsed_s=round(time.monotonic() - started, 3), **result))
                    if feedback is not None:
                        matched = result["status"] == "observed"
                        feedback(current=collector.samples()[-1], stage="observe", decision=decision,
                                 delivery="not_applicable",
                                 reason_code="wait_condition_observed" if matched else "wait_timeout",
                                 message="已观察到等待条件满足。" if matched else "短等待到期，条件仍待确认。",
                                 observed_effect=dict(state="wait_condition_observed", matched=result["matched"])
                                 if matched else None,
                                 details={"wait_result": dict(result, conditions=conditions)})
                else:
                    time.sleep(min(1, remaining))
                return StepResult("not_applicable")
            if name == "auto_scout":
                if not (auto_scout_result and auto_scout_result["status"] == "sent_unconfirmed"
                        and auto_scout_result["target"] == decision["target"]):
                    auto_scout_result = enable_scout(decision["target"], captured)
                append(log, dict(metadata, event="auto_scout", source="model", decision=decision, result=auto_scout_result))
                return StepResult("not_applicable")
            if name == "finish":
                if not evidence["verified"]:
                    raise ValueError("伐木场的交付还未核实")
                pending = pending_dropoffs(evidence, observed.game_s)
                if pending:
                    raise ValueError("已开工建筑尚待施工或交付反馈：" + "、".join(pending))
                assessments = decision["assessments"]
                append(log, dict(metadata, decision=decision))
                stop, end_run = "extensions_assessed", True
                return StepResult("not_applicable", boundary=stop)
            if name == "cancel_villager":
                target = decision["target"]
                if uncertain_cancel is not None or target != economy_observation.production.get("cancel_villager_target"):
                    raise ActionCheckError("villager_queue_unconfirmed", "本轮没有可确认的村民取消项。")
                if use_control:
                    check_window()
                    outcome = collector.cancel_villager(target, observed, timeout=max(0, min(5, deadline - time.monotonic())))
                else:
                    outcome = cancel_villager(collector, target, observed, captured, clock=clock, deadline=deadline,
                                              recapture=partial(capture, dict(capture_context, scope="cancel_villager")),
                                              clicker=DpiClicker())
                current = collector.samples()[-1]
                status = outcome["status"]
                if status == "confirmed":
                    confirmed = dict(decision, game_s=outcome["game_s"], turn=turn)
                    commands.append(confirmed)
                    append(log, dict(event="cancel_villager_confirmed", turn=turn, command=confirmed))
                elif status == "sent_unconfirmed":
                    uncertain_cancel = current.game_s
                append(log, dict(metadata, event="cancel_villager", decision=decision, result=outcome,
                                 result_game_s=current.game_s))
                feedback(current=current, stage="receipt", decision=decision, reason_code=outcome["reason"],
                         message={"confirmed": "已观察到一个村民训练项消失并退回食物。",
                                  "not_sent": "村民队列项无法复核，未发送取消。",
                                  "sent_unconfirmed": "已尝试取消，结果未确认，先复查队列。"}[status],
                         delivery=outcome.get("delivery", "sent" if status == "confirmed" else "not_sent"),
                         receipt_status={"confirmed": "accepted", "not_sent": "not_applicable",
                                         "sent_unconfirmed": "unknown"}[status])
                return StepResult({"confirmed": "accepted", "not_sent": "not_sent", "sent_unconfirmed": "unknown"}[status],
                                  outcome["reason"])
            dependencies = tuple(action_id(turn, step) for step in request.get("depends_on", ()))
            predecessor = check_batch_conflicts(decision, sent, depends_on=dependencies)
            if feudal_trial and name == "build":
                pending = pending_duplicate(current, collector.samples(), commands, decision)
                if pending is not None:
                    append(log, dict(metadata, event="build_pending", decision=decision, placement=pending))
                    raise ActionCheckError("placement_pending", f"该村民的同点建造仍等地基（上次发送于游戏 {pending['last_sent_game_s']} 秒）")
            check_window()
            checks = next(iter(saved_gather["review_if"].values())) if saved_gather is not None else ()
            needs_facts = any("metric" in check for check in checks)
            verb, current = validate_action(decision, view, collector, deadline, placements=placements,
                                            queue_predecessor=predecessor, commands=commands,
                                            task_profile=task_profile, task_panel=task_panel, require_full_view=needs_facts)
            if saved_gather is not None:
                live_samples = collector.samples()
                live_facts = {}
                if needs_facts:
                    fresh = observe_turn(current, image, live_samples, initial, commands,
                                         feudal_trial=feudal_trial, map_actions=map_actions)
                    context = describe_feudal_turn(fresh, live_samples, commands, action_failures, dict(previous_work_areas),
                                                   pending_site_review, post_feudal=post_feudal, castle_trial=castle_trial,
                                                   action_feedback=action_feedback)
                    live_facts = food_decision_facts(current, context)
                review = evaluate_pending_item(saved_gather, live_facts, current, live_samples)
                readiness = gather_after_status(saved_gather, review, current, live_samples, commands)
                if readiness["status"] != "ready":
                    raise ActionCheckError("gather_after_changed", "后续派工的条件在发令前发生变化，指令未发送。",
                                           details=readiness)
            if name == "build":
                site_key = site_review_key(decision)
                report = economy_observation.allocation["resource_report"] if feudal_trial else None
                grounding = decision.get("site_grounding") or {}
                bound = "source_ids" in grounding
                layout_snapshot = current if current.view_scope in ("full", "legacy") or bound else observed
                review, previous_review, needs_review = assess_build_site(
                    decision, request, layout_snapshot, view.capture_size, placements, construction, site_reviews,
                    resource_report=report)
                previous_key = site_key if previous_review is None else site_review_key(previous_review)
                if needs_review:
                    same_area = (same_area_build_option(
                        request, review, view.targets, layout_snapshot, view.capture_size, economy_observation.work_areas,
                        placements, samples=samples, resource_report=report,
                        comparison_snapshot=current) if feudal_trial and bound else None)
                    if same_area is not None:
                        review["same_area_option"] = same_area
                    if feudal_trial and not bound:
                        alternative = nearby_build_option(decision, view.targets, layout_snapshot, view.capture_size,
                                                          placements, samples=samples)
                        if alternative is not None:
                            review["alternative"] = alternative
                    site_reviews.pop(previous_key, None)
                    site_reviews[site_key] = review
                    append(log, dict(metadata, event="build_site_review", decision=decision, review=review,
                                     replaced_point=list(previous_key[1])))
                    details = {"checks": review["checks"], "service_comparison": (
                        review.get("site_resource") or {}).get("same_area_buildings", [])}
                    option = same_area or review.get("alternative")
                    if option:
                        if option["status"] == "candidate":
                            details["same_area_candidate"] = {
                                key: option[key] for key in ("site", "resource_id", "point", "dropoff") if key in option}
                        elif option["status"] == "no_improvement":
                            details["site_alternative"] = option
                    if gaps := review["site_space"].get("passage_gaps"):
                        details["passage_gaps"] = [
                            {key: row[key] for key in ("id", "kind", "gap_tiles")} for row in gaps]
                    if reduced := review["site_space"].get("reduced_access"):
                        details["reduced_access"] = reduced[:3]
                    raise ActionCheckError("site_review_required", "建造待复核，指令未发送。", stage="review",
                                           details=details)
            work_reassignment = reassignment_review(decision, current, observed, samples) if feudal_trial else None
            require_current_view(observed, collector.samples()[-1])
            check_window()
            if time.monotonic() >= deadline or (post_feudal and collector.samples()[-1].game_s >= economy_end):
                raise ActionCheckError("time_budget", "本局执行预算已用完。")
            if name == "camera":
                decision["camera_before"] = list(observed.camera[:2])
            elif name == "scout":
                decision["start"] = list(current.entities[decision["target"]]["position"][:2])
        except (ValueError, TimeoutError) as error:
            reason = getattr(error, "reason_code", "invalid_parameters" if decision is None else "action_check_failed")
            if (feudal_trial and decision is not None
                    and reason in ("resource_footprint_occupied", "building_footprint_occupied",
                                   "resource_building_too_close_to_town_center")):
                site_snapshot = getattr(error, "snapshot", observed)
                explain_footprint_conflict(error, request, decision, view.targets, site_snapshot, view.capture_size,
                                           economy_observation.work_areas, placements, samples=samples,
                                           resource_report=economy_observation.allocation["resource_report"])
            previous_error = None if feedback else str(error)
            if feedback:
                feedback(current=getattr(error, "snapshot", current), decision=decision,
                         stage=getattr(error, "stage", None) or ("parse" if decision is None else "preflight"),
                         reason_code=reason, message=str(error), details=getattr(error, "details", None))
            elif feudal_trial and decision is not None and "target" in decision:
                record_action_failure(action_failures, log, turn, current.game_s, decision, "not_sent", str(error))
            append(log, dict(metadata, error=f"{type(error).__name__}: {error}"))
            if reason in ("window_changed", "time_budget"):
                stop, end_run = reason, True
            boundary = reason if end_run or reason in ("view_changed", "game_clock_stalled", "action_view_timeout") else None
            return StepResult("not_sent", reason, boundary)
        append(log, dict(metadata, decision=decision))
        sequence += 1
        result = dispatch_command(output, collector, sequence, verb, decision, view,
                                  turn=turn, log=log, commands=commands, action_failures=action_failures,
                                  feudal_trial=feudal_trial, feedback=feedback, deadline=deadline,
                                  work_reassignment=work_reassignment,
                                  send_action=collector.send_action if use_control else None)
        previous_error = result["previous_error"]
        outcome = action_outcome(result)
        status = outcome["status"]
        if status == "unknown":
            stop, end_run = previous_error, True
            return StepResult(status, result["reason_code"], boundary="receipt_unknown")
        if outcome["receipt_status"] == "accepted":
            sent.append(commands[-1])
            if name == "build":
                site_reviews.pop(previous_key, None)
        boundary = outcome["reason_code"] if outcome["reason_code"] in (
            "view_changed", "game_clock_stalled", "backend_observation_unavailable") else None
        return StepResult(status, outcome["reason_code"], boundary)

    def execute_training_group(request, ident, *, ignored_dependencies):
        remember_decision_reason(decision_reasons, request, turn, observed.game_s, action_id=ident)
        choices.append(knowledge_choice(request))
        feedback = recorder(request, ident, ignored_dependencies=ignored_dependencies)
        try:
            result, rows = run_training_group(request, ident, partial(execute_step, training_group_id=ident))
        except ActionCheckError as error:
            feedback(current=collector.samples()[-1], stage="parse", reason_code=error.reason_code, message=str(error))
            return StepResult("not_sent", error.reason_code)
        entries = {entry.get("action_id"): entry for entry in action_feedback}
        for row in rows:
            if entry := entries.get(row["action_id"]):
                row.update((key, entry[key]) for key in ("delivery", "receipt_status", "sequence", "receipt_code",
                                                        "receipt_game_s", "message") if key in entry)
        accepted = sum(row["status"] == "accepted" for row in rows)
        unsent = sum(row["status"] in ("not_sent", "not_attempted") for row in rows)
        delivery = "unknown" if any(row.get("delivery") == "unknown" for row in rows) else (
            "sent" if any(row.get("delivery") == "sent" for row in rows) else "not_sent")
        receipt = {"partial": "accepted", "not_sent": "not_applicable"}.get(result.status, result.status)
        feedback(current=collector.samples()[-1], stage="batch", status=result.status, delivery=delivery,
                 receipt_status=receipt, reason_code=result.reason_code,
                 message=f"请求新增 {len(rows)} 单，已受理 {accepted} 单，未发 {unsent} 单。出生以后续观察为准。",
                 details=dict(training_orders=rows, requested_count=len(rows), accepted_count=accepted, unsent_count=unsent))
        return result

    def execute_action(request, ident, *, ignored_dependencies=()):
        nonlocal extra_farm_actions
        if feudal_trial and not use_control and is_training_group(request):
            return execute_training_group(request, ident, ignored_dependencies=ignored_dependencies)
        if not feudal_trial or not is_farm_group(request):
            return execute_step(request, ident, ignored_dependencies=ignored_dependencies)
        remember_decision_reason(decision_reasons, request, turn, observed.game_s, action_id=ident)
        choices.append(knowledge_choice(request))
        feedback = recorder(request, ident, ignored_dependencies=ignored_dependencies)
        limit = 1 + extra_farm_actions
        try:
            result, rows = run_farm_group(request, ident, limit, partial(execute_step, farm_group_id=ident))
        except ActionCheckError as error:
            feedback(current=collector.samples()[-1], stage="parse", reason_code=error.reason_code, message=str(error))
            return StepResult("not_sent", error.reason_code)
        extra_farm_actions -= min(limit, len(rows)) - 1
        entries = {entry.get("action_id"): entry for entry in action_feedback}
        deliveries = set()
        for row in rows:
            if entry := entries.get(row["action_id"]):
                parameters = entry.get("applied_parameters", {})
                if "point" in parameters:
                    row["point"] = parameters["point"]
                row.update((key, entry[key]) for key in ("delivery", "receipt_status", "sequence") if key in entry)
                deliveries.add(entry["delivery"])
        delivery = "unknown" if "unknown" in deliveries else "sent" if "sent" in deliveries else "not_sent"
        receipt = {"partial": "accepted", "not_sent": "not_applicable"}.get(result.status, result.status)
        if request["action"] == "assign_farms":
            details = {"farm_assignment_results": rows}
            message = "逐人逐田记录派工结果。受理后仍待观察工作目标和采食人数。"
        else:
            details = {"farm_build_results": rows}
            message = "逐人记录造田结果。已受理的建造仍需核对地基。"
        feedback(current=collector.samples()[-1], stage="batch", status=result.status, delivery=delivery,
                 receipt_status=receipt, reason_code=result.reason_code,
                 message=message, details=details)
        return result

    def dispatch_saved_gather(item_id):
        ident = action_id(turn, 1)
        item = pending_items[item_id]
        plan = item["gather_after"]
        pending_items[item_id] = dict(item, gather_after=dict(plan, outcome=dict(status="dispatching", action_id=ident)))
        save_pending_items()
        request = dict(action="gather", target=plan["target"], actors=plan["actors"], reassign=True,
                       reason="已观察到待办的派工条件满足，按计划接续。")
        outcome = execute_step(request, ident, saved_gather=item)
        status = dict(status=outcome.status, action_id=ident, reason_code=outcome.reason_code)
        pending_items[item_id] = dict(item, gather_after=dict(plan, outcome=status))
        save_pending_items()

    try:
        for turn in range(first_turn, first_turn + args.turns):
            if use_control and collector.match_result is not None:
                raise MatchEnded("AoE2Control match ended")
            remaining = deadline - time.monotonic()
            if remaining < 5:
                break
            current = collector.samples()[-1]
            if post_feudal and current.game_s >= economy_end:
                break
            evidence = assess(collector.samples(), commands)
            if evidence["verified"] and not building_trial and not post_feudal:
                stop = verified_status
                break
            if building_trial and all(evidence["buildings"].get(kind, {}).get("verified")
                                      for kind in ("lumber_camp", "mill", "mining_camp")):
                stop = "all_dropoffs_verified"
                break
            if requests.exhausted:
                stop = "model_request_budget"
                break
            watched = tracked_resources(pending_items) if feudal_trial and not use_control else ()
            if len(watched) > MAX_WATCHED_RESOURCES:
                # Read large groups across successive views within the protocol limit.
                start = ((turn - first_turn) * MAX_WATCHED_RESOURCES) % len(watched)
                watched = (watched[start:] + watched[:start])[:MAX_WATCHED_RESOURCES]
            view_options = {"tracked_resources": watched} if watched else {}
            while True:
                try:
                    observed = collector.request_view(timeout=min(VIEW_RESPONSE_TIMEOUT, remaining - 2), **view_options)
                    break
                except ObservationUnavailable:
                    remaining = deadline - time.monotonic()
                    if remaining <= 2.25:
                        raise
                    time.sleep(0.25)
                    remaining = deadline - time.monotonic()
            capture_context = dict(scope="observation", turn=turn, game_s=observed.game_s,
                                   view_request=observed.view_request)
            frame, image, _, _, _, captured = capture(capture_context, handle=game_window.handle if game_window else None)
            if game_window is None:
                game_window = captured.window
            elif not window_matches(game_window, captured.window):
                raise RuntimeError("Game window or client geometry changed")
            current = collector.samples()[-1]
            if (observed.camera, observed.zoom) != (current.camera, current.zoom):
                previous_error = "Camera moved between observation and capture; requesting a new view"
                continue
            samples = collector.samples()
            if army_trial:
                through_observation = [sample for sample in samples if sample.game_s < observed.game_s]
                evidence = assess([*through_observation, observed], commands)
                if evidence["verified"]:
                    stop = "verified"
                    break
            site_review_updates = []
            for key, review in list(site_reviews.items()):
                update = refresh_dropoff_review(review, observed, image.size, samples)
                if update is not None:
                    site_reviews.pop(key)
                    site_review_updates.append(update)
                    append(log, dict(event="site_review_invalidated", turn=turn, game_s=observed.game_s, **update))
            pending_site_review = next(reversed(site_reviews.values()), None)
            economy_observation = None
            annotation_started = time.perf_counter()
            view = observe_turn(observed, image, samples, initial, commands,
                                feudal_trial=feudal_trial, map_actions=map_actions)
            annotation_done = time.perf_counter()
            if feudal_trial:
                economy_observation = describe_feudal_turn(view, samples, commands, action_failures,
                                                           previous_work_areas, pending_site_review, post_feudal=post_feudal, castle_trial=castle_trial,
                                                           action_feedback=action_feedback)
                if cancellation_pending(uncertain_cancel, commands):
                    economy_observation.production.pop("cancel_villager_target", None)
                else:
                    uncertain_cancel = None
            economy_done = time.perf_counter()
            tutorial = encoded_image(tutorial_panel(image), "PNG") if task_profile is not None else None
            task_green_marks = task_green_strikes(image) if task_profile is not None else None
            image_started = time.perf_counter()
            timings = dict(annotation_ms=round((annotation_done - annotation_started) * 1000, 1),
                           economy_ms=round((economy_done - annotation_done) * 1000, 1),
                           task_panel_ms=round((image_started - economy_done) * 1000, 1))
            raw_image, id_image = prepare_model_images(view, evidence, output, feudal_trial=feudal_trial,
                                                       building_trial=building_trial, map_actions=map_actions,
                                                       post_feudal=post_feudal, turn=turn, first_turn=first_turn,
                                                       timings=timings)
            if diagnostics is not None:
                diagnostics("encoding_completed", frame=frame.frame_id, processing_ms=timings, **capture_context)
            if feudal_trial:
                scout = next(iter(observed.records("scout")), None)
                if not post_feudal and auto_scout_result is None and scout is not None:
                    auto_scout_result = enable_scout(scout, captured)
                    append(log, dict(event="auto_scout", source="opening_setup", turn=turn,
                                     game_s=observed.game_s, result=auto_scout_result))
                    # The click may change the UI and unit positions. Always use a new frame for the model.
                    continue
            end_run, sent, farm_failures = False, [], {}
            if feudal_trial:
                facts = food_decision_facts(observed, economy_observation)
                updated, pending_reviews = review_pending_items(pending_items, facts, turn, snapshot=observed, samples=samples)
                if ready := ready_gather_after(updated, pending_reviews, observed, view.targets, samples, commands):
                    pending_items = updated
                    requested = time.monotonic()
                    dispatch_saved_gather(ready)
                    if end_run:
                        break
                    continue
                prompt, resource_views, cards, updated = prepare_opening_prompt(
                    view, economy_observation, evidence, commands, previous_error,
                    action_failures=action_failures, auto_scout_result=auto_scout_result, resource_views=resource_views,
                    pending_site_review=pending_site_review,
                    last_model_choice=last_model_choice, post_feudal=post_feudal, castle_trial=castle_trial,
                    army_trial=army_trial, log=log, turn=turn,
                    knowledge_plan=knowledge_decision.plan, action_feedback=list(action_feedback),
                    decision_reasons=list(decision_reasons), pending_items=updated,
                    pending_reviews=pending_reviews, pending_feedback=pending_feedback,
                    site_review_updates=site_review_updates, samples=samples,
                    staffing_review=staffing_review, task_profile=task_profile, task_panel=task_panel,
                    task_green_marks=task_green_marks, food_facts=facts, build_feedback=build_feedback)
                if updated is not pending_items:
                    pending_items = updated
                    save_pending_items()
                last_model_choice = None
            elif building_trial:
                prompt = build_prompt(observed, commands, evidence, view.descriptions, previous_error,
                                      production=view.production, foundations=view.foundations,
                                      food_continuity=food_continuity(observed, view.descriptions),
                                      look_options=view.look_options, last_camera=view.last_camera,
                                      site_review=pending_site_review, action_feedback=list(action_feedback))
            else:
                prompt = smoke_prompt(observed, commands, evidence, initial, previous_error, view.descriptions,
                                      production=view.production, food_continuity=food_continuity(observed, view.descriptions),
                                      action_feedback=list(action_feedback))
            requested = time.monotonic()
            model_budget = min(args.model_seconds, deadline - requested - 2)
            if model_budget <= 0:
                break
            requests.start_turn()
            answer = None
            try:
                images = (ModelImage("arena.png", "image/png", raw_image),
                          ModelImage("arena-ids.png", "image/png", id_image))
                if tutorial is not None:
                    images += (ModelImage(f"{args.map}-tutorial.png", "image/png", tutorial),)
                def record(event):
                    append(log, dict(turn=turn, game_s=observed.game_s, **event))

                if feudal_trial:
                    answer = knowledge_decision.ask(
                        requests, images=images, prompt=prompt, cards=cards, deadline=requested + model_budget,
                        record=record, on_answer=remember_task_panel if task_profile is not None else None,
                        queries={
                            "inspect_site": lambda query: inspect_site(query, view, economy_observation, commands),
                            "preview_build": lambda query: preview_build(query, view, economy_observation, samples),
                            "inspect_action": lambda query: inspect_action(query, log, view, economy_observation,
                                                                          samples, commands),
                            "inspect_workers": lambda query: inspect_workers(query, view, samples, commands),
                            "inspect_ledger": lambda query: inspect_ledger(query, view, samples, commands),
                            "preview_batch": lambda query: batch_preview(
                                query, view, economy_observation, samples, commands, turn=turn,
                                site_reviews=site_reviews, castle=castle_trial, army=army_trial,
                                staffing_plan=staffing_review.staffing_plan,
                                task_mode=task_profile is not None,
                                 match_tasks=partial(match_remaining_tasks, action_samples=samples, snapshot=observed),
                                 task_profile=task_profile, task_panel=task_panel),
                        })
                else:
                    answer = requests.ask(images=images, prompt=prompt, timeout_seconds=model_budget, record_usage=record)
                model_timeouts = 0
            except (ValueError, RuntimeError, TimeoutError) as error:
                previous_error = f"{type(error).__name__}: {error}"
                append(log, dict(turn=turn, frame=frame.frame_id, game_s=observed.game_s, answer=answer,
                                 elapsed_s=round(time.monotonic() - requested, 3), error=previous_error))
                if getattr(error, "code", None) == "model_request_budget":
                    stop = "model_request_budget"
                    break
                if getattr(error, "code", None) == "api_rejected":
                    stop = previous_error
                    break
                if getattr(error, "code", None) == "model_timeout":
                    model_timeouts += 1
                    if model_timeouts >= 4:
                        stop = "model_timeout"
                        break
                continue
            if post_feudal and collector.samples()[-1].game_s >= economy_end:
                break
            if feudal_trial:
                pending_feedback = ()
                if isinstance(answer, dict):
                    # Save intent even when the proposed action cannot be sent.
                    pending_items, pending_feedback = update_pending_items(
                        answer, pending_items, pending_sites(economy_observation), turn,
                        worker_ids=observed.records("worker"), game_s=observed.game_s, snapshot=observed, commands=commands)
                    if change := staffing_review.update_targets(answer, turn):
                        if change["status"] == "invalid":
                            pending_feedback.append(change)
                        else:
                            append(log, dict(event="staffing_targets", turn=turn, game_s=observed.game_s, **change))
                    if pending_feedback:
                        save_pending_items()
            try:
                actions, deferred = decision_actions(answer, allow_batch=feudal_trial)
            except ValueError as error:
                previous_error = f"{type(error).__name__}: {error}"
                append(log, dict(turn=turn, frame=frame.frame_id, game_s=observed.game_s, answer=answer,
                                 elapsed_s=round(time.monotonic() - requested, 3), error=previous_error))
                if feudal_trial and isinstance(answer, dict) and answer.get("action") == "batch":
                    recorder(answer, f"{turn}.batch")(
                        current=collector.samples()[-1], stage="batch", reason_code="invalid_batch",
                        message=f"整批发出 0 条动作。{error}", details={"sent_actions": 0})
                    previous_error = None
                if feudal_trial:
                    record_pending_outcomes()
                continue
            if answer["action"] == "observe":
                acknowledge_staffing_review()
            previous_error = None
            choices = [knowledge_choice(answer)] if (
                feudal_trial and answer["action"] == "batch") else []
            if answer["action"] == "batch":
                append(log, dict(event="batch_decision", turn=turn, frame=frame.frame_id, game_s=observed.game_s,
                                 batch=answer, elapsed_s=round(time.monotonic() - requested, 3)))
            extra_farm_actions = MAX_BATCH_ACTIONS - len(actions)
            results = run_batch(actions, turn, execute_action, skip_step, is_batch=answer["action"] == "batch")
            if deferred:
                unsent = [dict(action_id=action_id(turn, index), delivery="not_sent", proposal=request)
                          for index, request in enumerate(deferred, len(actions) + 1)]
                recorder(answer, f"{turn}.batch")(
                    current=collector.samples()[-1], stage="batch", reason_code="batch_budget_exceeded",
                    message="以下动作超出本轮执行预算，未发送。可根据新观察重提仍需要的动作。",
                    details=dict(max_actions=len(actions), unsent_actions=unsent))
            if feudal_trial:
                record_pending_outcomes(results, overflow=len(deferred))
            if feudal_trial and choices:
                last_model_choice = choices
            if end_run:
                break
        else:
            stop = "model_request_budget" if requests.exhausted else "turn_budget"
    except MatchEnded:
        stop = "match_ended"
    except ObservationUnavailable as error:
        stop = "backend_observation_unavailable"
        append(log, dict(event=stop, turn=turn, channel=error.channel, code=error.code, error=str(error)))
    except Exception as error:
        stop = f"{type(error).__name__}: {error}"

    samples = collector.samples()
    current = samples[-1]
    evidence = (evaluate_economy(samples, commands, economy_start, args.post_feudal_game_seconds)
                if post_feudal else assess(samples, commands))
    completed = evidence["run_status"] == "completed" if post_feudal else evidence["verified"]
    task_stop = {}
    final_image = None
    outcome = {"status": "unknown"}
    if task_profile is not None and game_window is not None:
        final_image, outcome = observe_task_result(
            output, partial(capture, dict(scope="task_result", game_s=current.game_s), handle=game_window.handle),
            partial(window_matches, game_window), clock=clock, clicker=DpiClicker())
    if task_profile is not None:
        if outcome["status"] == "unknown" and use_control and collector.match_result is not None:
            outcome = dict(outcome, **collector.match_result)
        evidence = evaluate_tasks(task_profile, samples, commands, scenario_result=outcome, panel=task_panel)
        if outcome["status"] != "unknown" or outcome.get("settlement_game_s") is not None:
            append(log, dict(event="task_result_observed", result=outcome, last_xs_game_s=current.game_s,
                             runner_stop_reason=stop))
        if outcome["status"] != "unknown":
            task_stop["runner_stop_reason"] = stop
            stop = f"task_{outcome['status']}"
    if completed and game_window is not None and not task_stop:
        try:
            if task_profile is None:
                _, final_image, *_ = capture(dict(scope="final", game_s=current.game_s), handle=game_window.handle)
            if final_image is not None:
                filename = ("task-objectives.jpg" if task_profile is not None
                            else "post-feudal-final.jpg" if post_feudal else "verified.jpg")
                final_image.save(output / filename, quality=85)
        except Exception as error:
            append(log, {"final_screenshot_error": str(error)})
        if post_feudal:
            stop = "post_feudal_complete"
        elif not building_trial:
            stop = verified_status
    trial = ("task" if task_profile is not None else "post_feudal" if post_feudal
             else "first_army" if army_trial else "castle" if castle_trial
             else "feudal" if feudal_trial else "build_dropoffs" if building_trial else "opening")
    return dict(status=stop, evidence=evidence, commands=commands, trial=trial,
                scene=OPENING_SCENES.get(args.map, args.map),
                assessments=assessments, model_requests=dict(attempted=requests.attempted, limit=requests.limit),
                initial=asdict(initial_snapshot), final=asdict(current), sample_count=len(samples), **task_stop)


def run(args, *, model_factory=None):
    if not getattr(args, "confirm_offline_single_player", False):
        raise ValueError("Live execution requires offline single-player confirmation")
    backend = getattr(args, "backend", "xs")
    use_control = backend == "aoe2control"
    map_name = getattr(args, "map", "arena")
    scene = OPENING_SCENES.get(map_name, map_name)
    if use_control and (args.resume or getattr(args, "xs_smoke_test", False)):
        raise ValueError("This mode requires the XS backend")
    if map_name == "fast-castle" and (not use_control or not getattr(args, "task_mode", False)):
        raise ValueError("Fast Castle requires AoE2Control task mode")
    task_profile = selected_task_profile(args)
    continue_economy = getattr(args, "post_feudal_game_seconds", None) is not None
    if continue_economy and (not args.resume or not args.feudal or args.post_feudal_game_seconds <= 0):
        raise ValueError("Post-Feudal economy requires a resumed Feudal trial and a positive duration")
    if model_factory is None:
        from aoe2_pilot.providers import create_model

        model_factory = partial(create_model, provider=getattr(args, "provider", "deepseek"),
                                api_base_url=getattr(args, "api_base_url", None),
                                model=getattr(args, "model", None), effort=args.effort)
    model = model_factory()

    army_after_castle = True
    uncertain_cancel = None
    restored_task_panel = None
    restored_build_feedback = None
    if args.resume:
        (token, confirmed, history, first_turn, commands, last_model_choice,
         auto_scout_result, resource_views, restored_site_reviews, previous_work_areas,
         knowledge_plan, recent_action_feedback, recent_decision_reasons, pending_items, pending_feedback,
         staffing_review_history, army_after_castle, restored_task_panel, restored_build_feedback,
         uncertain_cancel) = resume_history(args)
        if continue_economy and history[-1].age < 1:
            raise ValueError("The recorded match has not reached Feudal Age yet")
    else:
        args.output.mkdir(parents=True, exist_ok=False)
        token = None if use_control else prepared_token(args.profile, scene=scene)
        confirmed, history, first_turn, commands, last_model_choice = None, [], 1, [], None
        auto_scout_result = None
        resource_views = ()
        restored_site_reviews = None
        knowledge_plan = None
        previous_work_areas = None
        recent_action_feedback = ()
        recent_decision_reasons = ()
        pending_items, pending_feedback = {}, ()
        staffing_review_history = None

    try:
        model.prepare()
        journal = args.output / "telemetry.jsonl"
        with ExitStack() as stack:
            diagnostics = stack.enter_context(runner_diagnostics(args.output, resume=args.resume))
            if use_control:
                from ...aoe2control.collector import ControlCollector

                connection = ControlCollector(journal, diagnostics=diagnostics)
            else:
                connection = Collector(args.profile, token, journal, history, scene=scene)
            collector = stack.enter_context(connection)
            if confirmed:
                latest = collector.wait(lambda sample: sample.game_s > history[-1].game_s
                                        and sample.receipt == confirmed, timeout=args.listen_wait)
                if latest.civ != history[0].civ:
                    raise ValueError("Cannot resume a different player or civilization")
                first = history[0]
                append(args.output / "actions.jsonl", dict(event="resumed", game_s=latest.game_s,
                                                          last_sequence=confirmed["sequence"]))
            else:
                first = collector.wait(lambda sample: sample.civ > 0 and (not use_control or sample.age is not None),
                                       timeout=args.listen_wait)
            initial = starting_workers(first, feudal=args.feudal and task_profile is None,
                                       expected_civ=args.civ_id)
            army_trial = getattr(args, "first_army", False)
            if (army_trial or getattr(args, "castle", False)) and (first.age not in (0, 1) or first.castle_state is None):
                raise ValueError("Castle objective needs Dark or Feudal Age and current research observations")
            if army_trial and not use_control and not collector.samples()[-1].military_options:
                raise ValueError("First-army objective needs the updated XS map script with military observations")
            economy_start = None
            if continue_economy:
                last_game_s = collector.samples()[-1].game_s
                economy_start = collector.wait(lambda sample: sample.game_s > last_game_s,
                                               timeout=args.listen_wait).game_s
                last_model_choice = knowledge_plan = None
                append(args.output / "actions.jsonl", dict(event="post_feudal_start", game_s=economy_start,
                                                          duration_game_s=args.post_feudal_game_seconds))
            result = play(args, collector, model, first, time.monotonic() + args.seconds, initial=initial,
                          sequence=confirmed["sequence"] if confirmed else 0, first_turn=first_turn,
                          commands=commands, last_model_choice=last_model_choice, auto_scout_result=auto_scout_result,
                          resource_views=resource_views, restored_site_reviews=restored_site_reviews,
                          previous_work_areas=previous_work_areas, economy_start=economy_start,
                          knowledge_plan=knowledge_plan, recent_action_feedback=recent_action_feedback,
                          recent_decision_reasons=recent_decision_reasons, pending_items=pending_items,
                          pending_feedback=pending_feedback, staffing_review_history=staffing_review_history,
                          army_after_castle=army_after_castle, uncertain_cancel=uncertain_cancel, diagnostics=diagnostics,
                          restored_task_panel=restored_task_panel, restored_build_feedback=restored_build_feedback)
    except Exception as error:
        if continue_economy:
            evidence = dict(run_status="incomplete", goal_status="unverified")
        elif task_profile is not None:
            evidence = evaluate_tasks(task_profile, (), (), panel={})
        else:
            evidence = {"verified": False}
        result = {"status": f"{type(error).__name__}: {error}", "evidence": evidence}
    finally:
        model.close()
    if token is not None:
        result["token"] = token
    result["backend"] = backend
    if task_profile is not None and task_profile.target_medal is not None:
        result["task_medal"] = task_profile.target_medal
    usage = model_usage_summary(args.output / "actions.jsonl")
    if usage is not None:
        result["model_usage"] = usage
    if continue_economy:
        output_name = "post-feudal-result.json"
    else:
        output_name = "resume-error.json" if args.resume and "trial" not in result else "result.json"
    (args.output / output_name).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    printed = {key: result[key] for key in ("status", "runner_stop_reason", "evidence", "model_requests", "model_usage")
               if key in result}
    if output_name == "result.json" and "trial" in result:
        # Reporting is local and best effort. Never change the recorded outcome or exit status.
        try:
            from ..analysis.report import write_report

            destination = args.output / "postgame"
            write_report([args.output], destination)
            printed["postgame"] = str(destination / "report.html")
        except Exception as error:
            printed["postgame_error"] = f"{type(error).__name__}: {error}"
    print(json.dumps(dict(output=str(args.output), **printed), ensure_ascii=True))
    evidence = result["evidence"]
    completed = evidence["run_status"] == "completed" if continue_economy else evidence["verified"]
    return 0 if completed else 1
