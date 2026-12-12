"""Recognize the same game events for a short wait or a saved review."""

from math import dist

from ..actions.action_protocol import entity_reference, map_point
from ..actions.unit_orders import ARRIVAL_RADIUS, worker_stop_result
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, SOURCES, STOCK_BY_SOURCE
from ..trials.build_evidence import available_dropoff, complete, iter_deposits
from .resource_ledger import carried_drops, confirmed_income_amount, stocks
from .unit_birth import birth_evidence, producer_kind
from .work_area import reconciled_delivery_intervals


RESEARCH_STATE_FIELDS = {"feudal": "feudal_state", "castle": "castle_state"}
UNIT_EVENTS = {"unit_arrived", "workers_stopped", "work_started"}


def owned_units(snapshot):
    return (snapshot.records("worker") | snapshot.records("scout") | snapshot.owned_livestock | snapshot.military)


def read_actors(raw, available=None):
    if (not isinstance(raw, list) or not raw or any(type(ident) is not int or ident < 0 for ident in raw)
            or len(set(raw)) != len(raw) or (available is not None and any(ident not in available for ident in raw))):
        return None
    return list(raw)


def read_unit_event(event, raw, snapshot):
    available = None
    if snapshot is not None:
        available = owned_units(snapshot) if event == "unit_arrived" else snapshot.records("worker")
    actors = read_actors(raw.get("actors"), available)
    if actors is None:
        return None
    condition = dict(event=event, actors=actors)
    if event == "unit_arrived":
        try:
            return dict(condition, point=map_point(raw))
        except ValueError:
            return None
    if event == "workers_stopped":
        return condition
    target, resource = raw.get("target"), raw.get("resource")
    if target is None and isinstance(resource, str) and resource in SOURCES:
        return dict(condition, resource=resource)
    if resource is not None:
        return None
    if snapshot is not None:
        target = entity_reference(target, snapshot.entities)
        if snapshot.entities.get(target, {}).get("kind") not in STOCK_BY_SOURCE:
            return None
    if type(target) is int and target >= 0:
        return dict(condition, target=target)
    return None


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
        actors = read_actors(raw.get("actors"), snapshot.records("worker") if snapshot is not None else None)
        if actors is not None:
            return dict(event=event, resource=resource, actors=actors)
    elif isinstance(event, str) and event in UNIT_EVENTS:
        return read_unit_event(event, raw, snapshot)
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
    elif event == "unit_born":
        unit = raw.get("unit")
        kind = producer_kind(unit) if isinstance(unit, str) else None
        if kind is None:
            return None
        target = raw.get("target")
        condition = dict(event=event, unit=unit)
        if target is None:
            return condition
        if snapshot is not None:
            target = entity_reference(target, snapshot.entities)
            if snapshot.entities.get(target, {}).get("kind") != kind:
                return None
        if type(target) is int and target >= 0:
            return dict(condition, target=target)
    return None


def event_history(snapshot, samples, since):
    """Use one sample per game second within the requested observation window."""
    if snapshot is None or since is None or since > snapshot.game_s:
        return []
    earlier = {row.game_s: row for row in samples if since <= row.game_s < snapshot.game_s}
    return [*(earlier[second] for second in sorted(earlier)), snapshot]


def worker_deposit_events(history, resource, actors):
    valid = reconciled_delivery_intervals(history, resource)
    if valid:
        dropoffs = {row["id"]: row for index in valid for row in history[index + 1].entities.values()
                    if available_dropoff(row, resource)}
        for building in dropoffs.values():
            yield from iter_deposits(history, building, resource, history[0].game_s,
                                     worker_ids=actors, interval_indices=valid)


def worker_deliveries(history, resource, actors):
    """Attribute deposits by the selected workers using reconciled carrying and stock changes."""
    delivered = {}
    for event in worker_deposit_events(history, resource, set(actors)):
        actor, when = event["worker_id"], event["game_s"]
        delivered[actor] = min(when, delivered.get(actor, when))
    return dict(delivery_game_s=delivered, unconfirmed_actors=sorted(set(actors) - delivered.keys()))


