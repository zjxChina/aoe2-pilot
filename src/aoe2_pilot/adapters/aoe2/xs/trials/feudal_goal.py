"""Decision prompt and replay evidence for the autonomous Feudal trial."""

from collections import Counter
from functools import cache
import json

from ...knowledge import read_card
from .castle_goal import CASTLE_GOAL, CASTLE_TOOL, castle_building_status, castle_research_blocker
from ..actions.action_feedback import ActionCheckError
from ..bridge.xs_bridge import MAP_RESOURCES, STANDARD_FEUDAL_FOOD, STANDARD_FEUDAL_SECONDS
from ..observation.economy_knowledge import KNOWLEDGE_DIRECTORY
from ..observation.game_observation import owned_building_status, scout_feedback
from ..observation.production import pending_villager_births, town_center_production
from ..observation.resource_ledger import planned_building_budget
from ..observation.site_review import site_review_feedback


TECH_STATES = {-2: "invalid", -1: "disabled", 0: "not_ready", 1: "ready",
               2: "researching", 3: "done", 4: "queued"}
REJECTIONS = {
    10: "游戏没有接受这座城镇中心的升级指令。请核对队列和游戏状态。",
    11: "游戏当前未允许封建研发，或研发已经在队列中。请看游戏反馈。",
    12: "下令时食物低于游戏报告的封建成本。请核对当前库存和规则数据。",
}
GOAL = """你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。唯一目标：升到封建时代。根据画面和游戏反馈，自行决定经济、建设、分工以及何时升级。
城镇中心研发封建时代的费用见 costs。研发能否下令以游戏报告的状态和实际库存为准。completed 和 under_construction 记录建筑进度。"""
ECONOMY_GOAL = "你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。继续发展基地，让村民持续工作、资源持续入库，为下一阶段发展做准备。"
RESEARCH_TOOL = ('\n{"action":"research_feudal","target":城镇中心编号,"reason":"依据"}。target 从本轮 town_center_production.centers 取 tag 或 id。'
                 'research_available 为 true 时才可尝试，游戏正常扣费和计时。')
