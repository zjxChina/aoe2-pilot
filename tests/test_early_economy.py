import json
import time
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from functools import partial
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from aoe2_pilot.adapters.aoe2.knowledge import read_card
from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_action_snapshot
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import WORK_ACTIONS_GUIDE, parse_decision
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import PACKET, command_verb
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.observation.prompt_context import DROPOFF_COMPARISON_GUIDE, GAME_ACTIONS_GUIDE
from aoe2_pilot.adapters.aoe2.xs.observation.task_build_feedback import attach_build_feedback
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import (
    read_task_panel, task_green_strikes, task_instructions, task_turn_context,
)
from aoe2_pilot.adapters.aoe2.xs.observation.task_result import (
    observe_task_result, read_task_result, replay_task_result, statistics_evidence,
)
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY, evaluate_early_economy, lesson_progress
from aoe2_pilot.adapters.aoe2.xs.trials.fast_castle import FAST_CASTLE
from aoe2_pilot.adapters.aoe2.xs.trials.records import append, audit, last_task_panel, pending_items_history
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import (
    Objective, TaskProfile, action_options, actions_for_tasks, building_progress, evaluate_tasks, matched_tasks,
    task_progress, task_training_progress, upgrade_food_reserve,
)
from aoe2_pilot.adapters.aoe2.xs.trials.task_profiles import selected_task_profile
from aoe2_pilot.core.model import ModelError
from xs_fixtures import entity, sample


OPENING_TASK_LINES = (
    dict(text="已囤积 200/500 食物。", checked=False),
    dict(text="已训练 3/21 个村民。", checked=False),
    dict(text="升级到封建时代。", checked=False),
)
BUILDING_TASK_LINES = (dict(text="0/1 座伐木场。", checked=False), dict(text="1/1 座磨坊。", checked=True))


