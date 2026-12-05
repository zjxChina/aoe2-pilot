"""Present a common production request over the existing game operations."""

from ..bridge.xs_bridge import ECONOMIC_TECHS, MILITARY_UNITS
from .action_feedback import ActionCheckError


QUEUE_ACTIONS = {"train", "train_military", "research_feudal", "research_castle", "research"}


def production_request(request):
    if request["action"] != "production":
        return request
    operation, item = request.get("operation"), request.get("item")
    if not isinstance(item, str) or not item:
        raise ActionCheckError("missing_production_item", "请从 production_queues 选择要操作的 item。")
    if request.get("target") is None:
        raise ActionCheckError("missing_production_building", "请用 target 指定生产建筑编号。")
    if "count" in request and (type(request["count"]) is not int or request["count"] != 1):
        raise ActionCheckError("invalid_production_count", "每条 production 操作对应一个队列项目。")
    if operation == "train" and (item == "villager" or item in MILITARY_UNITS):
        return dict(request, action="train" if item == "villager" else "train_military", unit=item)
    if operation == "research" and (item in ("feudal", "castle") or item in ECONOMIC_TECHS):
        return dict(request, action=f"research_{item}" if item in ("feudal", "castle") else "research", technology=item)
    if operation == "cancel":
        if item == "villager":
            return dict(request, action="cancel_villager")
        raise ActionCheckError("unsupported_production_cancellation", "当前能逐项取消的是画面已确认的村民训练项。")
    raise ActionCheckError("unsupported_production_item", "当前队列操作或训练、研发项目不可用。")


def production_order(decision):
    """Name a resolved queue operation identically for new requests and older journals."""
    action = decision["action"]
    if action == "train":
        return dict(operation="train", item="villager", target=decision["target"])
    if action == "train_military":
        return dict(operation="train", item=decision["unit"], target=decision["target"])
    if action == "research":
        return dict(operation="research", item=decision["technology"], target=decision["target"])
    if action in ("research_feudal", "research_castle"):
        return dict(operation="research", item=action.removeprefix("research_"), target=decision["target"])
    if action == "cancel_villager":
        return dict(operation="cancel", item="villager", target=decision["target"])
    return None
