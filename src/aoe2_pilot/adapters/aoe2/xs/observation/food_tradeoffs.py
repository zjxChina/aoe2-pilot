"""Present current resource options for pending reviews and food tradeoffs."""

import json
from math import dist

from ..actions.building_space import existing_delivery
from ..bridge.xs_bridge import LABELS
from .production import villager_tasks_covered
from .resource_report import dropoff_site_option
from .staffing_balance import farm_build_options, staffing_candidates
from .work_area import WORK_AREA_TILES


RESOURCE_REVIEW_HEADING = "到期待办可用的资源操作"
FOOD_TRADEOFF_HEADING = "食物接续、木材与出村取舍"


def livestock_return_options(snapshot, continuity, pending_moves):
    """Keep unassigned livestock outside delivery areas available until they are on a route."""
    if not (dropoffs := continuity.get("livestock_dropoffs")):
        return {}
    assigned = {target for row in snapshot.records("worker").values()
                for target in (row.get("target"), row.get("secondary_target"))}
    available = snapshot.owned_livestock.keys() - assigned - pending_moves
    actors = sorted(row["id"] for row in continuity["owned_livestock"] if row["id"] in available
                    and row.get("straight_tiles", 0) > WORK_AREA_TILES)
    return dict(actors=actors, dropoff_targets=[row["tag"] for row in dropoffs]) if actors else {}


def livestock_dropoffs(snapshot, main_area):
    areas = []
    for area in (main_area, (main_area or {}).get("other_area")):
        if not area or not (workers := area["work_sources"].get("livestock")):
            continue
        sheep = [snapshot.entities[ident] for ident in area["current_resource_ids"]
                 if snapshot.entities[ident]["kind"] == "livestock" and snapshot.entities[ident]["food"] > 0]
        if not sheep:
            continue
        distance, dropoffs = existing_delivery(snapshot, "food", [row["position"][:2] for row in sheep])
        info = dict(site=area["site"], assigned_workers=workers, current_remaining=sum(row["food"] for row in sheep),
                    nearest_completed_dropoffs=dropoffs,
                    median_straight_tiles=None if distance is None else round(distance, 1))
        if len(area["work_sources"]) == 1 and (delivery := area.get("confirmed_delivery")):
            info["recent_area_delivery"] = {key: delivery[key] for key in ("id", "kind", "game_s")}
        areas.append(info)
    return areas


def berry_supply_time(site, targets, trends, game_s):
    """Project consumption only from equal sets of visible berry objects."""
    labels = {f"{LABELS['berries']}{ident}" for ident in site.get("source_ids", ())} & targets
    if not labels or len(labels) != site["current_target_count"]:
        return None
    tables = [{row["game_s"]: row["remaining"] for row in trends.get(label, {}).get("readings", ())}
              for label in labels]
    shared = set.intersection(*(set(table) for table in tables))
    if len(shared) < 2:
        return None
    first, last = min(shared), max(shared)
    remaining = sum(table[last] for table in tables)
    used = sum(table[first] for table in tables) - remaining
    if last != game_s or remaining != site["current_remaining"] or used <= 0:
        return None
    return round(remaining * (last - first) / used)


