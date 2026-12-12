"""Match remaining objectives to shared actions and observable game evidence."""

from dataclasses import dataclass
from functools import partial
from typing import Callable

from ..bridge.xs_bridge import STOCK_BY_SOURCE, TECH_STATES
from ..observation.workforce import worker_jobs
from .build_evidence import complete


Action = tuple[str, str | None]
OBSERVATION_ACTIONS = tuple((name, None) for name in ("observe", "camera", "scout", "auto_scout", "worker_move", "stop"))
MOVEMENT_SUBJECTS = {"scout": "scout", "bring_livestock": "livestock", "rally_army": "military", "worker_move": "villager"}
PRODUCTION_OPTIONS = {"train": ("train", "villager"), "train_military": ("train", None),
                      "research": ("research", None), "research_feudal": ("research", "feudal"),
                      "research_castle": ("research", "castle"), "cancel_villager": ("cancel", "villager")}


@dataclass(frozen=True)
class Objective:
    key: str
    label: str
    progress: Callable | None
    actions: tuple[Action, ...]
    villager_target: int | None = None
    panel_pattern: str | None = None
    building: str | None = None
    worker_source: str | None = None
    upgrade_prerequisite: str | None = None


@dataclass(frozen=True)
class TaskProfile:
    name: str
    objectives: tuple[Objective, ...]
    guidance: str = ""
    medal_deadlines: tuple[tuple[str, int], ...] = ()
    target_medal: str | None = None
    objective_source: str = "scenario"

    @property
    def requires_castle(self):
        return any(task.key == "castle" for task in self.objectives)


def decision_tasks(scenario, pending_items, panel):
    """Resolve the source before using the shared objective and action pipeline."""
    if scenario is not None:
        return scenario, panel or {}
    objectives = []
    for ident, item in pending_items.items():
        if item["status"] != "active":
            continue
        targets = item.get("objectives", {})
        for building, count in targets.get("buildings", {}).items():
            objectives.append(Objective(
                f"{ident}/build/{building}", f"建成 {count} 座 {building}",
                partial(building_progress, kind=building, target=count), (("build", building),), building=building,
            ))
        if (count := targets.get("villagers")) is not None:
            objectives.append(Objective(
                f"{ident}/villagers", f"达到 {count} 名在场村民",
                partial(villager_progress, target=count), (("train", None),), villager_target=count,
            ))
        for resource, count in targets.get("stockpile", {}).items():
            objectives.append(Objective(
                f"{ident}/stockpile/{resource}", f"库存达到 {count} {resource}",
                partial(stockpile_progress, resource=resource, target=count, retain_credit=False),
                (("gather", resource),),
            ))
    profile = TaskProfile("自定任务", tuple(objectives), objective_source="model") if objectives else None
    return profile, None


