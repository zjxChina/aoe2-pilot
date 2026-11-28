"""Run an autonomous opening against a supported offline XS map."""

from collections import deque
from dataclasses import asdict
import json
from functools import partial
import time

from ..bridge.installer import OPENING_SCENES
from ..trials.build_evidence import evaluate_build
from ..actions.action_feedback import ActionCheckError, TRACKED_ACTIONS, record_action_feedback
from ..actions.command_dispatch import command_from, dispatch_command, partial_gather_dispatch
from ..actions.command_dispatch import record_action_failure, resource_to_recheck
from ..trials.records import append, resume_history
from ..bridge.xs_bridge import Collector, prepared_token
from ..actions.action_protocol import parse_decision, require_decision_action
from ..observation.economy_knowledge import knowledge_choice
from ..observation.action_evidence import action_facts
from ..trials.smoke_trial import evaluate, smoke_prompt
from .knowledge_decision import KnowledgeDecision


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
         resource_views=(), search_intent=None, food_plan=None, previous_work_areas=None, economy_start=None,
         knowledge_plan=None, recent_action_feedback=(), recent_decision_reasons=(), pending_item=None):
    from aoe2_pilot.adapters.aoe2.live_capture import capture_window
    from aoe2_pilot.core.clock import SystemClock
    from aoe2_pilot.core.model import ModelImage
    from aoe2_pilot.adapters.windows.capture import Win32CaptureBackend, WindowCapture, WindowSpec
    from aoe2_pilot.adapters.windows.input import DpiClicker
    from aoe2_pilot.adapters.windows.wgc import system_dpi_context
    from ..actions.auto_scout import enable_auto_scout
    from ..trials.build_goal import build_prompt, pending_dropoffs
    from ..actions.map_action_checks import build_site_review, map_command, needs_site_review, site_context
    from ..actions.build_site import BASE_BUILDINGS, EXTRA_OCCUPANCY_BUILDINGS, better_base_site, resolve_build_site
    from ..actions.train_queue import cancel_villager
    from ..observation.economy_knowledge import load_economy_knowledge
    from ..trials.feudal_economy import evaluate_economy
    from ..trials.castle_goal import evaluate_castle
    from ..trials.feudal_goal import evaluate_feudal
    from ..observation.food_transition import update_food_plan
    from ..observation.game_observation import VIEW_HISTORY_LIMIT, remember_decision_reason, retain_view_reason
    from ..observation.game_observation import update_resource_search_intent
    from ..observation.pending_item import update_pending_item
    from ..trials.placement_feedback import pending_duplicate
    from ..observation.turn_observation import describe_feudal_turn, observe_turn, prepare_feudal_prompt, prepare_model_images

    clock = SystemClock()
    building_trial = args.build_dropoffs
    castle_trial = getattr(args, "castle", False)
    feudal_trial = args.feudal or castle_trial
    post_feudal = economy_start is not None
    economy_end = economy_start + args.post_feudal_game_seconds if post_feudal else None
    map_actions = building_trial or feudal_trial
    output = args.output
    game_window = None
    previous_error = None
    action_failures = deque(maxlen=3)
    action_feedback = deque(recent_action_feedback, maxlen=3)
    decision_reasons = deque(recent_decision_reasons, maxlen=VIEW_HISTORY_LIMIT)
    commands = [] if commands is None else list(commands)
    uncertain_cancel = next((item.get("game_s") for item in reversed(action_feedback)
                             if item["action"] == "cancel_villager" and item["delivery"] != "not_sent"
                             and item["receipt_status"] == "unknown"), None)
    previous_work_areas = dict(previous_work_areas or {})
    current = initial_snapshot
    log = output / "actions.jsonl"
    assess = evaluate_build if building_trial else lambda samples, orders: evaluate(samples, orders, initial)
    if feudal_trial:
        assess = evaluate_castle if castle_trial else evaluate_feudal
        knowledge_decision = KnowledgeDecision(load_economy_knowledge(), knowledge_plan)
    assessments = None
    model_timeouts = 0
    pending_site_review = None
    resolver = WindowCapture(Win32CaptureBackend(), clock)
    stop = "time_budget"

    def enable_scout(target, frame_capture):
        return dict(target=target, **enable_auto_scout(
            collector, target, frame_capture, clock=clock, deadline=deadline,
            recapture=partial(capture_window, args, clock), clicker=DpiClicker()))

    try:
        for turn in range(first_turn, first_turn + args.turns):
            remaining = deadline - time.monotonic()
            if remaining < 5:
                break
            current = collector.samples()[-1]
            if post_feudal and current.game_s >= economy_end:
                break
            evidence = assess(collector.samples(), commands)
            if evidence["verified"] and not building_trial and not post_feudal:
                stop = "verified"
                break
            if building_trial and all(evidence["buildings"].get(kind, {}).get("verified")
                                      for kind in ("lumber_camp", "mill", "mining_camp")):
                stop = "all_dropoffs_verified"
                break
            observed = collector.request_view(timeout=min(3, remaining - 2))
            frame, image, _, _, _, captured = capture_window(args, clock, handle=game_window.handle if game_window else None)
            if game_window is None:
                game_window = captured.window
            elif not window_matches(game_window, captured.window):
                raise RuntimeError("Game window or client geometry changed")
            current = collector.samples()[-1]
            if (observed.camera, observed.zoom) != (current.camera, current.zoom):
                previous_error = "Camera moved between observation and capture; requesting a new view"
                continue
            samples = collector.samples() if map_actions else ()
            view = observe_turn(observed, image, samples, initial, commands,
                                feudal_trial=feudal_trial, map_actions=map_actions)
            if feudal_trial:
                economy_observation = describe_feudal_turn(view, samples, commands, action_failures,
                                                           previous_work_areas, pending_site_review, post_feudal=post_feudal, castle_trial=castle_trial,
                                                           action_feedback=action_feedback)
                if uncertain_cancel is not None:
                    if any(order["action"] == "train" and order["game_s"] > uncertain_cancel for order in commands):
                        uncertain_cancel = None
                    else:
                        economy_observation.production.pop("cancel_villager_target", None)
            raw_image, id_image = prepare_model_images(view, evidence, output, feudal_trial=feudal_trial,
                                                       building_trial=building_trial, map_actions=map_actions,
                                                       post_feudal=post_feudal, turn=turn, first_turn=first_turn)
            if feudal_trial:
                scout = next(iter(observed.records("scout")), None)
                if not post_feudal and auto_scout_result is None and scout is not None:
                    auto_scout_result = enable_scout(scout, captured)
                    append(log, dict(event="auto_scout", source="opening_setup", turn=turn,
                                     game_s=observed.game_s, result=auto_scout_result))
                    # The click may change the UI and unit positions. Always use a new frame for the model.
                    continue
                prompt, resource_views, cards = prepare_feudal_prompt(
                    view, economy_observation, evidence, commands, previous_error,
                    action_failures=action_failures, auto_scout_result=auto_scout_result, resource_views=resource_views,
                    search_intent=search_intent, pending_site_review=pending_site_review, food_plan=food_plan,
                    last_model_choice=last_model_choice, post_feudal=post_feudal, castle_trial=castle_trial, log=log, turn=turn,
                    knowledge_plan=knowledge_decision.plan, action_feedback=list(action_feedback),
                    decision_reasons=list(decision_reasons), pending_item=pending_item, samples=samples)
                last_model_choice = None
            elif building_trial:
                prompt = build_prompt(observed, commands, evidence, view.descriptions, previous_error,
                                      look_options=view.look_options, last_camera=view.last_camera,
                                      site_review=pending_site_review, action_feedback=list(action_feedback))
            else:
                prompt = smoke_prompt(observed, commands, evidence, initial, previous_error, view.descriptions,
                                      action_feedback=list(action_feedback))
            requested = time.monotonic()
            model_budget = min(args.model_seconds, deadline - requested - 2)
            if model_budget <= 0:
                break
            answer = None
            decision = None
            feedback = None
            try:
                images = (ModelImage("arena.png", "image/png", raw_image),
                          ModelImage("arena-ids.png", "image/png", id_image))
                if feudal_trial:
                    answer = knowledge_decision.ask(
                        model, images=images, prompt=prompt, cards=cards, deadline=requested + model_budget,
                        record=lambda event: append(log, dict(turn=turn, game_s=observed.game_s, **event)))
                else:
                    answer = model.ask(images=images, prompt=prompt, timeout_seconds=model_budget)
                model_timeouts = 0
                if isinstance(answer, dict) and answer.get("action") in TRACKED_ACTIONS:
                    feedback = partial(record_action_feedback, action_feedback, log, turn, frame.frame_id,
                                       observed, answer, partial(action_facts, answer))
                if post_feudal and collector.samples()[-1].game_s >= economy_end:
                    break
                if feudal_trial:
                    if isinstance(answer, dict):
                        last_model_choice = knowledge_choice(answer)
                    require_decision_action(answer)
                    remember_decision_reason(decision_reasons, answer, turn, observed.game_s)
                    item_update = update_pending_item(answer, pending_item, economy_observation.survey_sites)
                    if item_update is not None:
                        pending_item = item_update
                        append(log, dict(event="pending_item", turn=turn, game_s=observed.game_s, item=pending_item))
                    updated_plan = update_food_plan(answer, food_plan)
                    food_plan_changed = updated_plan is not None and updated_plan != food_plan
                    if updated_plan != food_plan:
                        food_plan = updated_plan
                        append(log, dict(event="food_plan", turn=turn, game_s=observed.game_s, plan=food_plan))
                    last_model_choice["food_plan_changed"] = food_plan_changed
                    decision = resolve_build_site(answer, view.targets, observed, view.capture_size,
                                                  economy_observation.work_areas, economy_observation.placements,
                                                  samples=samples)
                if decision is None:
                    decision = parse_decision(answer, view.targets, map_actions=map_actions, feudal=feudal_trial,
                                              castle=castle_trial,
                                              survey_sites=economy_observation.survey_sites if feudal_trial else (),
                                              farm_targets=economy_observation.farm_targets if feudal_trial else (),
                                              camera_steps=view.look_options)
                if decision.get("remaining_actors"):
                    decision["dispatch"] = partial_gather_dispatch(decision)
                if feudal_trial:
                    last_model_choice = knowledge_choice(answer, decision, food_plan_changed=food_plan_changed)
                    decision = retain_view_reason(decision, answer)
                    declared = update_resource_search_intent(answer, search_intent, observed.game_s)
                    if declared != search_intent:
                        search_intent = declared
                        append(log, dict(event="resource_search_intent", turn=turn, game_s=observed.game_s,
                                         intent=search_intent))
                if decision["action"] == "auto_scout":
                    if not (auto_scout_result and auto_scout_result["status"] == "sent_unconfirmed"
                            and auto_scout_result["target"] == decision["target"]):
                        auto_scout_result = enable_scout(decision["target"], captured)
                    append(log, dict(event="auto_scout", source="model", turn=turn, game_s=observed.game_s, answer=answer,
                                     decision=decision, result=auto_scout_result))
                    previous_error = None
                    continue
                if decision["action"] == "finish":
                    if not evidence["verified"]:
                        raise ValueError("伐木场的交付还未核实")
                    pending = pending_dropoffs(evidence, observed.game_s)
                    if pending:
                        raise ValueError("已开工建筑尚待施工或交付反馈：" + "、".join(pending))
                    assessments = decision["assessments"]
                    append(log, dict(turn=turn, game_s=observed.game_s, answer=answer, decision=decision))
                    stop = "extensions_assessed"
                    break
                if decision["action"] == "cancel_villager":
                    target = decision["target"]
                    if target != economy_observation.production.get("cancel_villager_target"):
                        raise ActionCheckError("villager_queue_unconfirmed", "本轮没有可确认的村民取消项。")
                    outcome = cancel_villager(collector, target, observed, captured, clock=clock, deadline=deadline,
                                              recapture=partial(capture_window, args, clock), clicker=DpiClicker())
                    current = collector.samples()[-1]
                    status = outcome["status"]
                    if status == "confirmed":
                        confirmed = dict(decision, game_s=outcome["game_s"], turn=turn)
                        commands.append(confirmed)
                        append(log, dict(event="cancel_villager_confirmed", turn=turn, command=confirmed))
                    elif status == "sent_unconfirmed":
                        uncertain_cancel = current.game_s
                    append(log, dict(turn=turn, game_s=observed.game_s, answer=answer, decision=decision,
                                     event="cancel_villager", result=outcome))
                    feedback(current=current, stage="receipt", decision=decision,
                             reason_code=outcome["reason"],
                             message={"confirmed": "已观察到一个村民训练项消失并退回食物。",
                                      "not_sent": "村民队列项无法复核，未发送取消。",
                                      "sent_unconfirmed": "已尝试取消，结果未确认，先复查队列。"}[status],
                             delivery=outcome.get("delivery", "sent" if status == "confirmed" else "not_sent"),
                             receipt_status={"confirmed": "accepted", "not_sent": "not_applicable",
                                             "sent_unconfirmed": "unknown"}[status])
                    continue
                current = collector.samples()[-1]
                if feudal_trial and decision["action"] == "build":
                    pending = pending_duplicate(current, collector.samples(), commands, decision)
                    if pending is not None:
                        append(log, dict(event="build_pending", turn=turn, game_s=current.game_s,
                                         decision=decision, placement=pending))
                        raise ActionCheckError("placement_pending", f"该村民的同点建造仍等地基（上次发送于游戏 {pending['last_sent_game_s']} 秒）")
                if decision["action"] in ("build", "camera", "scout"):
                    validate = lambda sample: map_command(decision, observed, sample, view.capture_size, samples=samples)
                else:
                    validate = lambda sample: command_from(decision, observed, sample)
                resource = resource_to_recheck(decision, observed)
                check_camp_footprint = decision["action"] == "build" and decision["building"] in EXTRA_OCCUPANCY_BUILDINGS
                if resource is not None or check_camp_footprint:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    current = collector.request_view(timeout=min(3, left), target=None if check_camp_footprint else resource)
                verb = validate(current)
                if decision["action"] == "build":
                    placements = economy_observation.placements if feudal_trial else ()
                    report = economy_observation.allocation["resource_report"] if feudal_trial else None
                    decision.update(site_context(decision, observed, view.capture_size, placements,
                                                 previous_review=pending_site_review))
                    review = build_site_review(decision, resource_report=report)
                    if review and review["requires_confirmation"]:
                        if needs_site_review(review, pending_site_review, answer.get("accept_site_tradeoff") is True):
                            if decision["building"] in BASE_BUILDINGS and not decision.get("site_grounding"):
                                alternative = better_base_site(decision, view.targets, observed, view.capture_size, placements)
                                if alternative is not None:
                                    review["alternative"] = alternative
                            pending_site_review = review
                            append(log, dict(event="build_site_review", turn=turn, game_s=observed.game_s,
                                             answer=answer, decision=decision, review=review))
                            blocked_by = review.get("blocked_by")
                            feedback(current=observed, stage="review", decision=decision,
                                     reason_code=blocked_by or "site_review_required",
                                     message=("当前只确认到少量散树，城镇中心已能就近交木。请先沿用城镇中心，"
                                              "确认成片树林后再考虑建伐木场。" if blocked_by
                                              else "建造待复核，指令未发送。"),
                                     details={"checks": review["checks"]})
                            previous_error = None
                            continue
                        decision["site_review_accepted"] = review["checks"]
                    elif review:
                        decision["site_advice"] = review["checks"]
                if decision["action"] == "camera":
                    decision["camera_before"] = list(observed.camera[:2])
            except (ValueError, RuntimeError, TimeoutError) as error:
                error_message = f"{type(error).__name__}: {error}"
                previous_error = error_message
                if feedback is not None:
                    stage = getattr(error, "stage", None) or ("parse" if decision is None else "preflight")
                    feedback(current=observed if decision is None else current,
                             stage=stage, decision=decision,
                             reason_code=getattr(error, "reason_code", "invalid_parameters" if decision is None
                                                 else "action_check_failed"), message=str(error),
                             details=getattr(error, "details", None))
                    previous_error = None
                elif feudal_trial and decision is not None:
                    record_action_failure(action_failures, log, turn, current.game_s, decision, "not_sent", str(error))
                    previous_error = None
                append(log, dict(turn=turn, frame=frame.frame_id, game_s=observed.game_s, answer=answer,
                                 elapsed_s=round(time.monotonic() - requested, 3), error=error_message))
                if getattr(error, "code", None) == "api_rejected":
                    stop = error_message
                    break
                if getattr(error, "code", None) == "model_timeout":
                    model_timeouts += 1
                    if model_timeouts >= 4:
                        stop = "model_timeout"
                        break
                continue
            append(log, dict(turn=turn, frame=frame.frame_id, game_s=observed.game_s, answer=answer,
                             elapsed_s=round(time.monotonic() - requested, 3), decision=decision))
            if verb is None:
                previous_error = None
                time.sleep(1)
                continue
            if time.monotonic() >= deadline:
                break
            with system_dpi_context():
                window = resolver.resolve(WindowSpec(handle=game_window.handle))
            if not window_matches(game_window, window):
                if feedback is not None:
                    feedback(current=current, stage="preflight", decision=decision, reason_code="window_changed",
                             message="游戏窗口状态发生变化，请求未发送。")
                raise RuntimeError(f"Game window changed before dispatch: "
                                   f"{game_window.client_origin}/{game_window.client_size} → "
                                   f"{window.client_origin}/{window.client_size}")
            farm_command = decision["action"] == "gather" and decision.get("resource") == "farm"
            check_again = farm_command or decision["action"] in ("train", "research_feudal", "research_castle")
            if check_again:
                current = collector.samples()[-1]
            if check_again or current.game_s <= observed.game_s or (current.camera, current.zoom) != (observed.camera, observed.zoom):
                # Game-time liveness matters more than elapsed wall time for ID-based actions.
                if current.game_s == observed.game_s:
                    try:
                        current = collector.wait(lambda sample: sample.game_s > observed.game_s, timeout=2)
                    except TimeoutError:
                        if feedback is not None:
                            feedback(current=current, stage="preflight", decision=decision, reason_code="game_clock_stalled",
                                     message="游戏时钟未推进，请求未发送。")
                            previous_error = None
                        else:
                            previous_error = "Game clock did not advance; no command sent"
                        continue
                if current.camera != observed.camera or current.zoom != observed.zoom:
                    if feedback is not None:
                        feedback(current=current, stage="preflight", decision=decision, reason_code="view_changed",
                                 message="推理期间镜头已变化，请求未发送。")
                        previous_error = None
                    else:
                        previous_error = "Camera moved during inference; no command sent"
                    continue
                try:
                    validate(current)
                except ValueError as error:
                    if feedback is not None:
                        feedback(current=current, stage="preflight", decision=decision,
                                 reason_code=getattr(error, "reason_code", "action_check_failed"), message=str(error),
                                 details=getattr(error, "details", None))
                        previous_error = None
                    elif feudal_trial:
                        record_action_failure(action_failures, log, turn, current.game_s, decision, "not_sent", str(error))
                        previous_error = None
                    else:
                        previous_error = str(error)
                    continue
            if time.monotonic() >= deadline:
                break
            if post_feudal and collector.samples()[-1].game_s >= economy_end:
                break
            if decision["action"] == "scout":
                decision["start"] = list(current.entities[decision["target"]]["position"][:2])
            sequence += 1
            previous_error = dispatch_command(args.profile, output, collector, sequence, verb, decision, view,
                                              turn=turn, log=log, commands=commands, action_failures=action_failures,
                                              feudal_trial=feudal_trial, feedback=feedback)
            if decision["action"] == "build":
                pending_site_review = None
        else:
            stop = "turn_budget"
    except Exception as error:
        stop = f"{type(error).__name__}: {error}"

    samples = collector.samples()
    current = samples[-1]
    evidence = (evaluate_economy(samples, commands, economy_start, args.post_feudal_game_seconds)
                if post_feudal else assess(samples, commands))
    completed = evidence["run_status"] == "completed" if post_feudal else evidence["verified"]
    if completed and game_window is not None:
        try:
            _, final_image, *_ = capture_window(args, clock, handle=game_window.handle)
            final_image.save(output / ("post-feudal-final.jpg" if post_feudal else "verified.jpg"), quality=85)
        except Exception as error:
            append(log, {"final_screenshot_error": str(error)})
        if post_feudal:
            stop = "post_feudal_complete"
        elif not building_trial:
            stop = "verified"
    trial = "post_feudal" if post_feudal else "castle" if castle_trial else "feudal" if feudal_trial else "build_dropoffs" if building_trial else "opening"
    return dict(status=stop, evidence=evidence, commands=commands, trial=trial, scene=OPENING_SCENES[args.map],
                assessments=assessments,
                initial=asdict(initial_snapshot), final=asdict(current), sample_count=len(samples))


