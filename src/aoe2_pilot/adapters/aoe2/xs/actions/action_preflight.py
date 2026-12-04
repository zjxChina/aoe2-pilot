"""Revalidate a single approved proposal against the live game before dispatch."""

from functools import partial
import time

from .action_feedback import ActionCheckError
from .build_site import EXTRA_OCCUPANCY_BUILDINGS
from .building_space import footprint_bounds
from .command_dispatch import command_from, resource_to_recheck
from .economic_research import QUEUE_ACTIONS
from .map_action_checks import map_command, recheck_build_binding
from .unit_orders import UNIT_ACTIONS, validate_unit_order
from ..bridge.xs_bridge import VIEW_RESPONSE_TIMEOUT
from ..observation.game_observation import owned_building_status


def check_batch_conflicts(decision, sent, *, depends_on=()):
    actors = set(decision["actors"])
    queued_build = None
    if decision.get("queue"):
        queued_build = next((order for order in sent if order.get("action_id") in depends_on
                             and order["action"] == "build" and order["actors"] == decision["actors"]), None)
        if queued_build is None:
            raise ActionCheckError("queue_build_required", "追加采集须关联本批已受理、由同一名村民执行的一项建造。")
    for prior in sent:
        if prior is not queued_build and actors.intersection(prior["actors"]):
            raise ActionCheckError("batch_actor_conflict", "该村民已在本批收到另一条命令。请用新观察决定是否改派。")
        if (decision["action"] == prior["action"] == "scout" and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_actor_conflict", "该斥候已在本批收到移动命令。")
        if (decision["action"] == prior["action"] == "gather" and decision.get("resource") == "farm"
                and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_farm_conflict", "这块农田已在本批分配给一名村民。")
        if (decision["action"] in QUEUE_ACTIONS and prior["action"] in QUEUE_ACTIONS
                and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_queue_conflict", "这座建筑本批已收到队列命令，请根据新队列决定下一步。")
        if decision["action"] == prior["action"] == "build":
            left, top, right, bottom = footprint_bounds(decision["point"], decision["building"])
            x1, y1, x2, y2 = footprint_bounds(prior["point"], prior["building"])
            if max(left, x1) < min(right, x2) and max(top, y1) < min(bottom, y2):
                raise ActionCheckError("batch_footprint_conflict",
                                       f"拟建坐标 {decision['point']} 与本批已接受的建筑坐标 {prior['point']} 占地重叠。",
                                       details={"conflicting_build": {"building": prior["building"],
                                                                      "point": prior["point"]}})
    return queued_build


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


def validate_action(decision, view, collector, deadline, *, placements=(), queued_build=None):
    observed = view.snapshot
    current = collector.samples()[-1]
    require_current_view(observed, current)
    resource = resource_to_recheck(decision, observed)
    bound = decision["action"] == "build" and "source_ids" in decision.get("site_grounding", {})
    full = decision["action"] == "build" and (bound or decision["building"] in EXTRA_OCCUPANCY_BUILDINGS)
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
            raise ActionCheckError("action_view_timeout", "未取得该动作需要的 XS 观察。") from exc
        if current.game_s <= observed.game_s:
            raise ActionCheckError("game_clock_stalled", "游戏时钟未推进，请求未发送。")
    require_current_view(observed, current)
    require_market_review(decision, current, placements)
    if decision["action"] in UNIT_ACTIONS:
        validate = partial(validate_unit_order, decision, observed, size=view.capture_size)
    elif decision["action"] in ("build", "camera", "scout"):
        validate = partial(map_command, decision, observed, size=view.capture_size, samples=collector.samples(),
                           placements=placements)
    else:
        validate = partial(command_from, decision, observed, queued_build=queued_build)
    try:
        if bound:
            recheck_build_binding(decision, current, view.capture_size)
        return validate(current), current
    except ActionCheckError as exc:
        exc.snapshot = current
        raise
