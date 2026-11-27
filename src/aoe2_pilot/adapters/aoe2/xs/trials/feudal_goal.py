"""Decision prompt and replay evidence for the autonomous Feudal trial."""

from collections import Counter
import json

from .build_evidence import complete
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, MAP_RESOURCES, STANDARD_FEUDAL_FOOD, STANDARD_FEUDAL_SECONDS
from ..observation.economy_knowledge import ECONOMY_CARDS
from ..observation.game_observation import scout_feedback
from ..observation.production import pending_villager_births, town_center_production


QUALIFYING_BUILDINGS = ("mill", "lumber_camp", "mining_camp", "barracks")
TECH_STATES = {-2: "invalid", -1: "disabled", 0: "not_ready", 1: "ready",
               2: "researching", 3: "done", 4: "queued"}
REJECTIONS = {
    10: "游戏没有接受这座城镇中心的升级指令。请核对队列和游戏状态。",
    11: "游戏当前未允许封建研发，或研发已经在队列中。请看游戏反馈。",
    12: "下令时食物低于游戏报告的封建成本。请核对当前库存和规则数据。",
}
GOAL = """你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。唯一目标：升到封建时代。根据画面和游戏反馈，自行决定经济、建设、分工以及何时升级。
城镇中心研发封建时代的费用见 costs。研发能否下令以游戏报告的状态和实际库存为准。completed_qualifying_building_types 列出常规前置建筑里已经完工的类型，文明规则可改变前置条件。"""
ECONOMY_GOAL = "你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。继续发展基地，让村民持续工作、资源持续入库，为下一阶段发展做准备。"
RESEARCH_TOOL = '\n{"action":"research_feudal","target":城镇中心ID,"reason":"依据"}。research_available 为 true 时才可尝试，游戏正常扣费和计时。'
TOOLS = """\n每轮只返回一个JSON对象，reason用一句话。工具：
{"action":"gather","actors":[村民ID],"resource":"food","target":"B10352","reassign":true,"reason":"依据"}。用于野生食物、木材、黄金和石料。resource 用 food、wood、gold 或 stone。target 从该资源本轮的 current_targets 原样选标签。每次最多发6人。整组改派可列出按优先顺序排列的完整名单。dispatch 记录请求人选、已发送与未发送的人选，以及游戏是否接受了已发部分。未发送的人由你在新画面重新决定。reassign 表示明确改派当前工作。
{"action":"build","building":"mill","actors":[一名村民ID],"resource_id":资源ID,"point":[地图X,地图Y],"reason":"依据"}。建筑可选mill、lumber_camp、mining_camp（配相应资源ID），或 house、barracks、farm（省略resource_id）。木材费用见 costs.building_wood。磨坊用于解锁农田或服务已有田区时，可省略 resource_id 并说明用途。用原图选空地，用标注图白色十字确认中心坐标，允许半格。build改变所选村民的工作。房屋与资源营地占2×2格，兵营和农田3×3格。
如果你决定在某片资源旁建磨坊、伐木场或采矿场，可以省略 point，让工具在你选中的区域找空地。给 resource_id 指定本轮可用的资源，尚未派工的资源区也能这样选。状态列出了工作区时，可用 site:"F1" 给采食区建磨坊、site:"W1" 给伐木区建伐木场、site:"gold" 或 site:"stone" 给对应矿区建采矿场。resource_id 与 site 二选一。工具只在当前画面内估计占地和交付距离，实际施工看游戏反馈。
委托选址可用 search_radius 指定 6 到 17 格的搜索范围，或用 allow_farther_resource_site:true 取消近资源边缘的优先排序。仍可直接给 point 手选。搜索反馈包含范围、占地筛掉的候选数及近期未见地基的记录。
农田也可以省略 point，用 {"action":"build","building":"farm","actors":[村民ID],"site":已完工的城镇中心或磨坊ID}，工具在该交粮点旁找空地。自选坐标时省略 site。建造和镜头可用当前实体的数字 ID 或图上同一实体的标签，例如 10352 或 "T10352"。
住房和兵营可以省略 point，用 site:"view" 在当前视野找空地，或用 site:[地图X,地图Y] 指定你想建的大致区域。工具先保留可能的田区和已观察到的采食空间，比较周边空隙，再比较施工者的直线距离。要精确堵口时可自己指定 point。
{"action":"train","target":城镇中心ID,"reason":"依据"}。town_center_production 记录人口空位、村民费用和各城镇中心的训练反馈。accepted_pending_birth_at_least 由已接受回执和本方出生总数估算；null 表示证据不足。是否增员由你结合队列和新人可接的工作决定。
{"action":"camera","target":本轮实体ID,"reason":"依据"}。己方城镇中心 T 和斥候 E 可从远处直接回看。也可用 point 选地图白十字，或从 camera_steps 选 direction。回查可用 {"action":"camera","site":"S1","reason":"回看浆果"}，site 也接受本轮实体 ID。W1 是当前伐木区，F1 是当前采食区。远处工作区会先接近一段，last_camera 记录原目的地。换过去后用新画面判断能做什么。
{"action":"auto_scout","target":己方开局斥候ID,"reason":"依据"}。开局有斥候时优先开启一次游戏自带的自动侦察，之后可同时经营经济。已开启时继续等它探图，无需重复发送。斥候离开当前画面后，可用 camera 查看它附近新打开的区域。
{"action":"scout","target":己方斥候ID,"point":[地图X,地图Y],"reason":"想探的方向"}。E 是斥候。在当前白色网格选一处可行走地面，可以朝相邻未探明区域前进。camera 的 target 也可指定 E，镜头会移到斥候当前位置。
{"action":"observe","reason":"等待什么或重新核对什么"}
任一动作可附 "food_plan":{"purpose":"待解决的食物问题","next_step":"你打算接下来做什么","review_when":"什么变化后回来核对"}。只在需要跨轮续做时填写或更新；省略保留原计划，null 表示你决定结束。临时动作可与计划并存。
W树、B浆果、F家畜、D猎物、G金矿、S石矿、V村民、T城镇中心、L伐木场、M磨坊、C采矿场、H住房、A兵营、P农田、E斥候。可对 D 使用 gather，predator 为 true 时按会反击的猎物考虑。资源只能使用当前列表里的编号。根据新画面和状态区分已发送、已施工、已完成。
workforce 的 stalled_ids 是连续约20游戏秒无目标、无携带、位置未明显改变的村民，即使游戏 idle 为 false 也值得核对，改派时用 reassign。农田的 uncertain 表示可能有人在交粮或返回。研发期间仍可继续经营。
按用途选址。农田靠交粮点，资源建筑靠准备持续采集的区域，住房和兵营可找避开采食区与通路的空地。资源附近的可采数量与 nearest_dropoff 是已有线索，距离为直线格数。"""


