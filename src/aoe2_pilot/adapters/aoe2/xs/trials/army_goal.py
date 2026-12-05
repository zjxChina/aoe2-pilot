"""Verify the first army using accepted orders and observable units."""

from collections import defaultdict, deque

from .castle_goal import evaluate_castle
from ..actions.unit_orders import group_movement
from ..observation.production_rally import rally_evidence


FIRST_ARMY_SIZE = 3
CASTLE_RECRUITMENT = "post_castle"
ARMY_GOAL = (
    f"你是《帝国时代 II：决定版》的蓝方玩家。目标：升到城堡时代，并让至少 {FIRST_ARMY_SIZE} 名"
    "本局训练的新军事单位集结在同一片空地。你决定建什么、何时建、训练什么兵种和在哪里集结。"
)
FAST_CASTLE_ARMY_GOAL = (
    "你是《帝国时代 II：决定版》的蓝方玩家。先尽快升到城堡时代，游戏确认进入城堡时代后再发展军队。"
    f"本局验收至少 {FIRST_ARMY_SIZE} 名在升到城堡时代后下令训练并实际出生的军事单位，"
    "到同一片空地集结。你自行决定分工、建设、升级时机、兵种和集结位置。"
)
ARMY_TOOLS = (
    '\n{"action":"production","operation":"train","item":"兵种名称","target":军事建筑编号,"reason":"依据"}。'
    '从 military.training 选择 available 为 true 的兵种和对应 targets，每次训练一个单位。'
    'military.buildable 来自本局游戏，可在升本前或研发期间按当前时代建造已经开放的军事建筑。'
    '要集结时用 move 指定已经出生的 1 到 4 个己方单位，或用 set_rally 为训练建筑预设集结点。'
    'army_progress 的 stage 表示当前目标阶段。它单独列出集结和升城堡的结果，以及本阶段可计入的现成兵员和已受理待确认出生数量。'
)


def training_births(samples, commands, *, eligible_sequences=None):
    """Match new units by type and time, one birth per accepted training order."""
    if not samples:
        return {}
    orders = iter(sorted((order for order in commands if order["action"] == "train_military"),
                         key=lambda order: (order["game_s"], order["sequence"])))
    upcoming = next(orders, None)
    pending = defaultdict(deque)
    ambiguous_queues = set()
    seen = set(samples[0].military)
    births = {}
    for snapshot in samples:
        while upcoming is not None and upcoming["game_s"] < snapshot.game_s:
            pending[upcoming["unit"]].append(upcoming)
            upcoming = next(orders, None)
        for ident, unit in snapshot.military.items():
            kind = unit["unit"]
            queue = pending[kind]
            if ident not in seen and queue:
                if eligible_sequences is not None and len(queue) > 1:
                    earlier = {order.get("target") for order in queue if order["sequence"] not in eligible_sequences}
                    later = {order.get("target") for order in queue if order["sequence"] in eligible_sequences}
                    # Birth telemetry carries no producer ID. Distinct facilities can finish out of order.
                    if earlier and later and len(earlier | later) > 1:
                        ambiguous_queues.add(kind)
                sequence = queue.popleft()["sequence"]
                birth = dict(id=ident, unit=kind, game_s=snapshot.game_s)
                if kind in ambiguous_queues:
                    birth["attribution_uncertain"] = True
                births[sequence] = birth
                if not queue:
                    ambiguous_queues.discard(kind)
            seen.add(ident)
    return births


def evaluate_army(samples, commands, *, after_castle=True):
    castle = evaluate_castle(samples, commands)
    castle_s = castle.get("first_castle_observed_s")
    orders = [order for order in commands if order["action"] == "train_military"
              and (not after_castle or (castle_s is not None and order["game_s"] > castle_s))]
    # Match the whole queue first so a pre-Castle order that finishes later cannot claim a qualifying birth.
    eligible = {order["sequence"] for order in orders}
    observed_births = training_births(samples, commands, eligible_sequences=eligible if after_castle else None) if orders else {}
    uncertain_births = [sequence for sequence in observed_births
                        if sequence in eligible and observed_births[sequence].get("attribution_uncertain")]
    births = {sequence: birth for sequence, birth in observed_births.items()
              if sequence in eligible and not birth.get("attribution_uncertain")}
    trained = {birth["id"] for birth in births.values()}
    groups = {}
    if samples:
        current = samples[-1]
        latest_moves = {}
        for order in commands:
            if order["action"] == "rally_army" and order["game_s"] < current.game_s:
                for actor in order["actors"]:
                    latest_moves[actor] = order["sequence"]
        for order in commands:
            if order["action"] != "rally_army" or order["game_s"] >= current.game_s:
                continue
            for actor in group_movement(order, current)["arrived_ids"]:
                if actor in trained and latest_moves.get(actor) == order["sequence"]:
                    groups.setdefault(tuple(order["point"]), []).append(actor)
        for order in commands:
            if (order["action"] != "set_rally" or order["production_kind"] == "town_center"
                    or order["game_s"] >= current.game_s):
                continue
            effect = rally_evidence(order, current, samples, commands)
            for birth in effect.get("new_units_at_rally", ()):
                actor = birth["id"]
                if actor in trained and actor not in latest_moves:
                    groups.setdefault(tuple(order["point"]), []).append(actor)
    point, army = max(groups.items(), default=(None, []), key=lambda item: len(item[1]))
    verified = castle["verified"] and len(army) >= FIRST_ARMY_SIZE
    return dict(verified=verified, goal_status="achieved" if verified else "not_reached",
                training_scope=CASTLE_RECRUITMENT if after_castle else "all_ages",
                castle=castle, required_units=FIRST_ARMY_SIZE, training_births=births,
                rally_point=point, rallied_ids=army,
                accepted_training_without_birth=[order["sequence"] for order in orders if order["sequence"] not in observed_births],
                **({"uncertain_training_births": uncertain_births} if uncertain_births else {}))


def army_progress(evidence, snapshot):
    """Show the two objectives independently and list living recruits available to regroup."""
    required = evidence["required_units"]
    arrived = evidence["rallied_ids"]
    living = {birth["id"] for birth in evidence["training_births"].values()} & snapshot.military.keys()
    castle_s = evidence["castle"].get("first_castle_observed_s")
    scope = evidence["training_scope"]
    rushing = scope == CASTLE_RECRUITMENT and castle_s is None
    rally_status = "not_started" if rushing else "achieved" if len(arrived) >= required else "not_reached"
    return dict(training_scope=scope, stage="reach_castle" if rushing else "develop_army",
                castle_status=evidence["castle"]["goal_status"], castle_reached_game_s=castle_s,
                rally_status=rally_status,
                required_units=required, rallied_ids=arrived, rally_point=evidence["rally_point"],
                remaining_to_rally=None if rushing else max(0, required - len(arrived)),
                other_trained_unit_ids=sorted(living.difference(arrived)),
                accepted_pending_birth_count=len(evidence["accepted_training_without_birth"]),
                **({"uncertain_training_birth_count": len(evidence["uncertain_training_births"])}
                   if evidence.get("uncertain_training_births") else {}))
