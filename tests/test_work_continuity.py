"""Exercise work continuity without a game, a model, or XS input."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from, dispatch_command
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import observed_action_feedback, recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.farm_work import farm_assignments
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import pending_item_view, update_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import observe_turn
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import accepted_reassignment, reassignment_review

from xs_fixtures import entity, sample


def farm(ident):
    return dict(entity(ident, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)


class WorkContinuityTests(unittest.TestCase):
    def test_turn_observation_shows_current_jobs_and_conservative_returning_source(self):
        field = farm(30)
        center = entity(40, "town_center")
        stock = entity(60, "livestock", food=32)
        farmer = dict(entity(1, target=30, action=609, food=6), secondary_target=40)
        hunter = dict(entity(2, target=40, action=613, food=9), secondary_target=60)
        prior = sample(100, farmer, stock, center)
        current = sample(101, farmer, hunter, field, center)
        view = observe_turn(current, Image.new("RGB", (800, 600)), [prior], {1, 2}, (),
                            feudal_trial=True, map_actions=True)
        jobs = {row["id"]: row["current_job"] for row in view.descriptions if row["kind"] == "worker"}
        self.assertEqual(jobs[1], dict(kind="farm", target="P30", phase="assigned", carrying={"food": 6}))
        self.assertEqual(jobs[2], dict(kind="livestock", target="F60", phase="returning_to_dropoff",
                                       carrying={"food": 9}))

    def test_accepted_order_still_waits_for_departure_and_exposes_open_farms(self):
        deer = dict(entity(50, "hunt", food=140), predator=False, life_state="alive")
        first, second = farm(30), farm(31)
        farmer1 = entity(1, target=30, action=609, food=6)
        farmer2 = entity(2, target=31, action=609, food=10)
        before = sample(100, deer, first, second, farmer1, farmer2)
        decision = dict(action="gather", resource="hunt", target=50, actors=[1, 2], reassign=True)
        self.assertEqual(command_from(decision, before, before), 5)
        review = reassignment_review(decision, before, before, [before])
        self.assertEqual(review["farms_vacated_if_applied"], [30, 31])
        self.assertEqual(review["expected_vacancy_delta"], 2)
        order = dict(decision, sequence=1, turn=8, game_s=101, work_reassignment=review)
        receipt = dict(turn=8, sequence=1, game_s=101, action="gather", receipt_status="accepted",
                       delivery="sent", effect="awaiting_gather_observation", details={"work_reassignment": review})
        self.assertNotIn("current_farm_states", recent_action_summary([order], [receipt])[0]["work_reassignment"])

        later = sample(102, deer, first, second, dict(farmer1, target=50), dict(farmer2, target=50))
        view = SimpleNamespace(snapshot=later, farm_states=farm_assignments(later))
        feedback = observed_action_feedback(view, None, [order], [receipt])
        row = recent_action_summary([order], feedback)[0]
        self.assertEqual(row["work_reassignment"]["current_farm_states"], {30: "open", 31: "open"})
        self.assertEqual(row["observed"]["workers_matching_target"], [1, 2])

    def test_replacing_one_farmer_with_another_does_not_reduce_vacancies(self):
        deer = entity(50, "hunt", food=140)
        first, second = farm(30), farm(31)
        farmer1 = entity(1, target=30, action=609)
        farmer2 = entity(2, target=31, action=609)
        before = sample(100, deer, first, second, farmer1, farmer2)
        departure = dict(action="gather", target=50, actors=[1], resource="hunt", reassign=True)
        vacancy = reassignment_review(departure, before, before, [before])
        later = sample(102, deer, first, second, dict(farmer1, target=50), farmer2)
        replacement = dict(action="gather", target=30, actors=[2], resource="farm", reassign=True)
        move = reassignment_review(replacement, later, later, [before, later])
        self.assertEqual(move["farms_vacated_if_applied"], [31])
        self.assertEqual(move["farms_filled_if_applied"], [30])
        self.assertEqual(move["expected_vacancy_delta"], 0)
        first_receipt = dict(turn=9, work_reassignment=vacancy)
        self.assertEqual(accepted_reassignment(move, [first_receipt], 9)["batch_accepted_expected_vacancy_delta"], 1)
        self.assertEqual(accepted_reassignment(move, [first_receipt], 10)["batch_accepted_expected_vacancy_delta"], 0)

    def test_reassignment_compares_last_seen_carcass_and_fresh_live_target(self):
        previous = dict(entity(50, "hunt", food=73), predator=True, life_state="dead")
        future = dict(entity(51, "hunt", food=400), predator=True, life_state="alive")
        hunter = entity(11, target=50, action=609, food=8)
        observed = sample(100, previous, future, hunter)
        focused = replace(sample(102, future, hunter), view_scope="focused")
        order = dict(action="gather", resource="hunt", target=51, actors=[11], reassign=True)
        review = reassignment_review(order, focused, observed, [observed])
        old, = review["previous_jobs"]
        self.assertEqual((old["target"], old["carrying"]), ("D50", {"food": 8}))
        self.assertNotIn("remaining", old)
        self.assertEqual(old["last_seen_source"]["remaining"], 73)
        self.assertEqual(old["last_seen_source"]["game_s"], 100)
        self.assertEqual(review["destination"], dict(
            kind="hunt", target="D51", remaining=400, life_state="alive", can_retaliate=True))

    def test_dispatch_only_reports_vacancy_after_acceptance(self):
        decision = dict(action="gather", target=50, actors=[1], resource="hunt", reassign=True)
        predicted = {"expected_vacancy_delta": 1, "farms_vacated_if_applied": [30]}
        before = sample(100)
        view = SimpleNamespace(snapshot=before, image=Mock(), annotated=Mock())
        for receipt_code in (1, 3):
            with self.subTest(receipt_code=receipt_code), TemporaryDirectory() as directory:
                out = Path(directory)
                collector = Mock(token=42)
                collector.wait.return_value = replace(before, game_s=101, receipt=dict(code=receipt_code, game_s=101))
                feedback, commands = Mock(), []
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish"):
                    dispatch_command(out, out, collector, 1, 5, dict(decision), view, turn=9, log=out / "actions.jsonl",
                                     commands=commands, action_failures=[], feudal_trial=True, feedback=feedback,
                                     work_reassignment=predicted)
                details = feedback.call_args.kwargs["details"]
                if receipt_code == 1:
                    self.assertEqual(details["work_reassignment"]["batch_accepted_expected_vacancy_delta"], 1)
                    self.assertEqual(commands[0]["work_reassignment"], details["work_reassignment"])
                else:
                    self.assertIsNone(details)
                    self.assertEqual(commands, [])

    def test_delivery_wait_requires_the_named_worker_and_preserves_the_model_item(self):
        center = entity(40, "town_center")
        farmer = entity(1, target=40, action=609, food=8)
        peer = entity(2, target=40, action=609, food=5)
        present = sample(100, center, farmer, peer, food=30)
        plan = dict(status="active", purpose="改派一名村民", next_step="交粮后重新决定",
                    after_delivery=dict(actors=[1], resource="food"))
        saved, _ = update_pending_items({"pending_items": [plan]}, {}, (), 8, worker_ids={1, 2}, game_s=100)
        item = next(iter(saved.values()))
        other_delivers = sample(101, center, farmer, dict(peer, food=0), food=35)
        own_delivers = sample(102, center, dict(farmer, food=0), dict(peer, food=0), food=43)
        waiting = pending_item_view(item, (), snapshot=other_delivers, samples=[present])
        self.assertEqual(waiting["after_delivery_review"]["unconfirmed_actors"], [1])
        ready = pending_item_view(item, (), snapshot=own_delivers, samples=[present, other_delivers])
        self.assertEqual(ready["after_delivery_review"]["delivery_game_s"], {1: 102})
        self.assertEqual(item["status"], "active")
