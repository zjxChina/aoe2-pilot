"""Revalidate a single approved proposal against the live game before dispatch."""

from functools import partial
import time

from .action_feedback import ActionCheckError
from .build_site import EXTRA_OCCUPANCY_BUILDINGS
from .building_space import footprint_bounds
from .command_dispatch import command_from, resource_to_recheck
from .map_action_checks import map_command


def check_batch_conflicts(decision, sent):
    actors = set(decision["actors"])
    for prior in sent:
        if actors.intersection(prior["actors"]):
            raise ActionCheckError("batch_actor_conflict", "该村民已在本批收到另一条命令。请用新观察决定是否改派。")
        if (decision["action"] == prior["action"] == "scout" and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_actor_conflict", "该斥候已在本批收到移动命令。")
        if (decision["action"] == prior["action"] == "gather" and decision.get("resource") == "farm"
                and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_farm_conflict", "这块农田已在本批分配给一名村民。")
        if (decision["action"] in ("train", "research_feudal", "research_castle")
                and prior["action"] in ("train", "research_feudal", "research_castle")
                and decision["target"] == prior["target"]):
            raise ActionCheckError("batch_queue_conflict", "这个城镇中心本批已收到队列命令，请根据新队列决定下一步。")
        if decision["action"] == prior["action"] == "build":
            left, top, right, bottom = footprint_bounds(decision["point"], decision["building"])
            x1, y1, x2, y2 = footprint_bounds(prior["point"], prior["building"])
            if max(left, x1) < min(right, x2) and max(top, y1) < min(bottom, y2):
                raise ActionCheckError("batch_footprint_conflict", "拟建占地与本批已接受的建造命令重叠。")


def require_current_view(observed, current):
    if (current.camera, current.zoom) != (observed.camera, observed.zoom):
        raise ActionCheckError("view_changed", "镜头已变化，请根据新画面重新决定。")


def validate_action(decision, view, collector, deadline):
    observed = view.snapshot
    current = collector.samples()[-1]
    require_current_view(observed, current)
    resource = resource_to_recheck(decision, observed)
    full = decision["action"] == "build" and decision["building"] in EXTRA_OCCUPANCY_BUILDINGS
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
            current = collector.request_view(timeout=min(3, remaining), target=None if full else resource)
        except TimeoutError as exc:
            raise ActionCheckError("action_view_timeout", "未取得该动作需要的 XS 观察。") from exc
        if current.game_s <= observed.game_s:
            raise ActionCheckError("game_clock_stalled", "游戏时钟未推进，请求未发送。")
    require_current_view(observed, current)
    if decision["action"] in ("build", "camera", "scout"):
        validate = partial(map_command, decision, observed, size=view.capture_size, samples=collector.samples())
    else:
        validate = partial(command_from, decision, observed)
    try:
        return validate(current), current
    except ActionCheckError as exc:
        exc.snapshot = current
        raise
