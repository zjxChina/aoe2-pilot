"""Keep a model-selected gather order attached to its pending review condition."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import MAX_GATHER_ACTORS, STOCK_BY_SOURCE, available_worker
from .resource_depletion import DEPLETION_EVENT, depletion_targets
from .workforce import worker_jobs


def depletion_condition(targets):
    return {"all": [dict(event=DEPLETION_EVENT, targets=targets)]}


def normalize_saved_gather(item):
    """Read the earlier sheep-only format as a resource-depletion condition."""
    gather = item.get("gather_after") or {}
    if "sources" not in gather:
        return item
    gather = dict(gather)
    sources = gather.pop("sources")
    item = dict(item, gather_after=gather, review_if=depletion_condition([f"F{ident}" for ident in sources]),
                review_since_game_s=0)
    item.pop("review_due_since", None)
    return item


def read_gather_after(raw, snapshot, turn):
    if snapshot is None or turn is None or not isinstance(raw, dict) or set(raw) != {"actors", "target"}:
        return None
    actors = raw["actors"]
    workers = snapshot.records("worker")
    if (not isinstance(actors, list) or not 1 <= len(actors) <= MAX_GATHER_ACTORS
            or any(type(actor) is not int or actor not in workers for actor in actors)
            or len(set(actors)) != len(actors)):
        return None
    target = entity_reference(raw["target"], snapshot.entities)
    kind = snapshot.entities.get(target, {}).get("kind")
    if kind not in STOCK_BY_SOURCE or (kind == "farm" and len(actors) != 1):
        return None
    return dict(actors=list(actors), target=target, since_turn=turn)


def gather_after_status(item, review, snapshot, samples, commands, *, targets=None):
    plan = item["gather_after"]
    if "outcome" in plan:
        return plan["outcome"]
    if item["status"] == "deferred":
        return dict(status="paused")
    sources = depletion_targets(item.get("review_if"))
    actors = set(plan["actors"])
    if any(order.get("turn", -1) >= plan["since_turn"] and actors.intersection(order.get("actors", ()))
           and not (order["action"] == "gather" and order.get("target") in sources) for order in commands):
        return dict(status="workers_reassigned")
    if (review or {}).get("status") != "met":
        return dict(status="waiting_for_condition")

    workers = snapshot.records("worker")
    if any(actor not in workers or not available_worker(workers[actor], reassign=True) for actor in actors):
        return dict(status="workers_unavailable")
    jobs = worker_jobs(snapshot, samples, {}, actors=actors)
    if any(job.get("phase") == "returning_to_dropoff" for job in jobs.values()):
        return dict(status="waiting_for_delivery")
    targets = snapshot.entities if targets is None else targets
    return dict(status="ready" if plan["target"] in targets else "target_unavailable")


def ready_gather_after(items, reviews, snapshot, targets, samples, commands):
    for ident, item in items.items():
        if item["status"] != "active" or "gather_after" not in item:
            continue
        state = gather_after_status(item, reviews.get(ident), snapshot, samples, commands, targets=targets)
        if state["status"] == "ready":
            return ident
    return None
