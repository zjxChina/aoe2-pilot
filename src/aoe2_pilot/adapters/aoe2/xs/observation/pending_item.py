"""Keep model-authored items across decision rounds."""

import re
import unicodedata
from math import dist

from ..bridge.xs_bridge import LABELS, SOURCES, available_worker
from .work_area import WORK_AREA_TILES

OPEN_STATUSES = ("active", "deferred")
CLOSED_STATUSES = ("completed", "closed")
MAX_PENDING_ITEMS = 3
ITEM_FIELDS = ("purpose", "next_step", "site", "temporary_work", "staffing_intent")
STAGE_NAMES = ("黑暗", "封建", "城堡", "帝王")
STAGE_PURPOSE = re.compile(
    r"(?:升(?:级)?(?:到|至)?|进入|到达|迈入)\s*(封建|城堡|帝王)(?:时代)?"
    r"|(封建|城堡|帝王)(?:时代)?前置"
)


def purpose_key(purpose):
    return "".join(char for char in unicodedata.normalize("NFKC", purpose).casefold() if char.isalnum())


def pending_sites(context):
    return [site for row in context.allocation["resource_report"].values() for site in row["sites"]] + context.survey_sites


def update_pending_items(answer, items, sites, turn, *, worker_ids=None):
    """Apply explicit changes in order and return a result for every proposed change."""
    updates = answer.get("pending_items")
    if "pending_items" not in answer:
        if "pending_item" not in answer:
            return items, []
        if len(items) > 1:
            return items, [dict(status="invalid", reason="请用 pending_items 和事项编号更新。")]
        old_id = next(iter(items), None)
        request = answer["pending_item"]
        updates = [dict(request, id=old_id) if isinstance(request, dict) else request]
    if not isinstance(updates, list) or len(updates) > MAX_PENDING_ITEMS:
        return items, [dict(status="invalid", reason="pending_items 必须是最多三条更新的列表。")]
    result = dict(items)
    feedback = []
    for index, request in enumerate(updates, 1):
        ident = request.get("id") if isinstance(request, dict) else None
        if not isinstance(request, dict) or (ident is not None and
                                              (not isinstance(ident, str) or ident not in result)):
            feedback.append(dict(index=index, status="invalid", reason="请使用现有事项编号，新事项省略 id。"))
            continue
        previous = result.get(ident)
        item = update_pending_item({"pending_item": request}, previous, sites, worker_ids=worker_ids)
        if item is None:
            unchanged = (previous and request.get("status") == previous["status"]
                         and all(request.get(key, previous.get(key)) == previous.get(key)
                                 for key in ITEM_FIELDS)
                         and ("reason" not in request or isinstance(request["reason"], str)))
            feedback.append(dict(index=index, id=ident, status="unchanged" if unchanged else "invalid",
                                 reason="原事项已保留。" if unchanged else
                                 "事项未保存，请核对状态、目的、下一步、岗位意图、人选与修改理由。"))
            continue
        matches = [old_id for old_id, old in result.items() if old_id != ident
                   and purpose_key(old["purpose"]) == purpose_key(item["purpose"])
                   and (not item.get("site") or not old.get("site") or item["site"] == old["site"])]
        if matches and item["status"] in OPEN_STATUSES:
            feedback.append(dict(index=index, id=matches[0], status="duplicate",
                                 reason="已有同目的事项。请用该编号更新下一步、地点或状态。"))
            continue
        if ident is None and len(result) >= MAX_PENDING_ITEMS:
            feedback.append(dict(index=index, status="invalid", reason="待办已满，请先明确关闭或修改已有事项。"))
            continue
        ident = ident or f"todo-{turn}-{index}"
        if item["status"] in CLOSED_STATUSES:
            del result[ident]
        else:
            result[ident] = item
        feedback.append(dict(index=index, id=ident, status="applied", item=item))
    return result, feedback


def valid_actors(actors, allowed, previous=()):
    return (isinstance(actors, list) and all(type(ident) is int and ident > 0 for ident in actors)
            and len(set(actors)) == len(actors)
            and (allowed is None or all(ident in allowed or ident in previous for ident in actors)))


