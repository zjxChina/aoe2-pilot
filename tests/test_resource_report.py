from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_action_snapshot
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import build_site_review, map_command, site_context
from aoe2_pilot.adapters.aoe2.xs.actions.resource_orders import resolve_gather_site
from aoe2_pilot.adapters.aoe2.xs.actions.unit_orders import active_livestock_routes, parse_unit_order
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import SCOUT_MOVE, WORKER_MOVE
from aoe2_pilot.adapters.aoe2.xs.observation.food_tradeoffs import (
    FOOD_TRADEOFF_HEADING, RESOURCE_REVIEW_HEADING, berry_supply_time,
)
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import visible_resource_stats
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import review_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.resource_report import dropoff_comparisons, observed_sites, resource_report_for_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.resource_sites import inspect_site
from aoe2_pilot.adapters.aoe2.xs.observation.site_review import site_review_feedback
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import (
    describe_feudal_turn, food_decision_facts, observe_turn, prepare_opening_prompt,
)
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY
from xs_fixtures import entity, sample


class ResourceReportTests(unittest.TestCase):
    def test_rechecked_empty_resource_prefers_scouting_until_new_evidence(self):
        size = (1616, 909)
        scout = entity(50, "scout", position=(35, 32, 0))
        worker = entity(11, position=(25, 25, 0))
        current = replace(sample(30, scout, worker), camera=(25, 25, 0), view_scope="full")
        view = observe_turn(current, Image.new("RGB", size), (), (), (), feudal_trial=True, map_actions=True)
        for stock, kind, tag in (("food", "berries", "berries-31"), ("wood", "wood", "forest-31"),
                                 ("gold", "gold", "gold-31"), ("stone", "stone", "stone-31")):
            with self.subTest(stock=stock):
                camera = dict(action="camera", site=tag)
                site = dict(site=tag, state="reviewed_no_current_target", last_checked_game_s=25,
                            sighting_game_s=[20, 20], resource_kind=kind, tile=[32, 25],
                            camera_reachable=True, camera_action=camera, source_ids=[31])
                context = SimpleNamespace(allocation={"resource_report": {stock: {"sites": [site]}}}, work_areas={})
                request = dict(action="gather", site=tag, resource=kind, actors=[11])

                with self.assertRaises(ActionCheckError) as blocked:
                    resolve_gather_site(request, view, context, ())
                recovery = blocked.exception.details
                self.assertEqual(blocked.exception.reason_code, "site_without_gather_target")
                self.assertNotIn("camera_action", recovery)
                self.assertEqual(recovery["scout_action"]["action"], "move")
                move = parse_unit_order(recovery["scout_action"], current)
                self.assertEqual(map_command(move, current, current, size), SCOUT_MOVE)

                site["sighting_game_s"] = [20, 28]
                with self.assertRaises(ActionCheckError) as new_sighting:
                    resolve_gather_site(request, view, context, ())
                self.assertEqual(new_sighting.exception.details, dict(site=tag, camera_action=camera))

                site["sighting_game_s"] = [20, 20]
                without_scout = replace(view, snapshot=replace(current, entities={11: worker}))
                with self.assertRaises(ActionCheckError) as worker_recovery:
                    resolve_gather_site(request, without_scout, context, ())
                fallback = parse_unit_order(worker_recovery.exception.details["scout_action"], without_scout.snapshot)
                self.assertEqual(fallback["actors"], [11])
                busy = replace(without_scout, snapshot=replace(current, entities={11: dict(worker, target=1)}))
                with self.assertRaises(ActionCheckError) as no_scout:
                    resolve_gather_site(request, busy, context, ())
                self.assertEqual(no_scout.exception.details, dict(site=tag, scout_state="no_available_move"))

    def test_inspection_and_dispatch_share_the_area_and_keep_hidden_quantities_historical(self):
        center = entity(10, "town_center", position=(20, 20, 0))
        worker = entity(11, position=(22, 21, 0))
        bush = entity(21, "berries", food=90, position=(24, 23, 0))
        neighbor = entity(22, "berries", food=75, position=(25, 23, 0))
        first = replace(sample(20, center, worker, bush, neighbor), camera=(24, 23, 0))
        hidden = replace(sample(21, center, worker), camera=(15, 17, 0))
        found = replace(sample(22, center, worker, neighbor), camera=(24, 23, 0))
        image = Image.new("RGB", (1616, 909))
        request = dict(action="gather", site="berries-21", actors=[11])
        for snapshot, expected in ((hidden, None), (found, 22)):
            with self.subTest(game_s=snapshot.game_s):
                view = observe_turn(snapshot, image, [first], (), (), feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, [first], [], [], {}, None, post_feudal=False)
                report = inspect_site(dict(site=request["site"]), view, context, [])
                area, = report["sites"]
                self.assertEqual(area["last_seen_remaining"], 165)
                self.assertEqual(area["nearest_completed_dropoffs"][0]["id"], 10)
                if expected is None:
                    self.assertEqual(area["current_targets"], [])
                    self.assertIsNone(area["current_remaining"])
                    with self.assertRaises(ActionCheckError) as unavailable:
                        resolve_gather_site(request, view, context, [])
                    self.assertEqual(unavailable.exception.reason_code, "site_without_gather_target")
                    recheck = unavailable.exception.details["camera_action"]
                    self.assertEqual(area["camera_action"], recheck)
                    self.assertEqual(parse_decision(recheck, view.targets, map_actions=True, feudal=True,
                                                    survey_sites=context.survey_sites, camera_steps=view.look_options)["point"], [24, 23])
                else:
                    self.assertEqual(area["current_remaining"], 75)
                    self.assertEqual([row["target"] for row in area["current_targets"]], ["B22"])
                    order = resolve_gather_site(request, view, context, [])
                    decision = parse_decision(order, view.targets, map_actions=True, feudal=True)
                    self.assertEqual((decision["target"], decision["actors"], decision["resource"]), (22, [11], "berries"))

    def test_work_area_requires_a_specific_food_type_when_it_has_multiple_jobs(self):
        workers = (entity(11, target=21, position=(23, 22, 0)), entity(12, target=22, position=(24, 22, 0)))
        bush = entity(21, "berries", food=90, position=(23, 23, 0))
        sheep = entity(22, "livestock", food=25, position=(25, 23, 0))
        snapshot = replace(sample(20, *workers, bush, sheep), camera=(24, 23, 0))
        view = observe_turn(snapshot, Image.new("RGB", (1616, 909)), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        request = dict(action="gather", site="F1", actors=[11], reassign=True)
        with self.assertRaises(ActionCheckError) as mixed:
            resolve_gather_site(request, view, context, [])
        self.assertEqual(mixed.exception.reason_code, "mixed_gather_site")
        self.assertEqual(resolve_gather_site(dict(request, resource="livestock"), view, context, [])["target"], 22)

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
        proposal = dict(action="build", building="mill", actors=[11], site="F1", point=[26, 23])
        order = resolve_build_site(proposal, view.targets, snapshot, size, context.work_areas, resource_report=report)
        review = build_site_review(dict(order, **site_context(order, snapshot, size)), resource_report=report,
                                   snapshot=snapshot)
        self.assertEqual(review["site_resource"]["source_kinds"], {"livestock": 1})
        option, = review["resource_options"]
        self.assertEqual({key: value for key, value in option.items() if key != "mill_delivery_estimate"},
                         dict(resource_report_for_prompt(report)["food"]["sites"][0],
                              stock="food", proposed_mill_delivery_tiles=1.0))
        self.assertEqual(option["mill_delivery_estimate"]["existing_median_tiles"],
                         berry_site["nearest_dropoff"]["straight_tiles"])
        feedback = site_review_feedback(review)
        self.assertIn("拟服务区 F1", feedback)
        self.assertIn("实际绑定 家畜 1", feedback)
        self.assertIn(f"{berry_site['site']}（浆果）", feedback)
        self.assertIn("现有交付点 town_center 10", feedback)
        self.assertIn("若交给拟建建筑约 1 格", feedback)
        self.assertIn("记录时可用 resource_id B31", feedback)
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"

            def prepare(site_review):
                return prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=site_review, last_model_choice=None,
                    post_feudal=False, log=log, turn=1, task_profile=EARLY_ECONOMY)[0]

            initial_prompt, prompt = prepare(None), prepare(review)
            initial_state, journal = (json.loads(line) for line in log.read_text(encoding="utf-8").splitlines())
        comparison = initial_state["dropoff_comparisons"]["food"]
        visible, = comparison["visible_sites"]
        self.assertEqual((visible["site"], visible["confirmed_remaining"]), (berry_site["site"], 125))
        self.assertEqual(visible["nearest_dropoff"]["id"], 10)
        self.assertEqual(visible["new_dropoff"]["building"], "mill")
        food = initial_state["food_tradeoffs"]["food"]
        amounts = {target["target"]: target["remaining"] for target in food["gather_targets"]}
        self.assertEqual(amounts, {"F21": 3, "B31": 125})
        self.assertEqual(food["visible_berry_sites"], [
            dict(site=berry_site["site"], build_anchor="B31", current_target_count=1,
                 current_remaining=125, nearest_dropoff=visible["nearest_dropoff"],
                 estimated_game_s_at_observed_rate=None),
        ])
        sheep_delivery, = food["livestock_dropoffs"]
        self.assertEqual(sheep_delivery, dict(
            site="F1", assigned_workers=1, current_remaining=3,
            nearest_completed_dropoffs=[dict(id=10, kind="town_center", nearest_for_sources=1)],
            median_straight_tiles=0.0,
        ))
        for text in (initial_prompt, prompt):
            lines = text.splitlines()
            section = json.loads(lines[lines.index(FOOD_TRADEOFF_HEADING) + 1])["food"]
            self.assertEqual(section["livestock_dropoffs"], food["livestock_dropoffs"])
            self.assertEqual(section["visible_berry_sites"], food["visible_berry_sites"])
        presented = json.loads(next(line.split("：", 1)[1] for line in initial_prompt.splitlines()
                                    if line.startswith("交付点比较：")))["food"]["visible_sites"]
        self.assertEqual(presented, [dict(site=berry_site["site"], new_dropoff=visible["new_dropoff"])])
        self.assertIn("磨坊服务区对照。", prompt)
        self.assertIn("F1（本轮羊区）可见余量 3", prompt)
        self.assertIn(f"{berry_site['site']}（浆果）", prompt)
        self.assertIn("当前可用 resource_id B31", prompt)
        self.assertNotIn('"site_review":', prompt)
        self.assertEqual(journal["site_review"]["current_livestock_dropoffs"], [sheep_delivery])
        self.assertEqual(journal["site_review"]["resource_options"], review["resource_options"])
        alternative = resolve_build_site(dict(proposal, site=berry_site["site"]), view.targets, snapshot, size,
                                         context.work_areas, resource_report=report)
        self.assertEqual(alternative["site_grounding"]["source_ids"], [31])

    def test_berry_supply_time_uses_matching_current_bushes(self):
        site = dict(source_ids=[31, 32, 33], current_target_count=2, current_remaining=180)
        observed = {"B31", "B32"}
        trends = {
            "B31": dict(readings=[dict(game_s=10, remaining=100), dict(game_s=20, remaining=90)]),
            "B32": dict(readings=[dict(game_s=10, remaining=100), dict(game_s=20, remaining=90)]),
            "B33": dict(readings=[dict(game_s=10, remaining=125)]),
        }
        self.assertEqual(berry_supply_time(site, observed, trends, 20), 90)
        self.assertIsNone(berry_supply_time(site, observed, trends, 30))
        self.assertIsNone(berry_supply_time(site, {"B31", "B33"}, trends, 20))

    def test_reported_food_area_binds_only_its_own_resource_type(self):
        size = (1616, 909)
        image = Image.new("RGB", size)
        worker = entity(11, position=(29, 23, 0))
        berries = entity(31, "berries", food=125, position=(30.5, 25.5, 0))
        for kind in ("livestock", "hunt"):
            with self.subTest(kind=kind):
                source = dict(entity(21, kind, food=125, position=(30.5, 22.5, 0)), predator=False, life_state="dead")
                unseen = dict(source, id=22, position=(31.5, 22.5, 0))
                prior = replace(sample(19, worker, source, unseen, berries), camera=(30, 22, 0))
                current = replace(sample(20, worker, source, berries), camera=(25, 22, 0))
                view = observe_turn(current, image, (prior,), (), (), feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, (prior,), (), (), {}, None, post_feudal=False)
                report = context.allocation["resource_report"]
                site = next(row for row in report["food"]["sites"] if row["resource_kind"] == kind)
                self.assertEqual(site["current_target_count"], 1)
                request = dict(action="build", building="mill", site=site["site"], actors=[11])
                for placement in ({}, {"point": [33, 24]}):
                    order = resolve_build_site(dict(request, **placement), view.targets, current, size,
                                               context.work_areas, resource_report=report)
                    self.assertEqual((order["resource"], order["site_grounding"]["source_ids"]), (kind, [21]))
                    self.assertEqual(map_command(order, current, current, size), 3)
                legacy_site = {key: value for key, value in site.items() if key != "resource_kind"}
                legacy_order = resolve_build_site(request, view.targets, current, size, context.work_areas,
                                                  resource_report={"food": {"sites": [legacy_site]}})
                self.assertEqual(legacy_order["resource"], kind)
                depleted = replace(current, entities={**current.entities, 21: dict(source, food=0)})
                with self.assertRaises(ActionCheckError) as error:
                    resolve_build_site(request, view.targets, depleted, size, context.work_areas, resource_report=report)
                self.assertEqual(error.exception.reason_code, "site_resources_unconfirmed")
                self.assertEqual(error.exception.details["camera_action"], site["camera_action"])

    def test_scouted_berries_are_comparable_before_proposing_a_mill_for_sheep(self):
        center = entity(10, "town_center", position=(78, 13, 0))
        sheep = entity(21, "livestock", food=100, position=(76, 13, 0))
        worker = entity(11, target=21, action=609, position=(76, 13, 0))
        remote_sheep = entity(22, "livestock", food=100, position=(71.5, 30.5, 0))
        hunt = entity(23, "hunt", food=340, position=(80.5, 27.5, 0))
        berries = {i: entity(i, "berries", food=125, position=(84.5 + offset, 0.5, 0))
                   for offset, i in enumerate(range(31, 35))}
        camera = (73, 18, 0)
        prior = replace(sample(26, center, worker, sheep, remote_sheep, hunt), camera=camera,
                        scout_berries=berries)
        current = replace(sample(135, center, worker, sheep), camera=camera, farm_available=False,
                          building_wood_costs={"mill": 90, "lumber_camp": 110})
        size = (1616, 909)
        view = observe_turn(current, Image.new("RGB", size), (prior,), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (prior,), (), (), {}, None, post_feudal=False)
        report = context.allocation["resource_report"]
        site = next(row for row in report["food"]["sites"] if row["site"] == "S1")
        self.assertNotIn("build_anchor", site)
        self.assertIsNone(site.get("current_remaining"))

        decision = resolve_build_site(dict(action="build", building="mill", actors=[11], site="F1", point=[72, 15]),
                                      view.targets, current, size, context.work_areas, resource_report=report)
        review = build_site_review(dict(decision, **site_context(decision, current, size)), resource_report=report,
                                   snapshot=current)
        self.assertIn("does_not_shorten_dropoff", review["checks"])
        feedback = site_review_feedback(review)
        self.assertIn("当前可采编号和余量待确认", feedback)
        self.assertIn("先向上接近", feedback)
        self.assertIn("预计反而多走 2.2 格", feedback)
        fruit = next(row for row in review["resource_options"] if row["site"] == "S1")
        self.assertGreater(fruit["proposed_mill_delivery_tiles"], fruit["nearest_dropoff"]["straight_tiles"])
        self.assertNotIn("build_anchor", fruit)

        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            comparisons = []
            for profile in (None, EARLY_ECONOMY):
                prompt = prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=review, last_model_choice=None,
                    post_feudal=False, log=log, turn=1, task_profile=profile)[0]
                lines = prompt.splitlines()
                block = lines[lines.index("磨坊服务区对照。"):]
                self.assertTrue(any("本轮羊区" in line and "余量 100" in line for line in block))
                self.assertTrue(any("S1（浆果）" in line and "当前可采编号和余量待确认" in line
                                    and '"action":"camera"' in line for line in block))
                tradeoffs = json.loads(lines[lines.index(FOOD_TRADEOFF_HEADING) + 1])
                reminder, = tradeoffs["food"]["berry_rechecks"]
                self.assertEqual(reminder["camera_action"], dict(action="camera", site="S1"))
                self.assertIsNone(reminder["last_seen_remaining"])
                self.assertIsNone(reminder["current_remaining"])
                sheep, = tradeoffs["food"]["livestock_dropoffs"]
                self.assertEqual(sheep["nearest_completed_dropoffs"][0]["kind"], "town_center")
                self.assertEqual(tradeoffs["wood"]["mill_and_lumber_camp"], dict(total_wood=200, wood_shortfall=50))
                comparison = next(line for line in lines if line.startswith("交付点比较："))
                comparisons.append(json.loads(comparison.split("：", 1)[1])["food"])
        self.assertEqual(comparisons[0], comparisons[1])
        comparison = comparisons[0]
        self.assertEqual(comparison["current_delivery"][0]["dropoff"]["id"], 10)
        berry_option = comparison["can_recheck"][0]
        self.assertEqual(berry_option, dict(site="S1", last_seen_sources=4, nearest_dropoff={
            "id": 10, "kind": "town_center", "straight_tiles": 11.2}, camera_action={"action": "camera", "site": "S1"},
            toward="up"))
        look = parse_decision(berry_option["camera_action"], view.targets, map_actions=True, feudal=True,
                              survey_sites=context.survey_sites, camera_steps=view.look_options)
        self.assertEqual(look["point"], list(view.look_options["up"]))

    def test_next_food_options_include_offscreen_owned_sheep_while_berries_are_active(self):
        size = (1616, 909)
        center = entity(10, "town_center", position=(25, 24, 0))
        berries = entity(21, "berries", food=75, position=(27, 25, 0))
        worker = entity(11, action=609, target=21, position=(27, 25, 0))
        sheep = entity(42, "livestock", food=100, position=(75, 24, 0))
        snapshot = replace(sample(40, center, worker, berries), camera=(25, 24, 0),
                           farm_available=True, owned_livestock={42: sheep})
        view = observe_turn(snapshot, Image.new("RGB", size), (snapshot,), {11}, (),
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (snapshot,), (), (), {}, None, post_feudal=False)
        continuity = context.food["continuity"]
        self.assertEqual(continuity["current_work"]["B21"]["remaining"], 75)
        self.assertEqual(continuity["owned_livestock"], [dict(
            id=42, tile=(75, 24), food=100, nearest_dropoff="T10", straight_tiles=47.5)])
        self.assertEqual(continuity["livestock_dropoffs"], [dict(tag="T10", tile=(25, 24), on_screen=True)])
        self.assertEqual(continuity["new_farm_sites"], ["T10"])
        self.assertNotIn(42, view.targets)

        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            for profile in (None, EARLY_ECONOMY):
                prompt, _, _, _ = prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None,
                    post_feudal=False, log=log, turn=1, task_profile=profile)
                self.assertIn(json.dumps(continuity, ensure_ascii=False), prompt)
                self.assertEqual(prompt.count('"owned_livestock":'), 1)

    def test_remote_livestock_remain_available_across_turns_until_they_reach_a_dropoff(self):
        size = (1616, 909)
        center = entity(10, "town_center", position=(25, 24, 0))
        mill = dict(entity(20, "mill", position=(55, 24, 0)), build_points=35, required_points=35,
                    hit_points=660, max_hit_points=660)
        foundation = dict(entity(21, "mill", position=(45, 24, 0)), build_points=7, required_points=35,
                          hit_points=120, max_hit_points=660)
        worker = dict(entity(11, target=10, food=5, position=(25, 25, 0)), secondary_target=44)
        herd = {ident: entity(ident, "livestock", food=100, position=(x, 24, 0))
                for ident, x in ((41, 72), (42, 75), (43, 28), (44, 71), (45, 69), (46, 73))}
        before = replace(sample(30, center, worker), owned_livestock={41: herd[41]})
        observed = replace(sample(40, center, mill, foundation, worker, herd[46]), camera=(25, 24, 0),
                           owned_livestock={ident: herd[ident] for ident in (41, 42, 43, 44, 45)})
        move = dict(action="bring_livestock", actors=[45], point=[27.5, 24.5], target=10,
                    game_s=39, sequence=1, turn=1, code=13)
        waiting = replace(observed, game_s=42)
        arrived = replace(observed, game_s=90, owned_livestock={**observed.owned_livestock,
                          41: dict(herd[41], position=(27.5, 23.5, 0)),
                          42: dict(herd[42], position=(56.5, 24.5, 0)),
                          45: dict(herd[45], position=(27.5, 24.5, 0))})
        history = (before, observed, waiting, arrived)
        expected_return = {"actors": [41, 42], "dropoff_targets": ["T10", "M20"]}
        expected_route = [dict(actors=[45], target=10, point=move["point"], state="movement_unconfirmed")]

        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"
            for frame in (observed, waiting, arrived):
                samples = tuple(row for row in history if row.game_s <= frame.game_s)
                view = observe_turn(frame, Image.new("RGB", size), samples, {11}, [move], feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, samples, [move], (), {}, None, post_feudal=False)
                for profile in (None, EARLY_ECONOMY):
                    prompt = prepare_opening_prompt(
                        view, context, {}, [move], None, action_failures=(), auto_scout_result=None,
                        resource_views=(), pending_site_review=None, last_model_choice=None,
                        post_feudal=False, log=log, turn=2, task_profile=profile,
                        samples=samples)[0]
                    lines = prompt.splitlines()
                    tradeoffs = json.loads(lines[lines.index(FOOD_TRADEOFF_HEADING) + 1])
                    if frame is arrived:
                        self.assertNotIn("livestock_return_options", tradeoffs)
                        self.assertNotIn("livestock_on_route", tradeoffs)
                    else:
                        self.assertEqual(next(iter(tradeoffs)), "livestock_return_options")
                        self.assertEqual(tradeoffs["livestock_return_options"], expected_return)
                        self.assertEqual(tradeoffs["livestock_on_route"], expected_route)

        self.assertEqual(active_livestock_routes(observed, history, [move]), {45: (move, "movement_unconfirmed")})
        later = replace(observed, game_s=120)
        self.assertEqual(active_livestock_routes(later, history, [move]), {})

    def test_due_food_review_offers_camera_and_rebuilds_gather_targets_from_the_new_view(self):
        image = Image.new("RGB", (1616, 909))
        center = entity(10, "town_center", position=(78, 13, 0))
        worker = entity(11, position=(78, 15, 0))
        old_sheep = entity(21, "livestock", food=90, position=(78, 23, 0))
        berries = entity(31, "berries", food=100, position=(80, 14, 0))
        tree = entity(41, "wood", wood=100, position=(76, 12, 0))
        stone = entity(51, "stone", food=350, position=(82, 24, 0))
        prior = replace(sample(8, center, worker, old_sheep, stone), camera=(78, 23, 0))
        before = replace(sample(10, center, worker, berries, tree, wood=52), camera=(78, 13, 0), farm_available=True)
        ready = replace(before, game_s=15, wood=64)
        next_sheep = entity(22, "livestock", food=100, position=(79, 23, 0))
        after = replace(sample(20, center, worker, next_sheep, wood=58), camera=prior.camera, farm_available=True)
        condition = {"all": [dict(metric="wood_stock", op="gte", value=60)]}
        plan = {"todo-1-1": dict(status="deferred", purpose="接续采食", next_step="考虑回看羊点 F21 或开田",
                                review_if=condition)}

        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "actions.jsonl"

            def observe(snapshot, history, items, turn):
                view = observe_turn(snapshot, image, history, (), (), feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, history, (), (), {}, None, post_feudal=False)
                facts = food_decision_facts(snapshot, context)
                items, reviews = review_pending_items(items, facts, turn, snapshot=snapshot, samples=history)
                prompt, _, _, _ = prepare_opening_prompt(
                    view, context, {}, (), None, action_failures=(), auto_scout_result=None, resource_views=(),
                    pending_site_review=None, last_model_choice=None, post_feudal=False, log=log,
                    turn=turn, task_profile=EARLY_ECONOMY, samples=history, pending_items=items, pending_reviews=reviews,
                )
                lines = prompt.splitlines()
                choices = json.loads(lines[lines.index(FOOD_TRADEOFF_HEADING) + 1])
                if RESOURCE_REVIEW_HEADING in lines:
                    choices["due_review"] = json.loads(lines[lines.index(RESOURCE_REVIEW_HEADING) + 1])
                return view, context, items, choices

            _, _, plan, waiting = observe(before, [prior], plan, 30)
            self.assertNotIn("due_review", waiting)

            view, context, plan, choices = observe(ready, [prior, before], plan, 31)
            food = choices["food"]
            self.assertEqual(food["gather_targets"], [dict(kind="berries", target="B31", remaining=100)])
            due = choices["due_review"]
            self.assertEqual(due["pending_item_ids"], ["todo-1-1"])
            self.assertEqual(due["current_targets"], dict(food=["B31"], wood=["W41"], gold=[], stone=[]))
            rechecks = {option["kind"]: option for option in due["recheck_actions"]}
            self.assertEqual(set(rechecks), {"livestock", "stone"})
            option = rechecks["livestock"]
            self.assertEqual((option["last_seen_remaining"], option["current_remaining"]), (90, None))
            self.assertEqual(choices["wood"]["farm"]["build_options"], [dict(action="build", building="farm", site="T10")])
            camera = parse_decision(option["camera_action"], view.targets, feudal=True, map_actions=True,
                                    survey_sites=context.survey_sites, camera_steps=view.look_options)
            self.assertEqual(camera["point"], [78, 23])
            self.assertIsNotNone(map_command(camera, ready, ready, image.size))
            stale = dict(action="gather", actors=[11], target="F21", resource="livestock")
            with self.assertRaises(ActionCheckError):
                parse_decision(stale, view.targets, feudal=True, map_actions=True)

            view, context, _, choices = observe(after, [prior, before, ready], plan, 32)
            due = choices["due_review"]
            food = choices["food"]
            self.assertEqual(due["pending_item_ids"], ["todo-1-1"])
            self.assertEqual(due["current_targets"]["food"], ["F22"])
            self.assertEqual(food["gather_targets"],
                             [dict(kind="livestock", target="F22", remaining=100, life_state="unknown")])
            self.assertEqual(food["visible_berry_sites"], [])
            remembered, = food["berry_rechecks"]
            self.assertEqual(remembered["last_seen_remaining"], 100)
            self.assertIsNone(remembered["current_remaining"])
            self.assertFalse(any(option["kind"] == "berries" for option in due["recheck_actions"]))
            camera = parse_decision(remembered["camera_action"], view.targets, feudal=True, map_actions=True,
                                    survey_sites=context.survey_sites, camera_steps=view.look_options)
            self.assertEqual(camera["point"], [80, 14])
            with self.assertRaises(ActionCheckError):
                parse_decision(stale, view.targets, feudal=True, map_actions=True)
            gather = parse_decision(dict(stale, target="F22"), view.targets, feudal=True, map_actions=True)
            self.assertEqual(gather["target"], 22)
            self.assertIsNotNone(command_from(gather, after, after))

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

    def test_scattered_wood_keeps_its_gather_targets_and_legacy_site_reference(self):
        size = (1616, 909)
        worker = entity(11, position=(22, 24, 0))
        trees = [entity(50 + i, "wood", wood=100, position=(21.5 + 3 * i, 24.5, 0)) for i in range(3)]
        current = replace(sample(20, worker, *trees), camera=(24, 24, 0), view_scope="full")
        view = observe_turn(current, Image.new("RGB", size), (), (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, (), (), (), {}, None, post_feudal=False)
        report = context.allocation["resource_report"]
        site, = report["wood"]["sites"]
        self.assertEqual((site["site"], site["current_target_count"]), ("wood-50", 3))
        self.assertNotIn("build_anchor", site)
        for reference in (site["site"], "forest-52"):
            with self.subTest(reference=reference):
                gather = resolve_gather_site(dict(action="gather", actors=[11], site=reference), view, context, ())
                self.assertEqual((gather["site"], gather["target"]), ("wood-50", 50))
                with self.assertRaises(ActionCheckError) as blocked:
                    resolve_build_site(dict(action="build", building="lumber_camp", actors=[11], site=reference),
                                       view.targets, current, size, context.work_areas, resource_report=report)
                self.assertEqual(blocked.exception.reason_code, "woodline_unconfirmed")
                self.assertEqual(blocked.exception.details["selected_site"], "wood-50")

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
        self.assertTrue(site["site"].startswith("forest-"))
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
        self.assertEqual([row["camera_action"] for row in stale.exception.details["resource_options"]],
                         [site["camera_action"]])
        self.assertIn("提交回执里的 camera_action", str(stale.exception))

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

    def test_lumber_recheck_offers_unit_movement_and_reports_a_new_binding(self):
        size = (1616, 909)
        worker = entity(11, position=(26, 25, 0))
        scout = entity(20, "scout", position=(23, 27, 0))
        trees = [entity(50 + i, "wood", wood=100, position=(30.5 + i, 25.5, 0)) for i in range(5)]
        camera = (30, 25, 0)
        previous = replace(sample(10, worker, scout, *trees), camera=camera, view_scope="full")
        commands = [dict(action="camera", target=-1, actors=[], site="forest-50", point=[30.5, 25.5],
                         camera_before=[24, 25], game_s=19, sequence=1)]
        request = dict(action="build", building="lumber_camp", actors=[11], site="forest-50")

        for objects, reason, actor, verb in (([scout], "site_resources_unconfirmed", 20, SCOUT_MOVE),
                                              ([trees[0]], "woodline_unconfirmed", 11, WORKER_MOVE)):
            with self.subTest(reason=reason):
                current = replace(sample(20, worker, *objects, wood=120), camera=camera, view_scope="full")
                view = observe_turn(current, Image.new("RGB", size), [previous], (), commands,
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, [previous], commands, (), {}, None, post_feudal=False)
                report = context.allocation["resource_report"]
                with self.assertRaises(ActionCheckError) as failure:
                    resolve_build_site(request, view.targets, current, size, context.work_areas, resource_report=report)
                details = failure.exception.details
                self.assertEqual(failure.exception.reason_code, reason)
                self.assertNotIn("camera_action", details)
                self.assertNotIn("camera_action", str(failure.exception))
                self.assertNotIn("bindable_sites", report["wood"])
                move = details["scout_action"]
                self.assertEqual((move["action"], move["actors"]), ("move", [actor]))
                self.assertEqual(check_action_snapshot(parse_unit_order(move, current), view, current), verb)

        depleted = [dict(tree, wood=0) for tree in trees]
        fresh = [entity(60 + i, "wood", wood=100, position=(30.5 + i, 26.5, 0)) for i in range(2)]
        current = replace(sample(30, worker, scout, *depleted, *fresh, wood=120), camera=camera, view_scope="full")
        view = observe_turn(current, Image.new("RGB", size), [previous], (), commands,
                            feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, [previous], commands, (), {}, None, post_feudal=False)
        report = context.allocation["resource_report"]
        self.assertEqual(report["wood"]["bindable_sites"], [dict(site="forest-60", resource_id="W60")])
        self.assertNotIn("scout_action", report["wood"]["sites"][0])
        plan = resolve_build_site(dict(request, site="forest-60"), view.targets, current, size,
                                  context.work_areas, resource_report=report)
        self.assertEqual(plan["site_grounding"]["source_ids"], [60, 61])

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
        self.assertTrue(site["site"].startswith("forest-"))
        self.assertIn(site["build_anchor"], ("W50", "W51"))
        self.assertTrue(site["can_bind_lumber_camp"])
        self.assertEqual(site["camera_action"], {"action": "camera", "site": site["site"]})
        partial = replace(current, entities={50: current.entities[50]})
        historical, = observed_sites(partial, "wood", last_seen, {50}, {"right": (24, 21)})
        self.assertEqual((historical["state"], historical["current_target_count"]), ("visible", 1))
        self.assertFalse(historical["can_bind_lumber_camp"])
        self.assertNotIn("build_anchor", historical)
        self.assertEqual(historical["camera_action"], {"action": "camera", "site": historical["site"]})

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
