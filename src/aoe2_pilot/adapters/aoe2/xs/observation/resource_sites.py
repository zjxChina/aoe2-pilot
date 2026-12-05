"""Resolve resource area references for read-only lookup and dispatch."""

from math import dist

from ..actions.building_space import finished_dropoffs
from ..bridge.xs_bridge import LABELS, MAP_RESOURCES, STOCK_BY_SOURCE
from .game_observation import RESOURCE_QUANTITY
from .resource_report import delivery_comparison, referenced_site, scout_site_view
from .work_area import connected_trees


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


def site_recheck(view, site, commands):
    action = site.get("camera_action")
    if action is None and dist(site["tile"], view.snapshot.camera[:2]) > 4:
        if site.get("camera_reachable") or site.get("toward") in view.look_options:
            action = dict(action="camera", site=site["site"])
    if action is not None:
        return {"camera_action": action}
    option = scout_site_view(view, site["tile"], commands) or {}
    if scout := option.get("scout_action"):
        option["scout_action"] = dict(action="move", actors=[scout["target"]], point=scout["point"])
    return option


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
    details = []
    for site in sites:
        rows = site_targets(site, view.targets)
        known = {key: site[key] for key in ("site", "tile", "resource_kind", "build_anchor", "known_resources",
                                           "state", "last_seen_remaining", "last_seen_game_s", "sighting_game_s",
                                           "last_checked_game_s") if key in site}
        nearest = sorted(finished_dropoffs(view.snapshot, resource),
                         key=lambda row: dist(site["tile"], row["position"][:2]))
        destinations = [dict(id=row["id"], kind=row["kind"], straight_tiles=round(dist(site["tile"], row["position"][:2]), 1))
                        for row in nearest[:3]]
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
        if not rows and not farms:
            detail.update(site_recheck(view, site, commands))
        details.append(detail)
    return dict(status="observed", resource=resource, observed_game_s=view.snapshot.game_s, sites=details)
