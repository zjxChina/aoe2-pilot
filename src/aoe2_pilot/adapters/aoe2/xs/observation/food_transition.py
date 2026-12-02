"""Summarize observed food and scouting evidence."""

from collections import defaultdict
from math import dist

from ..trials.build_evidence import complete, deposit
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, LABELS, SOURCES, available_worker
from .game_observation import scout_feedback
from .work_continuity import source_status


FOOD_KINDS = ("livestock", "berries", "hunt")
RECENT_GAME_SECONDS = 30
SCOUT_NEARBY_TILES = 6
SITE_REVIEW_TILES = 4
CAMERA_REACH_TILES = 17


FOOD_CONTINUITY_GUIDE = (
    "food_continuity 将现有采食来源、仍在携粮的村民和能马上派工的目标分开。"
    "余量为 null 时，当前没有读到可靠余量。羊、浆果、狩猎和农田可以同时供粮。"
    "现有来源仍有产出时，也可以给其他村民安排另一处来源或开田。"
)
INDEPENDENT_FOOD_GUIDE = (
    "已可采的食物和独立建造可以同批下令。只有后项必须等前项被受理时才填 depends_on；"
    "需要地基完工才能做的派工留到新观察。"
)


def food_continuity(snapshot, descriptions, *, open_farms=(), rejected_targets=()):
    """Keep documented work separate from food sources available to a new order."""
    worked = {}
    carrying = []
    for row in descriptions:
        if row["kind"] != "worker":
            continue
        if row["food"] > 0:
            carrying.append(row["id"])
        job = row.get("current_job", {})
        if job.get("kind") not in SOURCES["food"]:
            continue
        source = worked.setdefault(job["target"], dict(kind=job["kind"], remaining=job.get("remaining"), worker_ids=[]))
        workers = "possible_worker_ids" if job.get("source_unconfirmed") else "worker_ids"
        source.setdefault(workers, []).append(row["id"])
        if job["phase"] == "returning_to_dropoff":
            source.setdefault("returning_worker_ids", []).append(row["id"])

    ordinary, risky = {}, []
    for row in descriptions:
        kind, tag = row["kind"], row["tag"]
        if kind not in FOOD_KINDS or tag in rejected_targets:
            continue
        food = source_status(kind, row["id"], snapshot.entities[row["id"]])
        if food.get("remaining", 0) <= 0:
            continue
        if food.get("can_retaliate"):
            risky.append(tag)
        else:
            ordinary.setdefault(kind, []).append(tag)
    return dict(current_work=worked, workers_carrying_food=sorted(carrying),
                current_targets=ordinary, retaliating_hunt_targets=risky,
                open_farms=[target for target in open_farms if target not in rejected_targets])


def food_rows(snapshot):
    return (row for row in snapshot.entities.values() if row["kind"] in FOOD_KINDS)


def berry_sites(last_seen, snapshot, actionable):
    sites = []
    berries = sorted(((second, row) for second, row in last_seen.values()
                      if row["kind"] == "berries" and row["food"] > 0), key=lambda item: -item[0])
    while berries and len(sites) < 2:
        _, anchor = berries[0]
        point = anchor["position"][:2]
        nearby = [(seen, row) for seen, row in berries if dist(point, row["position"][:2]) <= 5]
        group = {row["id"] for _, row in nearby}
        berries = [(seen, row) for seen, row in berries if row["id"] not in group]
        sites.append(dict(tile=point, last_seen_game_s=max(seen for seen, _ in nearby),
                          last_seen_bushes=len(nearby), currently_actionable=bool(group & actionable),
                          distance_from_camera=round(dist(point, snapshot.camera[:2]), 1)))
    return sites


