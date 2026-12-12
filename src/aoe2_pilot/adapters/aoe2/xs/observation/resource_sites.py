"""Resolve resource area references for read-only lookup and dispatch."""

from math import dist

from ..actions.building_space import delivery_occupancy, finished_dropoffs, nearby_dropoffs
from ..bridge.xs_bridge import LABELS, MAP_RESOURCES, STOCK_BY_SOURCE
from .food_transition import SITE_REVIEW_TILES
from .game_observation import RESOURCE_QUANTITY
from .resource_report import WOOD_SITE_PREFIXES, delivery_comparison, referenced_site, scout_site_view
from .work_area import connected_trees


RESOURCE_RECOVERY_FIELDS = ("camera_action", "scout_action", "scout_state", "scout_destination", "scout_waypoint")


def find_resource_site(report, work_areas, reference):
    for stock, resource in report.items():
        if site := referenced_site(resource["sites"], reference):
            return stock, site
        main = work_areas.get(stock) or {}
        for area in (main, main.get("other_area")):
            if area and area["site"] == reference:
                return stock, area
    return None, None


def site_targets(site, targets):
    ids = site.get("source_ids", site.get("current_resource_ids", ()))
    kinds = site.get("work_sources") or MAP_RESOURCES
    rows = [row for ident in ids if (row := targets.get(ident)) and row["kind"] in MAP_RESOURCES
            and row["kind"] in kinds and row.get(RESOURCE_QUANTITY[row["kind"]], 0) > 0]
    if site.get("resource_kind") == "wood" and site.get("build_anchor"):
        anchor = next((row for row in rows if site["build_anchor"] == f"W{row['id']}"), None)
        if anchor is not None:
            return connected_trees(rows, anchor)
    return rows


def site_recheck(view, site, commands, *, allow_idle_worker=True):
    if site.get("scout_action") or site.get("scout_state"):
        return {key: site[key] for key in RESOURCE_RECOVERY_FIELDS if key != "camera_action" and key in site}
    state = site.get("state")
    checked_at = site.get("last_checked_game_s")
    seen_at = (site.get("sighting_game_s") or [site.get("last_seen_game_s")])[-1]
    new_sighting = site.get("new_sighting_after_check") or (
        checked_at is not None and seen_at is not None and seen_at > checked_at)
    checked_without_target = state == "centered_without_confirmed_site" or (
        state in ("reviewed_no_current_target", "previously_seen_no_current_target") and not new_sighting)
    if not checked_without_target:
        if action := site.get("camera_action"):
            return {"camera_action": action}
        if (dist(site["tile"], view.snapshot.camera[:2]) > SITE_REVIEW_TILES
                and (site.get("camera_reachable") or site.get("toward") in view.look_options)):
            return dict(camera_action=dict(action="camera", site=site["site"]))
    if option := scout_site_view(view, site["tile"], commands, allow_idle_worker=allow_idle_worker):
        return option
    return dict(scout_state="no_available_move") if checked_without_target else {}


def update_resource_rechecks(view, report, commands):
    """Use a unit to reveal a checked site when moving the camera did not reveal targets."""
    destination = (view.last_camera or {}).get("site_destination") or {}
    reference, tile = destination.get("site"), destination.get("tile")
    reached = isinstance(reference, str) and tile is not None and dist(view.snapshot.camera[:2], tile) <= SITE_REVIEW_TILES
    for stock, row in report.items():
        checked_site = referenced_site(row["sites"], reference) if reached else None
        bindable = []
        for site in row["sites"]:
            if anchor := site.get("build_anchor"):
                bindable.append(dict(site=site["site"], resource_id=anchor))
                continue
            if site.get("current_target_count") and stock != "wood":
                continue
            if site is checked_site:
                site.update(state="centered_without_confirmed_site", last_checked_game_s=view.snapshot.game_s)
            if site["state"] in ("centered_without_confirmed_site", "reviewed_no_current_target",
                                 "previously_seen_no_current_target"):
                recovery = site_recheck(view, site, commands)
                if "camera_action" not in recovery:
                    site.pop("camera_action", None)
                site.update(recovery)
        wood_reached = reached and stock == "wood" and reference.rpartition("-")[0] in WOOD_SITE_PREFIXES
        if (checked_site or wood_reached) and bindable:
            row["bindable_sites"] = bindable


def inspect_site(request, view, context, commands):
    """Report this observation's targets and delivery evidence for a requested area or stock."""
    report, work_areas = context.allocation["resource_report"], context.work_areas
    reference, resource = request.get("site"), request.get("resource")
    if (reference is None) == (resource is None):
        return dict(status="invalid_query", message="请提供 site 或 resource，两项选一。")
    if reference is not None:
        resource, site = find_resource_site(report, work_areas, reference)
        if site is None:
            return dict(status="unknown_site", message="本轮没有匹配的资源区。请核对 resource_report 中的区名。")
        sites = (site,)
    elif not isinstance(resource, str) or resource not in report:
        return dict(status="invalid_resource", message="resource 可用 food、wood、gold、stone。")
    else:
        main = work_areas.get(resource) or {}
        sites = (*report[resource]["sites"], *(area for area in (main, main.get("other_area")) if area))
    occupied = delivery_occupancy(view.snapshot)
    dropoffs = finished_dropoffs(view.snapshot, resource)
    details = []
    for site in sites:
        rows = site_targets(site, view.targets)
        known = {key: site[key] for key in ("site", "tile", "resource_kind", "build_anchor", "known_resources",
                                           "state", "last_seen_remaining", "last_seen_game_s", "sighting_game_s",
                                           "last_checked_game_s", "position_only_resources",
                                           "can_bind_lumber_camp") if key in site}
        destinations = nearby_dropoffs(site["tile"], dropoffs, occupied)[:3]
        if site.get("worker_ids"):
            work = [site]
        else:
            main = work_areas.get(resource) or {}
            work = [area for area in (main, main.get("other_area")) if area
                    and set(area["current_resource_ids"]).intersection(site.get("source_ids", ()))]
        detail = dict(known, current_targets=[dict(target=f"{LABELS[row['kind']]}{row['id']}", kind=row["kind"],
                                                   remaining=row[RESOURCE_QUANTITY[row["kind"]]]) for row in rows],
                      current_remaining=sum(row[RESOURCE_QUANTITY[row["kind"]]] for row in rows) if rows else None,
                      nearest_completed_dropoffs=destinations)
        if farms := sorted(set(context.farm_targets).intersection(f"P{ident}" for ident in site.get("current_resource_ids", ()))):
            detail["open_farms"] = farms
        if work:
            detail["work_area_delivery"] = [delivery_comparison(area, ()) for area in work]
        if (not rows and not farms) or site.get("can_bind_lumber_camp") is False:
            detail.update(site_recheck(view, site, commands))
        details.append(detail)
    return dict(status="observed", resource=resource, observed_game_s=view.snapshot.game_s, sites=details)
