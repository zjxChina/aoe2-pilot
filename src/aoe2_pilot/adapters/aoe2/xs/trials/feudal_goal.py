"""Decision prompt and replay evidence for the autonomous Feudal trial."""

from collections import Counter
from functools import cache
import json

from ...knowledge import read_card
from .castle_goal import CASTLE_GOAL, CASTLE_TOOL, castle_research_blocker
from .army_goal import ARMY_GOAL, ARMY_TOOLS, FAST_CASTLE_ARMY_GOAL
from ..actions.action_feedback import ActionCheckError
from ..actions.action_protocol import WORK_ACTIONS_GUIDE
from ..bridge.xs_bridge import MAP_RESOURCES, STANDARD_FEUDAL_FOOD, STANDARD_FEUDAL_SECONDS, TECH_STATES, command_verb
from ..observation.construction import FOUNDATION_TOOL
from ..observation.economy_knowledge import KNOWLEDGE_DIRECTORY
from ..observation.food_transition import FOOD_CONTINUITY_GUIDE, INDEPENDENT_FOOD_GUIDE
from ..observation.game_observation import owned_building_status, scout_feedback
from ..observation.production import TRAINING_QUEUE_GUIDE, pending_villager_births, town_center_production
from ..observation.prompt_context import (
    DROPOFF_COMPARISON_GUIDE, GAME_ACTIONS_GUIDE, OBSERVATION_GUIDE, SELF_TASK_GUIDE,
    action_summary_for_prompt, objects_for_prompt,
)
from ..observation.resource_report import dropoff_prompt_view, resource_report_for_prompt
from ..observation.site_review import SITE_REVIEW_PROTOCOL, site_review_feedback


REJECTIONS = {
    10: "游戏没有接受这座城镇中心的升级指令。请核对队列和游戏状态。",
    11: "游戏当前未允许封建研发，或研发已经在队列中。请看游戏反馈。",
    12: "下令时食物低于游戏报告的封建成本。请核对当前库存和规则数据。",
}
GOAL = """你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。唯一目标：升到封建时代。根据画面和游戏反馈，自行决定经济、建设、分工以及何时升级。
城镇中心研发封建时代的费用见 costs。研发能否下令以游戏报告的状态和实际库存为准。completed 和 under_construction 记录建筑进度。"""
ECONOMY_GOAL = "你是游戏 Agent，操作《帝国时代 II：决定版》蓝方。继续发展基地，让村民持续工作、资源持续入库，为下一阶段发展做准备。"
RESEARCH_TOOL = ('\n{"action":"production","operation":"research","item":"feudal","target":城镇中心编号,"reason":"依据"}。'
                 'research_available 为 true 时才可尝试，游戏正常扣费和计时。'
                 'research_conditions 中的 building_progress 是常规前置参考，关卡的完成条件见本关任务。')


