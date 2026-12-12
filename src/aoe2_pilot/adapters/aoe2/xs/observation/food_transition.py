"""Summarize observed food and scouting evidence."""

from collections import defaultdict
from math import dist

from ..trials.build_evidence import complete, deposit
from ..bridge.xs_bridge import LABELS, SOURCES, available_worker
from .game_observation import scout_feedback
from .workforce import source_status


FOOD_KINDS = ("livestock", "berries", "hunt")
RECENT_GAME_SECONDS = 30
SCOUT_NEARBY_TILES = 6
SITE_REVIEW_TILES = 4
CAMERA_REACH_TILES = 17


FOOD_CONTINUITY_GUIDE = (
    "food_continuity 将现有采食来源、仍在携粮的村民和能马上派工的目标分开。"
    "余量为 null 时，当前没有读到可靠余量。羊、浆果、狩猎和农田可以同时供粮。"
    "unattended_carcasses 列出本轮还有余量、暂未观察到采集岗位的尸体。盖房后追加的采集要等施工结束。"
    "趁羊或浆果还在产粮，可在 pending_items 里记下你选的接续来源和下一步。已知地点可填 site，回查条件由你写入 review_if。"
    "已有同一安排时沿用待办编号更新。你可以维持现有采食，同时决定是否准备另一处食物或开田。"
    "food_handoffs 记录近期采食安排的新来源。只有 first_delivery_observed 表示已核对该来源的首次交粮。"
    "开始赶路、带粮或全局库存上涨时，仍可能等待该来源的交粮证据。"
    "owned_livestock 是可移动的己方活家畜。straight_tiles 估算到最近已完工交粮点的可用交付格。"
    "赶家畜用 move，target 可直接用 livestock_dropoffs 的编号，交粮点在画面外也可以下令。"
    "可结合现有食物余量，提前比较接羊、继续采集和新开田。"
    "food_recovery_options 并列显示当前食物、可造田的位置和旧浆果点的回查。"
    "workers_from_depleted_food 是原食物已采空的村民，直到新食物有实测交粮，或已证实转入其他采集工作。"
    "结合他们当前的岗位、open_farms 和 farm_budget 决定如何安排。"
    "berry_rechecks 的 last_seen_remaining 是上次观测余量，current_remaining 为 null 表示本轮余量未知。"
    "farm_builds 是可委托选址的建造参数，仍须自行选择一名村民；reassign_worker_ids 按当前岗位列出，"
    "改派时填 reassign:true。回查后用新观察的资源编号。"
)
INDEPENDENT_FOOD_GUIDE = (
    "已可采的食物和独立建造可以同批下令。只有后项必须等前项被受理时才填 depends_on；"
    "需要地基完工才能做的派工留到新观察。"
)


def visible_carcasses(snapshot):
    return {ident: row for ident, row in snapshot.entities.items()
            if row["kind"] in ("livestock", "hunt") and row.get("life_state") == "dead" and row["food"] > 0}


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
    result = dict(current_work=worked, workers_carrying_food=sorted(carrying),
                  current_targets=ordinary, retaliating_hunt_targets=risky,
                  open_farms=[target for target in open_farms if target not in rejected_targets])
    unattended = []
    for ident, row in visible_carcasses(snapshot).items():
        tag = f"{LABELS[row['kind']]}{ident}"
        work = worked.get(tag, {})
        if not work.get("worker_ids") and not work.get("possible_worker_ids"):
            unattended.append(dict(target=tag, remaining=row["food"]))
    if unattended:
        result["unattended_carcasses"] = unattended
    return result


def food_rows(snapshot):
    return (row for row in snapshot.entities.values() if row["kind"] in FOOD_KINDS)


def livestock_life_state(snapshot, row, samples):
    """Read the XS state, with food-loss evidence for older snapshots."""
    if row.get("life_state") in ("alive", "dead"):
        return row["life_state"]
    ident = row["id"]
    if ident in snapshot.owned_livestock:
        return "alive"
    last_alive = next((view.owned_livestock[ident] for view in reversed(samples)
                       if ident in view.owned_livestock), None)
    if last_alive is not None and last_alive.get("food", -1) > row["food"]:
        return "dead"
    return "unknown"


