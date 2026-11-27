"""Shared AoE2 entity and snapshot fixtures for offline tests."""

from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import Snapshot


def entity(ident, kind="worker", *, master=83, wood=0, food=0, action=-1, target=-1, position=(4, 4, 0)):
    return dict(id=ident, kind=kind, master=master, action=action, target=target, wood=wood,
                food=food, position=position, order=-1)


def sample(second, *rows, wood=150, food=50, receipt=None):
    return Snapshot(second, 6, wood, food, 7, 15, (5, 5, 0), 1.0, 6,
                    {row["id"]: row for row in rows}, receipt)
