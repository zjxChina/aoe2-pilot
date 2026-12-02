import json
import unittest
from dataclasses import replace

from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.trials.castle_goal import castle_research_blocker, evaluate_castle
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from xs_fixtures import entity, sample


class CastleGoalTests(unittest.TestCase):
    def setUp(self):
        self.center = entity(42, "town_center")
        self.ready = replace(sample(100, self.center, food=810), age=1, castle_state=1,
                             castle_food_cost=800, castle_gold_cost=200, castle_research_seconds=160,
                             minerals={"gold": 205})

    def test_dispatch_checks_live_costs_and_readiness(self):
        decision = parse_decision({"action": "research_castle", "target": "T42"}, self.ready.entities,
                                  map_actions=True, feudal=True, castle=True)
        self.assertEqual(command_from(decision, self.ready, self.ready), 10)
        for overrides, code in [
            ({"age": 0}, "research_wrong_age"), ({"castle_state": 0}, "research_not_ready"),
            ({"castle_state": 4}, "research_already_queued"), ({"castle_state": 2}, "research_in_progress"),
            ({"castle_food_cost": 820}, "insufficient_food"),
            ({"castle_gold_cost": 210}, "insufficient_gold"), ({"minerals": {}}, "research_cost_unknown"),
        ]:
            with self.subTest(code=code):
                self.assertEqual(castle_research_blocker(replace(self.ready, **overrides)).reason_code, code)

    def test_castle_feedback_distinguishes_barracks_and_unfinished_prerequisites(self):
        barracks = dict(entity(5, "barracks"), build_points=50, required_points=50)
        smith = dict(entity(6, "blacksmith"), build_points=50, required_points=50)
        market = dict(entity(7, "market"), build_points=10, required_points=50, hit_points=10, max_hit_points=500)
        current = replace(self.ready, castle_state=0,
                          entities={**self.ready.entities, 5: barracks, 6: smith, 7: market},
                          buildable_castle_buildings={"market": True, "archery_range": False})
        status = castle_research_blocker(current).details["castle_buildings"]
        self.assertEqual(status, dict(completed=["blacksmith"], under_construction=["market"],
                                      completed_barracks=True, currently_buildable=["market"]))
        placement = dict(building="market", last_sent_game_s=97, state="foundation_seen", structure_id=7)
        older = dict(building="house", last_sent_game_s=99, state="completed")
        attempt = dict(action="build", building="market", game_s=98, delivery="not_sent", reason_code="placement_pending")
        prompt = feudal_prompt(current, [], {}, [], None, castle_trial=True,
                               placements=[placement, older], action_summary=[attempt])
        self.assertNotIn("按常规城堡前置，已完工类别", prompt)
        self.assertNotIn("在建且完工后可计入城堡前置的类别", prompt)
        self.assertEqual(prompt.count('"distinct_types_remaining"'), 1)
        self.assertEqual(prompt.count('"currently_buildable"'), 1)
        economy = json.loads(next(line.split("：", 1)[1] for line in prompt.splitlines()
                                  if line.startswith("当前调配表：")))
        progress = economy["research_conditions"]["building_progress"]
        self.assertEqual(progress["completed_types"], ["blacksmith"])
        self.assertEqual(progress["under_construction_types"], ["market"])
        self.assertEqual(progress["distinct_types_remaining"], 1)
        self.assertEqual(progress["currently_buildable"], ["market"])
        self.assertEqual(economy["owned_buildings"]["completed"]["barracks"], 1)
        self.assertEqual(progress["latest_placement"], placement)
        self.assertEqual(progress["latest_attempt"]["reason_code"], "placement_pending")

    def test_building_inventory_uses_current_owned_structures_not_recent_placements(self):
        market = dict(entity(7, "market", position=(100, 120, 0)),
                      build_points=60, required_points=60, hit_points=100, max_hit_points=500)
        smith = dict(entity(8, "blacksmith"), build_points=10, required_points=40,
                     hit_points=10, max_hit_points=500)
        current = replace(self.ready, entities={**self.ready.entities, 7: market, 8: smith})
        placements = [{"building": "market", "structure_id": 9, "state": "completed"}]
        for snapshot, market_count in ((current, 1), (replace(current, entities={8: smith}), 0)):
            with self.subTest(market_count=market_count):
                prompt = feudal_prompt(snapshot, [], {}, [], None, placements=placements, castle_trial=True)
                economy = json.loads(next(line.split("：", 1)[1] for line in prompt.splitlines()
                                          if line.startswith("当前调配表：")))
                buildings = economy["owned_buildings"]
                self.assertEqual(buildings["completed"]["market"], market_count)
                self.assertEqual(buildings["under_construction"], {"blacksmith": 1})
                self.assertEqual(buildings["sites"].get("market", []),
                                 [{"tag": "K7", "tile": [100, 120], "state": "completed"}] if market_count else [])
                self.assertIn("买卖资源和贸易车目前没有可用动作", prompt)

    def test_locked_farm_context_uses_actual_mill_and_latest_placement(self):
        blocked = dict(building="mill", point=[32, 80], last_sent_game_s=90, state="no_foundation_seen")
        current = replace(self.ready, farm_available=False)
        prompt = feudal_prompt(current, [], {}, [], None, castle_trial=True, placements=[blocked])
        self.assertIn("本轮未见完工磨坊", prompt)
        self.assertIn("磨坊落点 [32, 80] 尚未出现地基", prompt)
        mill = dict(entity(51, "mill"), build_points=20, required_points=40, hit_points=20, max_hit_points=300)
        current = replace(current, entities={**current.entities, 51: mill})
        prompt = feudal_prompt(current, [], {}, [], None, castle_trial=True, placements=[blocked])
        self.assertIn("已见磨坊在建", prompt)
        self.assertNotIn("磨坊落点 [32, 80] 尚未出现地基", prompt)

    def test_acceptance_and_progress_are_distinct_from_age_transition(self):
        order = dict(action="research_castle", target=42, sequence=2, game_s=101)
        receipt = dict(sequence=2, verb=10, code=9, target=42, game_s=101,
                       food_before=810, gold_before=205)
        researching = replace(self.ready, game_s=101, castle_state=2, receipt=receipt)
        castle = replace(researching, game_s=261, age=2, castle_state=3)
        self.assertFalse(evaluate_castle([self.ready, researching], [order])["verified"])
        self.assertFalse(evaluate_castle([self.ready, castle], [dict(order, sequence=3)])["verified"])
        result = evaluate_castle([self.ready, researching, castle], [order])
        self.assertTrue(result["verified"])
        self.assertEqual(result["last_feudal_observed_s"], 101)
        self.assertEqual(result["first_castle_observed_s"], 261)