def food_remaining_trends(snapshot, full_views, actionable):
    """Compare recent readings of the same natural food object."""
    earlier = {view.game_s: view for view in full_views if view.game_s < snapshot.game_s}
    recent = [*(earlier[second] for second in sorted(earlier)[-2:]), snapshot]
    visible = [view for view in recent if view.view_scope in ("full", "legacy")]
    sources = {row["id"]: row["kind"] for row in food_rows(snapshot) if row["id"] in actionable}
    for view in reversed(visible):
        for worker in view.records("worker").values():
            for target in (worker["target"], worker.get("secondary_target")):
                kind = view.entities.get(target, {}).get("kind")
                if kind in FOOD_KINDS:
                    sources.setdefault(target, kind)

    trends = {}
    for ident, kind in sorted(sources.items()):
        readings = []
        for view in visible:
            row = view.entities.get(ident, {})
            if row.get("kind") == kind and row.get("food", -1) >= 0:
                readings.append(dict(game_s=view.game_s, remaining=row["food"]))
        current = readings[-1]["remaining"] if readings and readings[-1]["game_s"] == snapshot.game_s else None
        entry = dict(current_remaining=current, readings=readings, trend="unknown")
        if current is not None and len(readings) >= 2:
            change = current - readings[0]["remaining"]
            trend = "decreasing" if change < 0 else "increasing" if change > 0 else "stable"
            entry.update(trend=trend, observed_change=change)
        trends[f"{LABELS[kind]}{ident}"] = entry
    return trends


def berry_groups(last_seen):
    berries = sorted(((second, row) for second, row in last_seen.values()
                      if row["kind"] == "berries" and row["food"] > 0), key=lambda item: -item[0])
    for _ in range(2):
        if not berries:
            break
        _, anchor = berries[0]
        point = anchor["position"][:2]
        nearby = [(seen, row) for seen, row in berries if dist(point, row["position"][:2]) <= 5]
        group = {row["id"] for _, row in nearby}
        berries = [(seen, row) for seen, row in berries if row["id"] not in group]
        yield point, group, max(seen for seen, _ in nearby)


def berry_sites(last_seen, snapshot, actionable):
    return [dict(tile=point, last_seen_game_s=seen, last_seen_bushes=len(group),
                 currently_actionable=bool(group & actionable), distance_from_camera=round(dist(point, snapshot.camera[:2]), 1))
            for point, group, seen in berry_groups(last_seen)]


def scout_berry_sites(snapshot, samples, full_views, actionable, camera_steps):
    first_seen = {}
    last_seen = {}
    for view in samples:
        for row in view.scout_berries.values():
            first_seen.setdefault(row["id"], view.game_s)
            last_seen[row["id"]] = view.game_s, row

    sites = []
    for index, (point, group, seen) in enumerate(berry_groups(last_seen), 1):
        reachable = all(abs(value - center) <= CAMERA_REACH_TILES for value, center in zip(point, snapshot.camera))
        entry = dict(site=f"S{index}", tile=point, last_seen_game_s=seen,
                     bushes_seen=len(group), source_ids=sorted(group), camera_reachable=reachable, state="unreviewed")
        if group & actionable:
            sites.append(dict(entry, state="visible"))
            continue
        first = min(first_seen[ident] for ident in group)
        last_check = next((view for view in reversed(full_views)
                           if view.game_s >= first and dist(point, view.camera[:2]) <= SITE_REVIEW_TILES),
                          None)
        if last_check is not None:
            entry.update(state="reviewed_no_current_target", last_checked_game_s=last_check.game_s,
                         currently_centered=dist(point, snapshot.camera[:2]) <= SITE_REVIEW_TILES,
                         new_sighting_after_check=seen > last_check.game_s)
            if any(row["food"] > 0 and dist(point, row["position"][:2]) <= 5
                   for row in last_check.records("berries").values()):
                entry["state"] = "previously_seen_no_current_target"
        if not reachable and camera_steps:
            entry["toward"] = min(camera_steps, key=lambda direction: dist(point, camera_steps[direction]))
        sites.append(entry)
    return sites


