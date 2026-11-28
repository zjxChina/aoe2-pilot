from dataclasses import replace
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from xs_fixtures import entity, sample


class ResourceReportTests(unittest.TestCase):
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
        site, = report["wood"]["sites"]
        self.assertEqual((site["known_resources"], site["last_seen_remaining"], site["current_target_count"]), (5, 500, 0))
        self.assertNotIn("build_anchor", site)
        look = parse_decision(site["camera_action"], view.targets, feudal=True, map_actions=True,
                              survey_sites=context.survey_sites, camera_steps=view.look_options)
        self.assertEqual(look["point"], site["tile"])
        with self.assertRaisesRegex(ValueError, "本轮没有该工作区编号"):
            resolve_build_site(dict(action="build", building="lumber_camp", actors=[11], site=site["site"]),
                               view.targets, current, dimensions, context.work_areas)

        after = replace(before, game_s=15, entities={k: v for k, v in before.entities.items() if k != 55})
        view = observe_turn(after, Image.new("RGB", dimensions), [before, empty, current], (), (look,),
                            feudal_trial=True, map_actions=True)
        updated = describe_feudal_turn(view, [before, empty, current], (), (), {}, None, post_feudal=False)
        site, = updated.allocation["resource_report"]["wood"]["sites"]
        self.assertEqual(site["state"], "visible")
        plan = resolve_build_site(dict(action="build", building="lumber_camp", actors=[11],
                                       resource_id=site["build_anchor"]),
                                  view.targets, after, dimensions, updated.work_areas)
        self.assertIn(plan["resource_id"], view.targets)