def food_supply_after_delivery(tradeoffs, production, delivered_work, *, first_delivery, planned_villager_target,
                               food_workers, redirected_jobs=()):
    """Report the current food budget and the original cohort's jobs after a verified handoff."""
    food, wood, training = (tradeoffs[key] for key in ("food", "wood", "training"))
    pending = training["accepted_pending_births_at_least"]
    orders = [row["remaining_after_accepted_orders"] for row in training["task_births"].values()]
    if planned_villager_target is not None:
        orders.append(None if pending is None else max(0, planned_villager_target - production["villagers_alive"] - pending))
    remaining_orders = max(orders) if orders and None not in orders else None
    unit_cost = training["villager_food_cost"]
    unpaid_training_food = remaining_orders * unit_cost if remaining_orders is not None and unit_cost is not None else None
    goal = food["stock_goal"]
    income = sum(food["observed_income_by_source"].values())
    spending = food["observed_spending"]
    remaining = {}
    for target in food["gather_targets"]:
        if (amount := target.get("remaining")) is not None:
            kind = target["kind"]
            remaining[kind] = remaining.get(kind, 0) + amount
    first_delivery = first_delivery or max(
        (work["first_delivery"] for work in delivered_work.values()), key=lambda event: event["game_s"])
    linked_workers = {job["id"] for work in delivered_work.values() for job in work["current_jobs"]}
    unlinked_workers = [job for job in redirected_jobs if job["id"] not in linked_workers]
    return dict(
        first_delivery=first_delivery,
        food=dict(stock=food["stock"], workers=food_workers, window_game_s=food["window_game_s"],
                  observed_income=income, observed_spending=spending,
                  current_target_remaining_by_source=remaining,
                  stock_goal=goal, food_needed_for_stock_goal_and_orders=(
                      max(0, goal + unpaid_training_food - food["stock"])
                      if goal is not None and unpaid_training_food is not None else None)),
        training=dict(accepted_pending_births_at_least=pending, remaining_orders=remaining_orders,
                      villager_food_cost=unit_cost, unpaid_food=unpaid_training_food),
        farm=dict(wood_stock=wood["stock"], open_farms=food["open_farms"], **wood["farm"]),
        temporary_work_reviews={
            ident: {key: work[key] for key in ("state", "current_targets", "current_jobs")}
            for ident, work in delivered_work.items()},
        **({"unlinked_temporary_workers": unlinked_workers} if unlinked_workers else {}),
    )


