import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.observation.food_tradeoffs import FOOD_TRADEOFF_HEADING
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import (
    PENDING_ITEMS_SCHEMA, keep_food_recovery_work, pending_item_view, review_pending_items, update_pending_items,
)
from aoe2_pilot.adapters.aoe2.xs.observation.production import PRODUCTION_SUMMARY_HEADING
from aoe2_pilot.adapters.aoe2.xs.observation.staffing_balance import staffing_balance_context, staffing_plan_context
from aoe2_pilot.adapters.aoe2.xs.observation.staffing_review import StaffingReview
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import read_task_panel, task_instructions
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import (
    describe_feudal_turn, observe_turn, prepare_opening_prompt,
)
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import age_research_costs, feudal_prompt, opening_instructions, opening_tool_instructions
from aoe2_pilot.adapters.aoe2.xs.trials.records import pending_items_history, staffing_review_history
from aoe2_pilot.core.model import ModelError
from xs_fixtures import entity, sample


def allocation(*, food_workers=(), targets=(), idle=(), pending=0):
    return dict(
        resources={"food": dict(worker_ids=list(food_workers), workers=len(food_workers),
                                current_targets=list(targets))},
        resource_report={"food": {"sites": []}},
        staffing=dict(idle_ids=list(idle), stalled_ids=[], pending_births_at_least=pending,
                      centers_with_unknown_pending_births=[], current_gather_targets={"food": list(targets)},
                      open_farm_ids=[]),
    )


