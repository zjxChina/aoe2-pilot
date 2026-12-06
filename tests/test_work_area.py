from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import map_command
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.observation.resource_report import dropoff_comparisons, dropoff_focus
from aoe2_pilot.adapters.aoe2.xs.observation.work_area import resource_work_area, summarize_work_areas
from xs_fixtures import entity, sample


class WorkAreaTests(unittest.TestCase):
    def test_delivery_review_distinguishes_a_distant_assigned_worker_from_on_site_work(self):
        center = entity(10, "town_center", position=(40, 135, 0))
        worker = entity(11, position=(44, 141, 0), target=52, action=610)
        tree = entity(52, "wood", wood=100, position=(155.5, 158.5, 0))
        view = replace(sample(20, center, worker, tree), camera=(151, 155, 0))
        area = resource_work_area(view, [], {52}, resource="wood")
        self.assertEqual(area["worker_ids"], [11])
        self.assertEqual(area["on_site_worker_ids"], [])
        self.assertEqual(area["off_site_worker_ids"], [11])
        report = {"wood": {"sites": []}}
        self.assertEqual(dropoff_focus(report, {"wood": area}), set())
        work = dropoff_comparisons(report, {"wood": area}, set())["wood"]["current_delivery"][0]
        self.assertEqual((work["assigned_workers"], work["workers_on_site"]), (1, 0))
        self.assertEqual(work["distance_basis"], "nearest_estimate")

    def test_long_trip_is_explicit_for_gathering_and_building(self):
        worker = entity(11, position=(40, 135, 0))
        distant = entity(52, "wood", wood=100, position=(155.5, 158.5, 0))
        nearby = entity(53, "wood", wood=100, position=(58.5, 136.5, 0))
        view = replace(sample(20, worker, distant, nearby), camera=(154, 155, 0))
        request = dict(action="gather", target="W52", actors=[11], reassign=True)
        blocked = parse_decision(request, view.entities, map_actions=True, feudal=True)
        with self.assertRaises(ActionCheckError) as error:
            command_from(blocked, view, view)
        self.assertEqual(error.exception.reason_code, "long_villager_travel")
        self.assertGreater(error.exception.details["worker_travel_tiles"][11], 100)
        allowed = parse_decision(dict(request, allow_long_travel=True), view.entities, map_actions=True, feudal=True)
        self.assertEqual(command_from(allowed, view, view), 5)
        close = parse_decision(dict(request, target="W53"), view.entities, map_actions=True, feudal=True)
        self.assertEqual(command_from(close, view, view), 5)
        build = dict(action="build", point=[154, 156], building="lumber_camp", actors=[11])
        proposal = parse_decision(build, view.entities, map_actions=True, feudal=True)
        with self.assertRaises(ActionCheckError) as error:
            map_command(proposal, view, view, (1616, 909))
        self.assertEqual(error.exception.reason_code, "long_villager_travel")
        proposal = parse_decision(dict(build, allow_long_travel=True), view.entities, map_actions=True, feudal=True)
        self.assertEqual(map_command(proposal, view, view, (1616, 909)), 3)

    def test_mine_area_keeps_stone_delivery_separate_from_gold(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        stone = entity(41, "stone", food=350, position=(28.5, 21.5, 0))
        gold = entity(42, "gold", wood=800, position=(28.5, 22.5, 0))
        miner = dict(entity(12, target=41, action=609, position=(21, 20, 0)), stone=10, secondary_target=10)
        worker = entity(13, position=(25, 20, 0))
        before = replace(sample(10, center, stone, gold, miner, worker), camera=(27, 21, 0),
                         minerals={"stone": 200, "gold": 100})
        after = replace(sample(11, center, stone, gold, dict(miner, stone=0), worker), camera=before.camera,
                        minerals={"stone": 210, "gold": 100})
        returning = resource_work_area(before, [], {41, 42}, resource="stone")
        self.assertEqual(returning["carried_units"], 10)
        self.assertEqual(returning["returning_worker_ids"], [12])
        self.assertNotIn("confirmed_delivery", returning)
        self.assertIsNone(resource_work_area(before, [], {41, 42}, resource="gold"))
        area = resource_work_area(after, [before], {41, 42}, resource="stone")
        self.assertEqual(area["confirmed_delivery"]["id"], 10)
        order = resolve_build_site(dict(action="build", building="mining_camp", actors=[13], site="stone"),
                                   after.entities, after, (1621, 909), {"stone": area})
        self.assertEqual(order["site_grounding"]["source_ids"], [41])
        self.assertEqual(order["site_grounding"]["stock"], "stone")

    def test_counts_each_observed_delivery_and_reports_compatible_finished_alternatives(self):
        center = entity(10, "town_center", position=(10, 10, 0))
        for resource, source_kind, facility in (
                ("wood", "wood", "lumber_camp"), ("food", "berries", "mill"),
                ("gold", "gold", "mining_camp"), ("stone", "stone", "mining_camp")):
            with self.subTest(resource=resource):
                source = entity(51, source_kind, position=(20, 10, 0), wood=200, food=200)
                near = dict(entity(20, facility, position=(19, 10, 0)), build_points=30, required_points=30)
                in_progress = dict(near, id=21, position=(18, 10, 0), build_points=5)
                unrelated = dict(near, id=22, kind="house")
                workers = [entity(ident, target=51, position=(11, 10, 0)) for ident in (11, 12)]

                def tick(second, bank, first, second_worker):
                    a, b = (dict(worker, secondary_target=10, **{resource: load})
                            for worker, load in zip(workers, (first, second_worker)))
                    state = sample(second, center, near, in_progress, unrelated, source, a, b)
                    if resource in ("wood", "food"):
                        return replace(state, **{resource: bank})
                    return replace(state, minerals={resource: bank})

                samples = [tick(10, 100, 10, 0), tick(11, 110, 0, 0),
                           tick(11, 110, 0, 10), tick(11, 120, 0, 0),
                           tick(12, 120, 10, 10), tick(13, 140, 0, 0), tick(14, 140, 10, 10)]
                # A stock increase of ten cannot corroborate both workers unloading ten each.
                now = tick(15, 150, 0, 0)
                future = tick(16, 170, 0, 0)
                area = resource_work_area(now, [*samples, future], {51}, resource=resource)
                self.assertEqual(area["confirmed_delivery"]["game_s"], 13)
                work = dropoff_comparisons({resource: {"sites": []}}, {resource: area}, set())[resource]["current_delivery"][0]
                self.assertEqual(work["delivery_history"], dict(window_game_s=100, by_dropoff=[dict(
                    id=10, kind="town_center", delivery_count=3, worker_ids=[11, 12],
                    first_game_s=11, last_game_s=13, observed_span_game_s=2)]))
                self.assertEqual(work["nearest_other_dropoffs"], [dict(id=20, kind=facility, straight_tiles=0.7)])

    def test_offscreen_wood_workers_remain_visible_as_a_revisit_option(self):
        center = entity(10, "town_center", position=(31, 30, 0))
        visible_tree = entity(50, "wood", wood=100, position=(42.5, 29.5, 0))
        visible_worker = entity(11, target=50, action=613)
        carrying = [entity(ident, target=70, wood=3, action=613, position=(17, y, 0))
                    for ident, y in ((12, 31), (13, 32))]
        before = sample(10, center, visible_tree, visible_worker, *carrying)
        loading = sample(11, center, visible_tree, visible_worker, *(dict(row, wood=4) for row in carrying))
        returning = replace(sample(12, center, visible_tree, visible_worker,
                                   *(dict(row, wood=9, position=(21, 31, 0), secondary_target=10) for row in carrying)),
                            camera=(41, 30, 0))
        steps = {"left": [35, 30], "right": [46, 30]}
        area = resource_work_area(returning, [before, loading], {50}, resource="wood", camera_steps=steps)
        self.assertTrue(area["estimated_tile"])
        self.assertEqual(area["tile"], [17, 31])
        self.assertEqual(area["worker_ids"], [12, 13])
        self.assertEqual(area["current_resource_ids"], [])
        self.assertEqual(area["toward"], "left")
        self.assertEqual(area["nearest_dropoff"]["kind"], "town_center")
        self.assertEqual(resource_work_area(returning, [before], {50}, resource="wood")["tile"], [42.5, 29.5])
        decision = parse_decision({"action": "camera", "site": "W1"}, returning.entities, map_actions=True,
                                  feudal=True, survey_sites=[area], camera_steps=steps)
        self.assertEqual(decision["point"], [35, 30])
        self.assertEqual(decision["site_destination"], {"site": "W1", "tile": [17, 31]})
        self.assertEqual(map_command(decision, returning, returning, (1621, 909)), 4)

    def test_new_work_targets_are_a_revisit_option_and_not_current_gather_targets(self):
        center = entity(10, "town_center", position=(10, 10, 0))
        nearby = entity(41, "wood", wood=50, position=(13.5, 10.5, 0))
        remote = entity(42, "wood", wood=50, position=(22.5, 10.5, 0))
        worker = entity(11, target=41, action=613, wood=10)
        before = sample(5, center, nearby, remote, worker)
        old = resource_work_area(before, [], {41, 42}, resource="wood")
        returning = dict(worker, target=10, secondary_target=42, position=(11, 10, 0))
        full = sample(10, center, returning)
        after = replace(sample(11, center, dict(returning, wood=0), wood=160), camera=(10, 10, 0))
        area = resource_work_area(after, [before, full], set(), old, resource="wood")
        self.assertEqual(area["previous_tile"], [13.5, 10.5])
        self.assertEqual(area["tile"], [22.5, 10.5])
        self.assertEqual(area["moved_workers"], [{"id": 11, "from_tile": [13.5, 10.5], "to_tile": [22.5, 10.5]}])
        self.assertEqual(area["current_resource_ids"], [])
        self.assertEqual(area["confirmed_delivery"]["id"], 10)
        targets = after.entities
        later = replace(after, game_s=12)
        unchanged = resource_work_area(later, [before, full, after], set(), area, resource="wood")
        summary = summarize_work_areas({"wood": unchanged})["wood"][0]
        self.assertEqual(summary["site"], "W1")
        self.assertEqual(summary["workers"], 1)
        self.assertEqual(summary["visible_sources"], 0)
        self.assertEqual(summary["last_confirmed_delivery"]["kind"], "town_center")
        self.assertEqual(summary["nearest_dropoff"]["straight_tiles"], 10.0)
        self.assertEqual(summary["last_relocation"],
                         {"game_s": 11, "from_tile": [13.5, 10.5],
                          "from_nearest_dropoff": {"id": 10, "kind": "town_center", "straight_tiles": 1.0}})
        decision = parse_decision({"action": "camera", "site": "W1"}, targets, map_actions=True,
                                  feudal=True, survey_sites=[area])
        self.assertEqual(map_command(decision, after, after, (1621, 909)), 4)
        with self.assertRaises(ValueError):
            parse_decision({"action": "gather", "target": 42, "actors": [11]}, targets,
                           map_actions=True, feudal=True, survey_sites=[area])

    def test_food_area_combines_farmers_and_berry_gatherers_with_their_actual_dropoff(self):
        center = entity(10, "town_center", position=(10, 10, 0))
        fruit = entity(41, "berries", food=50, position=(22.5, 10.5, 0))
        farm = dict(entity(42, "farm", position=(24.5, 10.5, 0)), build_points=15, required_points=15)
        farmer = entity(11, target=42, action=613)
        returning = dict(entity(12, target=10, action=613, food=10, position=(11, 10, 0)), secondary_target=41)
        before = sample(10, center, fruit, farm, farmer, returning)
        after = replace(sample(11, center, farm, farmer, dict(returning, food=0), food=60, wood=126), camera=(10, 10, 0))
        area = resource_work_area(after, [before], {42}, resource="food")
        self.assertEqual(area["site"], "F1")
        self.assertEqual(area["work_sources"], {"berries": 1, "farm": 1})
        self.assertEqual(area["confirmed_delivery"]["id"], 10)
        self.assertEqual(area["dropoff_building"], "mill")
        self.assertTrue(area["can_afford_dropoff"])

    def test_secondary_site_can_be_selected_without_changing_the_main_group(self):
        near = entity(51, "wood", wood=100, position=(30.5, 30.5, 0))
        far = entity(52, "wood", wood=100, position=(40.5, 30.5, 0))
        neighbor = entity(53, "wood", wood=100, position=(41.5, 30.5, 0))
        workers = [entity(11, target=51), entity(12, target=51), entity(13, target=52)]
        view = replace(sample(15, near, far, neighbor, *workers), camera=(35, 30, 0))
        area = resource_work_area(view, [], {51, 52, 53}, resource="wood")
        self.assertEqual(area["assigned_count"], 3)
        self.assertEqual(area["worker_ids"], [11, 12])
        self.assertEqual(area["outside_main_worker_ids"], [13])
        other = area["other_area"]
        self.assertEqual(other["site"], "W2")
        self.assertEqual(other["worker_ids"], [13])
        order = resolve_build_site(dict(action="build", building="lumber_camp", actors=[13], site="W2"),
                                   view.entities, view, (1621, 909), {"wood": area})
        self.assertEqual(order["resource_id"], 52)