def food_source_deliveries(history, actors, *, source_ids=None, previous_sources=None):
    """Follow observed food loaded at a source through to its first reconciled unloading."""
    deposits = {(event["worker_id"], event["game_s"]): event
                for event in worker_deposit_events(history, "food", set(actors))}
    if not deposits:
        return {}
    active = {actor for actor, _ in deposits}
    known_sources = {}
    loads = {}
    delivered = {}
    for before, after in zip(history, history[1:]):
        targets = source_ids if source_ids is not None else {
            sample.entities.get(actor, {}).get("target") for sample in (before, after) for actor in active
        }
        for sample in (before, after):
            known_sources.update((ident, sample.entities[ident]["kind"]) for ident in targets & sample.entities.keys()
                                 if sample.entities[ident]["kind"] in SOURCES["food"])
        if not 0 < after.game_s - before.game_s <= 2:
            loads.clear()
            continue
        for actor in active - delivered.keys():
            old = before.entities.get(actor, {})
            new = after.entities.get(actor, {})
            if old.get("kind") != "worker" or new.get("kind") != "worker":
                loads.pop(actor, None)
                continue
            change = new["food"] - old["food"]
            if change > 0:
                source = new["target"]
                if (source != old["target"] or source not in known_sources
                        or source == (previous_sources or {}).get(actor)):
                    # The new carry gain cannot establish a load from the selected source.
                    loads.pop(actor, None)
                    continue
                earlier_source, amount = loads.get(actor, (None, 0))
                loads[actor] = source, (amount if earlier_source == source else 0) + change
            elif change < 0:
                source, amount = loads.pop(actor, (None, 0))
                evidence = deposits.get((actor, after.game_s))
                if evidence and amount > new["food"]:
                    # Even if the remaining food came from this load, some of it was delivered.
                    delivered[actor] = dict(worker_id=actor, game_s=after.game_s, building_id=evidence["building_id"],
                                            source_id=source, source_kind=known_sources[source])
        if len(delivered) == len(active):
            break
    return delivered


def harvest_evidence(condition, history, *, known_targets=None):
    """A resource target alone can describe a worker walking there."""
    actors = condition["actors"]
    targets = ({condition["target"]} if "target" in condition else
               {sample.entities.get(actor, {}).get("target") for sample in history for actor in actors})
    known = {} if known_targets is None else dict(known_targets)
    seen = {}
    for before, after in zip(history, history[1:]):
        for sample in (before, after):
            known.update((ident, STOCK_BY_SOURCE[kind]) for ident in targets & sample.entities.keys()
                         if (kind := sample.entities[ident]["kind"]) in STOCK_BY_SOURCE)
        if not 0 < after.game_s - before.game_s <= 2:
            continue
        for actor in actors:
            earlier = before.entities.get(actor, {})
            worker = after.entities.get(actor, {})
            if actor in seen or earlier.get("kind") != "worker" or worker.get("kind") != "worker":
                continue
            target = worker["target"]
            resource = known.get(target)
            if (resource is None or target != earlier["target"] or condition.get("target", target) != target
                    or condition.get("resource", resource) != resource):
                continue
            gain = worker.get(resource, 0) - earlier.get(resource, 0)
            if gain > 0:
                seen[actor] = dict(game_s=after.game_s, target=target, resource=resource, carried_gain=gain)
        if len(seen) == len(actors):
            return dict(condition, game_s=after.game_s, harvest=seen)
    return None


def unit_event_evidence(condition, history):
    event = condition["event"]
    if event == "work_started":
        return harvest_evidence(condition, history)
    actors = condition["actors"]
    for sample in history:
        if event == "workers_stopped":
            if worker_stop_result(condition, sample)["state"] == "stopped":
                return dict(condition, game_s=sample.game_s, stopped_ids=actors)
        else:
            units = owned_units(sample)
            tiles = {actor: list(units[actor]["position"][:2]) for actor in actors if actor in units}
            if len(tiles) == len(actors) and all(dist(point, condition["point"]) <= ARRIVAL_RADIUS
                                                for point in tiles.values()):
                return dict(condition, game_s=sample.game_s, tiles=tiles, arrival_radius_tiles=ARRIVAL_RADIUS)
    return None


def event_evidence(condition, history):
    """Return the first evidence for the condition, even if a later sample has changed."""
    event = condition["event"]
    if event == "unit_born":
        return birth_evidence(condition, history)
    if event in UNIT_EVENTS:
        return unit_event_evidence(condition, history)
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