def scout_berry_sites(snapshot, samples, full_views, actionable, camera_steps):
    first_seen = {}
    last_seen = {}
    for view in samples:
        for row in view.scout_berries.values():
            first_seen.setdefault(row["id"], view.game_s)
            last_seen[row["id"]] = view.game_s, row

    sites = []
    for site in berry_sites(last_seen, snapshot, actionable):
        group = [row for _, row in last_seen.values()
                 if dist(site["tile"], row["position"][:2]) <= 5]
        if site["currently_actionable"]:
            continue
        first = min(first_seen[row["id"]] for row in group)
        last_check = next((view for view in reversed(full_views)
                           if view.game_s >= first and dist(site["tile"], view.camera[:2]) <= SITE_REVIEW_TILES),
                          None)
        reviewed_at = last_check.game_s if last_check is not None else None
        reachable = all(abs(value - center) <= CAMERA_REACH_TILES
                        for value, center in zip(site["tile"], snapshot.camera))
        entry = dict(site=f"S{len(sites) + 1}", tile=site["tile"], last_seen_game_s=site["last_seen_game_s"],
                     bushes_seen=len(group), camera_reachable=reachable,
                     state="unreviewed" if reviewed_at is None else "reviewed_no_current_target")
        if reviewed_at is not None:
            entry["last_checked_game_s"] = reviewed_at
            entry["currently_centered"] = dist(site["tile"], snapshot.camera[:2]) <= SITE_REVIEW_TILES
            entry["new_sighting_after_check"] = site["last_seen_game_s"] > reviewed_at
            if any(row["food"] > 0 and dist(site["tile"], row["position"][:2]) <= 5
                   for row in last_check.records("berries").values()):
                entry["state"] = "previously_seen_no_current_target"
        if not reachable and camera_steps:
            entry["toward"] = min(camera_steps, key=lambda direction: dist(site["tile"], camera_steps[direction]))
        sites.append(entry)
    return sites


def scout_berry_review(snapshot, commands, actionable):
    """Report the result of inspecting a remembered sighting in the current full view."""
    order = next((item for item in reversed(commands)
                  if item["action"] == "camera" and (item.get("site") or "").startswith("S")
                  and item["game_s"] <= snapshot.game_s), None)
    if (order is None or snapshot.view_scope not in ("full", "legacy")
            or dist(order["point"], snapshot.camera[:2]) > SITE_REVIEW_TILES):
        return None
    berries = snapshot.records("berries").values()
    targets = sorted(row["id"] for row in berries if row["id"] in actionable and row["food"] > 0
                     and dist(order["point"], row["position"][:2]) <= 5)
    return dict(site=order["site"], tile=order["point"], viewed_game_s=snapshot.game_s, target_ids=targets,
                state="targets_visible" if targets else "no_current_target")


def scout_food_observation(snapshot, commands, full_views):
    result = scout_feedback(snapshot, commands)
    if result and result["state"] == "auto_scouting":
        return result
    order = next((item for item in reversed(commands) if item["action"] == "scout"), None)
    if not result or not order:
        return result
    seen = set()
    sightings = []
    last_checked = None
    for view in full_views:
        food = [row for row in food_rows(view) if row["food"] > 0]
        scout = view.records("scout").get(order["target"])
        if view.game_s > order["game_s"] and scout and dist(scout["position"][:2], view.camera[:2]) <= 12:
            if dist(scout["position"][:2], order["start"]) >= 1:
                last_checked = view.game_s
                sightings.extend(row for row in food
                                 if row["id"] not in seen
                                 and dist(row["position"][:2], scout["position"][:2]) <= SCOUT_NEARBY_TILES)
        seen.update(row["id"] for row in food)
    if sightings:
        food_result = "new_food_seen_near_scout"
    elif last_checked is not None:
        food_result = "no_new_food_in_checked_view"
    else:
        food_result = "scout_area_not_rechecked_yet"
    return dict(result, food_result=food_result, last_checked_view_game_s=last_checked,
                new_food=[dict(kind=row["kind"], tile=row["position"][:2]) for row in sightings[:4]])


