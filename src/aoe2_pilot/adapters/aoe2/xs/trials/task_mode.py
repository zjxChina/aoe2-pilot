"""Match remaining objectives to shared XS actions and observable game evidence."""

from dataclasses import dataclass
from typing import Callable

from ..actions.action_feedback import ActionCheckError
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
    guidance: str = ""
    medal_deadlines: tuple[tuple[str, int], ...] = ()
    target_medal: str | None = None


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
    if profile.target_medal is not None:
        deadline = dict(profile.medal_deadlines)[profile.target_medal]
        progress["medal_target"] = dict(tier=profile.target_medal, deadline_game_s=deadline,
                                        remaining_game_s=max(0, deadline - snapshot.game_s))
    elif profile.medal_deadlines:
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


def evaluate_tasks(profile, samples, _commands, *, scenario_result=None):
    progress = task_progress(profile, samples[-1], samples) if samples else None
    objectives_observed = progress is not None and not progress["remaining_tasks"]
    outcome = scenario_result or dict(status="unknown")
    status = outcome["status"]
    if status == "unknown":
        goal_status = "objectives_observed" if objectives_observed else "not_reached" if progress else "unknown"
    else:
        goal_status = status
    last_age = next((sample for sample in reversed(samples) if sample.age is not None), None)
    first_feudal = next((sample.game_s for sample in samples if sample.age is not None and sample.age >= 1), None)
    age = dict(last_observed_age=last_age.age if last_age is not None else None,
               observed_game_s=last_age.game_s if last_age is not None else None,
               feudal_observed=first_feudal is not None if last_age is not None else None,
               first_feudal_game_s=first_feudal,
               feudal_research_state=TECH_STATES.get(samples[-1].feudal_state, "unknown") if samples else "unknown")
    verified = status == "victory" or (status == "unknown" and objectives_observed)
    return dict(verified=verified, goal_status=goal_status, scenario_result=outcome,
                player_age=age, xs_objectives_observed=objectives_observed, task_progress=progress, medal_awarded=None)


def actions_for_tasks(profile, remaining):
    actions = {}
    for task in profile.objectives:
        if task.key in remaining:
            for action in dict.fromkeys((*OBSERVATION_ACTIONS, *task.actions)):
                actions.setdefault(action, []).append(task.key)
    return actions


def matched_tasks(allowed, decision):
    """Check a resolved action against the remaining scenario objectives."""
    action = decision["action"]
    subject = None
    if action in ("build", "continue_build"):
        action, subject = "build", decision["building"]
    elif action == "research":
        subject = decision["technology"]
    elif action == "gather":
        subject = STOCK_BY_SOURCE[decision["resource"]]
    matches = allowed.get((action, subject), [])
    if not matches:
        raise ActionCheckError("action_not_matched_to_task", "这条动作未匹配本轮剩余任务，请根据任务进度和允许动作重新选择。",
                               stage="task_match", details={"action": action, "subject": subject})
    return matches


def action_options(allowed, foundations=()):
    options = []
    for (action, subject), tasks in allowed.items():
        if action == "build":
            options.extend(dict(action="continue_build", subject=subject, target=foundation["tag"], tasks=tasks)
                           for foundation in foundations if foundation["kind"] == subject)
        options.append(dict(action=action, subject=subject, tasks=tasks))
    return options
