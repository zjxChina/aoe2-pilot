"""Bind a native Shift append to its current job or accepted predecessor."""

from ..observation.workforce import worker_jobs
from ..trials.build_evidence import construction_workers, unfinished_building
from ..trials.placement_feedback import tile
from .action_feedback import ActionCheckError


QUEUE_PREDECESSORS = {"build", "continue_build", "gather", "worker_move"}
CONFIRMED_GATHER_JOBS = {"resource_target_confirmed", "farm_target_confirmed"}


def bind_current_gather(decision, observed, current, recent_requests):
    """Append after the same resource job seen in the decision and execution frames."""
    actors, target = decision["actors"], decision["target"]
    before = worker_jobs(observed, (), {}, actors=actors)
    after = worker_jobs(current, (observed,), {}, actors=actors)
    sources = {}
    for actor in actors:
        old, live = before.get(actor, {}), after.get(actor, {})
        source = old.get("source_id")
        if old.get("source_status") not in CONFIRMED_GATHER_JOBS:
            raise ActionCheckError("queue_current_work_unconfirmed", f"村民 {actor} 的当前采集目标未确认，请根据新观察下令。",
                                   details={"worker_id": actor})
        if live.get("source_id") != source or live.get("source_status") == "target_depleted":
            raise ActionCheckError("queue_current_work_changed", f"村民 {actor} 已离开原采集目标或原资源已采完，追加未发送。",
                                   details={"worker_id": actor, "previous_target": source,
                                            "current_target": live.get("source_id")})
        sources[actor] = source

    if already_working := [actor for actor, source in sources.items() if source == target]:
        raise ActionCheckError("gather_already_targeted", "这些村民已在采所选目标，请另选需要追加的村民或目标。",
                               details={"already_targeted": already_working, "current_target": target})
    latest = {request["actor"]: request for request in recent_requests if request["actor"] in sources}
    already_queued = [actor for actor, request in latest.items()
                      if request.get("queue_after_target") == sources[actor] and request.get("target") == target]
    if already_queued:
        raise ActionCheckError("gather_already_queued", "这些村民已请求采完当前资源后接手所选目标，等待观察。",
                               details={"already_queued": already_queued})

    decision.update(queue_after_targets={str(actor): source for actor, source in sources.items()}, queue_foundation_id=-1)
    return {actor: current.entities.get(source, observed.entities[source])["position"] for actor, source in sources.items()}


def bind_worker_queue(decision, current, predecessor):
    if predecessor is None or current.game_s < predecessor["game_s"]:
        raise ActionCheckError("queue_build_required", "请关联本批同一村民最近一条已受理的移动、建造或采集。")
    actor = decision["actors"][0]
    if current.entities.get(actor, {}).get("kind") != "worker":
        raise ActionCheckError("worker_unavailable", "最新观察中这名村民已不可用。")
    foundation_id = -1
    if predecessor["action"] in ("build", "continue_build") and not predecessor.get("queue"):
        foundation_id = construction_workers(current).get(actor)
        foundation = current.entities.get(foundation_id, {})
        same_target = ("point" in predecessor and foundation and tile(foundation["position"]) == tile(predecessor["point"])
                       or "point" not in predecessor and foundation_id == predecessor["target"])
        if not same_target or not unfinished_building(foundation) or foundation["kind"] != predecessor["building"]:
            raise ActionCheckError("queue_construction_unconfirmed", "尚未确认这名村民正在执行关联建造，追加动作未发送。")
    decision.update(queue_after=predecessor["action_id"], queue_foundation_id=foundation_id)
    target = current.entities.get(foundation_id) or current.entities.get(predecessor.get("target"), {})
    return target.get("position", predecessor.get("point"))
