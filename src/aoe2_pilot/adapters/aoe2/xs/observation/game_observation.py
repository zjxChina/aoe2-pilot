"""Project XS objects onto game screenshots and build the current visual observation."""

from collections import Counter
from io import BytesIO
from math import dist

from PIL import ImageDraw

from ..trials.build_evidence import DROP_OFFS, STOCKS, complete
from ..actions.building_space import footprint_bounds
from .farm_work import farm_assignments
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, LABELS, auto_scouting, idle


COLORS = {"W": "#a9ee6a", "B": "#ff84bd", "F": "#fff1a0", "D": "#ff9966", "V": "#8ad7ff", "T": "#ffffff",
          "G": "#ffcf4a", "S": "#efefef", "L": "#90ffa0", "M": "#ffa4af", "C": "#ffee75",
          "H": "#eeeeff", "A": "#eac6ff", "P": "#d5ff68", "E": "#65ffc9"}
RESOURCE_QUANTITY = {"wood": "wood", "berries": "food", "livestock": "food", "hunt": "food",
                     "gold": "wood", "stone": "food"}
FOOD_SEARCH_KINDS = ("berries", "livestock", "hunt")
CAMERA_DELTAS = {"left": (-1, -1), "right": (1, 1), "up": (1, -1), "down": (-1, 1)}
RECENT_CENTER_TILES = 2.5
VIEW_HISTORY_SECONDS = 300
VIEW_HISTORY_LIMIT = 6
VIEW_REASON_LIMIT = 200


def encoded_image(image, format):
    buffer = BytesIO()
    image.save(buffer, format=format)
    return buffer.getvalue()


def owned_building_status(snapshot):
    """Summarize current player-owned structures, including those outside the camera."""
    completed, under_construction, sites = {}, {}, {}
    for kind in FEUDAL_BUILDINGS:
        finished = 0
        rows = snapshot.records(kind)
        for ident, row in sorted(rows.items()):
            done = complete(row)
            finished += done
            if kind not in ("house", "farm"):
                sites.setdefault(kind, []).append(dict(
                    tag=f"{LABELS[kind]}{ident}", tile=list(row["position"][:2]),
                    state="completed" if done else "under_construction"))
        completed[kind] = finished
        if len(rows) > finished:
            under_construction[kind] = len(rows) - finished
    return dict(completed=completed, under_construction=under_construction, sites=sites)


def view_point(position, camera, zoom, size, *, projection_width=None):
    x, y = (value - center for value, center in zip(position[:2], camera[:2]))
    elevation = position[2] - max(0, camera[2])
    width, height = size
    scale = (width if projection_width is None else projection_width) * 0.02975 * (zoom or 1.0)
    return round(width / 2 + scale * (x + y)), round(height / 2 + scale / 2 * (-x + y) - scale * elevation)


def map_point_visible(point, snapshot, size, *, projection_width=None):
    width, height = size
    x, y = view_point((*point, 0), snapshot.camera, snapshot.zoom, size, projection_width=projection_width)
    return (24 <= x < width - 24 and 72 <= y < height * 0.76
            and all(abs(value - center) <= 17 for value, center in zip(point, snapshot.camera)))


def camera_steps(snapshot, size):
    """Offer a short displacement in screen directions from the current view."""
    width, height = size
    scale = width * 0.02975 * (snapshot.zoom or 1.0)
    cx, cy = (round(value * 2) / 2 for value in snapshot.camera[:2])
    options = {}
    for direction, (dx, dy) in CAMERA_DELTAS.items():
        displacement = width * 0.34 / (2 * scale) if dx == dy else height * 0.20 / scale
        for step in range(min(16, max(2, round(displacement))), 1, -1):
            point = [cx + dx * step, cy + dy * step]
            if min(point) >= 1 and map_point_visible(point, snapshot, size):
                options[direction] = point
                break
    return options


