from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.building_space import footprint_bounds, footprint_tiles
from aoe2_pilot.adapters.aoe2.xs.observation.action_lookup import inspect_action
from aoe2_pilot.adapters.aoe2.xs.observation.inspection import inspect_ledger, inspect_workers
from aoe2_pilot.adapters.aoe2.xs.observation.review_condition import evaluate_review, read_review_if
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.runtime.batch_preview import batch_preview
from aoe2_pilot.adapters.aoe2.xs.runtime.observe_wait import first_wait_match, read_wait_conditions
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import actions_for_tasks, matched_tasks
from aoe2_pilot.adapters.aoe2.xs.trials.task_profiles import EARLY_ECONOMY
from xs_fixtures import entity, sample


def turn_view(snapshot, samples=(), commands=()):
    return observe_turn(snapshot, Image.new("RGB", (1616, 909)), samples, (), commands,
                        feudal_trial=True, map_actions=True)


class ObservationInspectionTests(TestCase):
    def test_action_lookup_preserves_receipt_and_exact_building_evidence_beyond_recent_rounds(self):
        mill = dict(action="build", building="mill", actors=[11], target=68, point=[6, 6],
                    turn=2, action_id="2.1", sequence=4, game_s=20, code=4)
        later = dict(action="build", building="mill", actors=[12], target=68, point=[6, 6],
                     turn=20, action_id="20.1", sequence=19, game_s=64)
        block = dict(event="action_feedback", turn=1, action_id="1.1", game_s=10, action="build",
                     stage="review", message="pending", reason_code="site_review_required",
                     requested_parameters={"actors": [11], "building": "mill"},
                     delivery="not_sent", receipt_status="not_applicable")
        evidence = dict(action_id="2.1", sequence=4, state="completed", structure_id=101)
        events = [
            block,
            dict(turn=2, action_id="2.1", game_s=17, answer=dict(action="build", site="berries-99", actors=[11])),
            dict(turn=2, command=mill, receipt={"code": 4}),
            dict(event="food_observation", game_s=42, recent_build_sites=[evidence]),
            *(dict(turn=i, action_id=f"{i}.1", game_s=42 + i, answer={"action": "observe"}) for i in range(3, 20)),
            dict(turn=20, command=later, submitted=True, sequence=19),
        ]
        structure = dict(entity(101, "mill"), build_points=35, required_points=35, hit_points=600, max_hit_points=600)
        snapshot = sample(69, entity(11), entity(68), structure)
        view = turn_view(snapshot)
        context = SimpleNamespace(construction=[dict(evidence, sequence=99, structure_id=777)])
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            log.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")

            def lookup(**query):
                return inspect_action(query, log, view, context, (), [mill])

            original, = lookup(action_id="2.1")["actions"]
            self.assertEqual(original["proposal"]["site"], "berries-99")
            self.assertEqual(original["receipt"]["receipt_status"], "accepted")
            self.assertEqual(original["evidence"][0]["structure_id"], 101)
            self.assertEqual(lookup(entity="M101")["match_count"], 1)
            self.assertEqual(lookup(entity=68)["status"], "not_found")
            unsent, = lookup(action_id="1.1")["actions"]
            self.assertEqual(unsent["receipt"]["delivery"], "not_sent")
            sent, = lookup(sequence=19)["actions"]
            self.assertEqual((sent["receipt"]["delivery"], sent["receipt"]["receipt_status"]), ("sent", "unknown"))
            self.assertFalse(sent["evidence"])

    def test_worker_read_shows_returning_and_other_worker_on_the_old_farm(self):
        center = entity(10, "town_center")
        farm = dict(entity(51, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        berries = entity(61, "berries", food=100)
        returning = dict(entity(11, action=609, target=10, food=8), secondary_target=61)
        peer = entity(12, action=609, target=51)
        snapshot = sample(12, center, farm, berries, returning, peer)
        order = dict(action="gather", action_id="2.1", game_s=11, actors=[11], target=61,
                     work_reassignment=dict(previous_jobs=[dict(worker=11, kind="farm", source_id=51)]))
        view = turn_view(snapshot)
        result = inspect_workers(dict(actors=["V11", 88]), view, (), [order])
        current, missing = result["workers"]
        self.assertEqual((current["current_job"]["phase"], current["carrying"]),
                         ("returning_to_dropoff", {"food": 8}))
        self.assertEqual(current["previous_source"]["other_workers"], [12])
        self.assertEqual(missing["status"], "unavailable")
        self.assertIsNone(missing["carrying"])

    def test_ledger_keeps_observed_spending_and_unattributed_changes_apart(self):
        farmer = entity(11, action=609, target=51, food=10)
        farm = dict(entity(51, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        receipt = dict(sequence=1, verb=2, code=2, target=10, game_s=11, food_before=55)
        history = [sample(10, farmer, farm, food=55), sample(11, farmer, farm, food=5, receipt=receipt),
                   sample(12, farmer, farm, food=9),
                   sample(13, dict(farmer, food=0), farm, food=19)]
        order = dict(action="train", sequence=1, target=10, game_s=11)
        result = inspect_ledger(dict(resource="food"), turn_view(history[-1]), history, [order])
        self.assertEqual((result["observed_window_game_s"], result["net_change"]), (3, -36))
        self.assertEqual((result["observed_income"], result["spending_by_action"]), (10, {"train": 50}))
        self.assertEqual(result["unattributed_net_change"], 4)
        missing = inspect_ledger(dict(resource="stone"), turn_view(history[-1]), history, [])
        self.assertIsNone(missing["current_stock"])
        self.assertIsNone(missing["unattributed_net_change"])

    def test_wait_and_review_distinguish_arrival_stopping_and_actual_harvest(self):
        berries = entity(61, "berries", food=100)
        worker = entity(11, action=610, target=61, food=5, position=(6, 7, 0))
        original = sample(15, worker, berries)
        walking = sample(16, dict(worker, position=(7, 7, 0)), berries)
        arrived = sample(17, dict(worker, action=609, position=(12, 12, 0)), berries)
        harvest = sample(18, dict(arrived.entities[11], food=6), berries)
        stopped = sample(19, dict(harvest.entities[11], action=606, order=706, target=-1), berries)
        raw = [
            dict(event="unit_arrived", actors=[11], point=[12, 12]),
            dict(event="workers_stopped", actors=[11]),
            dict(event="work_started", actors=[11], target="B61"),
        ]
        conditions = read_wait_conditions(raw, original)
        self.assertIsNone(first_wait_match(conditions, [original, walking]))
        for condition, second in zip(conditions, (17, 19, 18)):
            with self.subTest(event=condition["event"]):
                match = first_wait_match([condition], [original, walking, arrived, harvest, stopped])
                self.assertEqual(match["game_s"], second)
        review = read_review_if(dict(all=[raw[2]]), snapshot=original)
        self.assertEqual(evaluate_review(review, {}, history=[original, walking, arrived])["status"], "pending")
        result = evaluate_review(review, {}, history=[original, walking, arrived, harvest, stopped])
        self.assertEqual(result["status"], "met")
        self.assertEqual(result["readings"][0]["harvest"][11]["carried_gain"], 1)


class BatchPreviewTests(TestCase):
    def setUp(self):
        self.snapshot = replace(sample(20, entity(10, "town_center", position=(25, 25, 0)),
                                       entity(20, "town_center", position=(33, 25, 0)),
                                       *(entity(ident, position=(24, 25, 0)) for ident in (30, 31, 32)),
                                       wood=120, food=75), camera=(25, 25, 0), farm_available=True, age=0)
        self.view = turn_view(self.snapshot)
        self.context = describe_feudal_turn(self.view, (), (), (), {}, None, post_feudal=False)

    def preview(self, actions, **kwargs):
        return batch_preview(dict(actions=actions), self.view, self.context, (), [], turn=4, site_reviews={}, **kwargs)

    def test_batch_reports_when_separate_build_orders_leave_a_carcass_without_workers(self):
        houses = {ident: dict(entity(ident, "house", position=(x, 21, 0)), build_points=0, required_points=25,
                              hit_points=1, max_hit_points=550) for ident, x in ((51, 23), (52, 29))}
        sheep = dict(entity(61, "livestock", food=83, position=(23, 26, 0)), life_state="dead")
        farmers = {ident: dict(self.snapshot.entities[ident], action=613, target=61) for ident in (30, 31)}
        frame = replace(self.snapshot, entities={**self.snapshot.entities, **houses, **farmers, 61: sheep})
        self.view = turn_view(frame)
        self.context = describe_feudal_turn(self.view, (), (), (), {}, None, post_feudal=False)
        house_orders = [dict(action="continue_build", target=f"H{target}", actors=[actor], reassign=True)
                        for target, actor in ((51, 30), (52, 31))]
        first, second = self.preview(house_orders)["actions"]
        self.assertEqual([first["status"], second["status"]], ["ready_to_attempt", "ready_to_attempt"])
        self.assertNotIn("carcasses_left_unattended", first["workforce_change"])
        self.assertEqual(second["workforce_change"]["carcasses_left_unattended"],
                         [dict(target="F61", remaining=83, workers_before=[31], workers_after=[])])
        relief = dict(action="gather", resource="livestock", actors=[32], target="F61")
        for row in self.preview([relief, *house_orders])["actions"]:
            self.assertEqual(row["status"], "ready_to_attempt")
            self.assertNotIn("carcasses_left_unattended", row["workforce_change"])

    def test_build_with_only_a_foundation_target_does_not_stop_independent_actions(self):
        house = dict(action="build", building="house", actors=[30], target=51)
        move = dict(action="move", actors=[31], point=[30, 25])
        result = self.preview([house, move])
        rejected, independent = result["actions"]
        self.assertEqual(rejected["reason_code"], "invalid_parameters")
        self.assertIn("continue_build", rejected["message"])
        self.assertEqual(independent["status"], "ready_to_attempt")

    def test_invalid_housing_parameters_do_not_block_a_different_worker_from_building_a_farm(self):
        house = dict(action="build", building="house", actors=[30], point=[25, 17], preserve_farm_space=True)
        farm = dict(action="build", building="farm", actors=[31], site="T10", depends_on=[1])
        rejected, independent = self.preview([house, farm])["actions"]
        self.assertEqual(rejected["reason_code"], "invalid_parameters")
        self.assertEqual(independent["status"], "ready_to_attempt")
        self.assertEqual(independent["resolved"]["actors"], [31])
        self.assertEqual(independent["ignored_dependencies"], [dict(action_id="4.1", status="not_sent",
                                                                    reason_code="invalid_parameters")])

        same_worker = self.preview([house, dict(farm, actors=[30])])["actions"][1]
        self.assertEqual(same_worker["status"], "dependency_unmet")

    def test_grouped_farm_preview_reserves_distinct_tiles_without_changing_observations(self):
        farm = dict(action="build", building="farm", actors=[30, 31, 32], site="T10")
        train = dict(action="production", operation="train", item="villager", target="T10")
        tasks = actions_for_tasks(EARLY_ECONOMY, [objective.key for objective in EARLY_ECONOMY.objectives])
        for match_tasks in (None, lambda order: matched_tasks(tasks, order)):
            report = self.preview([farm, train], match_tasks=match_tasks)
            self.assertEqual(report["sent_actions"], 0)
            self.assertEqual(report["budget"]["estimated_cost_of_feasible_steps"], {"wood": 120, "food": 50})
            self.assertEqual(report["budget"]["projected_remaining"]["wood"], 0)
            group, training = report["actions"]
            self.assertEqual(group["status"], "partial_preview")
            first, second, outside = group["children"]
            self.assertEqual((outside["actor"], outside["status"]), (32, "outside_budget"))
            footprints = [footprint_tiles(footprint_bounds(row["resolved"]["point"], "farm"))
                          for row in (first, second)]
            self.assertFalse(footprints[0] & footprints[1])
            self.assertEqual(training["status"], "ready_to_attempt")
            self.assertEqual(training["workforce_change"], {"pending_villagers_added": 1})
            self.assertNotIn("workforce_change", outside)
        self.assertEqual(self.context.construction, [])
        self.assertEqual((self.view.snapshot.wood, self.view.snapshot.food), (120, 75))

    def test_preview_rejects_legacy_training_count_without_consuming_budget(self):
        for count in (2, -4, "2", True, 99):
            with self.subTest(count=count):
                result = self.preview([dict(action="train", target="T10", count=count),
                                       dict(action="train", target="T10")])
                invalid, valid = result["actions"]
                self.assertEqual(invalid["reason_code"], "invalid_production_count")
                self.assertEqual(valid["status"], "ready_to_attempt")
                self.assertEqual(result["budget"]["projected_remaining"]["food"], 25)

    def test_preview_distinguishes_new_farm_work_from_switching_farms_or_moving(self):
        tree = entity(50, "wood", wood=100, position=(21, 27, 0))
        farm = dict(entity(51, "farm", position=(28, 26, 0)), build_points=15, required_points=15,
                    hit_points=480, max_hit_points=480)
        empty_farm = dict(farm, id=52, position=(28, 31, 0))
        entities = {**self.snapshot.entities, 30: dict(self.snapshot.entities[30], action=609, target=50),
                    31: dict(self.snapshot.entities[31], action=609, target=51), 50: tree, 51: farm, 52: empty_farm}
        self.view = turn_view(replace(self.snapshot, entities=entities))
        self.context = describe_feudal_turn(self.view, (), (), (), {}, None, post_feudal=False)
        build = dict(action="build", building="farm", actors=[30], site="T10")
        gather = dict(action="gather", resource="food", actors=[31], target="P52", reassign=True)
        opening, exchange = self.preview([build, gather])["actions"]
        self.assertEqual([opening["status"], exchange["status"]], ["ready_to_attempt", "ready_to_attempt"])
        self.assertEqual(opening["workforce_change"]["resource_worker_delta_if_applied"], {"wood": -1})
        self.assertEqual(opening["workforce_change"]["after_construction_if_gathering"],
                         dict(resource="food", resource_worker_delta={"wood": -1, "food": 1}))
        self.assertEqual(exchange["workforce_change"]["resource_worker_delta_if_applied"], {"food": 0})

        move = dict(action="move", actors=[30], point=[30, 25], reassign=True)
        moving, = self.preview([move])["actions"]
        self.assertEqual(moving["workforce_change"],
                         dict(previous_jobs={"wood": 1}, resource_worker_delta_if_applied={"wood": -1}))

    def test_batch_reports_queue_conflict_and_projected_food_shortage(self):
        train = dict(action="production", operation="train", item="villager", target="T10")
        result = self.preview([train, train, dict(train, target="T20")])
        first, same_queue, short = result["actions"]
        self.assertEqual(first["status"], "ready_to_attempt")
        self.assertEqual(same_queue["reason_code"], "batch_queue_conflict")
        self.assertEqual(short["reason_code"], "insufficient_food")
        self.assertEqual(short["shortfall_against_projected_stock"], {"food": 25})
        self.assertEqual(result["budget"]["requested_cost_shortfall"], {"food": 75})

    def test_reserved_upgrade_food_blocks_only_training_in_a_mixed_batch(self):
        camp = dict(entity(43, "lumber_camp", position=(29, 27, 0)), build_points=35, required_points=35,
                    hit_points=600, max_hit_points=600)
        mill = dict(entity(44, "mill", position=(22, 31, 0)), build_points=35, required_points=35,
                    hit_points=600, max_hit_points=600)
        tree = entity(51, "wood", wood=100, position=(21, 26, 0))
        frame = replace(self.snapshot, food=479, feudal_state=-1, feudal_food_cost=500, villager_food_cost=50,
                        entities={**self.snapshot.entities, 43: camp, 44: mill, 51: tree})
        self.view = turn_view(frame)
        self.context = describe_feudal_turn(self.view, (), (), (), {}, None, post_feudal=False)
        tasks = dict(rows=[
            dict(objective="villagers", target=3, checked=True),
            dict(objective="lumber_camp", checked=True), dict(objective="mill", checked=True),
            dict(objective="feudal", checked=False),
        ])
        result = self.preview([
            dict(action="production", operation="train", item="villager", target="T10"),
            dict(action="build", building="farm", actors=[31], site="T10"),
            dict(action="gather", resource="wood", actors=[32], target="W51"),
        ], task_mode=True, task_profile=EARLY_ECONOMY, task_panel=tasks)
        training, farm, gather = result["actions"]
        self.assertEqual(training["reason_code"], "upgrade_food_reserved")
        self.assertEqual(training["details"]["food_after_training"], 429)
        self.assertEqual([farm["status"], gather["status"]], ["ready_to_attempt", "ready_to_attempt"])
        self.assertEqual(result["budget"]["estimated_cost_of_feasible_steps"], {"wood": 60})

    def test_short_queue_checks_remaining_stock_and_reserves_early_economy_upgrade_mid_group(self):
        train = dict(action="production", operation="train", item="villager", target="T10", count=3)
        move = dict(action="move", actors=[31], point=[30, 25])
        preview = self.preview([train, move])
        group, independent = preview["actions"]
        self.assertEqual(group["status"], "partial_preview")
        self.assertEqual([child["status"] for child in group["children"]], ["ready_to_attempt", "blocked", "not_attempted"])
        self.assertEqual(group["children"][1]["reason_code"], "insufficient_food")
        self.assertEqual(independent["status"], "ready_to_attempt")
        self.assertEqual(preview["budget"]["estimated_requested_cost"], {"food": 150})
        self.assertEqual(preview["budget"]["estimated_cost_of_feasible_steps"], {"food": 50})

        camp = dict(entity(43, "lumber_camp", position=(29, 27, 0)), build_points=35, required_points=35,
                    hit_points=600, max_hit_points=600)
        mill = dict(entity(44, "mill", position=(22, 31, 0)), build_points=35, required_points=35,
                    hit_points=600, max_hit_points=600)
        frame = replace(self.snapshot, food=560, feudal_state=-1, feudal_food_cost=500, villager_food_cost=50,
                        entities={**self.snapshot.entities, 43: camp, 44: mill})
        self.view = turn_view(frame)
        self.context = describe_feudal_turn(self.view, (), (), (), {}, None, post_feudal=False)
        tasks = dict(rows=[dict(objective="villagers", target=4, checked=False),
                           dict(objective="lumber_camp", checked=True), dict(objective="mill", checked=True),
                           dict(objective="feudal", checked=False)])
        group, = self.preview([train], task_mode=True, task_profile=EARLY_ECONOMY, task_panel=tasks)["actions"]
        self.assertEqual(group["workforce_change"], dict(pending_villagers_added=1))
        self.assertEqual(group["children"][1]["reason_code"], "upgrade_food_reserved")

    def test_camera_defers_later_actions_and_actor_conflicts_remain_independent(self):
        move = dict(action="move", actors=[31], point=[30, 25])
        camera = dict(action="camera", target="T10")
        result = self.preview([camera, dict(move, depends_on=[1]), move])
        first, dependent, independent = result["actions"]
        self.assertTrue(first["requires_new_view_after"])
        for later in (dependent, independent):
            self.assertEqual((later["status"], later["reason_code"]), ("not_attempted", "camera_requires_new_view"))
        result = self.preview([move, dict(move, point=[30, 26]), camera])
        self.assertEqual(result["actions"][1]["reason_code"], "batch_actor_conflict")
        self.assertTrue(result["actions"][2]["requires_new_view_after"])

    def test_shift_follow_up_is_conditional_until_the_build_exists(self):
        house = dict(action="build", building="house", point=[25, 17], actors=[31])
        append = dict(action="move", actors=[31], point=[30, 25], queue=True, depends_on=[1])
        result = self.preview([house, append])
        first, after = result["actions"]
        self.assertEqual(first["status"], "ready_to_attempt")
        self.assertEqual(after["status"], "requires_live_check")
        self.assertEqual(after["live_check"]["after"], "4.1")
        self.assertEqual(after["workforce_change"]["timing"], "after_current_work")
        self.assertNotIn("resource_worker_delta_if_applied", after["workforce_change"])
