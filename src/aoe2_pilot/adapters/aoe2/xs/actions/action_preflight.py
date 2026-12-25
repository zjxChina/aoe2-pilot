"""Revalidate a single approved proposal against the live game before dispatch."""

from functools import partial
import time

from .action_feedback import ActionCheckError
from .build_site import EXTRA_OCCUPANCY_BUILDINGS
from .building_space import footprint_bounds
from .command_dispatch import command_from, resource_to_recheck
from .map_action_checks import map_command, recheck_build_binding
from .production_orders import QUEUE_ACTIONS, training_item, training_queue_amount
from .rally import validate_rally
from .unit_orders import UNIT_ACTIONS, validate_unit_order
from .worker_queue import QUEUE_PREDECESSORS
from ..bridge.xs_bridge import VIEW_RESPONSE_TIMEOUT
from ..observation.game_observation import owned_building_status
from ..observation.production import town_center_production
from ..trials.task_mode import task_progress, task_training_progress, upgrade_food_reserve


def check_batch_conflicts(decision, sent, *, depends_on=()):
    actors = set(decision["actors"])
    predecessor = None
    if decision.get("queue") and (depends_on or decision["action"] != "gather"):
        related = [order for order in sent if actors.issubset(order["actors"])]
        predecessor = next((order for order in reversed(related) if order["action"] in QUEUE_PREDECESSORS
                            and (order.get("action_id") in depends_on or order.get("farm_group_id") in depends_on)), None)
        if predecessor is None:
            raise ActionCheckError("queue_build_required", "追加动作须关联同一村民在本批已受理的移动、建造或采集。")
        if predecessor is not related[-1]:
            raise ActionCheckError("batch_actor_conflict", "请把追加动作接在这名村民本批最近一项动作之后。")
    for prior in sent:
        if predecessor is None and actors.intersection(prior["actors"]):
            raise ActionCheckError("batch_actor_conflict", "该村民已在本批收到另一条命令。请用新观察决定是否改派。")
        if (decision["action"] == prior["action"] == "scout" and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_actor_conflict", "该斥候已在本批收到移动命令。")
        if (decision["action"] == prior["action"] == "gather" and decision.get("resource") == "farm"
                and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_farm_conflict", "这块农田已在本批分配给一名村民。")
        if (decision["action"] in QUEUE_ACTIONS and prior["action"] in QUEUE_ACTIONS
                and decision["target"] == prior["target"]):
            group = decision.get("training_group_id")
            if not (decision["action"] == prior["action"] == "train" and group and group == prior.get("training_group_id")):
                raise ActionCheckError("batch_queue_conflict", "这座建筑本批已收到队列命令，请根据新队列决定下一步。")
        if decision["action"] == prior["action"] == "set_rally" and decision["target"] == prior["target"]:
            raise ActionCheckError("batch_rally_conflict", "这座建筑本批已收到集结点设置，请按新观察决定是否更改。")
        if decision["action"] == prior["action"] == "build":
            left, top, right, bottom = footprint_bounds(decision["point"], decision["building"])
            x1, y1, x2, y2 = footprint_bounds(prior["point"], prior["building"])
            if max(left, x1) < min(right, x2) and max(top, y1) < min(bottom, y2):
                raise ActionCheckError("batch_footprint_conflict",
                                       f"拟建坐标 {decision['point']} 与本批已接受的建筑坐标 {prior['point']} 占地重叠。",
                                       details={"conflicting_build": {"building": prior["building"],
                                                                      "point": prior["point"]}})
    return predecessor


def require_current_view(observed, current):
    if (current.camera, current.zoom) != (observed.camera, observed.zoom):
        raise ActionCheckError("view_changed", "镜头已变化，请根据新画面重新决定。")


def require_market_review(decision, snapshot, placements):
    if (decision["action"] != "build" or decision["building"] != "market"
            or decision.get("additional_market_purpose")):
        return
    markets = list(owned_building_status(snapshot)["sites"].get("market", ()))
    tiles = {tuple(row["tile"]) for row in markets}
    pending = {tuple(site["point"]) for site in placements
               if site["building"] == "market" and site["state"] == "sent_pending"} - tiles
    markets.extend(dict(tile=list(point), state="sent_pending") for point in sorted(pending))
    if markets:
        raise ActionCheckError("market_already_planned",
                               "已有完工、在建或等待确认的市场，额外建造未发送。"
                               "当前 XS 没有资源交易动作，新增市场也不能换金。"
                               "如确实需要额外市场，请根据现有建筑重新决策，并用 additional_market_purpose 说明用途。",
                               stage="review", details=dict(existing_markets=markets, market_trade_supported=False))


def validate_action(decision, view, collector, deadline, *, placements=(), queue_predecessor=None, commands=(),
                    task_profile=None, task_panel=None, require_full_view=False):
    observed = view.snapshot
    current = collector.samples()[-1]
    require_current_view(observed, current)
    resource = resource_to_recheck(decision, observed)
    bound = decision["action"] == "build" and "source_ids" in decision.get("site_grounding", {})
    full = require_full_view or (decision["action"] == "build" and (bound or decision["building"] in EXTRA_OCCUPANCY_BUILDINGS))
    needs_view = resource is not None or full
    if not needs_view and current.game_s <= observed.game_s:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ActionCheckError("time_budget", "本局执行预算已用完。")
        try:
            current = collector.wait(lambda sample: sample.game_s > observed.game_s, timeout=min(2, remaining))
        except TimeoutError as exc:
            raise ActionCheckError("game_clock_stalled", "游戏时钟未推进，请求未发送。") from exc
    if needs_view:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ActionCheckError("time_budget", "本局执行预算已用完。")
        try:
            current = collector.request_view(timeout=min(VIEW_RESPONSE_TIMEOUT, remaining),
                                             target=None if full else resource)
        except TimeoutError as exc:
            raise ActionCheckError("action_view_timeout", "未取得该动作需要的游戏观察。") from exc
        if current.game_s <= observed.game_s:
            raise ActionCheckError("game_clock_stalled", "游戏时钟未推进，请求未发送。")
    verb = check_action_snapshot(decision, view, current, samples=collector.samples(), placements=placements,
                                 queue_predecessor=queue_predecessor, commands=commands,
                                 task_profile=task_profile, task_panel=task_panel)
    return verb, current


def require_training_budget(profile, panel, snapshot, samples, commands, *, max_units=1):
    progress = task_progress(profile, snapshot, samples, panel=panel or {})
    production = town_center_production(snapshot, samples, commands)
    training = task_training_progress(profile, production, progress)
    reserve = upgrade_food_reserve(profile, snapshot, progress, training)
    if reserve is None:
        return None
    if max_units > 1:
        # The native queue can shrink between the observation and execution if a unit is born.
        reserve.update(max_new_orders=max_units, food_after_training=snapshot.food - max_units * snapshot.training_food)
    if reserve["food_after_training"] < reserve["food_required"]:
        age = "封建" if reserve["item"] == "feudal" else "城堡"
        raise ActionCheckError(
            "upgrade_food_reserved",
            f"已出生和已受理待出生村民覆盖关卡人数，建筑前置已完工。"
            f"需为{age}研发保留 {reserve['food_required']:g} 食物，当前 {reserve['food']:g}，"
            f"额外出村后只剩 {reserve['food_after_training']:g}，训练请求未发送。",
            details=reserve,
        )
    return reserve["food_required"]


def check_action_snapshot(decision, view, current, *, samples=(), placements=(), queue_predecessor=None, commands=(),
                          task_profile=None, task_panel=None):
    """Run action checks against supplied observations without requesting or sending anything."""
    observed = view.snapshot
    require_current_view(observed, current)
    require_market_review(decision, current, placements)
    if decision["action"] in UNIT_ACTIONS:
        validate = partial(validate_unit_order, decision, observed, size=view.capture_size, placements=placements,
                           queue_predecessor=queue_predecessor, samples=samples, commands=commands)
    elif decision["action"] == "set_rally":
        validate = partial(validate_rally, decision, observed, size=view.capture_size)
    elif decision["action"] in ("build", "camera", "scout"):
        validate = partial(map_command, decision, observed, size=view.capture_size, samples=samples,
                           placements=placements, queue_predecessor=queue_predecessor)
    else:
        validate = partial(command_from, decision, observed, queue_predecessor=queue_predecessor, commands=commands)
    try:
        if decision["action"] == "build" and "source_ids" in decision.get("site_grounding", {}):
            recheck_build_binding(decision, current, view.capture_size)
        verb = validate(current)
        if current.backend == "aoe2control" and decision["action"] in ("train", "train_military"):
            training_queue_amount(decision, current.queued_units.get(training_item(decision)))
        if decision["action"] == "train" and task_profile is not None:
            reserve = require_training_budget(task_profile, task_panel, current, samples, commands,
                                              max_units=decision.get("queue_total", 1))
            if reserve is not None and current.backend == "aoe2control":
                decision["food_reserve"] = reserve
        return verb
    except ActionCheckError as exc:
        exc.snapshot = current
        raise
