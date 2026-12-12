"""Present a common production request over the existing game operations."""

from ..bridge.xs_bridge import ECONOMIC_TECHS, MILITARY_UNITS
from .action_feedback import ActionCheckError


QUEUE_ACTIONS = {"train", "train_military", "research_feudal", "research_castle", "research"}
MAX_TRAIN_QUEUE = 100
MAX_XS_TRAIN_COUNT = 3


def production_request(request):
    if request["action"] != "production":
        if "queue_total" in request:
            raise ActionCheckError("invalid_production_queue_total", "请在 production 的 train 操作中指定 queue_total。")
        if request["action"] in ("train", "train_military") and "count" in request:
            raise ActionCheckError("invalid_production_count", "直接 train 或 train_military 每次只训练一名单位。请省略 count，或使用 production。")
        return request
    operation, item = request.get("operation"), request.get("item")
    if not isinstance(item, str) or not item:
        raise ActionCheckError("missing_production_item", "请从 production_queues 选择要操作的 item。")
    if request.get("target") is None:
        raise ActionCheckError("missing_production_building", "请用 target 指定生产建筑编号。")
    if "count" in request:
        count = request["count"]
        maximum = MAX_XS_TRAIN_COUNT if operation == "train" and item == "villager" else 1
        if type(count) is not int or not 1 <= count <= maximum:
            raise ActionCheckError("invalid_production_count", f"此 production 操作的 count 需为 1 到 {maximum} 的整数。")
    if "queue_total" in request:
        total = request["queue_total"]
        if operation != "train" or "count" in request or type(total) is not int or not 1 <= total <= MAX_TRAIN_QUEUE:
            raise ActionCheckError("invalid_production_queue_total",
                                   f"queue_total 只用于训练，须填 1 到 {MAX_TRAIN_QUEUE} 的整数，且不与 count 同填。")
    if operation == "train" and (item == "villager" or item in MILITARY_UNITS):
        return dict(request, action="train" if item == "villager" else "train_military", unit=item)
    if operation == "research" and (item in ("feudal", "castle") or item in ECONOMIC_TECHS):
        return dict(request, action=f"research_{item}" if item in ("feudal", "castle") else "research", technology=item)
    if operation == "cancel":
        if item == "villager":
            return dict(request, action="cancel_villager")
        raise ActionCheckError("unsupported_production_cancellation", "当前能逐项取消的是画面已确认的村民训练项。")
    raise ActionCheckError("unsupported_production_item", "当前队列操作或训练、研发项目不可用。")


def is_training_group(request):
    count = request.get("count")
    return (request["action"] == "production" and request.get("operation") == "train"
            and request.get("item") == "villager" and type(count) is int and count > 1)


def training_item(decision):
    return "villager" if decision["action"] == "train" else decision["unit"]


def training_queue_amount(decision, pending, *, stage="validation"):
    """Keep adding one distinct from asking the backend to fill a pending total."""
    item, target = training_item(decision), decision["target"]
    details = dict(item=item, target=target, pending=pending)
    total = decision.get("queue_total")
    if pending is None:
        raise ActionCheckError("production_queue_unconfirmed", "本轮为该单位读取的待出生人数未知，训练未发送。",
                               stage=stage, details=details)
    if total is not None:
        if pending >= total:
            raise ActionCheckError("production_queue_satisfied", f"已有 {pending} 个同类训练项，已覆盖所请求的队列总数 {total}。",
                                   stage=stage, details=dict(details, queue_total=total))
        return total
    if pending:
        if pending < MAX_TRAIN_QUEUE:
            details["available_action"] = dict(action="production", operation="train", item=item, target=target,
                                               queue_total=pending + 1)
        raise ActionCheckError("production_order_pending",
                               f"已有 {pending} 个同类训练项。如要继续排队，请用 queue_total 指定希望保留的待出生总数。",
                               stage=stage, details=details)
    return 1


def production_order(decision):
    """Name a resolved queue operation identically for new requests and older journals."""
    action = decision["action"]
    if action in ("train", "train_military"):
        result = dict(operation="train", item=training_item(decision), target=decision["target"])
        if "queue_total" in decision:
            result["queue_total"] = decision["queue_total"]
        return result
    if action == "research":
        return dict(operation="research", item=decision["technology"], target=decision["target"])
    if action in ("research_feudal", "research_castle"):
        return dict(operation="research", item=action.removeprefix("research_"), target=decision["target"])
    if action == "cancel_villager":
        return dict(operation="cancel", item="villager", target=decision["target"])
    return None
