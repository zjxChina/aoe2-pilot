"""Summarize observed food and scouting evidence for the XS Feudal objective."""

from math import dist

from ..trials.build_evidence import complete, deposit
from ..bridge.xs_bridge import available_worker
from .game_observation import scout_feedback


FOOD_KINDS = ("livestock", "berries", "hunt")
RECENT_GAME_SECONDS = 30
FOOD_TREND_MIN_GAME_S = 60
SCOUT_NEARBY_TILES = 6
SITE_REVIEW_TILES = 4
CAMERA_REACH_TILES = 17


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


def scout_berry_sites(snapshot, samples, full_views, actionable):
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
        if site["currently_actionable"] or any(abs(value - center) > CAMERA_REACH_TILES
                                                 for value, center in zip(site["tile"], snapshot.camera)):
            continue
        first = min(first_seen[row["id"]] for row in group)
        if any(view.game_s >= first and dist(site["tile"], view.camera[:2]) <= SITE_REVIEW_TILES
               for view in full_views):
            continue
        sites.append(dict(site=f"S{len(sites) + 1}", tile=site["tile"],
                          last_seen_game_s=site["last_seen_game_s"], bushes_seen=len(group)))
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
    return dict(tile=order["point"], viewed_game_s=snapshot.game_s, target_ids=targets,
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


def food_context(snapshot, samples, commands, actionable):
    """Use this session's samples only. Last-seen sites never become live targets."""
    actionable = set(actionable)
    through_now = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    full_views = [view for view in through_now if view.view_scope in ("full", "legacy")]
    last_seen = {row["id"]: (view.game_s, row) for view in through_now if view.view_scope != "compact"
                 for row in food_rows(view)}
    wild_food = {}
    for kind in FOOD_KINDS:
        rows = [row for row in snapshot.records(kind).values() if row["id"] in actionable and row["food"] > 0]
        wild_food[kind] = dict(targets=len(rows), remaining=sum(row["food"] for row in rows))
    food_ids = {ident for ident, (_, row) in last_seen.items() if row["food"] > 0} | set(snapshot.records("farm"))
    workers = snapshot.records("worker").values()
    recent = [sample for sample in through_now if snapshot.game_s - sample.game_s <= RECENT_GAME_SECONDS]
    gains = [after for before, after in zip(recent, recent[1:]) if after.food > before.food]
    dropoffs = [*snapshot.records("town_center").values(),
                *(entity for entity in snapshot.records("mill").values() if complete(entity))]
    delivery = next((evidence for entity in dropoffs
                     if (evidence := deposit(recent, entity, "food", recent[0].game_s)) is not None), None)
    return dict(actionable_wild_food=wild_food,
                workers_targeting_known_food=sum(row["target"] in food_ids and available_worker(row, reassign=True)
                                                for row in workers),
                workers_carrying_food=sum(row["food"] > 0 for row in workers),
                recent_stock=dict(window_game_s=snapshot.game_s - recent[0].game_s, start=recent[0].food,
                                  now=snapshot.food, increases=len(gains),
                                  last_increase_game_s=gains[-1].game_s if gains else None,
                                  observed_delivery_game_s=delivery["game_s"] if delivery else None),
                berry_sites=berry_sites(last_seen, snapshot, actionable),
                scout_berry_sites=scout_berry_sites(snapshot, through_now, full_views, actionable),
                scout_berry_review=scout_berry_review(snapshot, commands, actionable),
                last_scout=scout_food_observation(snapshot, commands, full_views))


def update_food_recovery(snapshot, food, previous, *, budget):
    """Keep an active recovery visible until the upgrade's food is available."""
    if snapshot.age != 0 or snapshot.feudal_state in (2, 4):
        return None

    recent = food["recent_stock"]
    active = previous and previous["state"] != "stock_ready"
    since = previous["since_game_s"] if active else snapshot.game_s
    if not budget["shortfall"]:
        return dict(task="restore_food_income", since_game_s=since, state="stock_ready", choices=[]) if active else None

    has_workers = food["workers_carrying_food"] or food["workers_targeting_known_food"]
    no_source = recent["window_game_s"] >= 15 and not has_workers
    has_trend = budget["window_game_s"] >= FOOD_TREND_MIN_GAME_S
    not_accumulating = has_trend and budget["net_change"] <= 0
    if not active and not no_source and not not_accumulating:
        return None

    if no_source:
        state = "needs_food_source"
    elif not_accumulating:
        state = "stock_not_accumulating"
    elif has_trend:
        state = "stock_growing"
    else:
        state = "awaiting_food_delivery"

    choices = []
    if any(bucket["targets"] for bucket in food["actionable_wild_food"].values()):
        choices.append("gather_visible_food")
    if food["berry_sites"] and not any(site["currently_actionable"] for site in food["berry_sites"]):
        choices.append("camera_recheck_known_berries")
    if food.get("scout_berry_sites"):
        choices.append("camera_check_scout_berry_site")
    review = food.get("scout_berry_review")
    if review and review["state"] == "no_current_target" and snapshot.records("scout"):
        choices.append("scout_reveal_berry_site")
    if snapshot.records("scout"):
        scout = food.get("last_scout")
        if scout and scout["state"] == "auto_scouting":
            choices.append("camera_check_auto_scout_area")
        else:
            choices.extend(("auto_scout", "scout_another_area"))
    if snapshot.farm_available is False and snapshot.wood >= snapshot.building_cost("mill"):
        choices.append("build_mill_to_unlock_farms")
    if snapshot.farm_available is not False and snapshot.wood >= snapshot.building_cost("farm"):
        choices.append("build_farm")
    income = budget.get("observed_income", 0)
    spending = budget.get("observed_spending", 0)
    if income:
        income_state = "observed_income_offset" if spending >= income and budget["net_change"] <= 0 else "income_observed"
    else:
        income_state = "work_seen_delivery_unconfirmed" if has_workers else "no_food_work_seen"
    return dict(task="restore_food_income", since_game_s=since, state=state, choices=choices,
                food_income_state=income_state)


def food_dispatch_summary(snapshot, food, workforce, budget, farms, placements):
    """Put current options next to the food shortfall and recent cash flow."""
    counts = workforce["gathering_by_resource"]
    farm_states = {state: [] for state in ("open", "occupied", "uncertain", "under_construction")}
    for ident, farm in farms.items():
        farm_states[farm["state"]].append(ident)
    pending_farms = [site["point"] for site in placements
                     if site["building"] == "farm" and site["state"] == "sent_pending"]
    berry_sites = food["berry_sites"] + food["scout_berry_sites"]
    remembered = next((site["tile"] for site in berry_sites if not site.get("currently_actionable")), None)
    return dict(shortfall=budget["shortfall"], food_workers=counts["food"], wood_workers=counts["wood"],
                idle_ids=workforce["idle_ids"], stalled_ids=workforce["stalled_ids"],
                active_food_work_seen=bool(counts["food"] or food["workers_targeting_known_food"]
                                           or food["workers_carrying_food"]),
                observed_food_income=budget["observed_income"], observed_food_spending=budget["observed_spending"],
                food_window_game_s=budget["window_game_s"], wood=snapshot.wood,
                new_farm_wood=snapshot.building_cost("farm"), farm_unlocked=snapshot.farm_available,
                wild_food_targets={kind: group["targets"] for kind, group in food["actionable_wild_food"].items()},
                berry_recheck_tile=remembered, farm_ids=farm_states, pending_farm_sites=pending_farms)


def update_food_plan(answer, previous):
    if not isinstance(answer, dict) or "food_plan" not in answer:
        return previous
    proposed = answer["food_plan"]
    if proposed is None:
        return None
    fields = ("purpose", "next_step", "review_when")
    if isinstance(proposed, dict) and all(isinstance(proposed.get(key), str) and proposed[key].strip()
                                          for key in fields):
        return {key: proposed[key].strip()[:120] for key in fields}
    return previous