class StaffingReviewTests(unittest.TestCase):
    def test_targets_are_explicit_absolute_counts_and_invalid_edits_keep_the_plan(self):
        tracker = StaffingReview()
        targets = dict(food=9, wood=3, gold=2, stone=0)
        self.assertIsNone(tracker.update_targets(dict(action="observe"), 1))
        self.assertIsNone(tracker.staffing_plan)
        change = tracker.update_targets(dict(action="batch", staffing_targets=targets), 2)
        self.assertEqual(change["staffing_plan"], dict(set_turn=2, targets=targets))
        for invalid in ([], {"food": 1}, dict(targets, extra=1), dict(targets, wood=-1),
                        dict(targets, gold=True), dict(targets, food=1.5), dict(targets, stone="2")):
            result = tracker.update_targets(dict(staffing_targets=invalid), 3)
            self.assertEqual(result["status"], "invalid")
        for key in ("actions", "pending_items"):
            result = tracker.update_targets({key: [dict(staffing_targets=targets)]}, 4)
            self.assertIn("顶层", result["reason"])
        self.assertIsNone(tracker.update_targets(dict(action="observe"), 5))
        self.assertIsNone(tracker.update_targets(dict(staffing_targets=targets), 6))
        self.assertEqual(tracker.staffing_plan, dict(set_turn=2, targets=targets))
        empty = dict.fromkeys(targets, 0)
        tracker.update_targets(dict(staffing_targets=empty), 7)
        self.assertEqual(tracker.staffing_plan["targets"], empty)
        tracker.update_targets(dict(staffing_targets=None), 8)
        self.assertIsNone(tracker.staffing_plan)

    def test_staffing_plan_distinguishes_returning_unseen_and_depleted_work(self):
        state = allocation(pending=2, idle=[16])
        state["resources"] = {
            "food": dict(workers=2, worker_ids=[11, 12], worker_source_status={
                "returning_to_dropoff": [11], "source_unconfirmed": [12]}),
            "wood": dict(workers=3, worker_ids=[13, 14, 15], worker_source_status={
                "target_depleted": [13], "resource_target_confirmed": [14, 15]}),
            "gold": dict(workers=0, worker_ids=[], worker_source_status={}),
            "stone": dict(workers=0, worker_ids=[], worker_source_status={}),
        }
        workers = {ident: entity(ident, action=609, target=22) for ident in (11, 12, 13, 14)}
        workers[16] = entity(16)
        plan = dict(set_turn=3, targets=dict(food=5, wood=1, gold=1, stone=0))
        block = staffing_plan_context(plan, dict(total=6, idle_ids=[16], other_or_unknown=0), state, workers)
        self.assertEqual((block["target_total"], block["villagers_present"], block["pending_births_at_least"]),
                         (7, 6, 2))
        self.assertEqual(block["resources"]["food"], dict(target=5, assigned=2, gap=3, source_unconfirmed=1,
                                                         jobs=dict(gather_targets=[], open_farm_ids=[])))
        self.assertEqual(block["resources"]["wood"], dict(target=1, assigned=2, gap=-1, depleted_excluded=[13],
                                                         reassignable_ids=[14]))
        self.assertEqual(block["resources"]["gold"]["gap"], 1)
        self.assertEqual(block["resources"]["stone"]["gap"], 0)

    def test_resume_uses_the_latest_target_change_even_before_another_observation(self):
        tracker = StaffingReview()
        events = [dict(staffing_review_state={"jobs": {}})]
        for turn, targets in enumerate((dict(food=3, wood=2, gold=0, stone=0),
                                        dict(food=5, wood=1, gold=0, stone=1), None), 1):
            change = tracker.update_targets(dict(staffing_targets=targets), turn)
            events.append(dict(event="staffing_targets", **change))
            state, _ = staffing_review_history(json.loads(json.dumps(events)))
            self.assertEqual(StaffingReview(state).staffing_plan, tracker.staffing_plan)
            if turn == 2:
                events.append(dict(staffing_review_state=tracker.state()))
                self.assertEqual(StaffingReview(staffing_review_history(events)[0]).staffing_plan, tracker.staffing_plan)

    def test_rally_recheck_waits_for_changed_needs_and_is_delivered_once(self):
        center = entity(10, "town_center")
        low = replace(sample(30, center, wood=15), farm_available=True)
        state = allocation()
        state["comparison"] = {"resources": {
            "wood": dict(stock=15), "food": dict(stock=50, stockpile_target=500, stockpile_shortfall=450),
        }}
        rally = dict(id=10, tag="T10", game_readback=(20, 20, 31), accepted_pending_birth_at_least=1,
                     new_villager_assignment=dict(action="gather", resource="wood", target="W31"))
        tracker = StaffingReview()
        self.assertNotIn("rally_recheck", tracker.observe(low, state, {}, (), turn=1, rallies=[rally]))

        enough = replace(low, game_s=40, wood=75)
        state["comparison"]["resources"]["wood"]["stock"] = 75
        notice, = tracker.observe(enough, state, {}, (), turn=2, rallies=[rally])["rally_recheck"]
        self.assertEqual(notice["shortages"], [dict(resource="food", stock=50, shortfall=450)])
        self.assertEqual(notice["coverage"], dict(stock=75, demand="not_observed"))

        restored = StaffingReview(json.loads(json.dumps(tracker.state())))
        no_births = dict(rally, accepted_pending_birth_at_least=0)
        self.assertNotIn("rally_recheck", restored.observe(replace(enough, game_s=50), state, {}, (),
                                                           turn=3, rallies=[no_births]))
        state["comparison"]["resources"]["food"].update(stock=60, stockpile_shortfall=440)
        retry, = restored.observe(replace(enough, game_s=60), state, {}, (), turn=4, rallies=[rally])["rally_recheck"]
        self.assertEqual(retry["notice_ids"], notice["notice_ids"])
        self.assertEqual(retry["shortages"][0]["shortfall"], 440)
        self.assertEqual(restored.acknowledge(), notice["notice_ids"])
        self.assertNotIn("rally_recheck", restored.observe(replace(enough, game_s=70), state, {}, (),
                                                           turn=5, rallies=[rally]))

        state["comparison"]["resources"]["gold"] = dict(stock=0, known_plan_cost=200, known_plan_shortfall=200)
        next_notice, = restored.observe(replace(enough, game_s=80), state, {}, (), turn=6,
                                        rallies=[rally])["rally_recheck"]
        self.assertEqual([row["resource"] for row in next_notice["shortages"]], ["food", "gold"])
        regroup = dict(rally, game_readback=(20, 20, 0),
                       new_villager_assignment=dict(action="move", point=[20, 20]))
        self.assertNotIn("rally_recheck", restored.observe(replace(enough, game_s=90), state, {}, (),
                                                           turn=7, rallies=[regroup]))

    def test_staffing_balance_includes_existing_workers_for_all_four_resources(self):
        actors = list(range(11, 19))
        workers = [entity(ident, action=609, target=21) for ident in actors]
        snapshot = sample(300, *workers, entity(19, action=602), entity(20))
        resources = ("food", "wood", "gold", "stone")
        for index, stocked in enumerate(resources):
            gap = resources[index - 1]
            with self.subTest(covered=stocked, shortage=gap):
                state = allocation()
                for resource in resources:
                    state["resources"][resource] = dict(worker_ids=[], workers=0, current_targets=[])
                state["resources"][stocked].update(worker_ids=[*actors, 19], workers=len(actors) + 1)
                state["resources"][gap].update(current_targets=["current", "rejected"],
                                               recently_rejected_targets=["rejected"])
                recheck = dict(action="camera", site=f"{gap}-1")
                state["resource_report"][gap] = dict(sites=[dict(camera_action=recheck)])
                state["comparison"] = dict(window_game_s=180, resources={
                    stocked: dict(stock=250, known_plan_cost=100, confirmed_spending=400,
                                  orders_without_confirmed_cost={"build": 1}),
                    gap: dict(stock=20, stockpile_target=100, stockpile_shortfall=80),
                })
                tracker = StaffingReview()
                self.assertFalse(tracker.observe(snapshot, state, {}, (), turn=1))
                later = replace(snapshot, game_s=450)
                self.assertFalse(tracker.observe(later, state, {}, (), turn=50))
                result = staffing_balance_context(later, state, later.entities)
                self.assertEqual(set(result["worker_counts"]), set(resources))
                self.assertEqual(result["worker_counts"][stocked], len(actors) + 1)
                self.assertEqual(result["idle_worker_ids"], [20])
                coverage = result["covered_resources"][stocked]
                self.assertEqual(coverage["coverage"], {"stock": 250, "known_plan_cost": 100})
                self.assertEqual(coverage["reassign_worker_ids"], actors)
                self.assertEqual(coverage["orders_without_confirmed_cost"], {"build": 1})
                shortage, = result["shortages"]
                self.assertEqual((shortage["resource"], shortage["shortfall"]), (gap, 80))
                self.assertEqual(shortage["current_target_examples"], ["current"])
                self.assertEqual(shortage["recheck_actions"], [recheck])
                state["comparison"]["resources"][gap].update(stock=100, stockpile_shortfall=0)
                self.assertIsNone(staffing_balance_context(later, state, later.entities))

    def test_normal_and_task_prompts_share_observation_and_tool_instructions(self):
        center = entity(99, "town_center", position=(20, 20, 0))
        wood = entity(31, "wood", wood=100, position=(22, 21, 0))
        lumberjack = entity(11, action=609, target=31, position=(21, 21, 0))
        worker = entity(12, position=(20, 21, 0))
        gold = entity(32, "gold", wood=800, position=(21, 19, 0))
        snapshot = replace(sample(20, center, wood, lumberjack, worker, gold),
                           camera=(20, 20, 0), age=0, feudal_state=0, farm_available=True,
                           rally_points={99: (22, 21, 31)})
        samples = [snapshot]
        view = observe_turn(snapshot, Image.new("RGB", (1200, 675)), samples, (), (),
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, samples, (), (), {}, None, post_feudal=False)
        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=[dict(text="已囤积 50/500 食物。", checked=False)]),
                                snapshot.game_s)
        with TemporaryDirectory() as tmp:
            def prepare(profile):
                tracker = StaffingReview()
                tracker.update_targets(dict(staffing_targets=dict(food=2, wood=0, gold=0, stone=0)), 1)
                return prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None,
                    post_feudal=False, log=Path(tmp) / "actions.jsonl", turn=2, samples=samples, task_profile=profile,
                    staffing_review=tracker,
                    task_panel=panel if profile is not None else None,
                )

            normal, normal_views, normal_cards, _ = prepare(None)
            lesson, lesson_views, lesson_cards, _ = prepare(EARLY_ECONOMY)

        self.assertEqual((normal_views, normal_cards), (lesson_views, lesson_cards))
        for instructions in (opening_instructions(), task_instructions(EARLY_ECONOMY)):
            self.assertTrue(instructions.endswith(opening_tool_instructions()))
            self.assertIn("staffing_targets", instructions)
            self.assertIn("assign_farms", instructions)
            self.assertIn("staffing_change", instructions)
        task_line = next(line for line in lesson.splitlines() if line.startswith('{"task_progress":'))
        self.assertEqual(set(json.loads(task_line)), {"task_progress", "task_training_progress", "task_actions"})

        def section(prompt, heading):
            return json.loads(next(line[len(heading):] for line in prompt.splitlines() if line.startswith(heading)))

        for heading in ("当前状态：", "当前对象：", "交付点比较："):
            self.assertEqual(section(normal, heading), section(lesson, heading))
        normal_economy = section(normal, "当前调配表：")
        lesson_economy = section(lesson, "当前调配表：")
        blocks = [economy.pop("staffing_balance") for economy in (normal_economy, lesson_economy)]
        self.assertEqual(normal_economy, lesson_economy)
        self.assertIn("G32", lesson_economy["resources"]["gold"]["current_targets"])
        for prompt in (normal, lesson):
            plan = section(prompt, "资源与岗位对照：")["staffing_plan"]
            self.assertEqual(plan["resources"]["food"]["gap"], 2)
            jobs = plan["resources"]["food"]["jobs"]
            self.assertEqual(jobs["new_farm"]["affordable_by_wood"], 2)
            self.assertEqual(jobs["new_farm"]["dropoff_sites"], ["T99"])
            self.assertEqual(jobs["farm_candidates"]["wood"], dict(worker_ids=[11], food_workers_delta_if_assigned=1))
            self.assertEqual(jobs["farm_candidates"]["idle"]["worker_ids"], [12])
            self.assertEqual(plan["resources"]["wood"]["reassignable_ids"], [11])
            self.assertEqual(plan["idle_ids"], [12])
            _, summary = prompt.split(PRODUCTION_SUMMARY_HEADING + "\n", 1)
            rally = next(line for line in summary.splitlines() if line.startswith('{"production_rallies"'))
            production = json.loads(rally)
            self.assertEqual(prompt.count('"production_rallies"'), 1)
            self.assertEqual(production["production_rallies"][0]["new_villager_assignment"],
                             dict(action="gather", resource="wood", target="W31"))
            self.assertEqual(production["available_villager_jobs"]["gather_targets"]["gold"], ["G32"])
            self.assertIn("T99", [farm["site"] for farm in production["available_villager_jobs"]["farm_builds"]])
        for block in blocks:
            self.assertEqual(block["covered_resources"]["wood"], dict(
                coverage=dict(stock=150, demand="not_observed"), reassign_worker_ids=[11]))
            self.assertEqual(block["idle_worker_ids"], [12])
            food_gap, = block["shortages"]
            self.assertEqual(food_gap["shortfall"], 450)
            self.assertEqual(food_gap["farm_builds"], [dict(action="build", building="farm", site="T99")])
        self.assertEqual(blocks[1]["shortages"][0]["stockpile_target"], 500)

    def test_stocked_dispatch_compares_costs_and_shortages_for_each_resource(self):
        current = sample(10, entity(11), entity(12))
        stocks = ("food", "wood", "gold", "stone")
        for index, stock in enumerate(stocks):
            gap = stocks[index - 1]
            with self.subTest(covered=stock, shortage=gap):
                state = allocation()
                state["resources"][stock] = dict(worker_ids=[], workers=0, current_targets=[])
                state["resources"][gap] = dict(worker_ids=[], workers=0, current_targets=["fresh"])
                state["resource_report"][gap] = {"sites": [{"camera_action": {"action": "camera", "site": f"{gap}-1"}}]}
                state["comparison"] = dict(window_game_s=180, resources={
                    stock: dict(stock=250, confirmed_spending=350),
                    gap: dict(stock=20, known_plan_cost=100, known_plan_shortfall=80),
                })
                tracker = StaffingReview()
                tracker.observe(current, state, {}, (), turn=1)
                action = dict(turn=1, action="gather", receipt_status="accepted", resource=stock, actors=[11])
                tracker.observe(replace(current, game_s=20), state, {}, [action], turn=2)
                tracker.acknowledge()
                state["resources"][stock]["worker_ids"] = [11]
                state["resources"][stock]["workers"] = 1
                state["resources"][stock]["worker_source_status"] = {"target_depleted": [11], "source_unconfirmed": [13]}
                result = tracker.observe(replace(current, game_s=30), state, {}, [dict(action, turn=2, actors=[12])],
                                         turn=3)
                reminder, = result["stocked_dispatches"]
                self.assertEqual((reminder["resource"], reminder["actors"]), (stock, [11, 12]))
                self.assertEqual(reminder["dispatch_turns"], [1, 2])
                self.assertEqual(reminder["observed_resource_assignment_ids"], [11])
                self.assertEqual(reminder["worker_source_status"], {"target_depleted": [11]})
                self.assertEqual(reminder["coverage"], {"stock": 250, "demand": "not_observed"})
                shortage, = reminder["shortages"]
                self.assertEqual((shortage["resource"], shortage["shortfall"]), (gap, 80))
                self.assertEqual(shortage["current_target_examples"], ["fresh"])
                self.assertEqual(shortage["recheck_actions"], [{"action": "camera", "site": f"{gap}-1"}])

    def test_group_review_counts_accepted_workers_and_deduplicates_a_delivered_cohort(self):
        tracker = StaffingReview()
        current = sample(10, entity(11), entity(12), entity(13), entity(99, "town_center"))
        current = replace(current, farm_available=True)
        state = allocation()
        state["resources"]["wood"] = dict(worker_ids=[], workers=0, current_targets=["W21"])
        state["comparison"] = dict(window_game_s=180, resources={
            "wood": dict(stock=150, known_plan_cost=80, confirmed_spending=100),
            "food": dict(stock=50, known_plan_cost=500, known_plan_shortfall=450),
        })
        tracker.observe(current, state, {}, (), turn=1)
        action = dict(turn=1, action="gather", receipt_status="accepted", resource="wood", actors=[11])
        rejected = dict(action, receipt_status="rejected", actors=[12])
        first, = tracker.observe(replace(current, game_s=20), state, {}, [action, rejected], turn=2)["stocked_dispatches"]
        self.assertEqual(first["actors"], [11])
        tracker.acknowledge()
        group = [dict(action, turn=2, actors=[actor]) for actor in (11, 12)]
        review = tracker.observe(replace(current, game_s=30), state, {}, group, turn=3)["stocked_dispatches"][0]
        self.assertEqual(review["actors"], [11, 12])
        self.assertEqual(review["shortages"][0]["farm_construction_option"], {"wood_cost": 60, "dropoffs": ["T99"]})
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        retry = tracker.observe(replace(current, game_s=40), state, {}, (), turn=4)["stocked_dispatches"][0]
        self.assertEqual(retry["notice_ids"], review["notice_ids"])
        tracker.acknowledge()
        self.assertFalse(tracker.observe(replace(current, game_s=50), state, {},
                                         [dict(action, turn=4, actors=[12, 11])], turn=5))
        new_group = dict(action, turn=5, actors=[11, 12, 13])
        self.assertEqual(tracker.observe(replace(current, game_s=60), state, {}, [new_group],
                                         turn=6)["stocked_dispatches"][0]["actors"], [11, 12, 13])
        state["comparison"]["resources"]["food"]["known_plan_shortfall"] = 0
        self.assertFalse(tracker.observe(replace(current, game_s=70), state, {}, (), turn=7))

    def test_recent_dispatches_use_latest_accepted_destination_and_expire(self):
        tracker = StaffingReview()
        current = sample(10, entity(11), entity(12), entity(13))
        state = allocation()
        for stock in ("wood", "gold"):
            state["resources"][stock] = dict(worker_ids=[], workers=0, current_targets=[])
        state["comparison"] = dict(window_game_s=180, resources={
            "wood": dict(stock=250, confirmed_spending=100), "gold": dict(stock=400, known_plan_cost=200),
            "food": dict(stock=50, known_plan_cost=800, known_plan_shortfall=750),
        })
        tracker.observe(current, state, {}, (), turn=1)
        action = dict(turn=1, action="gather", receipt_status="accepted", resource="wood", actors=[11, 12])
        tracker.observe(current, state, {}, [action], turn=2)
        tracker.acknowledge()
        orders = [dict(action, turn=2, resource=stock, actors=[actor])
                  for stock, actor in [("wood", 11), ("gold", 11), ("wood", 13)]]
        review = tracker.observe(current, state, {}, orders, turn=3)["stocked_dispatches"]
        self.assertEqual({row["resource"]: row["actors"] for row in review}, {"wood": [12, 13], "gold": [11]})
        tracker.acknowledge()
        self.assertFalse(tracker.observe(current, state, {}, (), turn=6))
        self.assertEqual(tracker.state()["stocked_dispatches"][0]["actors"], [13])
        self.assertFalse(tracker.observe(current, state, {}, (), turn=7))
        self.assertEqual(tracker.state()["recent_dispatches"], {})

    def test_wood_short_for_a_farm_is_not_reported_as_covered(self):
        current = replace(sample(10, entity(11, action=609, target=21), entity(99, "town_center"), wood=49),
                          farm_available=True)
        state = allocation()
        state["resources"]["wood"] = dict(worker_ids=[11], workers=1, current_targets=["W21"])
        state["comparison"] = dict(window_game_s=180, resources={
            "wood": dict(stock=49, confirmed_spending=25),
            "food": dict(stock=640, known_plan_cost=800, known_plan_shortfall=160),
        })
        tracker = StaffingReview()
        tracker.observe(current, state, {}, (), turn=124)
        action = dict(turn=124, action="gather", receipt_status="accepted", resource="wood", actors=[11])
        self.assertNotIn("stocked_dispatches", tracker.observe(current, state, {}, [action], turn=125))
        self.assertIsNone(staffing_balance_context(current, state, current.entities))

    def test_unknown_or_uncovered_upcoming_costs_do_not_trigger_group_review(self):
        current = sample(10, entity(11), entity(12))
        for wood in (dict(stock=0), dict(stock=150, confirmed_spending=0, orders_without_confirmed_cost={"build": 1}),
                     dict(stock=None, confirmed_spending=50),
                     dict(stock=150, known_plan_cost=200, confirmed_spending=50)):
            with self.subTest(wood=wood):
                state = allocation()
                state["comparison"] = dict(window_game_s=180, resources={
                    "wood": wood, "food": dict(stock=50, known_plan_cost=500, known_plan_shortfall=450),
                })
                tracker = StaffingReview()
                tracker.observe(current, state, {}, (), turn=1)
                action = dict(turn=1, action="gather", receipt_status="accepted", resource="wood", actors=[11, 12])
                self.assertFalse(tracker.observe(replace(current, game_s=20), state, {}, [action], turn=2))

    def test_reports_positive_stock_without_observed_demand_as_a_reviewable_fact(self):
        current = sample(10, entity(11), entity(12))
        state = allocation()
        state["resources"]["stone"] = dict(worker_ids=[11, 12], workers=2, current_targets=["S21"])
        state["comparison"] = dict(window_game_s=180, resources={
            "stone": dict(stock=380, confirmed_income=63, confirmed_spending=0),
            "food": dict(stock=133, known_plan_cost=800, known_plan_shortfall=667),
        })
        tracker = StaffingReview()
        tracker.observe(current, state, {}, (), turn=76)
        sent = dict(turn=76, action="gather", receipt_status="accepted", resource="stone", actors=[11, 12])
        review, = tracker.observe(replace(current, game_s=20), state, {}, [sent], turn=77)["stocked_dispatches"]
        self.assertEqual(review["coverage"], {"stock": 380, "demand": "not_observed"})
        self.assertEqual(review["shortages"][0]["shortfall"], 667)
        tracker.acknowledge()
        self.assertFalse(tracker.observe(replace(current, game_s=30), state, {}, [sent], turn=78))

    def test_only_unpaid_research_costs_contribute_to_current_shortages(self):
        observed = replace(sample(10), age=0, feudal_state=1, feudal_food_cost=460,
                           castle_state=0, castle_food_cost=780, castle_gold_cost=180)
        current, preparation = age_research_costs(observed, castle_trial=True, post_feudal=False)
        self.assertEqual(current, {"food": 460})
        self.assertEqual(preparation, dict(item="castle", costs={"food": 780, "gold": 180}, unknown_current_costs=()))
        unavailable = replace(observed, feudal_state=-1, feudal_food_cost=None)
        current, preparation = age_research_costs(unavailable, castle_trial=True, post_feudal=False)
        self.assertEqual(current, {})
        self.assertEqual(preparation["unknown_current_costs"], ("food",))
        castle = replace(observed, age=1, castle_state=1)
        self.assertEqual(age_research_costs(castle, castle_trial=True, post_feudal=False),
                         ({"food": 780, "gold": 180}, None))
        for paid in (2, 4):
            feudal_paid = replace(observed, feudal_state=paid, castle_state=0)
            self.assertEqual(age_research_costs(feudal_paid, castle_trial=True, post_feudal=False),
                             ({"food": 780, "gold": 180}, None))
            self.assertEqual(age_research_costs(feudal_paid, castle_trial=False, post_feudal=False), ({}, None))
        for phase in (replace(castle, castle_state=4), replace(castle, castle_state=2)):
            self.assertEqual(age_research_costs(phase, castle_trial=True, post_feudal=False), ({}, None))
        self.assertEqual(age_research_costs(castle, castle_trial=True, post_feudal=True), ({}, None))
        self.assertEqual(age_research_costs(observed, castle_trial=False, post_feudal=False), ({"food": 460}, None))

    def test_opening_prompt_prepares_for_castle_without_double_counting_feudal_food(self):
        center = entity(10, "town_center", position=(25, 25, 0))
        gold = entity(61, "gold", wood=450, position=(29, 26, 0))
        snapshot = replace(sample(20, center, gold, food=510), camera=(25, 25, 0),
                           age=0, feudal_state=1, feudal_food_cost=490, castle_state=0,
                           castle_food_cost=800, castle_gold_cost=200, minerals={"gold": 50})
        view = observe_turn(snapshot, Image.new("RGB", (1616, 909)), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False, castle_trial=True)
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            prompt, _, _, _ = prepare_opening_prompt(
                view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                pending_site_review=None, last_model_choice=None, post_feudal=False,
                castle_trial=True, log=log, turn=1)
        comparison = json.loads(next(line.split("：", 1)[1] for line in prompt.splitlines()
                                     if line.startswith("资源与岗位对照：")))
        self.assertEqual(comparison["resources"]["food"]["known_plan_cost"], 490)
        self.assertNotIn("known_plan_cost", comparison["resources"]["gold"])
        self.assertEqual(comparison["preparation"]["item"], "castle")
        food, gold = (comparison["preparation"]["resources"][kind] for kind in ("food", "gold"))
        self.assertEqual((food["stock_after_current_costs"], food["shortfall_after_current_costs"]), (20, 780))
        self.assertEqual((gold["shortfall_after_current_costs"], gold["current_target_examples"]), (150, ["G61"]))

    def test_unseen_berries_offer_a_recheck_and_farm_options_before_a_staffing_interruption(self):
        tracker = StaffingReview()
        state = allocation(food_workers=[11], targets=["F22"])
        state["staffing"].update(open_farm_ids=[], farm_jobs={
            "new_farm": {"wood_cost": 60, "dropoff_sites": ["T99"]},
        })
        camera = dict(action="camera", site="berries-21")
        site = dict(site="berries-21", resource_kind="berries", state="recheck", known_resources=3,
                    current_target_count=0, current_remaining=None, last_seen_remaining=240,
                    sighting_game_s=[10, 12], camera_action=camera)
        state["resource_report"]["food"]["sites"] = [site]

        options = tracker.food_recovery_options(state, {})
        self.assertEqual(options["current_food_targets"], ["F22"])
        self.assertEqual(options["farm_builds"], [dict(action="build", building="farm", site="T99")])
        self.assertEqual(options["berry_rechecks"], [dict(site="berries-21", last_seen_sources=3,
                                                         last_seen_game_s=12, last_seen_remaining=240,
                                                         state="recheck", current_remaining=None,
                                                         camera_action=camera)])
        self.assertIsNone(tracker.food_recovery)

        site.update(state="visible", current_target_count=1, current_remaining=115)
        state["resources"]["food"]["current_targets"].append("B21")
        self.assertIsNone(tracker.food_recovery_options(state, {}))

    def test_food_recovery_tracks_only_affected_workers_and_rechecks_visible_food_once(self):
        tracker = StaffingReview()
        center = entity(99, "town_center")
        berry = entity(21, "berries", food=20)
        first = entity(11, action=609, target=21)
        second = dict(first, id=12)
        lumberjack = entity(13, action=609, target=31)
        active = sample(10, center, berry, first, second, lumberjack)
        tracker.observe(active, allocation(food_workers=[11, 12], targets=["B21"]), {}, (), turn=1)
        stopped = sample(11, center, dict(first, target=-1), dict(second, target=-1), lumberjack)
        lost = replace(stopped, game_s=15, farm_available=True)
        shortage = allocation()
        camera = {"action": "camera", "site": "berries-21"}
        shortage["resource_report"]["food"]["sites"] = [{"camera_action": camera}]
        shortage["staffing"].update(open_farm_ids=[], farm_jobs={
            "new_farm": {"wood_cost": 60, "dropoff_sites": ["T99"]},
        })
        initial = tracker.observe(lost, shortage, {}, (), turn=2, samples=[stopped, lost])["food_recovery"]
        self.assertEqual(initial["former_food_workers"], [11, 12])
        self.assertEqual(initial["farm_construction"], dict(
            unlocked=True, wood=150, wood_cost=60, dropoffs=["T99"], can_attempt=True))
        tracker.acknowledge()
        sent = dict(turn=2, action="gather", receipt_status="accepted", resource="wood", actors=[11, 13])
        rejected = dict(sent, actors=[12], receipt_status="rejected")
        shortly_after = replace(lost, game_s=17)
        shortage["resources"]["wood"] = dict(worker_ids=[11, 13], workers=2, current_targets=[])
        dispatch = tracker.observe(shortly_after, shortage, {}, [sent, rejected], turn=3)["food_recovery"]
        self.assertEqual(dispatch["redirected_workers"], [
            dict(actor=11, resource="wood", turn=2, current_resource="wood")])
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        tracker.acknowledge(dispatch["notice_ids"])
        no_change = tracker.observe(replace(lost, game_s=19), shortage, {}, [dict(sent, turn=3)], turn=4)
        self.assertNotIn("food_recovery", no_change)
        targets = {**lost.entities, 14: entity(14), 15: entity(15, action=602)}
        options = tracker.food_recovery_options(shortage, targets)
        self.assertEqual(options["farm_builds"], [dict(action="build", building="farm", site="T99")])
        self.assertEqual(options["farm_wood_cost"], 60)
        self.assertEqual(options["recheck_actions"], [camera])
        self.assertEqual(options["idle_worker_ids"], [14])
        self.assertEqual(options["former_food_worker_ids"], [11, 12])
        self.assertEqual(options["reassign_worker_ids"], {"wood": [11, 13], "unconfirmed": [12]})
        shortage["staffing"]["farm_jobs"]["new_farm"]["dropoff_sites"] = []
        self.assertEqual(tracker.food_recovery_options(shortage, targets)["farm_builds"], [])
        offered = allocation(targets=["B22"])
        offered["resources"]["wood"] = shortage["resources"]["wood"]
        offered["resource_report"]["wood"] = {"sites": []}
        offered["resources"]["food"]["recently_rejected_targets"] = ["B22"]
        rejected_site = tracker.observe(replace(lost, game_s=21), offered, {}, (), turn=5)
        self.assertNotIn("food_recovery", rejected_site)
        offered["resources"]["food"]["current_targets"].append("B23")
        recheck = tracker.observe(replace(lost, game_s=23), offered, {}, (), turn=6)["food_recovery"]
        self.assertEqual(recheck["phase"], "recheck")
        self.assertEqual(recheck["current_target_examples"], ["B23"])
        self.assertEqual(recheck["redirected_workers"][0]["actor"], 11)
        self.assertEqual(recheck["redirected_workers"][0]["current_resource"], "wood")
        tracker.acknowledge()
        repeated = tracker.observe(replace(lost, game_s=25), offered, {}, (), turn=7)
        self.assertNotIn("food_recovery", repeated)

    def test_depleted_food_workers_stay_until_food_is_delivered_or_other_work_starts(self):
        tracker = StaffingReview()
        center = entity(99, "town_center")
        berry = entity(21, "berries", food=20)
        tree = entity(31, "wood", wood=100)
        first = entity(11, action=609, target=21)
        second = dict(first, id=12)
        active = sample(10, center, berry, tree, first, second)
        tracker.observe(active, allocation(food_workers=[11, 12], targets=["B21"]), {}, (), turn=1)

        state = allocation(food_workers=[11, 12])
        state["staffing"]["open_farm_ids"] = []
        exhausted = replace(sample(14, center, dict(berry, food=0), dict(first, food=5), second, wood=39),
                            farm_available=True, building_wood_costs={"farm": 60})
        tracker.observe(exhausted, state, {}, (), turn=2, samples=[active, exhausted])
        options = tracker.food_recovery_options(state, exhausted.entities, snapshot=exhausted)
        self.assertEqual([row["id"] for row in options["workers_from_depleted_food"]], [11, 12])
        self.assertEqual(options["workers_from_depleted_food"][0]["carried_food"], 5)
        self.assertEqual(options["farm_budget"]["wood_shortfall"], 21)

        farm = dict(entity(50, "farm"), build_points=15, required_points=15)
        stopped = sample(15, center, farm, dict(first, target=-1), dict(second, target=-1), wood=100)
        waiting = replace(stopped, game_s=20, farm_available=True)
        state = allocation()
        state["staffing"].update(open_farm_ids=["P50"], farm_jobs={
            "new_farm": {"wood_cost": 60, "dropoff_sites": ["T99"]},
        })
        tracker.observe(waiting, state, {}, (), turn=3, samples=[exhausted, stopped, waiting])
        tracker.acknowledge()
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        walking = sample(21, center, farm, dict(first, action=610, target=50), dict(second, target=-1))
        tracker.observe(walking, state, {}, (), turn=4, samples=[waiting, walking])
        options = tracker.food_recovery_options(state, walking.entities, snapshot=walking)
        self.assertEqual([row["depleted_source"] for row in options["workers_from_depleted_food"]], ["B21", "B21"])
        self.assertEqual(options["open_farms"], ["P50"])
        self.assertEqual(options["farm_builds"], [dict(action="build", building="farm", site="T99")])

        harvesting = sample(22, center, farm, dict(first, target=50, food=1), dict(second, action=610, target=31))
        state["staffing"]["open_farm_ids"] = []
        tracker.observe(harvesting, state, {}, (), turn=5, samples=[walking, harvesting])
        options = tracker.food_recovery_options(state, harvesting.entities, snapshot=harvesting)
        self.assertEqual([row["id"] for row in options["workers_from_depleted_food"]], [11, 12])
        chopping = sample(23, center, farm, dict(first, target=50, food=2), dict(second, target=31, wood=1))
        tracker.observe(chopping, state, {}, (), turn=6, samples=[active, walking, harvesting, chopping])
        self.assertEqual(set(tracker.depleted_food_workers), {11})
        delivered = sample(24, center, farm, dict(first, target=99, food=0), dict(second, target=31, wood=1), food=52)
        tracker.observe(delivered, state, {}, (), turn=7, samples=[walking, harvesting, chopping, delivered])
        self.assertEqual(tracker.depleted_food_workers, {})

    def test_food_recovery_starts_when_former_gatherers_are_already_on_other_jobs(self):
        center = entity(99, "town_center")
        food = entity(20, "berries", food=10)
        wood = entity(30, "wood", wood=100)
        gatherer = entity(11, action=609, target=20)
        earlier = sample(10, center, food, wood, gatherer)
        later = replace(sample(18, center, wood, dict(gatherer, target=30)), farm_available=True)
        old_allocation = allocation(food_workers=[11], targets=["B20"])
        new_allocation = allocation()
        new_allocation["resources"]["wood"] = dict(workers=1, worker_ids=[11], current_targets=["W30"])
        dispatched = dict(turn=1, action="gather", receipt_status="accepted", resource="wood", actors=[11])
        tracker = StaffingReview()
        tracker.observe(earlier, old_allocation, {}, (), turn=1)
        shift = tracker.observe(later, new_allocation, {}, [dispatched], turn=3)["food_recovery"]
        self.assertEqual((shift["phase"], shift["former_food_workers"]), ("interrupted", [11]))
        self.assertEqual(shift["redirected_workers"], [dict(actor=11, resource="wood", turn=1, current_resource="wood")])
        self.assertTrue(shift["farm_construction"]["can_attempt"])
        tracker.acknowledge()
        self.assertNotIn("food_recovery", tracker.observe(replace(later, game_s=21), new_allocation, {}, (), turn=4))

    def test_partial_food_recovery_preserves_the_redirected_cohort_until_an_open_job(self):
        tracker = StaffingReview()
        berries = entity(21, "berries", food=20)
        worker = entity(11, action=609, target=21)
        continuing = dict(worker, id=12)
        other = entity(13)
        active = sample(10, berries, worker, continuing, other)
        tracker.observe(active, allocation(food_workers=[11, 12], targets=["B21"]), {}, (), turn=1)
        shortage = allocation(food_workers=[12])
        stopped = sample(11, berries, dict(worker, target=-1), continuing, other)
        lost = replace(stopped, game_s=15)
        first = tracker.observe(lost, shortage, {}, (), turn=2, samples=[stopped, lost])["food_recovery"]
        self.assertTrue(first["partial"])
        self.assertEqual(first["former_food_workers"], [11])
        self.assertEqual(first["workers_now"], 1)
        tracker.acknowledge()

        sent = dict(turn=2, action="gather", receipt_status="accepted", resource="wood", actors=[11, 13])
        shortage["resources"]["wood"] = dict(worker_ids=[11, 13], workers=2, current_targets=[])
        shortage["resource_report"]["wood"] = {"sites": []}
        dispatched = tracker.observe(replace(lost, game_s=17), shortage, {}, [sent], turn=3)["food_recovery"]
        self.assertEqual(dispatched["redirected_workers"],
                         [dict(actor=11, resource="wood", turn=2, current_resource="wood")])
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        tracker.acknowledge(dispatched["notice_ids"])

        farm = dict(entity(50, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        finished = replace(lost, game_s=19, entities={**lost.entities, 50: farm})
        self.assertNotIn("food_recovery", tracker.observe(finished, shortage, {}, (), turn=4))
        shortage["staffing"]["open_farm_ids"] = ["P50"]
        opened = tracker.observe(replace(finished, game_s=20), shortage, {}, (), turn=5)["food_recovery"]
        self.assertEqual((opened["phase"], opened["open_farm_ids"]), ("recheck", ["P50"]))
        self.assertEqual(opened["redirected_workers"], dispatched["redirected_workers"])
        tracker.acknowledge()
        self.assertNotIn("food_recovery", tracker.observe(replace(finished, game_s=21), shortage, {}, (), turn=6))

    def test_food_recovery_work_persists_in_the_food_item_after_notice_and_respects_deferral(self):
        ident = "todo-2-1"
        item = dict(status="active", purpose="接续采食", next_step="再看食物来源", site="berries-21",
                    staffing_intent=dict(expected_resource="food", actors=[13]),
                    review_if={"all": [dict(metric="food_stock", op="gte", value=500)]})
        unrelated = dict(status="active", purpose="补住房", next_step="找空地")
        episode = dict(start_turn=4, redirected={11: dict(resource="wood", turn=5)})
        items = keep_food_recovery_work({ident: item, "todo-2-2": unrelated}, episode)
        episode["redirected"][12] = dict(resource="wood", turn=5)
        items = keep_food_recovery_work(items, episode)
        self.assertEqual(items[ident]["staffing_intent"], item["staffing_intent"])
        self.assertIs(items["todo-2-2"], unrelated)
        checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items=items)
        items, _ = pending_items_history([json.loads(json.dumps(checkpoint))])
        self.assertIs(keep_food_recovery_work(items, None), items)

        farm, tree = entity(50, "farm"), entity(31, "wood", wood=100)
        worker = entity(11, action=609, target=31)
        snapshot = sample(21, farm, tree, worker, dict(worker, id=12), entity(13))
        state = allocation(food_workers=[13], targets=["P50"])
        state["staffing"]["open_farm_ids"] = ["P50"]
        state["resources"]["wood"] = dict(worker_ids=[11, 12], current_targets=["W31"])
        facts = dict(food=dict(stock=446), wood=dict(stock=90))
        items, reviews = review_pending_items(items, facts, 7)
        review = pending_item_view(items[ident], (), snapshot=snapshot, allocation=state, review=reviews[ident])
        self.assertEqual(review["review"]["status"], "pending")
        work = review["temporary_work_review"]
        self.assertEqual((work["recheck_trigger"], work["food_options"]["open_farms"]), ("open_farm_observed", ["P50"]))
        self.assertEqual([(row["id"], row["job"]) for row in work["current_jobs"]], [(11, "wood"), (12, "wood")])

        condition = {"all": [dict(metric="wood_stock", op="gte", value=100)]}
        defer = dict(id=ident, status="deferred", reason="先留出下一块田的木材", review_if=condition)
        items, feedback = update_pending_items(dict(pending_items=[defer]), items, (), 7)
        self.assertEqual(feedback[0]["status"], "applied")
        items, reviews = review_pending_items(items, facts, 8)
        state["resources"]["wood"]["worker_ids"] = [12]
        state["staffing"]["idle_ids"] = [11]
        view = pending_item_view(items[ident], (), snapshot=snapshot, allocation=state, review=reviews[ident])
        self.assertEqual(view["review_if"], condition)
        self.assertEqual(view["temporary_work_review"]["current_jobs"][0]["job"], "idle")
        self.assertNotIn("food_options", view["temporary_work_review"])
        items, reviews = review_pending_items(items, dict(wood=dict(stock=100)), 9)
        view = pending_item_view(items[ident], (), snapshot=snapshot, allocation=state, review=reviews[ident])
        self.assertEqual(view["review_due_since"], 9)
        self.assertEqual(view["temporary_work_review"]["food_options"]["open_farms"], ["P50"])

        clear = dict(id=ident, status="active", temporary_work=None, reason="维持现有分工")
        items, _ = update_pending_items(dict(pending_items=[clear]), items, (), 9)
        self.assertIs(keep_food_recovery_work(items, episode), items)
        view = pending_item_view(items[ident], (), snapshot=snapshot, allocation=state)
        self.assertNotIn("temporary_work_review", view)

    def test_first_food_delivery_keeps_the_current_budget_with_the_redirected_workers(self):
        center = entity(10, "town_center")
        berries = entity(62, "berries", food=100, position=(6, 5, 0))
        tree = entity(31, "wood", wood=100, position=(8, 5, 0))
        lumberjack = entity(11, action=609, target=31)
        forager = entity(12, action=609, target=62)

        def frame(second, worker, food, receipt=None, *, wood_worker=lumberjack):
            return replace(sample(second, center, berries, tree, wood_worker, worker, wood=190, food=food,
                                  receipt=receipt), age=0, farm_available=True)

        start = frame(20, forager, 89)
        train = dict(action="train", actors=[], target=10, sequence=1, code=2, game_s=21,
                     player_villagers_created_at_receipt=start.created)
        paid = frame(21, forager, 39, dict(sequence=1, code=2, target=10, food_before=89, game_s=21))
        loaded = frame(22, dict(forager, food=4), 39)
        returned = dict(forager, target=10, secondary_target=62)
        delivered = frame(23, returned, 43)
        next_round = frame(24, returned, 43, wood_worker=dict(lumberjack, action=-1, target=-1))
        ident = "todo-2-1"
        plan = {ident: dict(status="active", purpose="接续采食", next_step="留意果丛入库",
                            staffing_intent=dict(expected_resource="food", actors=[12]))}
        tracker = StaffingReview()
        tracker.observe(start, allocation(food_workers=[12], targets=["B62"]), {}, (), turn=5)
        tracker.food_recovery = dict(
            start_turn=5, started_game_s=20, phase="recheck", delivered=True, notice_id="food-recheck:5",
            former_food_workers=[11, 12], previous_sources={11: 61, 12: 61}, baseline_farms=[],
            redirected={11: dict(resource="wood", turn=5)}, pending_item_id=ident)
        panel = read_task_panel(EARLY_ECONOMY, dict(screen_tasks=[
            dict(text="已囤积 39/500 食物。", checked=False),
            dict(text="已训练 2/21 个村民。", checked=False),
        ]), loaded.game_s)
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            image = Image.new("RGB", (1609, 906))

            def observe(snapshot, history, items, turn):
                view = observe_turn(snapshot, image, history, (), [train], feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, history, [train], (), {}, None, post_feudal=False)
                prompt, _, _, items = prepare_opening_prompt(
                    view, context, {}, [train], None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None, post_feudal=False, log=log,
                    turn=turn, task_profile=EARLY_ECONOMY, samples=history, pending_items=items,
                    staffing_review=tracker, task_panel=panel)
                lines = prompt.splitlines()
                return json.loads(lines[lines.index(FOOD_TRADEOFF_HEADING) + 1]), items

            history = [start, paid, loaded]
            before, plan = observe(loaded, history, plan, 6)
            self.assertNotIn("food_supply_after_delivery", before)
            checkpoint = json.loads(json.dumps(tracker.state()))
            plan_before_delivery = plan
            first, plan = observe(delivered, [*history, delivered], plan, 7)
            supply = first["food_supply_after_delivery"]
            self.assertEqual(supply["first_delivery"]["game_s"], 23)
            self.assertEqual(supply["food"]["current_target_remaining_by_source"], {"berries": 100})
            self.assertEqual((supply["food"]["observed_income"], supply["food"]["observed_spending"]), (4, 50))
            self.assertEqual(supply["training"]["accepted_pending_births_at_least"], 1)
            self.assertEqual(supply["training"]["unpaid_food"], (21 - 2 - 1) * 50)
            self.assertEqual(supply["food"]["food_needed_for_stock_goal_and_orders"], 500 + (21 - 2 - 1) * 50 - 43)
            self.assertEqual(supply["farm"]["wood_after_one_if_built"], 130)
            self.assertEqual(supply["temporary_work_reviews"][ident]["current_jobs"][0]["job"], "wood")
            self.assertNotIn("unlinked_temporary_workers", supply)
            self.assertIsNone(tracker.food_recovery)

            refreshed, _ = observe(next_round, [*history, delivered], plan, 8)
            after = refreshed["food_supply_after_delivery"]
            self.assertEqual(after["first_delivery"], supply["first_delivery"])
            self.assertEqual(after["temporary_work_reviews"][ident]["current_jobs"][0]["job"], "idle")

            explicit = dict(plan[ident], temporary_work=dict(actors=[11], resource="wood", review_resource="food"))
            explicit.pop("food_recovery_work")
            plans = keep_food_recovery_work({ident: explicit}, dict(start_turn=5, redirected={11: dict(resource="wood", turn=5)}),
                                            first_delivery=supply["first_delivery"])
            shown, _ = observe(next_round, [*history, delivered], plans, 9)
            self.assertEqual(shown["food_supply_after_delivery"]["temporary_work_reviews"][ident]["current_jobs"][0]["id"], 11)

            close = dict(id=ident, status="closed", reason="结束旧采食安排")
            closed, _ = update_pending_items(dict(pending_items=[close]), plan_before_delivery, (), 6)
            tracker = StaffingReview(checkpoint)
            tracker.food_recovery["redirected"][12] = dict(resource="wood", turn=5)
            shown, items = observe(delivered, [*history, delivered], closed, 7)
            outcome = shown["food_supply_after_delivery"]
            self.assertEqual(items, {})
            self.assertEqual(outcome["first_delivery"], supply["first_delivery"])
            self.assertEqual((outcome["food"], outcome["farm"]), (supply["food"], supply["farm"]))
            self.assertEqual(outcome["temporary_work_reviews"], {})
            self.assertEqual(
                [(job["id"], job["job"], job["accepted_temporary_assignment"]) for job in outcome["unlinked_temporary_workers"]],
                [(11, "wood", dict(resource="wood", turn=5)), (12, "food", dict(resource="wood", turn=5))])

    def test_wood_recheck_waits_for_food_work_and_preserves_the_original_cohort(self):
        tracker = StaffingReview()
        first = entity(11, action=609, target=31)
        second = dict(first, id=12)
        wood = entity(31, "wood", wood=5)
        berries = entity(21, "berries", food=20)
        current = allocation()
        current["resources"]["wood"] = dict(worker_ids=[11, 12], workers=2, current_targets=["W31"])
        camera = dict(action="camera", site="forest-41")
        current["resource_report"]["wood"] = dict(sites=[
            dict(site="forest-31", known_resources=2, build_anchor="W31", tile=[4, 4]),
            dict(site="forest-41", known_resources=12, camera_action=camera, tile=[14, 14], state="recheck_only"),
            dict(site="wood-51", known_resources=3, camera_action=dict(action="camera", site="wood-51"), tile=[18, 18]),
        ])
        tracker.observe(sample(10, first, second, wood, berries), current, {}, (), turn=1)
        sent = dict(turn=1, action="gather", receipt_status="accepted", resource="food", actors=[11, 12])
        updated_first = dict(first, target=21)
        updated_second = dict(second, target=21)
        current["resources"].update(food=dict(worker_ids=[11, 12], workers=2, current_targets=["B21"]),
                                    wood=dict(worker_ids=[], workers=0, current_targets=[]))
        travelling = sample(12, updated_first, updated_second, berries)
        self.assertNotIn("wood_recheck", tracker.observe(travelling, current, {}, [sent], turn=2))
        collecting = sample(14, dict(updated_first, food=4), updated_second, berries)
        review = tracker.observe(collecting, current, {}, (), turn=3)["wood_recheck"]
        self.assertEqual(review["food_evidence"], dict(game_s=14, carrying_food_ids=[11]))
        self.assertEqual(review["former_wood_workers"], [dict(actor=ident, turn=1, source_id=31, current_resource="food")
                                                         for ident in (11, 12)])
        self.assertEqual([site["camera_action"] for site in review["forest_options"]], [camera])
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        self.assertIn("wood_recheck", tracker.observe(replace(travelling, game_s=17), current, {}, (), turn=4))
        self.assertEqual(tracker.acknowledge(), review["notice_ids"])
        self.assertNotIn("wood_recheck", tracker.observe(replace(travelling, game_s=19), current, {}, (), turn=5))
        current["resources"].update(food=dict(worker_ids=[12], workers=1, current_targets=["B21"]),
                                    wood=dict(worker_ids=[11], workers=1, current_targets=["W31"]))
        tracker.observe(sample(21, first, updated_second, berries, wood), current, {}, (), turn=6)
        self.assertIsNone(tracker.state()["wood_recheck"])

    def test_training_context_pairs_current_job_openings_with_pending_births(self):
        state = allocation(pending=3)
        state["staffing"].update(waiting_for_work=1, open_farm_ids=["P50"],
                                 current_gather_targets={"food": ["B21"]},
                                 centers_with_unknown_pending_births=[99])
        prompt = feudal_prompt(sample(20), [], {}, [], None, allocation=state, include_instructions=False)
        economy = json.loads(next(text.split("：", 1)[1] for text in prompt.splitlines()
                                  if text.startswith("当前调配表：")))
        self.assertEqual(economy["staffing"], state["staffing"])
        self.assertNotIn("出村前核对岗位", prompt)

    def test_visible_farm_opportunity_joins_known_gaps_and_pending_jobs(self):
        center = entity(99, "town_center", position=(20, 20, 0))
        worker = entity(11, position=(21, 21, 0))
        berries = entity(21, "berries", position=(24, 22, 0), food=20)
        farm = dict(entity(50, "farm", position=(23.5, 24.5, 0)), build_points=5,
                    required_points=15, hit_points=50, max_hit_points=480)
        snapshot = replace(sample(20, center, worker, farm, berries, wood=90), camera=(20, 20, 0),
                           farm_available=True, building_wood_costs={"farm": 75})
        accepted = dict(action="build", building="farm", target=50, point=[16.5, 20.5], game_s=18,
                        actors=[11], code=4, sequence=1)
        comparison = {"resources": {"food": {"known_plan_shortfall": 100}, "gold": {"known_plan_shortfall": 25},
                                    "wood": {"stock": 90}, "stone": {"stock": 125, "known_plan_cost": 100,
                                                                    "known_plan_shortfall": 0}}}
        for wood in (90, 70):
            with self.subTest(wood=wood):
                current = replace(snapshot, wood=wood)
                view = observe_turn(current, Image.new("RGB", (1616, 909)), (), (), (accepted,),
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, (), (accepted,), (), {}, None, post_feudal=False)
                allocation = dict(context.allocation, comparison=comparison)
                staffing = allocation["staffing"]
                self.assertEqual(staffing["open_farm_ids"], [])
                self.assertIn("B21", staffing["current_gather_targets"]["food"])
                jobs = staffing["farm_jobs"]
                self.assertEqual((jobs["under_construction"], jobs["pending_foundations"]), (["P50"], 1))
                prompt = feudal_prompt(current, (), {}, [], None, allocation=allocation, include_instructions=False)
                economy = json.loads(next(text.split("：", 1)[1] for text in prompt.splitlines()
                                          if text.startswith("当前调配表：")))
                self.assertEqual(economy["staffing"], staffing)
                self.assertIn(json.dumps(comparison, ensure_ascii=False), prompt)
                self.assertNotIn("已知计划缺口 食物", prompt)
                self.assertEqual(jobs["new_farm"]["wood_cost"], 75)
                self.assertEqual(jobs["new_farm"]["wood"], wood)
                if wood >= 75:
                    self.assertEqual(jobs["new_farm"]["dropoff_sites"], ["T99"])
                else:
                    self.assertEqual(jobs["new_farm"]["dropoff_sites"], [])

        finished = dict(farm, build_points=15)
        assigned = dict(worker, action=609, target=50)
        latest = replace(snapshot, game_s=23, entities={99: center, 11: assigned, 21: berries, 50: finished})
        settled = dict(accepted, point=[23.5, 24.5], game_s=21, sequence=2)
        view = observe_turn(latest, Image.new("RGB", (1616, 909)), (), (), (accepted, settled),
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (accepted, settled), (), {}, None, post_feudal=False)
        item = dict(id="todo-2-1", status="active", purpose="补粮", next_step="照看农田进度")
        prompt = feudal_prompt(latest, (), {}, [], None, allocation=context.allocation, pending_items=[item],
                               include_instructions=False)
        economy = json.loads(next(text.split("：", 1)[1] for text in prompt.splitlines()
                                  if text.startswith("当前调配表：")))
        self.assertEqual(prompt.count(item["next_step"]), 1)
        newest, previous = economy["staffing"]["farm_jobs"]["recent_builds"]
        self.assertEqual((newest["state"], newest["assigned_worker_ids"]), ("completed", [11]))
        self.assertEqual(previous["state"], "sent_pending")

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
                return prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None,
                    post_feudal=False, log=log, turn=turn, samples=samples, staffing_review=tracker)[0]

            self.assertNotIn("本轮分工复核", prompt(active, 1, [active]))
            review_prompt = prompt(lost, 2, [active, first_lost, lost])
            self.assertEqual(review_prompt.count("本轮分工复核"), 1)
            self.assertIn('"previous_source": 21', review_prompt)
            self.assertIn('"observed_source_remaining": null', review_prompt)
            self.assertTrue(tracker.acknowledge())
            self.assertNotIn("本轮分工复核", prompt(replace(lost, game_s=22), 3, [lost]))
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

    def test_refused_gather_stays_until_each_worker_is_observed_collecting(self):
        tracker = StaffingReview()
        stalled = entity(11, action=613)
        idle_worker = entity(12)
        berries = entity(21, "berries", food=50)
        waiting = sample(10, stalled, idle_worker, berries)
        work = allocation(idle=[12], targets=["B21"])
        tracker.observe(waiting, work, {}, (), turn=1)
        failure = dict(turn=1, action_id="1.1", game_s=12, action="gather", actors=[11, 12], status="not_sent",
                       receipt_status="not_applicable", reason_code="worker_unavailable", feedback="请附 reassign:true")
        failed = replace(waiting, game_s=14)
        report = tracker.observe(failed, work, {}, [failure], turn=2, samples=[waiting])
        blocked, = report["blocked_staffing"]
        self.assertEqual(blocked["actors"], [11, 12])
        self.assertEqual([row["waiting_game_s"] for row in blocked["workers"]], [4, 4])
        self.assertTrue(blocked["workers"][0]["requires_reassign"])
        self.assertNotIn("requires_reassign", blocked["workers"][1])
        self.assertEqual(report["available_villager_jobs"]["gather_targets"], {"food": ["B21"]})
        self.assertFalse(tracker.acknowledge())
        tracker = StaffingReview(json.loads(json.dumps(tracker.state())))
        accepted = dict(turn=2, game_s=16, action="gather", actors=[11, 12], resource="berries", status="accepted",
                        receipt_status="accepted", target=21)
        walking = sample(16, dict(stalled, target=21), dict(idle_worker, action=609, target=21), berries)
        history = [waiting, failed, walking]
        report = tracker.observe(walking, allocation(food_workers=[11, 12]), {}, [accepted], turn=3, samples=history)
        self.assertEqual(report["blocked_staffing"][0]["actors"], [11, 12])
        self.assertTrue(all(row["waiting_game_s"] is None for row in report["blocked_staffing"][0]["workers"]))

        collecting = dict(walking.entities[11], food=1)
        first_work = sample(17, collecting, walking.entities[12], berries)
        report = tracker.observe(first_work, allocation(food_workers=[11, 12]), {}, (), turn=4, samples=history)
        self.assertEqual(report["blocked_staffing"][0]["actors"], [12])
        second_work = sample(18, collecting, dict(walking.entities[12], food=1), berries)
        self.assertNotIn("blocked_staffing", tracker.observe(second_work, allocation(food_workers=[11, 12]), {}, (),
                                                             turn=5, samples=[*history, first_work]))
        self.assertFalse(tracker.state()["blocked_attempts"])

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
        tracker.acknowledge()
        self.assertFalse(tracker.observe(replace(after, game_s=40), allocation(idle=[12], pending=4),
                                         production, (), turn=5))
        self.assertFalse(tracker.observe(replace(after, game_s=50), allocation(food_workers=[12], pending=4),
                                         production, (), turn=6))

    def test_runner_retains_targets_until_revised_without_issuing_orders(self):
        start = replace(sample(10, entity(99, "town_center"), entity(11, action=609, target=21),
                               entity(21, "berries", food=20), entity(31, "wood", wood=100)), age=0, feudal_state=0)
        on_wood = replace(start, game_s=18, entities=start.entities | {11: entity(11, action=609, target=31)})
        targets = dict(food=1, wood=0, gold=0, stone=0)
        replies = [
            dict(action="observe", staffing_targets=targets),
            dict(action="observe", staffing_targets={"wood": 1}),
            dict(action="observe"),
            dict(action="observe", staffing_targets=dict(targets, food=0, wood=1)),
            dict(action="observe", staffing_targets=None),
            dict(action="observe"),
        ]
        views = iter([start, *(replace(on_wood, game_s=tick) for tick in (18, 22, 26, 30, 34))])
        history = [start]

        def next_view(**kwargs):
            history.append(next(views))
            return history[-1]

        collector, model = Mock(), Mock()
        collector.request_view.side_effect = next_view
        collector.samples.side_effect = lambda: list(history)
        model.ask.side_effect = replies
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)
        image = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                 None, None, None, SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=image),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep"),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.dispatch_command") as dispatch):
            args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=Path(tmp),
                                   turns=len(replies), model_seconds=4, map="arena")
            result = play(args, collector, model, start, time.monotonic() + 30, initial={11})
            events = [json.loads(line) for line in (args.output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(result["status"], "turn_budget")
        dispatch.assert_not_called()
        self.assertEqual(model.ask.call_count, len(replies))
        prompts = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertIn("staffing_targets 未保存", prompts[2])
        self.assertNotIn("staffing_targets 未保存", prompts[3])
        self.assertEqual([row["turn"] for row in events if row.get("event") == "staffing_targets"], [1, 4, 5])
        plans = [row["resource_allocation"]["comparison"].get("staffing_plan")
                 for row in events if row.get("event") == "food_observation"]
        self.assertEqual([p and p["set_turn"] for p in plans], [None, 1, 1, 1, 4, None])
        self.assertEqual(plans[1]["resources"]["wood"]["gap"], -1)
        self.assertEqual(plans[1]["resources"]["food"]["gap"], 1)
        self.assertEqual(plans[4]["resources"]["wood"]["gap"], 0)

    def test_runner_reoffers_notice_after_timeout_and_invalid_final_decisions(self):
        center = entity(99, "town_center")
        berry = entity(21, "berries", food=20)
        worker = entity(11, action=609, target=21)
        stopped = dict(worker, target=-1)

        def dark_age(tick, *rows):
            return replace(sample(tick, center, *rows), age=0, feudal_state=0)

        start = dark_age(10, worker, berry)
        history = [start]
        views = iter([start, *[dark_age(tick, stopped) for tick in (17, 21, 25, 29, 33)]])
        collector = Mock()

        def capture_view(**kwargs):
            snapshot = next(views)
            if snapshot.game_s == 17:
                history.extend(dark_age(tick, stopped) for tick in (12, 13, 15))
            history.append(snapshot)
            return snapshot

        collector.request_view.side_effect = capture_view
        collector.samples.side_effect = lambda: list(history)
        item = dict(status="active", purpose="安排原采果者", next_step="回看磨坊旁田位", action_step=1)
        model = Mock()
        model.ask.side_effect = [
            {"action": "observe"},
            ModelError("model_timeout", "test timeout"),
            {"action": "batch", "actions": [], "pending_items": [item]},
            {"action": "train"},
            {"action": "observe"},
            {"action": "observe"},
        ]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)

        def screenshot(*args, **kwargs):
            return (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                    None, None, None, SimpleNamespace(window=window))

        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", side_effect=screenshot),
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep")):
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=output,
                                   turns=6, model_seconds=4, map="arena")
            result = play(args, collector, model, start, time.monotonic() + 30, initial={11})
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(result["status"], "turn_budget")
        prompts = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertEqual([prompt.count("本轮分工复核") for prompt in prompts],
                         [0, 1, 1, 1, 1, 0])
        self.assertEqual([row["turn"] for row in events if row.get("event") == "staffing_review_delivered"], [5])
        rejection = next(row for row in events if row.get("reason_code") == "invalid_batch")
        self.assertEqual((rejection["turn"], rejection["delivery"], rejection["receipt_status"]),
                         (3, "not_sent", "not_applicable"))
        self.assertEqual(rejection["details"], dict(sent_actions=0))
        self.assertEqual(result["commands"], [])
        self.assertIn("整批发出 0 条动作", prompts[3])
        self.assertIn("回看磨坊旁田位", prompts[3])
        self.assertIn("安排原采果者", prompts[3])
        item, = json.loads(next(line.partition("：")[2] for line in prompts[3].splitlines()
                               if line.startswith("你提出的未完成事项：")))
        self.assertEqual(item["last_action"], dict(action_id="3.1", status="not_sent", delivery="not_sent",
                                                  receipt_status="not_applicable", reason_code="invalid_decision"))

    def test_resume_keeps_pending_deliveries_and_restores_acknowledgment(self):
        tracker = StaffingReview()
        before = sample(10, entity(11, target=21, action=609), entity(21, "berries", food=20))
        tracker.observe(before, allocation(food_workers=[11]), {}, (), turn=1)
        stopped = sample(13, entity(11, action=609))
        tracker.observe(stopped, allocation(), {}, (), turn=2)
        state = json.loads(json.dumps(tracker.state()))
        resumed = StaffingReview(state)
        lost = replace(stopped, game_s=17)
        notice = resumed.observe(lost, allocation(), {}, (), turn=3)
        notice_ids = notice["lost_jobs"][0]["notice_ids"]
        recovery_ids = notice["food_recovery"]["notice_ids"]
        events = [dict(event="food_observation", staffing_review_state=resumed.state())]
        events = json.loads(json.dumps(events))

        state, delivered = staffing_review_history(events)
        unconfirmed = StaffingReview(state)
        unconfirmed.acknowledge(delivered)
        message = unconfirmed.observe(replace(lost, game_s=21), allocation(), {}, (), turn=4)
        self.assertEqual(message["lost_jobs"][0]["notice_ids"], notice_ids)
        self.assertEqual(message["food_recovery"]["notice_ids"], recovery_ids)
        recovered = replace(before, game_s=21)
        self.assertFalse(StaffingReview(state).observe(recovered, allocation(food_workers=[11]), {}, (), turn=4))

        events.append(dict(event="staffing_review_delivered", notice_ids=notice_ids + recovery_ids))
        state, delivered = staffing_review_history(events)
        confirmed = StaffingReview(state)
        confirmed.acknowledge(delivered)
        self.assertFalse(confirmed.observe(replace(lost, game_s=21), allocation(), {}, (), turn=4))

    def test_retries_update_only_the_workers_in_each_refused_action(self):
        tracker = StaffingReview()
        current = sample(10, entity(11), entity(12), entity(13))
        work = allocation(idle=[11, 12, 13])
        tracker.observe(current, work, {}, (), turn=1)
        blocked = dict(turn=1, action_id="1.1", game_s=12, action="assign_farm", actor=11, status="not_sent",
                       receipt_status="not_applicable", reason_code="farm_occupied", feedback="田已占用")
        review = tracker.observe(replace(current, game_s=13), work, {}, [blocked], turn=2, samples=[current])
        self.assertEqual(review["blocked_staffing"][0]["actors"], [11])
        tracker.acknowledge()
        next_attempt = dict(blocked, turn=2, action_id="2.1", game_s=14, action="build", building="lumber_camp",
                            actor=12, reason_code="woodline_unconfirmed", feedback="当前只确认到散树")
        skipped = dict(blocked, turn=2, action_id="2.2", game_s=15, actor=13, status="not_attempted")
        review = tracker.observe(replace(current, game_s=15), work, {}, [next_attempt, skipped], turn=3)
        old, new = review["blocked_staffing"]
        self.assertEqual((old["actors"], old["turn"]), ([11], 1))
        self.assertEqual((new["actors"], new["feedback"]), ([12], "当前只确认到散树"))
        retry = dict(next_attempt, turn=3, action_id="3.1", game_s=16, status="rejected", receipt_status="rejected",
                     site="forest-30", feedback="新镜头还没确认这片树林")
        review = tracker.observe(replace(current, game_s=17), work, {}, [retry], turn=4)
        self.assertEqual(review["blocked_staffing"][1]["action_id"], "3.1")
        self.assertEqual(review["blocked_staffing"][1]["feedback"], "新镜头还没确认这片树林")

    def test_refused_build_enters_prompt_and_stays_through_travel_to_foundation(self):
        tracker = StaffingReview()
        center = entity(99, "town_center")
        worker = entity(11)
        berries = entity(21, "berries", food=50)
        foundation = dict(entity(30, "house", position=(5, 5, 0)), build_points=0, required_points=10,
                          hit_points=1, max_hit_points=550)
        idle_frame = sample(10, center, worker, berries, foundation)
        failure = dict(turn=1, game_s=12, action_id="1.1", action="build", delivery="not_sent",
                       receipt_status="not_applicable", reason_code="woodline_unconfirmed", message="当前只确认到散树",
                       requested_parameters=dict(actors=[11], building="lumber_camp", site="wood-20"))

        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            history = []

            def prompt(snapshot, turn, feedback=(), profile=None):
                history.append(snapshot)
                view = observe_turn(snapshot, Image.new("RGB", (800, 600)), history, (), (),
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, history, (), (), {}, None, post_feudal=False)
                return prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None, post_feudal=False, log=log, turn=turn,
                    samples=history, staffing_review=tracker, action_feedback=feedback, task_profile=profile)[0]

            self.assertNotIn("blocked_staffing", prompt(idle_frame, 1))
            blocked_prompt = prompt(replace(idle_frame, game_s=14), 2, [failure], profile=EARLY_ECONOMY)
            self.assertIn('"open_foundation_ids": ["H30"]', blocked_prompt)
            self.assertIn('"waiting_game_s": 4', blocked_prompt)
            self.assertIn("当前只确认到散树", blocked_prompt)
            tracker.acknowledge()
            worker = dict(worker, action=602, target=30, position=(7, 5, 0))
            traveling = sample(16, center, worker, berries, foundation)
            self.assertIn('"blocked_staffing"', prompt(traveling, 3))
            at_foundation = sample(17, center, dict(worker, position=(6, 5, 0)), berries, foundation)
            self.assertIn('"blocked_staffing"', prompt(at_foundation, 4))
            building = dict(foundation, build_points=1)
            started = sample(18, center, at_foundation.entities[11], berries, building)
            self.assertNotIn('"blocked_staffing"', prompt(started, 5))
            events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[1]["staffing_review"]["blocked_staffing"][0]["site"], "wood-20")
        self.assertNotIn("blocked_staffing", events[-1].get("staffing_review", {}))

    def test_a_later_newcomer_prompts_even_when_training_queue_remains(self):
        tracker = StaffingReview()
        workers = [entity(11)]
        before = replace(sample(10, *workers), created=1)
        production = {"recent_training_intents": [dict(game_s=8, reason="补采食人手",
                                                     player_births_since_receipt=0)]}
        tracker.observe(before, allocation(pending=2), production, (), turn=1)
        workers.append(entity(12))
        first = replace(sample(20, *workers), created=2)
        tracker.observe(first, allocation(idle=[12], pending=2), production, (), turn=2)
        self.assertEqual(tracker.observe(replace(first, game_s=30), allocation(idle=[12], pending=2),
                                         production, (), turn=3)["training_wait"]["waiting_newcomers"], [12])
        tracker.acknowledge()
        second = replace(sample(40, workers[0], dict(workers[1], target=21, action=609), entity(13)), created=3)
        tracker.observe(second, allocation(food_workers=[12], idle=[13], pending=2), production, (), turn=4)
        self.assertEqual(tracker.observe(replace(second, game_s=50), allocation(food_workers=[12], idle=[13], pending=2),
                                         production, (), turn=5)["training_wait"]["waiting_newcomers"], [13])

    def test_intermediate_recovery_and_missing_samples_restart_confirmation(self):
        active = entity(11, target=21, action=609)
        before = sample(10, active, entity(21, "berries", food=20))
        waiting = dict(active, target=-1)
        tracker = StaffingReview()
        tracker.observe(before, allocation(food_workers=[11]), {}, (), turn=1)
        first_gap = sample(14, waiting)
        self.assertFalse(tracker.observe(first_gap, allocation(), {}, (), turn=2))
        recovered = sample(16, active)
        second_gap = sample(20, waiting)
        self.assertFalse(tracker.observe(second_gap, allocation(), {}, (), turn=3, samples=[first_gap, recovered]))
        self.assertFalse(tracker.observe(sample(29, waiting), allocation(), {}, (), turn=4))
        report = tracker.observe(sample(33, waiting), allocation(), {}, (), turn=5)
        self.assertEqual(report["lost_jobs"][0]["waiting_for_assignment"], [11])

    def test_dropoff_and_out_of_view_workers_keep_the_previous_role(self):
        berry = entity(21, "berries", food=20)
        center = entity(99, "town_center")
        active = entity(11, target=21, action=609)
        delivering = dict(active, target=99, secondary_target=21, food=5)
        for old_rows, earlier, source in (([active], [sample(8, berry)], 21),
                                          ([delivering, center], [sample(8, berry)], 21),
                                          ([delivering, center], [], None)):
            with self.subTest(old_rows=old_rows, expected_source=source):
                tracker = StaffingReview()
                tracker.observe(sample(10, *old_rows), allocation(food_workers=[11]), {}, (), turn=1,
                                samples=earlier)
                stopped = sample(13, dict(active, target=-1))
                report = tracker.observe(replace(stopped, game_s=17), allocation(), {}, (), turn=2, samples=[stopped])
                self.assertEqual(report["lost_jobs"][0]["resource"], "food")
                self.assertEqual(report["lost_jobs"][0]["previous_source"], source)

    def test_pending_staffing_intent_requires_model_chosen_actors_and_keeps_temporary_work(self):
        worker = entity(30058, action=613, target=21)
        snapshot = sample(20, worker, entity(21, "wood", wood=100))
        work = allocation()
        work["resources"]["wood"] = dict(worker_ids=[30058], worker_source_status={
            "resource_target_confirmed": [30058]})
        proposal = dict(status="active", purpose="补采食人手", next_step="找空田",
                        staffing_intent=dict(expected_resource="food", actors=[]))

        def update(items, changes, turn):
            return update_pending_items({"pending_items": [changes]}, items, (), turn,
                                        worker_ids=snapshot.records("worker"))

        def review(items):
            return pending_item_view(items["todo-1-1"], (), snapshot=snapshot,
                                     allocation=work)["staffing_intent_review"]

        items, _ = update({}, proposal, 1)
        self.assertEqual(review(items)["state"], "awaiting_actor_choice")
        base = dict(id="todo-1-1", status="active")
        invalid = dict(base, reason="指派", staffing_intent=dict(expected_resource="food", actors=[999]))
        self.assertEqual(update(items, invalid, 2)[1][0]["status"], "invalid")
        bound = dict(base, reason="选择这名村民", staffing_intent=dict(expected_resource="food", actors=[30058]))
        items, _ = update(items, bound, 3)
        self.assertEqual(review(items)["current_jobs"][0]["state"], "different_resource")
        self.assertEqual(items["todo-1-1"]["status"], "active")

        temporary = dict(base, reason="田建好后再转岗", temporary_work=dict(
            actors=[30058], resource="wood", review_resource="food"))
        items, _ = update(items, temporary, 4)
        self.assertEqual(review(items)["current_jobs"][0]["state"], "temporary_assignment_observed")
        self.assertEqual(review(items)["expected_resource"], "food")
        revised = dict(base, reason="决定继续伐木", staffing_intent=dict(expected_resource="wood", actors=[30058]),
                       temporary_work=None)
        items, _ = update(items, revised, 5)
        self.assertEqual(review(items)["current_jobs"][0]["state"], "expected_job_observed")
        self.assertEqual(items["todo-1-1"]["status"], "active")
        partial = pending_item_view(items["todo-1-1"], (), snapshot=sample(21), allocation=work)
        self.assertEqual(partial["staffing_intent_review"]["current_jobs"][0]["state"], "job_unconfirmed")

        items, _ = update(items, dict(base, reason="取消岗位核对", staffing_intent=None), 6)
        self.assertNotIn("staffing_intent", items["todo-1-1"])