ECONOMY_GUIDE = (
    "\n经济观察。把费用、队列和自己的计划与四种资源的库存、已观察到的近期收支一起看。"
    "owned_buildings 是本轮己方已有建筑，包含镜头外的建筑。completed 和 under_construction 分别是完工与在建数量。"
    "sites 提供主要建筑的编号和位置。需要某种设施时先核对现有设施，再判断是否另建。"
    "市场方面，当前工具支持建造。买卖资源和贸易车目前没有可用动作。"
    "若已有市场或已接受建造，额外建造须用 additional_market_purpose 说明该建筑的具体新用途。"
    "staffing 把还没上岗的人、已接受但尚未核对出生的订单下界、"
    "本轮可用工作和最近食物收支放在一起。"
    "resource_balance 并排给出各资源库存、近期净变化和采集人数。结合下一笔支出和可用岗位决定是否改派。"
    "\n你可以在本轮最终回复的 JSON 顶层与 action 并列写 staffing_targets，"
    "用一个对象分别给出 food、wood、gold、stone 四项的期望采集人数，均为非负整数。"
    "省略沿用，更新时重写四项，null 清除。只记录计划，实际调人仍由你下令。"
    "资源与岗位对照中的 staffing_plan 按人数比较，gap=目标减当前岗位，正数为少，负数为多。"
    "缺口旁的 jobs 列出本轮选项。空田可直接接手，new_farm.affordable_by_wood 只按库存木材估算，落地还要核对解锁、空间和人选。"
    "staffing_change 是上次观察至今全局岗位的实测变化。farm_orders 核对每人的农田目标，farm_switch 表示原农夫换田，未新增采食者。target_unconfirmed 表示还未核实。"
    "assigned 含返仓和来源待核对的人，排除已知目标耗尽者、施工者及待出生者。"
    "other_or_unknown 为其他或不明岗位人数，reassignable_ids 是可选人选。差额不代表需要增训。"
    "资源与岗位对照的 preparation 是下一阶段的筹备费用。shortfall_after_current_costs 扣除了本阶段已知的待付费用，"
    "null 表示库存或当前费用未知。可结合可采编号、镜头回查和 vision_actions 补视野动作决定何时开始筹备。"
    "stalled_ids 需要显式 reassign:true 才能尝试调动。"
    "recent_training_intents 保留已接受订单的原话和此后全局出生数；出生数按全局统计。"
    "carried_unbanked 是尚未入库的量。workers 和 worker_ids 含按旧目标或携带量推定的岗位。"
    "worker_source_status 把可确认有剩余量的目标、完工农田、正在返仓、已耗尽目标和来源未确认分开。"
    "来源未确认时，本轮证据不足以判断该处还能不能采。近期入库也可能来自已经用完的资源点。"
    "current_targets 是本轮可选目标。resource_report 把各资源的当前工作区和已知资源点放在一起。"
    "wood-* 是尚未确认成片的木材点，forest-* 是已观察到连片的林区。"
    "可比较两者的工作人数、规模、余量和交付距离。伐木场用本轮带 build_anchor 的林区委托选址。"
    "site 有 camera_action 时可切镜头核对，last_seen_remaining 是历史读数。"
    "historical_mine_ids 是矿区回查线索。已知矿区的旧矿编号可用于 camera，派工仍需本轮可采编号。"
    "build_anchor 是本轮可用于委托选址的 resource_id。回查点需等新画面给出可用资源编号。"
    "林区的 can_bind_lumber_camp 表示本轮是否确认到可绑定的连片树木。visible 只说明当前看到该区的资源。"
    "林区回查后，bindable_sites 列出本轮可绑定的 site 和 resource_id。scout_action 是可直接提交的补视野 move。"
    "食物报告区分普通目标、会反击的猎物和已确认采空。"
    "recent_gather_order 给出已接受的派工、派工前记录的岗位，以及本轮目标仍对应这条命令的人。"
)


OPENING_OBSERVATION_GUIDE = (
    "\nvisible_resource_stats 统计本轮可见对象与余量，边缘可能只看见一部分。visible_resource_choices 计本轮列出的可选编号。"
    "view_activity 给出镜头到最近城镇中心的格数和附近工作人数。若要回基地可按 town_center 的编号切镜头。"
    "\n工作区按村民的目标汇总。assigned_count 含已分派且目标可定位的人，on_site_worker_ids 已在资源附近，"
    "off_site_worker_ids 可含赶路和交付。outside_main_worker_ids 是主区以外的人，moved_workers 记录位置明显变化。"
    "other_area 是主区以外最大的一组。current_resource_ids 和 current_resource_remaining 是本轮确认的对象及余量。"
    "confirmed_delivery 是已观察到的交付，nearest_dropoff 是就近估算，距离按已知占地估算到可用交付格。"
    "mining_areas 分列金矿与石矿，carried_units 是未交的量，returning_worker_ids 已观察到交付目标。"
    "\nobserved_span_game_s 是首末两次获证之间的游戏秒数，nearest_other_dropoffs 是其他最近的完工交付点。"
    "visible_sites、nearby_resource_site 和 can_recheck 中用 site 指向 resource_report 对应资源的 sites。"
    "nearby_resource_site 和 can_recheck 提供可回查的资源区。"
    "简略引用可在那里查余量、历史观察、交付点、build_anchor 及 camera_action。"
    "可用当前 site 委托为该资源区选址，位置以工具结果为准。"
    "浆果的亲眼所见和斥候记录汇总在 food.sites，同一片地点可有旧编号。"
)


