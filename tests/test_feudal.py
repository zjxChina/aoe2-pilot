from collections import deque
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import (
    evaluate_feudal, feudal_prompt, feudal_queue_feedback, prerequisite_building_progress,
)
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from, partial_gather_dispatch, record_action_failure
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import END, MAGIC, ROW, decode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import build_observation, visible_resource_stats
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import planned_building_budget
from xs_fixtures import entity, sample
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import workforce_context


class FeudalTests(unittest.TestCase):
    def test_production_feedback_counts_accepted_orders_without_a_later_birth(self):
        center = entity(99, "town_center")
        start = replace(sample(5, center), population=6, cap=10, created=5)
        orders = [dict(action="train", target=99, game_s=8, code=2),
                  dict(action="train", target=99, game_s=11, code=2),
                  dict(action="train", target=99, game_s=12, code=3),
                  dict(action="train", target=99, game_s=18, code=2)]
        later = replace(start, game_s=15)
        filled = town_center_production(later, [start], orders)
        self.assertEqual(filled["population_room"], 4)
        self.assertEqual(filled["centers"], [{"id": 99, "tag": "T99", "accepted_pending_birth_at_least": 2,
                                              "last_training_game_s": 11,
                                              "player_births_since_last_training_receipt": None}])
        after = replace(later, game_s=16, created=6, population=7)
        self.assertEqual(town_center_production(after, [start], orders)["centers"][0]["accepted_pending_birth_at_least"], 1)
        self.assertIsNone(town_center_production(after, [], orders)["centers"][0]["accepted_pending_birth_at_least"])
        prompt = feudal_prompt(later, orders, {}, [], None, production=filled)
        self.assertIn('"accepted_pending_birth_at_least": 2', prompt)
        self.assertNotIn("can_train_now", prompt)

    def test_training_intent_stays_visible_after_birth_without_assigning_a_worker(self):
        center = entity(99, "town_center")
        observed = sample(5, center, food=200)
        decision = parse_decision(dict(action="train", target=99, reason="预备一名采食者"),
                                  observed.entities, feudal=True)
        accepted = dict(decision, game_s=8, code=2, player_villagers_created_at_receipt=6)
        rejected = dict(decision, game_s=9, code=3, training_intent="另一个计划")
        current = replace(observed, game_s=35, created=7)
        production = town_center_production(current, [observed], [accepted, rejected])
        self.assertEqual(production["recent_training_intents"],
                         [dict(game_s=8, town_center=99, reason="预备一名采食者", player_births_since_receipt=1)])
        prompt = feudal_prompt(current, [accepted, rejected], {}, [], None, production=production)
        self.assertIn("预备一名采食者", prompt)
        self.assertNotIn("另一个计划", prompt)

    def test_queue_feedback_distinguishes_population_block_from_research(self):
        center = entity(99, "town_center")
        baseline = replace(sample(4, center), created=4)
        orders = [dict(action="train", target=99, sequence=2, game_s=7, code=2),
                  dict(action="train", target=99, sequence=3, game_s=12, code=2),
                  dict(action="research_feudal", target=99, sequence=4, game_s=14, code=9),
                  dict(action="train", target=99, sequence=5, game_s=35, code=2)]
        queued = replace(baseline, game_s=28, population=6, cap=6, feudal_state=4, created=5)
        feedback = feudal_queue_feedback(queued, [baseline, queued], orders)
        self.assertEqual(feedback, dict(state="queued", town_center=99, population_room=0,
                                       queued_game_seconds=14, queue_head="earlier_villager_likely",
                                       earlier_villagers_pending_at_least=1, likely_blocker="population_full"))
        self.assertIn("队首村民很可能卡在人口上限", feudal_prompt(queued, orders, {}, [], None, research_queue=feedback))
        has_room = feudal_queue_feedback(replace(queued, cap=11), [baseline], orders)
        self.assertNotIn("likely_blocker", has_room)
        no_pending = feudal_queue_feedback(replace(queued, created=6), [baseline], orders)
        self.assertEqual(no_pending["queue_head"], "unknown")
        self.assertEqual(feudal_queue_feedback(queued, [], orders)["queue_head"], "unknown")
        self.assertEqual(feudal_queue_feedback(queued, [baseline], orders[2:])["queue_head"], "unknown")
        active = replace(queued, game_s=40, feudal_state=2)
        self.assertEqual(feudal_queue_feedback(active, [baseline], orders), {"state": "researching"})
        self.assertIsNone(feudal_queue_feedback(replace(active, feudal_state=3), [baseline], orders))

    def test_age_and_native_technology_state_decode_separately(self):
        head = ROW.pack(MAGIC, 42, 30, 1, 6, 1000, 7, 8, 150, 510, 8000, 9000, 0, 6, END)
        age = ROW.pack(MAGIC, 42, 30, 16, 0, 101, 2, 0, 0, 0, 0, 0, 0, 0, END)
        tail = ROW.pack(MAGIC, 42, 30, 8, 2, *([0] * 9), END)
        state = decode(head + age + tail, 42)
        self.assertEqual((state.age, state.feudal_state), (0, 2))

    def test_game_costs_override_legacy_estimates_for_budget_and_dispatch(self):
        header = ROW.pack(MAGIC, 42, 30, 1, 6, 1000, 7, 8, 90, 410, 8000, 9000, 0, 6, END)
        mill = ROW.pack(MAGIC, 42, 30, 24, 10, 68, 0, 0, 85000, 0, 0, 0, 0, 0, END)
        costs = ROW.pack(MAGIC, 42, 30, 25, 101, 83, 100, 0, 400, 40000, 0, 0, 0, 0, END)
        tail = ROW.pack(MAGIC, 42, 30, 8, 3, *([0] * 9), END)
        view = decode(header + mill + costs + tail, 42)
        center = entity(99, "town_center")
        ready = replace(view, entities={99: center}, age=0, feudal_state=1)
        self.assertEqual(ready.building_cost("mill"), 85)
        self.assertEqual(ready.building_cost("farm"), 60)
        self.assertEqual(ready.feudal_research_seconds, 100)
        self.assertEqual(ready.training_food, 40)
        self.assertEqual(command_from(dict(action="research_feudal", target=99), ready, ready), 8)
        self.assertEqual(command_from(dict(action="train", target=99), ready, replace(ready, food=41)), 2)
        prompt = feudal_prompt(ready, [], {}, [], None)
        self.assertIn('"research_available": true', prompt)
        self.assertIn('"game_state": "ready"', prompt)
        self.assertNotIn("standard_building_prerequisite_met", prompt)
        self.assertIn('"feudal_food": 400', prompt)

    def test_plan_costs_and_building_progress_come_from_the_current_match(self):
        foundation = dict(entity(62, "mill"), build_points=5, required_points=35,
                          hit_points=50, max_hit_points=600)
        view = replace(sample(30, entity(61, "town_center"), foundation, wood=200), age=0, feudal_state=0,
                       building_wood_costs={"lumber_camp": 50, "mill": 50, "mining_camp": 50})
        items = [dict(planned_buildings=["mill"]), dict(planned_buildings=["barracks"])]
        budget = planned_building_budget(view, items)
        prompt = feudal_prompt(view, [], {}, [], None, building_budget=budget)
        allocation = json.loads(next(line.split("：", 1)[1] for line in prompt.splitlines()
                                     if line.startswith("当前调配表：")))
        self.assertEqual(allocation["planned_building_budget"], dict(wood_stock=200, total_wood=225, additional_wood=25))
        conditions = allocation["research_conditions"]
        progress = conditions.pop("building_progress")
        self.assertEqual(conditions,
                         dict(target_age="封建", game_state="not_ready", food_stock=50, food_cost=500))
        self.assertEqual(progress["under_construction_types"], ["mill"])
        self.assertEqual(progress["distinct_types_remaining"], 2)
        self.assertNotIn("alternative_buildings_by_wood_cost", prompt)
        self.assertIn('"under_construction": {"mill": 1}', prompt)

    def test_prerequisite_categories_and_latest_attempt_keep_distinct_evidence(self):
        owned = dict(completed={"mill": 2, "house": 1, "farm": 3}, under_construction={"lumber_camp": 1})
        last_placement = dict(building="lumber_camp", point=[40, 60], state="no_foundation_seen",
                              last_sent_game_s=10, action_id="18.1")
        last_attempt = dict(action="build", building="lumber_camp", game_s=20, action_id="20.2",
                            delivery="not_sent", reason_code="site_resources_unconfirmed")
        view = prerequisite_building_progress("feudal", owned, [last_placement], [last_attempt])
        self.assertEqual(view["completed_types"], ["mill"])
        self.assertEqual(view["under_construction_types"], ["lumber_camp"])
        self.assertEqual(view["distinct_types_remaining"], 1)
        self.assertEqual(view["latest_placement"], last_placement)
        self.assertEqual(view["latest_attempt"]["delivery"], "not_sent")
        self.assertEqual(view["latest_attempt"]["reason_code"], "site_resources_unconfirmed")
        owned["completed"]["lumber_camp"] = 1
        view = prerequisite_building_progress("feudal", owned, [], [])
        self.assertEqual(view["completed_types"], ["mill", "lumber_camp"])
        self.assertEqual(view["distinct_types_remaining"], 0)

    def test_upgrade_requires_a_model_selected_tc_ready_state_and_food(self):
        center = entity(99, "town_center")
        ready = replace(sample(5, center, entity(21), food=500), age=0, feudal_state=1)
        answer = {"action": "research_feudal", "target": 99}
        decision = parse_decision(answer, ready.entities, map_actions=True, feudal=True)
        for target in ("99", "T99"):
            self.assertEqual(parse_decision(dict(answer, target=target), ready.entities, map_actions=True, feudal=True),
                             decision)
        for target in ("T100", "M99", "V21", 21):
            with self.assertRaisesRegex(ValueError, "本轮己方城镇中心"):
                parse_decision(dict(answer, target=target), ready.entities, map_actions=True, feudal=True)
        self.assertEqual(command_from(decision, ready, ready), 8)
        with self.assertRaisesRegex(ValueError, "not_ready"):
            command_from(decision, ready, replace(ready, feudal_state=0))
        with self.assertRaisesRegex(ValueError, "500"):
            command_from(decision, ready, replace(ready, food=499))
        with self.assertRaises(ValueError):
            parse_decision(answer, ready.entities, map_actions=True)

    def test_replay_separates_confirmed_upgrade_from_standard_parameter_checks(self):
        command = dict(action="research_feudal", target=99, sequence=10, game_s=100)
        receipt = dict(sequence=10, target=99, game_s=100, food_before=505, code=9)
        trace = [
            replace(sample(1, food=0), age=0, feudal_state=0),
            replace(sample(100, food=5, receipt=receipt), age=0, feudal_state=2),
            replace(sample(170, food=66), age=0, feudal_state=2),
            replace(sample(230, food=100), age=1, feudal_state=3),
        ]
        standard = evaluate_feudal(trace, [command])
        self.assertTrue(standard["verified"])
        self.assertEqual(standard["goal_status"], "achieved")
        self.assertEqual(standard["research_command_status"], "completion_confirmed")
        self.assertTrue(all(standard["standard_checks"].values()))
        unfinished = evaluate_feudal(trace[:-1], [command])
        self.assertFalse(unfinished["verified"])
        self.assertEqual(unfinished["research_command_status"], "accepted")
        changed = [trace[0], replace(trace[1], food=15), replace(trace[-1], game_s=170)]
        faster_with_deposit = evaluate_feudal(changed, [command])
        self.assertTrue(faster_with_deposit["verified"])
        self.assertEqual(faster_with_deposit["observed_debit"], 490)
        self.assertFalse(any(faster_with_deposit["standard_checks"].values()))
        delayed = evaluate_feudal(trace[:-1] + [replace(trace[-1], game_s=250)], [command])
        self.assertTrue(delayed["verified"])
        self.assertFalse(delayed["standard_checks"]["observed_duration_matches"])
        unrelated = evaluate_feudal(trace, [{**command, "sequence": 11}])
        self.assertEqual(unrelated["goal_status"], "achieved")
        self.assertFalse(unrelated["verified"])
        self.assertEqual(unrelated["research_command_status"], "not_observed")

    def test_split_dispatch_records_all_requested_and_actual_sent_actors(self):
        workers = list(range(11, 19))
        current = sample(40, *(entity(worker) for worker in workers), entity(51, "wood", wood=100))
        decision = parse_decision(dict(action="gather", actors=workers, target=51, reassign=True),
                                  current.entities, map_actions=True, feudal=True)
        before_send = partial_gather_dispatch(decision)
        self.assertEqual(before_send, dict(status="not_sent", game_status="not_sent",
                                           requested_actors=workers, sent_actors=[], unsent_actors=workers))
        for code, status in ((None, "unknown"), (1, "accepted"), (3, "rejected")):
            with self.subTest(code=code):
                dispatch = partial_gather_dispatch(decision, sent=True, receipt_code=code)
                self.assertEqual(dispatch, dict(status="partially_sent", game_status=status,
                                                requested_actors=workers, sent_actors=workers[:6],
                                                unsent_actors=workers[6:]))

        failures = deque()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "actions.jsonl"
            record_action_failure(failures, path, 1, 40, {**decision, "dispatch": before_send}, "not_sent", "expired")
            self.assertEqual(failures[-1]["dispatch"], before_send)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["dispatch"], before_send)

    def test_prompt_separates_current_availability_from_recent_rejections(self):
        center = entity(99, "town_center")
        short = replace(sample(1737, center, food=239), age=0, feudal_state=1)
        later = replace(short, game_s=1753)
        research = parse_decision({"action": "research_feudal", "target": 99}, short.entities,
                                  map_actions=True, feudal=True)
        failures = deque(maxlen=3)
        with TemporaryDirectory() as directory:
            log = Path(directory) / "actions.jsonl"
            try:
                command_from(research, short, short)
            except ValueError as error:
                record_action_failure(failures, log, 178, short.game_s, research, "not_sent", str(error))
            gather = {"action": "gather", "target": 8453, "actors": [21], "resource": "berries"}
            record_action_failure(failures, log, 179, 1752, gather, "game_rejected", "派工未通过检查", code=3)
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        def state(snapshot):
            prompt = feudal_prompt(snapshot, [], {}, [], None, action_failures=list(failures))
            return json.loads(prompt.split("\n当前状态：", 1)[1].split("\n当前对象：", 1)[0])

        current = state(later)
        self.assertFalse(current["research_available"])
        self.assertEqual(current["food"], 239)
        self.assertEqual([(r["action"], r["status"]) for r in current["recent_action_failures"]],
                         [("research_feudal", "not_sent"), ("gather", "game_rejected")])
        self.assertEqual([e["turn"] for e in entries], [178, 179])
        self.assertEqual(entries[-1]["actors"], [21])
        self.assertEqual(entries[-1]["resource"], "berries")
        self.assertTrue(state(replace(later, food=500))["research_available"])
        self.assertFalse(state(replace(later, food=500, feudal_state=4))["research_available"])

    def test_paused_old_job_is_distinct_from_idle_movement_and_construction(self):
        ready = entity(1)
        stalled = entity(2, action=613)
        walking = entity(3, action=613)
        delivering = dict(entity(4, action=613), gold=4)
        building = dict(entity(5, action=602), order=702)
        working = entity(6, action=609, target=80)
        history = [sample(t, ready, stalled, dict(walking, position=(t / 10, 4, 0)), delivering,
                          building, working) for t in range(10, 31, 2)]
        current = history[-1]
        stats = workforce_context(current, history)
        self.assertEqual(stats["idle_ids"], [1])
        self.assertEqual(stats["stalled_ids"], [2])
        self.assertEqual(workforce_context(current, history[::5])["stalled_ids"], [])

    def test_workforce_tracks_current_jobs_and_loads_across_camera_changes(self):
        known_sources = sample(30, entity(81, "wood"), entity(82, "farm"), entity(83, "stone"))
        workers = (entity(1, target=81), entity(2, target=82), dict(entity(3, action=613), gold=4),
                   dict(entity(4, action=613), secondary_target=83),
                   dict(entity(5, target=82, action=602), order=702), entity(6), entity(7, target=99))
        current = sample(31, *workers)
        future = sample(32, entity(99, "gold"))
        stats = workforce_context(current, [known_sources, future])
        self.assertEqual(stats["gathering_by_resource"], {"food": 1, "wood": 1, "gold": 1, "stone": 1})
        self.assertEqual(stats["other_or_unknown"], 1)
        self.assertEqual(stats["idle_ids"], [6])

    def test_economy_observation_shows_occupied_farm_and_compatible_dropoff(self):
        center = entity(10, "town_center", position=(5, 5, 0))
        completed = dict(build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        farm = dict(entity(11, "farm", position=(6, 5, 0)), **completed)
        mill = dict(entity(12, "mill", position=(5, 7, 0)), **completed)
        camp = dict(entity(13, "lumber_camp", position=(10, 5, 0)), **completed)
        tree = entity(20, "wood", wood=100, position=(11, 5, 0))
        farmer = entity(21, action=609, target=11)
        snapshot = replace(sample(30, center, farm, mill, camp, tree, farmer), age=0, feudal_state=1)
        _, _, descriptions = build_observation(snapshot, Image.new("RGB", (800, 600)), [], map_actions=True)
        rows = {row["id"]: row for row in descriptions}
        self.assertEqual(rows[11]["assigned_workers"], [21])
        self.assertEqual(rows[20]["nearby_trees"], 1)
        self.assertEqual(rows[20]["nearest_dropoff"], {"id": 13, "kind": "lumber_camp", "tiles": 0.7})
        prompt = feudal_prompt(snapshot, [], {}, descriptions, None)
        self.assertIn('"completed": {"lumber_camp": 1, "mill": 1', prompt)

    def test_display_deduplication_preserves_unlabelled_action_targets(self):
        first = entity(54, "wood", wood=100, position=(30.5, 30.5, 0))
        nearby = entity(55, "wood", wood=70, position=(30.5, 31.0, 0))
        far = entity(56, "wood", wood=150, position=(65.5, 65.5, 0))
        berries = entity(57, "berries", food=125, position=(30.5, 31.0, 0))
        worker = entity(21, position=(29, 30, 0))
        view = replace(sample(20, first, nearby, far, berries, worker), camera=(30, 30, 0))
        size = (1621, 909)
        _, actions, descriptions = build_observation(view, Image.new("RGB", size), [], map_actions=True)
        self.assertEqual(set(actions), {21, 54, 55, 57})
        self.assertEqual(visible_resource_stats(view, size)["wood"], {"count": 2, "remaining": 170})
        self.assertTrue(next(row for row in descriptions if row["id"] == 57)["approx_screen"])
        order = parse_decision(dict(action="gather", target="B57", actors=[21]), actions, map_actions=True, feudal=True)
        self.assertEqual(command_from(order, view, view), 1)
        depleted = replace(view, entities={**view.entities, 57: dict(berries, food=0)})
        with self.assertRaisesRegex(ValueError, "已无可采资源"):
            command_from(order, view, depleted)


if __name__ == "__main__":
    unittest.main()
