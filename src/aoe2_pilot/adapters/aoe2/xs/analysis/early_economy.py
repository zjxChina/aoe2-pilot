"""Rebuild selected decision rounds with the live observation and read-only action tools."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from ..actions.action_feedback import action_feedback_entry
from ..observation.action_evidence import action_facts
from ..observation.staffing_balance import assigned_workers
from ..observation.staffing_review import StaffingReview
from ..observation.turn_observation import describe_feudal_turn, observe_turn, prepare_opening_prompt
from ..runtime.batch_preview import batch_preview
from ..trials.early_economy import EARLY_ECONOMY
from ..trials.task_mode import actions_for_tasks, matched_tasks


def selection_facts(check):
    options = dict(check["options"])
    if tool := options.pop("tool", None):
        options["assign_farms"] = "assign_farms" in tool
    return dict(check, options=options)


def observation_facts(record, prompt):
    """Compare decision facts, not the wording, serialized prompt or elapsed time."""
    allocation = record["resource_allocation"]
    staffing = allocation["staffing"]
    production = record["town_center_production"]
    food = record["food_tradeoffs"]["food"]
    farm = staffing["farm_jobs"].get("new_farm", {})
    facts = dict(
        assigned={key: len(ids) for key, ids in assigned_workers(allocation).items()},
        idle=sorted(staffing["idle_ids"]),
        sources=food["current_sources"], food=food["stock"],
        income=food["observed_income_by_source"], spending=food["observed_spending"],
        unconfirmed=allocation["resources"]["food"].get("orders_without_confirmed_cost", {}),
        research=(record.get("research_queue") or {}).get("state"),
        wood=allocation["resources"]["wood"]["stock"],
        open_farms=record["farm_targets"], farm_sites=farm.get("dropoff_sites", []),
        population_room=production["population_room"],
        pending_births=production["accepted_pending_birth_at_least"],
        task_orders=record["task_training_progress"].get("villagers", {}).get("remaining_after_accepted_orders"),
        houses_in_progress=[h["tag"] for h in production["houses_under_construction"]],
        remaining=record["task_progress"]["remaining_tasks"],
    )
    comparison = allocation["comparison"]
    if plan := comparison.get("staffing_plan"):
        target = plan["resources"]["food"]
        jobs = target.get("jobs", {})
        facts["food_plan"] = dict(
            target=target["target"], assigned=target["assigned"], gap=target["gap"],
            gather=jobs.get("gather_targets", []), recheck=jobs.get("recheck_actions", []),
            affordable=jobs.get("new_farm", {}).get("affordable_by_wood"),
            candidates={job: group["worker_ids"] for job, group in jobs.get("farm_candidates", {}).items()},
            shown='"staffing_plan"' in prompt,
        )
    if change := comparison.get("staffing_change"):
        facts["change"] = change
    checks = [selection_facts(row["staffing_check"]) for row in record["action_summary"] if "staffing_check" in row]
    if checks or '"staffing_check"' in prompt:
        facts["follow_up"] = dict(checks=checks, shown='"staffing_check"' in prompt)
    return facts


def action_facts_for_report(row):
    """Preserve pair-level failures, resolved objects, assignments and queue boundaries."""
    result = {key: row[key] for key in ("action", "status", "reason_code", "matched_tasks", "resolved",
                                        "actor", "farm", "prerequisite_actions", "ignored_dependencies")
              if key in row}
    for key in ("resource_worker_delta_if_applied", "pending_villagers_added", "timing"):
        if key in row.get("workforce_change", {}):
            result[key] = row["workforce_change"][key]
    if "children" in row:
        result["children"] = [action_facts_for_report(child) for child in row["children"]]
    details = row.get("details", {})
    if "staffing_check" in details:
        result["staffing_check"] = selection_facts(details["staffing_check"])
    for key in ("camera_action", "scout_action", "resource_options", "current_site_targets",
                "redundant_dropoff", "selected_site", "can_bind_lumber_camp"):
        if key in details:
            result[key] = details[key]
    return result


def preview(actions, view, context, history, orders, record, plan, panel):
    allowed = actions_for_tasks(EARLY_ECONOMY, record["task_progress"]["remaining_tasks"],
                                training_progress=record["task_training_progress"])
    result = batch_preview(dict(actions=actions), view, context, history, orders, turn=record["turn"],
                           site_reviews={}, task_mode=True, task_profile=EARLY_ECONOMY, task_panel=panel,
                           match_tasks=lambda decision: matched_tasks(allowed, decision), staffing_plan=plan)
    if result.get("sent_actions") != 0 or result.get("status") != "previewed":
        raise ValueError(f"Expected read-only preview, got {result.get('status')}")
    return result


def replay_case(case, archive):
    """Each case has independent memory. Only an explicit rejection may carry into later rounds."""
    tracker = StaffingReview()
    if "staffing_targets" in case:
        tracker.update_targets({"staffing_targets": case["staffing_targets"]}, case["first"] - 1)
    feedback, views, areas = [], [], {}
    with TemporaryDirectory() as temp:
        for turn in range(case["first"], case["last"] + 1):
            key = str(turn)
            checkpoint = archive["turns"][key]
            samples = archive["frames"][:checkpoint["telemetry_line"]]
            snapshot = samples[-1]
            if snapshot.game_s != checkpoint["game_s"] or snapshot.view_scope != "full":
                raise ValueError(f"Wrong observation at turn {turn}")
            orders = [row for row in archive["orders"] if row["turn"] < turn and row["game_s"] <= snapshot.game_s]
            # The original client dimensions matter for projection. No screenshot or vision inference.
            view = observe_turn(snapshot, Image.new("RGB", tuple(checkpoint["size"])), samples,
                                set(samples[0].records("worker")), orders, feudal_trial=True, map_actions=True)
            context = describe_feudal_turn(view, samples, orders, (), areas, None, post_feudal=False,
                                           action_feedback=feedback)
            areas = context.work_areas
            panel = checkpoint["panel"]
            log = Path(temp) / f"{turn}.jsonl"
            prompt, views, _, _ = prepare_opening_prompt(
                view, context, {}, orders, None, action_failures=(), auto_scout_result=None,
                resource_views=views, pending_site_review=None, last_model_choice=None, post_feudal=False,
                log=log, turn=turn, action_feedback=feedback, samples=samples, staffing_review=tracker,
                task_profile=EARLY_ECONOMY, task_panel=panel,
            )
            record = json.loads(log.read_text(encoding="utf-8"))
            row = observation_facts(record, prompt)
            if actions := case.get("batches", {}).get(key):
                batch = preview(actions, view, context, samples, orders, record, tracker.staffing_plan, panel)
                row["actions"] = [action_facts_for_report(a) for a in batch["actions"]]
                row["projected_cost"] = batch["budget"]["estimated_cost_of_feasible_steps"]
                if case.get("carry_rejection"):
                    blocked = batch["actions"][0]
                    if blocked["status"] == "blocked":
                        feedback.append(action_feedback_entry(
                            turn, "offline", snapshot, actions[0], action_facts, current=snapshot, stage="parse",
                            action_id=blocked["action_id"], message=blocked["message"],
                            reason_code=blocked["reason_code"], details=blocked.get("details")))
            yield key, row
