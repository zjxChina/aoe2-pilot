"""Describe who can take over an owned farm using the current XS observation."""

from ..trials.build_evidence import complete
from ..bridge.xs_bridge import available_worker
from ..actions.action_feedback import ActionCheckError


def farm_assignments(snapshot, previous=None):
    assignments = {ident: dict(state="open" if complete(farm) else "under_construction",
                               workers=[], possible_workers=[])
                   for ident, farm in snapshot.records("farm").items()}
    old_workers = previous.records("worker") if previous is not None else {}
    for ident, worker in snapshot.records("worker").items():
        if not available_worker(worker, reassign=True):
            continue
        target = worker["target"]
        if target in assignments:
            assignments[target]["workers"].append(ident)
            continue
        possible = worker.get("secondary_target", -1)
        if (possible not in assignments and worker.get("food", 0) > 0
                and (target == -1 or snapshot.entities.get(target, {}).get("kind") in {"town_center", "mill"})):
            possible = old_workers.get(ident, {}).get("target", -1)
        if possible in assignments:
            assignments[possible]["possible_workers"].append(ident)
    for row in assignments.values():
        row["workers"].sort()
        row["possible_workers"].sort()
        if row["state"] == "open":
            if row["workers"]:
                row["state"] = "occupied"
            elif row["possible_workers"]:
                row["state"] = "uncertain"
    return assignments


def require_open_farm(target, row):
    details = {"farm": {"id": target, **row}}
    if row["state"] == "under_construction":
        raise ActionCheckError("farm_under_construction", f"农田 {target} 尚未完工，当前不能安排耕作。",
                               details=details)
    if row["state"] == "occupied":
        workers = '、'.join(map(str, row["workers"]))
        raise ActionCheckError("farm_occupied", f"农田 {target} 已有村民 {workers} 以它为工作目标，请另选采食位置。",
                               details=details)
    if row["state"] == "uncertain":
        raise ActionCheckError("farm_occupancy_unknown", f"农田 {target} 可能仍有村民在交粮或返回，本轮无法确认空置。",
                               details=details)


def validate_farm_gather(target, actors, snapshot, previous):
    if len(actors) != 1:
        raise ActionCheckError("farm_worker_count", f"农田 {target} 一次只能安排一名村民，请自行选择一人和其他人的工作。")
    require_open_farm(target, farm_assignments(snapshot, previous)[target])
