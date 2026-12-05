"""Use the game's Castle Age costs and verify the observed age transition."""

from ..actions.action_feedback import ActionCheckError
from ..bridge.xs_bridge import CASTLE_BUILDINGS, command_verb
from .build_evidence import complete


CASTLE_GOAL = "你是《帝国时代 II：决定版》的蓝方玩家。唯一目标：升到城堡时代。分工、建设和升级时机由你根据局势决定。"
CASTLE_TOOL = (
    '\n{"action":"production","operation":"research","item":"castle","target":城镇中心编号,"reason":"依据"}。'
    '从本轮 town_center_production.centers 选择目标，在 castle_research_available 为 true 时可尝试。'
    'research_conditions 提供本局费用及常规前置进度，能否研发以游戏状态为准。'
    'build 还支持 market（市场，4×4格）、blacksmith（铁匠铺，3×3格）、'
    'archery_range（射箭场，3×3格）、stable（马厩，3×3格）。'
    'building_progress.currently_buildable 列出本轮开放的类别，可以用 point 或 site 选址。'
)


def castle_building_status(snapshot):
    """Report the standard supported building types without deciding eligibility for the game."""
    completed, under_construction = set(), set()
    for row in snapshot.entities.values():
        if row["kind"] in CASTLE_BUILDINGS or row["kind"] == "barracks":
            (completed if complete(row) else under_construction).add(row["kind"])
    return dict(completed=sorted(completed & CASTLE_BUILDINGS.keys()),
                under_construction=sorted(under_construction & CASTLE_BUILDINGS.keys()),
                completed_barracks="barracks" in completed,
                currently_buildable=[kind for kind in CASTLE_BUILDINGS
                                     if snapshot.buildable_castle_buildings.get(kind) is True])


def castle_research_blocker(snapshot):
    if snapshot.age != 1:
        return ActionCheckError("research_wrong_age", "城堡时代研发从封建时代发起。")
    if snapshot.castle_state == 2:
        return ActionCheckError("research_in_progress", "城堡时代正在研发。")
    if snapshot.castle_state == 4:
        return ActionCheckError("research_already_queued", "城堡时代已入队，等待前面的项目。")
    if snapshot.castle_state != 1:
        buildings = castle_building_status(snapshot)
        done = "、".join(buildings["completed"]) or "未确认"
        pending = "、".join(buildings["under_construction"]) or "无"
        barracks = "。兵营已完工，可解锁射箭场和马厩，常规城堡前置单独核对" if buildings["completed_barracks"] else ""
        return ActionCheckError("research_not_ready",
                                f"游戏当前未开放城堡研发。常规前置已完工：{done}；在建：{pending}"
                                f"{barracks}。请核对可以补的不同种类封建建筑或研发队列。",
                                details={"castle_buildings": buildings})
    food, gold = snapshot.castle_food_cost, snapshot.castle_gold_cost
    gold_stock = snapshot.minerals.get("gold")
    if food is None or gold is None or gold_stock is None:
        return ActionCheckError("research_cost_unknown", "当前采样缺少城堡时代费用或黄金库存。")
    if snapshot.food < food:
        return ActionCheckError("insufficient_food", f"城堡时代需要食物 {food}，当前 {snapshot.food}。")
    if gold_stock < gold:
        return ActionCheckError("insufficient_gold", f"城堡时代需要黄金 {gold}，当前 {gold_stock}。")
    return None


def validate_castle_research(snapshot):
    blocker = castle_research_blocker(snapshot)
    if blocker is not None:
        raise blocker
    return command_verb("research_castle")


def evaluate_castle(samples, commands):
    if not samples:
        return dict(verified=False, goal_status="unknown")
    first, latest = samples[0], samples[-1]
    reached = next((sample for sample in samples if sample.age is not None and sample.age >= 2), None)
    result = dict(verified=False, goal_status="achieved" if reached else "not_reached",
                  start_age=first.age, current_age=latest.age, tech_state=latest.castle_state,
                  research_command_status="not_observed",
                  first_castle_observed_s=reached.game_s if reached else None)
    order = next((command for command in reversed(commands) if command["action"] == "research_castle"), None)
    if order is None:
        return result
    second = order["game_s"]
    accepted = next((sample for sample in samples if sample.receipt and
                     (sample.receipt["sequence"], sample.receipt["verb"], sample.receipt["code"],
                      sample.receipt["target"], sample.receipt["game_s"]) ==
                     (order["sequence"], 10, 9, order["target"], second)), None)
    if accepted is None:
        return result
    progress = [sample.game_s for sample in samples if sample.game_s >= second and sample.castle_state == 2]
    prior = [sample.game_s for sample in samples if reached and sample.game_s < reached.game_s and sample.age == 1]
    verified = bool(first.age in (0, 1) and reached and reached.game_s > second and reached.castle_state == 3)
    result.update(verified=verified, sequence=order["sequence"], town_center=order["target"], command_s=second,
                  research_command_status="completion_confirmed" if verified else "accepted",
                  first_research_observed_s=min(progress, default=None),
                  last_feudal_observed_s=max(prior, default=None),
                  expected_food=accepted.castle_food_cost, expected_gold=accepted.castle_gold_cost,
                  expected_research_seconds=accepted.castle_research_seconds,
                  food_before=accepted.receipt["food_before"], gold_before=accepted.receipt["gold_before"])
    return result
