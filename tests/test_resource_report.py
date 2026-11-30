from dataclasses import replace
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, site_context
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import visible_resource_stats
from aoe2_pilot.adapters.aoe2.xs.observation.resource_report import dropoff_comparisons, observed_sites
from aoe2_pilot.adapters.aoe2.xs.observation.site_review import site_review_feedback
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from xs_fixtures import entity, sample


class ResourceReportTests(unittest.TestCase):
    def test_unstaffed_visible_sites_offer_dropoff_context_for_every_resource(self):
        center = entity(10, "town_center", position=(30, 30, 0))
        worker = entity(11, position=(31, 30, 0))
        sources = [entity(21, "berries", food=100, position=(21, 28, 0)),
                   entity(22, "berries", food=125, position=(22, 28, 0)),
                   entity(31, "wood", wood=100, position=(33, 32, 0)),
                   entity(32, "wood", wood=80, position=(34, 32, 0)),
                   entity(41, "gold", wood=800, position=(31, 21, 0)),
                   entity(51, "stone", food=350, position=(34, 37, 0))]
        costs = {"mill": 90, "lumber_camp": 60, "mining_camp": 100}
        opening = replace(sample(20, center, worker, *sources, wood=75), camera=center["position"],
                          building_wood_costs=costs)
        current = replace(opening, game_s=21, entities={k: v for k, v in opening.entities.items() if k != 41})
        size = (1616, 909)
        image = Image.new("RGB", size)
        expected = {"food": ("B21", 2, 225, "mill"), "wood": ("W31", 2, 180, "lumber_camp"),
                    "gold": ("G41", 1, 800, "mining_camp"), "stone": ("S51", 1, 350, "mining_camp")}
        for snapshot in (opening, current):
            view = observe_turn(snapshot, image, (opening,), (), (), feudal_trial=True, map_actions=True)
            context = describe_feudal_turn(view, (opening,), (), (), {}, None, post_feudal=False)
            comparisons = dropoff_comparisons(context.allocation["resource_report"], context.work_areas, set(),
                                              snapshot=snapshot)
            self.assertEqual(set(comparisons), set(expected) - ({"gold"} if snapshot is current else set()))
            for stock, comparison in comparisons.items():
                self.assertNotIn("current_delivery", comparison)
                option, = comparison["visible_sites"]
                anchor, count, remaining, building = expected[stock]
                self.assertEqual((option["build_anchor"], option["current_target_count"],
                                  option["confirmed_remaining"]), (anchor, count, remaining))
                self.assertEqual(option["nearest_dropoff"]["id"], center["id"])
                self.assertGreater(option["nearest_dropoff"]["straight_tiles"], 0)
                self.assertEqual(option["new_dropoff"], dict(building=building, wood_cost=costs[building],
                                                             can_afford_wood=costs[building] <= snapshot.wood))

    def test_visible_berries_are_another_mill_service_area_even_near_the_current_flock(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        sheep = entity(21, "livestock", food=3, position=(22.5, 20.5, 0))
        berry = entity(31, "berries", food=125, position=(26.5, 20.5, 0))
        worker = entity(11, target=21, position=(22, 20, 0))
        snapshot = replace(sample(20, center, sheep, berry, worker), camera=(23, 20, 0))
        size = (1616, 909)
        view = observe_turn(snapshot, Image.new("RGB", size), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        report = context.allocation["resource_report"]
        berry_site, = report["food"]["sites"]
        self.assertEqual((berry_site["build_anchor"], berry_site["current_remaining"]), ("B31", 125))
        proposal = dict(action="build", building="mill", actors=[11], site="F1", point=[23, 23])
        order = resolve_build_site(proposal, view.targets, snapshot, size, context.work_areas, resource_report=report)
        review = build_site_review(dict(order, **site_context(order, snapshot, size)), resource_report=report)
        self.assertEqual(review["site_resource"]["source_kinds"], {"livestock": 1})
        self.assertEqual(review["resource_options"], [dict(berry_site, stock="food")])
        self.assertIn("实际绑定 家畜 1", site_review_feedback(review))
        alternative = resolve_build_site(dict(proposal, site=berry_site["site"]), view.targets, snapshot, size,
                                         context.work_areas, resource_report=report)
        self.assertEqual(alternative["site_grounding"]["source_ids"], [31])

    def test_work_persists_with_unknown_amount_until_a_quantity_is_observed(self):
        size = (1616, 909)
        center = entity(10, "town_center")
        for stock, kind, quantity in (("food", "berries", "food"), ("wood", "wood", "wood"),
                                      ("gold", "gold", "wood"), ("stone", "stone", "food")):
            with self.subTest(stock=stock):
                source = entity(21, kind, position=(7, 7, 0), **{quantity: 100})
                worker = entity(11, action=609, target=21, position=(7, 7, 0))
                previous = sample(8, center, source, worker)
                for current, expected in ((sample(9, center, worker), None),
                                          (sample(9, center, worker, dict(source, **{quantity: 0})), 0)):
                    view = observe_turn(current, Image.new("RGB", size), [previous], (), (),
                                        feudal_trial=True, map_actions=True)
                    context = describe_feudal_turn(view, [previous], (), (), {}, None, post_feudal=False)
                    area = context.allocation["resource_report"][stock]["current_work_area"]
                    self.assertEqual(area["workers"], 1)
                    self.assertEqual(area["remaining"], expected)
                    self.assertEqual(visible_resource_stats(current, size)[kind]["remaining"], expected)
                    self.assertEqual(context.allocation["resources"][stock]["current_targets"], [])

    def test_remembered_forest_can_be_rechecked_and_only_fresh_trees_can_anchor_construction(self):
        center = entity(10, "town_center", position=(24, 94, 0))
        worker = entity(11, position=(23, 91, 0))
        trees = [entity(50 + i, "wood", wood=100, position=(25.5 + i, 82.5, 0)) for i in range(6)]
        scattered = entity(60, "wood", wood=100, position=(24.5, 94.5, 0))
        dimensions = (1616, 909)
        before = replace(sample(8, center, worker, *trees), camera=(26, 83, 0), view_scope="full")
        # The latest targeted read shows that one tree has run out.
        empty = replace(sample(9, center, worker, dict(trees[-1], wood=0)),
                        camera=before.camera, view_scope="focused")
        current = replace(sample(12, center, worker, scattered), camera=(24, 94, 0), view_scope="full")
        view = observe_turn(current, Image.new("RGB", dimensions), [before, empty], (), (),
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, [before, empty], (), (), {}, None, post_feudal=False)
        report = context.allocation["resource_report"]
        self.assertEqual(set(report), {"food", "wood", "gold", "stone"})
        site = next(row for row in report["wood"]["sites"] if row["known_resources"] == 5)
        self.assertEqual((site["known_resources"], site["last_seen_remaining"], site["current_target_count"]), (5, 500, 0))
        self.assertNotIn("build_anchor", site)
        look = parse_decision(site["camera_action"], view.targets, feudal=True, map_actions=True,
                              survey_sites=context.survey_sites, camera_steps=view.look_options)
        self.assertEqual(look["point"], site["tile"])
        with self.assertRaises(ActionCheckError) as stale:
            resolve_build_site(dict(action="build", building="lumber_camp", actors=[11], site=site["site"]),
                               view.targets, current, dimensions, context.work_areas, resource_report=report)
        self.assertEqual(stale.exception.reason_code, "site_resources_unconfirmed")
        self.assertEqual(stale.exception.details["camera_action"], site["camera_action"])

        after = replace(before, game_s=15, entities={k: v for k, v in before.entities.items() if k != 55})
        view = observe_turn(after, Image.new("RGB", dimensions), [before, empty, current], (), (look,),
                            feudal_trial=True, map_actions=True)
        updated = describe_feudal_turn(view, [before, empty, current], (), (), {}, None, post_feudal=False)
        report = updated.allocation["resource_report"]
        site = next(row for row in report["wood"]["sites"] if row["known_resources"] == 5)
        self.assertEqual(site["state"], "visible")
        plan = resolve_build_site(dict(action="build", building="lumber_camp", actors=[11],
                                       site=site["site"]), view.targets, after, dimensions, updated.work_areas,
                                  resource_report=report)
        self.assertIn(plan["resource_id"], view.targets)
        self.assertEqual(plan["site_grounding"]["site"], site["site"])
        self.assertEqual(plan["site_grounding"]["source_ids"], [50, 51, 52, 53, 54])

    def test_resource_camps_require_an_area_even_when_used_as_prerequisites(self):
        snapshot = sample(20, entity(11), entity(21, "wood", wood=100), entity(22, "gold", wood=200))
        for building, anchor in (("lumber_camp", 21), ("mining_camp", 22)):
            request = dict(action="build", building=building, actors=[11], point=[8, 5])
            for purpose in ("prerequisite", "prebuild"):
                with self.subTest(building=building, purpose=purpose), self.assertRaises(ActionCheckError) as failure:
                    resolve_build_site(dict(request, site=None, unbound_purpose=purpose), snapshot.entities,
                                       snapshot, (1616, 909), {}, resource_report={})
                self.assertEqual(failure.exception.reason_code, "service_area_required")
            if building == "lumber_camp":
                with self.assertRaises(ActionCheckError) as failure:
                    resolve_build_site(dict(request, resource_id=anchor, accept_site_tradeoff=True), snapshot.entities,
                                       snapshot, (1616, 909), {}, resource_report={})
                self.assertEqual(failure.exception.reason_code, "woodline_unconfirmed")
                continue
            decision = resolve_build_site(dict(request, resource_id=anchor), snapshot.entities,
                                          snapshot, (1616, 909), {}, resource_report={})
            self.assertEqual(decision["site_grounding"]["source_ids"], [anchor])

    def test_two_visible_trees_keep_an_anchor_and_separate_the_old_forest_count(self):
        trees = [entity(50 + i, "wood", wood=100, position=(24.5 + i, 21.5, 0)) for i in range(5)]
        current = replace(sample(20, dict(trees[0], wood=70), dict(trees[1], wood=60)), camera=(18, 18, 0))
        last_seen = {row["id"]: (10, row) for row in trees}
        site, = observed_sites(current, "wood", last_seen, set(current.entities), {"right": (24, 21)})
        self.assertEqual(site["known_resources"], 5)
        self.assertEqual(site["current_target_count"], 2)
        self.assertEqual(site["current_remaining"], 130)
        self.assertEqual(site["state"], "visible")
        self.assertIn(site["build_anchor"], ("W50", "W51"))
        self.assertEqual(site["camera_action"], {"action": "camera", "site": site["site"]})

    def test_manual_point_can_bind_a_work_area_and_compare_its_finished_mill(self):
        point = [25, 94]
        berry = entity(21, "berries", food=100, position=(22.5, 94.5, 0))
        mill = dict(entity(31, "mill", position=(27, 94, 0)), build_points=35, required_points=35,
                    hit_points=600, max_hit_points=600)
        snapshot = replace(sample(20, entity(11, position=(24, 94, 0)), berry, mill), camera=(24, 94, 0))
        area = dict(site="F2", tile=berry["position"][:2], current_resource_ids=[21], dropoff_building="mill")
        request = dict(action="build", building="mill", actors=[11], point=point, site="F2")
        sizes = (1616, 909)
        decision = resolve_build_site(request, snapshot.entities, snapshot, sizes, {"food": area}, resource_report={})
        group = site_context(decision, snapshot, sizes)["site_resource"]
        self.assertEqual(decision["point"], point)
        self.assertEqual(decision["site"], "F2")
        self.assertEqual(group["source_ids"], [21])
        self.assertEqual(group["same_area_buildings"][0]["id"], 31)
        self.assertEqual(group["same_area_buildings"][0]["state"], "completed")