def scout_berry_review(snapshot, commands, actionable, full_views):
    """Keep the last inconclusive berry check available after the camera leaves."""
    if snapshot.view_scope not in ("full", "legacy"):
        return None
    for order in reversed(commands):
        if order["action"] != "camera" or order["game_s"] > snapshot.game_s:
            continue
        destination = order.get("site_destination") or {}
        site = destination.get("site", order.get("site")) or ""
        point = destination.get("tile", order.get("point"))
        if point is not None and (site.startswith("berries-") or (site.startswith("S") and site[1:].isdecimal())):
            break
    else:
        return None
    checked = next((view for view in reversed(full_views) if view.game_s >= order["game_s"]
                    and dist(point, view.camera[:2]) <= SITE_REVIEW_TILES), None)
    if checked is None:
        return None
    targets = sorted(row["id"] for row in snapshot.records("berries").values()
                     if row["id"] in actionable and row["food"] > 0
                     and dist(point, row["position"][:2]) <= 5)
    centered = checked is snapshot
    if not centered and not targets and any(dist(point, row["position"][:2]) <= 5
                                            for row in checked.records("berries").values()):
        return None  # The earlier view already resolved the question about visibility.
    return dict(site=site, tile=point, viewed_game_s=checked.game_s, currently_centered=centered,
                target_ids=targets, state="targets_visible" if targets else "no_current_target")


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
    cutoff = snapshot.game_s, snapshot.view_request
    last_seen = {row["id"]: (view.game_s, row) for view in (*samples, snapshot)
                 if (view.game_s, view.view_request) <= cutoff and view.view_scope != "compact"
                 for row in food_rows(view) if row["food"] >= 0}
    workers = snapshot.records("worker").values()
    workers_by_target = defaultdict(list)
    for worker in workers:
        if available_worker(worker, reassign=True):
            workers_by_target[worker["target"]].append(worker["id"])
    wild_food = {}
    food_choices = dict(ordinary_targets=[], hunt_with_retaliation_risk=[], confirmed_depleted=[])
    current_food_targets = set()
    for kind in FOOD_KINDS:
        known = snapshot.records(kind).values()
        rows = [row for row in known if row["id"] in actionable and row["food"] > 0]
        current_food_targets.update(row["id"] for row in rows)
        wild_food[kind] = dict(targets=len(rows), remaining=sum(row["food"] for row in rows) if rows else None)
        ordinary = []
        for row in rows:
            entry = source_status(kind, row["id"], row)
            if kind == "livestock":
                entry["life_state"] = livestock_life_state(snapshot, row, through_now)
            if assigned := workers_by_target.get(row["id"]):
                entry["worker_ids"] = sorted(assigned)
            risky = entry.get("can_retaliate")
            (food_choices["hunt_with_retaliation_risk"] if risky else ordinary).append(entry)
        if kind == "livestock":
            ordinary.sort(key=lambda entry: entry["life_state"] != "dead")
        food_choices["ordinary_targets"].extend(ordinary)
        food_choices["confirmed_depleted"].extend(
            f"{LABELS[kind]}{row['id']}" for row in known if row["food"] == 0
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
                remaining_trends=food_remaining_trends(snapshot, full_views, current_food_targets),
                workers_targeting_known_food=sum(row["target"] in food_ids and available_worker(row, reassign=True)
                                                for row in workers),
                workers_carrying_food=sum(row["food"] > 0 for row in workers),
                recent_stock=dict(window_game_s=snapshot.game_s - recent[0].game_s, start=recent[0].food,
                                  now=snapshot.food, increases=len(gains),
                                  last_increase_game_s=gains[-1].game_s if gains else None,
                                  observed_delivery_game_s=delivery["game_s"] if delivery else None),
                berry_sites=berry_sites(last_seen, snapshot, current_food_targets),
                scout_berry_sites=scout_berry_sites(snapshot, through_now, full_views, current_food_targets, camera_steps),
                scout_berry_review=scout_berry_review(snapshot, commands, current_food_targets, full_views),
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