def research_blocker(snapshot):
    if snapshot.age != 0:
        return "封建研发只能从黑暗时代发起"
    if snapshot.feudal_state != 1:
        return "研发状态：" + TECH_STATES.get(snapshot.feudal_state, "unknown")
    if snapshot.food < snapshot.upgrade_food:
        return f"封建所需食物 {snapshot.upgrade_food}，本轮库存 {snapshot.food}"
    return None


def validate_research(snapshot):
    blocker = research_blocker(snapshot)
    if blocker is not None:
        raise ValueError(blocker)
    return 8


def evaluate_feudal(samples, commands):
    if not samples:
        return dict(verified=False, goal_status="unknown", research_command_status="not_observed")
    first, latest = samples[0], samples[-1]
    reached = next((tick for tick in samples if tick.age >= 1), None)
    result = dict(verified=False, start_age=first.age, current_age=latest.age,
                  tech_state=latest.feudal_state, goal_status="achieved" if reached else "not_reached",
                  reached_s=reached.game_s if reached else None, research_command_status="not_observed")
    order = next((command for command in commands if command["action"] == "research_feudal"), None)
    if order is None:
        return result
    second = order["game_s"]
    accepted = next((tick for tick in samples if tick.game_s >= second and tick.receipt
                     and tick.receipt["sequence"] == order["sequence"] and tick.receipt["target"] == order["target"]
                     and tick.receipt["game_s"] == second and tick.receipt["code"] == 9), None)
    if accepted is None:
        return result
    paid = accepted.receipt["food_before"] - accepted.food
    completion_confirmed = bool(first.age == 0 and reached and reached.game_s > second and reached.feudal_state == 3)
    progress = sorted({tick.game_s for tick in samples
                       if tick.game_s >= second and (reached is None or tick.game_s < reached.game_s)
                       and tick.age == 0 and tick.feudal_state == 2})
    elapsed = reached.game_s - progress[0] if completion_confirmed and progress else None
    result.update(sequence=order["sequence"], town_center=order["target"], command_s=second,
                  food_before=accepted.receipt["food_before"], food_after=accepted.food, observed_debit=paid,
                  research_started_s=progress[0] if progress else None, progress_samples=len(progress),
                  research_elapsed_s=elapsed, verified=completion_confirmed,
                  research_command_status="completion_confirmed" if completion_confirmed else "accepted",
                  expected_food=accepted.upgrade_food, expected_research_seconds=accepted.feudal_research_seconds,
                  standard_checks=dict(net_food_debit_matches=paid == STANDARD_FEUDAL_FOOD,
                                       observed_duration_matches=None if elapsed is None else abs(elapsed - STANDARD_FEUDAL_SECONDS) <= 2,
                                       has_two_progress_samples=len(progress) >= 2))
    return result


