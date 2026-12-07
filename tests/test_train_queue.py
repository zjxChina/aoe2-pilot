import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aoe2_pilot.adapters.aoe2.xs.actions.train_queue import cancel_villager, cancellation_target
from aoe2_pilot.adapters.aoe2.xs.observation.production import (
    population_room_after_pending_births, production_summary, town_center_production,
)
from aoe2_pilot.adapters.windows.input_types import ClickReceipt
from xs_fixtures import entity, sample


class VillagerQueueTests(unittest.TestCase):
    def setUp(self):
        self.before = sample(10, entity(42, "town_center"), food=100)
        self.after = replace(self.before, game_s=11, food=150)

    @patch("aoe2_pilot.adapters.aoe2.xs.actions.train_queue.villager_queue_point", return_value=(16, 64))
    def test_cancel_offer_requires_one_center_and_one_pending_order(self, _match):
        center = dict(id=42, accepted_pending_birth_at_least=1)
        self.assertEqual(cancellation_target(None, {"centers": [center]}), 42)
        self.assertIsNone(cancellation_target(None, {"centers": [center, dict(center, id=43)]}))
        self.assertIsNone(cancellation_target(None, {"centers": [dict(center, accepted_pending_birth_at_least=2)]}))

    def test_cancelling_counts_once_without_being_reported_as_a_birth(self):
        training = dict(action="train", code=2, target=42, game_s=9)
        cancellation = dict(action="cancel_villager", target=42, game_s=11)
        older = replace(self.before, game_s=8)
        result = town_center_production(self.after, [older, self.before, self.after], [training, cancellation])
        self.assertEqual(result["centers"][0]["accepted_pending_birth_at_least"], 0)
        self.assertEqual(self.after.created, self.before.created)

    def test_pending_births_use_observed_capacity_while_housing_is_in_progress(self):
        house = dict(entity(70, "house"), build_points=10, required_points=25)
        building = replace(self.after, game_s=14, population=19, cap=20,
                           entities={**self.after.entities, 70: house})
        orders = [dict(action="train", target=42, code=2, game_s=second) for second in (11, 12, 13)]
        summary = town_center_production(building, [self.before], orders)
        self.assertEqual(summary["population_room"], 1)
        self.assertEqual(summary["accepted_pending_birth_at_least"], 3)
        self.assertEqual(summary["pending_birth_room_shortfall_at_least"], 2)
        self.assertEqual(summary["houses_under_construction"], [
            dict(tag="H70", build_points=10, required_points=25),
        ])
        unknown = town_center_production(building, [], orders)
        self.assertIsNone(unknown["pending_birth_room_shortfall_at_least"])
        self.assertIsNone(population_room_after_pending_births(unknown))

        finished = replace(building, game_s=15, entities={**building.entities, 70: dict(house, build_points=25)})
        summary = town_center_production(finished, [self.before], orders)
        self.assertEqual(summary["houses_under_construction"], [])
        self.assertEqual(summary["population_room"], 1)
        self.assertEqual(summary["pending_birth_room_shortfall_at_least"], 2)

        updated = town_center_production(replace(finished, cap=25), [self.before], orders)
        self.assertEqual(updated["population_room"], 6)
        self.assertEqual(updated["pending_birth_room_shortfall_at_least"], 0)
        self.assertEqual(population_room_after_pending_births(updated), 3)
        partial = dict(updated, centers_with_unknown_pending=[43])
        self.assertIsNone(population_room_after_pending_births(partial))

    def test_production_summary_pairs_capacity_pressure_with_housing_evidence(self):
        opening = replace(self.before, population=4, cap=5, wood=80, building_wood_costs={"house": 22})
        waiting = replace(opening, game_s=11)
        order = dict(action="train", target=42, code=2, game_s=11)
        production = town_center_production(waiting, [opening], [order])
        summary = production_summary(production)
        self.assertIn("已排村民出生后会用完当前空位。", summary)
        self.assertIn("住房施工 0 座。现有 80 木材，建一座房需 22 木材。", summary)

        full = replace(waiting, game_s=12, population=5, created=opening.created + 1)
        production = town_center_production(full, [opening, waiting], [order])
        pending_house = production_summary(dict(production, houses_pending_foundation=1))
        self.assertIn("继续训练需要空位。", pending_house)
        self.assertIn("1 座住房已下令，地基待确认", pending_house)
        self.assertNotIn("房需", pending_house)

        house = dict(entity(70, "house"), build_points=10, required_points=25)
        building = replace(full, entities={**full.entities, 70: house})
        production = town_center_production(building, [opening, waiting], [order])
        self.assertIn("H70 施工 10/25", production_summary(production))

        opened = replace(full, cap=10)
        production = town_center_production(opened, [opening, waiting], [order])
        summary = production_summary(production)
        self.assertIn("当前空位 5", summary)
        self.assertNotIn("住房", summary)

    @patch("aoe2_pilot.adapters.aoe2.xs.actions.train_queue.same_window", return_value=True)
    @patch("aoe2_pilot.adapters.aoe2.xs.actions.train_queue.villager_queue_point", side_effect=[(16, 64), None])
    @patch("aoe2_pilot.adapters.aoe2.xs.actions.train_queue.guarded_input")
    def test_verification_checks_refund_queue_and_births(self, guard, _match, _window):
        collector = Mock()
        collector.samples.return_value = [self.before]
        collector.wait.return_value = self.after
        captured = SimpleNamespace(window=SimpleNamespace(handle=1))
        recapture = Mock(return_value=(None, None, None, None, None, captured))

        def send(**kwargs):
            self.assertEqual(kwargs["action"], "ctrl_left_click")
            self.assertEqual(kwargs["resolve_point"](captured, None), (16, 64))
            return ClickReceipt("sent"), captured

        guard.side_effect = send
        result = cancel_villager(collector, 42, self.before, captured,
                                 clock=SimpleNamespace(monotonic=lambda: 1), deadline=10,
                                 recapture=recapture, clicker=Mock())
        self.assertEqual(result, {"status": "confirmed", "reason": "queue_item_removed", "game_s": 11})

    @patch("aoe2_pilot.adapters.aoe2.xs.actions.train_queue.guarded_input")
    def test_uncertain_input_is_not_retried(self, guard):
        collector = Mock()
        guard.return_value = (ClickReceipt("uncertain", code="partial_input"), None)
        result = cancel_villager(collector, 42, self.before, None,
                                 clock=SimpleNamespace(monotonic=lambda: 1), deadline=10,
                                 recapture=Mock(), clicker=Mock())
        self.assertEqual(result["status"], "sent_unconfirmed")
        guard.assert_called_once()
        collector.wait.assert_not_called()
