"""Bind a native Shift append to the accepted order it follows."""

from ..trials.build_evidence import construction_workers, unfinished_building
from ..trials.placement_feedback import tile
from .action_feedback import ActionCheckError


QUEUE_PREDECESSORS = {"build", "continue_build", "gather", "worker_move"}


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
