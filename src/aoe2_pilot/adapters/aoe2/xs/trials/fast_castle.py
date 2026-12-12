"""Screen objectives and game evidence for Art of War Fast Castle Age."""

from functools import partial

from ..bridge.xs_bridge import TECH_STATES
from .task_mode import Objective, TaskProfile, age_progress, building_progress, villager_progress


def building_objective(kind, label):
    return Objective(kind, f"建造{label}", partial(building_progress, kind=kind),
                     (("gather", "wood"), ("build", kind), ("continue_build", kind)),
                     panel_pattern=rf"(?:已?建造|已?建成)(?:(?P<current>\d+)/)?(?P<target>\d+)?座?{label}",
                     building=kind)


def worker_objective(key, label, source):
    return Objective(key, label, None, (("gather", source),), worker_source=source,
                     panel_pattern=rf"(?P<current>\d+)/(?P<target>\d+)(?:个|名)?{label}")


def loom_progress(snapshot, _samples):
    state = TECH_STATES.get(snapshot.economic_techs.get("loom", {}).get("state"), "unknown")
    return dict(complete=state == "done", research_state=state)


FAST_CASTLE = TaskProfile(
    name="孙子兵法·快速城堡时代",
    objectives=(
        Objective("villagers", "训练任务栏要求的村民总数", partial(villager_progress, target=27),
                  (("train", None), ("gather", "food"), ("build", "house")), villager_target=27,
                  panel_pattern=r"(?:已训练|训练(?:总共)?|达到)(?:(?P<current>\d+)/)?(?P<target>\d+)(?:个|名)?村民"),
        worker_objective("shepherds", "羊倌", "livestock"),
        worker_objective("lumberjacks", "伐木工", "wood"),
        worker_objective("hunters", "猎人", "hunt"),
        worker_objective("foragers", "采果工", "berries"),
        Objective("first_boar", "狩猎第一只野猪", None, (), panel_pattern=r"(?:狩猎|猎杀)第一只野猪"),
        Objective("loom", "研究织布机", loom_progress, (("research", "loom"),), panel_pattern=r"(?:已)?(?:研究|研发)织布机"),
        building_objective("house", "房屋"),
        building_objective("lumber_camp", "伐木场"),
        building_objective("mill", "磨坊"),
        building_objective("mining_camp", "采矿场"),
        building_objective("market", "市场"),
        building_objective("blacksmith", "铁匠铺"),
        Objective("feudal", "升到封建时代", partial(age_progress, age=1),
                  (("gather", "food"), ("research_feudal", None)), panel_pattern=r"(?:升级到|升到|到达|进入)封建时代"),
        Objective("castle", "升到城堡时代", partial(age_progress, age=2),
                  (("gather", "food"), ("gather", "gold"), ("research_castle", None)),
                  panel_pattern=r"(?:升级到|升到|到达|进入)城堡时代"),
    ),
    medal_deadlines=(("gold", 840), ("silver", 1020), ("bronze", 1200)),
)
