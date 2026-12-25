"""Resolve and observe depletion of the natural resources selected in a review."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import LABELS, MAP_RESOURCES, MAX_WATCHED_RESOURCES, STOCK_BY_SOURCE
from .game_observation import RESOURCE_QUANTITY
from .resource_report import referenced_site


DEPLETION_EVENT = "resources_depleted"
KINDS_BY_LABEL = {LABELS[kind]: kind for kind in MAP_RESOURCES}


def depletion_targets(condition):
    checks = next(iter((condition or {}).values()), ())
    return {int(tag[1:]): KINDS_BY_LABEL[tag[0]] for check in checks if check.get("event") == DEPLETION_EVENT
            for tag in check["targets"]}


def read_depletion(raw, snapshot, sites, previous):
    if snapshot is None or ("targets" in raw) == ("site" in raw):
        return None
    rows = {ident: {"kind": kind} for ident, kind in depletion_targets(previous).items()}
    rows.update((ident, dict(row, kind="livestock")) for ident, row in snapshot.owned_livestock.items())
    rows.update(snapshot.entities)
    if "site" in raw:
        site = referenced_site(sites, raw["site"])
        if site is None:
            return None
        references = site.get("source_ids", site.get("current_resource_ids", ()))
        if site.get("resource_kind") in MAP_RESOURCES:
            for ident in references:
                rows.setdefault(ident, {"kind": site["resource_kind"]})
    else:
        references = raw["targets"]
    if not isinstance(references, (list, tuple)) or not 1 <= len(references) <= MAX_WATCHED_RESOURCES:
        return None
    tags = []
    for ref in references:
        ident = entity_reference(ref, rows)
        kind = rows.get(ident, {}).get("kind")
        if kind not in MAP_RESOURCES or not 0 <= ident <= 2_147_483_647:
            return None
        tags.append(f"{LABELS[kind]}{ident}")
    if len(set(tags)) != len(tags):
        return None
    if snapshot.backend == "xs" and snapshot.depleted_resource_ids is None:
        if snapshot.depleted_livestock_ids is None or any(tag[0] != "F" for tag in tags):
            return None
    return dict(event=DEPLETION_EVENT, targets=sorted(tags))


def tracked_resources(items):
    targets = {}
    for item in items.values():
        if item["status"] in ("active", "deferred"):
            targets.update(depletion_targets(item.get("review_if")))
    return tuple(sorted((ident, STOCK_BY_SOURCE[kind]) for ident, kind in targets.items()))


def depletion_evidence(check, history):
    sources = {int(tag[1:]): (tag, KINDS_BY_LABEL[tag[0]]) for tag in check["targets"]}
    depleted = {}
    amounts = {}
    for sample in history:
        confirmed = set(sample.depleted_resource_ids or ())
        confirmed.update(ident for ident in (sample.depleted_livestock_ids or ())
                         if sources.get(ident, (None, None))[1] == "livestock")
        amounts = {}
        for ident, (tag, kind) in sources.items():
            row = sample.entities.get(ident) or sample.owned_livestock.get(ident, {})
            amount = row.get(RESOURCE_QUANTITY[kind])
            if amount is not None and amount > 0:
                depleted.pop(ident, None)
                amounts[tag] = amount
            elif ident in confirmed or (sample.backend == "aoe2control" and amount == 0 and row.get("kind") == kind
                                       and (kind not in ("livestock", "hunt") or row.get("life_state") == "dead")):
                depleted.setdefault(ident, sample.game_s)
            elif ident not in depleted:
                amounts[tag] = None
    if not history:
        amounts = dict.fromkeys(check["targets"])
    reading = dict(depleted=[sources[ident][0] for ident in sorted(depleted)], remaining=amounts)
    if len(depleted) == len(sources):
        return "met", dict(reading, game_s=max(depleted.values()))
    return ("pending" if any(amount is not None for amount in amounts.values()) else "unknown"), reading