class EarlyEconomyTests(TestCase):
    def test_fast_castle_build_feedback_uses_building_type_without_gating_feudal(self):
        before = replace(sample(400, food=530), age=0, feudal_state=1, feudal_food_cost=500, villager_food_cost=50)
        progress = task_progress(FAST_CASTLE, before, ())
        entry = dict(action="build", turn=4, action_id="4.1", game_s=395, delivery="not_sent",
                     receipt_status="not_applicable", reason_code="woodline_unconfirmed", message="只确认到散树",
                     requested_parameters={"building": "lumber_camp", "site": "forest-50"})
        site = dict(site="forest-50", tile=[12, 14], current_target_count=1, can_bind_lumber_camp=False,
                    camera_action=dict(action="camera", site="forest-50"))
        context = SimpleNamespace(allocation={"resource_report": {"wood": {"sites": [site]}}})
        attach_build_feedback(FAST_CASTLE, progress, {"lumber_camp": {"entry": entry, "scattered": None}},
                              None, context, ())
        feedback = progress["tasks"]["lumber_camp"]["build_feedback"]
        self.assertEqual(feedback["latest_attempt"]["action_id"], "4.1")
        self.assertFalse(feedback["resource_options"][0]["can_bind_lumber_camp"])
        self.assertIn("camera_action", feedback["recheck_guidance"])
        reserve = upgrade_food_reserve(FAST_CASTLE, before, progress,
                                       {"villagers": {"remaining_after_accepted_orders": 0}})
        self.assertEqual(reserve["item"], "feudal")

    def test_bronze_goal_uses_the_same_cutoff_across_game_time(self):
        profile = selected_task_profile(SimpleNamespace(map="early-economy", task_mode=True, task_medal="bronze"))
        self.assertIn("13:00 前完成右侧任务", task_instructions(profile))
        for game_s, remaining in ((410, 370), (530, 250), (781, 0)):
            progress = task_progress(profile, sample(game_s), ())
            self.assertEqual(progress["medal_target"],
                             dict(tier="bronze", deadline_game_s=780, remaining_game_s=remaining))
            self.assertNotIn("remaining_to_current_cutoff_game_s", progress)
        with self.assertRaisesRegex(ValueError, "--task-medal"):
            selected_task_profile(SimpleNamespace(map="arena", feudal=True, task_medal="bronze"))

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
        task = evaluate_tasks(EARLY_ECONOMY, [queued, completed], [])
        self.assertEqual(task["scenario_result"], {"status": "unknown"})
        self.assertTrue(task["player_age"]["feudal_observed"])
        self.assertEqual(task["player_age"]["first_feudal_game_s"], 781)
        self.assertIsNone(task["feudal_order_accepted_game_s"])
        self.assertIsNone(task["settlement_game_s"])
        self.assertEqual(task["medal_status"], "unknown")

    def test_screen_rows_activate_xs_checks_and_preserve_the_official_result(self):
        frame = replace(sample(100, *(entity(ident) for ident in range(1, 5)), food=250), age=0, feudal_state=2)
        self.assertEqual(task_progress(EARLY_ECONOMY, frame, (), panel={})["tasks"], {})
        rows = [dict(text="已囤积 200/600 食物。", checked=False), *OPENING_TASK_LINES[1:], *BUILDING_TASK_LINES,
                dict(text="找到失散的斥候。", checked=False)]
        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=rows), 90)
        progress = task_progress(EARLY_ECONOMY, frame, (), panel=panel)
        self.assertEqual(progress["tasks"]["stockpile_food"], dict(current=250, target=600, complete=False,
                                                                  stockpile_resource="food", screen_checked=False))
        self.assertEqual(progress["tasks"]["mill"], dict(current=0, target=1, in_construction=0, complete=False,
                                                       screen_checked=True))
        self.assertNotIn("mill", progress["remaining_tasks"])
        self.assertEqual(progress["last_screen_read"]["rows"][-1], rows[-1])
        self.assertIsNone(read_task_panel(EARLY_ECONOMY, dict(screen_tasks=None), 100))
        self.assertIsNone(read_task_panel(EARLY_ECONOMY, dict(screen_tasks=[dict(text="", checked=False)]), 100))
        mill_with_mark = dict(text="+1/1 磨坊", mark="green")
        parsed = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=[mill_with_mark]), 100)
        self.assertEqual(parsed["rows"], [dict(mill_with_mark, checked=True, objective="mill", current=1, target=1)])

        checked_rows = [dict(row, mark="green") for row in rows[:-1]]
        terminal_panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=checked_rows), 101)
        evidence = evaluate_tasks(EARLY_ECONOMY, [frame], (), panel=terminal_panel)
        self.assertFalse(evidence["verified"])
        self.assertEqual(evidence["task_progress"]["remaining_tasks"], [])
        self.assertEqual(evidence["player_age"]["feudal_research_state"], "researching")

    def test_complete_green_strikes_corroborate_screen_task_marks(self):
        image = Image.new("RGB", (1200, 675), (60, 56, 46))
        draw = ImageDraw.Draw(image)
        for y in (93, 106, 120, 134, 148):
            draw.line((1058, y, 1140, y), fill=(30, 195, 36))
        count = task_green_strikes(image)
        self.assertEqual(count, 5)
        rows = [dict(row, mark="plain") for row in (*OPENING_TASK_LINES, *BUILDING_TASK_LINES)]
        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=rows), 100, green_strikes=count)
        self.assertTrue(all(row["checked"] for row in panel["rows"]))
        self.assertEqual(panel["screen_green_strikes"], 5)

        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=rows[:-1]), 100, green_strikes=count)
        self.assertFalse(any(row["checked"] for row in panel["rows"]))
        draw.line((1058, 230, 1140, 230), fill=(30, 195, 36))
        self.assertIsNone(task_green_strikes(image))

    def test_task_runner_records_official_victory_when_xs_stops_during_research(self):
        center = entity(10, "town_center")
        workers = [entity(ident) for ident in range(100, 121)]
        complete_building = dict(build_points=35, required_points=35, hit_points=660, max_hit_points=660)
        mill = dict(entity(20, "mill"), **complete_building)
        camp = dict(entity(30, "lumber_camp"), **complete_building)
        stocked = replace(sample(770, center, mill, camp, *workers, food=515), age=0)
        last = replace(stocked, game_s=786, food=70, feudal_state=2)
        feudal_order = dict(action="research_feudal", sequence=9, target=10, game_s=771, code=9)
        collector = Mock(token=42)
        collector.samples.return_value = [stocked, last]
        collector.request_view.side_effect = [last, TimeoutError("No full observation from the XS listener")]
        collector.wait.side_effect = TimeoutError
        model = Mock()
        model.ask.return_value = dict(action="observe", wait_for=[dict(event="research_state_changed", target="feudal")])
        client_size = (1616, 909)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=client_size, foreground=True)

        def capture(*_, **__):
            return (SimpleNamespace(frame_id="fixture"), Image.new("RGB", client_size),
                    None, None, None, SimpleNamespace(window=window, size=client_size, captured_at=time.monotonic()))

        # Reproduce the saved frame: OCR misses the button at 258×33 and reads it at 516×66.
        recognized_crops = {
            (1212, 378): ("您 获 胜 了！", "您获得了青铜勋章！"),
            (516, 66): ("继 续",),
            (1616, 181): ("统 计", "时 间：00 : 1 3 : 07"),
        }
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", side_effect=capture),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.windows.input.DpiClicker") as clicker,
              patch("aoe2_pilot.core.clock.SystemClock.sleep"),
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines",
                    side_effect=lambda image: recognized_crops.get(image.size, ())) as read_text):
            resolver.return_value.resolve.return_value = window
            clicker.return_value.left_click.return_value = SimpleNamespace(status="sent")
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, feudal=False, task_mode=True, task_medal="bronze",
                                   output=output, profile=output,
                                   turns=2, model_seconds=4, map="early-economy")
            append(output / "actions.jsonl", dict(turn=1, receipt=dict(code=9), command=feudal_order))
            result = play(args, collector, model, stocked, time.monotonic() + 30,
                          initial=set(stocked.records("worker")), commands=[feudal_order])
            self.assertTrue((output / "task-result.jpg").is_file())
            self.assertTrue((output / "task-statistics.png").is_file())
            self.assertEqual(read_text.call_count, 4)
            self.assertEqual(read_text.call_args.args[0].size, (1616, 181))
            clicker.return_value.left_click.assert_called_once()
            self.assertEqual(clicker.return_value.left_click.call_args.args[0].image_point, (808, 607))
            for item in (stocked, last):
                append(output / "telemetry.jsonl", asdict(item))
            (output / "result.json").write_text(json.dumps(result), encoding="utf-8")
            with redirect_stdout(StringIO()) as stdout:
                self.assertEqual(audit(output, task_mode=True), 0)
            self.assertEqual(json.loads(stdout.getvalue()), result["evidence"])

        model.ask.assert_called_once()
        self.assertEqual(result["status"], "task_victory")
        self.assertIn("No full observation", result["runner_stop_reason"])
        evidence = result["evidence"]
        self.assertTrue(evidence["verified"])
        self.assertEqual(evidence["medal_target_status"], "achieved")
        self.assertFalse(evidence["xs_objectives_observed"])
        self.assertEqual(evidence["scenario_result"]["status"], "victory")
        self.assertEqual(evidence["feudal_order_accepted_game_s"], 771)
        self.assertEqual(evidence["settlement_game_s"], 787)
        self.assertEqual((evidence["medal_awarded"], evidence["medal_status"]), ("bronze", "observed"))
        self.assertEqual(evidence["player_age"], dict(last_observed_age=0, observed_game_s=786,
                                                       feudal_observed=False, first_feudal_game_s=None,
                                                       feudal_research_state="researching"))

    def test_pending_review_survives_timeout_and_stock_drop_until_the_condition_changes(self):
        center, worker = entity(10, "town_center"), entity(11)
        snapshots = [replace(sample(second, center, worker, wood=stock), age=0)
                     for second, stock in ((10, 65), (20, 45), (30, 55), (40, 55), (50, 85))]
        initial = snapshots[0]
        collector = Mock(token=42)
        collector.request_view.side_effect = snapshots
        collector.samples.return_value = snapshots
        ident = "todo-0-1"
        plan = dict(status="deferred", purpose="接续采食", next_step="回查第二块田的位置",
                    review_if={"all": [dict(metric="wood_stock", op="gte", value=60)]})
        defer = dict(id=ident, status="deferred", reason="调整这次施工预算",
                     review_if={"all": [dict(metric="wood_stock", op="gte", value=120)]})
        conflict = dict(defer, next_step="木材到60后造田")
        model = Mock()
        model.ask.side_effect = [
            ModelError("model_timeout", "test timeout"),
            dict(action="observe"),
            dict(action="observe", pending_items=[conflict]),
            dict(action="observe", pending_items=[defer]),
            dict(action="observe"),
        ]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture", foreground=True,
                                 client_origin=(0, 0), client_size=(800, 600))
        frame = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                 None, None, None, SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=frame),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep")):
            output = Path(tmp)
            log = output / "actions.jsonl"
            args = SimpleNamespace(build_dropoffs=False, feudal=True, output=output, turns=5,
                                   model_seconds=4, map="arena")
            play(args, collector, model, initial, time.monotonic() + 30, initial={11}, pending_items={ident: plan})
            events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        prompts = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        models_items = [json.loads(next(line.partition("：")[2] for line in prompt.splitlines()
                                       if line.startswith("你提出的未完成事项：")))[0] for prompt in prompts]
        self.assertEqual([item["review"]["status"] for item in models_items], ["met"] + ["pending"] * 4)
        self.assertEqual([item.get("review_due_since") for item in models_items], [1] * 4 + [None])
        self.assertEqual([item["review"]["readings"] for item in models_items], [[65], [45], [55], [55], [85]])
        self.assertIn("木材库存 ≥ 120", prompts[3])
        self.assertNotIn("修改尚未保存", prompts[4])
        self.assertEqual(models_items[-1]["review_if"], defer["review_if"])
        first_write = next(i for i, event in enumerate(events) if event.get("event") == "pending_items")
        saved, _ = pending_items_history(events[:first_write + 1])
        self.assertEqual(saved, {ident: dict(plan, review_due_since=1)})
        saved, _ = pending_items_history(events)
        self.assertEqual(saved, {ident: dict(plan, review_if=defer["review_if"], reason=defer["reason"])})
        self.assertTrue(all("food_plan" not in prompt and prompt.count('"review_if":') == 1 for prompt in prompts))

    def test_result_banner_requires_an_unambiguous_heading(self):
        image = Image.new("RGB", (800, 600))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines") as read_lines):
            read_lines.return_value = ("完成这些任务，您获胜了！",)
            self.assertIsNone(read_task_result(image, Path(tmp)))
            read_lines.return_value = ("您 获 胜 了！", "You have been defeated!")
            self.assertIsNone(read_task_result(image, Path(tmp)))
            read_lines.return_value = ("您 已 经 输 了！",)
            self.assertEqual(read_task_result(image, Path(tmp))["status"], "defeat")
            read_lines.return_value = ("您获胜了！", "还有希望获得青铜勋章！", "本局之前最佳：白银")
            self.assertNotIn("medal_awarded", read_task_result(image, Path(tmp)))
            read_lines.return_value = ("您获胜了！", "您获得了青铜勋章！", "You have earned a Silver Medal.")
            self.assertNotIn("medal_awarded", read_task_result(image, Path(tmp)))

    def test_statistics_clock_needs_a_statistics_header_and_one_clear_time(self):
        self.assertEqual(statistics_evidence(("时间：00:13:07",)), {})
        self.assertEqual(statistics_evidence(("统计", "时间：00:13:07", "时间：00:13:08")), {})
        self.assertEqual(statistics_evidence(("Statistics", "Time: 00:13:77")), {})
        self.assertEqual(statistics_evidence(("统计 时间：00:13:07", "黄金")),
                         dict(settlement_game_s=787, settlement_source="game_statistics"))
        self.assertEqual(statistics_evidence(("得分",), clock_lines=("0 44 ： 14",)), {})
        self.assertEqual(statistics_evidence(("统计",), clock_lines=("0 44 ： 14", "0 44 ： 15")), {})

    def test_task_result_replay_uses_statistics_title_and_clock_from_separate_crops(self):
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines",
                    side_effect=(("得 分",), ("统 计",), ("0 44 ： 14",)))):
            output = Path(tmp)
            Image.new("RGB", (1294, 145)).save(output / "task-statistics.png")
            outcome = replay_task_result(output, {"status": "victory", "statistics_read_error": "statistics_clock_unconfirmed"})
        self.assertEqual(outcome["settlement_game_s"], 2654)
        self.assertEqual(outcome["settlement_source"], "game_statistics")
        self.assertNotIn("statistics_read_error", outcome)
        self.assertNotIn("medal_awarded", outcome)

    def test_task_result_requires_the_banner_and_continue_in_the_fresh_frame(self):
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)
        capture = Mock(return_value=(None, Image.new("RGB", (800, 600)), None, None, None,
                                     SimpleNamespace(window=window, size=(800, 600), captured_at=10)))
        clock = Mock()
        clock.monotonic.return_value = 11
        banner = ("您获胜了！",)
        for fresh_readings in (((),), (banner, ())):
            with (self.subTest(fresh_readings=fresh_readings), TemporaryDirectory() as tmp,
                  patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines",
                        side_effect=(banner, *fresh_readings))):
                clicker = Mock()
                _, outcome = observe_task_result(Path(tmp), capture, lambda current: current == window,
                                                 clock=clock, clicker=clicker)
                self.assertEqual(outcome["status"], "victory")
                self.assertEqual(outcome["statistics_read_error"], "result_continue_unconfirmed")
                clicker.left_click.assert_not_called()

    def test_unreadable_statistics_header_is_retained_after_continue(self):
        size = (1616, 909)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture", foreground=True,
                                 client_origin=(0, 0), client_size=size)
        capture = Mock(return_value=(None, Image.new("RGB", size), None, None, None,
                                     SimpleNamespace(window=window, size=size, captured_at=10)))
        clock = Mock()
        clock.monotonic.return_value = 11
        clicker = Mock()
        clicker.left_click.return_value = SimpleNamespace(status="sent")
        banner = ("您获胜了！",)
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines",
                    side_effect=[banner, banner, ("继续",), *([()] * 6)])):
            output = Path(tmp)
            _, outcome = observe_task_result(output, capture, lambda current: current == window,
                                             clock=clock, clicker=clicker)
            self.assertTrue((output / outcome["statistics_image"]).is_file())
        self.assertEqual(outcome["status"], "victory")
        self.assertEqual(outcome["statistics_read_error"], "statistics_clock_unconfirmed")
        self.assertNotIn("settlement_game_s", outcome)
        clicker.left_click.assert_called_once()

    def test_task_result_replay_recovers_screen_evidence_from_saved_crops(self):
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines",
                    side_effect=(("您获胜了！", "本局奖牌：铜牌"), ("统计", "时间：00:13:07")))):
            output = Path(tmp)
            for name in ("task-result.jpg", "task-statistics.jpg"):
                Image.new("RGB", (800, 120)).save(output / name)
            outcome = replay_task_result(output, {"status": "victory"})
        self.assertEqual(outcome["medal_awarded"], "bronze")
        self.assertEqual(outcome["settlement_game_s"], 787)
        self.assertEqual(outcome["statistics_image"], "task-statistics.jpg")

    def test_accepted_queue_covers_villager_objective_before_any_new_birth(self):
        center = entity(10, "town_center")
        workers = [entity(ident) for ident in range(100, 120)]
        before = replace(sample(612, center, *workers), created=20, population=20, cap=21)
        after = replace(before, game_s=613)
        accepted = dict(action="train", code=2, game_s=613, target=10)
        queue = town_center_production(after, [before, after], [accepted])
        self.assertEqual((queue["villagers_alive"], queue["accepted_pending_birth_at_least"],
                          queue["villagers_with_accepted_orders_at_least"]), (20, 1, 21))
        progress = task_training_progress(EARLY_ECONOMY, queue)["villagers"]
        self.assertEqual(progress, dict(target=21, villagers_alive=20, accepted_pending_birth_at_least=1,
                                        births_still_needed=1, remaining_after_accepted_orders=0,
                                        covered_by_accepted_orders=True))
        self.assertFalse(task_progress(EARLY_ECONOMY, after, [before])["tasks"]["villagers"]["complete"])
        train = dict(action="production", operation="train", item="villager", tasks=["villagers"])
        panel = read_task_panel(EARLY_ECONOMY, {"screen_tasks": [dict(text="已训练 20/21 个村民。", checked=False)]},
                                after.game_s)
        prompt, state = task_turn_context(EARLY_ECONOMY, after, [before], production=queue, foundations=(), panel=panel)
        self.assertIn("当前空位 1。已受理待出生至少 1 名。", prompt)
        self.assertIn("村民任务目标 21 名，按已受理队列还需为任务排 0 单。", prompt)
        self.assertIn("villagers", state["task_progress"]["remaining_tasks"])
        self.assertNotIn(train, state["task_actions"])

        higher_panel = dict(panel, rows=[dict(panel["rows"][0], target=22)])
        expanded = replace(after, cap=26)
        expanded_queue = town_center_production(expanded, [before, expanded], [accepted])
        prompt, state = task_turn_context(EARLY_ECONOMY, expanded, [before], production=expanded_queue,
                                          foundations=(), panel=higher_panel, planned_villager_target=23)
        self.assertIn("按已受理队列还需为任务排 1 单。", prompt)
        self.assertIn("还计划额外排 1 单", prompt)
        self.assertIn("已排及上述待排村民都出生后，至多还剩 3 个空位", prompt)
        self.assertIn(train, state["task_actions"])

        unknown = town_center_production(after, [], [accepted])
        self.assertIsNone(unknown["accepted_pending_birth_at_least"])
        self.assertFalse(task_training_progress(EARLY_ECONOMY, unknown)["villagers"]["covered_by_accepted_orders"])
        prompt, state = task_turn_context(EARLY_ECONOMY, after, [before], production=unknown, foundations=(), panel=panel)
        self.assertIn("待出生人数未确认。", prompt)
        self.assertIn("村民任务目标 21 名，还需排几单待核对。", prompt)
        self.assertIn("出生后的空位未确认", prompt)
        self.assertNotIn("已排村民会用完所有空位", prompt)
        self.assertIn(train, state["task_actions"])

    def test_reserve_uses_live_costs_and_only_blocks_extra_training_after_confirmed_prerequisites(self):
        center = entity(10, "town_center")
        camp = dict(entity(20, "lumber_camp"), build_points=35, required_points=35)
        mill = dict(entity(30, "mill"), build_points=35, required_points=35)
        workers = [entity(ident) for ident in range(100, 120)]
        before = replace(sample(612, center, camp, mill, *workers, food=400), created=20, population=21, cap=25,
                         age=0, feudal_state=-1, feudal_food_cost=420, villager_food_cost=45)
        current = replace(before, game_s=613)
        accepted = dict(action="train", code=2, game_s=613, target=10)
        request = dict(action="train", target=10)
        panel = read_task_panel(EARLY_ECONOMY, {"screen_tasks": [*OPENING_TASK_LINES, *BUILDING_TASK_LINES]}, 612)
        view = SimpleNamespace(snapshot=before)
        with self.assertRaises(ActionCheckError) as blocked:
            check_action_snapshot(request, view, current, samples=[before], commands=[accepted],
                                  task_profile=EARLY_ECONOMY, task_panel=panel)
        self.assertEqual(blocked.exception.reason_code, "upgrade_food_reserved")
        self.assertEqual(blocked.exception.details, dict(item="feudal", food=400, food_required=420,
                                                         training_food_cost=45, food_after_training=355))

        for description, reading, history, orders, profile, tasks in (
            ("one order still needed", current, [before], [], EARLY_ECONOMY, panel),
            ("pending birth count unknown", current, [], [accepted], EARLY_ECONOMY, panel),
            ("mill unfinished", replace(current, entities={**current.entities, 30: dict(mill, build_points=5)}),
             [before], [accepted], EARLY_ECONOMY, panel),
            ("food budget remains covered", replace(current, food=465), [before], [accepted], EARLY_ECONOMY, panel),
            ("research paid and queued", replace(current, feudal_state=4), [before], [accepted], EARLY_ECONOMY, panel),
            ("live price unknown", replace(current, feudal_food_cost=None), [before], [accepted], EARLY_ECONOMY, panel),
            ("task panel unknown", current, [before], [accepted], EARLY_ECONOMY, None),
            ("ordinary opening", current, [before], [accepted], None, None),
        ):
            with self.subTest(description):
                self.assertEqual(check_action_snapshot(request, view, reading, samples=history, commands=orders,
                                                       task_profile=profile, task_panel=tasks), command_verb("train"))

    def test_task_matching_uses_current_goals_and_can_configure_a_different_objective(self):
        workers = [entity(ident) for ident in range(100, 121)]
        camp = dict(entity(30, "lumber_camp"), build_points=35, required_points=35)
        mill = dict(entity(20, "mill"), build_points=35, required_points=35)
        frame = replace(sample(730, *workers, camp, mill, food=83), age=0, feudal_state=-1)
        progress = task_progress(EARLY_ECONOMY, frame, [])
        self.assertEqual(progress["remaining_tasks"], ["stockpile_food", "feudal"])
        actions = actions_for_tasks(EARLY_ECONOMY, progress["remaining_tasks"])
        for kind in ("farm", "mill", "lumber_camp"):
            self.assertEqual(matched_tasks(actions, dict(action="build", building=kind)),
                             ["stockpile_food", "feudal"])
        wood_only = actions_for_tasks(EARLY_ECONOMY, ["lumber_camp"])
        self.assertEqual(matched_tasks(wood_only, dict(action="build", building="mill")), [])
        for request in ({"action": "build", "building": "barracks"}, {"action": "train"}):
            self.assertEqual(matched_tasks(actions, request), [])

        farm = dict(entity(90, "farm"), build_points=10, required_points=15)
        continuation = parse_decision(dict(action="continue_build", target="P90", actors=[100]),
                                      {**frame.entities, 90: farm}, feudal=True, map_actions=True)
        self.assertEqual(matched_tasks(actions, continuation), ["stockpile_food", "feudal"])
        farm_targets = {**frame.entities, 90: dict(farm, build_points=15)}
        gather = parse_decision(dict(action="gather", target="P90", actors=[100]), farm_targets,
                                feudal=True, map_actions=True, farm_targets=("P90",))
        assignment = parse_decision(dict(action="assign_farm", target=90, actor=100), farm_targets,
                                    feudal=True, map_actions=True, farm_targets=("P90",))
        self.assertEqual(assignment, gather)
        self.assertEqual(matched_tasks(actions, assignment), ["stockpile_food", "feudal"])
        offered = action_options(actions, [dict(kind="farm", tag="P90"), dict(kind="barracks", tag="A91")])
        construction = [item for item in offered if item["action"] in ("continue_build", "build")]
        self.assertEqual({(item["action"], item["subject"], item.get("target")) for item in construction},
                         {("continue_build", "farm", "P90"), ("build", "farm", None),
                          ("build", "mill", None), ("build", "lumber_camp", None)})

        profile = TaskProfile("训练营地", objectives=(
            Objective("barracks", "建造兵营", partial(building_progress, kind="barracks"), (("build", "barracks"),)),
        ))
        progress = task_progress(profile, frame, [])
        allowed = actions_for_tasks(profile, progress["remaining_tasks"])
        self.assertEqual(matched_tasks(allowed, {"action": "build", "building": "barracks"}), ["barracks"])

    def test_task_runner_reads_the_panel_with_the_action_and_keeps_it_across_lookups(self):
        workers = [entity(ident) for ident in range(11, 14)]
        center = entity(10, "town_center", position=(20, 20, 0))
        first = replace(sample(8, center, *workers, food=200, wood=150), camera=(20, 20, 0),
                        age=0, feudal_state=0, created=3, farm_available=True)
        second = replace(first, game_s=37, food=210)
        third = replace(second, game_s=39)
        research_changed = replace(third, game_s=40, feudal_state=1)
        fourth = replace(research_changed, game_s=42)
        collector = Mock(token=42)

        history = [first]
        views = iter([first, second, third, fourth])

        def request_view(**_):
            observed = next(views)
            if observed != history[-1]:
                history.append(observed)
            return observed

        def wait(predicate, **_):
            if history[-1] != third:
                raise TimeoutError
            history.append(research_changed)
            self.assertTrue(predicate(research_changed))
            return research_changed

        collector.samples.side_effect = lambda: list(history)
        collector.request_view.side_effect = request_view
        collector.wait.side_effect = wait
        model = Mock()
        lookup = dict(action="consult_knowledge", question="浆果离基地远，怎么选交付点？", cards=["resource-dropoff"],
                      screen_tasks=list(OPENING_TASK_LINES))
        batch = dict(action="batch", actions=[
            dict(action="gather", target="G99", actors=[11], resource="gold"),
            dict(action="build", building="barracks", actors=[11], site="view"),
            None,
        ])
        income = dict(event="resource_income", resource="food")
        food_threshold = dict(metric="food_stock", op="gte", value=250)
        income_wait = [income, food_threshold]
        research = dict(event="research_state_changed", target="feudal")
        model.ask.side_effect = [lookup, batch, dict(action="observe", wait_for=income_wait,
                                 screen_tasks=[*OPENING_TASK_LINES, *BUILDING_TASK_LINES]),
                                 dict(action="observe", wait_for=[research], screen_tasks=None), dict(action="observe")]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)

        def capture(*_, **__):
            frame = Image.new("RGB", (800, 600), (12, 34, 56))
            return (SimpleNamespace(frame_id="fixture"), frame, None, None, None, SimpleNamespace(window=window))

        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", side_effect=capture),
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines", return_value=()),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep")):
            resolver.return_value.resolve.return_value = window
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, feudal=False, task_mode=True, output=output,
                                   profile=output, turns=4, model_seconds=4, map="early-economy")
            result = play(args, collector, model, first, time.monotonic() + 30, initial={11, 12, 13})
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]

        self.assertEqual(result["status"], "turn_budget")
        self.assertEqual(result["trial"], "task")
        self.assertEqual(result["commands"], [])
        self.assertEqual(result["model_requests"]["attempted"], 5)
        calls = model.ask.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertEqual(len({call.kwargs["system_prompt"] for call in calls}), 1)
        check = next(row for row in events if row.get("event") == "knowledge_lookup")
        self.assertEqual((check["turn"], check["status"]), (1, "loaded"))
        self.assertEqual(check["plan"], dict(question=lookup["question"], cards=lookup["cards"]))
        card = read_card("resource-dropoff.md")
        base_card = read_card("economy-allocation.md")
        self.assertNotIn(card, calls[0].kwargs["prompt"])
        self.assertEqual(calls[0].kwargs["images"], calls[1].kwargs["images"])
        self.assertTrue(all(call.kwargs["prompt"].count(card) == 1 for call in calls[1:]))
        waits = [row for row in events if row.get("event") == "observe_wait"]
        self.assertEqual([(row["turn"], row["status"], row["wait_for"]) for row in waits],
                         [(2, "timeout", income_wait), (3, "observed", [research])])
        stale, invalid_site, malformed, timed_out, matched = (row for row in events if row.get("event") == "action_feedback")
        self.assertEqual((stale["stage"], stale["reason_code"], stale["delivery"]), ("parse", "invalid_target", "not_sent"))
        self.assertEqual((invalid_site["stage"], invalid_site["reason_code"], invalid_site["delivery"]),
                         ("parse", "invalid_parameters", "not_sent"))
        self.assertEqual((malformed["action_id"], malformed["reason_code"], malformed["delivery"]),
                         ("1.3", "invalid_batch_action", "not_sent"))
        self.assertEqual(timed_out["reason_code"], "wait_timeout")
        self.assertEqual(matched["reason_code"], "wait_condition_observed")
        self.assertEqual(timed_out["details"]["wait_result"], dict(status="timeout", conditions=income_wait))
        self.assertEqual(matched["details"]["wait_result"], dict(
            status="observed", matched=dict(research, game_s=40, previous=0, current=1), conditions=[research]))
        for feedback, call in zip((timed_out, matched), calls[3:], strict=True):
            self.assertEqual((feedback["delivery"], feedback["receipt_status"]), ("not_applicable", "not_applicable"))
            self.assertIn(json.dumps(feedback["details"]["wait_result"], ensure_ascii=False), call.kwargs["prompt"])
        self.assertIn("invalid_target", calls[2].kwargs["prompt"])
        self.assertIn("invalid_parameters", calls[2].kwargs["prompt"])
        self.assertIn("invalid_batch_action", calls[2].kwargs["prompt"])
        readings = [row for row in events if row.get("event") == "task_panel_read"]
        self.assertEqual([row["turn"] for row in readings], [1, 2])
        self.assertLess(events.index(readings[0]), events.index(check))
        self.assertEqual(last_task_panel(events), readings[-1]["panel"])
        observations = [row for row in events if row.get("event") == "task_observation"]
        for call, observation, snapshot in zip(calls[1:], observations, (first, second, third, fourth), strict=True):
            request = call.kwargs
            food, clock = snapshot.food, snapshot.game_s
            progress = observation["task_progress"]
            self.assertEqual(observation["staffing_review_state"]["previous"]["game_s"], clock)
            comparison = observation["resource_allocation"]["comparison"]["resources"]["food"]
            if clock == first.game_s:
                self.assertIsNone(progress["last_screen_read"])
                self.assertEqual(progress["tasks"], {})
                self.assertNotIn("stockpile_target", comparison)
            else:
                self.assertEqual((comparison["stockpile_target"], comparison["stockpile_shortfall"]), (500, 500 - food))
                self.assertEqual(progress["tasks"]["stockpile_food"]["current"], food)
                self.assertEqual(progress["last_screen_read"], readings[int(clock > second.game_s)]["panel"])
                self.assertEqual("mill" in progress["tasks"], clock > second.game_s)
            self.assertIn("唯一目标是完成游戏右侧任务栏列出的任务", request["system_prompt"])
            self.assertIn("原版教学建议", request["system_prompt"])
            self.assertIn(WORK_ACTIONS_GUIDE, request["system_prompt"])
            self.assertIn(GAME_ACTIONS_GUIDE, request["system_prompt"])
            self.assertIn(DROPOFF_COMPARISON_GUIDE, request["system_prompt"])
            self.assertIn('"action":"consult_knowledge"', request["system_prompt"])
            self.assertEqual(request["system_prompt"].count(base_card), 1)
            self.assertIn('screen_tasks', request["system_prompt"])
            self.assertNotIn('"lumber_camp": "建成一座伐木场"', request["system_prompt"])
            self.assertNotIn("唯一目标：升到封建时代", request["system_prompt"])
            self.assertNotIn('"task_labels"', request["prompt"])
            self.assertIn('"building_progress"', request["prompt"])
            self.assertIn("building_progress 是常规前置参考", request["system_prompt"])
            self.assertIn('"task_training_progress"', request["prompt"])
            self.assertIn('"food_continuity"', request["prompt"])
            self.assertIn('"dropoff_sites": ["T10"]', request["prompt"])
            self.assertEqual(len(request["images"]), 3)
            tutorial = request["images"][-1]
            self.assertEqual(tutorial.name, "early-economy-tutorial.png")
            with Image.open(BytesIO(tutorial.data)) as panel:
                self.assertEqual(panel.size, (534, 440))
                self.assertEqual(panel.getpixel((10, 10)), (12, 34, 56))
            self.assertEqual(progress["game_s"], clock)
            self.assertIn(json.dumps(progress, ensure_ascii=False), request["prompt"])

    def test_legal_preparation_without_a_task_match_reaches_the_shared_mailbox(self):
        worker = entity(11, position=(25, 26, 0))
        center = entity(10, "town_center", position=(25, 25, 0))
        current = replace(sample(10, center, worker, wood=150), camera=(25, 25, 0), age=0)
        samples = [current]
        collector = Mock(token=42)
        collector.request_view.return_value = current
        collector.samples.side_effect = lambda: samples[:]

        def publish(_path, packet):
            _, _, sequence, verb, target, *_ = PACKET.unpack(packet)
            latest = samples[-1]
            receipt = dict(sequence=sequence, verb=verb, code=4, target=target, game_s=latest.game_s, wood_before=150)
            samples.append(replace(latest, receipt=receipt, wood=125))

        def wait(predicate, **_):
            latest = samples[-1]
            if predicate(latest):
                return latest
            compact = replace(latest, game_s=latest.game_s + 1, receipt=None, view_scope="compact")
            self.assertTrue(predicate(compact))
            samples.append(compact)
            return compact

        collector.wait.side_effect = wait
        model = Mock()
        model.ask.return_value = dict(action="build", building="house", actors=[11], point=[31, 31],
                                      reason="先留住房余量。", screen_tasks=[OPENING_TASK_LINES[-1]])
        size = (1616, 909)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture", client_origin=(0, 0),
                                 client_size=size, foreground=True)
        captured = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", size), None, None, None,
                    SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=captured),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.aoe2.xs.observation.task_result.read_text_lines", return_value=()),
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish", side_effect=publish) as write):
            output = Path(tmp)
            resolver.return_value.resolve.return_value = window
            args = SimpleNamespace(build_dropoffs=False, feudal=False, task_mode=True, map="early-economy",
                                   profile=output, output=output, model_seconds=4, turns=1)
            result = play(args, collector, model, current, time.monotonic() + 30, initial={11})
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        model.ask.assert_called_once()
        self.assertEqual(write.call_count, 1, (result["status"], [row for row in events if row.get("reason_code")]))
        self.assertEqual(result["commands"][0]["building"], "house")
        read_index = next(i for i, row in enumerate(events) if row.get("event") == "task_panel_read")
        sent_index = next(i for i, row in enumerate(events) if row.get("submitted"))
        self.assertLess(read_index, sent_index)
        action = next(row for row in events if (row.get("decision") or {}).get("building") == "house")
        self.assertEqual(action["matched_tasks"], [])
