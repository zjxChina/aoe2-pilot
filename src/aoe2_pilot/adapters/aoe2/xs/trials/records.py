"""Read, validate and replay journals from an AoE2 XS session."""

from collections import Counter, defaultdict, deque
from dataclasses import replace
from decimal import Decimal, InvalidOperation
import json
import struct

from ..actions.action_feedback import action_feedback_entry, action_outcome
from .build_evidence import evaluate_build
from ..bridge.installer import OPENING_SCENES
from ..bridge.xs_bridge import (
    ACCEPTED_CODES, END, MAGIC, MINERAL_QUANTITY_FIELDS, PACKET, Snapshot, command_path, encode_command, receipt_matches,
)
from .smoke_trial import evaluate
from ..observation.work_area import WORK_AREAS
from ..observation.economy_knowledge import knowledge_choice
from ..observation.gather_after import normalize_saved_gather
from ..observation.pending_item import OPEN_STATUSES, PENDING_ITEMS_SCHEMA, settle_pending_actions, valid_planned_buildings
from ..observation.review_condition import conflicting_step_condition, legacy_review, read_review_if
from .task_profiles import TASK_PROFILES, selected_task_profile
from ..observation.game_observation import VIEW_HISTORY_LIMIT, remember_decision_reason, valid_search_kind
from ..observation.production import training_intent
from ..observation.site_review import site_review_key
from ..observation.task_build_feedback import build_feedback_history


def append(path, fields):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(fields, ensure_ascii=False) + "\n")


def model_usage_summary(path):
    if not path.exists():
        return None

    def events():
        with path.open(encoding="utf-8") as journal:
            for line in journal:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue

    return summarize_model_usage(events())


def summarize_model_usage(events):
    """Aggregate logged requests, including retries and attempts before a resume."""
    totals = Counter()
    costs = defaultdict(Decimal)
    request_count = with_usage = with_cache_counts = hit = miss = 0
    with_estimate = 0
    for row in events:
        if row.get("event") != "model_usage":
            continue
        request_count += 1
        usage = row.get("usage") or {}
        if usage:
            with_usage += 1
            totals.update(usage)
        if "prompt_cache_hit_tokens" in usage and "prompt_cache_miss_tokens" in usage:
            with_cache_counts += 1
            hit += usage["prompt_cache_hit_tokens"]
            miss += usage["prompt_cache_miss_tokens"]
        estimate = row.get("estimated_cost")
        if estimate:
            try:
                amount = Decimal(estimate["amount"])
            except (InvalidOperation, KeyError, TypeError, ValueError):
                continue
            if amount.is_finite() and amount >= 0 and estimate.get("currency") in ("CNY", "USD"):
                costs[estimate["currency"]] += amount
                with_estimate += 1
    if not request_count:
        return None
    return dict(requests=request_count, responses_with_usage=with_usage, responses_with_cache_counts=with_cache_counts,
                tokens=dict(totals), input_cache_hit_rate=hit / (hit + miss) if hit + miss else None,
                estimated_costs={currency: format(amount, "f") for currency, amount in costs.items()},
                responses_with_estimated_cost=with_estimate, requests_without_cost_estimate=request_count - with_estimate)


def recorded_snapshot(record):
    """Restore numeric entity keys from a decoded telemetry row or an offline fixture."""
    record = dict(record)
    record["entities"] = {int(ident): entity for ident, entity in record["entities"].items()}
    for key in ("scout_berries", "owned_livestock", "military", "rally_points", "resource_positions"):
        record[key] = {int(ident): entity for ident, entity in record.get(key, {}).items()}
    if record.get("backend") == "aoe2control":
        for row in record["entities"].values():
            kind = row["kind"]
            if kind in MINERAL_QUANTITY_FIELDS and kind in row:
                row[MINERAL_QUANTITY_FIELDS[kind]] = row[kind]
            if kind == "town_center" and "villager_queue_count" in row and "queued_units" not in record:
                record["queued_units"] = {"villager": row["villager_queue_count"]}
    return Snapshot(**record)


