from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.build_preview import preview_build
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.building_space import footprint_bounds, footprint_tiles
from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import load_economy_knowledge
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.runtime.knowledge_decision import KnowledgeDecision
from xs_fixtures import entity, sample


class BuildPreviewTests(TestCase):
    def test_preview_can_compare_fields_while_saving_wood_and_avoids_pending_footprint(self):
        center = entity(10, "town_center", position=(25, 25, 0))
        worker = entity(11, position=(24, 25, 0))
        snapshot = replace(sample(20, center, worker, wood=25), camera=(25, 25, 0), farm_available=True)
        size = (1616, 909)
        view = observe_turn(snapshot, Image.new("RGB", size), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        pending = dict(building="farm", point=[30.5, 25.5], state="sent_pending")
        context.construction.append(pending)
        result = preview_build(dict(action="preview_build", building="farm", site="T10"), view, context, ())
        self.assertEqual((result["status"], result["wood_cost"], result["affordable"]), ("previewed", 60, False))
        self.assertEqual(len(result["candidates"]), 3)
        occupied = footprint_tiles(footprint_bounds(pending["point"], "farm"))
        points = []
        for candidate in result["candidates"]:
            self.assertFalse(footprint_tiles(tuple(candidate["footprint"])) & occupied)
            self.assertEqual(candidate["delivery"]["id"], 10)
            self.assertNotIn("actors", candidate["proposal"])
            points.append(candidate["proposal"]["point"])
        affordable = replace(snapshot, wood=150)
        normal = resolve_build_site(dict(action="build", building="farm", site="T10", actors=[11]), view.targets,
                                    affordable, size, {}, (pending,))
        self.assertEqual(points[0], normal["point"])
        self.assertEqual(context.construction, [pending])

    def test_preview_returns_same_mill_site_options_to_the_decision(self):
        worker = entity(11, position=(25, 24, 0))
        center = entity(10, "town_center", position=(23, 20, 0))
        berries = [entity(21, "berries", food=125, position=(25, 26, 0)),
                   entity(22, "berries", food=125, position=(25, 27, 0))]
        snapshot = replace(sample(20, center, worker, *berries), camera=(25, 25, 0))
        view = observe_turn(snapshot, Image.new("RGB", (1616, 909)), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        site = context.allocation["resource_report"]["food"]["sites"][0]["site"]
        query = dict(action="preview_build", building="mill", site=site, actors=[11])
        model = Mock()
        choice = dict(action="observe")
        model.ask.side_effect = [query, choice]
        events = []
        decision = KnowledgeDecision(load_economy_knowledge()).ask(
            model, images=(), prompt="本轮观察", cards=(), deadline=20, clock=lambda: 10,
            record=events.append, queries={"preview_build": lambda request: preview_build(request, view, context, ())})
        self.assertEqual(decision, choice)
        self.assertEqual(events[0]["event"], "build_preview")
        row = events[0]["result"]["candidates"][0]
        self.assertEqual(row["proposal"]["site"], site)
        self.assertEqual(row["delivery"]["remaining"], 250)
        self.assertEqual(row["delivery"]["distance_basis"], "open_dropoff_tiles")
        self.assertGreater(row["delivery"]["median_tiles_saved"], 0)
        self.assertIn("当前建造选址预览", model.ask.call_args.kwargs["prompt"])
        self.assertEqual(context.construction, [])
