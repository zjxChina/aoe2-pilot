"""Recognize the same game events for a short wait or a saved review."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, SOURCES
from ..trials.build_evidence import available_dropoff, complete, iter_deposits
from .resource_ledger import carried_drops, confirmed_income_amount, stocks
from .work_area import reconciled_delivery_intervals


RESEARCH_STATE_FIELDS = {"feudal": "feudal_state", "castle": "castle_state"}


def read_event_condition(raw, snapshot=None):
    if not isinstance(raw, dict):
        return None
    event = raw.get("event")
    if event in ("resource_income", "workers_delivered"):
        resource = raw.get("resource")
        if not isinstance(resource, str) or resource not in SOURCES or (snapshot is not None and resource not in stocks(snapshot)):
            return None
        if event == "resource_income":
            return dict(event=event, resource=resource)
        actors = raw.get("actors")
        if (not isinstance(actors, list) or not actors or any(type(ident) is not int or ident < 1 for ident in actors)
                or len(set(actors)) != len(actors)):
            return None
        if snapshot is None or all(snapshot.entities.get(ident, {}).get("kind") == "worker" for ident in actors):
            return dict(event=event, resource=resource, actors=list(actors))
    elif event == "building_finished":
        target = raw.get("target")
        if snapshot is not None:
            target = entity_reference(target, snapshot.entities)
            if snapshot.entities.get(target, {}).get("kind") not in FEUDAL_BUILDINGS:
                return None
        if type(target) is int and target > 0:
            return dict(event=event, target=target)
    elif event == "research_state_changed":
        target = raw.get("target")
        if isinstance(target, str) and target in RESEARCH_STATE_FIELDS and (
            snapshot is None or getattr(snapshot, RESEARCH_STATE_FIELDS[target]) is not None
        ):
            return dict(event=event, target=target)
    return None


def event_history(snapshot, samples, since):
    """Use one sample per game second within the requested observation window."""
    if snapshot is None or since is None or since > snapshot.game_s:
        return []
    earlier = {row.game_s: row for row in samples if since <= row.game_s < snapshot.game_s}
    return [*(earlier[second] for second in sorted(earlier)), snapshot]


def worker_deliveries(history, resource, actors):
    """Attribute deposits by the selected workers using reconciled carrying and stock changes."""
    valid = reconciled_delivery_intervals(history, resource)
    delivered = {}
    if valid:
        dropoffs = {row["id"]: row for index in valid for row in history[index + 1].entities.values()
                    if available_dropoff(row, resource)}
        for building in dropoffs.values():
            for event in iter_deposits(history, building, resource, history[0].game_s,
                                       worker_ids=set(actors), interval_indices=valid):
                actor, when = event["worker_id"], event["game_s"]
                delivered[actor] = min(when, delivered.get(actor, when))
    return dict(delivery_game_s=delivered, unconfirmed_actors=sorted(set(actors) - delivered.keys()))


def event_evidence(condition, history):
    """Return the first evidence for the condition, even if a later sample has changed."""
    event = condition["event"]
    if event == "building_finished":
        for sample in history:
            unit = sample.entities.get(condition["target"], {})
            if unit.get("kind") in FEUDAL_BUILDINGS and complete(unit):
                return dict(condition, game_s=sample.game_s)
    elif event == "workers_delivered":
        progress = worker_deliveries(history, condition["resource"], condition["actors"])
        if not progress["unconfirmed_actors"]:
            return dict(condition, game_s=max(progress["delivery_game_s"].values()), **progress)
    else:
        for before, after in zip(history, history[1:]):
            if event == "research_state_changed":
                field = RESEARCH_STATE_FIELDS[condition["target"]]
                previous, current = getattr(before, field), getattr(after, field)
                if previous is not None and current is not None and previous != current:
                    return dict(condition, game_s=after.game_s, previous=previous, current=current)
            elif event == "resource_income" and 0 < after.game_s - before.game_s <= 2:
                resource = condition["resource"]
                delta = carried_drops(before, after, resource)
                if amount := confirmed_income_amount(stocks(before), stocks(after), resource, delta):
                    return dict(condition, game_s=after.game_s, amount=amount)
    return None