def stockpile_progress(snapshot, samples, *, resource, target, retain_credit=True):
    def stock(sample):
        return getattr(sample, resource) if resource in ("food", "wood") else sample.minerals.get(resource)

    current = stock(snapshot)
    reached = current is not None and current >= target
    if retain_credit and not reached:
        reached = any(
            sample.game_s <= snapshot.game_s and candidate is not None and candidate >= target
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


def task_progress(profile, snapshot, samples, *, panel=None, jobs=None):
    readings = {row["objective"]: row for row in (panel or {}).get("rows", ()) if "objective" in row}
    tasks, remaining = {}, []
    for task in profile.objectives:
        reading = readings.get(task.key)
        if panel is not None and reading is None:
            continue
        target = {"target": reading["target"]} if reading is not None and "target" in reading else {}
        checked = reading["checked"] if reading is not None else None
        count_met = False
        if task.worker_source:
            if jobs is None:
                jobs = worker_jobs(snapshot, samples, {})
            workers = sum(job.get("kind") == task.worker_source and job["phase"] in ("assigned", "returning_to_dropoff")
                          for job in jobs.values())
            current = (reading or {}).get("current")
            count_met = current is not None and "target" in target and current >= target["target"]
            facts = dict(complete=checked is True or count_met, label=task.label, worker_source=task.worker_source,
                         screen_current=current, screen_target=target.get("target"), workers_observed_at_least=workers)
        elif task.progress is None:
            facts = dict(complete=checked is True, label=task.label)
        else:
            facts = task.progress(snapshot, samples, **target)
        if reading is not None:
            facts["screen_checked"] = checked
        elif profile.objective_source == "model":
            facts["label"] = task.label
        tasks[task.key] = facts
        if not count_met and (checked is False or (checked is None and not facts["complete"])):
            remaining.append(task.key)
    source = f"{snapshot.backend}_observation" if panel is None else f"screen_with_{snapshot.backend}"
    progress = dict(source=source, game_s=snapshot.game_s,
                    objective_source=profile.objective_source,
                    tasks=tasks, remaining_tasks=remaining)
    if panel is not None:
        progress["last_screen_read"] = panel or None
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


def task_training_progress(profile, production, progress=None):
    """Relate the observed queue to explicitly configured population objectives."""
    alive = production["villagers_alive"]
    pending = production["accepted_pending_birth_at_least"]
    projected = production["villagers_with_accepted_orders_at_least"]
    goals = {task.key: task.villager_target for task in profile.objectives if task.villager_target is not None}
    if progress is not None:
        goals = {key: progress["tasks"][key]["target"] for key in goals if key in progress["tasks"]}
    result = {}
    for key, target in goals.items():
        births_needed = max(0, target - alive)
        orders_needed = None if births_needed else 0
        if projected is not None:
            orders_needed = max(0, target - projected)
        result[key] = dict(target=target, villagers_alive=alive, accepted_pending_birth_at_least=pending,
                           births_still_needed=births_needed, remaining_after_accepted_orders=orders_needed,
                           covered_by_accepted_orders=projected is not None and projected >= target)
    return result


def upgrade_food_reserve(profile, snapshot, progress, training):
    """Protect the unpaid upgrade once the scenario's workforce and buildings are covered."""
    if profile.objective_source != "scenario" or snapshot.age not in (0, 1):
        return None
    age = ("feudal", "castle")[snapshot.age]
    state = TECH_STATES.get(getattr(snapshot, f"{age}_state"))
    cost = getattr(snapshot, f"{age}_food_cost")
    if state not in ("disabled", "not_ready", "ready") or cost is None or snapshot.villager_food_cost is None:
        return None
    remaining = progress["remaining_tasks"]
    if not any(task.key in remaining and (f"research_{age}", None) in task.actions
               for task in profile.objectives):
        return None
    villager_tasks = [task.key for task in profile.objectives if task.villager_target is not None]
    if not villager_tasks or any(training.get(key, {}).get("remaining_after_accepted_orders") != 0
                                for key in villager_tasks):
        return None
    buildings = [task.key for task in profile.objectives if task.upgrade_prerequisite == age]
    # A scenario can keep the technology disabled until its other objectives are met.
    if (not buildings and state != "ready"
            or any(not progress["tasks"].get(key, {}).get("complete") for key in buildings)):
        return None
    return dict(item=age, food_required=cost, food=snapshot.food,
                training_food_cost=snapshot.training_food, food_after_training=snapshot.food - snapshot.training_food)


def task_stockpile_targets(progress):
    targets = {}
    for name in progress["remaining_tasks"]:
        task = progress["tasks"][name]
        if resource := task.get("stockpile_resource"):
            targets[resource] = max(targets.get(resource, 0), task["target"])
    return targets


def accepted_age_order_time(commands, age):
    return min((command["game_s"] for command in commands
                if command.get("action") == f"research_{age}" and command.get("code") == 9
                and type(command.get("game_s")) is int), default=None)


def evaluate_tasks(profile, samples, commands, *, scenario_result=None, panel=None):
    progress = task_progress(profile, samples[-1], samples, panel=panel) if samples else None
    if panel is None:
        objectives_observed = progress is not None and not progress["remaining_tasks"]
    else:
        rows = panel.get("rows", ())
        tasks = progress["tasks"] if progress is not None else {}
        objectives_observed = bool(rows) and all(tasks.get(row.get("objective"), {}).get("complete") for row in rows)
    outcome = scenario_result or dict(status="unknown")
    status = outcome["status"]
    if status == "unknown":
        if objectives_observed:
            goal_status = "objectives_observed" if panel is None else "awaiting_game_result"
        else:
            has_task_evidence = progress is not None and (panel is None or bool(panel.get("rows")))
            goal_status = "not_reached" if has_task_evidence else "unknown"
    else:
        goal_status = status
    last_age = next((sample for sample in reversed(samples) if sample.age is not None), None)
    first_feudal = next((sample.game_s for sample in samples if sample.age is not None and sample.age >= 1), None)
    age = dict(last_observed_age=last_age.age if last_age is not None else None,
               observed_game_s=last_age.game_s if last_age is not None else None,
               feudal_observed=first_feudal is not None if last_age is not None else None,
               first_feudal_game_s=first_feudal,
               feudal_research_state=TECH_STATES.get(samples[-1].feudal_state, "unknown") if samples else "unknown")
    medal = outcome.get("medal_awarded")
    verified = status == "victory" or (status == "unknown" and panel is None and objectives_observed)
    evidence = dict(verified=verified, goal_status=goal_status, scenario_result=outcome, player_age=age,
                    task_progress=progress, objectives_observed=objectives_observed,
                    feudal_order_accepted_game_s=accepted_age_order_time(commands, "feudal"),
                    settlement_game_s=outcome.get("settlement_game_s"), medal_awarded=medal,
                    medal_status="observed" if medal else "unknown")
    if profile.target_medal is not None:
        tiers = [tier for tier, _ in profile.medal_deadlines]
        status = "unknown"
        if medal in tiers:
            status = "achieved" if tiers.index(medal) <= tiers.index(profile.target_medal) else "not_reached"
        elif outcome["status"] == "defeat":
            status = "not_reached"
        evidence["medal_target_status"] = status
    if profile.requires_castle:
        first_castle = next((sample.game_s for sample in samples if sample.age is not None and sample.age >= 2), None)
        age.update(castle_observed=first_castle is not None if last_age is not None else None,
                   first_castle_game_s=first_castle,
                   castle_research_state=TECH_STATES.get(samples[-1].castle_state, "unknown") if samples else "unknown")
        evidence["castle_order_accepted_game_s"] = accepted_age_order_time(commands, "castle")
    if samples and samples[-1].backend == "xs":
        evidence["xs_objectives_observed"] = objectives_observed
    return evidence


def actions_for_tasks(profile, remaining, *, training_progress=None):
    actions = {}
    training_progress = training_progress or {}
    for task in profile.objectives:
        if task.key in remaining:
            orders_needed = training_progress.get(task.key, {}).get("remaining_after_accepted_orders")
            for action in dict.fromkeys((*OBSERVATION_ACTIONS, *task.actions)):
                if action[0] == "train" and orders_needed == 0:
                    continue
                actions.setdefault(action, []).append(task.key)
    return actions


def matched_tasks(allowed, decision):
    """Annotate a shared game action with the remaining objectives it can advance."""
    action = decision["action"]
    subject = None
    if action in ("build", "continue_build"):
        action, subject = "build", decision["building"]
    elif action == "research":
        subject = decision["technology"]
    if action == "set_rally":
        if decision.get("rally_resource"):
            action = "gather"
        else:
            action = "train" if decision["production_kind"] == "town_center" else "train_military"
    if action == "gather":
        resource = decision.get("resource") or decision["rally_resource"]
        stock = STOCK_BY_SOURCE[resource]
        return list(dict.fromkeys((*allowed.get((action, resource), []), *allowed.get((action, stock), []))))
    return allowed.get((action, subject), [])


def action_options(allowed, foundations=(), *, rally_kinds=(), resource_rally=True):
    options = []
    for (action, subject), tasks in allowed.items():
        if action == "build":
            options.extend(dict(action="continue_build", subject=subject, target=foundation["tag"], tasks=tasks)
                           for foundation in foundations if foundation["kind"] == subject)
        if action in MOVEMENT_SUBJECTS:
            options.append(dict(action="move", subject=MOVEMENT_SUBJECTS[action], tasks=tasks))
        elif action in PRODUCTION_OPTIONS:
            operation, item = PRODUCTION_OPTIONS[action]
            options.append(dict(action="production", operation=operation, item=item or subject, tasks=tasks))
        else:
            options.append(dict(action=action, subject=subject, tasks=tasks))
        if action == "gather" and resource_rally and "town_center" in rally_kinds:
            options.append(dict(action="set_rally", subject=subject, tasks=tasks))
        elif (action == "train" and "town_center" in rally_kinds
              or action == "train_military" and any(kind != "town_center" for kind in rally_kinds)):
            options.append(dict(action="set_rally", subject=action, tasks=tasks))
    return options
