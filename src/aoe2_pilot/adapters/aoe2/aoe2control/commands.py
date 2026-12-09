"""Map resolved actions to the documented Agent Bridge commands."""

from ..xs.actions.action_feedback import ActionCheckError
from ..xs.actions.production_orders import training_item, training_queue_amount
from ..xs.bridge.xs_bridge import ECONOMIC_TECHS, FEUDAL_BUILDINGS, MILITARY_UNITS, RALLY_SET
from .observation import CASTLE, FEUDAL, cost, object_type, pending_units


RECEIPT_CODES = dict(
    gather=1, train=2, train_military=2, build=4, camera=7, research_feudal=9, research_castle=9,
    research=9, scout=13, bring_livestock=13, rally_army=13, continue_build=16,
    queued_gather=20, set_rally=RALLY_SET, worker_move=24, stop=25, queued_worker_move=26,
)
COORDINATE_MOVES = {"worker_move", "scout", "bring_livestock", "rally_army"}


def unavailable(message):
    return ActionCheckError("backend_action_unavailable", message, stage="dispatch")


def coordinates(point):
    return {"x": point[0], "y": point[1]}


def gameplay(action, **args):
    return dict(command=f"gameplay.{action}.v1", args=args)


def training_command(decision, raw):
    ident = 83 if decision["action"] == "train" else MILITARY_UNITS[decision["unit"]][0]
    definition = object_type(raw, ident)
    amount = training_queue_amount(decision, pending_units(definition), stage="dispatch")
    if (reserve := decision.get("food_reserve")) is not None:
        food = raw["player"]["attributes"][0]
        after = food - amount * cost(definition)["food"]
        if after < reserve:
            raise ActionCheckError("upgrade_food_reserved", "按执行前库存，这次训练可能占用升级预留的食物，训练未发送。",
                                   stage="dispatch", details=dict(food=food, food_required=reserve, food_after_training=after))
    return gameplay("train", object_type=ident, producers=[decision["target"]], amount=amount)


def gameplay_action(decision, raw):
    action, target = decision["action"], decision["target"]
    actors, queued = decision.get("actors", []), decision.get("queue", False)
    if action in ("train", "train_military"):
        return training_command(decision, raw)
    if action in ("research_feudal", "research_castle", "research"):
        tech = (ECONOMIC_TECHS[decision["technology"]][0] if action == "research"
                else FEUDAL if action == "research_feudal" else CASTLE)
        return gameplay("research", technology=tech, producer=target)
    if action in ("gather", "continue_build"):
        return gameplay("target", actors=actors, target=target, queue=queued)
    if action == "set_rally":
        if "rally_target" in decision:
            raise unavailable("当前可设置地面集结点。请用 point 选择坐标。")
        return gameplay("gather_point", actors=[target], position=coordinates(decision["point"]))
    if action == "build":
        if queued:
            raise unavailable("AoE2Control 的建造接口不支持追加。可在村民完工后重新决定。")
        return gameplay("build", actors=actors, object_type=FEUDAL_BUILDINGS[decision["building"]],
                        position=coordinates(decision["point"]))
    if action in COORDINATE_MOVES:
        return gameplay("move", actors=[target] if action == "scout" else actors,
                        position=coordinates(decision["point"]), queue=queued)
    if action == "stop":
        return gameplay("stop", actors=actors)
    if action == "auto_scout":
        return gameplay("auto_scout", actors=[target])
    if action == "cancel_villager":
        return gameplay("cancel_train", target=target, object_type=83, amount=1)
    raise unavailable("本轮所选动作暂未接入 AoE2Control 后端。")


def receipt_from(reply, decision, before, sequence, verb):
    action = decision["action"]
    if decision.get("queue"):
        action = "queued_" + action
    code = RECEIPT_CODES[action] if reply["status"] == "executed" else 0
    receipt = dict(sequence=sequence, verb=verb, target=decision["target"], code=code, game_s=before.game_s,
                   backend="aoe2control", native_action_id=reply.get("action_id"),
                   native_status=reply["status"], native_reason=reply.get("reason"), native_stage=reply.get("stage"),
                   food_before=before.food, wood_before=before.wood, gold_before=before.minerals["gold"],
                   stone_before=before.minerals["stone"])
    if action in ("train", "train_military"):
        item = training_item(decision)
        receipt["training_queue"] = dict(item=item, requested_total=decision.get("queue_total", 1),
                                         pending_before=before.queued_units.get(item), pending_after=None)
    return receipt
