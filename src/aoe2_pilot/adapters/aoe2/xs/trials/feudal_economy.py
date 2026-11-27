"""Measure continued play in game time and retain the economic evidence."""

from collections import Counter

from .placement_feedback import recent_placements
from ..observation.resource_ledger import resource_ledger, stocks
from ..observation.workforce import workforce_context


def evaluate_economy(samples, commands, start, duration):
    deadline = start + duration
    end = next((sample for sample in samples if sample.game_s >= deadline), samples[-1])
    history = [sample for sample in samples if start <= sample.game_s <= end.game_s]
    orders = [order for order in commands if start <= order["game_s"] <= end.game_s]
    opening = history[0]
    checkpoints = []
    left = opening
    for milestone in (start + duration // 3, start + 2 * duration // 3, end.game_s):
        checkpoint = next((sample for sample in history if sample.game_s >= milestone), None)
        if checkpoint is None or checkpoint.game_s <= left.game_s:
            continue
        period = [view for view in history if left.game_s <= view.game_s <= checkpoint.game_s]
        ledger = resource_ledger(checkpoint, period, orders)
        checkpoints.append(dict(from_game_s=left.game_s, game_s=checkpoint.game_s, stocks=stocks(checkpoint),
                                workforce=workforce_context(checkpoint, samples), ledger=ledger))
        left = checkpoint
    old_workers = set(opening.records("worker"))
    new_workers = set().union(*(tick.records("worker") for tick in history)) - old_workers
    completed = end.game_s >= deadline and opening.age >= 1 and end.age >= 1
    return dict(run_status="completed" if completed else "incomplete", goal_status="unverified",
                start_game_s=opening.game_s, end_game_s=end.game_s, requested_game_s=duration,
                elapsed_game_s=end.game_s - opening.game_s, observed_until_game_s=samples[-1].game_s,
                initial_stocks=stocks(opening), final_stocks=stocks(end), new_worker_ids=sorted(new_workers),
                accepted_actions=dict(Counter(order["action"] for order in orders)),
                initial_workforce=workforce_context(opening, samples), final_workforce=workforce_context(end, samples),
                checkpoints=checkpoints, builds=recent_placements(end, samples, orders))
