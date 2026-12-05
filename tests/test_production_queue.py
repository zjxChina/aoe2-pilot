from dataclasses import replace
from unittest import TestCase

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.production_orders import production_order, production_request
from aoe2_pilot.adapters.aoe2.xs.observation.observed_event import event_evidence
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.observation.production_queue import production_queues
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import batch_dependencies
from aoe2_pilot.adapters.aoe2.xs.runtime.observe_wait import read_wait_conditions
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import action_options, actions_for_tasks, matched_tasks
from xs_fixtures import entity, sample


class ProductionQueueTests(TestCase):
    def test_shared_command_keeps_the_item_and_the_task_match(self):
        center = entity(10, "town_center")
        mill = dict(entity(21, "mill"), build_points=15, required_points=15)
        sample_view = sample(20, center, mill)
        allowed = actions_for_tasks(EARLY_ECONOMY, ("villagers", "feudal"))
        for operation, item, building, action, task in (
            ("train", "villager", "T10", "train", "villagers"),
            ("research", "feudal", "T10", "research_feudal", "feudal"),
            ("cancel", "villager", "T10", "cancel_villager", "feudal"),
            ("research", "horse_collar", "M21", "research", None),
        ):
            with self.subTest(operation=operation, item=item):
                request = dict(action="production", operation=operation, item=item, target=building)
                decision = parse_decision(production_request(request), sample_view.entities, feudal=True, map_actions=True)
                self.assertEqual(decision["action"], action)
                self.assertEqual(production_order(decision), dict(operation=operation, item=item, target=int(building[1:])))
                if task is not None:
                    self.assertIn(task, matched_tasks(allowed, decision))
        self.assertIn(dict(action="production", operation="research", item="feudal", tasks=["feudal"]),
                      action_options(allowed))
        with self.assertRaises(ActionCheckError):
            production_request(dict(action="production", operation="cancel", item="feudal", target="T10"))
        with self.assertRaisesRegex(ValueError, "单独提交"):
            batch_dependencies(dict(action="production", operation="cancel", item="villager", target="T10"), 1, 1)

    def test_queue_view_preserves_uncertainty_and_actual_research_state(self):
        center = entity(10, "town_center")
        second = entity(11, "town_center", position=(18, 20, 0))
        barracks = dict(entity(21, "barracks"), build_points=35, required_points=35)
        snapshot = replace(sample(20, center, second, barracks), feudal_state=4, military_options={
            "militia": dict(available=True), "spearman": dict(available=False),
        })
        commands = [dict(action="train", target=10, game_s=16, code=2),
                    dict(action="research_feudal", target=10, game_s=18, code=9)]
        production = town_center_production(snapshot, (), commands)
        production["cancel_villager_target"] = 10
        rows = {row["target"]: row for row in production_queues(snapshot, production, {}, commands, age_items=("feudal",))}
        self.assertIsNone(rows["T10"]["villagers_pending_at_least"])
        self.assertEqual(rows["T10"]["research"], {"feudal": "queued"})
        self.assertEqual(rows["T10"]["cancel"], ["villager"])
        self.assertEqual(rows["T11"]["research"], {})
        self.assertNotIn("cancel", rows["T11"])
        self.assertEqual(rows["A21"]["train"], ["militia"])

    def test_wait_requires_a_new_villager_and_limits_building_attribution(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        old = entity(11, position=(19, 18, 0))
        before = sample(20, center, old, food=100)
        newcomer = entity(12, position=(19, 20, 0))
        after = replace(before, game_s=21, created=before.created + 1, entities={**before.entities, 12: newcomer})
        condition, = read_wait_conditions([dict(event="unit_born", unit="villager", target="T10")], before)
        self.assertIsNone(event_evidence(condition, [before, replace(before, game_s=21, food=50)]))
        self.assertEqual(event_evidence(condition, [before, after])["births"], [dict(id=12, producer=10)])
        other = entity(13, "town_center", position=(18, 21, 0))
        ambiguous = replace(after, entities={**after.entities, 13: other})
        self.assertIsNone(event_evidence(condition, [before, ambiguous]))
        unscoped, = read_wait_conditions([dict(event="unit_born", unit="villager")], before)
        self.assertEqual(event_evidence(unscoped, [before, ambiguous])["births"], [dict(id=12, producer=None)])
