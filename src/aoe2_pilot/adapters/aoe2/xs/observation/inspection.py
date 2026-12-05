"""Read the workforce and resource ledger on request without changing the game."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import SOURCES, idle
from ..trials.build_evidence import construction_workers
from .resource_ledger import resource_ledger
from .work_continuity import build_work_reassignment


def previous_jobs(actors, snapshot, samples, commands):
    remaining = set(actors)
    jobs = {}
    for order in reversed(commands):
        if not remaining:
            break
        if order["game_s"] > snapshot.game_s:
            continue
        related = remaining.intersection(order.get("actors", ()))
        if not related or order.get("queue"):
            continue
        review = build_work_reassignment(order, samples) or {}
        for job in review.get("previous_jobs", ()):
            if job["worker"] in related:
                jobs[job["worker"]] = dict(job, order_game_s=order["game_s"], action_id=order.get("action_id"))
                remaining.discard(job["worker"])
    return jobs


def previous_source_status(actor, previous, view):
    source = previous.get("source_id") if previous else None
    if source is None or previous.get("source_unconfirmed"):
        return {"state": "unknown"}
    if previous["kind"] == "farm":
        if farm := view.farm_states.get(source):
            peers = sorted(set(farm["workers"]) - {actor})
            possible = sorted(set(farm["possible_workers"]) - {actor})
            return dict(state=farm["state"], other_workers=peers, possible_other_workers=possible)
        return {"state": "unknown"}
    peers = sorted(ident for ident, job in view.worker_jobs.items()
                   if ident != actor and job.get("source_id") == source and not job.get("source_unconfirmed"))
    return dict(state="other_workers_observed" if peers else "no_other_workers_observed", other_workers=peers)


def inspect_workers(request, view, samples, commands):
    snapshot = view.snapshot
    workers = snapshot.records("worker")
    refs = request.get("actors")
    if not isinstance(refs, list) or not refs:
        return dict(status="invalid_query", message="actors 请列出要回查的村民编号。")
    actors = [entity_reference(value, workers) for value in refs]
    if any(ident is None or ident < 0 for ident in actors) or len(set(actors)) != len(actors):
        return dict(status="invalid_query", message="请提供不同的村民编号。已失去的村民仍可用数字 ID 查询。")
    prior = previous_jobs(actors, snapshot, samples, commands)
    constructing = construction_workers(snapshot)
    rows = []
    for actor in actors:
        previous = prior.get(actor)
        row = dict(id=actor, previous_job=previous, previous_source=previous_source_status(actor, previous, view))
        if actor in workers:
            worker = workers[actor]
            job = view.worker_jobs.get(actor)
            if actor in constructing:
                job = dict(phase="constructing", structure_id=constructing[actor])
            elif job is None:
                job = dict(phase="idle" if idle(worker) else "unknown")
            row.update(status="observed", tile=list(worker["position"][:2]), current_job=job,
                       observed_target=worker["target"], observed_action=worker["action"],
                       carrying={resource: worker[resource] for resource in SOURCES if worker.get(resource, 0) > 0})
        else:
            row.update(status="unavailable", current_job=None, carrying=None)
        rows.append(row)
    return dict(status="ok", game_s=snapshot.game_s, workers=rows)


def inspect_ledger(request, view, samples, commands):
    resource = request.get("resource")
    seconds = request.get("window_game_s", 30)
    if not isinstance(resource, str) or resource not in SOURCES or type(seconds) is not int or seconds <= 0:
        return dict(status="invalid_query", message="resource 可选 food、wood、gold、stone。window_game_s 须为正整数。")
    snapshot = view.snapshot
    ledger = resource_ledger(snapshot, samples, commands, window_game_s=seconds)
    observed_window = ledger["window_game_s"]
    return dict(status="ok", resource=resource, game_s=snapshot.game_s, requested_window_game_s=seconds,
                observed_window_game_s=observed_window, **ledger["resources"][resource])