def camera_result(snapshot, commands):
    latest = next((order for order in reversed(commands) if order["action"] == "camera"), None)
    if (latest is None or "camera_before" not in latest or snapshot.game_s <= latest["game_s"]
            or snapshot.view_scope not in ("full", "legacy")):
        return None
    center = snapshot.camera[:2]
    offset = dist(center, latest["camera_before"])
    reached = dist(center, latest["point"]) <= 2
    state = "unchanged" if offset < 1 else "moved" if reached else "different_center"
    result = dict(sequence=latest["sequence"], direction=latest.get("direction"), state=state,
                  previous_center=latest["camera_before"], requested_center=latest["point"], current_center=center)
    if latest.get("site_destination"):
        result["site_destination"] = latest["site_destination"]
    elif latest.get("site"):
        result["site_destination"] = dict(site=latest["site"], tile=latest["point"])
    return result


def update_resource_search_intent(answer, previous, game_s):
    if "search_for" not in answer:
        return previous
    kind = answer["search_for"]
    if kind is None:
        return None
    if not isinstance(kind, str) or (kind != "food" and kind not in RESOURCE_QUANTITY):
        return previous
    if previous and previous["resource"] == kind:
        return previous
    return dict(resource=kind, since_game_s=game_s)


def retain_view_reason(decision, answer):
    """Keep the model's own reason without deriving a resource category from it."""
    reason = answer.get("reason")
    if decision["action"] in ("camera", "scout") and isinstance(reason, str) and reason.strip():
        return dict(decision, view_reason=reason.strip()[:VIEW_REASON_LIMIT])
    return decision


def remember_decision_reason(recent, answer, turn, game_s, *, action_id=None):
    """Retain the model's words even when it chooses a different immediate action."""
    action, reason = answer.get("action"), answer.get("reason")
    if isinstance(action, str) and isinstance(reason, str) and reason.strip():
        note = dict(turn=turn, game_s=game_s, action=action, reason=reason.strip()[:VIEW_REASON_LIMIT])
        if action_id is not None:
            note["action_id"] = action_id
        recent.append(note)


def resource_search_context(snapshot, objects, look_options, history, *, intent=None, commands=()):
    """Remember resource candidates from matching screenshots, grouped by camera center."""
    center = [round(value, 1) for value in snapshot.camera[:2]]
    counts = Counter(row["kind"] for row in objects if row["kind"] in RESOURCE_QUANTITY)
    largest_wood_group = max((row.get("nearby_trees", 0) for row in objects), default=0)
    current = dict(center=center, game_s=snapshot.game_s, resource_choices=dict(sorted(counts.items())),
                   largest_wood_group=largest_wood_group)
    recent = [view for view in history if 0 <= snapshot.game_s - view["game_s"] <= VIEW_HISTORY_SECONDS
              and dist(center, view["center"]) > RECENT_CENTER_TILES][-(VIEW_HISTORY_LIMIT - 1):]
    already_viewed = [direction for direction, point in look_options.items()
                      if any(dist(point, view["center"]) <= RECENT_CENTER_TILES for view in (*recent, current))]
    result = dict(current=current, other_recent_views=recent, directions_recently_centered=already_viewed)
    previous_look = next((order for order in reversed(commands) if order["action"] in ("camera", "scout")), None)
    if (previous_look is not None and previous_look.get("view_reason")
            and 0 <= snapshot.game_s - previous_look["game_s"] <= VIEW_HISTORY_SECONDS):
        result["last_view_intent"] = dict(reason=previous_look["view_reason"], action=previous_look["action"],
                                          sequence=previous_look["sequence"], game_s=previous_look["game_s"])
    if intent is not None:
        kind = intent["resource"]
        choices = FOOD_SEARCH_KINDS if kind == "food" else (kind,)
        result["intent"] = dict(intent, current_candidates=sum(counts[key] for key in choices),
                                recent_centers_with_candidates=[view["center"] for view in recent
                                                                if any(view["resource_choices"].get(key) for key in choices)])
    return result


