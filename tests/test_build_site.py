"""Regression tests for model-selected resource areas and tool-selected footprints."""

from dataclasses import replace
from math import dist
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, map_command, matching_site_review, needs_site_review
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import recheck_build_binding, refresh_dropoff_review, site_context
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import nearby_build_option, overlaps_resource_tiles
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import recent_resource_obstacles, resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import same_area_build_option
from aoe2_pilot.adapters.aoe2.xs.actions.building_space import footprint_bounds
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.site_review import site_review_feedback
from aoe2_pilot.adapters.aoe2.xs.trials.records import site_review_history
from xs_fixtures import entity, sample


class BuildSiteTests(unittest.TestCase):
    def test_review_history_restores_only_current_and_unconsumed_reviews(self):
        first = dict(building="mill", point=[20, 20], observed_game_s=4)
        neighbor = dict(first, point=[20.5, 20], observed_game_s=7)
        house = dict(building="house", point=[24, 20], observed_game_s=9)
        saved = [dict(event="build_site_review", review=first), dict(event="build_site_review", review=house)]
        saved.append(dict(event="build_site_review", review=neighbor, replaced_point=first["point"]))
        stale = dict(event="site_review_invalidated", building="mill", point=neighbor["point"], replaces_game_s=4)
        self.assertEqual(site_review_history([*saved, stale]), {("house", (24, 20)): house, ("mill", (20.5, 20)): neighbor})
        accepted = dict(receipt=dict(code=4), command=dict(action="build", building="mill", point=[21, 20],
                                                          site_review_reference=neighbor))
        rejected = dict(accepted, receipt=dict(code=3))
        self.assertEqual(site_review_history([*saved, rejected]), site_review_history(saved))
        self.assertEqual(site_review_history([*saved, accepted]), {("house", (24, 20)): house})
        correct = dict(stale, replaces_game_s=7)
        self.assertEqual(site_review_history([*saved, correct]), {("house", (24, 20)): house})

    def test_nearby_site_review_matches_its_footprint_before_consuming_a_proposal(self):
        service = dict(stock="food", region=[20, 23], source_ids=[51, 52])
        first = dict(building="mill", point=[20, 20], checks=["same_area_dropoff"], site_resource=service)
        second = dict(first, point=[23, 20])
        retry = dict(first, point=[19.5, 20])
        selected = matching_site_review(retry, (first, second))
        self.assertIs(selected, first)
        self.assertFalse(needs_site_review(retry, selected, True))
        riskier = dict(retry, checks=["same_area_dropoff", "possible_footprint_overlap"])
        self.assertTrue(needs_site_review(riskier, selected, True))
        ambiguous = dict(first, point=[20.5, 20])
        self.assertIsNone(matching_site_review(retry, (first, second, ambiguous)))
        unrelated = dict(ambiguous, site_resource=dict(service, source_ids=[61, 62]))
        self.assertIs(matching_site_review(retry, (first, second, unrelated)), first)

    def setUp(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        fruit = entity(41, "berries", food=100, position=(31.5, 20.5, 0))
        farm = dict(entity(42, "farm", position=(33.5, 23.5, 0)), build_points=15, required_points=15)
        other_fruit = entity(43, "berries", food=100, position=(24.5, 21.5, 0))
        worker = entity(11, target=41, position=(31, 22, 0))
        self.view = replace(sample(10, center, fruit, farm, other_fruit, worker), camera=(30, 21, 0))
        self.answer = dict(action="build", building="mill", actors=[11], site="F1")
        self.area = dict(site="F1", tile=[31.5, 20.5], current_resource_ids=[41, 42])
        self.size = (1621, 909)

    def resolve(self, view=None, answer=None, area=None, placements=()):
        view = self.view if view is None else view
        return resolve_build_site(self.answer if answer is None else answer, view.entities, view, self.size,
                                  {"food": self.area if area is None else area}, placements)

    def test_only_serves_selected_berry_and_farm_area(self):
        decision = self.resolve()
        self.assertEqual(decision["actors"], [11])
        self.assertEqual(decision["resource_id"], 41)
        self.assertEqual(decision["site_grounding"]["source_ids"], [41, 42])
        self.assertLess(dist(decision["point"], self.area["tile"]), 6)
        context = site_context(decision, self.view)
        self.assertEqual(context["site_resource"]["count"], 2)
        self.assertEqual(context["site_resource"]["workers_on_sources"], 1)
        self.assertLess(context["site_resource"]["median_tiles"], context["site_resource"]["existing_median_tiles"])
        self.assertEqual(map_command(decision, self.view, self.view, self.size), 6)

    def test_resource_label_in_site_uses_same_anchor_as_resource_id(self):
        sheep = entity(1, "livestock", food=100, position=(27.5, 23.5, 0))
        view = replace(self.view, entities={**self.view.entities, 1: sheep})
        for point in ({}, {"point": [29, 24]}):
            with self.subTest(point=point):
                request = dict(self.answer, site="B41", **point)
                tagged = self.resolve(view, request)
                direct = self.resolve(view, dict(request, site=None, resource_id="B41"))
                self.assertEqual(tagged, direct)
                self.assertEqual(request["site"], "B41")
                self.assertEqual(tagged["site_grounding"]["source_ids"], [41])
        # A current working area keeps its meaning even if a unit has the same tag.
        self.assertEqual(self.resolve(view)["site_grounding"]["source_ids"], [41, 42])
        with self.assertRaises(ValueError):
            self.resolve(view, dict(self.answer, site="B41", resource_id="B43"))

    def test_manual_mill_review_can_compare_alternative_for_exactly_the_same_sources(self):
        request = dict(self.answer, point=[26, 26])
        decision = self.resolve(answer=request)
        review = build_site_review(dict(decision, **site_context(decision, self.view, self.size)))
        self.assertIn("far_from_resource_group", review["checks"])
        args = (request, review, self.view.entities, self.view, self.size, {"food": self.area}, ())
        option = same_area_build_option(*args)
        self.assertEqual(option["status"], "candidate")
        self.assertEqual(option["site"], "F1")
        self.assertEqual(option["source_ids"], review["site_resource"]["source_ids"])
        self.assertLess(option["median_tiles"], review["site_resource"]["median_tiles"])
        self.assertEqual(decision["point"], request["point"])
        self.assertNotEqual(option["footprint"], footprint_bounds(request["point"], "mill"))
        self.assertIn("同一服务区的候选落点", site_review_feedback(dict(review, same_area_option=option)))
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.footprint_clear", return_value=False):
            missing = same_area_build_option(*args)
        self.assertEqual(missing["status"], "not_found")
        self.assertIn("本次在所选服务区未搜到", site_review_feedback(dict(review, same_area_option=missing)))

    def test_camp_steers_around_resources_recently_lost_from_view(self):
        for building, resource in (("lumber_camp", "wood"), ("mining_camp", "gold")):
            with self.subTest(building=building):
                worker = entity(11, position=(19, 20, 0))
                anchor = entity(40, resource, wood=100, position=(20.5, 20.5, 0))
                adjacent = entity(42, resource, wood=100, position=(21.5, 20.5, 0))
                view = replace(sample(30, worker, anchor, adjacent), camera=(20, 20, 0))
                answer = dict(action="build", building=building, actors=[11], resource_id=40)
                original = resolve_build_site(answer, view.entities, view, self.size, {})
                left, top, *_ = footprint_bounds(original["point"], building)
                obstacle = entity(41, resource, wood=100, position=(left + 0.5, top + 0.5, 0))
                earlier = replace(sample(13, worker, anchor, obstacle), camera=view.camera)
                fresh = replace(view, game_s=31)
                with self.assertRaises(ActionCheckError) as rejected:
                    map_command(original, view, fresh, self.size, samples=[earlier, view])
                self.assertEqual(rejected.exception.reason_code, "recently_observed_resource_occupancy")
                changed = resolve_build_site(answer, view.entities, view, self.size, {}, samples=[earlier, view])
                self.assertFalse(overlaps_resource_tiles(changed["point"], building, {(left, top)}))
                self.assertGreater(changed["site_grounding"]["rejected"]["recently_observed_resource_occupancy"], 0)
                depleted = replace(earlier, game_s=29, entities={41: dict(obstacle, wood=0)})
                self.assertFalse(recent_resource_obstacles(view, [earlier, depleted, view]))

    def test_occupied_camp_point_is_rejected_with_a_candidate_for_the_same_service_area(self):
        worker = entity(11, position=(19, 20, 0))
        grove = [entity(40 + index, "wood", wood=100, position=(20.5 + index, 20.5, 0))
                 for index in range(3)]
        view = replace(sample(30, worker, *grove), camera=(20, 20, 0))
        area = dict(site="W1", tile=[21.5, 20.5], current_resource_ids=[40, 41, 42])
        request = dict(action="build", building="lumber_camp", actors=[11], site="W1",
                       point=[21.5, 20.5], accept_site_tradeoff=True)
        with self.assertRaises(ActionCheckError) as rejected:
            resolve_build_site(request, view.entities, view, self.size, {"wood": area})

        error = rejected.exception
        self.assertEqual(error.reason_code, "resource_footprint_occupied")
        self.assertEqual({row["id"] for row in error.details["footprint_blockers"]}, {40, 41})
        candidate = error.details["same_area_candidate"]
        self.assertEqual(candidate["site"], "W1")
        feedback = dict(turn=1, game_s=30, action="build", delivery="not_sent",
                        receipt_status="not_applicable", reason_code=error.reason_code, message=str(error),
                        requested_parameters=request, details=error.details)
        self.assertEqual(recent_action_summary([], [feedback])[0]["same_area_candidate"], candidate)
        new_plan = resolve_build_site(dict(request, **candidate), view.entities, view, self.size, {"wood": area})
        self.assertEqual((new_plan["site"], new_plan["actors"]), ("W1", [11]))
        self.assertEqual(map_command(new_plan, view, view, self.size), 3)

        left, top, *_ = footprint_bounds(new_plan["point"], "lumber_camp")
        blocker = entity(90, "wood", wood=10, position=(left + 0.5, top + 0.5, 0))
        fresh = replace(view, game_s=31, entities={**view.entities, 90: blocker})
        with self.assertRaises(ActionCheckError) as preflight:
            map_command(new_plan, view, fresh, self.size)
        self.assertEqual(preflight.exception.reason_code, "resource_footprint_occupied")
        depleted = replace(fresh, entities={**fresh.entities, 90: dict(blocker, wood=0)})
        self.assertEqual(map_command(new_plan, view, depleted, self.size), 3)

    def test_sparse_camp_has_the_same_confirmable_review_around_six_tiles(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        mill = dict(entity(12, "mill", position=(21, 94, 0)), build_points=10, required_points=35,
                    hit_points=172, max_hit_points=600)
        worker = entity(11, position=(20, 92, 0))
        trees = [entity(40, "wood", wood=100, position=(19.5, 92.5, 0)),
                 entity(41, "wood", wood=71, position=(19.5, 91.5, 0))]
        view = replace(sample(30, center, mill, worker, *trees), camera=(24, 94, 0))
        area = dict(site="W1", tile=[19.5, 91.5], current_resource_ids=[40, 41])
        answer = dict(action="build", building="lumber_camp", actors=[11], site="W1")
        decision = resolve_build_site(answer, view.entities, view, self.size, {"wood": area})
        context = site_context(decision, view)
        self.assertFalse(context["site_space"]["tight_food_edge"])
        self.assertEqual(context["site_resource"]["remaining"], 171)
        review = build_site_review(dict(decision, **context))
        self.assertTrue(review["requires_confirmation"])
        self.assertIn("small_wood_group_with_dropoff", review["checks"])
        self.assertIsNone(review["blocked_by"])
        self.assertTrue(needs_site_review(review, None, False))
        for distance in (5.9, 6.0, 6.1):
            group = dict(context["site_resource"], existing_median_tiles=distance,
                         median_tiles_saved=round(distance - context["site_resource"]["median_tiles"], 1))
            checked = build_site_review(dict(decision, **(context | {"site_resource": group})))
            self.assertEqual(checked["checks"], review["checks"])
            self.assertIsNone(checked["blocked_by"])
            self.assertFalse(needs_site_review(checked, review, True))

        manual = dict(action="build", building="lumber_camp", point=decision["point"], resource_id=None)
        choice = dict(site="forest-90", tile=[25, 81], state="recheck",
                      camera_action={"action": "camera", "site": "forest-90"}, known_resources=32,
                      last_seen_remaining=3200, sighting_game_s=[15, 20])
        checked = build_site_review(dict(manual, **site_context(manual, view, self.size)),
                                    resource_report={"wood": {"sites": [choice]}})
        self.assertEqual(checked["site_resource"]["count"], 2)
        self.assertEqual(checked["resource_options"], [dict(choice, stock="wood")])
        self.assertFalse(needs_site_review(checked, checked, True))
        feedback = site_review_feedback(checked)
        self.assertIn("此提案等待确认选址取舍", feedback)
        self.assertNotIn("accept_site_tradeoff", feedback)
        self.assertIn("剩余 171", feedback)
        self.assertIn("forest-90（wood）曾见 32 个、当时余量 3200（游戏 20 秒）", feedback)
        self.assertNotIn("先回查是否适合接班", feedback)
        self.assertIn('{"action":"camera","site":"forest-90"}', feedback)
        self.assertLess(feedback.index("剩余 171"), feedback.index("可用交付格"))
        self.assertLess(feedback.index("可用交付格"), feedback.index("曾见 32 个"))

    def test_work_area_binding_survives_its_anchor_but_rejects_approval_for_another_forest(self):
        first = entity(40, "wood", wood=100, position=(18.5, 20.5, 0))
        second = entity(41, "wood", wood=80, position=(19.5, 20.5, 0))
        third = entity(42, "wood", wood=90, position=(20.5, 20.5, 0))
        other = entity(51, "wood", wood=100, position=(32.5, 20.5, 0))
        other_neighbor = entity(52, "wood", wood=100, position=(33.5, 20.5, 0))
        worker = entity(11, position=(22, 21, 0))
        view = replace(sample(10, first, second, third, other, other_neighbor, worker), camera=(24, 21, 0))
        area = dict(site="W1", tile=[18.5, 20.5], current_resource_ids=[40, 41, 42])
        request = dict(action="build", building="lumber_camp", actors=[11], site="W1")
        manual = resolve_build_site(dict(request, point=[21, 22]), view.entities, view, self.size, {"wood": area})
        delegated = resolve_build_site(request, view.entities, view, self.size, {"wood": area})
        self.assertEqual(manual["site_grounding"]["source_ids"], delegated["site_grounding"]["source_ids"])
        before = build_site_review(dict(manual, **site_context(manual, view, self.size)))
        after = replace(view, game_s=11, entities={41: second, 42: third, 51: other, 52: other_neighbor, 11: worker})
        recheck_build_binding(manual, after, self.size)
        self.assertEqual(manual["resource_id"], 41)
        current = build_site_review(dict(manual, **site_context(manual, after, self.size)))
        self.assertEqual(current["site_resource"]["source_ids"], [41, 42])
        self.assertEqual(current["site_resource"]["remaining"], 170)
        self.assertFalse(needs_site_review(current, before, True))
        nudged = dict(manual, point=[21, 23])
        nearby = build_site_review(dict(nudged, **site_context(nudged, after, self.size)))
        self.assertFalse(needs_site_review(nearby, before, True))

        moved = dict(area, tile=[32.5, 20.5], current_resource_ids=[51])
        changed = resolve_build_site(dict(request, point=manual["point"]), after.entities, after,
                                     self.size, {"wood": moved})
        changed_review = build_site_review(dict(changed, **site_context(changed, after, self.size)))
        self.assertTrue(needs_site_review(changed_review, before, True))
        missing = replace(after, entities={51: other, 11: worker})
        with self.assertRaises(ActionCheckError) as failure:
            recheck_build_binding(manual, missing, self.size)
        self.assertEqual(failure.exception.reason_code, "site_resources_unconfirmed")

    def test_large_woods_near_town_center_can_still_be_considered(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        worker = entity(11, position=(20, 92, 0))
        trees = [entity(40 + i, "wood", wood=100, position=(19.5, 92.5 + i, 0)) for i in range(6)]
        view = replace(sample(30, center, worker, *trees), camera=(24, 94, 0))
        request = dict(action="build", building="lumber_camp", actors=[11], resource_id=42)
        decision = resolve_build_site(request, view.entities, view, self.size, {})
        review = build_site_review(dict(decision, **site_context(decision, view)))
        self.assertIsNone((review or {}).get("blocked_by"))
        self.assertEqual(map_command(decision, view, view, self.size), 3)

    def test_disconnected_trees_cannot_override_the_selected_lumber_service_area(self):
        worker = entity(11, position=(20, 20, 0))
        isolated = entity(40, "wood", wood=100, position=(19.5, 19.5, 0))
        trees = [entity(41 + i, "wood", wood=100, position=(22.5 + i, 21.5, 0)) for i in range(3)]
        view = replace(sample(30, worker, isolated, *trees), camera=(20, 20, 0))
        option = dict(site="forest-41", tile=[22.5, 21.5], state="visible", build_anchor="W41")
        recheck = dict(site="forest-51", tile=[35.5, 21.5], state="recheck", known_resources=10,
                       camera_action=dict(action="camera", site="forest-51"))
        report = {"wood": {"sites": [option, recheck]}}
        selected = dict(action="build", building="lumber_camp", actors=[11], accept_site_tradeoff=True)
        for anchor in ({"resource_id": 40}, {"site": "W40"}):
            for point in ({}, {"point": [18, 19]}):
                with self.subTest(anchor=anchor, point=point), self.assertRaises(ActionCheckError) as rejected:
                    resolve_build_site(dict(selected, **anchor, **point), view.entities,
                                       view, self.size, {}, resource_report=report)
                self.assertEqual(rejected.exception.reason_code, "woodline_unconfirmed")
                feedback = dict(turn=3, game_s=30, action="build", delivery="not_sent", receipt_status="not_applicable",
                                reason_code=rejected.exception.reason_code, message=str(rejected.exception),
                                details=rejected.exception.details)
                summary, = recent_action_summary([], [feedback])
                self.assertEqual(summary["resource_options"], [option, recheck])
                self.assertEqual(summary["delivery"], "not_sent")
                self.assertIn("林区编号有 forest-41", summary["feedback"])
                self.assertIn("提交回执里的 camera_action", summary["feedback"])
        plan = resolve_build_site(dict(selected, site="forest-41"), view.entities,
                                  view, self.size, {}, resource_report=report)
        self.assertEqual(plan["site_grounding"]["source_ids"], [41, 42, 43])

    def test_lumber_rejection_requests_visibility_when_no_site_or_recheck_is_available(self):
        worker = entity(11, position=(20, 20, 0))
        trees = [entity(40 + i, "wood", wood=100, position=(20.5 + 2 * i, 20.5, 0)) for i in range(3)]
        view = replace(sample(30, worker, *trees), camera=(20, 20, 0))
        checked = dict(site="forest-50", tile=[33.5, 21.5], state="reviewed_no_current_target", camera_reachable=True)
        selected = dict(site="forest-40", tile=[20.5, 20.5], state="visible", current_target_count=3)
        report = {"wood": {"sites": [selected, checked]}}
        request = dict(action="build", building="lumber_camp", actors=[11], site=selected["site"])
        with self.assertRaises(ActionCheckError) as rejected:
            resolve_build_site(request, view.entities, view, self.size, {}, resource_report=report)
        self.assertEqual(rejected.exception.reason_code, "woodline_unconfirmed")
        self.assertEqual(rejected.exception.details["source_ids"], [40, 41, 42])
        self.assertEqual(rejected.exception.details["resource_options"], [])
        self.assertIn("当前需要先补视野", str(rejected.exception))

    def test_resource_buildings_require_clearance_from_town_center(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        worker = entity(11, position=(20, 92, 0))
        cases = (("mill", "berries", {"food": 100}), ("lumber_camp", "wood", {"wood": 100}),
                 ("mining_camp", "gold", {"wood": 100}), ("mining_camp", "stone", {"food": 100}))
        for building, kind, amount in cases:
            with self.subTest(building=building, kind=kind):
                sources = [entity(42 + i, kind, position=(19.5 + i, 91.5, 0), **amount) for i in range(2)]
                view = replace(sample(30, center, worker, *sources), camera=(24, 94, 0))
                request = dict(action="build", building=building, actors=[11], resource_id=42)
                manual = dict(request, point=[20, 94], accept_site_tradeoff=True)
                with self.assertRaises(ActionCheckError) as refused:
                    self.resolve(view, manual)
                self.assertEqual(refused.exception.reason_code, "resource_building_too_close_to_town_center")
                self.assertEqual(refused.exception.details["town_center_spacing"],
                                 dict(town_center_id=10, gap_tiles=1, minimum_gap_tiles=3))
                self.assertEqual(refused.exception.details["same_area_candidate"]["resource_id"], 42)
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.nearby_points",
                           return_value=[(20, 94), (18, 94)]):
                    selected = self.resolve(view, request)
                self.assertEqual(selected["point"], [18, 94])
                self.assertEqual(selected["site_grounding"]["rejected"][refused.exception.reason_code], 1)
                self.assertEqual(map_command(selected, view, view, self.size), 3)
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.nearby_points", return_value=[(20, 94)]):
                    with self.assertRaises(ActionCheckError) as no_space:
                        self.resolve(view, request)
                self.assertEqual(no_space.exception.reason_code, refused.exception.reason_code)
                self.assertIn("相隔不足 3 格", str(no_space.exception))

    def test_farm_area_mill_rechecks_clearance_against_new_town_center(self):
        center = entity(10, "town_center", position=(35, 94, 0))
        next_center = entity(12, "town_center", position=(24, 94, 0))
        worker = entity(11, position=(20, 92, 0))
        view = replace(sample(30, center, worker), camera=(24, 94, 0))
        request = dict(action="build", building="mill", point=[20, 94], actors=[11], unbound_purpose="farm_area")
        decision = self.resolve(view, request)
        self.assertEqual(map_command(decision, view, view, self.size), 3)
        current = replace(view, game_s=31, entities={**view.entities, 12: next_center})
        with self.assertRaises(ActionCheckError) as refused:
            map_command(decision, view, current, self.size)
        self.assertEqual(refused.exception.reason_code, "resource_building_too_close_to_town_center")
        self.assertEqual(refused.exception.details["town_center_spacing"]["town_center_id"], 12)

    def test_mill_compares_town_center_and_camp_with_no_visible_trees_shows_recheck(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        food = entity(42, "berries", food=100, position=(23.5, 95.5, 0))
        view = replace(sample(30, center, food), camera=(24, 94, 0))
        mill = dict(building="mill", point=[18, 95], resource_id=42)
        checked_mill = build_site_review(dict(mill, **site_context(mill, view, self.size)))
        self.assertIn("does_not_shorten_dropoff", checked_mill["checks"])
        self.assertTrue(needs_site_review(checked_mill, None, False))
        self.assertEqual(checked_mill["site_resource"]["existing_dropoffs"],
                         [dict(id=10, kind="town_center", nearest_for_sources=1)])
        retry = dict(mill, resource_id=None)
        retained = site_context(retry, view, self.size, previous_review=checked_mill)
        self.assertEqual(retained["site_resource_status"], "previous_area_rechecked")
        retry_review = build_site_review(dict(retry, **retained))
        self.assertTrue(needs_site_review(retry_review, checked_mill, False))
        self.assertFalse(needs_site_review(retry_review, checked_mill, True))
        no_visible_berry = replace(view, entities={10: center})
        self.assertNotIn("site_resource", site_context(retry, no_visible_berry, self.size, previous_review=checked_mill))
        camp = dict(building="lumber_camp", point=[18, 92], resource_id=None)
        choice = dict(site="forest-90", tile=[25, 81], state="recheck", camera_action={"action": "camera", "site": "forest-90"})
        checked_camp = build_site_review(dict(camp, **site_context(camp, view, self.size)),
                                         resource_report={"wood": {"sites": [choice]}})
        self.assertIn("no_confirmed_wood_at_site", checked_camp["checks"])
        self.assertTrue(checked_camp["requires_confirmation"])
        self.assertEqual(checked_camp["resource_options"], [dict(choice, stock="wood")])
        self.assertFalse(needs_site_review(checked_camp, checked_camp, True))

    def test_shared_delivery_tile_does_not_make_the_mill_an_improvement(self):
        center = entity(10, "town_center", position=(78, 13, 0))
        sheep = entity(21, "livestock", food=72, position=(75.4, 13.415, 0))
        snapshot = replace(sample(20, center, sheep), camera=(77, 13, 0))
        proposal = dict(building="mill", point=[74, 14], resource_id=21)
        review = build_site_review(dict(proposal, **site_context(proposal, snapshot, self.size)))
        group = review["site_resource"]
        self.assertEqual(group["existing_median_tiles"], 0.1)
        self.assertEqual(group["median_tiles"], 0.1)
        self.assertEqual(group["median_tiles_saved"], 0)
        self.assertIn("does_not_shorten_dropoff", review["checks"])
        feedback = site_review_feedback(review)
        self.assertTrue(any("剩余 72" in line and "预计交付距离相同" in line for line in feedback.splitlines()))
        self.assertTrue(needs_site_review(review, None, False))
        self.assertFalse(needs_site_review(review, review, True))

    def test_redundant_dropoff_requires_an_observed_delivery_for_the_bound_group(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        builder = entity(11, position=(27, 22, 0))
        cases = (("mill", "berries", "food"), ("lumber_camp", "wood", "wood"),
                 ("mining_camp", "gold", "gold"))
        for building, kind, stock in cases:
            with self.subTest(building=building):
                quantity = {"food": 100} if kind == "berries" else {"wood": 100}
                sources = [entity(30 + i, kind, position=(22.5 + i, 20.5, 0), **quantity) for i in range(2)]
                carrier = dict(entity(12, target=30, position=(21, 20, 0)), **{stock: 10})
                unloaded = dict(carrier, **{stock: 0})
                before = replace(sample(19, center, builder, carrier, *sources,
                                        wood=140 if stock == "wood" else 150, food=40 if stock == "food" else 50),
                                 camera=(24, 20, 0), minerals={"gold": 50})
                view = replace(sample(20, center, builder, unloaded, *sources), camera=before.camera,
                               minerals={"gold": 60 if stock == "gold" else 50})
                request = dict(action="build", building=building, actors=[11], resource_id=30, point=[28, 20],
                               accept_site_tradeoff=True)
                decision = self.resolve(view, request)
                both = (before, view)
                with self.assertRaises(ActionCheckError) as checked:
                    map_command(decision, view, view, self.size, samples=both)
                self.assertEqual(checked.exception.reason_code, "redundant_resource_dropoff")
                self.assertEqual(checked.exception.details["redundant_dropoff"]["existing_dropoff"], "T10")
                with self.assertRaises(ActionCheckError) as early:
                    resolve_build_site(request, view.entities, view, self.size, {}, samples=both)
                self.assertEqual(early.exception.reason_code, checked.exception.reason_code)

                new_source = entity(40, kind, position=(24.5, 20.5, 0), **quantity)
                mixed = replace(view, entities={**view.entities, 40: new_source})
                partial = resolve_build_site(request, mixed.entities, mixed, self.size, {}, samples=(before, mixed))
                self.assertIn(40, partial["site_grounding"]["source_ids"])
                if stock == "gold":
                    stone = entity(41, "stone", food=300, position=(30.5, 20.5, 0))
                    dual = replace(view, entities={**view.entities, 41: stone})
                    kept = resolve_build_site(request, dual.entities, dual, self.size, {}, samples=(before, dual))
                    self.assertEqual(kept["site_grounding"]["source_ids"], [30, 31])

    def test_delivery_distance_avoids_approach_tiles_reserved_by_pending_builds(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        berries = entity(21, "berries", food=125, position=(24.5, 20.5, 0))
        snapshot = replace(sample(20, center, berries), camera=(24, 20, 0))
        proposal = dict(building="mill", point=[26, 20], resource_id=21)
        before = site_context(proposal, snapshot, self.size)["site_resource"]
        pending = dict(building="house", point=[23, 21], state="sent_pending")
        after = site_context(proposal, snapshot, self.size, (pending,))["site_resource"]
        self.assertEqual((before["existing_median_tiles"], after["existing_median_tiles"]), (2.0, 2.2))
        self.assertEqual(after["median_tiles"], 1.0)
        self.assertEqual(after["median_tiles_saved"], 1.2)

    def test_mining_review_compares_the_selected_metal_with_its_alternatives(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        gold = entity(41, "gold", wood=245, position=(23.5, 20.5, 0))
        view = sample(30, center, gold, entity(11))
        proposal = dict(building="mining_camp", point=[28, 21], resource_id=41)
        choices = {
            "gold": {"sites": [dict(site="gold-51", tile=[36, 24], state="visible", build_anchor="G51"),
                                dict(site="gold-41", tile=[23.5, 20.5], state="visible", build_anchor="G41"),
                                dict(site="gold-52", tile=[39, 24], state="recheck")]},
            "stone": {"sites": [dict(site="stone-53", tile=[40, 24], state="visible", build_anchor="S53")]},
        }
        review = build_site_review(dict(proposal, **site_context(proposal, view)), resource_report=choices)
        self.assertTrue(review["requires_confirmation"])
        self.assertIn("does_not_shorten_dropoff", review["checks"])
        self.assertEqual([option["site"] for option in review["resource_options"]], ["gold-51"])
        feedback = site_review_feedback(review)
        self.assertIn("剩余 245", feedback)
        self.assertIn("resource_id G51", feedback)
        self.assertIn("现有交付点 town_center 10", feedback)
        self.assertTrue(needs_site_review(dict(review, site_resource=dict(review["site_resource"], stock="stone")),
                                          review, True))

    def test_pending_dropoff_review_is_refreshed_after_a_new_camp_finishes(self):
        gold = entity(51, "gold", wood=300, position=(32, 20, 0))
        first = replace(self.view, entities={10: self.view.entities[10], 51: gold})
        proposal = dict(building="mining_camp", point=[29, 20], resource_id=51)
        previous = dict(proposal, **site_context(proposal, first, self.size))
        prior_review = dict(previous, observed_game_s=first.game_s)
        camp = dict(entity(52, "mining_camp", position=(31, 20, 0)),
                    build_points=10, required_points=30, hit_points=50, max_hit_points=600)
        building_site = replace(first, game_s=11, entities={**first.entities, 52: camp})
        self.assertIsNone(refresh_dropoff_review(prior_review, building_site, self.size, [first]))
        completed = replace(building_site, game_s=12, entities={**first.entities, 52: dict(camp, build_points=30)})
        refreshed = refresh_dropoff_review(prior_review, completed, self.size, [first, building_site])
        self.assertEqual([row["id"] for row in refreshed["existing_dropoffs"]], [52])
        self.assertEqual(refreshed["median_tiles_saved"], -2.2)
        self.assertEqual(refreshed["remaining"], 300)
        review = build_site_review(dict(proposal, **site_context(proposal, completed, self.size)))
        self.assertIn("adjacent_dropoff_serves_same_area", review["checks"])

    def test_farm_review_uses_finished_dropoff_and_edge_gap(self):
        proposal = dict(building="farm", point=[13, 20], resource_id=None)
        review = build_site_review(dict(proposal, **site_context(proposal, self.view)))
        self.assertFalse(review["requires_confirmation"])
        self.assertIn("farm_far_from_dropoff", review["checks"])
        self.assertIn("已完工交粮点是 town_center 10", site_review_feedback(review))
        remote = dict(proposal, point=[8, 20])
        remote_review = build_site_review(dict(remote, **site_context(remote, self.view)))
        self.assertTrue(remote_review["requires_confirmation"])

    def test_farm_keeps_a_manual_point_and_offers_sites_when_no_point_was_given(self):
        view = replace(self.view, camera=(20, 20, 0), farm_available=True)
        request = dict(action="build", building="farm", actors=[11])
        point = [23.5, 26.5]
        order = self.resolve(view=view, answer=dict(request, site="view", point=point))
        self.assertEqual(order["point"], point)
        self.assertEqual(order["actors"], [11])
        self.assertEqual(map_command(order, view, view, self.size), 6)
        for incomplete in (request, dict(request, site="view")):
            with self.subTest(request=incomplete), self.assertRaises(ActionCheckError) as failed:
                self.resolve(view=view, answer=incomplete)
            self.assertEqual(failed.exception.reason_code, "farm_site_required")
            self.assertTrue(any(option["site"] == 10 for option in failed.exception.details["farm_options"]))

    def test_offscreen_farm_returns_a_camera_action_for_the_selected_base(self):
        mill = dict(entity(43, "mill", position=(25, 22, 0)),
                    build_points=35, required_points=35, hit_points=600, max_hit_points=600)
        view = replace(sample(30, self.view.entities[10], mill, self.view.entities[11]), camera=(55, 60, 0))
        answer = dict(action="build", building="farm", actors=[11], site="M43")
        with self.assertRaises(ActionCheckError) as failed_site:
            self.resolve(view=view, answer=answer)
        self.assertEqual(failed_site.exception.reason_code, "farm_site_outside_view")
        self.assertEqual(failed_site.exception.stage, "site_resolution")
        camera = parse_decision(failed_site.exception.details["camera_action"], view.entities,
                                map_actions=True, feudal=True)
        self.assertEqual(camera["target"], 10)
        self.assertEqual(map_command(camera, view, view, self.size), 4)
        manual = parse_decision(dict(answer, site=None, point=[25.5, 24.5]), view.entities,
                                map_actions=True, feudal=True)
        with self.assertRaises(ActionCheckError) as failed_point:
            map_command(manual, view, view, self.size)
        self.assertEqual(failed_point.exception.details["camera_action"], failed_site.exception.details["camera_action"])

    def test_retries_only_when_model_requests_another_build(self):
        first = self.resolve()
        placement = dict(building="mill", point=first["point"], tile=first["point"],
                         state="no_foundation_seen", last_sent_game_s=10)
        self.assertIsNone(self.resolve(answer={"action": "observe"}, placements=[placement]))
        self.assertNotEqual(self.resolve(placements=[placement])["point"], first["point"])
        retried = self.resolve(view=replace(self.view, game_s=56), placements=[placement])
        self.assertEqual(retried["point"], first["point"])

    def test_scoring_uses_visible_resources_without_exposing_new_action_ids(self):
        visible_but_unmarked = entity(44, "berries", food=100, position=(32.5, 21.5, 0))
        view = replace(self.view, entities={**self.view.entities, 44: visible_but_unmarked},
                       wood=90, building_wood_costs={"mill": 80})
        targets = {ident: row for ident, row in view.entities.items() if ident != 44}
        decision = resolve_build_site(self.answer, targets, view, self.size, {"food": self.area})
        self.assertEqual(decision["resource_id"], 41)
        self.assertIn(44, decision["site_grounding"]["source_ids"])
        self.assertEqual(map_command(decision, view, view, self.size), 6)
        with self.assertRaisesRegex(ValueError, "需要 80"):
            map_command(decision, view, replace(view, wood=79), self.size)

    def test_site_search_explains_footprints_and_supports_larger_radius(self):
        decision = self.resolve(answer={**self.answer, "search_radius": 10, "allow_farther_resource_site": True})
        search = decision["site_grounding"]
        self.assertEqual(search["search_radius"], 10)
        self.assertFalse(search["near_edge_preference"])
        self.assertGreater(search["farther_candidates"], 0)
        self.assertGreater(search["rejected"]["footprint_not_clear_in_view"], 0)
        with self.assertRaisesRegex(ValueError, "search_radius"):
            self.resolve(answer={**self.answer, "search_radius": 18})

    def test_farther_location_is_offered_with_a_tradeoff_when_nearby_land_is_unusable(self):
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.nearby_points", return_value=[(37, 20)]):
            decision = self.resolve()
        self.assertEqual(decision["point"], [37, 20])
        self.assertGreater(decision["site_grounding"]["nearest_tiles"], 4.5)
        self.assertIn("far_from_resource_group", build_site_review(dict(decision, **site_context(decision, self.view)))["checks"])

    def test_valid_request_without_a_clear_footprint_reports_site_resolution(self):
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.footprint_clear", return_value=False):
            with self.assertRaises(ActionCheckError) as raised:
                self.resolve()
        self.assertEqual((raised.exception.stage, raised.exception.reason_code), ("site_resolution", "no_clear_site"))

    def test_failed_farm_search_offers_verified_larger_range_and_reuses_proof(self):
        answer = dict(action="build", building="farm", actors=[11], site=10)
        failures = {}
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.footprint_clear",
                   side_effect=lambda point, *_: point == (27.5, 20.5)) as clear:
            with self.assertRaises(ActionCheckError) as first:
                resolve_build_site(answer, self.view.entities, self.view, self.size, {}, farm_failures=failures)
            self.assertEqual(first.exception.details["farm_options"], [dict(site=10, search_radius=17)])
            attempts = clear.call_count
            with self.assertRaises(ActionCheckError) as repeat:
                resolve_build_site(dict(answer, actors=[12]), self.view.entities, self.view, self.size, {},
                                   farm_failures=failures)
            self.assertEqual(clear.call_count, attempts)
            self.assertTrue(repeat.exception.details["reused_search"])

    def test_farm_only_area_works_but_hidden_area_does_not(self):
        decision = self.resolve(area=dict(self.area, current_resource_ids=[42]))
        self.assertIsNone(decision["resource_id"])
        self.assertEqual(decision["site_grounding"]["source_ids"], [42])
        with self.assertRaisesRegex(ValueError, "移镜头"):
            self.resolve(view=replace(self.view, camera=(65, 65, 0)))
        with self.assertRaisesRegex(ValueError, "木材"):
            self.resolve(view=replace(self.view, wood=99))

    def test_explicit_points_preserved_and_new_blocker_prevents_dispatch(self):
        explicit = dict(self.answer, point=[31, 22])
        self.assertEqual(self.resolve(answer=explicit)["point"], explicit["point"])
        self.assertEqual(self.resolve(answer=explicit)["site"], explicit["site"])
        with self.assertRaisesRegex(ValueError, "请勿再给 resource_id"):
            self.resolve(answer=dict(explicit, resource_id=41))
        del explicit["site"]
        with self.assertRaises(ActionCheckError) as error:
            self.resolve(answer=explicit)
        self.assertEqual(error.exception.reason_code, "service_area_required")
        decision = self.resolve()
        blocker = entity(50, "house", position=(*decision["point"], 0))
        current = replace(self.view, entities=dict(self.view.entities) | {50: blocker})
        with self.assertRaisesRegex(ValueError, "占地"):
            map_command(decision, self.view, current, self.size)

    def test_food_area_does_not_place_on_a_livestock_source(self):
        sheep = entity(44, "livestock", food=100, position=(31.5, 20.5, 0))
        view = replace(self.view, entities=dict(self.view.entities) | {44: sheep})
        decision = self.resolve(view=view, area=dict(self.area, current_resource_ids=[44]))
        left, top, right, bottom = footprint_bounds(decision["point"], "mill")
        self.assertFalse(left <= 31.5 < right and top <= 20.5 < bottom)

    def test_explicit_resource_anchor_preserves_mineral_type(self):
        gold = entity(44, "gold", wood=100, position=(31.5, 23.5, 0))
        stone = entity(45, "stone", food=100, position=(31.5, 24.5, 0))
        view = replace(self.view, entities=dict(self.view.entities) | {44: gold, 45: stone})
        decision = self.resolve(view=view, answer=dict(action="build", building="mining_camp", actors=[11], resource_id=44))
        self.assertEqual(decision["resource_id"], 44)
        self.assertEqual(decision["site_grounding"]["source_ids"], [44])

    def test_farm_search_stays_near_selected_finished_dropoff(self):
        unfinished = dict(entity(60, "mill", position=(32, 20, 0)), build_points=5, required_points=20,
                          hit_points=35, max_hit_points=100)
        view = replace(self.view, entities=dict(self.view.entities) | {60: unfinished}, camera=(20, 20, 0))
        answer = dict(action="build", building="farm", actors=[11], site=10)
        decision = self.resolve(view=view, answer=answer)
        self.assertEqual(decision["site_grounding"]["dropoff"]["gap_tiles"], 0)
        self.assertEqual(decision["site_grounding"]["dropoff"]["id"], 10)
        self.assertIsNone(decision["resource_id"])
        self.assertEqual(map_command(decision, view, view, self.size), 6)
        self.assertEqual(self.resolve(view=view, answer=dict(answer, site="T10")), decision)
        with self.assertRaisesRegex(ValueError, "已完工"):
            self.resolve(view=view, answer=dict(answer, site="M10"))
        with self.assertRaisesRegex(ValueError, "已完工"):
            self.resolve(view=view, answer=dict(answer, site=60))

    def test_visible_tree_blocks_a_manual_farm_and_offers_a_site_at_the_same_dropoff(self):
        center = entity(10, "town_center", position=(18, 18, 0))
        worker = entity(11, position=(20, 20, 0))
        tree = entity(21, "wood", wood=30, position=(21.5, 18.5, 0))
        view = replace(sample(10, center, worker, tree), camera=(20, 20, 0), farm_available=True)
        request = dict(action="build", building="farm", actors=[11], point=[21.5, 18.5], accept_site_tradeoff=True)
        with self.assertRaises(ActionCheckError) as error:
            self.resolve(view=view, answer=request)
        self.assertEqual(error.exception.reason_code, "resource_footprint_occupied")
        self.assertEqual(error.exception.details["footprint_blockers"][0]["id"], 21)
        alternative = error.exception.details["same_area_candidate"]
        self.assertEqual((alternative["dropoff"]["id"], alternative["dropoff"]["gap_tiles"]), (10, 0))
        farm = self.resolve(view=view, answer=dict(request, point=alternative["point"]))
        self.assertEqual(map_command(farm, view, view, self.size), 3)
        self.assertIsNone(build_site_review(dict(farm, **site_context(farm, view, self.size))))

    def test_layout_compares_combined_footprints_and_uses_the_same_review_when_delegated(self):
        camp = entity(15, "mining_camp", position=(19, 21, 0))
        gold = entity(21, "gold", wood=800, position=(20.5, 20.5, 0))
        worker = entity(11, position=(22, 21, 0))
        view = replace(sample(10, camp, gold, worker, wood=300), camera=(20, 20, 0))
        pending = dict(building="house", point=[21, 19], state="sent_pending")
        request = dict(action="build", building="archery_range", actors=[11], point=[22.5, 21.5])
        decision = self.resolve(view=view, answer=request)
        review = build_site_review(dict(decision, **site_context(decision, view, self.size, [pending])))
        approach = next(row for row in review["site_space"]["reduced_access"] if row["id"] == 21)
        self.assertEqual((approach["open_before"], approach["open_after"]), (2, 1))
        self.assertIn("reduced_access", review["checks"])
        self.assertTrue(review["requires_confirmation"])
        self.assertFalse(needs_site_review(review, review, True))
        self.assertIn("可接近空格 2→1", site_review_feedback(review))
        delegated = dict(action="build", building="archery_range", actors=[11], site=request["point"])
        alternate = resolve_build_site(delegated, view.entities, view, self.size, {}, [pending])
        self.assertNotEqual(alternate["point"], request["point"])
        self.assertFalse(site_context(alternate, view, self.size, [pending])["site_space"]["reduced_access"])
        overlap = dict(decision, point=[21.5, 18.5])
        with self.assertRaises(ActionCheckError) as conflict:
            map_command(overlap, view, view, self.size, placements=[pending])
        self.assertEqual(conflict.exception.reason_code, "building_footprint_occupied")
        self.assertEqual(conflict.exception.details["footprint_blockers"][0]["state"], "sent_pending")

    def test_house_review_offers_open_space_before_minimizing_distance(self):
        center = entity(10, "town_center", position=(24, 24, 0))
        worker = entity(11, position=(27, 24, 0))
        view = replace(sample(10, center, worker, wood=300), camera=(26, 24, 0))
        touching = dict(action="build", building="house", actors=[11], point=[27, 24], resource_id=None,
                        reassign=False)
        touching.update(site_context(touching, view, self.size))
        review = build_site_review(touching)
        self.assertIn("uses_farm_space", review["checks"])
        self.assertTrue(review["requires_confirmation"])
        option = nearby_build_option(touching, view.entities, view, self.size, ())
        self.assertEqual(option["layout"]["farm_space_tiles"], 0)
        self.assertGreater(dist(option["point"], center["position"][:2]), 3)
        self.assertLessEqual(dist(option["point"], touching["point"]), 6)

    def test_equally_tight_clear_candidates_do_not_recommend_each_other(self):
        worker = entity(11, position=(9, 9, 0))
        left = entity(30, "house", position=(6, 9, 0))
        right = entity(31, "house", position=(13, 9, 0))
        view = replace(sample(10, worker, left, right, wood=300), camera=(9, 9, 0))
        pair = ([9.5, 9.5], [9.5, 10.5])
        for point, candidate in (pair, pair[::-1]):
            with self.subTest(point=point):
                request = dict(action="build", building="barracks", actors=[11], point=point)
                decision = self.resolve(view=view, answer=request)
                review = build_site_review(dict(decision, **site_context(decision, view, self.size)))
                self.assertIn("limited_passage_space", review["checks"])
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.build_site.footprint_clear",
                           side_effect=lambda point, *_: list(point) == candidate):
                    option = nearby_build_option(decision, view.entities, view, self.size, ())
                self.assertEqual(option["status"], "no_improvement")
                self.assertNotIn("point", option)
                self.assertIn("未找到能改善", site_review_feedback(dict(review, alternative=option)))

    def test_barracks_site_respects_the_side_chosen_even_far_from_center(self):
        center = entity(10, "town_center", position=(10, 10, 0))
        worker = entity(11, position=(41, 40, 0))
        view = replace(sample(10, center, worker, wood=300), camera=(40, 40, 0))
        answer = dict(action="build", building="barracks", actors=[11], site=[43, 39])
        decision = self.resolve(view=view, answer=answer)
        self.assertEqual(decision["site_grounding"]["region"], [43, 39])
        self.assertLessEqual(dist(decision["point"], answer["site"]), 6)
        self.assertGreater(dist(decision["point"], center["position"][:2]), 30)
        self.assertEqual(map_command(decision, view, view, self.size), 3)
        self.assertLess(self.resolve(view=view, answer=dict(answer, site="view"))["site_grounding"]["layout"]["builder_tiles"], 2)

    def test_future_farm_space_is_an_explicit_placement_preference(self):
        center = entity(10, "town_center", position=(24, 24, 0))
        worker = entity(11, position=(27, 24, 0))
        view = replace(sample(10, center, worker, wood=300), camera=(26, 24, 0))
        answer = dict(action="build", building="house", actors=[11], site="view")
        nearest = self.resolve(view=view, answer=answer)
        reserved = self.resolve(view=view, answer=dict(answer, preserve_farm_space=True))
        self.assertLess(nearest["site_grounding"]["layout"]["builder_tiles"],
                        reserved["site_grounding"]["layout"]["builder_tiles"])
        self.assertGreater(nearest["site_grounding"]["layout"]["farm_space_tiles"], 0)
        self.assertEqual(reserved["site_grounding"]["layout"]["farm_space_tiles"], 0)
