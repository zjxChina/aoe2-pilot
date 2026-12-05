"""Identify newly observed units and attribute them to a producer when evidence permits."""

from math import dist

from ..bridge.xs_bridge import MILITARY_UNITS
from ..trials.build_evidence import complete


def producer_kind(unit):
    if unit == "villager":
        return "town_center"
    return MILITARY_UNITS[unit][1] if unit in MILITARY_UNITS else None


def nearby_producer(snapshot, position, kind):
    nearby = [row["id"] for row in snapshot.records(kind).values()
              if (kind == "town_center" or complete(row)) and dist(row["position"][:2], position[:2]) <= 5]
    return nearby[0] if len(nearby) == 1 else None


def birth_evidence(condition, history):
    unit = condition["unit"]
    villagers = unit == "villager"
    kind = producer_kind(unit)
    seen = set()
    previous = None
    for snapshot in history:
        units = snapshot.records("worker") if villagers else snapshot.military
        new = units.keys() - seen
        seen.update(units)
        if previous is not None and 0 < snapshot.game_s - previous.game_s <= 2:
            if not villagers or snapshot.created - previous.created == len(new) > 0:
                births = []
                for ident in sorted(new):
                    row = units[ident]
                    if not villagers and row["unit"] != unit:
                        continue
                    producer = nearby_producer(snapshot, row["position"], kind)
                    if (not villagers and producer is None
                            or "target" in condition and producer != condition["target"]):
                        continue
                    births.append(dict(id=ident, producer=producer))
                if births:
                    return dict(condition, game_s=snapshot.game_s, births=births,
                                source="creation_counter_and_unit_ids" if villagers else "new_ids_near_producer")
        previous = snapshot
    return None