TOOLS = """\n每轮只返回一个JSON对象。action 是本轮请求执行的操作，reason 用一句话解释同一个决定，批次内逐项适用。决定等待时用 observe；以后再做的事可写进待办，由你在后续轮次决定是否下令。工具：
需要连续执行当前视野中已经明确的独立操作时，可提交 {"action":"batch","actions":[一到三条完整动作]}，按你给的顺序逐条发令。不同村民的派工和建造可以一起提交。同一个村民或斥候本批只分配一次。后项不能依赖前项尚未完成的施工、出生或研发。camera 只能是最后一条；需要去新视野继续的事项写入待办。observe、auto_scout 和取消村民单独提交。
{"action":"gather","actors":[村民ID],"resource":"food","target":"B10352","reassign":true,"reason":"依据"}。用于野生食物、木材、黄金和石料。resource 可省略，也可写与目标匹配的资源大类或具体类型。target 从本轮 current_targets 选标签，标注图只画其中一部分编号，approx_screen 提供画面坐标。每次最多发6人。整组改派可列出按优先顺序排列的完整名单。dispatch 记录请求、已发送和未发送的人选以及游戏回执。未发送的人由你在新画面重新决定。reassign 表示明确改派当前工作。
{"action":"build","building":"mill","actors":[一名村民ID],"point":[地图X,地图Y],"reason":"依据"}。建筑可选 mill、lumber_camp、mining_camp、house、barracks、farm。资源建筑的服务区见下一条。木材费用见 costs.building_wood。用原图选空地，用标注图白色十字确认中心坐标，允许半格。build 改变施工者的工作。房屋与资源营地占2×2格，兵营和农田3×3格。
伐木场、采矿营地、磨坊须用本轮 resource_id 或 site 绑定要服务的资源区，即使用作升级前置也需要绑定。伐木场要确认连片树林，单株或不相连的散树可继续采集，但不能当作林区绑定。采矿营地可绑定当前矿点及其所在矿区。site 可用 resource_report 的区域编号或本轮工作区 F1、F2、W1、gold、stone。工作区编号会随分工变化，继续建设前要核对实际区域。可同时给 point 自选落点，也可省略 point 让工具找空地。只知道历史位置时先回查或补视野。磨坊若用于在周围发展农田，可给 point、site:null 和 unbound_purpose:"farm_area"，在 reason 写明准备在哪里造田，先复核周围空间和已有交粮点。
委托选址可用 search_radius 指定 6 到 17 格的搜索范围，或用 allow_farther_resource_site:true 取消近资源边缘的优先排序。仍可直接给 point 手选。搜索反馈包含范围、占地筛掉的候选数及近期未见地基的记录。
农田也可以省略 point，用 {"action":"build","building":"farm","actors":[村民ID],"site":已完工的城镇中心或磨坊ID}，工具在该交粮点旁找空地。自选坐标时省略 site。建造和镜头可用当前实体的 id 或 tag。
住房和兵营可以省略 point，用 site:"view" 在当前视野找空地，或用 site:[地图X,地图Y] 指定大致区域。工具先比较对已观察到的采食活动的影响，再比较施工距离与周边空间。要优先保留潜在田区，可设置 preserve_farm_space:true。也可自行指定 point。
{"action":"train","target":城镇中心编号,"reason":"依据"}。target 从本轮 town_center_production.centers 取 tag 或 id。preflight_blockers 列出当前人口或食物限制，空列表表示这两项已满足。accepted_pending_birth_at_least 是已接受但尚未核对到出生的订单下界，0 表示目前没有这类证据，null 表示采样不足。player_births_since_last_training_receipt 是收到该城镇中心最近一条训练回执后，己方全局观察到的出生数量。
{"action":"camera","target":本轮实体ID,"reason":"依据"}。己方城镇中心 T 可从远处直接回看。也可用 point 选地图白十字，或从 camera_steps 选 direction。回查可用 {"action":"camera","site":"S1","reason":"回看浆果"}，site 也接受本轮实体 ID。W1 是当前伐木区，F1 是当前采食区。远处工作区会先接近一段，last_camera 记录原目的地。换过去后用新画面判断能做什么。
{"action":"auto_scout","target":己方开局斥候ID,"reason":"依据"}。开局有斥候时优先开启一次游戏自带的自动侦察，之后经营基地。已开启时让它独立探路，无需重复发送。
{"action":"scout","target":己方斥候ID,"point":[地图X,地图Y],"reason":"想探的方向"}。E 是斥候。在当前白色网格选一处可行走地面，可以朝相邻未探明区域前进。切镜头时按基地、固定资源区或地图方向查看，斥候单独行动。
派工和建造按村民实际位置选目标。直线超过34格时，先评估是否值得转场，确认后可附 allow_long_travel:true 并写明用途。
{"action":"observe","reason":"等待什么或重新核对什么"}
任一动作可附 "food_plan":{"purpose":"待解决的食物问题","next_step":"你打算接下来做什么","review_when":"什么变化后回来核对"}。可附 planned_buildings 列出自己计划中尚未下令的建筑，下一轮按本局费用合计。只在需要跨轮续做时填写或更新；省略保留原计划，null 表示你决定结束。临时动作可与计划并存。
本轮有明确的跨轮后续安排时，把它写在顶层 "pending_items":[{"status":"active","purpose":"要解决的问题","next_step":"下一步或回查条件","site":"可选的资源区编号"}]，尤其是切镜头后才能做的事。最多保留三条。新事项省略 id，同一目的用已有 id 更新。顶层 reason 可作为多条更新的共同理由，个别事项可以写自己的 reason。暂缓用 deferred，确认完成用 completed，放弃用 closed。省略某事项会保留它。可以一边执行其他动作一边更新待办。
若要跨轮补某类采集人手，可在待办附 "staffing_intent":{"expected_resource":"food","actors":[]}。资源可选 food、wood、gold、stone。尚未选人时 actors 留空，选定后填你决定的村民编号。staffing_intent_review 对照期望岗位与已观察的实际岗位。可修改期望、人选或暂缓，更新时附 reason。临时岗位可沿用 temporary_work，期待的后续岗位仍保留。待办完成由你明确提交。staffing_intent 可设为 null 清除。
如果你决定先临时安排一批村民，等目标资源可派工后再考虑改派，可在对应待办附 "temporary_work":{"actors":[你选的村民编号],"resource":"wood","review_resource":"gold"}。资源可选 food、wood、gold、stone。把回查条件写在 next_step，限定区域时用 site 指定要回看的区域。待办已满时可更新已有事项，或先明确关闭旧事项。temporary_work_review 同时给出这些人的实际岗位与本轮可选目标。targets_visible 只表示看到可派工目标，是否调人、调哪些人仍由你决定。要删除这项临时安排，可更新该待办并把 temporary_work 设为 null。
W树、B浆果、F家畜、D猎物、G金矿、S石矿、V村民、T城镇中心、L伐木场、M磨坊、C采矿场、H住房、A兵营、P农田、E斥候。可对 D 使用 gather。hunt_with_retaliation_risk 中的活猎物会反击，普通采集命令会直接接近目标。资源只能使用当前列表里的编号。根据新画面和状态区分已发送、已施工、已完成。
workforce 的 stalled_ids 是连续约20游戏秒无目标、无携带、位置未明显改变的村民，即使游戏 idle 为 false 也值得核对，改派时用 reassign。农田的 uncertain 表示可能有人在交粮或返回。研发期间仍可继续经营。
按用途选址。建交付点先选接下来要持续采的林区、食物区或矿区，再比较是否需要新建筑。城镇中心收四种资源，采矿营地收金和石。可以先回查成片资源。农田靠交粮点。其他建筑选址时，先看完整占地和周围间隙，给村民往返城镇中心、交付点和工作区留出通路。距离为直线格数。"""

