"""Show the latest construction feedback alongside unfinished building objectives."""

from ..actions.action_feedback import action_outcome
from ..actions.build_preview import preview_build
from ..actions.build_site import AREA_RESOURCES, service_area_option
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, RESOURCES


def remember_build_feedback(latest, entry, *, resource_report=None):
    """Reduce the existing journal, including proposals rejected during site resolution."""
    action = entry.get("action")
    if action == "camera":
        remember_build_recheck(latest, entry, resource_report)
        return
    if action not in ("build", "continue_build") or entry.get("delivery") == "not_attempted":
        return
    requested = entry.get("requested_parameters") or {}
    applied = entry.get("applied_parameters") or {}
    building = applied.get("building") or requested.get("building")
    if not isinstance(building, str) or building not in FEUDAL_BUILDINGS:
        return
    previous = latest.get(building, {})
    if entry["turn"] < previous.get("entry", {}).get("turn", 0):
        return
    if entry.get("receipt_status") == "accepted":
        latest[building] = dict(entry=entry, scattered=None)
        return
    scattered = previous.get("scattered")
    if entry.get("reason_code") == "woodline_unconfirmed":
        source_ids = set((entry.get("details") or {}).get("source_ids") or ())
        same_area = scattered is not None and not source_ids.isdisjoint(scattered["source_ids"])
        ident = entry.get("action_id")
        attempts = 1
        if same_area:
            attempts = scattered["attempts"]
            if ident is None or ident != scattered["action_id"]:
                attempts += 1
        scattered = dict(source_ids=sorted(source_ids), attempts=attempts, action_id=ident) if source_ids else None
    latest[building] = dict(previous, entry=entry, scattered=scattered)


def build_feedback_history(entries):
    latest = {}
    observation_turn, resource_report = None, None
    for entry in entries:
        event = entry.get("event")
        if event in ("food_observation", "task_observation"):
            observation_turn = entry.get("turn")
            resource_report = (entry.get("resource_allocation") or {}).get("resource_report")
        elif event in (None, "action_feedback"):
            report = resource_report if entry.get("turn") == observation_turn else None
            remember_build_feedback(latest, entry, resource_report=report)
    return latest


def current_resource_options(building, report, selected_site):
    options = []
    for stock in AREA_RESOURCES.get(building, ()):
        for site in report.get(stock, {}).get("sites", ()):
            if building == "lumber_camp" and not (site.get("build_anchor") or site["site"].startswith("forest-")):
                continue
            option = service_area_option(site, infer_recheck=False)
            if any(option.get(key) for key in ("build_anchor", "camera_action", "scout_action")):
                options.append(option)
    return sorted(options, key=lambda row: (not row.get("build_anchor"), row["site"] != selected_site))


def attempt_summary(entry):
    summary = {key: entry[key] for key in ("turn", "game_s", "action_id", "action", "message", "awaiting_evidence")
               if key in entry}
    summary.update(action_outcome(entry))
    return summary


def remember_build_recheck(latest, entry, report):
    requested = entry.get("requested_parameters") or {}
    applied = entry.get("applied_parameters") or {}
    site = applied.get("site") or requested.get("site") or entry.get("requested_target")
    if not isinstance(site, str) or not site:
        return
    status = action_outcome(entry)["status"]
    if status not in ("not_sent", "not_attempted", "rejected", "accepted"):
        return
    for building, recent in latest.items():
        attempt = recent["entry"]
        previous_failure = recent.get("camera_failure") or {}
        if (entry["turn"] < max(attempt["turn"], previous_failure.get("turn", 0))
                or action_outcome(attempt)["status"] not in ("not_sent", "rejected")):
            continue
        # Older records may only include the options in the preceding rejection.
        options = (current_resource_options(building, report, None) if report is not None
                   else (attempt.get("details") or {}).get("resource_options", ()))
        if not any((option.get("camera_action") or {}).get("site") == site for option in options):
            continue
        if status == "accepted":
            recent.pop("camera_failure", None)
        else:
            recent["camera_failure"] = dict(attempt_summary(entry), site=site)


def current_same_area_candidate(building, entry, view, context, samples):
    candidate = (entry.get("details") or {}).get("same_area_candidate")
    if not candidate or candidate.get("point") is None:
        return None
    request = dict(building=building, point=candidate["point"])
    if building in RESOURCES:
        if candidate.get("site") is not None:
            request["site"] = candidate["site"]
        elif candidate.get("resource_id") is not None:
            request["resource_id"] = candidate["resource_id"]
        elif (entry.get("requested_parameters") or {}).get("unbound_purpose") == "farm_area":
            request["unbound_purpose"] = "farm_area"
    preview = preview_build(request, view, context, samples)
    if preview["status"] != "previewed" or preview["game_buildable"] is False:
        return None
    row = preview["candidates"][0]
    return dict(proposal=row["proposal"], review_required=row["review_required"],
                affordable=preview["affordable"], observed_game_s=preview["observed_game_s"])


def attach_build_feedback(profile, progress, latest, view, context, samples):
    """Refresh options from this observation while preserving the recorded outcome."""
    if progress is None or not latest:
        return
    for objective in profile.objectives:
        recent = latest.get(objective.building)
        task = progress["tasks"].get(objective.key)
        if recent is None or task is None or task["complete"]:
            continue
        entry = recent["entry"]
        details = entry.get("details") or {}
        requested = entry.get("requested_parameters") or {}
        attempt = attempt_summary(entry)
        attempt["requested"] = {key: requested[key] for key in ("site", "resource_id", "point", "actors")
                                if key in requested}
        feedback = dict(latest_attempt=attempt)
        if (scattered := recent["scattered"]) and scattered["attempts"] > 1:
            feedback["same_scattered_area_attempts"] = scattered["attempts"]
            feedback["scattered_source_ids"] = scattered["source_ids"]
        if camera_failure := recent.get("camera_failure"):
            feedback["camera_failure"] = camera_failure
        if attempt["status"] in ("not_sent", "rejected"):
            options = current_resource_options(objective.building, context.allocation["resource_report"],
                                               details.get("selected_site") or requested.get("site"))
            if options:
                feedback["resource_options"] = options
            if any(option.get("camera_action") and (option.get("current_target_count") == 0
                   or option.get("can_bind_lumber_camp") is False) for option in options):
                feedback["recheck_guidance"] = (
                    "历史资源区缺少本轮可用的建造锚点时，若选择回查，可原样单独提交该区的 camera_action，"
                    "也可放在批次最后。看到新画面后再决定是否建造。")
            if candidate := current_same_area_candidate(objective.building, entry, view, context, samples):
                feedback["same_area_candidate"] = candidate
        task["build_feedback"] = feedback
