"""Show construction candidates from the existing view without submitting an order."""

from .action_feedback import ActionCheckError
from .action_protocol import build_intent
from .build_site import (EXTRA_OCCUPANCY_BUILDINGS, footprint_clear, occupied_tiles, overlaps_resource_tiles,
                         recent_resource_obstacles, resolve_build_site)
from .map_action_checks import build_site_review, site_context
from ..trials.placement_feedback import placement_constraints


def preview_build(request, view, context, samples):
    snapshot, size = view.snapshot, view.capture_size
    construction = context.construction
    pending = (row for row in construction if row["state"] == "sent_pending")
    placements = placement_constraints(context.placements, pending, ())
    report = context.allocation["resource_report"]
    proposal = {key: value for key, value in request.items() if key in (
        "building", "site", "point", "resource_id", "actors", "allow_farther_resource_site", "search_radius",
        "preserve_farm_space", "unbound_purpose",
    )}
    proposal["action"] = "build"
    try:
        building = build_intent(proposal, feudal=True)["building"]
        choices = resolve_build_site(proposal, view.targets, snapshot, size, context.work_areas, placements,
                                     samples=samples, resource_report=report, preview_limit=3)
        if not choices:
            raise ActionCheckError("missing_preview_area", "请指定建筑的 site、resource_id 或 point。")
        occupied = occupied_tiles(snapshot, placements)
        recent = recent_resource_obstacles(snapshot, samples) if building in EXTRA_OCCUPANCY_BUILDINGS else ()
        candidates = []
        for choice in choices:
            point = choice["point"]
            if not footprint_clear(point, building, snapshot, size, occupied):
                raise ActionCheckError("preview_footprint_unconfirmed", "当前画面无法确认该点的完整空地。")
            if recent and overlaps_resource_tiles(point, building, recent):
                raise ActionCheckError("recently_observed_resource_occupancy", "该点与近期观察到的树木或矿物重叠。")
            facts = site_context(choice, snapshot, size, placements, construction=construction)
            review = build_site_review(dict(choice, **facts), resource_report=report,
                                       snapshot=snapshot, placements=placements) or {}
            space = facts["site_space"]
            action = {key: choice[key] for key in ("action", "building", "point", "unbound_purpose") if key in choice}
            if choice["actors"]:
                action["actors"] = choice["actors"]
            if choice.get("site") is not None:
                action["site"] = choice["site"]
            elif choice.get("resource_id") is not None:
                action["resource_id"] = choice["resource_id"]
            row = dict(proposal=action, footprint=space["bounds"], approach_tiles=space.get("approach_tiles"),
                       checks=review.get("checks", []), review_required=review.get("requires_confirmation", False))
            for key in ("passage_gaps", "reduced_access"):
                if space.get(key):
                    row[key] = space[key][:3]
            if group := facts.get("site_resource"):
                row["delivery"] = {key: group.get(key) for key in ("remaining", "distance_basis", "median_tiles",
                                                                 "existing_median_tiles", "median_tiles_saved",
                                                                 "existing_dropoffs", "same_area_buildings")}
            elif facts.get("site_dropoff"):
                row["delivery"] = facts["site_dropoff"]
            if "farm_space_example" in facts:
                row["farm_space_example"] = facts["farm_space_example"]
            candidates.append(row)
    except ValueError as error:
        return dict(status="unavailable", reason=getattr(error, "reason_code", "invalid_preview"),
                    message=str(error), details=getattr(error, "details", None))
    cost = snapshot.building_cost(building)
    buildable = snapshot.farm_available if building == "farm" else snapshot.buildable_castle_buildings.get(building)
    return dict(status="previewed", observed_game_s=snapshot.game_s, building=building, wood_cost=cost,
                affordable=snapshot.wood >= cost, game_buildable=buildable, inspected_terrain="visible_footprint",
                candidates=candidates)
