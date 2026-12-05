"""Present current resource options for pending reviews and food tradeoffs."""

import json

from .economy_knowledge import FOOD_TRANSITION_EXPERIENCE
from .resource_report import dropoff_site_option
from .staffing_balance import farm_build_options


RESOURCE_REVIEW_HEADING = "到期待办可用的资源操作"
FOOD_TRADEOFF_HEADING = "食物接续、木材与出村取舍"


def food_tradeoff_context(facts, allocation, production, training_progress, *,
                          remaining_trends, lumber_camp_cost, food_goal, due_items):
    food = facts["food"]
    resource_report = allocation["resource_report"]
    food_report = resource_report["food"]
    farm = dict(facts["farm"])
    open_farms = farm.pop("open_farms")
    farm["build_options"] = farm_build_options(allocation["staffing"])["farm_builds"]
    wood = facts["wood"]["stock"]
    next_villager_cost = production["villager_food_cost"]
    sources = {kind: dict(reading) for kind, reading in food["current_work_by_source"].items()}
    if "farm" in sources:
        sources["farm"].pop("remaining_by_target")

    unconfirmed_sites = [site for site in food_report["sites"] if site["current_target_count"] == 0]
    berry_rechecks = [dict(dropoff_site_option(site), state=site["state"], current_remaining=None)
                     for site in unconfirmed_sites if site["resource_kind"] == "berries"
                     and (site.get("last_seen_remaining") or 0) > 0
                     and not (due_items and site.get("camera_action"))]
    tradeoffs = dict(
        food=dict(stock=food["stock"], stock_goal=food_goal, observed_income_by_source=food["observed_income_by_source"],
                  observed_spending=food["observed_spending"], window_game_s=facts["window_game_s"],
                  current_sources=sources, gather_targets=food_report["ordinary_targets"],
                  remaining_trends=remaining_trends, berry_rechecks=berry_rechecks, open_farms=open_farms,
                  hunt_with_retaliation_risk=food_report["hunt_with_retaliation_risk"]),
        idle_worker_ids=facts["idle_worker_ids"],
        wood=dict(stock=wood, farm=farm, lumber_camp=dict(wood_cost=lumber_camp_cost,
                                                         wood_shortfall=max(0, lumber_camp_cost - wood)),
                  wood_shortfall_for_farm_and_camp=max(0, farm["wood_cost"] + lumber_camp_cost - wood)),
        training=dict(villager_food_cost=next_villager_cost, food_after_one=food["stock"] - next_villager_cost,
                      accepted_pending_births_at_least=facts["pending_births_at_least"],
                      task_births=training_progress, population_room=production["population_room"]),
    )
    lookup = dict(action="consult_knowledge", question="当前要比较的食物或出村问题",
                  cards=[FOOD_TRANSITION_EXPERIENCE])
    prompt = (f"{FOOD_TRADEOFF_HEADING}\n" + json.dumps(tradeoffs, ensure_ascii=False, separators=(",", ":"))
              + "\nremaining_trends 按同一目标列出近期实测余量，unknown 表示样本不足或本轮余量不可见。"
              "open_farms 是本轮确认可接手的空田。build_options 是可尝试的新田选址，建造者由你选。"
              "结合采食来源、木材和队列决定取舍。若把食物接续或开田延到后面，"
              "用 pending_items 记下下一步和 review_if。这轮若先临时改派，可在同一待办用 temporary_work 和 action_step 留下那批人。"
              "可选经验卡《开局食物接续与留粮经验》。如需查阅，可提交 "
              + json.dumps(lookup, ensure_ascii=False, separators=(",", ":")) + "。\n")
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
                             if site["current_target_count"] == 0 and site.get("camera_action")],
        )
        temporary_reviews = {item["id"]: jobs for item in due_items
                             if (jobs := item.get("temporary_work_review")) and "food_options" in jobs}
        staffing_note = ""
        if temporary_reviews:
            review["temporary_work_reviews"] = temporary_reviews
            staffing_note = ("temporary_work_reviews 按待办编号列出临时派工者的当前岗位、空田、新田和待出生人数。"
                             "可据此比较调现有的人、用空闲的人、等新人或回看其他食物。")
        tradeoffs["due_review"] = review
        availability = ("从 current_targets 取本轮可派工编号。" if any(current_targets.values())
                        else "本轮没有可直接派工的资源编号。")
        prompt = (f"{RESOURCE_REVIEW_HEADING}\n" + json.dumps(review, ensure_ascii=False, separators=(",", ":"))
                  + "\n" + staffing_note + availability + "回看可原样提交 camera_action，批次中把镜头放最后。"
                  "其中的 site 用于移动镜头。派工和资源建筑的服务区以新观察确认的可采资源为准。"
                  "你也可以评估下方的开田选项或处理其他工作。\n" + prompt)
    return prompt, tradeoffs
