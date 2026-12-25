"""Aggregate telemetry intervals and align them to the decisions in actions.jsonl."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import json

from ..bridge.xs_bridge import SOURCES, constructing, idle
from ..observation.resource_ledger import resource_ledger
from ..observation.workforce import worker_jobs
from ..trials.records import summarize_model_usage, trial_records


ROLES = (*SOURCES, "building", "idle", "other")
OBSERVATIONS = ("task_observation", "food_observation")
MAX_SAMPLE_GAP_S = 2  # Same evidence horizon as deposits in the resource ledger.


def worker_groups(sample, history):
    """Classify each observed worker exactly once. Unknown activity is not idleness."""
    jobs = worker_jobs(sample, history, {})
    groups = {role: [] for role in ROLES}
    sources = Counter()
    for ident, worker in sample.records("worker").items():
        job = jobs.get(ident, {})
        if idle(worker):
            role = "idle"
        elif constructing(worker):
            role = "building"
        else:
            role = job.get("resource", "other")
        groups[role].append(ident)
        if role == "food":
            sources[job.get("kind", "unknown")] += 1
    return {role: sorted(ids) for role, ids in groups.items()}, dict(sources)


def decision_rows(events, times):
    """Tie intervals to observation time, not the later command or receipt time."""
    groups = defaultdict(list)
    for line, event in enumerate(events, 1):
        if isinstance(event.get("turn"), int):
            groups[event["turn"]].append((line, event))
    rows = []
    for turn, group in groups.items():
        records = [event for _, event in group]
        observation = next((e for e in records if e.get("event") in OBSERVATIONS), {})
        start = observation.get("game_s")
        if start is None:
            start = next((e["game_s"] for e in records if e.get("game_s") is not None), None)
        if start is None:
            continue
        actions = [dict(line=line, action=e.get("action"), target=e.get("requested_target"),
                        actors=(e.get("requested_parameters") or {}).get("actors", []),
                        reason=e.get("reason_code"), delivery=e.get("delivery"), receipt=e.get("receipt_status"))
                   for line, e in group if e.get("event") == "action_feedback"]
        jobs = observation.get("available_villager_jobs") or {}
        rows.append(dict(turn=turn, game_s=start, action_lines=[group[0][0], group[-1][0]],
                         open_farms=jobs.get("open_farm_ids", observation.get("farm_targets")),
                         actions=actions, model_usage=summarize_model_usage(records),
                         retries=sum(e.get("event") == "model_format_retry" for e in records),
                         model_errors=[line for line, e in group if str(e.get("error")).startswith("ModelError")]))
    rows.sort(key=lambda row: (row["game_s"], row["turn"]))
    if not rows or rows[0]["game_s"] > times[0]:
        rows.insert(0, dict(turn=None, game_s=times[0], action_lines=None, actions=[], retries=0,
                            model_errors=[], open_farms=None, model_usage=None))
    for row in rows:
        row.update(person_s=dict.fromkeys(ROLES, 0), idle_by_worker_s=Counter(), observed_s=0,
                   income=Counter(), spending=Counter(), unconfirmed=Counter())
    return rows


def attach_food(rows, ledger, times, samples):
    """Count each transaction once in (opening, closing], including delayed debits."""
    starts = [row["game_s"] for row in rows]

    def interval(second):
        return rows[max(0, bisect_left(starts, second) - 1)]

    for credit in ledger["income_evidence"]:
        if credit["resource"] == "food":
            interval(credit["game_s"])["income"][credit["source"]] += credit["amount"]
    for debit in ledger["order_evidence"]:
        if debit["resource"] != "food":
            continue
        if debit["amount"] is None:
            interval(debit["command_game_s"])["unconfirmed"][debit["action"]] += 1
        else:
            interval(debit["debit_game_s"])["spending"][debit["action"]] += debit["amount"]

    for index, row in enumerate(rows):
        end = rows[index + 1]["game_s"] if index + 1 < len(rows) else times[-1]
        left = max(0, bisect_right(times, row["game_s"]) - 1)
        right = max(0, bisect_right(times, end) - 1)
        before, after = samples[left], samples[right]
        row.update(end_s=end, telemetry_lines=[left + 1, right + 1], wood=before.wood,
                   opening_food=before.food, closing_food=after.food)
        row["unattributed"] = after.food - before.food - sum(row["income"].values()) + sum(row["spending"].values())


def count_work(samples, rows):
    """Use elapsed game seconds per worker, splitting spells across missing data."""
    starts = [row["game_s"] for row in rows]
    gaps, history, minutes = [], [], []
    longest = {}
    active = {}
    totals = Counter(dict.fromkeys(ROLES, 0))
    for i, sample in enumerate(samples):
        second = sample.game_s
        workers, sources = worker_groups(sample, history)
        history.append(sample)
        row = rows[bisect_right(starts, second) - 1]
        if second == row["game_s"]:
            row.update(worker_ids=workers, food_sources=sources)
        if second % 60 == 0:
            minutes.append(dict(game_s=second, turn=row["turn"], telemetry_line=i + 1,
                                food=sample.food, wood=sample.wood,
                                workers={role: len(ids) for role, ids in workers.items()}))
        if i == len(samples) - 1:
            break
        end = samples[i + 1].game_s
        elapsed = end - second
        if not elapsed:
            continue
        if elapsed > MAX_SAMPLE_GAP_S:
            gaps.append(dict(start_s=second, end_s=end, turn=row["turn"]))
            active.clear()
            continue
        row["observed_s"] += elapsed
        for role, ids in workers.items():
            row["person_s"][role] += len(ids) * elapsed
            totals[role] += len(ids) * elapsed
        for ident in workers["idle"]:
            row["idle_by_worker_s"][ident] += elapsed
        tracking = set(workers["idle"])
        if workers["wood"] and not workers["food"]:
            tracking.add("wood_without_food")
        active = {key: active.get(key, (second, row["turn"])) for key in tracking}
        for key, (start, turn) in active.items():
            metric = "idle" if isinstance(key, int) else key
            if end - start > longest.get(metric, {}).get("seconds", 0):
                longest[metric] = dict(start_s=start, end_s=end, seconds=end - start,
                                       turn=turn, last_turn=row["turn"])
                if metric == "idle":
                    longest[metric]["worker_id"] = key
    return dict(person_s=dict(totals), observed_s=sum(row["observed_s"] for row in rows),
                idle_share=totals["idle"] / totals.total() if totals.total() else None,
                longest=longest, gaps=gaps, minutes=minutes)


def highlights(rows):
    """Observation facts for navigation only. A concurrent condition does not imply a cause."""
    peaks = {}
    with_farms = [row for row in rows if row["open_farms"] and row.get("worker_ids")]
    if with_farms:
        row = max(with_farms, key=lambda r: len(r["worker_ids"]["wood"]) - len(r["worker_ids"]["food"]))
        workers = row["worker_ids"]
        peaks["open_farms"] = dict(turn=row["turn"], game_s=row["game_s"], food=len(workers["food"]),
                                   wood=len(workers["wood"]), open=len(row["open_farms"]))
    peak = max(rows, key=lambda r: r["person_s"]["idle"])
    if peak["person_s"]["idle"]:
        peaks["idle"] = dict(turn=peak["turn"], game_s=peak["game_s"], person_s=peak["person_s"]["idle"])
    peaks["retries"] = [row["turn"] for row in rows if row["retries"]]
    peaks["model_errors"] = [row["turn"] for row in rows if row["model_errors"]]
    peaks["unconfirmed"] = [row["turn"] for row in rows if row["unconfirmed"]]
    return peaks


def analyze_run(directory):
    samples, events, commands = trial_records(directory)
    times = [sample.game_s for sample in samples]
    if not times or times != sorted(times):
        raise ValueError(f"{directory.name} requires nonempty telemetry in game-time order")
    result = directory / "result.json"
    recorded = json.loads(result.read_text(encoding="utf-8")) if result.exists() else {}
    evidence = recorded.get("evidence") or {}
    tasks = (evidence.get("task_progress") or {}).get("tasks", {})
    goal = tasks.get("villagers", {}).get("target")
    reached = next((s.game_s for s in samples if goal and len(s.records("worker")) >= goal), None)
    rows = decision_rows(events, times)
    work = count_work(samples, rows)
    ledger = resource_ledger(samples[-1], samples, commands, window_game_s=times[-1] - times[0],
                             include_order_evidence=True, include_income_evidence=True)
    attach_food(rows, ledger, times, samples)
    summary = dict(run=directory.name, scene=recorded.get("scene"), status=recorded.get("status"),
                   start_s=times[0], last_s=times[-1], settlement_s=evidence.get("settlement_game_s"),
                   feudal_order_s=evidence.get("feudal_order_accepted_game_s"),
                   medal=evidence.get("medal_awarded"), villager_goal=goal, villagers_reached_s=reached,
                   workforce=work, food=ledger["resources"]["food"], final_wood=samples[-1].wood,
                   model_usage=summarize_model_usage(events), highlights=highlights(rows))
    return summary, rows