def trial_records(output):
    samples = [recorded_snapshot(json.loads(line))
               for line in (output / "telemetry.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
    return samples, events, recorded_commands(events)


def recorded_commands(events):
    commands = [dict(event["command"], turn=event["turn"]) for event in events
                if (event.get("receipt", {}).get("code") in ACCEPTED_CODES
                    or event.get("event") == "cancel_villager_confirmed")]
    train_answers = {event["action_id"]: event["answer"] for event in events
                     if event.get("action_id") and isinstance(event.get("answer"), dict)
                     and event["answer"].get("action") == "train"}
    for order in commands:
        if order["action"] == "train" and not order.get("training_intent"):
            intent = training_intent(train_answers.get(order.get("action_id"), {}))
            if intent:
                order["training_intent"] = intent
    return commands


def staffing_review_history(events):
    """Apply the latest model plan and deliveries since the last observation."""
    delivered = []
    updates = {}
    for row in reversed(events):
        if "staffing_review_state" in row:
            return {**row["staffing_review_state"], **updates}, delivered
        if row.get("event") == "staffing_targets":
            updates.setdefault("staffing_plan", row["staffing_plan"])
        if row.get("event") == "staffing_review_delivered":
            delivered.extend(row["notice_ids"])
    return updates or None, delivered


def last_task_panel(events):
    return next((row["panel"] for row in reversed(events) if row.get("event") == "task_panel_read"), {})


def legacy_food_item(events):
    """Read the separate food plan from journals written before unified items."""
    plan = due_since = issue = None
    for event in events:
        kind = event.get("event")
        if kind in ("food_plan", "post_feudal_start"):
            plan, due_since, issue = event.get("plan"), None, None
        elif kind == "food_plan_review" and plan is not None and due_since is None and event["status"] == "met":
            due_since = event["turn"]
        elif kind == "food_plan_update_feedback":
            issue = event["issue"]
    if not isinstance(plan, dict) or not all(isinstance(plan.get(key), str) and plan[key].strip()
                                             for key in ("purpose", "next_step")):
        return None, None
    condition = read_review_if(plan.get("review_if"), allow_legacy_text=True)
    if condition is None and isinstance(text := plan.get("review_when"), str) and text.strip():
        condition = legacy_review(text.strip()[:120])
    if condition is None:
        return None, None
    item = dict(status="deferred", purpose=plan["purpose"].strip()[:120], next_step=plan["next_step"].strip()[:160],
                review_if=condition)
    if due_since is not None:
        item["review_due_since"] = due_since
    if valid_planned_buildings(plan.get("planned_buildings")):
        item["planned_buildings"] = plan["planned_buildings"]
    return item, issue or conflicting_step_condition(item)


def pending_items_history(events):
    index = next((index for index in range(len(events) - 1, -1, -1)
                  if events[index].get("event") in ("pending_items", "pending_item")), None)
    checkpoint = events[index] if index is not None else {}
    items = {ident: normalize_saved_gather(item) for ident, item in checkpoint.get("items", {}).items()}
    feedback = list(checkpoint.get("feedback", ()))
    version = checkpoint.get("schema_version", 1)
    if version >= 2:
        subsequent = events[index + 1:]
        gather_events = [row for row in subsequent if (row.get("command") or {}).get("action") == "gather"]
        items = settle_pending_actions(items, pending_journal_outcomes(subsequent),
                                       commands=recorded_commands(gather_events),
                                       feedback=(row for row in subsequent if row.get("event") == "action_feedback"))
    else:
        if (item := checkpoint.get("item")) and item["status"] in OPEN_STATUSES:
            items[f"P{checkpoint['turn']}-1"] = item
        legacy, issue = legacy_food_item(events)
        if legacy is not None:
            matches = [ident for ident, item in items.items()
                       if item["purpose"] == legacy["purpose"] and item["next_step"] == legacy["next_step"]
                       and "review_if" not in item and "planned_buildings" not in item]
            # Preserve both items if the old journal did not identify the owner of the condition.
            ident = matches[0] if len(matches) == 1 else "legacy-food-plan"
            items[ident] = dict(legacy, **items.get(ident, {}))
            if issue:
                feedback.append(dict(id=ident, status="review_needed", reason=issue))
    if version < PENDING_ITEMS_SCHEMA:
        adopt_legacy_search(events, items, feedback)
    return items, feedback


def adopt_legacy_search(events, items, feedback):
    intent = next((row.get("intent") for row in reversed(events) if row.get("event") == "resource_search_intent"), None)
    resource = (intent or {}).get("resource")
    if valid_search_kind(resource) and all(item.get("search_for") != resource for item in items.values()):
        ident = "legacy-resource-search"
        items[ident] = dict(status="deferred", purpose="回查旧记录中的资源搜索", next_step="确认这项搜索是否仍需要继续",
                            search_for=resource)
        feedback.append(dict(id=ident, status="review_needed", reason="旧搜索已带入待办，待你确认是否继续。"))


def pending_journal_outcomes(events):
    """Recover any recorded receipt written after the last item checkpoint."""
    outcomes = {}
    for row in events:
        command = row.get("command") or {}
        if "receipt" in row and (ident := command.get("action_id")):
            outcomes[ident] = action_outcome(dict(command, code=row["receipt"]["code"]))
        if row.get("event") == "action_feedback" and (ident := row.get("action_id")):
            outcomes[ident] = action_outcome(row)
    return outcomes


def site_review_history(events):
    """Restore unconsumed reviews and apply recorded replacements and invalidations in order."""
    reviews = {}
    for row in events:
        kind = row.get("event")
        if kind == "build_site_review":
            review = row["review"]
            key = site_review_key(review)
            replaced_point = row.get("replaced_point") or review["point"]
            reviews.pop((key[0], tuple(replaced_point)), None)
            reviews[key] = review
        elif kind == "site_review_invalidated":
            key = site_review_key(row)
            if key in reviews and reviews[key].get("observed_game_s") == row.get("replaces_game_s"):
                reviews.pop(key)
        elif row.get("receipt", {}).get("code") in ACCEPTED_CODES:
            command = row.get("command") or {}
            if command.get("action") == "build" and command.get("point") is not None:
                reference = command.get("site_review_reference")
                key = site_review_key(reference or command)
                if reference is None or reviews.get(key, {}).get("observed_game_s") == reference.get("observed_game_s"):
                    reviews.pop(key, None)
    return reviews


def uses_castle_recruitment(recorded, events):
    from .army_goal import CASTLE_RECRUITMENT

    scope = (recorded.get("evidence") or {}).get("training_scope")
    if scope is None:
        scope = next((row["army_progress"]["training_scope"] for row in reversed(events)
                      if "training_scope" in row.get("army_progress", {})), None)
    return scope == CASTLE_RECRUITMENT


def cancellation_pending(game_s, commands):
    return game_s is not None and not any(order["action"] == "train" and order["game_s"] > game_s for order in commands)


def unconfirmed_cancellation(events, commands):
    for row in reversed(events):
        if (row.get("event") in (None, "action_feedback") and row.get("action") == "cancel_villager"
                and row.get("receipt_status") == "unknown" and row.get("delivery") != "not_sent"):
            game_s = row.get("game_s")
        elif row.get("event") == "cancel_villager" and row.get("result", {}).get("status") == "sent_unconfirmed":
            game_s = row.get("result_game_s", row.get("game_s"))
        else:
            continue
        if game_s is not None:
            return game_s if cancellation_pending(game_s, commands) else None
    return None


def late_receipt_entry(history, events, commands, mailbox, token, sequence, verb, target, confirmed):
    """Recover one durable receipt for the exact command still in the mailbox."""
    from ..actions.command_dispatch import acknowledged_command
    from ..observation.action_evidence import action_facts

    receipt = history[-1].receipt
    if (not receipt_matches(receipt, sequence, verb, target)
            or (confirmed is not None and confirmed["sequence"] >= sequence)):
        return None
    submissions = [row for row in events if row.get("submitted") is True and row.get("sequence") == sequence]
    if len(submissions) != 1:
        return None
    submission = submissions[0]
    decision = submission.get("command") or {}
    ident = decision.get("action_id")
    if not isinstance(ident, str) or not ident or submission.get("verb", verb) != verb:
        return None
    if any(row is not submission and row.get("submitted") is True and (row.get("command") or {}).get("action_id") == ident
           for row in events):
        return None
    try:
        if encode_command(token, sequence, verb, decision) != mailbox:
            return None
    except (KeyError, TypeError, ValueError, OverflowError, struct.error):
        return None
    turn = submission["turn"]
    original = next((row for row in reversed(events) if row.get("action_id") == ident and row.get("turn") == turn
                     and isinstance(row.get("answer"), dict)), {})
    observed_at = submission.get("observation_game_s", original.get("game_s"))
    request = submission.get("view_request")
    if observed_at is not None and observed_at > receipt["game_s"]:
        return None
    receipt_frame = next((sample for sample in history if sample.receipt == receipt and sample.game_s >= receipt["game_s"]), None)
    if receipt_frame is None:
        return None
    observed = next((sample for sample in reversed(history) if sample.game_s == observed_at
                     and (request is None or sample.view_request == request)), None)
    command, response = acknowledged_command(decision, receipt_frame, turn, commands,
                                             work_reassignment=submission.get("work_reassignment"))
    feedback = action_feedback_entry(turn, original.get("frame"), observed, original.get("answer") or decision,
                                     action_facts, action_id=ident, **response)
    # A single journal entry updates accepted commands, pending items, reviews and recent feedback.
    return dict(event="action_feedback", recovered=True, receipt=receipt, command=command, **feedback)


def resume_history(args):
    history, events, commands = trial_records(args.output)
    scene = OPENING_SCENES[args.map]
    unknown_receipt = "Cannot resume: last recorded receipt does not match the current command"
    mailbox = command_path(args.profile, scene).read_bytes()
    try:
        magic, token, sent, verb, target, *_, end = PACKET.unpack(mailbox)
    except struct.error as error:
        raise ValueError(unknown_receipt) from error
    if magic != MAGIC or end != END or token <= 0 or sent <= 0 or not history:
        raise ValueError(unknown_receipt)
    result_path = args.output / "result.json"
    recorded = json.loads(result_path.read_text(encoding="utf-8"))
    expected_trial = ("first_army" if getattr(args, "first_army", False) else "castle" if getattr(args, "castle", False)
                      else "feudal" if args.feudal else "build_dropoffs")
    trial_names = {expected_trial}
    if selected_task_profile(args) is not None:
        trial_names = {"task", "feudal"} if args.map == "early-economy" else {"task"}
    if (recorded.get("trial") not in trial_names
            or recorded.get("token", token) != token
            or recorded.get("scene", OPENING_SCENES["arena"]) != scene):
        raise ValueError("Cannot resume a different trial, map or token")
    confirmed = next((event["receipt"] for event in reversed(events) if "receipt" in event), None)
    if confirmed != history[-1].receipt or not receipt_matches(confirmed, sent, verb, target):
        if recorded.get("token") != token:
            raise ValueError(unknown_receipt)
        recovered = late_receipt_entry(history, events, commands, mailbox, token, sent, verb, target, confirmed)
        if recovered is None:
            raise ValueError(unknown_receipt)
        append(args.output / "actions.jsonl", recovered)
        confirmed = recovered["receipt"]
        events.append(recovered)
        commands = recorded_commands(events)
    next_turn = max(event["turn"] for event in events if "turn" in event) + 1
    last_observation = next((event for event in reversed(events)
                             if event.get("event") in ("food_observation", "task_observation")), {})
    auto_scout_result = next((event["result"] for event in reversed(events) if event.get("event") == "auto_scout"), None)
    if auto_scout_result and auto_scout_result["status"] == "not_sent":
        auto_scout_result = None
    search = last_observation.get("resource_search")
    resource_views = [*search["other_recent_views"], search["current"]] if search else ()
    pending_items, pending_feedback = pending_items_history(events)
    knowledge_plan = next((event["plan"] for event in reversed(events)
                           if event.get("event") in ("knowledge_lookup", "knowledge_plan_closed")), None)
    previous_work_areas = {resource: next((event[f"{resource}_area"] for event in reversed(events)
                                          if event.get(f"{resource}_area")), None)
                           for resource in WORK_AREAS}
    last_answer = next((event for event in reversed(events) if isinstance(event.get("answer"), dict)), None)
    last_model_choice = None
    if last_answer:
        last_model_choice = [knowledge_choice(event["answer"], event.get("decision"))
                             for event in events if event.get("turn") == last_answer["turn"]
                             and isinstance(event.get("answer"), dict)
                             and event.get("event") not in ("build_pending", "build_site_review")]
    feedback_events = [event for event in events if event.get("event") == "action_feedback"]
    action_feedback = [{key: value for key, value in event.items() if key not in ("event", "receipt", "command", "recovered")}
                       for event in feedback_events[-6:]]
    decision_reasons = deque(maxlen=VIEW_HISTORY_LIMIT)
    for event in events:
        if isinstance(event.get("answer"), dict) and event.get("event") not in ("build_pending", "build_site_review"):
            remember_decision_reason(decision_reasons, event["answer"], event["turn"], event["game_s"],
                                     action_id=event.get("action_id"))
    return (token, confirmed, history, next_turn, commands, last_model_choice,
            auto_scout_result, resource_views, site_review_history(events), previous_work_areas, knowledge_plan,
            action_feedback, decision_reasons, pending_items, pending_feedback,
            staffing_review_history(events), uses_castle_recruitment(recorded, events), last_task_panel(events),
            build_feedback_history(events), unconfirmed_cancellation(events, commands))


def audit(output, build_dropoffs=False, feudal=False, *, castle=False, first_army=False, task_mode=False):
    samples, events, commands = trial_records(output)
    report = output / "result.json"
    recorded = (json.loads(report.read_text(encoding="utf-8"))
                if (feudal or first_army or task_mode) and report.exists() else {})
    if task_mode or (feudal and recorded.get("trial") == "task"):
        from ..observation.task_observation import read_task_panel
        from ..observation.task_result import replay_task_result
        from .task_mode import evaluate_tasks

        profile = next((profile for map_name, profile in TASK_PROFILES.items()
                        if OPENING_SCENES.get(map_name, map_name) == recorded.get("scene")), None)
        if profile is None:
            raise ValueError("The run report does not identify a supported task scene")
        recorded_progress = recorded.get("evidence", {}).get("task_progress") or {}
        medal = recorded.get("task_medal") or (recorded_progress.get("medal_target") or {}).get("tier")
        if medal in dict(profile.medal_deadlines):
            profile = replace(profile, target_medal=medal)
        recorded_outcome = next((row["result"] for row in reversed(events)
                                 if row.get("event") == "task_result_observed"), None)
        outcome = replay_task_result(output, recorded_outcome)
        panel = last_task_panel(events)
        if panel:
            panel = read_task_panel(profile, {"screen_tasks": panel["rows"]}, panel["game_s"],
                                    green_strikes=panel.get("screen_green_strikes")) or panel
        screen_mode = panel or recorded_progress.get("source") in {"screen_with_xs", "screen_with_aoe2control"}
        evidence = evaluate_tasks(profile, samples, commands, scenario_result=outcome, panel=panel if screen_mode else None)
    elif first_army:
        from .army_goal import evaluate_army

        evidence = evaluate_army(samples, commands, after_castle=uses_castle_recruitment(recorded, events))
    elif castle:
        from .castle_goal import evaluate_castle
        evidence = evaluate_castle(samples, commands)
    elif feudal and recorded.get("scene") == OPENING_SCENES["early-economy"]:
        from .early_economy import evaluate_early_economy
        evidence = evaluate_early_economy(samples, commands)
    elif feudal:
        from .feudal_goal import evaluate_feudal
        evidence = evaluate_feudal(samples, commands)
    elif build_dropoffs:
        evidence = evaluate_build(samples, commands)
    else:
        evidence = evaluate(samples, commands, set(samples[0].records("worker")))
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence["verified"] else 1