WORK_TOOLS = (
    '\n{"action":"cancel_villager","target":城镇中心编号,"reason":"依据"}。'
    '只可用本轮 town_center_production.cancel_villager_target，尝试取消一个已识别的村民训练项。'
    '结果不明时先重新观察。'
    '\n派村民耕田也用 gather，例如 {"action":"gather","actors":[村民ID],"target":"P10352","reason":"依据"}。'
    '只有本轮列出 farm_targets 时才能派工，每块空田一次只安排一名村民。正在做别的工作时用 reassign:true。'
)

ECONOMY_GUIDE = (
    "\n经济观察。把费用、队列和自己的计划与四种资源的库存、已观察到的近期收支一起看。"
    "owned_buildings 是本轮己方已有建筑，包含镜头外的建筑。completed 和 under_construction 分别是完工与在建数量。"
    "sites 提供主要建筑的编号和位置。需要某种设施时先核对现有设施，再判断是否另建。"
    "市场方面，当前 XS 工具支持建造。买卖资源和贸易车目前没有可用动作。"
    "若已有市场或已接受建造，额外建造须用 additional_market_purpose 说明该建筑的具体新用途。"
    "staffing 把还没上岗的人、已接受但尚未核对出生的订单下界、"
    "本轮可用工作和最近食物收支放在一起。根据现有人手能否上岗、正在筹备的支出和入库速度决定是否再训练。"
    "resource_balance 并排给出各资源库存、近期净变化和采集人数。结合下一笔支出和可用岗位决定是否改派。"
    "stalled_ids 需要显式 reassign:true 才能尝试调动。"
    "训练时在 reason 说明已想好的岗位。recent_training_intents 保留已接受订单的原话和此后全局出生数，"
    "全局出生不对应具体订单或村民。若用途需要调整，可以更新自己的待办。"
    "carried_unbanked 是尚未入库的量。workers 和 worker_ids 含按旧目标或携带量推定的岗位。"
    "worker_source_status 把可确认有剩余量的目标、完工农田、正在返仓、已耗尽目标和来源未确认分开。"
    "来源未确认时，本轮证据不足以判断该处还能不能采。近期入库也可能来自已经用完的资源点。"
    "current_targets 是本轮可选目标。resource_report 把各资源的当前工作区和已知资源点放在一起。"
    "可比较近处散树与已知林区的工作人数、规模、余量和交付距离。"
    "site 有 camera_action 时可切镜头核对，last_seen_remaining 是历史读数。"
    "historical_mine_ids 是矿区回查线索。已知矿区的旧矿编号可用于 camera，派工仍需本轮可采编号。"
    "build_anchor 是本轮可用于委托选址的 resource_id。回查点需等新画面给出可用资源编号。"
    "食物报告区分普通目标、会反击的猎物和已确认采空。"
    "recent_gather_order 给出已接受的派工、派工前记录的岗位，以及本轮目标仍对应这条命令的人。"
)


def opening_instructions(*, post_feudal=False, castle_trial=False):
    if castle_trial:
        goal, research = CASTLE_GOAL, RESEARCH_TOOL + CASTLE_TOOL
    elif post_feudal:
        goal, research = ECONOMY_GOAL, ""
    else:
        goal, research = GOAL, RESEARCH_TOOL
    return goal + TOOLS + research + WORK_TOOLS + ECONOMY_GUIDE + KNOWLEDGE_DIRECTORY


def upcoming_research_costs(snapshot, *, post_feudal, castle_trial):
    """Return the next age's unpaid resource costs for the current objective."""
    if post_feudal:
        return {}
    if snapshot.age == 0 and snapshot.feudal_state in (0, 1):
        return {"food": snapshot.upgrade_food}
    if castle_trial and snapshot.age == 1 and snapshot.castle_state in (0, 1):
        costs = {"food": snapshot.castle_food_cost, "gold": snapshot.castle_gold_cost}
        return {resource: cost for resource, cost in costs.items() if cost is not None}
    return {}