def feudal_queue_feedback(snapshot, samples, commands):
    if snapshot.feudal_state == 2:
        return {"state": "researching"}
    if snapshot.feudal_state != 4:
        return None

    room = max(0, snapshot.cap - snapshot.population)
    result = dict(state="queued", population_room=room, queue_head="unknown")
    upgrade = next((order for order in reversed(commands)
                    if order["action"] == "research_feudal" and order["game_s"] <= snapshot.game_s), None)
    if upgrade is None:
        return result
    result.update(town_center=upgrade["target"], queued_game_seconds=snapshot.game_s - upgrade["game_s"])
    training = [order for order in commands if order["action"] == "train" and order["code"] == 2
                and order["target"] == upgrade["target"] and order["sequence"] < upgrade["sequence"]]
    if not training:
        return result
    pending = pending_villager_births(snapshot, samples, training)
    if pending:
        result.update(queue_head="earlier_villager_likely", earlier_villagers_pending_at_least=pending)
        if room == 0:
            result["likely_blocker"] = "population_full"
    return result


def feudal_prompt(snapshot, commands, evidence, targets, previous_error, *, food_transition=None,
                  economy=None, budget=None, placements=(), references=(), action_failures=(), workforce=None,
                  auto_scout_result=None, look_options=None, last_camera=None, resource_search=None, research_queue=None,
                  view_activity=None, site_review=None, food_status=None, food_plan=None, wood_area=None, food_area=None,
                  post_feudal=False, mining_areas=None, allocation=None, resource_stats=None,
                  production=None, farm_targets=()):
    structures = {}
    for building in FEUDAL_BUILDINGS:
        rows = snapshot.records(building).values()
        structures[building] = sum(complete(row) for row in rows)
    available = Counter(row["kind"] for row in targets
                        if row["kind"] in MAP_RESOURCES and row.get("dispatch_status") != "recently_rejected")
    visible_resources = {kind: available[kind] for kind in sorted(MAP_RESOURCES)}
    qualifying = [kind for kind in QUALIFYING_BUILDINGS if structures[kind]]
    context = dict(game_s=snapshot.game_s, civ_id=snapshot.civ, age=snapshot.age,
                   feudal=TECH_STATES.get(snapshot.feudal_state),
                   research_available=research_blocker(snapshot) is None,
                   food=snapshot.food, wood=snapshot.wood, **snapshot.minerals,
                   population=snapshot.population, capacity=snapshot.cap, completed=structures,
                   completed_qualifying_building_types=qualifying, standard_building_prerequisite_met=len(qualifying) >= 2,
                   farm_available=snapshot.farm_available,
                   costs=snapshot.cost_context(),
                   town_center_production=production if production is not None
                   else town_center_production(snapshot, (), commands),
                   visible_resource_choices=visible_resources,
                   visible_wild_food_choices=available["berries"] + available["livestock"] + available["hunt"],
                   camera=snapshot.camera[:2], previous_orders=commands[-4:],
                   camera_steps=look_options or {}, last_camera=last_camera,
                   recent_build_sites=placements, last_error=previous_error)
    if workforce is not None:
        context["workforce"] = {key: value for key, value in workforce.items() if key != "gatherer_ids_by_resource"}
    if auto_scout_result is not None:
        context["auto_scout_result"] = auto_scout_result
    if resource_search is not None:
        context["resource_search"] = resource_search
    if action_failures:
        context["recent_action_failures"] = action_failures
    if evidence.get("sequence") is not None and not post_feudal:
        context["research"] = evidence
    if research_queue is not None:
        context["research_queue"] = research_queue
    if view_activity is not None:
        context["view_activity"] = view_activity
    if site_review is not None:
        context["site_review"] = site_review
    areas = {key: {name: value for name, value in area.items() if name != "worker_tiles"}
             for key, area in {"wood": wood_area, "food": food_area, **(mining_areas or {})}.items()
             if area is not None}
    for resource in ("wood", "food"):
        if resource in areas:
            context[f"{resource}_area"] = areas.pop(resource)
    if areas:
        context["mining_areas"] = areas
    if resource_stats is not None:
        context["visible_resource_stats"] = resource_stats
    if economy is not None:
        context["resource_ledger"] = economy
    if budget is not None and snapshot.age == 0 and snapshot.feudal_state not in (2, 4):
        context["food_budget"] = budget
    if food_transition is None:
        context["latest_scout"] = scout_feedback(snapshot, commands)
    else:
        context["food_transition"] = food_transition
    if food_status is not None:
        context["food_status"] = food_status
    if farm_targets:
        context["farm_targets"] = farm_targets
    if food_plan is not None:
        context["food_plan"] = food_plan
    knowledge = "\n本轮参考知识（请结合实际局势选择）:\n" + "\n\n".join(references) if references else ""
    feedback = ""
    if research_queue and research_queue["state"] == "queued":
        feedback += "\n封建已入队，研发计时尚未开始。请用队列反馈判断是否需要先处理前面的项目。"
        if research_queue.get("likely_blocker") == "population_full":
            feedback += (" 早于封建下达的村民训练还有未出生记录，且当前人口已满；"
                         "队首村民很可能卡在人口上限。你可以根据现场自行决定如何腾出人口。")
    elif research_queue and research_queue["state"] == "researching":
        feedback += "\n游戏已确认封建开始研发，计时正在推进。"
    if snapshot.farm_available is False:
        feedback += "\n游戏报告农田尚未解锁。可以核对磨坊是否完工，或先利用其他食物来源。"
    if placements:
        feedback += ("\n放置反馈：sent_pending 表示已发出待核对，no_foundation_seen 表示等过一段时间仍未见地基。"
                     "foundation_seen 表示看到地基，completed 表示完工；资源建筑有 delivery 才确认有村民实际交付。"
                     "红叉标出画面内这类旧落点。nearby_visible_resources 是下令时锚点周围的可采目标数。"
                     "还想建时可回看占地、换空地或换一片资源。")
    if workforce is not None and "gathering_by_resource" in workforce:
        feedback += ("\ngathering_by_resource 按村民当前采集目标或携带资源计人数。"
                     "food_budget 的入库和支出是确认到的部分，net_change 是实际库存变化。")
    if food_status is not None:
        feedback += ("\nfood_status 汇总食物库存、收支、当前人手与派工表中的食物候选。"
                     "active_food_work_seen 为 false 表示当前未确认有人采食或携粮。")
    if resource_search is not None:
        feedback += ("\nresource_search 记录最近各镜头实际列出的资源；某类缺省只表示该次视野没有可操作候选。"
                     "largest_wood_group 是可见树锚点周围最大的可采树组。"
                     "last_view_intent 是你上次换镜头或派斥候时写的原话。请结合当前结果决定继续、改目标或结束。"
                     "也可用 search_for 指明资源类型。省略会沿用已有类型，设为 null 可清除。"
                     "intent.current_candidates 为零且目标仍值得找时，可选近期没看到的邻区，或安排斥候去探。"
                     "旧结果用于找位置，派工仍用当前画面的编号。")
    if resource_stats is not None:
        feedback += ("\nvisible_resource_stats 是当前画面可见的对象数和剩余量；"
                     "画面边缘可能只看到一部分。visible_resource_choices 则是本轮列出的可选编号数。")
    if view_activity is not None:
        feedback += ("\nview_activity 是当前镜头离最近城镇中心的格数及附近工作村民数。"
                     "换镜头只改变视野。需要在基地活动区施工时，可以按 town_center 的编号切回。")
    if site_review is not None:
        feedback += ("\nsite_review 是上次拟建位置的复核，尚未下令。"
                     "small_tree_group 表示附近可采树少；far_from_resource_group 表示落点离当前资源群较远；"
                     "does_not_shorten_dropoff 表示落点到资源群的直线距离中位数并未缩短；"
                     "far_from_current_economy 表示远离城镇中心且附近工作的村民少。"
                     "farm_far_from_dropoff 给出农田与最近完工交粮点的地基边缘间距；可用该交粮点 ID 让工具就近找田。"
                     "mill_tight_to_town_center 表示未指定服务区的磨坊几乎贴着城镇中心，可核对通路和准备发展的田区。"
                     "青色框是拟建占地估计。possible_footprint_overlap 表示可能与已知物体重叠；"
                     "tight_food_area_edge 表示与交粮或田区边缘的估计间隙小，通行情况请看画面。"
                     "near_active_food_work 和 uses_farm_space 分别表示可能挤占当前采食活动或可放田的空地。"
                     "若有 alternative，可用它的 point 重新提交同一建筑，也可自行换一个区域。"
                     "可改位置或换目标。如果仍决定保留该落点，请重复同一建造动作并加 accept_site_tradeoff: true。")
    if wood_area is not None or food_area is not None or mining_areas:
        feedback += ("\n工作区根据村民实际工作目标汇总。assigned_count 是能定位的在岗人数，"
                     "outside_main_worker_ids 是主区以外的人手，moved_workers 记录本轮确认位置明显变化的人。"
                     "other_area 是主区外人数最多的一组，可用其本轮 site 切镜头或委托选址。"
                     "confirmed_delivery 是实际观察到的交木，nearest_dropoff 是几何估计，均使用直线格数。"
                     "confirmed_delivery 对食物表示观察到的交粮。回查用区域的 site。"
                     "有多名工人持续远途交付时，可以核对他们还会在该处工作多久，再决定就地补交付建筑、调整分工或暂缓。")
    if wood_area and wood_area.get("estimated_tile"):
        feedback += ("\nW1 的位置来自伐木工实际装木的位置，当前还没有确认树木和空地。"
                     "若这批村民会在远处继续伐木，可以回看 W1，再决定补伐木场、换伐木区或维持当前安排。")
    if mining_areas:
        feedback += ("\nmining_areas 分开记录金矿和石矿。worker_ids 是该矿区的人手，carried_units 是已经采到仍在身上的量，"
                     "returning_worker_ids 已观察到交付目标，confirmed_delivery 是实际入库。可用区域的 site 回看。"
                     "派工的人数和是否就近建营地，结合下一笔明确支出、现有库存和交付距离决定。")
    if food_transition and food_transition.get("scout_berry_sites") and not available["berries"]:
        feedback += ("\n斥候已在镜头外见到浆果。scout_berry_sites 给出可回看的地点。切过去可确认仍有多少、是否要派工。"
                     "灰雾里的上次记录可用来找位置，需要新视野才能拿到派工编号。")
    review = (food_transition or {}).get("scout_berry_review")
    if review and review["state"] == "no_current_target":
        feedback += ("\n已到达斥候曾发现浆果的地点，这一帧该处没有可派工的浆果 ID。"
                     "你可以让斥候走近补视野后复看，也可以回城镇中心或另找食物。")
    if action_failures:
        feedback += ("\n近期失败是当时的回执。not_sent 表示命令未发送，game_rejected 表示游戏已收到但拒绝执行。"
                     "重新尝试前，请根据当前观察核对失败条件是否已经改变。")
    instructions = ECONOMY_GOAL + TOOLS if post_feudal else GOAL + TOOLS + RESEARCH_TOOL
    if farm_targets:
        instructions += ('\n{"action":"assign_farm","actor":村民ID,"target":"P10352","reassign":true,"reason":"依据"}。'
                         '从 farm_targets 选一块空田，actor 填一名村民。reassign 表示改派现有工作。')
    instructions += ('\n如需要更多参考，可在任一动作附 "knowledge_card"，下一轮提供对应卡片。可用：'
                     + "、".join(ECONOMY_CARDS) + "。")
    training_feedback = ""
    if economy is not None:
        food_account = economy["resources"]["food"]
        training_spending = food_account["spending_by_action"].get("train", 0)
        if training_spending:
            training_feedback = (f"\n食物收支：过去 {economy['window_game_s']} 游戏秒，"
                                 f"确认入库 {food_account['observed_income']}，确认训练支出 {training_spending}，"
                                 f"实际库存净变动 {food_account['net_change']:+d}。")
    allocation_text = ""
    if allocation is not None:
        allocation_text = ("\n资源调配：按下一项实际支出核对四种资源的库存、收支和在岗人数。"
                           "若一项资源已有余量且近期用不上，其他资源却需要补，优先评估能否改派已有采集者。"
                           "即使库存仍在增长，也可为下一项需求提前调人。为同一区域增派或建交付点前，先判断是否还需要这项产出。"
                           "改派从原岗位的 worker_ids 选人，从新岗位的 current_targets 选目标。"
                           "recently_rejected_targets 是近期被游戏拒绝、原因尚待确认的目标。"
                           "no_worker_observed 表示画面未见耕作者；当前可直接派工的田以 current_targets 为准。"
                           "缺少合适目标时可换视野、建田或保留待办。income_seen 和 spending_seen 是已确认部分。"
                           + "\n当前调配表：" + json.dumps(allocation, ensure_ascii=False))
    return (instructions + training_feedback + allocation_text + knowledge + feedback
            + "\n当前状态：" + json.dumps(context, ensure_ascii=False)
            + "\n当前对象：" + json.dumps(targets, ensure_ascii=False))
