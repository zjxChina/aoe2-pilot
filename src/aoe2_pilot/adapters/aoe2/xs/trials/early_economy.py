"""Objectives and official teaching guidance for Art of War Early Economy."""

from functools import partial

from .task_mode import (
    Objective, TaskProfile, age_progress, building_progress, stockpile_progress, task_progress, villager_progress,
)


FOOD_TARGET = 500
VILLAGER_TARGET = 21
MEDAL_DEADLINES = (("gold", 480), ("silver", 600), ("bronze", 780))

GUIDANCE = (
    "原版教学建议持续出村，人口接近上限时提前补房，用斥候探索城镇中心周边。"
    "首轮有房屋地基和可采的羊时，可先分好续房和采羊的人。让同一批采羊者集中采同一只，准备盖房的人可以直接接地基。"
    "出村（production）、续建（continue_build）和采羊（gather）可以同批进行，独立动作省略 depends_on。"
    "左侧树林旁可建伐木场，基地北侧浆果旁可建磨坊。教学还介绍由村民引野猪回基地，斥候负责探路。"
    "根据当前视野、可用行动和资源选择采食方式。"
)

WOOD_ACTIONS = (("gather", "wood"), ("build", "lumber_camp"))
FOOD_ACTIONS = (("gather", "food"), *WOOD_ACTIONS, ("build", "farm"), ("build", "mill"), ("bring_livestock", None))

EARLY_ECONOMY = TaskProfile(
    name="孙子兵法·早期经济",
    objectives=(
        Objective("stockpile_food", "囤积 500 食物", partial(stockpile_progress, resource="food", target=FOOD_TARGET),
                  (*FOOD_ACTIONS, ("research", "loom")),
                  panel_pattern=r"(?:已囤积|囤积|收集)(?:(?P<current>[0-9]+)/)?(?P<target>[0-9]+)(?:个|单位)?食物"),
        Objective("villagers", "达到 21 名村民（开局 3 名已计入）", partial(villager_progress, target=VILLAGER_TARGET),
                  (*FOOD_ACTIONS, ("train", None), ("build", "house")), villager_target=VILLAGER_TARGET,
                  panel_pattern=r"(?:已训练|训练|达到)(?:(?P<current>[0-9]+)/)?(?P<target>[0-9]+)(?:个|名)?村民"),
        Objective("lumber_camp", "建成一座伐木场", partial(building_progress, kind="lumber_camp"),
                  WOOD_ACTIONS, panel_pattern=r"(?:已?建造|已?建成)?(?:(?P<current>[0-9]+)/)?(?P<target>[0-9]+)?座?伐木场",
                  building="lumber_camp", upgrade_prerequisite="feudal"),
        Objective("mill", "建成一座磨坊", partial(building_progress, kind="mill"),
                  (*WOOD_ACTIONS, ("build", "mill")),
                  panel_pattern=r"(?:已?建造|已?建成)?(?:(?P<current>[0-9]+)/)?(?P<target>[0-9]+)?座?磨坊",
                  building="mill", upgrade_prerequisite="feudal"),
        Objective("feudal", "升到封建时代", partial(age_progress, age=1),
                  (*FOOD_ACTIONS, ("research_feudal", None), ("cancel_villager", None)),
                  panel_pattern=r"(?:升级到|升到|到达|进入)封建时代"),
    ),
    guidance=GUIDANCE,
    medal_deadlines=MEDAL_DEADLINES,
)


def lesson_progress(snapshot, samples):
    return dict(task_progress(EARLY_ECONOMY, snapshot, samples), villagers_created_total=snapshot.created,
                bronze_time_left_game_s=max(0, MEDAL_DEADLINES[-1][1] - snapshot.game_s))


def evaluate_early_economy(samples, commands):
    from .feudal_goal import evaluate_feudal

    research = evaluate_feudal(samples, commands)
    if not samples:
        return dict(research, medal_awarded=None)
    progress = lesson_progress(samples[-1], samples)
    objectives_complete = not progress["remaining_tasks"]
    return dict(research, verified=objectives_complete,
                goal_status="objectives_observed" if objectives_complete else "not_reached",
                lesson_progress=progress, medal_awarded=None)
