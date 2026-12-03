from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.runtime.observe_wait import (
    matched_wait_event, read_wait_conditions, wait_for_observation,
)
from xs_fixtures import entity, sample


class ObserveWaitTests(TestCase):
    def setUp(self):
        self.mill = dict(entity(20, "mill"), build_points=19, required_points=35)
        self.observed = replace(sample(46, self.mill, entity(5, food=10), food=0), feudal_state=1)
        self.conditions = read_wait_conditions([
            dict(event="resource_income", resource="food"),
            dict(event="building_finished", target="M20"),
        ], self.observed)

    def test_reads_income_during_the_model_call_even_if_a_later_sample_spent_it(self):
        deposited = sample(47, self.mill, entity(5, food=0), food=10)
        spent = sample(48, self.mill, entity(5, food=0), food=0)
        collector = Mock()
        collector.samples.return_value = [self.observed, deposited, spent]

        def wait(predicate, timeout):
            self.assertTrue(predicate(spent))
            return spent

        collector.wait.side_effect = wait
        self.assertEqual(wait_for_observation(collector, self.observed, self.conditions, 3), dict(
            status="observed", matched=dict(event="resource_income", resource="food", game_s=47, amount=10)))

    def test_waits_until_either_condition_matches(self):
        unchanged = replace(self.observed, game_s=47, food=10)
        finished = replace(sample(48, dict(self.mill, build_points=35), entity(5, food=10)), food=10)
        collector = Mock()
        history = [self.observed]
        collector.samples.side_effect = lambda: list(history)

        def wait(predicate, timeout):
            history.append(unchanged)
            self.assertFalse(predicate(unchanged))
            self.assertFalse(predicate(unchanged))
            history.append(finished)
            self.assertTrue(predicate(finished))
            return finished

        collector.wait.side_effect = wait
        self.assertEqual(wait_for_observation(collector, self.observed, self.conditions, 3), dict(
            status="observed", matched=dict(event="building_finished", target=20, game_s=48)))

    def test_validates_target_and_reports_research_transition_or_timeout(self):
        with self.assertRaisesRegex(ActionCheckError, "地|建筑") as error:
            read_wait_conditions([dict(event="building_finished", target="M29")], self.observed)
        self.assertEqual(error.exception.reason_code, "invalid_wait_condition")
        conditions = read_wait_conditions([dict(event="research_state_changed", target="feudal")], self.observed)
        researching = replace(self.observed, game_s=47, feudal_state=2)
        self.assertEqual(matched_wait_event(conditions, self.observed, researching), dict(
            event="research_state_changed", target="feudal", game_s=47, previous=1, current=2))
        collector = Mock()
        collector.wait.side_effect = TimeoutError
        self.assertEqual(wait_for_observation(collector, self.observed, conditions, 1), dict(status="timeout"))
        self.assertEqual(collector.wait.call_args.kwargs["timeout"], 1)