def research_blocker(snapshot):
    if snapshot.age != 0:
        return ActionCheckError("research_wrong_age", "封建研发只能从黑暗时代发起")
    if snapshot.feudal_state != 1:
        return ActionCheckError("research_not_ready", "研发状态：" + TECH_STATES.get(snapshot.feudal_state, "unknown"))
    if snapshot.food < snapshot.upgrade_food:
        return ActionCheckError("insufficient_food", f"封建所需食物 {snapshot.upgrade_food}，本轮库存 {snapshot.food}")
    return None


def prerequisite_stage(snapshot, *, post_feudal, castle_trial):
    if post_feudal:
        return None
    if snapshot.age == 0:
        return "feudal"
    if snapshot.age == 1 and castle_trial:
        return "castle"
    return None


@cache
def prerequisite_rules(stage):
    card = read_card(f"{stage}-prerequisites.md")
    return json.loads(card.split("```json\n", 1)[1].split("\n```", 1)[0])


def prerequisite_building_progress(stage, owned, construction, action_summary):
    """Present standard-rule progress and the latest construction evidence side by side."""
    rules = prerequisite_rules(stage)
    kinds = rules["eligible_types"]
    completed = [kind for kind in kinds if owned["completed"].get(kind, 0)]
    pending = [kind for kind in kinds if owned["under_construction"].get(kind, 0)]
    progress = dict(**rules, completed_types=completed, under_construction_types=pending,
                    distinct_types_remaining=max(0, rules["required_distinct_types"] - len(completed)))
    placement = max((row for row in construction if row["building"] in kinds),
                    key=lambda row: row.get("last_sent_game_s", -1), default=None)
    if placement is not None:
        progress["latest_placement"] = {key: placement[key] for key in (
            "building", "point", "state", "last_sent_game_s", "action_id", "sequence", "structure_id",
            "builder_other_structure_id") if key in placement}
    last_attempt = next((row for row in reversed(action_summary) if row.get("action") == "build"
                         and row.get("building") in kinds and "delivery" in row), None)
    if last_attempt is not None and (placement is None or last_attempt.get("game_s", -1) >= placement.get("last_sent_game_s", -1)):
        progress["latest_attempt"] = {key: last_attempt[key] for key in (
            "turn", "action_id", "building", "delivery", "receipt_status", "reason_code", "camera_action")
            if key in last_attempt}
    return progress


def validate_research(snapshot):
    blocker = research_blocker(snapshot)
    if blocker is not None:
        raise blocker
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


def feudal_queue_feedback(snapshot, samples, commands, *, castle=False):
    state = snapshot.castle_state if castle else snapshot.feudal_state
    research_action = "research_castle" if castle else "research_feudal"
    if state == 2:
        return {"state": "researching"}
    if state != 4:
        return None

    room = max(0, snapshot.cap - snapshot.population)
    result = dict(state="queued", population_room=room, queue_head="unknown")
    upgrade = next((order for order in reversed(commands)
                    if order["action"] == research_action and order["game_s"] <= snapshot.game_s), None)
    if upgrade is None:
        return result
    result.update(town_center=upgrade["target"], queued_game_seconds=snapshot.game_s - upgrade["game_s"])
    training = [order for order in commands if order["action"] == "train" and order["code"] == 2
                and order["target"] == upgrade["target"] and order["sequence"] < upgrade["sequence"]]
    if not training:
        return result
    last_queue_entry = max(order["game_s"] for order in training)
    for order in commands:
        if order["action"] == "cancel_villager" and order["target"] == upgrade["target"]:
            if order["game_s"] >= last_queue_entry:
                # A global cancellation can't identify which accepted order was removed.
                return result
    pending = pending_villager_births(snapshot, samples, training)
    if pending:
        result.update(queue_head="earlier_villager_likely", earlier_villagers_pending_at_least=pending)
        if room == 0:
            result["likely_blocker"] = "population_full"
    return result


