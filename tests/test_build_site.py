"""Regression tests for model-selected resource areas and tool-selected footprints."""

from dataclasses import replace
from math import dist
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, map_command, needs_site_review, site_context
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import better_base_site, resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.building_space import footprint_bounds
from xs_fixtures import entity, sample


class BuildSiteTests(unittest.TestCase):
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
        self.assertLess(context["site_resource"]["median_tiles"], context["site_resource"]["existing_median_tiles"])
        self.assertEqual(map_command(decision, self.view, self.view, self.size), 6)

    def test_sparse_camp_prefers_space_away_from_mill_and_reviews_the_investment(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        mill = dict(entity(12, "mill", position=(21, 94, 0)), build_points=10, required_points=35,
                    hit_points=172, max_hit_points=600)
        worker = entity(11, position=(20, 92, 0))
        trees = [entity(40, "wood", wood=100, position=(19.5, 94.5, 0)),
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
        self.assertIn("small_wood_group_with_nearby_dropoff", review["checks"])
        self.assertTrue(needs_site_review(review, None, False))
        explicit = dict(review, site_grounding=None, resource_id=41)
        self.assertFalse(needs_site_review(explicit, review, False))
        blocked = dict(explicit, checks=[*review["checks"], "possible_footprint_overlap"])
        self.assertTrue(needs_site_review(blocked, review, True))
        self.assertTrue(needs_site_review(blocked, blocked, False))
        self.assertFalse(needs_site_review(blocked, blocked, True))

        manual = dict(action="build", building="lumber_camp", point=decision["point"], resource_id=None)
        choice = dict(site="forest-90", tile=[25, 81], state="recheck")
        checked = build_site_review(dict(manual, **site_context(manual, view, self.size)), forest_sites=[choice])
        self.assertEqual(checked["site_resource"]["count"], 2)
        self.assertEqual(checked["other_forest_sites"], ["forest-90"])
        self.assertFalse(needs_site_review(checked, checked, False))

    def test_mill_prefers_clearance_even_when_it_has_a_food_anchor(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        worker = entity(11, position=(20, 92, 0))
        berry = entity(42, "berries", food=100, position=(21.5, 92.5, 0))
        view = replace(sample(30, center, worker, berry), camera=(24, 94, 0))
        request = dict(action="build", building="mill", actors=[11], resource_id=42)
        manual = dict(request, point=[21, 94])
        review = build_site_review(dict(manual, **site_context(manual, view, self.size)))
        self.assertIn("mill_tight_to_town_center", review["checks"])
        self.assertFalse(needs_site_review(review, review, False))
        selected = resolve_build_site(request, view.entities, view, self.size, {})
        improved = build_site_review(dict(selected, **site_context(selected, view, self.size)))
        self.assertNotIn("mill_tight_to_town_center", (improved or {}).get("checks", ()))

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
        camp = dict(building="lumber_camp", point=[18, 92], resource_id=None)
        choices = [dict(site="forest-90", tile=[25, 81], state="recheck")]
        checked_camp = build_site_review(dict(camp, **site_context(camp, view, self.size)), forest_sites=choices)
        self.assertIn("no_confirmed_wood_at_site", checked_camp["checks"])
        self.assertTrue(checked_camp["requires_confirmation"])
        self.assertEqual(checked_camp["other_forest_sites"], ["forest-90"])
        self.assertFalse(needs_site_review(checked_camp, checked_camp, False))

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
        with self.assertRaisesRegex(ValueError, "二选一"):
            self.resolve(answer=explicit)
        del explicit["site"]
        self.assertIsNone(self.resolve(answer=explicit))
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

    def test_house_review_offers_open_space_before_minimizing_distance(self):
        center = entity(10, "town_center", position=(24, 24, 0))
        worker = entity(11, position=(27, 24, 0))
        view = replace(sample(10, center, worker, wood=300), camera=(26, 24, 0))
        touching = dict(action="build", building="house", actors=[11], point=[27, 24], resource_id=None,
                        reassign=False)
        touching.update(site_context(touching, view, self.size))
        self.assertIn("uses_farm_space", build_site_review(touching)["checks"])
        option = better_base_site(touching, view.entities, view, self.size, ())
        self.assertEqual(option["layout"]["farm_space_tiles"], 0)
        self.assertGreater(dist(option["point"], center["position"][:2]), 3)
        self.assertLessEqual(dist(option["point"], touching["point"]), 6)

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