def draw_map_grid(draw, snapshot, size):
    cx, cy = (round(value / 2) * 2 for value in snapshot.camera[:2])
    for x in range(max(2, cx - 16), cx + 17, 2):
        for y in range(max(2, cy - 16), cy + 17, 2):
            if not map_point_visible((x, y), snapshot, size):
                continue
            px, py = view_point((x, y, 0), snapshot.camera, snapshot.zoom, size)
            draw.line((px - 4, py, px + 4, py), fill="#eafbff", width=2)
            draw.line((px, py - 3, px, py + 3), fill="#eafbff", width=2)
            draw.text((px + 5, py + 2), f"{x},{y}", fill="#eafbff", stroke_fill="#263848", stroke_width=2)


def mark_site(annotated, snapshot, point, kind):
    left, top, right, bottom = footprint_bounds(point, kind)
    vertices = [(left, top), (left, bottom), (right, bottom), (right, top)]
    pixels = [view_point((*vertex, 0), snapshot.camera, snapshot.zoom, annotated.size) for vertex in vertices]
    ImageDraw.Draw(annotated).polygon(pixels, outline="#00ffff", width=4)


def mark_failed_placements(annotated, snapshot, placements):
    draw = ImageDraw.Draw(annotated)
    for placement in placements:
        point = placement["point"]
        if placement["state"] != "no_foundation_seen" or not map_point_visible(point, snapshot, annotated.size):
            continue
        x, y = view_point((*point, 0), snapshot.camera, snapshot.zoom, annotated.size)
        draw.line((x - 7, y - 7, x + 7, y + 7), fill="#ff694c", width=3)
        draw.line((x - 7, y + 7, x + 7, y - 7), fill="#ff694c", width=3)


def scout_feedback(snapshot, commands):
    for scout in snapshot.records("scout").values():
        if auto_scouting(scout):
            position = scout["position"][:2]
            return dict(id=scout["id"], state="auto_scouting", position=position,
                        distance_from_camera=round(dist(position, snapshot.camera[:2]), 1))
    prior = next((order for order in reversed(commands) if order["action"] == "scout"), None)
    if prior is None:
        return None
    result = dict(id=prior["target"], destination=prior["point"], elapsed_game_s=snapshot.game_s - prior["game_s"])
    scout = snapshot.records("scout").get(prior["target"])
    if scout is None:
        return dict(result, state="scout_unavailable")
    position = scout["position"][:2]
    remaining = dist(position, prior["point"])
    toward_goal = dist(prior["start"], prior["point"]) - remaining
    if remaining <= 1.5:
        state = "arrived"
    elif toward_goal >= 1:
        state = "moved_toward_point"
    elif result["elapsed_game_s"] >= 8:
        state = "progress_unconfirmed"
    else:
        state = "waiting_for_movement"
    return dict(result, state=state, position=position, tiles_remaining=round(remaining, 1))


def _on_playfield(x, y, size):
    width, height = size
    return (10 < x < width - 10 and 65 < y < height * 0.82
            or width * 0.47 < x < width * 0.79 and height * 0.82 <= y < height * 0.96)


def entity_in_playfield(entity, snapshot, size):
    return _on_playfield(*view_point(entity["position"], snapshot.camera, snapshot.zoom, size), size)


def visible_resource_stats(snapshot, size):
    stats = {kind: dict(count=0, remaining=None) for kind in RESOURCE_QUANTITY}
    for row in snapshot.entities.values():
        kind = row["kind"]
        quantity = RESOURCE_QUANTITY.get(kind)
        if quantity is not None and row[quantity] >= 0 and entity_in_playfield(row, snapshot, size):
            if row[quantity] > 0:
                stats[kind]["count"] += 1
            stats[kind]["remaining"] = (stats[kind]["remaining"] or 0) + row[quantity]
    return stats