def food_tradeoff_context(snapshot, facts, allocation, production, training_progress, *,
                          remaining_trends, lumber_camp_state, food_goal, due_items,
                          recent_reassignments=(), food_area=None, livestock_returns=None, livestock_routes=None,
                          delivered_work=None, first_delivery=None, redirected_jobs=(), planned_villager_target=None):
    food = facts["food"]
    resource_report = allocation["resource_report"]
    food_report = resource_report["food"]
    farm = dict(facts["farm"])
    open_farms = farm.pop("open_farms")
    farm["build_options"] = farm_build_options(allocation["staffing"])["farm_builds"]
    wood = facts["wood"]["stock"]
    wood_budget = dict(stock=wood, farm=farm, lumber_camp=dict(state=lumber_camp_state))
    lumber_camp_cost = snapshot.building_cost("lumber_camp")
    if lumber_camp_state == "not_built":
        wood_budget["lumber_camp"].update(wood_cost=lumber_camp_cost, wood_shortfall=max(0, lumber_camp_cost - wood))
        wood_budget["wood_shortfall_for_farm_and_camp"] = max(0, farm["wood_cost"] + lumber_camp_cost - wood)
    if not snapshot.records("mill"):
        mill_cost = snapshot.building_cost("mill")
        wood_budget["mill"] = dict(wood_cost=mill_cost, wood_shortfall=max(0, mill_cost - wood))
        if lumber_camp_state == "not_built":
            total = mill_cost + lumber_camp_cost
            wood_budget["mill_and_lumber_camp"] = dict(total_wood=total, wood_shortfall=max(0, total - wood))
    next_villager_cost = production["villager_food_cost"]
    sources = {kind: dict(reading) for kind, reading in food["current_work_by_source"].items()}
    if "farm" in sources:
        sources["farm"].pop("remaining_by_target")

    berry_sites = [site for site in food_report["sites"] if site["resource_kind"] == "berries"]
    berry_targets = {target["target"] for target in food_report["ordinary_targets"]
                     if target["kind"] == "berries"}
    visible_berry_sites = [dict(
        site=site["site"], build_anchor=site["build_anchor"], current_target_count=site["current_target_count"],
        current_remaining=site["current_remaining"], nearest_dropoff=site.get("nearest_dropoff"),
        estimated_game_s_at_observed_rate=berry_supply_time(site, berry_targets, remaining_trends, snapshot.game_s),
    ) for site in berry_sites if site.get("build_anchor")]
    berry_rechecks = [dict(dropoff_site_option(site), state=site["state"], current_remaining=None)
                     for site in berry_sites if site["current_target_count"] == 0
                     and (site.get("camera_action") or site.get("scout_action") or site.get("scout_state")
                          or site.get("position_only_resources")
                          or (site.get("last_seen_remaining") or 0) > 0)]
    sheep_delivery = livestock_dropoffs(snapshot, food_area)
    returning = {}
    for actor, (order, state) in (livestock_routes or {}).items():
        target = order["target"]
        row = returning.setdefault((target, tuple(order["point"]), state), dict(
            actors=[], target=target, point=order["point"], state=state))
        row["actors"].append(actor)
    tradeoffs = dict(
        **({"livestock_return_options": livestock_returns} if livestock_returns else {}),
        **({"livestock_on_route": list(returning.values())} if returning else {}),
        food=dict(stock=food["stock"], stock_goal=food_goal, observed_income_by_source=food["observed_income_by_source"],
                  observed_spending=food["observed_spending"], window_game_s=facts["window_game_s"],
                  current_sources=sources, gather_targets=food_report["ordinary_targets"],
                  remaining_trends=remaining_trends,
                  **({"livestock_dropoffs": sheep_delivery} if sheep_delivery else {}),
                  visible_berry_sites=visible_berry_sites,
                  berry_rechecks=berry_rechecks, open_farms=open_farms,
                  hunt_with_retaliation_risk=food_report["hunt_with_retaliation_risk"]),
        idle_worker_ids=facts["idle_worker_ids"],
        wood=wood_budget,
        training=dict(villager_food_cost=next_villager_cost, food_after_one=food["stock"] - next_villager_cost,
                      accepted_pending_births_at_least=facts["pending_births_at_least"],
                      task_births=training_progress, population_room=production["population_room"]),
    )
    if recent_reassignments:
        tradeoffs["recent_reassignments"] = recent_reassignments
    delivered_work = delivered_work or {}
    supply_note = ""
    if first_delivery or delivered_work:
        tradeoffs["food_supply_after_delivery"] = food_supply_after_delivery(
            tradeoffs, production, delivered_work, first_delivery=first_delivery,
            planned_villager_target=planned_villager_target, food_workers=food["workers"],
            redirected_jobs=redirected_jobs)
        supply_note = ("food_supply_after_delivery 同时给出首次交粮、近期收支、可采余量、"
                       "待排村民的粮食开销、造田预算和临时改派者的当前岗位。"
                       "未付的训练开销按已受理队列估算，null 表示余单或费用尚未确认。")
    training_note = ""
    if villager_tasks_covered(training_progress):
        _, reassignable = staffing_candidates(snapshot.records("worker"))
        tradeoffs["training"]["reassign_worker_ids_by_resource"] = {
            stock: ids for stock, balance in allocation["resources"].items()
            if stock != "food" and (ids := sorted(reassignable.intersection(balance["worker_ids"])))
        }
        training_note = ("村民任务已有在场或待出生的人覆盖。比较调现有人手和再出村。"
                         "reassign_worker_ids_by_resource 是可考虑离开原岗位的村民。"
                         "可接手空田、采食目标和新田费用见本段。再排村民先付食物，"
                         "还要等队首处理、新人出生和上岗。结合本轮岗位与支出决定是否继续出村。")
    reassign_note = ("可用 temporary_work.action_id 把 recent_reassignments 中已受理的改派关联到待办，"
                     "回查条件由你用 review_if 填写。" if recent_reassignments else "")
    livestock_note = ("livestock_return_options 列出仍在交粮区外、可赶回且尚未安排采集的己方活家畜。"
                      "可用 move，从 dropoff_targets 选交粮点。何时送、送去哪由你决定。" if livestock_returns else "")
    if returning:
        livestock_note += ("livestock_on_route 中 in_transit 表示位置已变化、正在赶路，"
                           "movement_unconfirmed 表示刚下令，位置待更新。需要改去另一处时可指定新目的地。")
    if any(target["kind"] == "livestock" for target in food_report["ordinary_targets"]):
        livestock_note += ("牲畜的 life_state 为 dead 表示已死，alive 表示活体，unknown 表示状态未知。"
                           "牲畜死后，剩余的肉会随游戏时间自动减少，没人采也会腐坏。"
                           "尽量集中人手，把已经宰的同一只尽快采完。补房优先考虑空闲村民或能暂时调开的伐木工，"
                           "让正在采羊的人继续采。确实需要调人时，可以先安排接手。可让下一只活羊先回家等候。"
                           "直接派工采活体，或把新人集结点指向活体，都可能提前宰杀。")
    prompt = (f"{FOOD_TRADEOFF_HEADING}\n" + json.dumps(tradeoffs, ensure_ascii=False, separators=(",", ":"))
              + "\n" + livestock_note
              + "remaining_trends 按同一目标列出近期实测余量，unknown 表示样本不足或本轮余量不可见。"
              "旧来源还在产粮时可以提前回查下一处，回看仍无可采编号时可比较补视野、改采其他食物和接手空田的首次交粮时间。"
              "磨坊服务区比较。livestock_dropoffs 给出当前羊区的余量、已有交粮点和到可用交付格的距离估算，"
              "其中 recent_area_delivery 为已观察交粮。visible_berry_sites 给出可接续的果区、可采余量和最近交粮点。"
              "estimated_game_s_at_observed_rate 是按同一批果丛近期消耗估计的剩余游戏秒数，null 为暂无可估算的消耗。"
              "berry_rechecks 里的 camera_action 用于回看，scout_action 用于补视野。派工用新观察确认的编号。"
              "mill_and_lumber_camp 给出若同时新建磨坊和伐木场的总木耗及当前缺口。"
              "open_farms 是本轮确认可接手的空田。build_options 是可尝试的新田选址，建造者由你选。"
              "若把食物接续或开田延到后面，"
              "用 pending_items 记下下一步和 review_if。临时改派可在同一待办写 temporary_work，由派工回执提供实际人选。"
              + reassign_note + training_note + supply_note + "\n")
    if due_items:
        current_targets = {stock: [tag for tag in balance["current_targets"]
                                   if tag not in balance.get("recently_rejected_targets", ())]
                           for stock, balance in allocation["resources"].items()}
        review = dict(
            pending_item_ids=[item["id"] for item in due_items],
            current_targets=current_targets,
            recheck_actions=[dict(camera_action=site["camera_action"], kind=site["resource_kind"],
                                  last_seen_remaining=site.get("last_seen_remaining"), current_remaining=None)
                             for report in resource_report.values() for site in report["sites"]
                             if site["resource_kind"] != "berries" and site["current_target_count"] == 0
                             and site.get("camera_action")],
        )
        temporary_reviews = {item["id"]: jobs for item in due_items if item["id"] not in delivered_work
                             and (jobs := item.get("temporary_work_review")) and "food_options" in jobs}
        staffing_note = ""
        if temporary_reviews:
            review["temporary_work_reviews"] = temporary_reviews
            staffing_note = ("temporary_work_reviews 按待办编号列出临时派工者的当前岗位、空田、新田、剩余木材和待出生人数。"
                             "可据此比较调现有的人、用空闲的人、等新人或回看其他食物。")
        dispatch_reviews = {item["id"]: item["staffing_dispatch_review"] for item in due_items
                            if "staffing_dispatch_review" in item}
        if dispatch_reviews:
            review["staffing_dispatch_reviews"] = dispatch_reviews
            review["farm_options"] = dict(wood_stock=wood, wood_cost=farm["wood_cost"],
                                          wood_shortfall=farm["wood_shortfall"], open_farms=open_farms,
                                          build_options=farm["build_options"])
            staffing_note += ("staffing_dispatch_reviews 按待办编号列出历次已受理派工的人选及当前岗位。"
                              "farm_options 是当前开田预算和可用选项。是否调人由你决定。")
        tradeoffs["due_review"] = review
        availability = ("从 current_targets 取本轮可派工编号。" if any(current_targets.values())
                        else "本轮没有可直接派工的资源编号。")
        prompt = (f"{RESOURCE_REVIEW_HEADING}\n" + json.dumps(review, ensure_ascii=False, separators=(",", ":"))
                  + "\n" + staffing_note + availability
                  + "回看可原样提交 camera_action，浆果回看见下方 berry_rechecks，批次中把镜头放最后。"
                  "其中的 site 用于移动镜头。派工和资源建筑的服务区以新观察确认的可采资源为准。"
                  "你也可以评估下方的开田选项或处理其他工作。\n" + prompt)
    return prompt, tradeoffs
