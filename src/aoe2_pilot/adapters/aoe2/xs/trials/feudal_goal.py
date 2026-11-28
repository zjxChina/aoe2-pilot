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
RESEARCH_TOOL = ('\n{"action":"research_feudal","target":"T10352","reason":"依据"}。target 接受本轮己方城镇中心的 T 标号或数字 ID。'
                 'research_available 为 true 时才可尝试，游戏正常扣费和计时。')
TOOLS = """\n每轮只返回一个JSON对象，reason用一句话。工具：
{"action":"gather","actors":[村民ID],"resource":"food","target":"B10352","reassign":true,"reason":"依据"}。用于野生食物、木材、黄金和石料。resource 可省略，也可写与目标匹配的资源大类或具体类型。target 从本轮 current_targets 选标签，标注图只画其中一部分编号，approx_screen 提供画面坐标。每次最多发6人。整组改派可列出按优先顺序排列的完整名单。dispatch 记录请求、已发送和未发送的人选以及游戏回执。未发送的人由你在新画面重新决定。reassign 表示明确改派当前工作。
{"action":"build","building":"mill","actors":[一名村民ID],"point":[地图X,地图Y],"reason":"依据"}。建筑可选 mill、lumber_camp、mining_camp、house、barracks、farm。自选 point 时可给资源建筑附上本轮同类 resource_id，工具据此估计交付效果。省略则由你说明用途。木材费用见 costs.building_wood。用原图选空地，用标注图白色十字确认中心坐标，允许半格。build 改变施工者的工作。房屋与资源营地占2×2格，兵营和农田3×3格。
如果你决定在某片资源旁建磨坊、伐木场或采矿场，可以省略 point，让工具在你选中的区域找空地。给 resource_id 指定本轮可用的资源，尚未派工的资源区也能这样选。状态列出了工作区时，可用 site:"F1" 给采食区建磨坊、site:"W1" 给伐木区建伐木场、site:"gold" 或 site:"stone" 给对应矿区建采矿场。resource_id 与 site 二选一。工具只在当前画面内估计占地和交付距离，实际施工看游戏反馈。
委托选址可用 search_radius 指定 6 到 17 格的搜索范围，或用 allow_farther_resource_site:true 取消近资源边缘的优先排序。仍可直接给 point 手选。搜索反馈包含范围、占地筛掉的候选数及近期未见地基的记录。
农田也可以省略 point，用 {"action":"build","building":"farm","actors":[村民ID],"site":已完工的城镇中心或磨坊ID}，工具在该交粮点旁找空地。自选坐标时省略 site。建造和镜头可用当前实体的数字 ID 或图上同一实体的标签，例如 10352 或 "T10352"。
住房和兵营可以省略 point，用 site:"view" 在当前视野找空地，或用 site:[地图X,地图Y] 指定大致区域。工具先比较对已观察到的采食活动的影响，再比较施工距离与周边空间。要优先保留潜在田区，可设置 preserve_farm_space:true。也可自行指定 point。
{"action":"train","target":"T10352","reason":"依据"}。城镇中心可用本轮的 T 标号或数字 ID。town_center_production 记录空位、训练费用和已接受但尚未核对到出生的订单下界。accepted_pending_birth_at_least 大于 0 表示有待出生订单，0 表示目前没有这类证据，null 表示采样不足。实际城镇中心队列可能还包含其他项目。
{"action":"camera","target":本轮实体ID,"reason":"依据"}。己方城镇中心 T 和斥候 E 可从远处直接回看。也可用 point 选地图白十字，或从 camera_steps 选 direction。回查可用 {"action":"camera","site":"S1","reason":"回看浆果"}，site 也接受本轮实体 ID。W1 是当前伐木区，F1 是当前采食区。远处工作区会先接近一段，last_camera 记录原目的地。换过去后用新画面判断能做什么。
{"action":"auto_scout","target":己方开局斥候ID,"reason":"依据"}。开局有斥候时优先开启一次游戏自带的自动侦察，之后可同时经营经济。已开启时继续等它探图，无需重复发送。斥候离开当前画面后，可用 camera 查看它附近新打开的区域。
{"action":"scout","target":己方斥候ID,"point":[地图X,地图Y],"reason":"想探的方向"}。E 是斥候。在当前白色网格选一处可行走地面，可以朝相邻未探明区域前进。camera 的 target 也可指定 E，镜头会移到斥候当前位置。
{"action":"observe","reason":"等待什么或重新核对什么"}
任一动作可附 "food_plan":{"purpose":"待解决的食物问题","next_step":"你打算接下来做什么","review_when":"什么变化后回来核对"}。可附 planned_buildings 列出自己计划中尚未下令的建筑，下一轮按本局费用合计。只在需要跨轮续做时填写或更新；省略保留原计划，null 表示你决定结束。临时动作可与计划并存。
W树、B浆果、F家畜、D猎物、G金矿、S石矿、V村民、T城镇中心、L伐木场、M磨坊、C采矿场、H住房、A兵营、P农田、E斥候。可对 D 使用 gather。hunt_with_retaliation_risk 中的活猎物会反击，普通采集命令会直接接近目标。资源只能使用当前列表里的编号。根据新画面和状态区分已发送、已施工、已完成。
workforce 的 stalled_ids 是连续约20游戏秒无目标、无携带、位置未明显改变的村民，即使游戏 idle 为 false 也值得核对，改派时用 reassign。农田的 uncertain 表示可能有人在交粮或返回。研发期间仍可继续经营。
按用途选址。城镇中心本身接收食物、木材、黄金和石料。已有工人就近交粮时，另建磨坊的用途可以是另一处食物、未来的田区或建筑前置。农田靠交粮点，资源建筑靠准备持续采集的区域，住房和兵营可找避开采食区与通路的空地。距离为直线格数。"""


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
                  placements=(), references=(), action_failures=(), workforce=None,
                  auto_scout_result=None, look_options=None, last_camera=None, resource_search=None, research_queue=None,
                  view_activity=None, site_review=None, food_plan=None, wood_area=None, food_area=None,
                  post_feudal=False, mining_areas=None, allocation=None, resource_stats=None,
                  production=None, farm_targets=()):
    structures = {}
    qualifying_in_progress = []
    for building in FEUDAL_BUILDINGS:
        rows = snapshot.records(building).values()
        structures[building] = sum(complete(row) for row in rows)
        if building in QUALIFYING_BUILDINGS and not structures[building] and rows:
            qualifying_in_progress.append(building)
    available = Counter(row["kind"] for row in targets if row["kind"] in MAP_RESOURCES)
    visible_resources = {kind: available[kind] for kind in sorted(MAP_RESOURCES)}
    qualifying = [kind for kind in QUALIFYING_BUILDINGS if structures[kind]]
    context = dict(game_s=snapshot.game_s, civ_id=snapshot.civ, age=snapshot.age,
                   feudal=TECH_STATES.get(snapshot.feudal_state),
                   research_available=research_blocker(snapshot) is None,
                   food=snapshot.food, wood=snapshot.wood, **snapshot.minerals,
                   population=snapshot.population, capacity=snapshot.cap, completed=structures,
                   completed_qualifying_building_types=qualifying, standard_building_prerequisite_met=len(qualifying) >= 2,
                   farm_available=snapshot.farm_available,
                   visible_resource_choices=visible_resources,
                   visible_wild_food_choices=available["berries"] + available["livestock"] + available["hunt"],
                   camera=snapshot.camera[:2], previous_orders=commands[-4:],
                   camera_steps=look_options or {}, last_camera=last_camera,
                   recent_build_sites=placements, last_error=previous_error)
    economy = {key: value for key, value in (allocation or {}).items() if key != "work_areas"}
    economy["costs"] = snapshot.cost_context()
    economy["town_center_production"] = (
        production if production is not None else town_center_production(snapshot, (), commands)
    )
    if not post_feudal:
        ready = snapshot.feudal_state in (1, 2, 3, 4)
        remaining = max(0, 2 - len(qualifying))
        options = {kind: snapshot.building_cost(kind) for kind in QUALIFYING_BUILDINGS
                   if kind not in qualifying and kind not in qualifying_in_progress}
        new_types = 0 if ready else max(0, remaining - len(qualifying_in_progress))
        minimum_wood = sum(sorted(options.values())[:new_types])
        economy["research_conditions"] = dict(
            game_state=TECH_STATES.get(snapshot.feudal_state, "unknown"),
            food_stock=snapshot.food, food_cost=snapshot.upgrade_food,
            game_reports_prerequisites_met=ready,
            standard_building_types_remaining=remaining,
            already_completed=qualifying, under_construction=qualifying_in_progress,
            alternative_buildings_by_wood_cost=options if new_types else {},
            minimum_additional_wood_if_using_standard_prerequisites=minimum_wood)
    if workforce is not None:
        context["workforce"] = {key: workforce[key] for key in ("total", "idle_ids", "stalled_ids", "other_or_unknown")}
    if auto_scout_result is not None:
        context["auto_scout_result"] = auto_scout_result
    if resource_search is not None:
        context["resource_search"] = resource_search
    if action_failures:
        context["recent_action_failures"] = action_failures
    if evidence.get("sequence") is not None and not post_feudal:
        context["research"] = evidence
    if research_queue is not None:
        economy["research_queue"] = research_queue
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
    context["latest_scout"] = scout_feedback(snapshot, commands) if food_transition is None else food_transition["last_scout"]
    if farm_targets:
        context["farm_targets"] = farm_targets
    if food_plan is not None:
        economy["food_plan"] = food_plan
        if food_plan.get("planned_buildings"):
            prices = [snapshot.building_cost(kind) for kind in food_plan["planned_buildings"]]
            economy["planned_building_budget"] = dict(wood_stock=snapshot.wood, total_wood=sum(prices),
                                                      additional_wood=max(0, sum(prices) - snapshot.wood))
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
        feedback += "\n游戏报告本局当前无法建造农田。"
    if not post_feudal:
        feedback += ("\nresearch_conditions 每轮按游戏状态更新。前置建筑按不同类型计数，"
                     "alternative_buildings_by_wood_cost 给出可选类型和实际费用，具体选哪类由你决定。"
                     "游戏已确认前置满足时无需补前置，常规数量仅供对照。预计最低额外木费已扣除在建前置。")
    if placements:
        feedback += ("\n放置反馈：sent_pending 表示已发出待核对，no_foundation_seen 表示等过一段时间仍未见地基。"
                     "foundation_seen 表示看到地基，completed 表示完工；资源建筑有 delivery 才确认有村民实际交付。"
                     "红叉标出画面内这类旧落点。nearby_visible_resources 是下令时锚点周围的可采目标数。"
                     "还想建时可回看占地、换空地或换一片资源。")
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
    if site_review is not None or any(order.get("site_advice") for order in commands[-4:]):
        feedback += ("\nsite_review 是需要进一步核对的未发送落点，previous_orders.site_advice 是已发送命令的选址取舍。"
                     "small_tree_group 表示附近可采树少；far_from_resource_group 表示落点离当前资源群较远；"
                     "small_wood_group_with_nearby_dropoff 表示附近可采树少且已有近处交付点。"
                     "small_wood_group_at_food_edge 表示少量树旁的新场会紧邻采食区。"
                     "no_confirmed_wood_at_site 表示该落点附近本轮没确认到可采树。"
                     "does_not_shorten_dropoff 表示落点到资源群的直线距离中位数并未缩短，existing_dropoffs 列出当前交付点。"
                     "far_from_current_economy 表示远离城镇中心且附近工作的村民少。"
                     "farm_far_from_dropoff 给出农田与最近完工交粮点的地基边缘间距；可用该交粮点 ID 让工具就近找田。"
                     "mill_tight_to_town_center 表示磨坊几乎贴着城镇中心，可核对通路和准备发展的田区。"
                     "other_forest_sites 对应 resource_report 里可查的其他林区。"
                     "青色框是拟建占地估计。possible_footprint_overlap 表示可能与已知物体重叠；"
                     "tight_food_area_edge 表示与交粮或田区边缘的估计间隙小，通行情况请看画面。"
                     "near_active_food_work 和 uses_farm_space 分别表示可能挤占当前采食活动或可放田的空地。"
                     "若有 alternative，可用它的 point 重新提交同一建筑，也可自行换一个区域。"
                     "重新选择同一落点即接受经济取舍。疑似占地冲突需要重复同一提案并附 accept_site_tradeoff:true。")
    if wood_area is not None or food_area is not None or mining_areas:
        feedback += ("\n工作区根据村民实际工作目标汇总。assigned_count 是能定位的在岗人数，"
                     "outside_main_worker_ids 是主区以外的人手，moved_workers 记录本轮确认位置明显变化的人。"
                     "other_area 是主区外人数最多的一组，可用其本轮 site 切镜头或委托选址。"
                     "current_resource_ids 和 current_resource_remaining 给出区内本轮确认的对象和剩余量。"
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
        feedback += ("\nscout_berry_sites 给出斥候记下的可回查地点和上次核对时间。"
                     "远点可分段接近。reviewed_no_current_target 表示曾靠近核对且当前仍无可派工编号，"
                     "需要新视野才能派工。")
    review = (food_transition or {}).get("scout_berry_review")
    if review and review["state"] == "no_current_target":
        feedback += ("\n已到达斥候曾发现浆果的地点，这一帧该处没有可派工的浆果 ID。"
                     "你可以让斥候走近补视野后复看，也可以回城镇中心或另找食物。")
    if action_failures:
        feedback += ("\n近期失败是当时的回执。not_sent 表示命令未发送，game_rejected 表示游戏已收到但拒绝执行。"
                     "重新尝试前，请根据当前观察核对失败条件是否已经改变。")
    instructions = ECONOMY_GOAL + TOOLS if post_feudal else GOAL + TOOLS + RESEARCH_TOOL
    if farm_targets:
        instructions += ('\n派村民耕田也用 gather，例如 {"action":"gather","actors":[村民ID],"target":"P10352","reason":"依据"}。'
                         '从 farm_targets 选一块空田，每块一次只安排一名村民。正在做别的工作时用 reassign:true。')
    instructions += ('\n如需要更多参考，可在任一动作附 "knowledge_card"，下一轮提供对应卡片。可用：'
                     + "、".join(ECONOMY_CARDS) + "。")
    allocation_text = "\n当前调配表：" + json.dumps(economy, ensure_ascii=False)
    if allocation is not None:
        allocation_text = ("\n经济观察。把费用、队列和自己的计划与四种资源的库存、已观察到的近期收支一起看。"
                           "carried_unbanked 是尚未入库的量。workers 和 worker_ids 含按旧目标或携带量推定的岗位。"
                           "worker_source_status 把可确认有剩余量的目标、完工农田、正在返仓、已耗尽目标和来源未确认分开。"
                           "来源未确认时，本轮证据不足以判断该处还能不能采。近期入库也可能来自已经用完的资源点。"
                           "current_targets 是本轮可选目标。resource_report 把各资源的当前工作区和已知资源点放在一起。"
                           "可比较近处散树与已知林区的工作人数、规模、余量和交付距离。"
                           "site 有 camera_action 时可切镜头核对，last_seen_remaining 是历史读数。"
                           "build_anchor 是本轮可用于委托选址的 resource_id。回查点需等新画面给出可用资源编号。"
                           "食物报告区分普通目标、会反击的猎物和已确认采空。"
                           "recent_gather_order 给出已接受的派工、派工前记录的岗位，以及本轮目标仍对应这条命令的人。"
                           + allocation_text)
    return (instructions + allocation_text + knowledge + feedback
            + "\n当前状态：" + json.dumps(context, ensure_ascii=False)
            + "\n当前对象：" + json.dumps(targets, ensure_ascii=False))