def update_pending_item(answer, previous, sites=(), *, worker_ids=None):
    """Return an explicit update, or None when there is no valid change."""
    request = answer.get("pending_item")
    if not isinstance(request, dict):
        return None
    status = request.get("status")
    if status not in (*OPEN_STATUSES, *CLOSED_STATUSES):
        return None
    current = previous if previous and previous["status"] in OPEN_STATUSES else None
    if current is None and status != "active":
        return None

    item = {"status": status}
    for key, limit in (("purpose", 120), ("next_step", 160), ("reason", 120)):
        value = request.get(key, (current or {}).get(key) if key != "reason" else None)
        if isinstance(value, str) and value.strip():
            item[key] = value.strip()[:limit]
        elif key in request or key != "reason":
            return None
    site = request.get("site", (current or {}).get("site"))
    if site is not None:
        if not isinstance(site, str) or not 1 <= len(site.strip()) <= 32:
            return None
        item["site"] = site.strip()
    old_work = (current or {}).get("temporary_work")
    work = request.get("temporary_work", old_work)
    if work is not None:
        if not isinstance(work, dict):
            return None
        actors, resource, review_resource = (work.get(key) for key in ("actors", "resource", "review_resource"))
        if (not actors or not valid_actors(actors, worker_ids, (old_work or {}).get("actors", ()))
                or not isinstance(resource, str) or resource not in SOURCES
                or not isinstance(review_resource, str) or review_resource not in SOURCES):
            return None
        item["temporary_work"] = dict(actors=list(actors), resource=resource, review_resource=review_resource)
    old_intent = (current or {}).get("staffing_intent")
    staffing = request.get("staffing_intent", old_intent)
    if staffing is not None:
        if not isinstance(staffing, dict):
            return None
        resource = staffing.get("expected_resource")
        actors = staffing.get("actors", [])
        if (not isinstance(resource, str) or resource not in SOURCES
                or not valid_actors(actors, worker_ids, (old_intent or {}).get("actors", ()))):
            return None
        item["staffing_intent"] = dict(expected_resource=resource, actors=list(actors))
    if current:
        if all(current.get(key) == item.get(key) for key in (*ITEM_FIELDS, "status")):
            return None
        if "reason" not in item:
            return None
    if item.get("site") is not None:
        same_site = current and item["site"] == current.get("site")
        if same_site and "site_tile" in current:
            item["site_tile"] = current["site_tile"]
        else:
            anchor = next((row for row in sites if row["site"] == item["site"] and row.get("tile")), None)
            if anchor is not None:
                item["site_tile"] = list(anchor["tile"])
    return item


def pending_item_site(item, sites):
    site = next((row for row in sites if row["site"] == item["site"]
                 and ("site_tile" not in item or list(row.get("tile", ())) == item["site_tile"])), None)
    if site is not None or "temporary_work" not in item:
        return site
    # The representative mine can change as a new part of the same patch becomes visible.
    kind, _, anchor = item["site"].partition("-")
    if kind in ("gold", "stone") and anchor.isascii() and anchor.isdecimal():
        matches = {row["site"]: row for row in sites
                   if row["site"].startswith(kind + "-") and int(anchor) in row.get("historical_mine_ids", ())}
        if len(matches) == 1:
            return next(iter(matches.values()))
    return None


def observed_actor_jobs(actors, snapshot, allocation):
    resources = allocation["resources"]
    jobs = {ident: kind for kind, data in resources.items() for ident in data["worker_ids"]}
    staffing = allocation["staffing"]
    current_jobs = []
    for ident in actors:
        worker = snapshot.entities.get(ident)
        if worker is None or worker["kind"] != "worker":
            current_jobs.append(dict(id=ident, job="not_observed"))
            continue
        can_reassign = available_worker(worker, reassign=True)
        if ident in staffing["idle_ids"]:
            job = "idle"
        elif ident in staffing["stalled_ids"]:
            job = "stalled"
        elif not can_reassign:
            job = "building"
        else:
            job = jobs.get(ident, "unknown")
        detail = dict(id=ident, job=job, available_for_reassign=can_reassign)
        if worker["target"] >= 0:
            detail["target_id"] = worker["target"]
        if job in resources:
            source_status = resources[job].get("worker_source_status", {})
            detail["source_status"] = next((state for state, ids in source_status.items() if ident in ids), "unknown")
        current_jobs.append(detail)
    return current_jobs


