"""Exercise work continuity without a game, a model, or XS input."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from, dispatch_command
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import map_command
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import observed_action_feedback, recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import FOOD_TRANSITION_EXPERIENCE, load_economy_knowledge
from aoe2_pilot.adapters.aoe2.xs.observation.farm_work import farm_assignments
from aoe2_pilot.adapters.aoe2.xs.observation.food_tradeoffs import FOOD_TRADEOFF_HEADING
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import (
    pending_item_view, review_pending_items, update_pending_items,
)
from aoe2_pilot.adapters.aoe2.xs.observation.production import PRODUCTION_SUMMARY_HEADING
from aoe2_pilot.adapters.aoe2.xs.observation.task_build_feedback import (
    attach_build_feedback, build_feedback_history, remember_build_feedback,
)
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import read_task_panel
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import (
    describe_feudal_turn, food_decision_facts, observe_turn, prepare_opening_prompt,
)
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import accepted_reassignment, reassignment_review
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY

from xs_fixtures import entity, sample


def farm(ident):
    return dict(entity(ident, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)


class WorkContinuityTests(unittest.TestCase):
    def test_construction_feedback_uses_resource_overlap_and_the_latest_attempt(self):
        first = dict(action="build", turn=14, action_id="14.1", reason_code="woodline_unconfirmed",
                     delivery="not_sent", requested_parameters={"building": "lumber_camp", "resource_id": "W45"},
                     details={"source_ids": [45, 49]})
        same_area = dict(first, turn=49, action_id="49.1", details={"source_ids": [48, 49]},
                         requested_parameters={"building": "lumber_camp", "site": "W1"})
        skipped = dict(same_area, turn=50, action_id="50.1", delivery="not_attempted")
        entries = [first, *[dict(action="gather", turn=turn) for turn in range(15, 49)],
                   same_area, same_area, skipped]
        latest = build_feedback_history(entries)
        self.assertEqual(latest["lumber_camp"]["entry"]["action_id"], "49.1")
        self.assertEqual(latest["lumber_camp"]["scattered"]["attempts"], 2)

        different = dict(same_area, turn=51, action_id="51.1", details={"source_ids": [101, 102]})
        remember_build_feedback(latest, different)
        self.assertEqual(latest["lumber_camp"]["scattered"]["attempts"], 1)
        accepted = dict(different, turn=52, action_id="52.1", delivery="sent", receipt_status="accepted",
                        reason_code="build_attempted", details={})
        remember_build_feedback(latest, accepted)
        self.assertEqual(latest["lumber_camp"]["entry"], accepted)
        self.assertIsNone(latest["lumber_camp"]["scattered"])

    def test_construction_task_keeps_failed_recheck_and_scattered_attempts(self):
        camera = dict(action="camera", site="forest-3385")
        forest = dict(site=camera["site"], current_target_count=0, state="recheck", camera_action=camera)
        first = dict(event="action_feedback", action="build", turn=8, action_id="8.1",
                     reason_code="woodline_unconfirmed", delivery="not_sent",
                     requested_parameters={"building": "lumber_camp", "site": "wood-49"},
                     details={"source_ids": [45, 49]})
        unsent = dict(event="action_feedback", action="camera", turn=9, action_id="9.1",
                      reason_code="invalid_batch_action", message="camera 必须放在本轮排定动作的最后。",
                      delivery="not_sent", requested_target=camera["site"])
        other_failure = dict(first, turn=13, action_id="13.2", reason_code="site_resources_unconfirmed",
                             requested_parameters={"building": "lumber_camp", "site": "forest-3775"}, details={})
        latest = build_feedback_history([
            first,
            dict(event="food_observation", turn=9, resource_allocation={"resource_report": {"wood": {"sites": [forest]}}}),
            unsent,
            dict(first, turn=9, action_id="9.2"),
            other_failure,
            dict(event="action_feedback", action="camera", turn=21, requested_target=9202,
                 delivery="sent", receipt_status="accepted"),
        ])
        other_camera = dict(action="camera", site="forest-3775")
        other_forest = dict(forest, site=other_camera["site"], camera_action=other_camera)
        report = {"wood": {"sites": [other_forest]}}
        progress = {"tasks": {"lumber_camp": {"complete": False}}}
        context = SimpleNamespace(allocation={"resource_report": report})
        attach_build_feedback(EARLY_ECONOMY, progress, latest, None, context, ())
        feedback = progress["tasks"]["lumber_camp"]["build_feedback"]
        self.assertEqual(feedback["latest_attempt"]["action_id"], "13.2")
        self.assertEqual(feedback["same_scattered_area_attempts"], 2)
        self.assertEqual(feedback["camera_failure"]["action_id"], "9.1")
        self.assertEqual(feedback["camera_failure"]["site"], camera["site"])
        self.assertEqual(feedback["camera_failure"]["message"], unsent["message"])
        self.assertEqual(feedback["resource_options"][0]["camera_action"], other_camera)
        self.assertIn("单独提交", feedback["recheck_guidance"])
        self.assertIn("批次最后", feedback["recheck_guidance"])
        self.assertIn("新画面后再决定", feedback["recheck_guidance"])

        remember_build_feedback(latest, dict(action="camera", turn=23, delivery="sent", receipt_status="accepted",
                                            requested_parameters={"site": other_camera["site"]}), resource_report=report)
        attach_build_feedback(EARLY_ECONOMY, progress, latest, None, context, ())
        feedback = progress["tasks"]["lumber_camp"]["build_feedback"]
        self.assertNotIn("camera_failure", feedback)
        self.assertEqual(feedback["same_scattered_area_attempts"], 2)

    def test_food_decision_facts_keep_unknown_sources_and_live_construction_costs(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        berries = entity(50, "berries", food=92, position=(38, 35, 0))
        sheep = entity(60, "livestock", food=11, position=(35, 40, 0))
        picker = entity(1, target=50, action=603, food=6, position=(38, 35, 0))
        shepherd = entity(2, target=60, action=603, position=(35, 40, 0))
        idle = dict(entity(3, position=(37, 35, 0)), order=700)
        prior = sample(100, center, berries, sheep, picker, shepherd, idle, wood=54)
        current = replace(sample(101, center, berries, dict(picker, food=0), shepherd, idle, wood=54, food=56),
                          farm_available=True, camera=(35, 35, 0), building_wood_costs={"farm": 63, "house": 22})
        image = Image.new("RGB", (1616, 909))
        for snapshot, shortfall, wood_left, sites in (
            (current, 9, None, []),
            (replace(current, wood=64), 0, 1, ["T40"]),
        ):
            with self.subTest(wood=snapshot.wood):
                history = [prior, snapshot]
                view = observe_turn(snapshot, image, history, {1, 2, 3}, (), feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, history, (), (), {}, None, post_feudal=False)
                facts = food_decision_facts(snapshot, context)
                work = facts["food"]["current_work_by_source"]
                self.assertEqual(work["berries"]["workers"], 1)
                self.assertEqual(work["berries"]["remaining_by_target"], {"B50": 92})
                self.assertEqual(work["livestock"]["remaining_by_target"], {"F60": None})
                self.assertEqual(facts["food"]["observed_income_by_source"], {"berries": 6})
                self.assertEqual(facts["farm"]["wood_cost"], 63)
                self.assertEqual(facts["farm"]["wood_shortfall"], shortfall)
                self.assertEqual(facts["farm"]["wood_after_one_if_built"], wood_left)
                self.assertEqual(facts["farm"]["dropoff_sites"], sites)
                self.assertEqual(facts["housing"]["house_wood_cost"], 22)

    def test_training_review_waits_for_room_beyond_accepted_births(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        worker = entity(11, position=(35, 36, 0))
        house = dict(entity(70, "house", position=(34, 38, 0)), build_points=10, required_points=25,
                     hit_points=200, max_hit_points=550)
        opening = replace(sample(10, center, worker), camera=(35, 35, 0), population=4, cap=5, created=3)
        queued = replace(opening, game_s=11)
        born = entity(12, position=(35, 36, 0))
        building = replace(queued, game_s=12, population=5, created=4,
                           entities={**queued.entities, 12: born, 70: house})
        finished_house = dict(house, build_points=25, hit_points=550)
        finished = replace(building, game_s=13, entities={**building.entities, 70: finished_house})
        opened = replace(finished, game_s=14, cap=10)
        commands = [dict(action="train", target=40, code=2, game_s=11)]
        pending = dict(status="active", purpose="续训补采食", next_step="补房后核对空位、岗位和粮食",
                       review_if=dict(all=[dict(metric="population_room_after_pending_births", op="gt", value=0)]))
        items, feedback = update_pending_items(dict(pending_items=[pending]), {}, (), 1, snapshot=queued,
                                               game_s=queued.game_s)
        self.assertEqual(feedback[0]["status"], "applied")
        ident, = items
        history = [opening]
        image = Image.new("RGB", (1616, 909))
        for turn, (snapshot, room) in enumerate(((queued, 0), (building, 0), (finished, 0), (opened, 5)), 2):
            with self.subTest(game_s=snapshot.game_s):
                history.append(snapshot)
                view = observe_turn(snapshot, image, history, {11}, commands, feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, history, commands, (), {}, None, post_feudal=False)
                facts = food_decision_facts(snapshot, context)
                self.assertEqual(facts["housing"]["population_room_after_pending_births"], room)
                items, reviews = review_pending_items(items, facts, turn, snapshot=snapshot, samples=history)
                self.assertEqual(reviews[ident]["status"], "met" if room else "pending")
                self.assertEqual(items[ident].get("review_due_since"), turn if room else None)
                self.assertEqual(items[ident]["next_step"], pending["next_step"])

    def test_production_summary_projects_population_room_and_reports_misplaced_plans(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        berries = entity(50, "berries", food=100, position=(38, 35, 0))
        pig = dict(entity(51, "hunt", food=340, position=(40, 35, 0)), predator=True, life_state="alive")
        house = dict(entity(70, "house", position=(30, 30, 0)), build_points=10, required_points=25,
                     hit_points=100, max_hit_points=550)
        tree = entity(71, "wood", wood=140, position=(35, 37, 0))
        workers = [entity(ident, position=(35, 36, 0)) for ident in range(1, 20)]
        workers[0].update(target=71, action=609)
        prior = replace(sample(100, center, berries, pig, tree, *workers), created=19)
        current = replace(sample(110, center, berries, pig, house, tree, *workers, wood=120, food=270),
                          created=19, population=20, cap=22, farm_available=True, camera=(35, 35, 0),
                          villager_food_cost=47, building_wood_costs={"house": 23, "farm": 63, "lumber_camp": 104})
        commands = [dict(action="train", target=40, code=2, game_s=second, turn=turn, sequence=turn)
                    for turn, second in enumerate((102, 104), 1)]
        history = [prior, current]
        view = observe_turn(current, Image.new("RGB", (1616, 909)), history, (), commands,
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, history, commands, (), {}, None, post_feudal=False)
        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=[dict(text="已训练 19/21 个村民。", checked=False)]),
                                prior.game_s)
        training_item = dict(status="active", purpose="补足村民任务", next_step="食物够了继续训练村民")
        items, feedback = update_pending_items(
            dict(reason="打算多安排两名村民开田", planned_villager_target=29,
                 pending_items=[dict(id="todo-train", status="active", planned_villager_target=23)]),
            {"todo-train": training_item}, (), turn=2,
        )
        self.assertEqual([row["status"] for row in feedback], ["invalid", "applied"])
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            prompt, _, cards, _ = prepare_opening_prompt(
                view, context, {}, commands, None, action_failures=(), auto_scout_result=None,
                resource_views=(), pending_site_review=None, last_model_choice=None, post_feudal=False,
                log=log, turn=3, task_profile=EARLY_ECONOMY, task_panel=panel, samples=history,
                pending_items=items, pending_feedback=feedback,
            )
            recorded = json.loads(log.read_text(encoding="utf-8"))

        lines = prompt.splitlines()
        heading = lines.index(FOOD_TRADEOFF_HEADING)
        shown = json.loads(lines[heading + 1])
        summary = prompt.split(PRODUCTION_SUMMARY_HEADING + "\n", 1)[1].split('{"task_progress":', 1)[0]
        self.assertEqual(summary.splitlines(), [
            "人口 20/22，当前空位 2。已受理待出生至少 2 名。",
            "村民任务目标 21 名，按已受理队列还需为任务排 0 单。",
            "计划达到 23 名在场村民。按已知安排估算，还计划额外排 2 单。"
            "按当前人口上限，已排及上述待排村民都出生后，至少还缺 2 个空位。",
            "住房进度 H70 施工 10/25。",
        ])
        economy = json.loads(next(line.removeprefix("当前调配表：") for line in lines if line.startswith("当前调配表：")))
        self.assertEqual(economy["town_center_production"]["houses_under_construction"],
                         [dict(tag="H70", build_points=10, required_points=25)])
        self.assertEqual(economy["costs"]["building_wood"]["house"], 23)
        feedback_text = next(line.removeprefix("待办更新结果：") for line in lines if line.startswith("待办更新结果："))
        self.assertIn("回复顶层的 planned_villager_target 未保存", json.loads(feedback_text)[0]["reason"])
        self.assertEqual(recorded["pending_feedback"], feedback)
        self.assertEqual(recorded["food_tradeoffs"], shown)
        pending, = recorded["pending_items"]
        self.assertEqual(pending["planned_villager_target"], 23)
        self.assertEqual(pending["training_review"]["status"], "needs_update")
        self.assertEqual(pending["next_step"], training_item["next_step"])
        self.assertNotIn("training_review", training_item)
        self.assertLess(prompt.index(FOOD_TRADEOFF_HEADING), prompt.index("当前调配表"))
        self.assertEqual(shown["food"]["gather_targets"], [dict(kind="berries", target="B50", remaining=100)])
        self.assertEqual(shown["food"]["remaining_trends"]["B50"]["readings"],
                         [dict(game_s=100, remaining=100), dict(game_s=110, remaining=100)])
        self.assertEqual(shown["food"]["hunt_with_retaliation_risk"],
                         [dict(kind="hunt", target="D51", remaining=340, life_state="alive", can_retaliate=True)])
        self.assertEqual(shown["food"]["open_farms"], [])
        self.assertEqual(shown["wood"]["farm"]["wood_cost"], 63)
        self.assertEqual(shown["wood"]["farm"]["build_options"], [dict(action="build", building="farm", site="T40")])
        self.assertEqual(shown["wood"]["lumber_camp"]["wood_cost"], 104)
        self.assertEqual(shown["wood"]["wood_shortfall_for_farm_and_camp"], 47)
        self.assertEqual(shown["training"]["accepted_pending_births_at_least"], 2)
        self.assertEqual(shown["training"]["task_births"]["villagers"]["remaining_after_accepted_orders"], 0)
        self.assertEqual(shown["training"]["villager_food_cost"], 47)
        self.assertEqual(shown["training"]["reassign_worker_ids_by_resource"], {"wood": [1]})
        self.assertIn("比较调现有人手和再出村", lines[heading + 2])
        self.assertIn("review_if", lines[heading + 2])
        self.assertNotIn(FOOD_TRANSITION_EXPERIENCE, cards)
        self.assertNotIn(load_economy_knowledge()[FOOD_TRANSITION_EXPERIENCE], prompt)

    def test_model_objectives_share_the_task_prompt_and_queue_progress(self):
        workers = [entity(ident, position=(25, 26, 0)) for ident in range(1, 5)]
        center = entity(40, "town_center", position=(25, 25, 0))
        mill = dict(entity(50, "mill", position=(28, 25, 0)), build_points=10, required_points=35,
                    hit_points=200, max_hit_points=600)
        before = replace(sample(100, center, *workers, food=520), created=4, population=5, cap=6)
        observed = replace(sample(110, center, mill, *workers, food=311), created=4, population=5, cap=6,
                           camera=(25, 25, 0))
        samples = [before, observed]
        commands = [dict(action="train", target=40, code=2, game_s=second, turn=turn, sequence=turn)
                    for turn, second in enumerate((102, 104), 1)]
        items, feedback = update_pending_items(
            dict(pending_items=[dict(status="active", purpose="准备升封建", next_step="续建磨坊并采食",
                                     objectives=dict(buildings={"mill": 1, "barracks": 1},
                                                     villagers=6, stockpile={"food": 500}))]),
            {}, (), turn=4,
        )
        self.assertEqual(feedback[0]["status"], "applied")
        ident, = items
        items, feedback = update_pending_items(
            dict(action="observe", objectives={"villagers": 12}), items, (), turn=5,
        )
        view = observe_turn(observed, Image.new("RGB", (1616, 909)), samples, (), commands,
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, samples, commands, (), {}, None, post_feudal=False)
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            prompt, _, _, _ = prepare_opening_prompt(
                view, context, {}, commands, None, action_failures=(), auto_scout_result=None,
                resource_views=(), pending_site_review=None, last_model_choice=None, post_feudal=False,
                log=log, turn=6, samples=samples, pending_items=items, pending_feedback=feedback,
            )
            recorded = json.loads(log.read_text(encoding="utf-8"))
        shown = json.loads(next(line for line in prompt.splitlines() if line.startswith('{"task_progress":')))
        progress = shown["task_progress"]
        self.assertEqual(progress["objective_source"], "model")
        self.assertEqual(recorded["task_progress"], progress)
        updates = next(line for line in prompt.splitlines() if line.startswith("待办更新结果："))
        self.assertIn("pending_items[i].objectives", updates)
        self.assertIn('"correction"', updates)
        tasks = progress["tasks"]
        self.assertEqual(len(tasks), 4)
        self.assertEqual(tasks[f"{ident}/build/mill"]["in_construction"], 1)
        self.assertFalse(tasks[f"{ident}/build/mill"]["complete"])
        food = tasks[f"{ident}/stockpile/food"]
        self.assertEqual((food["current"], food["target"], food["complete"]), (311, 500, False))
        training = shown["task_training_progress"][f"{ident}/villagers"]
        self.assertEqual((training["villagers_alive"], training["births_still_needed"],
                          training["remaining_after_accepted_orders"]), (4, 2, 0))
        self.assertFalse(tasks[f"{ident}/villagers"]["complete"])
        self.assertNotIn("train", [action.get("operation") for action in shown["task_actions"]])
        self.assertIn(dict(action="continue_build", subject="mill", target="M50", tasks=[f"{ident}/build/mill"]),
                      shown["task_actions"])
        self.assertIn("至少还缺 1 个空位", prompt)

    def test_food_tradeoff_excludes_a_lumber_camp_that_already_has_a_foundation(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        worker = entity(11, position=(35, 36, 0))
        for points, state in ((15, "under_construction"), (35, "completed")):
            with self.subTest(state=state):
                camp = dict(entity(51, "lumber_camp", position=(29, 32, 0)), build_points=points,
                            required_points=35, hit_points=200, max_hit_points=600)
                snapshot = replace(sample(110, center, worker, camp, wood=95, food=160),
                                   farm_available=True, camera=(35, 35, 0), age=0)
                view = observe_turn(snapshot, Image.new("RGB", (1616, 909)), (), (), (),
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
                with TemporaryDirectory() as tmp:
                    log = Path(tmp) / "actions.jsonl"
                    prepare_opening_prompt(view, context, {}, (), None, action_failures=(), auto_scout_result=None,
                                           resource_views=(), pending_site_review=None, last_model_choice=None,
                                           post_feudal=False, log=log, turn=3, task_profile=EARLY_ECONOMY)
                    budget = json.loads(log.read_text(encoding="utf-8"))["food_tradeoffs"]["wood"]
                self.assertEqual(budget["lumber_camp"], {"state": state})
                self.assertNotIn("wood_shortfall_for_farm_and_camp", budget)
                self.assertEqual(budget["farm"]["wood_after_one_if_built"], 35)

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
        self.assertEqual(jobs[1], dict(kind="farm", target="P30", source_id=30, resource="food",
                                       phase="returning_to_dropoff", dropoff_id=40, carrying={"food": 6},
                                       source_status="farm_target_confirmed", farm_would_open_if_reassigned=True))
        self.assertEqual(jobs[2], dict(kind="livestock", target="F60", source_id=60, resource="food",
                                       phase="returning_to_dropoff", dropoff_id=40, carrying={"food": 9},
                                       source_status="source_unconfirmed",
                                       last_seen_source=dict(game_s=100, kind="livestock", target="F60", remaining=32)))
        context = describe_feudal_turn(view, [prior, current], (), (), {}, None, post_feudal=False)
        self.assertEqual(context.allocation["resources"]["food"]["worker_source_status"], {"returning_to_dropoff": [1, 2]})
        item = dict(status="active", purpose="核对交粮", next_step="决定是否改派",
                    staffing_intent=dict(expected_resource="food", actors=[1, 2]))
        pending = pending_item_view(item, (), snapshot=current, allocation=context.allocation, jobs=view.worker_jobs)
        rows = pending["staffing_intent_review"]["current_jobs"]
        self.assertEqual([(row["target_id"], row["phase"], row["dropoff_id"]) for row in rows],
                         [(30, "returning_to_dropoff", 40), (60, "returning_to_dropoff", 40)])

    def test_unknown_remaining_is_distinct_from_depletion_in_both_worker_views(self):
        worker = entity(11, target=20, action=609)
        image = Image.new("RGB", (800, 600))
        for amount, source_state, self_phase in ((-1, "source_unconfirmed", "source_unconfirmed"),
                                                  (0, "target_depleted", "depleted")):
            with self.subTest(amount=amount):
                current = sample(101, worker, entity(20, "berries", food=amount))
                view = observe_turn(current, image, (), (), (), feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
                self.assertEqual(view.worker_jobs[11]["phase"], self_phase)
                self.assertEqual(context.allocation["resources"]["food"]["worker_source_status"], {source_state: [11]})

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
        self.assertEqual(move["food_workers_delta_if_assigned"], 0)
        self.assertIsNone(move["previous_jobs"][0]["remaining"])
        first_receipt = dict(turn=9, work_reassignment=vacancy)
        self.assertEqual(accepted_reassignment(move, [first_receipt], 9)["batch_accepted_expected_vacancy_delta"], 1)
        self.assertEqual(accepted_reassignment(move, [first_receipt], 10)["batch_accepted_expected_vacancy_delta"], 0)

    def test_farm_staffing_choices_account_for_a_builder_queued_to_leave(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        old = dict(farm(50), position=(39.5, 35.5, 0))
        empty = dict(farm(51), position=(43.5, 35.5, 0))
        farmer = entity(11, target=50, action=609, position=(40, 35, 0))
        tree = entity(60, "wood", wood=100, position=(35, 41, 0))
        woodcutter = entity(12, target=60, action=603, position=(36, 40, 0))
        idle = entity(13, position=(37, 35, 0))
        unknown = entity(14, target=99, action=603, position=(36, 38, 0))
        before = replace(sample(100, center, old, empty, farmer, tree, woodcutter, idle, unknown),
                         farm_available=True, camera=(35, 35, 0))
        image = Image.new("RGB", (1616, 909))
        view = observe_turn(before, image, (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        staffing = context.allocation["staffing"]
        self.assertEqual(staffing["open_farm_ids"], ["P51"])
        choices = staffing["farm_jobs"]["staffing_choices"]
        self.assertEqual(choices["food"], dict(worker_ids=[11], food_workers_delta_if_assigned=0))
        self.assertEqual(choices["wood"], dict(worker_ids=[12], food_workers_delta_if_assigned=1))
        self.assertEqual(choices["idle"], dict(worker_ids=[13], food_workers_delta_if_assigned=1))
        self.assertEqual(choices["unknown"], dict(worker_ids=[14], food_workers_delta_if_assigned=None))
        for actor, reassign in ((12, True), (13, False), (14, True)):
            gather = dict(action="gather", resource="farm", target=51, actors=[actor], reassign=reassign)
            effect = reassignment_review(gather, before, before, (before,))
            self.assertEqual(effect["food_workers_delta_if_assigned"], 1 if actor != 14 else None)

        build = dict(action="build", building="farm", target=50, actors=[12], reassign=True, point=[39.5, 41.5],
                     turn=8, sequence=1, action_id="8.1", game_s=101)
        build["work_reassignment"] = reassignment_review(build, before, before, (before,))
        queued = dict(action="gather", resource="wood", target=60, actors=[12], queue=True, queue_after="8.1",
                      queue_foundation_id=52, turn=8, sequence=2, action_id="8.2", game_s=103)
        foundation = dict(farm(52), position=(39.5, 41.5, 0), build_points=5, hit_points=160)
        builder = dict(woodcutter, target=52, action=602, order=702)
        current = replace(before, game_s=104, entities={**before.entities, 12: builder, 52: foundation})
        view = observe_turn(current, image, (before,), (), (build, queued), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (before,), (build, queued), (), {}, None, post_feudal=False)
        entry, = context.allocation["staffing"]["farm_jobs"]["recent_builds"]
        self.assertEqual(entry["assignment"], "under_construction")
        self.assertEqual(entry["work_reassignment"]["food_workers_delta_if_assigned"], 1)
        self.assertEqual(entry["work_reassignment"]["food_workers_delta_while_building"], 0)
        self.assertEqual(entry["queued_followup"], dict(action_id="8.2", resource="wood", target=60,
                                                       needs_worker_if_builder_moves=True,
                                                       food_workers_delta_if_followup_runs=0))

    def test_farm_build_keeps_original_job_through_construction_and_refill(self):
        old = farm(50)
        other = dict(farm(51), position=(9.5, 4.5, 0))
        builder = entity(11, target=50, action=609)
        peer = entity(12, target=51, action=609)
        before = sample(100, old, other, builder, peer)
        order = dict(action="build", building="farm", target=50, actors=[11], reassign=True,
                     point=[5.5, 9.5], turn=8, sequence=1, action_id="8.1", game_s=101)
        review = reassignment_review(order, before, before, (before,))
        self.assertEqual(review["previous_jobs"][0]["target"], "P50")
        self.assertEqual(review["farms_vacated_if_applied"], [50])
        self.assertEqual(review["food_workers_before"], 2)
        accepted = dict(order, work_reassignment=accepted_reassignment(review, [], 8))
        new = dict(farm(52), position=(5.5, 9.5, 0))
        working = dict(builder, target=52, action=609)
        construction = sample(103, old, other, peer, dict(builder, target=52, action=602, order=702),
                              dict(new, build_points=3, hit_points=96))
        completed = sample(118, old, other, peer, working, new)
        refilled = sample(121, old, other, peer, working, new, entity(13, target=50, action=609))
        image = Image.new("RGB", (1616, 909))
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            for current, samples, state, old_state, net, command in (
                (construction, (before,), "foundation_seen", "open", -1, accepted),
                (completed, (before, construction), "completed", "open", 0, order),
                (refilled, (before, construction, completed), "completed", "occupied", 1, accepted),
            ):
                with self.subTest(game_s=current.game_s):
                    commands = (command,)
                    view = observe_turn(current, image, samples, (), commands, feudal_trial=True, map_actions=True)
                    context = describe_feudal_turn(view, samples, commands, (), {}, None, post_feudal=False)
                    item = dict(status="active", purpose="补粮", next_step="核实农田",
                                last_action=dict(action_id="8.1", status="accepted"))
                    prompt = prepare_opening_prompt(
                        view, context, {}, commands, None, action_failures=(), auto_scout_result=None,
                        resource_views=(), pending_site_review=None,
                        last_model_choice=None, post_feudal=False, log=log, turn=9, samples=samples,
                        pending_items={"todo-5-1": item})[0]
                    economy = json.loads(next(line.split("：", 1)[1] for line in prompt.splitlines()
                                              if line.startswith("当前调配表：")))
                    build, = economy["staffing"]["farm_jobs"]["recent_builds"]
                    feedback = build["work_reassignment"]
                    self.assertEqual((build["state"], build["builder_id"], build["structure_id"]), (state, 11, 52))
                    self.assertEqual(feedback["current_farm_states"], {"50": old_state})
                    self.assertEqual(feedback["food_workers_net_change"], net)
                    self.assertEqual(prompt.count('"work_reassignment":'), 1)
                    pending, = json.loads(next(line.partition("：")[2] for line in prompt.splitlines()
                                              if line.startswith("你提出的未完成事项：")))
                    self.assertEqual(pending["status"], "active")
                    self.assertEqual(pending["last_action"]["observed"]["state"], state)

    def test_house_reassignment_reports_vacated_farm_and_camera_to_return(self):
        center = entity(40, "town_center", position=(35, 35, 0))
        old = dict(farm(50), position=(39.5, 35.5, 0))
        worker = entity(11, target=50, action=609, food=8, position=(39.5, 35.5, 0))
        builder = dict(worker, target=51, action=602, order=702)
        house = dict(entity(51, "house", position=(35, 42, 0)), build_points=6,
                     required_points=15, hit_points=200, max_hit_points=550)
        before = replace(sample(100, center, old, worker), camera=(35, 35, 0), farm_available=True)
        after = replace(sample(103, center, old, builder, house), camera=(56, 36, 0), farm_available=True)
        request = dict(action="build", building="house", point=[35, 42], actors=[11], reassign=True)
        order = dict(parse_decision(request, before.entities, map_actions=True, feudal=True),
                     turn=8, sequence=1, game_s=101)
        observed = reassignment_review(order, before, before, [before])
        self.assertEqual((observed["farms_vacated_if_applied"], observed["food_workers_before"]), ([50], 1))
        receipt = dict(turn=8, sequence=1, game_s=101, action="build", receipt_status="accepted",
                       delivery="sent", effect="awaiting_build_observation")
        idle = entity(12)
        after = replace(after, entities={**after.entities, 12: idle})
        image = Image.new("RGB", (1616, 909))
        for current in (after, replace(after, game_s=110, camera=(35, 35, 0))):
            view = observe_turn(current, image, [before], (), [order], feudal_trial=True, map_actions=True)
            context = describe_feudal_turn(view, [before], [order], (), {}, None, post_feudal=False)
            feedback, = observed_action_feedback(view, context, [order], [receipt], samples=[before])
            result = feedback["details"]["work_reassignment"]
            self.assertEqual(result["current_farm_states"], {50: "open"})
            self.assertEqual((result["food_workers_before"], result["food_workers_now"]), (1, 0))
            jobs = context.allocation["staffing"]["farm_jobs"]
            build = jobs["new_farm"]
            if current is after:
                self.assertEqual(context.farm_targets, ())
                self.assertEqual(build["dropoff_sites"], [])
                self.assertEqual(build["sites_to_recheck"][0]["site"], "T40")
                self.assertEqual(jobs["open_farms_to_recheck"][0]["site"], "P50")
                for site in (build["sites_to_recheck"][0], jobs["open_farms_to_recheck"][0]):
                    camera = parse_decision(site["camera_action"], view.targets, map_actions=True, feudal=True)
                    self.assertEqual(map_command(camera, current, current, image.size), 4)
                with self.assertRaises(ActionCheckError) as rejected:
                    parse_decision(dict(action="gather", target="P50", actors=[12]), view.targets, feudal=True,
                                   farm_targets=context.farm_targets, farm_states=view.farm_states)
                self.assertEqual(rejected.exception.reason_code, "farm_outside_view")
            else:
                self.assertEqual(context.farm_targets, ("P50",))
                self.assertEqual(build["dropoff_sites"], ["T40"])
                self.assertNotIn("open_farms_to_recheck", jobs)
                self.assertNotIn("sites_to_recheck", build)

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
                collector.wait.return_value = replace(before, game_s=101, receipt=dict(
                    sequence=1, verb=5, target=50, code=receipt_code, game_s=101))
                feedback, commands = Mock(), []
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish"):
                    dispatch_command(out, collector, 1, 5, dict(decision), view, turn=9, log=out / "actions.jsonl",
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
