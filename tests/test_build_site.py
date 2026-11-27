"""Regression tests for model-selected resource areas and tool-selected footprints."""

from dataclasses import replace
from math import dist
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, map_command, site_context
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
