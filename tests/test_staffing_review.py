import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.observation.staffing_review import StaffingReview
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import (
    describe_feudal_turn, observe_turn, prepare_feudal_prompt,
)
from xs_fixtures import entity, sample


def allocation(*, food_workers=(), targets=(), idle=(), pending=0):
    return dict(
        resources={"food": dict(worker_ids=list(food_workers), workers=len(food_workers),
                                current_targets=list(targets))},
        resource_report={"food": {"sites": []}},
        staffing=dict(idle_ids=list(idle), stalled_ids=[], pending_births_at_least=pending,
                      centers_with_unknown_pending_births=[]),
    )


class StaffingReviewTests(unittest.TestCase):
    def test_lost_source_enters_same_prompt_and_journal_once(self):
        center = entity(99, "town_center")
        berries = entity(21, "berries", food=20)
        gatherer = entity(11, action=609, target=21)
        stopped = dict(gatherer, target=-1)
        active = sample(10, center, gatherer, berries)
        first_lost = sample(13, center, stopped)
        lost = sample(18, center, stopped)
        tracker = StaffingReview()
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"

            def prompt(snapshot, turn, samples):
                view = observe_turn(snapshot, Image.new("RGB", (800, 600)), samples, (), (),
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, samples, (), (), {}, None, post_feudal=False)
                return prepare_feudal_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    search_intent=None, pending_site_review=None, food_plan=None, last_model_choice=None,
                    post_feudal=False, log=log, turn=turn, samples=samples, staffing_review=tracker)[0]

            self.assertNotIn("本轮分工复核", prompt(active, 1, [active]))
            review_prompt = prompt(lost, 2, [active, first_lost, lost])
            self.assertEqual(review_prompt.count("本轮分工复核"), 1)
            self.assertIn('"previous_source": 21', review_prompt)
            self.assertIn('"observed_source_remaining": null', review_prompt)
            self.assertNotIn("本轮分工复核", prompt(replace(lost, game_s=24), 3, [lost]))
            events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[1]["staffing_review"]["lost_jobs"][0]["actors"], [11])
        self.assertNotIn("staffing_review", events[2])

    def test_camera_loss_and_a_quick_target_switch_do_not_trigger_review(self):
        worker = entity(11, action=609, target=21)
        berries = entity(21, "berries", food=20)
        active = sample(10, worker, berries)
        outside_view = sample(15, worker)
        delivering = sample(20, dict(worker, target=-1, food=5))
        switched = sample(24, dict(worker, target=22), dict(berries, id=22))
        tracker = StaffingReview()
        self.assertFalse(tracker.observe(active, allocation(food_workers=[11]), {}, (), turn=1))
        self.assertFalse(tracker.observe(outside_view, allocation(food_workers=[11]), {}, (), turn=2))
        self.assertFalse(tracker.observe(delivering, allocation(food_workers=[11]), {}, (), turn=3))
        self.assertFalse(tracker.observe(switched, allocation(food_workers=[11]), {}, (), turn=4))

        tracker = StaffingReview()
        between_farms = sample(16, dict(worker, target=-1))
        tracker.observe(active, allocation(food_workers=[11]), {}, (), turn=1)
        self.assertFalse(tracker.observe(between_farms, allocation(), {}, (), turn=2, samples=[outside_view]))
        self.assertFalse(tracker.observe(switched, allocation(food_workers=[11]), {}, (), turn=3))

    def test_failed_staffing_notices_are_emitted_for_changed_blockers_only(self):
        tracker = StaffingReview()
        current = sample(10, entity(11), entity(12))
        tracker.observe(current, allocation(), {}, (), turn=101)
        failure = dict(turn=101, action="gather", actors=[11, 12], resource="farm", receipt_status="not_applicable",
                       reason_code="farm_worker_count", feedback="一块田一次只接一人")
        output = tracker.observe(replace(current, game_s=12), allocation(), {}, [failure], turn=102)
        self.assertEqual(output["blocked_staffing"][0]["actors"], [11, 12])
        same_failure = dict(failure, turn=102, actors=[11])
        self.assertFalse(tracker.observe(replace(current, game_s=14), allocation(), {}, [same_failure], turn=103))
        new_failure = dict(same_failure, turn=103, reason_code="farm_occupied", feedback="这块田已有人")
        output = tracker.observe(replace(current, game_s=16), allocation(), {}, [new_failure], turn=104)
        self.assertEqual(output["blocked_staffing"][0]["feedback"], "这块田已有人")
        self.assertFalse(tracker.observe(replace(current, game_s=18), allocation(), {}, [new_failure], turn=105))

    def test_training_review_requires_an_observed_birth_and_still_unfilled_job(self):
        tracker = StaffingReview()
        before = replace(sample(10, entity(11)), created=1)
        after = replace(sample(20, entity(11), entity(12)), created=2)
        production = {"recent_training_intents": [dict(
            game_s=8, reason="补采食人手", player_births_since_receipt=0)]}
        tracker.observe(before, allocation(pending=2), production, (), turn=1)
        self.assertFalse(tracker.observe(replace(before, game_s=15), allocation(pending=3), production, (), turn=2))
        self.assertFalse(tracker.observe(after, allocation(idle=[12], pending=2), production, (), turn=3))
        review = tracker.observe(replace(after, game_s=30), allocation(idle=[12], pending=3), production, (), turn=4)
        self.assertEqual(review["training_wait"]["waiting_newcomers"], [12])
        self.assertEqual(review["training_wait"]["pending_births_at_least"], 3)
        self.assertEqual(review["training_wait"]["recent_training_reason"]["reason"], "补采食人手")
        self.assertFalse(tracker.observe(replace(after, game_s=40), allocation(idle=[12], pending=4),
                                         production, (), turn=5))
        self.assertFalse(tracker.observe(replace(after, game_s=50), allocation(food_workers=[12], pending=4),
                                         production, (), turn=6))