def food_context(snapshot, samples, commands, actionable, *, camera_steps=None):
    """Use this session's samples only. Last-seen sites never become live targets."""
    actionable = set(actionable)
    through_now = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    full_views = [view for view in through_now if view.view_scope in ("full", "legacy")]
    last_seen = {row["id"]: (view.game_s, row) for view in through_now if view.view_scope != "compact"
                 for row in food_rows(view)}
    workers = snapshot.records("worker").values()
    workers_by_target = defaultdict(list)
    for worker in workers:
        if available_worker(worker, reassign=True):
            workers_by_target[worker["target"]].append(worker["id"])
    wild_food = {}
    food_choices = dict(ordinary_targets=[], hunt_with_retaliation_risk=[], confirmed_depleted=[])
    for kind in FOOD_KINDS:
        known = snapshot.records(kind).values()
        rows = [row for row in known if row["id"] in actionable and row["food"] > 0]
        wild_food[kind] = dict(targets=len(rows), remaining=sum(row["food"] for row in rows) if rows else None)
        for row in rows:
            entry = source_status(kind, row["id"], row)
            if assigned := workers_by_target.get(row["id"]):
                entry["worker_ids"] = sorted(assigned)
            risky = entry.get("can_retaliate")
            food_choices["hunt_with_retaliation_risk" if risky else "ordinary_targets"].append(entry)
        food_choices["confirmed_depleted"].extend(
            f"{LABELS[kind]}{row['id']}" for row in known if row["food"] <= 0
            and last_seen.get(row["id"], (None,))[0] == snapshot.game_s
            and any(view.entities.get(row["id"], {}).get("food", 0) > 0 for view in full_views[-4:])
        )
    food_ids = {ident for ident, (_, row) in last_seen.items() if row["food"] > 0} | set(snapshot.records("farm"))
    recent = [sample for sample in through_now if snapshot.game_s - sample.game_s <= RECENT_GAME_SECONDS]
    gains = [after for before, after in zip(recent, recent[1:]) if after.food > before.food]
    dropoffs = [*snapshot.records("town_center").values(),
                *(entity for entity in snapshot.records("mill").values() if complete(entity))]
    delivery = next((evidence for entity in dropoffs
                     if (evidence := deposit(recent, entity, "food", recent[0].game_s)) is not None), None)
    return dict(actionable_wild_food=wild_food, food_choices=food_choices,
                workers_targeting_known_food=sum(row["target"] in food_ids and available_worker(row, reassign=True)
                                                for row in workers),
                workers_carrying_food=sum(row["food"] > 0 for row in workers),
                recent_stock=dict(window_game_s=snapshot.game_s - recent[0].game_s, start=recent[0].food,
                                  now=snapshot.food, increases=len(gains),
                                  last_increase_game_s=gains[-1].game_s if gains else None,
                                  observed_delivery_game_s=delivery["game_s"] if delivery else None),
                berry_sites=berry_sites(last_seen, snapshot, actionable),
                scout_berry_sites=scout_berry_sites(snapshot, through_now, full_views, actionable, camera_steps),
                scout_berry_review=scout_berry_review(snapshot, commands, actionable),
                last_scout=scout_food_observation(snapshot, commands, full_views))


def food_status(food, allocation):
    """Report observed activity and cash flow using the shared dispatch candidates."""
    balance = allocation["resources"]["food"]
    return dict(window_game_s=allocation["window_game_s"],
                stock=balance["stock"], net_change=balance["net"],
                observed_income=balance["income_seen"], observed_spending=balance["spending_seen"],
                food_workers=balance["workers"],
                active_food_work_seen=bool(balance["workers"] or food["workers_targeting_known_food"]
                                           or food["workers_carrying_food"]),
                current_targets=balance["current_targets"],
                recently_rejected_targets=balance.get("recently_rejected_targets", []))


def update_food_plan(answer, previous):
    if not isinstance(answer, dict) or "food_plan" not in answer:
        return previous
    proposed = answer["food_plan"]
    if proposed is None:
        return None
    fields = ("purpose", "next_step", "review_when")
    if isinstance(proposed, dict) and all(isinstance(proposed.get(key), str) and proposed[key].strip()
                                          for key in fields):
        plan = {key: proposed[key].strip()[:120] for key in fields}
        buildings = proposed.get("planned_buildings")
        if isinstance(buildings, list) and all(isinstance(kind, str) and kind in FEUDAL_BUILDINGS
                                               for kind in buildings) and len(buildings) <= 6:
            plan["planned_buildings"] = buildings
        return plan
    return previous
