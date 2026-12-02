import json
import time
from dataclasses import replace
from functools import partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import WORK_ACTIONS_GUIDE
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY, evaluate_early_economy, lesson_progress
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import (
    Objective, TaskProfile, action_options, actions_for_tasks, building_progress, matched_tasks, task_progress,
    task_training_progress,
)
from xs_fixtures import entity, sample


class EarlyEconomyTests(TestCase):
    def test_progress_keeps_stockpile_credit_and_counts_only_completed_buildings(self):
        workers = [entity(ident) for ident in range(100, 120)]
        mill = dict(entity(20, "mill"), build_points=35, required_points=35)
        camp = dict(entity(30, "lumber_camp"), build_points=10, required_points=35)
        before = replace(sample(471, *workers, mill, camp, food=499), created=21, age=0, feudal_state=-1)
        after = replace(before, game_s=481, food=9, receipt={"food_before": 500})
        self.assertFalse(lesson_progress(before, [after])["tasks"]["stockpile_food"]["complete"])

        progress = lesson_progress(after, [before, after])
        tasks = progress["tasks"]
        self.assertEqual(tasks["stockpile_food"], {"current": 9, "target": 500, "complete": True,
                                                  "stockpile_resource": "food"})
        self.assertEqual(tasks["villagers"], {"current": 20, "target": 21, "complete": False})
        self.assertEqual(progress["villagers_created_total"], 21)
        self.assertEqual(tasks["lumber_camp"]["in_construction"], 1)
        self.assertFalse(tasks["lumber_camp"]["complete"])
        self.assertTrue(tasks["mill"]["complete"])
        self.assertEqual(tasks["feudal"], {"complete": False, "research_state": "disabled"})
        self.assertEqual((progress["highest_tier_by_time"], progress["remaining_to_current_cutoff_game_s"]),
                         ("silver", 119))

    def test_full_task_evidence_and_game_medal_remain_distinct(self):
        workers = [entity(ident) for ident in range(100, 121)]
        mill = dict(entity(20, "mill"), build_points=35, required_points=35)
        camp = dict(entity(30, "lumber_camp"), build_points=35, required_points=35)
        queued = replace(sample(779, *workers, mill, camp, food=500), age=0, feudal_state=4)
        self.assertFalse(evaluate_early_economy([queued], [])["verified"])
        self.assertEqual(lesson_progress(queued, [])["tasks"]["feudal"]["research_state"], "queued")
        completed = replace(queued, game_s=781, food=0, age=1, feudal_state=3)

        evidence = evaluate_early_economy([queued, completed], [])
        self.assertTrue(evidence["verified"])
        self.assertEqual(evidence["goal_status"], "objectives_observed")
        self.assertIsNone(evidence["medal_awarded"])
        self.assertEqual(evidence["lesson_progress"]["bronze_time_left_game_s"], 0)
        self.assertIsNone(evidence["lesson_progress"]["highest_tier_by_time"])

    def test_accepted_queue_covers_villager_objective_before_any_new_birth(self):
        center = entity(10, "town_center")
        workers = [entity(ident) for ident in range(100, 120)]
        before = replace(sample(612, center, *workers), created=20)
        after = replace(before, game_s=613)
        accepted = dict(action="train", code=2, game_s=613, target=10)
        queue = town_center_production(after, [before, after], [accepted])
        self.assertEqual((queue["villagers_alive"], queue["accepted_pending_birth_at_least"],
                          queue["villagers_with_accepted_orders_at_least"]), (20, 1, 21))
        progress = task_training_progress(EARLY_ECONOMY, queue)["villagers"]
        self.assertEqual(progress, dict(target=21, births_still_needed=1, remaining_after_accepted_orders=0,
                                        covered_by_accepted_orders=True))
        self.assertFalse(task_progress(EARLY_ECONOMY, after, [before])["tasks"]["villagers"]["complete"])
        unknown = town_center_production(after, [], [accepted])
        self.assertIsNone(unknown["accepted_pending_birth_at_least"])
        self.assertFalse(task_training_progress(EARLY_ECONOMY, unknown)["villagers"]["covered_by_accepted_orders"])

    def test_task_matching_uses_current_goals_and_can_configure_a_different_objective(self):
        workers = [entity(ident) for ident in range(100, 121)]
        camp = dict(entity(30, "lumber_camp"), build_points=35, required_points=35)
        mill = dict(entity(20, "mill"), build_points=35, required_points=35)
        frame = replace(sample(730, *workers, camp, mill, food=83), age=0, feudal_state=-1)
        progress = task_progress(EARLY_ECONOMY, frame, [])
        self.assertEqual(progress["remaining_tasks"], ["stockpile_food", "feudal"])
        actions = actions_for_tasks(EARLY_ECONOMY, progress["remaining_tasks"])
        self.assertEqual(matched_tasks(actions, {"action": "build", "building": "farm"}, {}),
                         ["stockpile_food", "feudal"])
        for request in ({"action": "build", "building": "barracks"}, {"action": "train"}):
            with self.assertRaisesRegex(ActionCheckError, "未匹配"):
                matched_tasks(actions, request, {})

        farm = dict(entity(90, "farm"), build_points=10, required_points=15)
        self.assertEqual(matched_tasks(actions, dict(action="continue_build", target="P90"), {90: farm}),
                         ["stockpile_food", "feudal"])
        offered = action_options(actions, [dict(kind="farm", tag="P90"), dict(kind="barracks", tag="A91")])
        construction = [item for item in offered if item["action"] in ("continue_build", "build")]
        self.assertEqual([(item["action"], item.get("target")) for item in construction],
                         [("continue_build", "P90"), ("build", None)])

        profile = TaskProfile("训练营地", objectives=(
            Objective("barracks", "建造兵营", partial(building_progress, kind="barracks"), (("build", "barracks"),)),
        ), resources=("wood",))
        progress = task_progress(profile, frame, [])
        allowed = actions_for_tasks(profile, progress["remaining_tasks"])
        self.assertEqual(matched_tasks(allowed, {"action": "build", "building": "barracks"}, {}), ["barracks"])

    def test_task_runner_sends_fresh_progress_and_blocks_an_unmatched_action(self):
        workers = [entity(ident) for ident in range(11, 14)]
        center = entity(10, "town_center", position=(20, 20, 0))
        first = replace(sample(8, center, *workers, food=200), camera=(20, 20, 0),
                        age=0, feudal_state=0, created=3, farm_available=True)
        second = replace(first, game_s=37, food=210)
        collector = Mock(token=42)

        history = [first]
        views = iter([first, second])

        def request_view(**_):
            observed = next(views)
            history[:] = [first] if observed == first else [first, observed]
            return observed

        collector.samples.side_effect = lambda: list(history)
        collector.request_view.side_effect = request_view
        model = Mock()
        model.ask.side_effect = [dict(action="build", building="barracks", actors=[11], site="view"),
                                 dict(action="observe")]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)

        def capture(*_, **__):
            frame = Image.new("RGB", (800, 600), (12, 34, 56))
            return (SimpleNamespace(frame_id="fixture"), frame, None, None, None, SimpleNamespace(window=window))

        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", side_effect=capture),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver):
            resolver.return_value.resolve.return_value = window
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, feudal=False, task_mode=True, output=output,
                                   profile=output, turns=2, model_seconds=4, map="early-economy")
            result = play(args, collector, model, first, time.monotonic() + 30, initial={11, 12, 13})
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]

        self.assertEqual(result["status"], "turn_budget")
        self.assertEqual(result["trial"], "task")
        self.assertEqual(result["commands"], [])
        self.assertEqual(model.ask.call_count, 2)
        feedback = next(row for row in events if row.get("event") == "action_feedback")
        self.assertEqual((feedback["reason_code"], feedback["delivery"]),
                         ("action_not_matched_to_task", "not_sent"))
        self.assertIn("action_not_matched_to_task", model.ask.call_args_list[1].kwargs["prompt"])
        observations = [row for row in events if row.get("event") == "task_observation"]
        for call, observation, food, clock in zip(model.ask.call_args_list, observations, (200, 210), (8, 37), strict=True):
            request = call.kwargs
            progress = observation["task_progress"]
            self.assertEqual(observation["staffing_review_state"]["previous"]["game_s"], clock)
            comparison = observation["resource_comparison"]["resources"]["food"]
            self.assertEqual((comparison["stockpile_target"], comparison["stockpile_shortfall"]), (500, 500 - food))
            self.assertIn("唯一目标是完成游戏右侧任务栏列出的任务", request["system_prompt"])
            self.assertIn("原版教学建议", request["system_prompt"])
            self.assertIn(WORK_ACTIONS_GUIDE, request["system_prompt"])
            self.assertIn("# 按当前任务分配村民", request["system_prompt"])
            self.assertNotIn("唯一目标：升到封建时代", request["system_prompt"])
            self.assertNotIn('"building_progress"', request["prompt"])
            self.assertIn('"task_training_progress"', request["prompt"])
            self.assertIn('"food_continuity"', request["prompt"])
            self.assertIn('"dropoff_sites": ["T10"]', request["prompt"])
            self.assertEqual(len(request["images"]), 3)
            tutorial = request["images"][-1]
            self.assertEqual(tutorial.name, "early-economy-tutorial.png")
            with Image.open(BytesIO(tutorial.data)) as panel:
                self.assertEqual(panel.size, (600, 220))
                self.assertEqual(panel.getpixel((10, 10)), (12, 34, 56))
            self.assertEqual(progress["game_s"], clock)
            self.assertEqual(progress["tasks"]["stockpile_food"]["current"], food)
            self.assertIn(json.dumps(progress, ensure_ascii=False), request["prompt"])