def staffing_intent_review(item, snapshot, allocation):
    intent = item["staffing_intent"]
    expected = intent["expected_resource"]
    jobs = observed_actor_jobs(intent["actors"], snapshot, allocation)
    temporary = item.get("temporary_work") or {}
    for row in jobs:
        actual = row["job"]
        if actual == expected:
            state = "expected_job_observed"
        elif (actual == temporary.get("resource") and expected == temporary.get("review_resource")
              and row["id"] in temporary.get("actors", ())):
            state = "temporary_assignment_observed"
        elif actual in SOURCES:
            state = "different_resource"
        elif actual in ("idle", "stalled", "building"):
            state = "expected_job_pending"
        else:
            state = "job_unconfirmed"
        row["state"] = state
    return dict(expected_resource=expected, state="actors_bound" if jobs else "awaiting_actor_choice",
                current_jobs=jobs)


def temporary_work_review(item, site, snapshot, allocation):
    work = item["temporary_work"]
    resource = work["review_resource"]
    resources = allocation["resources"]

    balance = resources[resource]
    offered = set(balance["current_targets"]) - set(balance.get("recently_rejected_targets", ()))
    anchor = (site or {}).get("tile") or item.get("site_tile")
    mine_ids = (site or {}).get("historical_mine_ids") if resource in ("gold", "stone") else None
    candidates = []
    if "site" not in item:
        candidates = [tag for tag in balance["current_targets"] if tag in offered]
    elif anchor is not None:
        for ident, row in snapshot.entities.items():
            if row["kind"] not in SOURCES[resource]:
                continue
            tag = f"{LABELS[row['kind']]}{ident}"
            if tag in offered and (ident in mine_ids if mine_ids else
                                   dist(row["position"][:2], anchor) <= WORK_AREA_TILES):
                candidates.append(tag)
    return dict(game_s=snapshot.game_s, resource=resource,
                state="targets_visible" if candidates else "waiting_for_targets",
                current_targets=candidates, current_jobs=observed_actor_jobs(work["actors"], snapshot, allocation))


def pending_item_view(item, sites, *, snapshot=None, allocation=None):
    if not item or item["status"] not in OPEN_STATUSES:
        return None
    site = pending_item_site(item, sites) if "site" in item else None
    result = dict(item)
    if snapshot is not None and snapshot.age is not None and 0 <= snapshot.age < len(STAGE_NAMES):
        stages = STAGE_PURPOSE.findall(item["purpose"])
        if stages:
            target_age = max(STAGE_NAMES.index(upgrade or prerequisite) for upgrade, prerequisite in stages)
            if target_age <= snapshot.age:
                result["stage_review"] = dict(status="needs_update", target_age=STAGE_NAMES[target_age],
                                              observed_age=STAGE_NAMES[snapshot.age], game_s=snapshot.game_s)
    keys = ("state", "last_seen_game_s", "sighting_game_s", "last_checked_game_s",
            "current_target_count", "known_resources", "camera_action", "build_anchor")
    if site:
        result["site_observation"] = {key: site[key] for key in keys if key in site}
        if site["site"] != item["site"]:
            result["site_observation"]["matched_site"] = site["site"]
    elif "site" in item:
        result["site_observation"] = {"state": "reference_not_in_current_report"}
    if snapshot is not None and allocation is not None:
        if "temporary_work" in item:
            result["temporary_work_review"] = temporary_work_review(item, site, snapshot, allocation)
        if "staffing_intent" in item:
            result["staffing_intent_review"] = staffing_intent_review(item, snapshot, allocation)
    return result