def opening_tool_instructions(*, research=RESEARCH_TOOL, army=""):
    return (GAME_ACTIONS_GUIDE + WORK_ACTIONS_GUIDE + "\n" + FOUNDATION_TOOL + "\n" + TRAINING_QUEUE_GUIDE + "\n"
            + FOOD_CONTINUITY_GUIDE + INDEPENDENT_FOOD_GUIDE + SITE_REVIEW_PROTOCOL
            + research + army + ECONOMY_GUIDE + KNOWLEDGE_DIRECTORY
            + OBSERVATION_GUIDE + DROPOFF_COMPARISON_GUIDE + OPENING_OBSERVATION_GUIDE)


def opening_instructions(*, post_feudal=False, castle_trial=False, army_trial=False, army_after_castle=True):
    army = ARMY_TOOLS if army_trial else ""
    if castle_trial:
        goal = CASTLE_GOAL
        if army_trial:
            goal = FAST_CASTLE_ARMY_GOAL if army_after_castle else ARMY_GOAL
        research = RESEARCH_TOOL + CASTLE_TOOL
    elif post_feudal:
        goal, research = ECONOMY_GOAL, ""
    else:
        goal, research = GOAL, RESEARCH_TOOL
    return goal + SELF_TASK_GUIDE + opening_tool_instructions(research=research, army=army)


def age_research_costs(snapshot, *, post_feudal, castle_trial):
    """Return current unpaid costs and any subsequent age worth preparing for."""
    if post_feudal:
        return {}, None
    castle_costs = {}
    if castle_trial and snapshot.castle_state in (-1, 0, 1):
        costs = {"food": snapshot.castle_food_cost, "gold": snapshot.castle_gold_cost}
        castle_costs = {resource: cost for resource, cost in costs.items() if cost is not None}
    if snapshot.age == 0 and snapshot.feudal_state in (-1, 0, 1):
        food = snapshot.feudal_food_cost if snapshot.feudal_state == -1 else snapshot.upgrade_food
        current = {"food": food} if food is not None else {}
        preparation = (dict(item="castle", costs=castle_costs, unknown_current_costs=("food",) if food is None else ())
                       if castle_costs else None)
        return current, preparation
    feudal_paid = snapshot.age == 0 and snapshot.feudal_state in (2, 4)
    return (castle_costs if snapshot.age == 1 or feudal_paid else {}), None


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


def prerequisite_building_progress(stage, owned, construction, action_summary, *, buildable=None):
    """Present standard-rule progress and the latest construction evidence side by side."""
    rules = prerequisite_rules(stage)
    kinds = rules["eligible_types"]
    completed = [kind for kind in kinds if owned["completed"].get(kind, 0)]
    pending = [kind for kind in kinds if owned["under_construction"].get(kind, 0)]
    progress = dict(**rules, completed_types=completed, under_construction_types=pending,
                    distinct_types_remaining=max(0, rules["required_distinct_types"] - len(completed)))
    if buildable is not None:
        progress["currently_buildable"] = [kind for kind in kinds if buildable.get(kind) is True]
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
    return command_verb("research_feudal")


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


def work_area_context(area):
    # The new facts are shown once in the resource delivery comparison.
    result = {key: value for key, value in area.items()
              if key not in ("worker_tiles", "delivery_history", "nearest_other_dropoffs")}
    if other := result.get("other_area"):
        result["other_area"] = work_area_context(other)
    return result