def build_observation(snapshot, image, initial, *, map_actions=False, farms=None):
    annotated = image.copy()
    draw = ImageDraw.Draw(annotated)
    targets, descriptions, occupied = {}, [], []
    ranked = sorted(snapshot.entities.values(), key=lambda row: (
        row["kind"] not in ("worker", "town_center", "scout") and row["kind"] not in FEUDAL_BUILDINGS,
        dist(row["position"], snapshot.camera)
    ))
    kept = dict.fromkeys(RESOURCE_QUANTITY, 0)
    dropoffs = []
    if map_actions:
        dropoffs = [unit for unit in ranked if unit["kind"] == "town_center"
                    or (unit["kind"] in {"lumber_camp", "mill", "mining_camp"} and complete(unit))]
        farms = farm_assignments(snapshot) if farms is None else farms
        draw_map_grid(draw, snapshot, image.size)
    for entity in ranked:
        kind, ident = entity["kind"], entity["id"]
        if not map_actions and kind not in {"worker", "town_center", "wood", "berries", "livestock"}:
            continue
        x, y = view_point(entity["position"], snapshot.camera, snapshot.zoom, image.size)
        on_map = _on_playfield(x, y, image.size)
        show_label = on_map
        if kind in kept:
            if not on_map or entity[RESOURCE_QUANTITY[kind]] <= 0:
                continue
            show_label = (kept[kind] < (14 if map_actions and kind == "wood" else 8)
                          and all(abs(x - old_x) + abs(y - old_y) >= 42 for old_x, old_y in occupied))
            if show_label:
                kept[kind] += 1
                occupied.append((x, y))
        tag = f"{LABELS[kind]}{ident}"
        details = {}
        if kind == "worker":
            details = dict(idle=idle(entity), new=ident not in initial, work_target=entity["target"],
                           wood=entity["wood"], food=entity["food"])
        if kind == "scout":
            details = dict(on_screen=on_map, auto_scouting=auto_scouting(entity),
                           distance_from_camera=round(dist(entity["position"][:2], snapshot.camera[:2]), 1))
        if kind == "hunt":
            details.update(predator=entity["predator"], life_state=entity.get("life_state", "unknown"),
                           food_remaining=entity["food"])
        if map_actions:
            details["tile"] = [round(value, 1) for value in entity["position"][:2]]
            if kind in RESOURCE_QUANTITY:
                quantity = RESOURCE_QUANTITY[kind]
                details["nearby_trees" if kind == "wood" else "nearby_same_resource"] = sum(
                    unit[quantity] > 0 and dist(unit["position"][:2], entity["position"][:2]) <= 6
                    for unit in snapshot.records(kind).values())
                compatible = [(dist(site["position"][:2], entity["position"][:2]), site) for site in dropoffs
                              if site["kind"] in DROP_OFFS[STOCKS[kind]]]
                if compatible:
                    distance, site = min(compatible, key=lambda pair: pair[0])
                    details["nearest_dropoff"] = dict(id=site["id"], kind=site["kind"], tiles=round(distance, 1))
            if kind in FEUDAL_BUILDINGS:
                details.update(points=entity["build_points"], required=entity["required_points"],
                               hp=entity["hit_points"], max_hp=entity["max_hit_points"])
            if kind == "farm":
                farm = farms[ident]
                details.update(completed=complete(entity), on_screen=on_map, assigned_workers=farm["workers"],
                               work_state=farm["state"])
                if farm["possible_workers"]:
                    details["possible_workers"] = farm["possible_workers"]
        if show_label:
            shade = COLORS.get(tag[0], COLORS["T"])
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=shade, outline="black")
            draw.text((x + 4, y - 13), tag, fill=shade, stroke_width=2, stroke_fill="black")
        if on_map:
            details["approx_screen"] = [x, y]
        targets[ident] = entity
        descriptions.append(dict(id=ident, tag=tag, kind=kind, **details))
    return annotated, targets, descriptions