def run(args, *, model_factory=None):
    if not getattr(args, "confirm_offline_single_player", False):
        raise ValueError("XS live execution requires offline single-player confirmation")
    continue_economy = getattr(args, "post_feudal_game_seconds", None) is not None
    if continue_economy and (not args.resume or not args.feudal or args.post_feudal_game_seconds <= 0):
        raise ValueError("Post-Feudal economy requires a resumed Feudal trial and a positive duration")
    if model_factory is None:
        from aoe2_pilot.providers import create_model

        model_factory = partial(create_model, provider=getattr(args, "provider", "deepseek"),
                                api_base_url=getattr(args, "api_base_url", None),
                                model=getattr(args, "model", None), effort=args.effort)
    model = model_factory()

    if args.resume:
        (token, confirmed, history, first_turn, commands, last_model_choice,
         auto_scout_result, resource_views, search_intent, food_plan, previous_work_areas,
         knowledge_plan, recent_action_feedback, recent_decision_reasons, pending_item) = resume_history(args)
        if continue_economy and history[-1].age < 1:
            raise ValueError("The recorded match has not reached Feudal Age yet")
    else:
        args.output.mkdir(parents=True, exist_ok=False)
        token = prepared_token(args.profile)
        confirmed, history, first_turn, commands, last_model_choice = None, [], 1, [], None
        auto_scout_result = None
        resource_views = ()
        search_intent = None
        food_plan = None
        knowledge_plan = None
        previous_work_areas = None
        recent_action_feedback = ()
        recent_decision_reasons = ()
        pending_item = None

    try:
        model.prepare()
        with Collector(args.profile, token, args.output / "telemetry.jsonl", history,
                       scene=OPENING_SCENES[args.map]) as collector:
            if confirmed:
                latest = collector.wait(lambda sample: sample.game_s > history[-1].game_s
                                        and sample.receipt == confirmed, timeout=args.listen_wait)
                if latest.civ != history[0].civ:
                    raise ValueError("Cannot resume a different player or civilization")
                first = history[0]
                append(args.output / "actions.jsonl", dict(event="resumed", game_s=latest.game_s,
                                                          last_sequence=confirmed["sequence"]))
            else:
                first = collector.wait(lambda sample: sample.civ > 0, timeout=args.listen_wait)
            initial = starting_workers(first, feudal=args.feudal, expected_civ=args.civ_id)
            if getattr(args, "castle", False) and (first.age not in (0, 1) or first.castle_state is None):
                raise ValueError("Castle objective needs Dark or Feudal Age and the updated XS map script")
            economy_start = None
            if continue_economy:
                last_game_s = collector.samples()[-1].game_s
                economy_start = collector.wait(lambda sample: sample.game_s > last_game_s,
                                               timeout=args.listen_wait).game_s
                last_model_choice = food_plan = knowledge_plan = None
                append(args.output / "actions.jsonl", dict(event="post_feudal_start", game_s=economy_start,
                                                          duration_game_s=args.post_feudal_game_seconds))
            result = play(args, collector, model, first, time.monotonic() + args.seconds, initial=initial,
                          sequence=confirmed["sequence"] if confirmed else 0, first_turn=first_turn,
                          commands=commands, last_model_choice=last_model_choice, auto_scout_result=auto_scout_result,
                          resource_views=resource_views, search_intent=search_intent, food_plan=food_plan,
                          previous_work_areas=previous_work_areas, economy_start=economy_start,
                          knowledge_plan=knowledge_plan, recent_action_feedback=recent_action_feedback,
                          recent_decision_reasons=recent_decision_reasons, pending_item=pending_item)
    except Exception as error:
        evidence = (dict(run_status="incomplete", goal_status="unverified") if continue_economy
                    else {"verified": False})
        result = {"status": f"{type(error).__name__}: {error}", "evidence": evidence}
    finally:
        model.close()
    result["token"] = token
    if continue_economy:
        output_name = "post-feudal-result.json"
    else:
        output_name = "resume-error.json" if args.resume and "trial" not in result else "result.json"
    (args.output / output_name).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "status": result["status"],
                      "evidence": result["evidence"]}, ensure_ascii=True))
    evidence = result["evidence"]
    completed = evidence["run_status"] == "completed" if continue_economy else evidence["verified"]
    return 0 if completed else 1
