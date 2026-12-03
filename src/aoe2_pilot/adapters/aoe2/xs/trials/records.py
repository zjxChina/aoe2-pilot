"""Read, validate and replay journals from an AoE2 XS session."""

from collections import Counter, defaultdict, deque
from decimal import Decimal, InvalidOperation
import json

from .build_evidence import evaluate_build
from ..bridge.installer import OPENING_SCENES
from ..bridge.xs_bridge import ACCEPTED_CODES, MAGIC, PACKET, Snapshot, command_path
from .smoke_trial import evaluate
from ..observation.work_area import WORK_AREAS
from ..observation.economy_knowledge import knowledge_choice
from .task_profiles import TASK_PROFILES, selected_task_profile
from ..observation.game_observation import VIEW_HISTORY_LIMIT, remember_decision_reason
from ..observation.production import training_intent


def append(path, fields):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(fields, ensure_ascii=False) + "\n")


def model_usage_summary(path):
    if not path.exists():
        return None
    totals = Counter()
    costs = defaultdict(Decimal)
    request_count = with_usage = with_cache_counts = hit = miss = 0
    with_estimate = 0
    with path.open(encoding="utf-8") as journal:
        for line in journal:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") != "model_usage":
                continue
            request_count += 1
            usage = row["usage"]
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


def trial_records(output):
    samples = []
    for line in (output / "telemetry.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        record["entities"] = {int(ident): entity for ident, entity in record["entities"].items()}
        for key in ("scout_berries", "owned_livestock", "military"):
            record[key] = {int(ident): entity for ident, entity in record.get(key, {}).items()}
        samples.append(Snapshot(**record))
    events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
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
    return samples, events, commands


def staffing_review_history(events):
    """Recover the last staffing checkpoint and deliveries recorded after it."""
    delivered = []
    for row in reversed(events):
        if "staffing_review_state" in row:
            return row["staffing_review_state"], delivered
        if row.get("event") == "staffing_review_delivered":
            delivered.extend(row["notice_ids"])
    return None, ()


def uses_castle_recruitment(recorded, events):
    from .army_goal import CASTLE_RECRUITMENT

    scope = (recorded.get("evidence") or {}).get("training_scope")
    if scope is None:
        scope = next((row["army_progress"]["training_scope"] for row in reversed(events)
                      if "training_scope" in row.get("army_progress", {})), None)
    return scope == CASTLE_RECRUITMENT


def resume_history(args):
    history, events, commands = trial_records(args.output)
    scene = OPENING_SCENES[args.map]
    magic, token, sent, *_ = PACKET.unpack(command_path(args.profile, scene).read_bytes())
    last_receipt = history[-1].receipt
    confirmed = next((event["receipt"] for event in reversed(events) if "receipt" in event), None)
    if magic != MAGIC or last_receipt != confirmed or not confirmed or confirmed["sequence"] != sent:
        raise ValueError("Cannot resume: last recorded receipt does not match the current command")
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
    next_turn = max(event["turn"] for event in events if "turn" in event) + 1
    last_observation = next((event for event in reversed(events)
                             if event.get("event") in ("food_observation", "task_observation")), {})
    auto_scout_result = next((event["result"] for event in reversed(events) if event.get("event") == "auto_scout"), None)
    if auto_scout_result and auto_scout_result["status"] == "not_sent":
        auto_scout_result = None
    search = last_observation.get("resource_search")
    resource_views = [*search["other_recent_views"], search["current"]] if search else ()
    search_intent = next((event["intent"] for event in reversed(events)
                          if event.get("event") == "resource_search_intent"), None)
    food_plan = next((event["plan"] for event in reversed(events) if event.get("event") == "food_plan"), None)
    pending_event = next((event for event in reversed(events)
                          if event.get("event") in ("pending_items", "pending_item")), {})
    pending_items = pending_event.get("items", {})
    legacy_item = pending_event.get("item")
    if legacy_item and legacy_item["status"] in ("active", "deferred"):
        pending_items = {f"P{pending_event['turn']}-1": legacy_item}
    knowledge_plan = next((event["plan"] for event in reversed(events)
                           if event.get("event") in ("knowledge_lookup", "knowledge_plan_closed")), None)
    previous_work_areas = {resource: next((event[f"{resource}_area"] for event in reversed(events)
                                          if event.get(f"{resource}_area")), None)
                           for resource in WORK_AREAS}
    last_answer = next((event for event in reversed(events) if isinstance(event.get("answer"), dict)), None)
    last_model_choice = None
    if last_answer:
        changed = any(event.get("event") == "food_plan" and event.get("turn") == last_answer["turn"]
                      and event["plan"] is not None for event in events)
        last_model_choice = [knowledge_choice(event["answer"], event.get("decision"), food_plan_changed=changed)
                             for event in events if event.get("turn") == last_answer["turn"]
                             and isinstance(event.get("answer"), dict)
                             and event.get("event") not in ("build_pending", "build_site_review")]
    action_feedback = [{key: value for key, value in event.items() if key != "event"}
                       for event in events if event.get("event") == "action_feedback"][-6:]
    decision_reasons = deque(maxlen=VIEW_HISTORY_LIMIT)
    for event in events:
        if isinstance(event.get("answer"), dict) and event.get("event") not in ("build_pending", "build_site_review"):
            remember_decision_reason(decision_reasons, event["answer"], event["turn"], event["game_s"],
                                     action_id=event.get("action_id"))
    return (token, confirmed, history, next_turn, commands, last_model_choice,
            auto_scout_result, resource_views, search_intent, food_plan, previous_work_areas, knowledge_plan,
            action_feedback, decision_reasons, pending_items, pending_event.get("feedback", ()),
            staffing_review_history(events), uses_castle_recruitment(recorded, events))


def audit(output, build_dropoffs=False, feudal=False, *, castle=False, first_army=False, task_mode=False):
    samples, events, commands = trial_records(output)
    report = output / "result.json"
    recorded = (json.loads(report.read_text(encoding="utf-8"))
                if (feudal or first_army or task_mode) and report.exists() else {})
    if task_mode or (feudal and recorded.get("trial") == "task"):
        from .task_mode import evaluate_tasks

        profile = next((profile for map_name, profile in TASK_PROFILES.items()
                        if OPENING_SCENES[map_name] == recorded.get("scene")), None)
        if profile is None:
            raise ValueError("The run report does not identify a supported task scene")
        outcome = next((row["result"] for row in reversed(events) if row.get("event") == "task_result_observed"), None)
        evidence = evaluate_tasks(profile, samples, commands, scenario_result=outcome)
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
