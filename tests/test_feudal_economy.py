from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.trials.feudal_economy import evaluate_economy
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from xs_fixtures import entity, sample


class FeudalEconomyTests(unittest.TestCase):
    def test_run_uses_game_time_and_does_not_score_later_observations(self):
        farm = dict(entity(30, "farm"), build_points=15, required_points=15)
        worker = entity(21, target=30, food=10, action=613)
        new = entity(23, target=30, action=613)
        start = replace(sample(100, farm, worker, food=20), age=1)
        delivery = replace(sample(101, farm, dict(worker, food=0), food=30), age=1)
        midpoint = replace(sample(104, farm, worker, new, food=30), age=1)
        stop = replace(sample(106, farm, worker, new, food=30), age=1)
        later = replace(sample(107, farm, worker, new, entity(24), food=80), age=1)
        order = dict(action="gather", game_s=104)
        after = dict(action="gather", game_s=107)
        report = evaluate_economy([start, delivery, midpoint, stop, later], [order, after], 100, 6)
        self.assertEqual(report["run_status"], "completed")
        self.assertEqual(report["goal_status"], "unverified")
        self.assertNotIn("verified", report)
        self.assertEqual(report["end_game_s"], 106)
        self.assertEqual(report["final_stocks"]["food"], 30)
        self.assertEqual(report["checkpoints"][0]["ledger"]["resources"]["food"]["observed_income"], 10)
        self.assertEqual(report["new_worker_ids"], [23])
        self.assertEqual(report["accepted_actions"], {"gather": 1})
        self.assertEqual(evaluate_economy([start, delivery], [], 100, 6)["run_status"], "incomplete")

    def test_continuation_exposes_economy_goal_without_a_new_upgrade(self):
        settled = replace(sample(100), age=1, feudal_state=3)
        prompt = feudal_prompt(settled, [], {"sequence": 5}, [], None, post_feudal=True)
        self.assertIn("继续发展基地", prompt)
        self.assertIn('"action":"build"', prompt)
        self.assertNotIn('"action":"research_feudal"', prompt)
        self.assertNotIn("唯一目标：升到封建时代", prompt)