def feudal_prompt(snapshot, commands, evidence, targets, previous_error, *, food_transition=None,
                  placements=(), references=(), action_failures=(), workforce=None,
                  auto_scout_result=None, look_options=None, last_camera=None, resource_search=None, research_queue=None,
                  view_activity=None, site_review=None, building_budget=None, wood_area=None, food_area=None,
                  post_feudal=False, mining_areas=None, allocation=None, resource_stats=None,
                  production=None, farm_targets=(), action_summary=(), dropoff_comparisons=None,
                  pending_items=(), pending_feedback=(), mining_survey=None, castle_trial=False,
                  site_review_updates=(), include_instructions=True, owned_buildings=None, staffing_review=None,
                  building_progress=None, research_options=None, unit_context=None, foundations=()):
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
    context.update(unit_context or {})
    economy = {"owned_buildings": owned_building_status(snapshot) if owned_buildings is None else owned_buildings}
    if allocation and "staffing" in allocation:
        economy["staffing"] = allocation["staffing"]
    economy["costs"] = snapshot.cost_context()
    economy["town_center_production"] = (
        production if production is not None else town_center_production(snapshot, (), commands)
    )
    if research_options:
        economy["economic_research"] = research_options
    if castle_phase:
        economy["research_conditions"] = dict(target_age="城堡", game_state=context["castle"],
                                              research_available=context["castle_research_available"],
                                              food_stock=snapshot.food, food_cost=snapshot.castle_food_cost,
                                              gold_stock=snapshot.minerals.get("gold"), gold_cost=snapshot.castle_gold_cost)
    elif not post_feudal:
        economy["research_conditions"] = dict(
            target_age="封建", game_state=TECH_STATES.get(snapshot.feudal_state, "unknown"),
            food_stock=snapshot.food, food_cost=snapshot.upgrade_food)
    if stage := prerequisite_stage(snapshot, post_feudal=post_feudal, castle_trial=castle_trial):
        if building_progress is None:
            building_progress = prerequisite_building_progress(stage, economy["owned_buildings"],
                                                               placements, action_summary,
                                                               buildable=snapshot.buildable_castle_buildings if castle_phase else None)
        economy["research_conditions"]["building_progress"] = building_progress
    economy.update({key: value for key, value in (allocation or {}).items()
                    if key not in ("work_areas", "staffing", "comparison")})
    if report := economy.get("resource_report"):
        economy["resource_report"] = resource_report_for_prompt(report)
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
    areas = {key: work_area_context(area)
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
    if food_transition is not None and "continuity" in food_transition:
        economy["food_continuity"] = food_transition["continuity"]
    if foundations:
        economy["foundations"] = foundations
    if farm_targets:
        context["farm_targets"] = farm_targets
    recent_farms = economy.get("staffing", {}).get("farm_jobs", {}).get("recent_builds", ())
    if building_budget:
        economy["planned_building_budget"] = building_budget
    knowledge = "\n本轮参考知识（请结合实际局势选择）:\n" + "\n\n".join(references) if references else ""
    feedback = ""
    age_name = "城堡" if castle_phase else "封建"
    if research_queue and research_queue["state"] == "queued":
        feedback += f"\n{age_name}已入队，研发计时尚未开始。请用队列反馈判断是否需要先处理前面的项目。"
        if research_queue.get("likely_blocker") == "population_full":
            feedback += (f" 早于{age_name}下达的村民训练还有未出生记录，且当前人口已满；"
                         "队首村民很可能卡在人口上限。你可以根据现场自行决定如何腾出人口。")
    elif research_queue and research_queue["state"] == "researching":
        feedback += f"\n游戏已确认{age_name}开始研发，计时正在推进。"
    if snapshot.farm_available is False:
        feedback += "\n游戏报告农田当前未开放。"
        mills = economy["owned_buildings"]
        if not mills.get("completed", {}).get("mill"):
            feedback += "常规开局由完工磨坊解锁农田，本轮未见完工磨坊。"
            last_site = max((row for row in placements if row["building"] == "mill"),
                            key=lambda row: row.get("last_sent_game_s", -1), default=None)
            if mills.get("under_construction", {}).get("mill"):
                feedback += "已见磨坊在建。"
            elif last_site and last_site["state"] == "no_foundation_seen":
                feedback += f"上次记录的磨坊落点 {last_site['point']} 尚未出现地基。"
    if wood_area and wood_area.get("estimated_tile"):
        feedback += ("\nW1 的位置来自伐木工实际装木的位置，当前还没有确认树木和空地。"
                     "若这批村民会在远处继续伐木，可以回看 W1，再决定补伐木场、换伐木区或维持当前安排。")
    instructions = opening_instructions(post_feudal=post_feudal, castle_trial=castle_trial) if include_instructions else ""
    allocation_text = "\n当前调配表：" + json.dumps(economy, ensure_ascii=False)
    decision_focus = ""
    if comparison := (allocation or {}).get("comparison"):
        decision_focus += "\n资源与岗位对照：" + json.dumps(comparison, ensure_ascii=False)
    if staffing_review:
        training_note = ("训练理由是近期记录，无法逐单对应新生村民。"
                         if "training_wait" in staffing_review else "")
        blocked_note = (
            "blocked_staffing 保留村民上次被退回的工作和本轮岗位，观察到采集或施工进展后移除。"
            "waiting_game_s 是本次连续空闲或原地无任务的已观察游戏秒，null 表示当前无法确认空闲。"
            "requires_reassign 表示游戏尚未标为空闲，改派时填写 reassign:true。"
            "available_villager_jobs 列出当前可采目标、空田、造田地点和没有观察到施工者的地基。"
            if "blocked_staffing" in staffing_review else "")
        dispatch_note = ""
        if "stocked_dispatches" in staffing_review:
            dispatch_note = (
                "stocked_dispatches 合并近几轮已受理的派工，同一人按最近一次受理去向统计。"
                "observed_resource_assignment_ids 按本轮岗位归类；worker_source_status 给出对应资源目标的状态。"
                "是否在工作区见 on_site_worker_ids。coverage.demand 为 not_observed 表示这段时间无已知计划费用、支出或待核对扣费，"
                "仍可能有你尚未提出的用途。请把这个资源的库存和支出、其他资源的缺口"
                "和自己原来的安排放在一起看。可直接派工的岗位见 current_target_examples，"
                "回查线索见 recheck_actions 和 vision_actions；造田选项仍需自行选址。"
                "结合未完成事项，决定继续、开放新岗位，或暂时改派并写明回查条件。")
        food_recovery_note = ""
        if recovery := staffing_review.get("food_recovery"):
            if recovery["phase"] == "first_delivery_observed":
                food_recovery_note = "这批村民已观察到从新来源首次交粮，证据见 first_delivery。"
            elif recovery["phase"] == "interrupted":
                interruption = (
                    f"部分采食岗位中断，仍有 {recovery['workers_now']} 人采食，当前没有空田或已确认的可派工食物。"
                    if recovery.get("partial") else "采食中断且没有空田。")
                food_recovery_note = (
                    interruption + "farm_construction 给出是否已解锁、当前木材与造价和已完工交粮点。"
                    "can_attempt 表示这些条件允许尝试开田，落点仍需按画面检查。可结合已有改派和当前食物目标，"
                    "决定开新岗位、先找食物，或暂时维持分工。")
                if recovery.get("owned_livestock_offered_for_move"):
                    food_recovery_note += "owned_livestock_offered_for_move 是可移动的己方活家畜，进到当前视野后再用本轮采集编号派工。"
            else:
                opportunity = ("当前出现空田或可派工食物。" if recovery.get("partial")
                               else "新田已经完工或当前有可派工的食物。")
                food_recovery_note = (
                    "采食回查。" + opportunity + "完工田可能已有农夫，只用 open_farm_ids 中的空田派工。"
                    "核对这批改派人员的当前岗位，并结合新机会决定是否调整。")
            if "redirected_workers" in recovery:
                food_recovery_note += "redirected_workers 中的 resource 是已受理的去向，current_resource 是本轮确认的岗位。"
        wood_recheck_note = ("原伐木工转去补粮后，本轮仍未确认有人伐木。wood_recheck 给出这批人的当前岗位、"
                             "已经采到食物的证据，以及可直接观察或回查的其他林区。请根据新画面自行决定是否转场、"
                             "调哪些人，以及是否需要交付点。" if "wood_recheck" in staffing_review else "")
        decision_focus += (
            "\n本轮分工复核。结合当前调配表的库存、近期收支、待出生人数和空岗，"
            "检查这次分工变化是否需要调整。"
            "旧来源余量为 null 表示未确认。"
            "work_state_unconfirmed 中的人只是暂时没有可核实的采集岗位，仍可能在移动或换目标。"
            f"{training_note}{blocked_note}{dispatch_note}{food_recovery_note}{wood_recheck_note}"
            "由你决定是否维持、改派、准备岗位或续训，理由仍写在 reason。"
            "若安排是临时的，可以在现有待办记下回查条件。\n"
            + json.dumps(staffing_review, ensure_ascii=False))
    if pending_items:
        decision_focus += "\n你提出的未完成事项：" + json.dumps(pending_items, ensure_ascii=False)
        if any(item.get("stage_review") for item in pending_items):
            decision_focus += ("\nstage_review 标为 needs_update 表示这条待办所写的阶段已由游戏确认达成。"
                               "请用同一 id 改写过时的目的和相关步骤，或自行结束；仍有用的经济工作可以继续。")
    if pending_feedback:
        update_results = [dict({key: row[key] for key in ("index", "id", "status", "reason", "correction") if key in row},
                               **({"item_status": row["item"]["status"]} if "item" in row else {}))
                          for row in pending_feedback]
        decision_focus += "\n待办更新结果：" + json.dumps(update_results, ensure_ascii=False)
    if site_review_updates:
        decision_focus += ("\n这些选址旧复核已失效。当前可见的同片资源已有新的交付证据或覆盖。"
                           "remaining 是所选资源余量。median_tiles_saved 是按可用交付格估算的单程距离差。"
                           + json.dumps(site_review_updates, ensure_ascii=False))
    decision_focus += site_review_feedback(site_review, snapshot=snapshot)
    latest_action = next((row for row in reversed(action_summary)
                          if row.get("delivery") not in (None, "not_applicable")), {})
    camera_action = latest_action.get("camera_action")
    if latest_action.get("reason_code") == "farm_site_outside_view" and camera_action:
        decision_focus += ("\n上轮拟造的田在当前视野外，建造请求未发送。若想继续，先回看拟建区域附近，再按新画面选址。"
                           + json.dumps(camera_action, ensure_ascii=False))
    review = (food_transition or {}).get("scout_berry_review")
    if review and review["state"] == "no_current_target":
        when = "镜头已到达浆果回查点" if review.get("currently_centered", True) else "上次回查浆果点"
        decision_focus += (f"\n{when} {review['site']} 时，该处没有可派工的浆果 ID。"
                           "再次选择同一位置不会扩大视野。可继续查看其他资源区或用 farm_jobs 的回看动作核对田区。")
        if scout_action := review.get("scout_action"):
            note = "可派斥候先向该处靠近。" if review.get("scout_waypoint") else "可派斥候向这里补视野。"
            decision_focus += note + json.dumps(scout_action, ensure_ascii=False)
        elif review.get("scout_state") == "recently_dispatched":
            decision_focus += "斥候刚收到向这里探路的命令，视野还待更新。"
    if mining_survey:
        when = "镜头已到达矿区，这一帧" if mining_survey["currently_centered"] else "最近一次到达矿区时"
        resource = "金矿" if mining_survey["resource"] == "gold" else "石矿"
        decision_focus += f"\n{when}没有可派工的{resource}编号。再次把镜头移到同一点不会增加单位视野。"
        if "scout_action" in mining_survey:
            decision_focus += ("可选择用 scout_action 派斥候靠近，按新观察核对矿点。"
                               "scout_waypoint 为 true 表示先朝矿区走一段。")
        decision_focus += "也可以另找一处。\n" + json.dumps(mining_survey, ensure_ascii=False)
    if dropoff_comparisons:
        delivery = dropoff_prompt_view(dropoff_comparisons, economy.get("resource_report", {}),
                                       {"wood": wood_area, "food": food_area, **(mining_areas or {})})
        decision_focus += "\n交付点比较：" + json.dumps(delivery, ensure_ascii=False)
    if action_summary:
        actions = action_summary_for_prompt(action_summary, placements, recent_farms,
                                            current_wood_report=bool(report and "wood" in report))
        decision_focus += "\n近期行动简报\n" + json.dumps(actions, ensure_ascii=False)
    return (instructions + decision_focus + allocation_text + knowledge + feedback
            + "\n当前状态：" + json.dumps(context, ensure_ascii=False)
            + "\n当前对象：" + json.dumps(objects_for_prompt(targets), ensure_ascii=False))
