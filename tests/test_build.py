"""Deterministic replays for construction and drop-off attribution."""

from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.trials.build_evidence import evaluate_build
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, local_activity, map_command, site_context
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import BUILDINGS, END, MAGIC, PACKET, encode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from xs_fixtures import entity, sample


def camp(build_points, hp, position=(9, 9, 0)):
    return dict(entity(80, "lumber_camp", position=position), build_points=build_points,
                required_points=35, hit_points=hp, max_hit_points=600)


class BuildTests(unittest.TestCase):
    def test_site_review_flags_a_small_group_or_a_distant_work_area_without_changing_the_point(self):
        center = entity(99, "town_center", position=(167, 116, 0))
        away = entity(11, position=(166, 170, 0))
        sparse = [entity(40 + i, "wood", wood=100, position=(172.5 + i, 119.5, 0)) for i in range(2)]
        snapshot = sample(10, center, away, *sparse)
        camp = dict(building="lumber_camp", resource_id=40, point=[173.5, 120.5])
        review = build_site_review(dict(camp, **site_context(camp, snapshot)))
        self.assertEqual(review["checks"], ["possible_footprint_overlap", "small_tree_group"])
        self.assertTrue(review["requires_confirmation"])
        self.assertEqual(review["site_resource"]["count"], 2)
        self.assertEqual(review["point"], camp["point"])
        barracks = dict(building="barracks", resource_id=None, point=[166.5, 170.5])
        audit = site_context(barracks, snapshot)
        self.assertEqual(audit["site_activity"]["town_center_tiles"], 54.5)
        self.assertEqual(build_site_review(dict(barracks, **audit))["checks"], ["far_from_current_economy"])
        self.assertEqual(local_activity(snapshot, (167, 116))["town_center_tiles"], 0)

    def test_house_touching_food_area_gets_review_while_farm_edge_can_be_used(self):
        center = entity(99, "town_center", position=(167, 116, 0))
        snapshot = sample(10, center)
        house = dict(building="house", resource_id=None, point=[170.5, 118.5])
        review = build_site_review(dict(house, **site_context(house, snapshot)))
        self.assertEqual(review["checks"], ["tight_food_area_edge"])
        self.assertFalse(review["requires_confirmation"])
        self.assertEqual(review["site_space"]["bounds"], [169, 117, 171, 119])
        self.assertEqual(review["site_space"]["neighbors"][0]["gap_tiles"], 0)
        farm = dict(house, building="farm", point=[170.5, 118.5])
        self.assertIsNone(build_site_review(dict(farm, **site_context(farm, snapshot))))

    def test_site_review_accepts_a_forest_edge_far_from_the_town_center(self):
        center = entity(99, "town_center", position=(15, 15, 0))
        forest = [entity(40 + i, "wood", wood=100, position=(60.5, 54.5 + i, 0)) for i in range(5)]
        snapshot = sample(10, center, *forest)
        camp = dict(building="lumber_camp", resource_id=42, point=[58.5, 56.5])
        placement = site_context(camp, snapshot)
        self.assertIsNone(build_site_review(dict(camp, **placement)))
        far = dict(camp, point=[32, 32])
        review = build_site_review(dict(far, **site_context(far, snapshot)))
        self.assertEqual(review["checks"], ["far_from_resource_group"])

    def test_farm_requires_live_unlock_and_manual_resource_buildings_need_no_anchor(self):
        worker = entity(11)
        view = replace(sample(10, worker), farm_available=False)
        answer = {"action": "build", "building": "farm", "point": [7, 5], "actors": [11]}
        farm = parse_decision(answer, view.entities, map_actions=True, feudal=True)
        with self.assertRaisesRegex(ValueError, "本局当前无法建造农田"):
            map_command(farm, view, view, (1280, 720))
        self.assertEqual(map_command(farm, view, replace(view, farm_available=True), (1280, 720)), 3)
        for building in ("mill", "lumber_camp", "mining_camp"):
            with self.subTest(building=building):
                build = parse_decision(dict(answer, building=building), view.entities, map_actions=True, feudal=True)
                self.assertIsNone(build["resource_id"])
                self.assertEqual(site_context(build, view)["site_resource_status"], "not_assessed")
                self.assertEqual(map_command(build, view, view, (1280, 720)), 3)
        with self.assertRaisesRegex(ValueError, "appropriate kind"):
            parse_decision(dict(answer, building="mill"), view.entities, map_actions=True)

    def test_build_packet_serializes_chosen_builder_and_site(self):
        raw = encode(123, 10, 3, BUILDINGS["lumber_camp"], [11], [9, 10])
        self.assertEqual(PACKET.unpack(raw),
                         (MAGIC, 123, 10, 3, 562, 1, 11, 9000, 10000, -1, -1, -1, END))

    def test_build_and_camera_requires_current_target_and_view(self):
        tree = entity(31, "wood", wood=100)
        worker = entity(11)
        observed = sample(4, tree, worker)
        answer = {"action": "build", "building": "lumber_camp", "resource_id": 31, "actors": [11],
                  "point": [5, 5]}
        decision = parse_decision(answer, observed.entities, map_actions=True)
        self.assertEqual(map_command(decision, observed, observed, (1621, 909)), 3)
        with self.assertRaisesRegex(ValueError, "空闲村民"):
            map_command(decision, observed, sample(5, tree, entity(11, action=609)), (1621, 909))
        with self.assertRaisesRegex(ValueError, "可确认地面之外"):
            map_command(dict(decision, point=[200, 200]), observed, observed, (1621, 909))
        with self.assertRaisesRegex(ValueError, "appropriate kind"):
            parse_decision(dict(answer, building="mill"), observed.entities, map_actions=True)

    def test_explicit_reassignment_can_reuse_gatherer_but_not_active_builder(self):
        tree = entity(31, "wood", wood=100)
        worker = entity(11, action=609, target=31)
        observed = sample(4, tree, worker)
        answer = {"action": "build", "building": "lumber_camp", "resource_id": 31, "actors": [11],
                  "point": [5.5, 5], "reassign": True}
        decision = parse_decision(answer, observed.entities, map_actions=True)
        self.assertEqual(map_command(decision, observed, observed, (1621, 909)), 6)
        answer.pop("reassign")
        self.assertTrue(parse_decision(answer, observed.entities, map_actions=True)["reassign"])
        constructing = sample(5, tree, dict(worker, action=602, order=702))
        with self.assertRaisesRegex(ValueError, "仍在施工"):
            map_command(decision, observed, constructing, (1621, 909))

    def test_camera_can_center_a_current_resource_at_the_edge(self):
        berries = entity(31, "berries", position=(1.5, 13.5, 0))
        observed = sample(4, berries)
        decision = parse_decision({"action": "camera", "target": 31}, observed.entities, map_actions=True)
        self.assertEqual(decision["point"], [1.5, 13.5])
        self.assertEqual(map_command(decision, observed, observed, (1621, 909)), 4)

    def test_same_building_requires_both_construction_and_deposit(self):
        builder = entity(11, action=602, target=80, position=(8, 8, 0))
        tc = entity(12, "town_center", position=(3, 3, 0))
        carry = entity(13, wood=10, position=(9, 8, 0))
        receipt = dict(sequence=1, code=4, wood_before=150)
        command = dict(action="build", building="lumber_camp", sequence=1, actors=[11],
                       resource="wood", resource_id=44, resource_position=[7, 8],
                       visible_group=[31, 32, 33, 34, 44], game_s=5, point=[9, 9])
        trace = [sample(4, entity(11), tc), sample(5, builder, tc, camp(0, 1), wood=50, receipt=receipt),
                 sample(6, builder, tc, camp(2, 10), wood=50),
                 sample(42, tc, camp(35, 600), carry, wood=50),
                 sample(43, tc, camp(35, 600), dict(carry, wood=0), wood=60)]
        outcome = evaluate_build(trace, [command])
        self.assertTrue(outcome["verified"])
        self.assertEqual(outcome["buildings"]["lumber_camp"]["deposit"]["worker_id"], 13)
        self.assertFalse(evaluate_build(trace[:-1], [command])["verified"])
        tc_deposit = sample(43, tc, camp(35, 600), dict(carry, wood=0, position=(3, 4, 0)), wood=60)
        self.assertFalse(evaluate_build(trace[:-1] + [tc_deposit], [command])["verified"])
        self.assertFalse(evaluate_build([trace[0], *trace[3:]], [command])["verified"])
        self.assertFalse(evaluate_build(trace, [dict(command, visible_group=[44])])["verified"])


if __name__ == "__main__":
    unittest.main()
