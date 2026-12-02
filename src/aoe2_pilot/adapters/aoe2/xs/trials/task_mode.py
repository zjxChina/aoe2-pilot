"""Match remaining objectives to shared XS actions and observable game evidence."""

from dataclasses import dataclass
from typing import Callable

from ..actions.action_feedback import ActionCheckError
from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import STOCK_BY_SOURCE, TECH_STATES
from .build_evidence import complete


Action = tuple[str, str | None]
OBSERVATION_ACTIONS = tuple((name, None) for name in ("observe", "camera", "scout", "auto_scout"))


@dataclass(frozen=True)
class Objective:
    key: str
    label: str
    progress: Callable
    actions: tuple[Action, ...]
    villager_target: int | None = None


@dataclass(frozen=True)
class TaskProfile:
    name: str
    objectives: tuple[Objective, ...]
    resources: tuple[str, ...]
    guidance: str = ""
    medal_deadlines: tuple[tuple[str, int], ...] = ()


def stockpile_progress(snapshot, samples, *, resource, target):
    def stock(sample):
        return getattr(sample, resource) if resource in ("food", "wood") else sample.minerals.get(resource)

    current = stock(snapshot)
    reached = (current is not None and current >= target) or any(
        sample.game_s <= snapshot.game_s and
        (candidate is not None and candidate >= target)
        for sample in samples
        for candidate in (stock(sample), (sample.receipt or {}).get(f"{resource}_before"))
    )
    return dict(current=current, target=target, complete=reached, stockpile_resource=resource)


def villager_progress(snapshot, _samples, *, target):
    current = len(snapshot.records("worker"))
    return dict(current=current, target=target, complete=current >= target)


def building_progress(snapshot, _samples, *, kind, target=1):
    buildings = snapshot.records(kind).values()
    finished = sum(complete(building) for building in buildings)
    return dict(current=finished, target=target, in_construction=len(buildings) - finished, complete=finished >= target)


def age_progress(snapshot, _samples, *, age):
    reached = snapshot.age is not None and snapshot.age >= age
    state = {1: snapshot.feudal_state, 2: snapshot.castle_state}.get(age)
    return dict(complete=reached, research_state=TECH_STATES.get(state, "unknown"))


def task_progress(profile, snapshot, samples):
    tasks = {task.key: task.progress(snapshot, samples) for task in profile.objectives}
    progress = dict(source="xs_observation", game_s=snapshot.game_s, tasks=tasks,
                    remaining_tasks=[key for key, facts in tasks.items() if not facts["complete"]])
    if profile.medal_deadlines:
        tier, deadline = next(((tier, cutoff) for tier, cutoff in profile.medal_deadlines if snapshot.game_s < cutoff),
                              (None, snapshot.game_s))
        progress.update(highest_tier_by_time=tier,
                        remaining_to_current_cutoff_game_s=deadline - snapshot.game_s)
    return progress


def task_training_progress(profile, production):
    """Relate the observed queue to explicitly configured population objectives."""
    projected = production["villagers_with_accepted_orders_at_least"]
    return {task.key: dict(target=task.villager_target,
                           births_still_needed=max(0, task.villager_target - production["villagers_alive"]),
                           remaining_after_accepted_orders=(max(0, task.villager_target - projected)
                                                              if projected is not None else None),
                           covered_by_accepted_orders=projected is not None and projected >= task.villager_target)
            for task in profile.objectives if task.villager_target is not None}


def task_stockpile_targets(progress):
    targets = {}
    for name in progress["remaining_tasks"]:
        task = progress["tasks"][name]
        if resource := task.get("stockpile_resource"):
            targets[resource] = max(targets.get(resource, 0), task["target"])
    return targets


def evaluate_tasks(profile, samples, _commands):
    progress = task_progress(profile, samples[-1], samples) if samples else None
    verified = progress is not None and not progress["remaining_tasks"]
    return dict(verified=verified, task_progress=progress, medal_awarded=None,
                goal_status="objectives_observed" if verified else "unknown" if progress is None else "not_reached")


def actions_for_tasks(profile, remaining):
    actions = {}
    for task in profile.objectives:
        if task.key in remaining:
            for action in dict.fromkeys((*OBSERVATION_ACTIONS, *task.actions)):
                actions.setdefault(action, []).append(task.key)
    return actions


def matched_tasks(allowed, request, targets):
    action = request["action"]
    subject = None
    if action in ("build", "research"):
        subject = request.get("building" if action == "build" else "technology")
    elif action == "continue_build":
        action = "build"
        subject = targets.get(entity_reference(request.get("target"), targets), {}).get("kind")
    elif action == "assign_farm":
        action, subject = "gather", "food"
    elif action == "gather":
        target = targets.get(entity_reference(request.get("target"), targets), {})
        kind = target.get("kind")
        if kind == "farm":
            subject = "food"
        elif kind is not None:
            subject = STOCK_BY_SOURCE.get(kind)
        else:
            resource = request.get("resource")
            subject = STOCK_BY_SOURCE.get(resource, resource) if isinstance(resource, str) else None
    if isinstance(subject, str):
        matches = allowed.get((action, subject), [])
    else:
        # Preserve the normal parser's error on missing or malformed parameters.
        matches = list(dict.fromkeys(task for (name, _), tasks in allowed.items() if name == action for task in tasks))
    if not matches:
        raise ActionCheckError("action_not_matched_to_task", "这条动作未匹配本轮剩余任务，请根据任务进度和允许动作重新选择。",
                               details={"action": action, "subject": subject})
    return matches


def action_options(allowed, foundations=()):
    options = []
    for (action, subject), tasks in allowed.items():
        if action == "build":
            options.extend(dict(action="continue_build", subject=subject, target=foundation["tag"], tasks=tasks)
                           for foundation in foundations if foundation["kind"] == subject)
        options.append(dict(action=action, subject=subject, tasks=tasks))
    return options
