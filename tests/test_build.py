"""Deterministic replays for construction and drop-off attribution."""

from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError

from aoe2_pilot.adapters.aoe2.xs.trials.build_evidence import deposit, evaluate_build
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import (
    assess_build_site, build_site_review, local_activity, map_command, needs_site_review, site_context,
)
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import BUILDINGS, END, MAGIC, PACKET, encode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.observation.site_review import site_review_feedback, site_review_key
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
        self.assertEqual(review["checks"], ["possible_footprint_overlap", "small_tree_group",
                                            "small_wood_group_with_dropoff"])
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
        self.assertEqual(review["checks"], ["limited_passage_space", "tight_food_area_edge"])
        self.assertTrue(review["requires_confirmation"])
        self.assertFalse(needs_site_review(review, review, True))
        self.assertEqual(review["site_space"]["bounds"], [169, 117, 171, 119])
        self.assertEqual(review["site_space"]["neighbors"][0]["gap_tiles"], 0)
        self.assertIn("town_center 99 相隔 0 格", site_review_feedback(review))
        farm = dict(house, building="farm", point=[170.5, 118.5])
        farm_context = site_context(farm, snapshot)
        self.assertNotIn("passage_gaps", farm_context["site_space"])
        self.assertIsNone(build_site_review(dict(farm, **farm_context)))

    def test_nonfarm_passage_review_compares_facing_buildings_without_calling_corners_blocked(self):
        left = entity(30, "house", position=(6, 9, 0))
        right = entity(31, "house", position=(13, 9, 0))
        corner = entity(32, "house", position=(7, 7, 0))
        proposal = dict(building="barracks", resource_id=None, point=[9.5, 9.5])
        snapshot = sample(10, left, right, corner)
        decision = dict(proposal, **site_context(proposal, snapshot))
        review = build_site_review(decision)
        self.assertTrue(review["requires_confirmation"])
        self.assertIsNone(review["blocked_by"])
        self.assertEqual([(row["id"], row["gap_tiles"]) for row in review["site_space"]["passage_gaps"]],
                         [(30, 1.0), (31, 1.0)])
        self.assertIsNone(build_site_review(dict(proposal, **site_context(proposal, sample(10, corner)))))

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

    def test_same_area_foundation_requires_review_and_allows_explicit_acceptance(self):
        trees = [entity(40 + i, "wood", wood=100, position=(16.5, 14.5 + i, 0)) for i in range(5)]
        foundation = camp(1, 20, (14, 15, 0))
        snapshot = sample(10, foundation, *trees)
        proposed = dict(building="lumber_camp", resource_id=40, point=[19, 14])
        pending = dict(building="lumber_camp", point=[20, 17], state="sent_pending", service_source_ids=[40])
        failed = dict(pending, point=[20, 16], state="no_foundation_seen")
        review = build_site_review(dict(proposed, **site_context(proposed, snapshot, construction=[pending, failed])))
        choices = review["site_resource"]["same_area_buildings"]
        self.assertEqual({row["state"] for row in choices}, {"foundation_seen", "sent_pending"})
        self.assertEqual(choices[0]["point"], [20, 17])
        self.assertIn("same_area_dropoff", review["checks"])
        self.assertTrue(review["requires_confirmation"])
        self.assertIsNone(review["blocked_by"])
        self.assertTrue(needs_site_review(review, None, True))
        self.assertFalse(needs_site_review(review, review, True))
        complete = sample(11, camp(35, 600, (14, 15, 0)), *trees)
        changed = build_site_review(dict(proposed, **site_context(proposed, complete, construction=[pending])))
        self.assertTrue(needs_site_review(changed, review, True))

    def test_standalone_mill_can_be_confirmed_before_farms_are_unlocked(self):
        town_center = entity(99, "town_center", position=(4, 5, 0))
        snapshot = replace(sample(20, entity(11), town_center), farm_available=False)
        request = dict(action="build", building="mill", actors=[11], point=[10, 5])
        sizes = (1616, 909)
        for purpose in ("prerequisite", "prebuild"):
            with self.subTest(purpose=purpose), self.assertRaises(ActionCheckError) as rejected:
                resolve_build_site(dict(request, unbound_purpose=purpose), snapshot.entities, snapshot, sizes, {})
            self.assertEqual(rejected.exception.reason_code, "service_area_required")
        request["unbound_purpose"] = "farm_area"
        decision = resolve_build_site(request, snapshot.entities, snapshot, sizes, {})
        legacy = resolve_build_site(dict(request, site=None), snapshot.entities, snapshot, sizes, {})
        self.assertEqual(decision, legacy)
        review, _, blocked = assess_build_site(
            dict(decision), request, snapshot, sizes, (), (), {}, resource_report={})
        self.assertTrue(blocked)
        self.assertIn("unbound_mill_layout", review["checks"])
        self.assertTrue(review["requires_confirmation"])
        self.assertIsNone(review["blocked_by"])
        self.assertIsNotNone(review["farm_space_example"])
        self.assertEqual(review["nearest_food_dropoff"]["id"], 99)
        feedback = site_review_feedback(review)
        self.assertIn("已完工交粮点 town_center 99", feedback)
        self.assertIn('accept_site_tradeoff:"farm_area"', feedback)
        reviews = {site_review_key(review): review}
        for value, should_block in ((True, True), ("farm_area", False)):
            proposal = dict(request, accept_site_tradeoff=value)
            _, _, blocked = assess_build_site(
                dict(decision), proposal, snapshot, sizes, (), (), reviews, resource_report={})
            self.assertEqual(blocked, should_block)
        self.assertEqual(map_command(decision, snapshot, snapshot, sizes), 3)

    def test_conflicting_mill_purpose_keeps_the_chosen_berry_recheck(self):
        snapshot = sample(20, entity(11))
        camera = dict(action="camera", site="berries-91")
        berries = dict(site="berries-91", aliases=["berries-92"], tile=[12, 12], resource_kind="berries",
                       state="recheck", current_target_count=0, camera_action=camera)
        request = dict(action="build", building="mill", actors=[11], site="berries-92", unbound_purpose="farm_area")
        with self.assertRaises(ActionCheckError) as conflict:
            resolve_build_site(request, snapshot.entities, snapshot, (1616, 909), {},
                               resource_report={"food": {"sites": [berries]}})
        error = conflict.exception
        self.assertEqual(error.reason_code, "mill_purpose_conflict")
        self.assertEqual(error.details["selected_site"], "berries-91")
        self.assertEqual(error.details["resource_options"][0]["camera_action"], camera)
        self.assertIn("保留 site 或 resource_id", str(error))

    def test_build_packet_serializes_chosen_builder_and_site(self):
        raw = encode(123, 10, 3, BUILDINGS["lumber_camp"], [11], [9, 10])
        self.assertEqual(PACKET.unpack(raw),
                         (MAGIC, 123, 10, 3, 562, 1, 11, 9000, 10000, -1, -1, -1, END))

    def test_build_and_camera_requires_current_target_and_view(self):
        tree = entity(31, "wood", wood=100)
        worker = entity(11)
        observed = sample(4, tree, worker)
        answer = {"action": "build", "building": "lumber_camp", "resource_id": 31, "actors": [11],
                  "point": [6, 5]}
        decision = parse_decision(answer, observed.entities, map_actions=True)
        self.assertEqual(map_command(decision, observed, observed, (1621, 909)), 3)
        with self.assertRaisesRegex(ValueError, "未确认空闲"):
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
                  "point": [6.5, 5], "reassign": True}
        decision = parse_decision(answer, observed.entities, map_actions=True)
        self.assertEqual(map_command(decision, observed, observed, (1621, 909)), 6)
        answer.pop("reassign")
        self.assertTrue(parse_decision(answer, observed.entities, map_actions=True)["reassign"])
        constructing = sample(5, tree, dict(worker, action=602, order=702))
        with self.assertRaisesRegex(ValueError, "正在施工"):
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

    def test_deposit_checks_completion_and_explicit_destination_in_the_event_window(self):
        mill = dict(entity(80, "mill", position=(9, 9, 0)), build_points=35, required_points=35)
        center = entity(12, "town_center", position=(17, 9, 0))
        worker = dict(entity(13, food=10, position=(10, 9, 0)), secondary_target=12)
        emptied = dict(worker, food=0, secondary_target=-1)
        for previous, carrying in ((dict(mill, build_points=32), worker), (mill, worker),
                                   (entity(80, "mill", position=mill["position"]), worker)):
            with self.subTest(previous=previous):
                before = sample(381, previous, center, carrying, food=110)
                after = sample(383, mill, center, emptied, food=120)
                self.assertIsNone(deposit([before, after], mill, "food", 380))
        before = sample(422, mill, center, dict(worker, secondary_target=80), food=110)
        after = sample(423, mill, center, emptied, food=120)
        self.assertEqual(deposit([before, after], mill, "food", 380)["game_s"], 423)


if __name__ == "__main__":
    unittest.main()
