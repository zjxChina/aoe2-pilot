"""Present the game's active objectives before the economy and action context."""

import json

from ...knowledge import read_card
from ..actions.action_protocol import WORK_ACTIONS_GUIDE
from ..actions.economic_research import economic_research_options
from ..bridge.xs_bridge import STOCK_BY_SOURCE
from ..trials.feudal_goal import upcoming_research_costs
from ..trials.task_mode import action_options, actions_for_tasks, task_progress, task_stockpile_targets, task_training_progress
from .construction import FOUNDATION_TOOL
from .economy_knowledge import BASE_ECONOMY_CARD
from .food_transition import FOOD_CONTINUITY_GUIDE, INDEPENDENT_FOOD_GUIDE
from .game_observation import resource_search_context
from .pending_item import pending_item_view, pending_sites
from .production import TRAINING_QUEUE_GUIDE
from .site_review import SITE_REVIEW_PROTOCOL
from .turn_observation import economy_decision_context
from .workforce import dispatch_descriptions


TASK_TOOLS = """
每轮只返回一个 JSON 对象。给 action 和一句 reason。当前可用的动作见 task_actions，subject 是资源、建筑或科技类型，tasks 列出该动作关联的未完成任务。按完工、实际出生和时代变化核对任务结果。根据待办与当前局势自主选择顺序和人手。
按需使用 {"action":"batch","actions":[最多三条动作]}，后项依赖前一项受理时填 "depends_on":[1]。同一村民每批只安排一次，镜头放在最后。observe、auto_scout 和 cancel_villager 单独提交。
build 用 building、actors:[一名村民数字ID]。住房可用 site:"view" 委托选址。资源交付建筑用 survey_sites 的 site 或 resource_id 绑定服务区，可同时给 point:[地图X,地图Y] 作手选落点。
train、cancel_villager 和时代研发以城镇中心 ID 或 T 标号为 target。取消只用 cancel_villager_target。research 还给 technology（本轮 research_options 可用的项目）。研发与出村按游戏实时队列处理。
camera 用 camera_steps 中的 direction、survey_sites 中的 site 或当前目标 ID。scout 用己方斥候数字 ID 和画面上的 point。bring_livestock 用 actors:[1 到 4 个己方活家畜数字ID] 和 point。
跨轮计划可附 pending_items，写 status:"active"、purpose 和 next_step，可选 site。后续用 id 更新，可设为 completed、deferred 或 closed。food_plan 可附 purpose、next_step 和 review_when。第 3 张图是任务栏与教学提示的局部图，结合主图确认新出现的提示。"""


def task_instructions(profile):
    return (f"你正在玩《帝国时代 II：决定版》的 {profile.name}。唯一目标是完成游戏右侧任务栏列出的任务。"
            "按原版任务栏的项目和勾选推进，使用 XS 数据核对进度。若发现无法对应的任务，在 observe 的 reason 记录它。"
            "奖牌倒计时供安排节奏参考，获奖以游戏结算为准。\n"
            + profile.guidance + TASK_TOOLS + WORK_ACTIONS_GUIDE + "\n" + TRAINING_QUEUE_GUIDE
            + "task_training_progress 若显示已受理订单覆盖剩余出生，可利用这段时间推进其他任务。\n"
            + FOOD_CONTINUITY_GUIDE + INDEPENDENT_FOOD_GUIDE + "\n" + FOUNDATION_TOOL + SITE_REVIEW_PROTOCOL
            + "\n\n通用参考知识。\n" + read_card(f"{BASE_ECONOMY_CARD}.md"))


def tutorial_panel(image):
    """Keep the original task list and central coach subtitle free of map markers."""
    width, height = image.size
    panel = image.crop((width // 4, height // 12, width, height * 9 // 20))
    panel.thumbnail((1200, 450))
    return panel


def prepare_task_turn(profile, view, context, samples, commands, *,
                      action_feedback=(), decision_reasons=(), resource_views=(), search_intent=None,
                      pending_items=None, pending_feedback=(), food_plan=None, site_review=None,
                      site_review_updates=(), previous_error=None, staffing_review=None, turn=0):
    observed = view.snapshot
    progress = task_progress(profile, observed, samples)
    allowed = actions_for_tasks(profile, progress["remaining_tasks"])
    descriptions = dispatch_descriptions(view.descriptions, context.allocation)
    descriptions = [row for row in descriptions
                    if (stock := STOCK_BY_SOURCE.get(row["kind"])) is None or stock in profile.resources]
    search = resource_search_context(observed, descriptions, view.look_options, resource_views,
                                     intent=search_intent, commands=commands)
    castle_trial = ("research_castle", None) in allowed
    age_research = castle_trial or ("research_feudal", None) in allowed
    research_costs = upcoming_research_costs(observed, post_feudal=not age_research, castle_trial=castle_trial)
    allocation, _, actions, review = economy_decision_context(
        view, context, samples, commands, research_costs=research_costs, food_plan=food_plan,
        stockpile_targets=task_stockpile_targets(progress), action_feedback=action_feedback,
        decision_reasons=decision_reasons, staffing_review=staffing_review, turn=turn)
    sites = pending_sites(context)
    items = [dict(details, id=ident) for ident, item in (pending_items or {}).items()
             if (details := pending_item_view(item, sites, snapshot=observed, allocation=context.allocation,
                                              samples=samples)) is not None]
    resources = allocation["resources"]
    resource_fields = ("stock", "workers", "worker_ids", "income_seen", "spending_seen", "net",
                       "current_targets", "worker_source_status")
    techs = {name: option for name, option in economic_research_options(observed, commands).items()
             if ("research", name) in allowed}
    state = dict(
        task_labels={task.key: task.label for task in profile.objectives},
        task_progress=progress, task_actions=action_options(allowed, view.foundations),
        task_training_progress=task_training_progress(profile, context.production),
        town_center_production=context.production, capacity=observed.cap,
        resources={resource: {key: resources[resource][key] for key in resource_fields if key in resources[resource]}
                   for resource in profile.resources},
        food_budget=context.budget, food_sources={key: value for key, value in context.food.items() if key != "continuity"},
        food_continuity=context.food["continuity"], farm_targets=context.farm_targets,
        farm_jobs=context.allocation["staffing"]["farm_jobs"],
        food_plan=food_plan, idle_ids=context.workforce["idle_ids"], stalled_ids=context.workforce["stalled_ids"],
        resource_comparison=dict(allocation["comparison"], resources={
            resource: allocation["comparison"]["resources"][resource] for resource in profile.resources}),
        research_queue=context.research_queue, research_options=techs, costs=observed.cost_context(),
        camera=observed.camera[:2], camera_steps=view.look_options, last_camera=view.last_camera,
        survey_sites=context.survey_sites, resource_search=search,
        owned_livestock=[dict(id=ident, tile=row["position"][:2], food=row["food"])
                         for ident, row in observed.owned_livestock.items()],
        foundations=view.foundations, recent_build_sites=context.placements,
        site_review=site_review, site_review_updates=site_review_updates,
        action_summary=actions, pending_items=items, pending_feedback=pending_feedback, last_error=previous_error)
    if review:
        state["staffing_review"] = review
    prompt = ("按剩余任务选择本轮行动。\n" + json.dumps(state, ensure_ascii=False)
              + "\n本轮可引用对象\n" + json.dumps(descriptions, ensure_ascii=False))
    return prompt, [*search["other_recent_views"], search["current"]], state
