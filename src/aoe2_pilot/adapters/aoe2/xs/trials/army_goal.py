"""Verify the first army using accepted orders and observable units."""

from collections import defaultdict, deque

from .castle_goal import evaluate_castle
from ..actions.unit_orders import group_movement
from ..observation.production_rally import rally_evidence
from ..observation.receipt_evidence import (
    RECEIPT_EFFECT_GAME_S, effect_window, observed_training_additions, receipt_indices,
)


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
    '从 military.training 选择 available 为 true 的兵种和对应 targets，数量参数见 production_queues。'
    'military.buildable 来自本局游戏，可在升本前或研发期间按当前时代建造已经开放的军事建筑。'
    '要集结时用 move 指定已经出生的 1 到 4 个己方单位，或用 set_rally 为训练建筑预设集结点。'
    'army_progress 的 stage 表示当前目标阶段。它单独列出集结和升城堡的结果，以及本阶段可计入的现成兵员和已受理待确认出生数量。'
)


def military_training_quantities(samples, orders):
    """Count actual queue additions for commands that fill a queue to a requested total."""
    indices = receipt_indices(samples) if any("queue_total" in order for order in orders) else {}
    next_training = {}
    quantities = {}
    for order in reversed(orders):
        sequence, unit = order["sequence"], order["unit"]
        stop = next_training.get(unit)
        next_training[unit] = order["game_s"]
        if "queue_total" not in order:
            quantities[sequence] = 1
            continue
        index = indices.get((sequence, order.get("code", 2), order["target"]))
        window = ()
        if index is not None:
            window = (effect_window(samples, index, order, stop_before_s=stop)
                      or effect_window(samples, index, order, stop_before_s=stop, from_receipt=True))
        if window:
            receipt = samples[index].receipt
            quantities[sequence] = max((observed_training_additions(order, window[0], after, receipt) or 0
                                        for after in window[1:] if after.game_s >= samples[index].game_s), default=0) or None
        else:
            quantities[sequence] = None
    return quantities


def training_births(samples, commands, *, eligible_sequences=None, quantities=None):
    """Match new units by type and time to the observed number of training slots."""
    if not samples:
        return {}
    training = sorted((order for order in commands if order["action"] == "train_military"),
                      key=lambda order: (order["game_s"], order["sequence"]))
    if quantities is None:
        quantities = military_training_quantities(samples, training)
    orders = iter(training)
    upcoming = next(orders, None)
    pending = defaultdict(deque)
    ambiguous_queues = set()
    unknown_quantities = {}
    seen = set(samples[0].military)
    births = {}
    for snapshot in samples:
        while upcoming is not None and upcoming["game_s"] < snapshot.game_s:
            unit = upcoming["unit"]
            quantity = quantities[upcoming["sequence"]]
            if quantity is None:
                unknown_quantities[unit] = upcoming["game_s"]
            else:
                pending[unit].extend([upcoming] * quantity)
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
                if kind in ambiguous_queues or kind in unknown_quantities:
                    birth["attribution_uncertain"] = True
                births.setdefault(sequence, []).append(birth)
                if not queue:
                    ambiguous_queues.discard(kind)
            seen.add(ident)
        unknown_quantities = {unit: second for unit, second in unknown_quantities.items()
                              if snapshot.game_s - second <= RECEIPT_EFFECT_GAME_S or snapshot.queued_units.get(unit) != 0}
    return births


def evaluate_army(samples, commands, *, after_castle=True):
    castle = evaluate_castle(samples, commands)
    castle_s = castle.get("first_castle_observed_s")
    orders = [order for order in commands if order["action"] == "train_military"
              and (not after_castle or (castle_s is not None and order["game_s"] > castle_s))]
    # Match the whole queue first so a pre-Castle order that finishes later cannot claim a qualifying birth.
    eligible = {order["sequence"] for order in orders}
    training = sorted((order for order in commands if order["action"] == "train_military"),
                      key=lambda order: (order["game_s"], order["sequence"]))
    quantities = military_training_quantities(samples, training)
    observed_births = training_births(samples, commands, eligible_sequences=eligible if after_castle else None,
                                      quantities=quantities) if orders else {}
    uncertain_births = [sequence for sequence, group in observed_births.items()
                        if sequence in eligible and any(birth.get("attribution_uncertain") for birth in group)]
    births = {sequence: confirmed for sequence, group in observed_births.items() if sequence in eligible
              and (confirmed := [birth for birth in group if not birth.get("attribution_uncertain")])}
    trained = {birth["id"] for group in births.values() for birth in group}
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
    waiting = {order["sequence"]: remaining for order in orders
               if (quantity := quantities[order["sequence"]]) is not None
               and (remaining := quantity - len(observed_births.get(order["sequence"], ()))) > 0}
    return dict(verified=verified, goal_status="achieved" if verified else "not_reached",
                training_scope=CASTLE_RECRUITMENT if after_castle else "all_ages",
                castle=castle, required_units=FIRST_ARMY_SIZE,
                training_births={sequence: dict(group[0], **({"units": group} if len(group) > 1 else {}))
                                 for sequence, group in births.items()},
                rally_point=point, rallied_ids=army,
                accepted_training_without_birth=[sequence for sequence in waiting if sequence not in observed_births],
                accepted_pending_birth_count=sum(waiting.values()),
                unconfirmed_training_quantities=[order["sequence"] for order in orders if quantities[order["sequence"]] is None],
                **({"uncertain_training_births": uncertain_births} if uncertain_births else {}))


def army_progress(evidence, snapshot):
    """Show the two objectives independently and list living recruits available to regroup."""
    required = evidence["required_units"]
    arrived = evidence["rallied_ids"]
    living = {unit["id"] for birth in evidence["training_births"].values()
              for unit in birth.get("units", (birth,))} & snapshot.military.keys()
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
                accepted_pending_birth_count=evidence.get("accepted_pending_birth_count",
                                                          len(evidence["accepted_training_without_birth"])),
                **({"unconfirmed_training_quantities": evidence["unconfirmed_training_quantities"]}
                   if evidence.get("unconfirmed_training_quantities") else {}),
                **({"uncertain_training_birth_count": len(evidence["uncertain_training_births"])}
                   if evidence.get("uncertain_training_births") else {}))