def staffing_decision_text(staffing, comparison):
    if "waiting_for_work" not in staffing or "pending_births_at_least" not in staffing:
        return ""
    unknown = ("，另有城镇中心的待出生人数未确认"
               if staffing.get("centers_with_unknown_pending_births") else "")
    farms = "、".join(staffing.get("open_farm_ids", ())) or "无"
    food_targets = "、".join(staffing.get("current_gather_targets", {}).get("food", ())) or "无"
    lines = [
        f"出村前核对岗位。已确认至少 {staffing['pending_births_at_least']} 名村民待出生{unknown}，"
        f"当前待分工 {staffing['waiting_for_work']} 人。可接手空田 {farms}，其他当前可派工食物目标示例 {food_targets}。"
    ]
    if jobs := staffing.get("farm_jobs"):
        if jobs["under_construction"] or jobs["pending_foundations"]:
            unfinished = "、".join(jobs["under_construction"]) or "无"
            lines.append(f"在建农田 {unfinished}。已下令但地基待确认 {jobs['pending_foundations']} 块。"
                         "这些都还不能接手。")
        if build := jobs.get("new_farm"):
            if build["dropoff_sites"]:
                sites = "、".join(build["dropoff_sites"])
                lines.append(f"现在可尝试开新田，需 {build['wood_cost']:g} 木。"
                             f"工具在 {sites} 附近找到空地候选。可用 build 指定其中一个 site 和一名村民，"
                             "调动正在工作的村民时加 reassign:true。落点仍需执行前检查。")
            elif build["unlocked"] is True and build["wood"] < build["wood_cost"]:
                lines.append(f"开新田需要 {build['wood_cost']:g} 木，当前只有 {build['wood']:g} 木。")
            elif build["unlocked"] is True:
                lines.append("当前未确认有可调的建造者或可用的新田位。")
    names = {"food": "食物", "wood": "木材", "gold": "黄金", "stone": "石料"}
    resources = comparison.get("resources", {})
    gaps = [f"{names[stock]} {row['known_plan_shortfall']:g}"
            for stock, row in resources.items() if (row.get("known_plan_shortfall") or 0) > 0]
    if gaps:
        lines.append("已知计划缺口 " + "、".join(gaps) + "。")
        covered = [f"{names[stock]} 库存 {row['stock']:g} 可覆盖已知费用 {row['known_plan_cost']:g}"
                   for stock, row in resources.items() if row.get("known_plan_shortfall") == 0]
        if covered:
            lines.append("、".join(covered) + "。")
        lines.append("先看现有人手能否接岗、开岗或去确认资源，再决定维持、改派或续训。")
    else:
        lines.append("结合现有人手、待出生人数和可开设的岗位，决定是否继续训练。")
    lines.append("四种资源的目标见 staffing.current_gather_targets，目标编号不代表岗位容量。")
    return "\n" + " ".join(lines)


def feudal_prompt(snapshot, commands, evidence, targets, previous_error, *, food_transition=None,
                  placements=(), references=(), action_failures=(), workforce=None,
                  auto_scout_result=None, look_options=None, last_camera=None, resource_search=None, research_queue=None,
                  view_activity=None, site_review=None, food_plan=None, wood_area=None, food_area=None,
                  post_feudal=False, mining_areas=None, allocation=None, resource_stats=None,
                  production=None, farm_targets=(), action_summary=(), dropoff_comparisons=None,
                  pending_items=(), pending_feedback=(), mining_survey=None, castle_trial=False,
                  site_review_updates=(), include_instructions=True, owned_buildings=None, staffing_review=None,
                  building_progress=None):
    castle_phase = castle_trial and snapshot.age >= 1
    available = Counter(row["kind"] for row in targets if row["kind"] in MAP_RESOURCES)
    visible_resources = {kind: available[kind] for kind in sorted(MAP_RESOURCES)}
    context = dict(game_s=snapshot.game_s, civ_id=snapshot.civ, age=snapshot.age,
                   feudal=TECH_STATES.get(snapshot.feudal_state),
                   research_available=research_blocker(snapshot) is None,
                   food=snapshot.food, wood=snapshot.wood, **snapshot.minerals,
                   population=snapshot.population, capacity=snapshot.cap,
                   farm_available=snapshot.farm_available,
                   visible_resource_choices=visible_resources,
                   visible_wild_food_choices=available["berries"] + available["livestock"] + available["hunt"],
                   camera=snapshot.camera[:2],
                   camera_steps=look_options or {}, last_camera=last_camera,
                   recent_build_sites=placements, last_error=previous_error)
    if castle_trial:
        context["castle"] = TECH_STATES.get(snapshot.castle_state, "unknown")
        context["castle_research_available"] = castle_research_blocker(snapshot) is None
        context["buildable_feudal_buildings"] = [kind for kind, available in snapshot.buildable_castle_buildings.items()
                                                if available]
    economy = {"owned_buildings": owned_building_status(snapshot) if owned_buildings is None else owned_buildings}
    if allocation and "staffing" in allocation:
        economy["staffing"] = allocation["staffing"]
    economy["costs"] = snapshot.cost_context()
    economy["town_center_production"] = (
        production if production is not None else town_center_production(snapshot, (), commands)
    )
    if castle_phase:
        economy["research_conditions"] = dict(target_age="城堡", game_state=context["castle"],
                                              research_available=context["castle_research_available"],
                                              food_stock=snapshot.food, food_cost=snapshot.castle_food_cost,
                                              gold_stock=snapshot.minerals.get("gold"), gold_cost=snapshot.castle_gold_cost,
                                              buildings=castle_building_status(snapshot))
    elif not post_feudal:
        economy["research_conditions"] = dict(
            target_age="封建", game_state=TECH_STATES.get(snapshot.feudal_state, "unknown"),
            food_stock=snapshot.food, food_cost=snapshot.upgrade_food)
    if stage := prerequisite_stage(snapshot, post_feudal=post_feudal, castle_trial=castle_trial):
        if building_progress is None:
            building_progress = prerequisite_building_progress(stage, economy["owned_buildings"],
                                                               placements, action_summary)
        economy["research_conditions"]["building_progress"] = building_progress
    economy.update({key: value for key, value in (allocation or {}).items()
                    if key not in ("work_areas", "staffing", "comparison")})
    if workforce is not None:
        context["workforce"] = {key: workforce[key] for key in ("total", "idle_ids", "stalled_ids", "other_or_unknown")}
    if auto_scout_result is not None:
        context["auto_scout_result"] = auto_scout_result
    if resource_search is not None:
        search = dict(resource_search)
        last_intent = search.get("last_view_intent")
        if last_intent and any(row.get("sequence") == last_intent["sequence"] and row.get("reason")
                               for row in action_summary):
            search.pop("last_view_intent")
        context["resource_search"] = search
    if action_failures:
        context["recent_action_failures"] = action_failures
    if evidence.get("sequence") is not None and not post_feudal:
        context["research"] = evidence
    if research_queue is not None:
        economy["research_queue"] = research_queue
    if view_activity is not None:
        context["view_activity"] = view_activity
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
        if building_budget := planned_building_budget(snapshot, food_plan):
            economy["planned_building_budget"] = building_budget
    knowledge = "\n本轮参考知识（请结合实际局势选择）:\n" + "\n\n".join(references) if references else ""
    feedback = ""
    age_name = "城堡" if castle_phase else "封建"
    if research := economy.get("research_conditions"):
        if research["food_cost"] is not None:
            price = f"{research['food_cost']:g} 食物"
            if research.get("gold_cost") is not None:
                price += f"和 {research['gold_cost']:g} 黄金"
            feedback += f"\n当前阶段研发的是{research['target_age']}时代，本局费用为 {price}。"
        if building_progress := research.get("building_progress"):
            completed = "、".join(building_progress["completed_types"]) or "无"
            feedback += (f"\n按常规{research['target_age']}前置，已完工类别 {completed}，"
                         f"还差 {building_progress['distinct_types_remaining']} 类。"
                         "每种建筑完工只计一次。building_progress 并列给出最近提案的发送回执和最近已下令的施工状态。"
                         "请结合游戏研发状态决定是否继续、回查落点或选另一种前置。")
    if castle_phase and snapshot.castle_state not in (2, 3, 4):
        buildings = economy["research_conditions"]["buildings"]
        pending = "、".join(buildings["under_construction"]) or "无"
        available_buildings = "、".join(buildings["currently_buildable"]) or "未读到"
        feedback += (f"\n在建且完工后可计入城堡前置的类别有 {pending}。"
                     "兵营可以解锁射箭场和马厩。兵营本身不计入常规城堡前置。"
                     f"本轮读到可建的前置类型有 {available_buildings}。能否研发以游戏状态为准。")
    if research_queue and research_queue["state"] == "queued":
        feedback += f"\n{age_name}已入队，研发计时尚未开始。请用队列反馈判断是否需要先处理前面的项目。"
        if research_queue.get("likely_blocker") == "population_full":
            feedback += (f" 早于{age_name}下达的村民训练还有未出生记录，且当前人口已满；"
                         "队首村民很可能卡在人口上限。你可以根据现场自行决定如何腾出人口。")
    elif research_queue and research_queue["state"] == "researching":
        feedback += f"\n游戏已确认{age_name}开始研发，计时正在推进。"
    if snapshot.farm_available is False:
        feedback += "\n游戏报告本局当前无法建造农田。"
    if placements:
        feedback += ("\n放置反馈：sent_pending 表示已发出待核对，no_foundation_seen 表示等过一段时间仍未见地基。"
                     "foundation_seen 表示看到地基，completed 表示完工；资源建筑有 delivery 才确认有村民实际交付。"
                     "action_id、sequence 对应这处落点最近一笔调用；builder_other_structure_id 表示建造者的当前目标是另一座建筑。"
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
    if wood_area is not None or food_area is not None or mining_areas:
        feedback += ("\n工作区根据村民的目标汇总。assigned_count 包含已分派、目标可定位的人数，"
                     "on_site_worker_ids 是已到目标资源附近的人；off_site_worker_ids 包含仍在路上或外出交付的人。"
                     "派工回执及岗位目标可先于到达和采集，实际交付见 confirmed_delivery。"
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
        feedback += ("\nscout_berry_sites 给出斥候曾发现地点和上次核对时间。"
                     "历史地点只用于回想位置。有 camera_action 的地点可回查，派工需当前资源编号。")
    if action_failures:
        feedback += ("\n近期失败是当时的回执。not_sent 表示命令未发送，game_rejected 表示游戏已收到但拒绝执行。"
                     "重新尝试前，请根据当前观察核对失败条件是否已经改变。")
    instructions = opening_instructions(post_feudal=post_feudal, castle_trial=castle_trial) if include_instructions else ""
    allocation_text = "\n当前调配表：" + json.dumps(economy, ensure_ascii=False)
    decision_focus = staffing_decision_text((allocation or {}).get("staffing", {}),
                                            (allocation or {}).get("comparison", {}))
    if comparison := (allocation or {}).get("comparison"):
        decision_focus += ("\n分工前先把各资源库存和自己接下来的开销对照，再决定增派、改派或维持。"
                           "库存倍数只与这段时间已确认的支出相比。缺少确认支出时没有倍数，计划费用只计已明确的部分。"
                           "existing_work 是已有岗位和证据，source_unconfirmed 表示当前来源未确认。"
                           "available_target_count 只计本轮可下新命令的目标。切走镜头后目标可为零，已有采集仍可继续。"
                           "余量只统计本次观察到的对象，null 表示未确认。携带量和最近交付记录各是独立证据。"
                           "还要增派时，可评估开放新岗位、补视野或另找来源。"
                           "\n资源与岗位对照：" + json.dumps(comparison, ensure_ascii=False))
    if staffing_review:
        training_note = ("训练理由是近期记录，无法逐单对应新生村民。"
                         if "training_wait" in staffing_review else "")
        dispatch_note = ""
        if "stocked_dispatches" in staffing_review:
            dispatch_note = (
                "stocked_dispatches 合并近几轮已受理的派工，同一人按最近一次受理去向统计。"
                "observed_resource_assignment_ids 按本轮岗位归类；worker_source_status 给出对应资源目标的状态。"
                "是否在工作区见 on_site_worker_ids。请把该资源能覆盖的已知开销、其他资源的缺口"
                "和自己原来的安排放在一起看。可直接派工的岗位见 current_target_examples，"
                "回查线索见 recheck_actions；造田选项仍需自行选址。"
                "结合下方 food_plan 和未完成事项，决定继续、开放新岗位，或暂时改派并写明回查条件。")
            if next_step := (food_plan or {}).get("next_step"):
                dispatch_note += "你原来安排的下一步：" + next_step + "。"
        food_recovery_note = ""
        if recovery := staffing_review.get("food_recovery"):
            if recovery["phase"] == "interrupted":
                interruption = (
                    f"部分采食岗位中断，仍有 {recovery['workers_now']} 人采食，当前没有空田或已确认的可派工食物。"
                    if recovery.get("partial") else "采食中断且没有空田。")
                food_recovery_note = (
                    interruption + "farm_construction 给出是否已解锁、当前木材与造价和已完工交粮点。"
                    "can_attempt 表示这些条件允许尝试开田，落点仍需按画面检查。可结合已有改派和当前食物目标，"
                    "决定开新岗位、先找食物，或暂时维持分工。")
            else:
                opportunity = ("当前出现空田或可派工食物。" if recovery.get("partial")
                               else "新田已经完工或当前有可派工的食物。")
                food_recovery_note = (
                    "采食回查。" + opportunity + "完工田可能已有农夫，只用 open_farm_ids 中的空田派工。"
                    "核对这批改派人员的当前岗位，并结合新机会决定是否调整。")
            food_recovery_note += "redirected_workers 中的 resource 是已受理的去向，current_resource 是本轮确认的岗位。"
        wood_recheck_note = ("原伐木工转去补粮后，本轮仍未确认有人伐木。wood_recheck 给出这批人的当前岗位、"
                             "已经采到食物的证据，以及可直接观察或回查的其他林区。请根据新画面自行决定是否转场、"
                             "调哪些人，以及是否需要交付点。" if "wood_recheck" in staffing_review else "")
        decision_focus += (
            "\n本轮分工复核。结合当前调配表的库存、近期收支、待出生人数和空岗，"
            "检查这次分工变化是否需要调整。"
            "旧来源余量为 null 表示未确认。"
            "work_state_unconfirmed 中的人只是暂时没有可核实的采集岗位，仍可能在移动或换目标。"
            f"{training_note}{dispatch_note}{food_recovery_note}{wood_recheck_note}"
            "由你决定是否维持、改派、准备岗位或续训，理由仍写在 reason。"
            "若安排是临时的，可以在现有待办记下回查条件。\n"
            + json.dumps(staffing_review, ensure_ascii=False))
    if pending_items:
        decision_focus += "\n你提出的未完成事项：" + json.dumps(pending_items, ensure_ascii=False)
        if any(item.get("stage_review") for item in pending_items):
            decision_focus += ("\nstage_review 标为 needs_update 表示这条待办所写的阶段已由游戏确认达成。"
                               "请用同一 id 改写过时的目的和相关步骤，或自行结束；仍有用的经济工作可以继续。")
    if pending_feedback:
        decision_focus += "\n待办更新结果：" + json.dumps(pending_feedback, ensure_ascii=False)
    if site_review_updates:
        decision_focus += ("\n这些选址旧复核已失效。当前可见的同片资源已有新的交付证据或覆盖。"
                           "median_tiles_saved 是相对当前交付点的单程直线收益。"
                           + json.dumps(site_review_updates, ensure_ascii=False))
    decision_focus += site_review_feedback(site_review)
    latest_action = next((row for row in reversed(action_summary) if "delivery" in row), {})
    camera_action = latest_action.get("camera_action")
    if latest_action.get("reason_code") == "farm_site_outside_view" and camera_action:
        decision_focus += ("\n上轮拟造的田在当前视野外，建造请求未发送。若想继续，先回看拟建区域附近，再按新画面选址。"
                           + json.dumps(camera_action, ensure_ascii=False))
    review = (food_transition or {}).get("scout_berry_review")
    if review and review["state"] == "no_current_target":
        decision_focus += (f"\n镜头已到达浆果回查点 {review['site']}，这一帧该处没有可派工的浆果 ID。"
                           "再次选择同一位置不会扩大视野。可以等斥候带来新信息、换地点或回基地。")
    if mining_survey:
        when = "镜头已到达矿区，这一帧" if mining_survey["currently_centered"] else "最近一次到达矿区时"
        resource = "金矿" if mining_survey["resource"] == "gold" else "石矿"
        decision_focus += f"\n{when}没有可派工的{resource}编号。再次把镜头移到同一点不会增加单位视野。"
        if "scout_action" in mining_survey:
            decision_focus += ("可选择用 scout_action 派斥候靠近，按新观察核对矿点。"
                               "scout_waypoint 为 true 表示先朝矿区走一段。")
        decision_focus += "也可以另找一处。\n" + json.dumps(mining_survey, ensure_ascii=False)
    if dropoff_comparisons:
        decision_focus += ("\n分别判断升级库存和已有工人的交付安排。research_budget 只核对当前未支付的升级费用。"
                           "库存够用时，仍可单独评估现有工人会在该区工作多久、现在往哪里交、"
                           "以及建新交付点的花费和其他木材用途，再决定维持、建造或另行安排。"
                           "current_delivery 区分本区已到场人数和已分配人数。交付距离是直线估计，"
                           "observed_delivery 有交付记录，nearest_estimate 只表示最近的交付点。"
                           "余量为 null 表示未确认。nearby_resource_site 和 can_recheck 提供可回查的资源区；"
                           "历史余量只能作线索，有 camera_action 时可以切镜头复看。\n"
                           + json.dumps(dropoff_comparisons, ensure_ascii=False))
    if action_summary:
        decision_focus += ("\n近期行动简报。receipt_status 是游戏回执，observed 是后续观察。"
                           "结果未知时先看现场。采集请求因旧编号未发送、并附 camera_action 时，"
                           "可选择回查该矿区，再从新画面的 current_targets 选编号。"
                           "建造反馈中的 camera_action 可用于回看视野外的拟建区域。\n"
                           "farm_options 是找不到田位后已核对的其他范围、交粮点或回查动作。"
                           "当前状态和回执较旧记录更新时，请按新证据改变安排。\n"
                           + json.dumps(action_summary, ensure_ascii=False))
    return (instructions + decision_focus + allocation_text + knowledge + feedback
            + "\n当前状态：" + json.dumps(context, ensure_ascii=False)
            + "\n当前对象：" + json.dumps(targets, ensure_ascii=False))
