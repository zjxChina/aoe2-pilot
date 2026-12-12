import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.build_site import resolve_build_site
from aoe2_pilot.adapters.aoe2.xs.actions.map_action_checks import map_command
from aoe2_pilot.adapters.aoe2.xs.actions.unit_orders import parse_unit_order
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.food_transition import food_context
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import END, MAGIC, PACKET, ROW, SCOUT_MOVE, decode, encode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import build_observation, camera_result, camera_steps
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import resource_search_context, scout_feedback, view_point
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import remember_decision_reason
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import pending_item_view, update_pending_item, update_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.game_observation import retain_view_reason
from aoe2_pilot.adapters.aoe2.xs.observation.resource_report import mining_survey_feedback, resource_report
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from xs_fixtures import entity, sample
from aoe2_pilot.adapters.aoe2.xs.actions.auto_scout import enable_auto_scout
from aoe2_pilot.adapters.aoe2.xs.actions.scout_panel import auto_scout_button_point, scout_panel_visible


class ScoutTests(unittest.TestCase):
    def test_historical_mine_id_is_only_resolved_as_unambiguous_camera_reference(self):
        site = dict(site="gold-77", tile=[60.5, 52.5], historical_mine_ids=[77, 78],
                    camera_reachable=True, camera_action=dict(action="camera", site="gold-77"))
        for reference in (77, "77", "G78"):
            decision = parse_decision(dict(action="camera", target=reference), {},
                                      map_actions=True, feudal=True, survey_sites=[site])
            self.assertEqual((decision["site"], decision["target"], decision["point"]),
                             ("gold-77", -1, [60.5, 52.5]))
        far = dict(site, camera_reachable=False, toward="right")
        decision = parse_decision(dict(action="camera", target=78), {}, map_actions=True, feudal=True,
                                  survey_sites=[far], camera_steps={"right": [54, 46]})
        self.assertEqual(decision["point"], [54, 46])
        self.assertEqual(decision["site_destination"]["site"], "gold-77")
        stale = dict(site, camera_action=None)
        other = dict(site, site="gold-79", historical_mine_ids=[78])
        for sites, reference in (([stale], 77), ([site, other], 78), ([site], True), ([site], "S78")):
            with self.assertRaises(ActionCheckError) as rejected:
                parse_decision(dict(action="camera", target=reference), {}, map_actions=True,
                               feudal=True, survey_sites=sites)
            self.assertEqual(rejected.exception.reason_code, "invalid_target")
        with self.assertRaises(ActionCheckError) as blocked:
            parse_decision(dict(action="gather", target="G78", actors=[5], resource="gold"),
                           {}, map_actions=True, feudal=True, survey_sites=[site])
        self.assertEqual(blocked.exception.details["camera_action"], site["camera_action"])

    def test_camera_recheck_near_map_edge_keeps_the_resource_location(self):
        observed = replace(sample(320), camera=(78.0, 13.0, 0.0), view_scope="full")
        site = dict(site="S1", tile=[84.5, 0.5], camera_reachable=True)
        decision = parse_decision({"action": "camera", "site": "S1"}, {}, map_actions=True,
                                  feudal=True, survey_sites=[site])
        self.assertEqual(decision["point"], [84.5, 1])
        self.assertEqual(decision["site_destination"], {"site": "S1", "tile": [84.5, 0.5]})
        self.assertEqual(map_command(decision, observed, observed, (1294, 729)), 4)

        order = dict(decision, sequence=25, game_s=329, camera_before=observed.camera[:2])
        after = replace(observed, game_s=330, camera=(*decision["point"], 0))
        feedback = camera_result(after, [order])
        self.assertEqual(feedback["state"], "moved")
        self.assertEqual(feedback["site_destination"], decision["site_destination"])

    def test_empty_mine_recheck_provides_a_valid_optional_scout_move(self):
        scout = entity(51, "scout", position=(97, 52, 0))
        snapshot = replace(sample(41, scout), camera=(60, 52, 0), view_scope="full")
        view = SimpleNamespace(snapshot=snapshot, last_camera={"sequence": 4}, capture_size=(1280, 728),
                               look_options=camera_steps(snapshot, (1280, 728)))
        order = dict(action="camera", site="gold-77", point=[60.5, 52.5], game_s=35, sequence=4)
        site = dict(site="gold-77", tile=[60.5, 52.5], state="centered_without_confirmed_site",
                    current_target_count=0)
        report = {"gold": {"sites": [site]}, "stone": {"sites": []}}
        review = mining_survey_feedback(view, report, [order])
        self.assertEqual(review["state"], "no_current_target")
        self.assertTrue(review["currently_centered"])
        self.assertEqual(review["scout_action"]["action"], "move")
        decision = parse_unit_order(review["scout_action"], snapshot)
        self.assertEqual(map_command(decision, snapshot, snapshot, view.capture_size), SCOUT_MOVE)
        self.assertFalse(review["scout_waypoint"])
        prompt = feudal_prompt(snapshot, [], {}, [], None, mining_survey=review)
        self.assertIn("没有可派工的金矿编号", prompt)
        self.assertIn('"scout_action"', prompt)
        site["current_target_count"] = 1
        self.assertIsNone(mining_survey_feedback(view, report, [order]))
        site["current_target_count"] = 0
        site.update(state="reviewed_no_current_target", last_checked_game_s=40)
        view.last_camera = {"sequence": 5}
        review = mining_survey_feedback(view, report, [order])
        self.assertFalse(review["currently_centered"])
        self.assertEqual(review["checked_game_s"], 40)

    def test_an_ordinary_action_can_carry_the_models_own_search_plan(self):
        recent = []
        reason = "先砍散树，等确认成片林区后再决定是否建伐木场"
        remember_decision_reason(recent, dict(action="gather", reason=reason), 20, 171)
        remember_decision_reason(recent, dict(action="train", reason="补一个村民"), 21, 181)
        prompt = feudal_prompt(sample(198), [], {}, [], None, action_summary=recent_action_summary([], [], recent))
        self.assertIn(reason, prompt)
        self.assertLess(prompt.index(reason), prompt.index("当前对象"))
        self.assertEqual(prompt.count(reason), 1)

    def test_view_reason_survives_without_an_inferred_search_type(self):
        first = replace(sample(1013), camera=(109.153, 164.501, -1), view_scope="full")
        options = camera_steps(first, (1304, 728))
        reason = "寻找食物来源，当前视野内没有可采集的野味或浆果"
        answer = {"action": "camera", "direction": "right", "reason": reason}
        decision = parse_decision(answer, {}, map_actions=True, feudal=True, camera_steps=options)
        command = dict(retain_view_reason(decision, answer), sequence=47, game_s=1023)
        after = replace(first, game_s=1024, camera=(115, 170, -1))
        search = resource_search_context(after, [{"kind": "wood", "nearby_trees": 14}], {}, [], commands=[command])
        self.assertEqual(search["last_view_intent"], dict(reason=reason, action="camera", sequence=47, game_s=1023))
        self.assertEqual(search["current"]["resource_choices"], {"wood": 1})
        self.assertNotIn("intent", search)
        self.assertIn(reason, feudal_prompt(after, [], {}, [], None, resource_search=search))
        expired = resource_search_context(replace(after, game_s=1324), [], {}, [], commands=[command])
        self.assertNotIn("last_view_intent", expired)

    def test_model_can_continue_change_or_end_resource_search_across_frames(self):
        first = replace(sample(25), camera=(99, 175, 0), view_scope="full")
        command = dict(action="camera", direction="up", pending_items=[dict(
            status="active", purpose="寻找食物", next_step="回看新镜头", search_for="berries", action_step=1)])
        items, _ = update_pending_items(command, {}, (), 1, game_s=first.game_s)
        ident, = items
        options = camera_steps(first, (1304, 728))
        decision = parse_decision(command, {}, map_actions=True, feudal=True, camera_steps=options)
        next_view = replace(first, game_s=35, camera=(*decision["point"], 0))
        empty = resource_search_context(next_view, [{"kind": "hunt"}], {}, [])
        waiting = pending_item_view(items[ident], (), resource_search=empty)
        self.assertEqual(waiting["search_for"], "berries")
        self.assertEqual(waiting["search_review"]["view_candidates"], 0)
        self.assertEqual(update_pending_items({"action": "train"}, items, (), 2)[0], items)
        # A free-floating hint does not change the cross-turn item.
        self.assertEqual(update_pending_items({"search_for": "wood"}, items, (), 2)[0], items)
        invalid = dict(pending_items=[dict(id=ident, status="active", search_for=["berries"])])
        self.assertEqual(update_pending_items(invalid, items, (), 2)[0], items)
        berry_view = replace(first, game_s=45)
        found = resource_search_context(berry_view, [{"kind": "berries"}], {}, [empty["current"]])
        self.assertEqual(pending_item_view(items[ident], (), resource_search=found)["search_review"]["view_candidates"], 1)
        broader = dict(pending_items=[dict(id=ident, status="active", search_for="food", reason="回看所有食物")])
        items, _ = update_pending_items(broader, items, (), 3)
        overview = pending_item_view(items[ident], (), resource_search=found)
        self.assertEqual(overview["search_review"]["recent_centers_with_candidates"], [empty["current"]["center"]])
        prompt = feudal_prompt(berry_view, [], {}, [], None, resource_search=found, pending_items=[overview])
        self.assertIn('"search_for": "food"', prompt)
        closed = dict(pending_items=[dict(id=ident, status="closed", reason="有可用食物")])
        items, _ = update_pending_items(closed, items, (), 4)
        self.assertFalse(items)
        self.assertNotIn("intent", found)

    def test_resource_search_preserves_other_views_and_marks_recent_return_directions(self):
        size = (1304, 728)
        start = replace(sample(25), camera=(99, 175, 0), view_scope="full")
        start_options = camera_steps(start, size)
        seen = resource_search_context(start, [{"kind": "wood", "nearby_trees": 1}], start_options, [])
        looked_up = replace(start, game_s=43, camera=(*start_options["up"], 0))
        options = camera_steps(looked_up, size)
        stale = dict(seen["current"], center=options["left"], game_s=-400)
        search = resource_search_context(looked_up, [], options, [stale, seen["current"]])
        self.assertEqual(search["current"]["resource_choices"], {})
        self.assertEqual(search["current"]["largest_wood_group"], 0)
        self.assertEqual(search["other_recent_views"], [seen["current"]])
        self.assertEqual(search["directions_recently_centered"], ["down"])
        self.assertEqual(search["other_recent_views"][0]["largest_wood_group"], 1)

        returned = replace(start, game_s=50, camera=(99.1, 174.8, 0))
        scan = resource_search_context(returned, [{"kind": "berries", "id": 38}], start_options,
                                       [seen["current"], search["current"]])
        self.assertEqual(scan["current"]["resource_choices"], {"berries": 1})
        self.assertEqual(scan["other_recent_views"], [search["current"]])
        self.assertEqual(scan["directions_recently_centered"], ["up"])
        prompt = feudal_prompt(returned, [], {}, [], None, look_options=start_options, resource_search=scan)
        self.assertIn('"directions_recently_centered": ["up"]', prompt)
        self.assertNotIn('"id": 38', prompt)

    def test_directed_camera_can_find_a_new_target_without_an_initial_resource_id(self):
        size = (1304, 728)
        worker = entity(21, position=(99, 175, 0))
        before = replace(sample(20, worker), camera=(99, 175, 0), view_scope="full")
        options = camera_steps(before, size)
        pixels = {name: view_point((*point, 0), before.camera, before.zoom, size) for name, point in options.items()}
        self.assertLess(pixels["left"][0], size[0] // 2)
        self.assertGreater(pixels["right"][0], size[0] // 2)
        self.assertLess(pixels["up"][1], size[1] // 2)
        self.assertGreater(pixels["down"][1], size[1] // 2)
        decision = parse_decision({"action": "camera", "direction": "left"}, {}, map_actions=True,
                                  feudal=True, camera_steps=options)
        self.assertEqual(map_command(decision, before, before, size), 4)
        with self.assertRaisesRegex(ValueError, "视野已变化"):
            map_command(decision, before, replace(before, camera=(100, 175, 0)), size)
        order = dict(decision, sequence=1, game_s=20, camera_before=[99, 175])
        self.assertIsNone(camera_result(before, [order]))
        self.assertEqual(camera_result(replace(before, game_s=21), [order])["state"], "unchanged")
        berry = entity(38, "berries", food=125, position=(*decision["point"], 0))
        after = replace(before, game_s=21, camera=berry["position"], entities={21: worker, 38: berry})
        self.assertIsNone(camera_result(replace(after, view_scope="compact"), [order]))
        feedback = camera_result(after, [order])
        self.assertEqual((feedback["state"], feedback["direction"]), ("moved", "left"))
        _, targets, descriptions = build_observation(after, Image.new("RGB", size), {21}, map_actions=True)
        prompt = feudal_prompt(after, [order], {}, descriptions, None, look_options=camera_steps(after, size),
                               last_camera=feedback)
        self.assertIn('"camera_steps": {"left":', prompt)
        self.assertIn('"state": "moved"', prompt)
        self.assertIn('"berries": 1', prompt)
        gather = parse_decision({"action": "gather", "actors": [21], "target": 38}, targets,
                                map_actions=True, feudal=True)
        self.assertEqual(gather["resource"], "berries")

    def test_direction_must_be_offered_by_this_view_and_cannot_be_mixed_with_a_target(self):
        for answer, error in (({"direction": "up"}, "本轮 camera_steps"),
                              ({"direction": ["left"]}, "本轮 camera_steps"),
                              ({"direction": "left", "target": 77}, "其中一种")):
            with self.subTest(answer=answer), self.assertRaisesRegex(ValueError, error):
                parse_decision(dict(action="camera", **answer), {}, map_actions=True, camera_steps={"left": [4, 4]})

    def test_plugin_scout_sighting_remains_a_camera_site_after_an_inconclusive_view(self):
        head = ROW.pack(MAGIC, 42, 18, 1, 2, 1000, 4, 1, 200, 200, 99000, 175000, -1000, 3, END)
        berry = ROW.pack(MAGIC, 42, 18, 21, 77, 59, 0, -1, 0, 125, 89500, 164500, 0, 0, END)
        tail = ROW.pack(MAGIC, 42, 18, 8, 2, 0, 1, *([0] * 7), END)
        sighting = decode(head + berry + tail, 42)
        self.assertNotIn(77, sighting.entities)
        self.assertEqual(sighting.scout_berries[77]["food"], 125)
        current = replace(sighting, game_s=21, view_scope="full", scout_berries={})
        food = food_context(current, [sighting, current], [], current.entities)
        sites = food["scout_berry_sites"]
        self.assertEqual(sites, [dict(site="S1", tile=(89.5, 164.5), last_seen_game_s=18, bushes_seen=1,
                                      source_ids=[77], camera_reachable=True, state="unreviewed")])
        self.assertEqual(food["actionable_wild_food"]["berries"]["targets"], 0)
        swapped = parse_decision({"action": "camera", "site": "S1"}, {}, map_actions=True,
                                 feudal=True, survey_sites=sites)
        self.assertEqual(parse_decision({"action": "camera", "target": "S1"}, {}, map_actions=True,
                                        feudal=True, survey_sites=sites), swapped)
        self.assertEqual(map_command(swapped, current, current, (1628, 909)), 4)
        with self.assertRaisesRegex(ValueError, "离当前镜头太远"):
            map_command(swapped, current, replace(current, camera=(120, 175, 0)), (1628, 909))
        with self.assertRaisesRegex(ValueError, "本轮给出的侦察点"):
            parse_decision({"action": "camera", "site": "S9"}, {}, map_actions=True,
                           feudal=True, survey_sites=sites)
        reviewed = replace(current, game_s=26, camera=(89.5, 164.5, 0))
        after_review = food_context(reviewed, [sighting, current, reviewed], [], {})["scout_berry_sites"]
        self.assertEqual(after_review[0]["state"], "reviewed_no_current_target")
        self.assertEqual(after_review[0]["last_checked_game_s"], 26)
        far = replace(reviewed, game_s=27, camera=(120, 175, 0))
        steps = {"left": [113, 168], "right": [127, 182]}
        distant = food_context(far, [sighting, current, reviewed], [], {}, camera_steps=steps)["scout_berry_sites"]
        self.assertFalse(distant[0]["camera_reachable"])
        approach = parse_decision({"action": "camera", "site": "S1"}, {}, map_actions=True,
                                  feudal=True, survey_sites=distant, camera_steps=steps)
        self.assertEqual(approach["point"], steps["left"])
        self.assertEqual(approach["site_destination"]["tile"], [89.5, 164.5])

    def test_auto_scout_exposes_active_order_without_a_manual_destination(self):
        scout = entity(51, "scout", position=(7, 5, 0))
        before = sample(5, scout)
        for target in (51, "51", "E51"):
            decision = parse_decision({"action": "auto_scout", "target": target}, before.entities,
                                      map_actions=True, feudal=True)
            self.assertEqual(decision, {"action": "auto_scout", "target": 51, "actors": []})
        after = sample(6, dict(scout, action=601, order=801))
        self.assertEqual(scout_feedback(after, [])["state"], "auto_scouting")
        _, _, descriptions = build_observation(after, Image.new("RGB", (1628, 909)), set(), map_actions=True)
        self.assertTrue(descriptions[0]["auto_scouting"])

    def test_auto_scout_clicks_only_a_confirmed_button_and_verifies_native_order(self):
        scout = entity(51, "scout", position=(7, 5, 0))
        before, after = sample(5, scout), sample(6, dict(scout, order=801))
        image = Image.new("RGB", (1628, 909))
        sent = []
        panel_visible = True

        def guarded(**kwargs):
            self.assertEqual(kwargs["action"], "left_click")
            if len(sent) == 2:
                self.assertTrue(verified)
            point = kwargs["resolve_point"](None, image)
            sent.append(point)
            return SimpleNamespace(status="sent", code="sent"), object()

        def wait(predicate, timeout):
            nonlocal verified
            self.assertFalse(predicate(before))
            self.assertTrue(predicate(after))
            verified = True
            return after

        verified = False
        arguments = dict(clock=SimpleNamespace(monotonic=lambda: 0), deadline=5, recapture=None, clicker=None)
        collector = SimpleNamespace(samples=lambda: [before], wait=wait)
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.guarded_input", side_effect=guarded), patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.time.sleep"):
            rejected = enable_auto_scout(collector, 51, object(), **arguments)
            self.assertEqual((rejected["reason"], len(sent)), ("auto_scout_button_unconfirmed", 1))
            sent.clear()
            with patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.auto_scout_button_point", return_value=(194, 830)), \
                    patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.scout_panel_visible", side_effect=lambda _: panel_visible):
                result = enable_auto_scout(collector, 51, object(), **arguments)
                self.assertEqual(len(sent), 3)
                self.assertEqual(sent[1], (194, 830))
                x, y = sent[2]
                self.assertTrue(0.2 * image.width < x < 0.8 * image.width and y < 0.7 * image.height)
                self.assertEqual(result["selection_clear"]["status"], "sent")
                panel_visible = False
                sent.clear()
                panel_changed = enable_auto_scout(collector, 51, object(), **arguments)
                self.assertEqual(panel_changed["status"], "confirmed")
                self.assertEqual(panel_changed["selection_clear"],
                                 {"status": "not_sent", "reason": "scout_panel_unconfirmed"})
                self.assertEqual(sent[1:], [(194, 830)])
                sent.clear()
                verified = False
                with patch.object(collector, "wait", side_effect=TimeoutError):
                    unconfirmed = enable_auto_scout(collector, 51, object(), **arguments)
                self.assertEqual(unconfirmed["status"], "sent_unconfirmed")
                self.assertEqual(sent[1:], [(194, 830)])
            self.assertEqual((result["status"], result["order_code"]), ("confirmed", 801))

    def test_auto_scout_checks_scaled_panels_and_requires_the_correct_button(self):
        layouts = (
            # Hashes collected from the live 1080p command panel.
            ((1920, 1080), 17, (230, 986), {(43, 939): 0x1E4D461627570E8E, (137, 939): 0x2D6331312931B594,
                                           (183, 939): 0xBBD16933931AA341, (230, 986): 0x4CCC8D4D4D8CCC4C}),
            # Reference icon hashes at the expected slots for the measured windowed geometry.
            ((1609, 906), 14, (193, 827), {(36, 787): 0x1F4D4E1727570A8E, (115, 787): 0x2D6331312931B5B4,
                                          (153, 787): 0xBBD16933931AA301, (193, 827): 0xCC8C8D4D4D0CCCCC}),
        )
        for size, expected_radius, button, hashes in layouts:
            with self.subTest(size=size):
                image = Image.new("RGB", size)

                def hash_at_scaled_point(_, point, radius=14):
                    return hashes.get(point, 0) if radius == expected_radius else 0

                with patch("aoe2_pilot.adapters.aoe2.xs.actions.scout_panel._command_icon_hash",
                           side_effect=hash_at_scaled_point):
                    self.assertEqual(auto_scout_button_point(image), button)
                    hashes[button] = 0
                    self.assertIsNone(auto_scout_button_point(image))
                    self.assertTrue(scout_panel_visible(image))
                self.assertIsNone(auto_scout_button_point(image))
                self.assertFalse(scout_panel_visible(image))

    def test_1080p_auto_scout_uses_the_calibrated_map_scale_for_selection(self):
        scout = entity(51, "scout", position=(48, 39, 0))
        before = replace(sample(5, scout), camera=(48, 44, -1))
        after = replace(before, game_s=6, entities={51: dict(scout, action=701, order=801)})
        image = Image.new("RGB", (1920, 1080))
        clicked = []

        def guarded(**kwargs):
            clicked.append(kwargs["resolve_point"](None, image))
            return SimpleNamespace(status="sent", code="sent"), object()

        def wait(predicate, *, timeout):
            self.assertFalse(predicate(before))
            self.assertTrue(predicate(after))
            return after

        collector = SimpleNamespace(samples=lambda: [before], wait=wait)
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.guarded_input", side_effect=guarded), \
                patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.time.sleep"), \
                patch("aoe2_pilot.adapters.aoe2.xs.actions.auto_scout.auto_scout_button_point", return_value=(230, 986)):
            result = enable_auto_scout(collector, 51, object(), clock=SimpleNamespace(monotonic=lambda: 0),
                                       deadline=5, recapture=None, clicker=None)
        self.assertEqual(clicked[:2], [(720, 403), (230, 986)])
        self.assertEqual(result["status"], "confirmed")

    def test_native_scout_row_and_map_command(self):
        head = ROW.pack(MAGIC, 42, 2, 1, 6, 1000, 7, 15, 150, 0, 5000, 5000, 0, 6, END)
        row = ROW.pack(MAGIC, 42, 2, 20, 51, 448, -1, -1, 0, 0, 4000, 4000, 0, -1, END)
        tail = ROW.pack(MAGIC, 42, 2, 8, 2, 0, 1, *([0] * 7), END)
        snapshot = decode(head + row + tail, 42)
        answer = {"action": "scout", "target": 51, "point": [7, 5.5]}
        decision = parse_decision(answer, snapshot.entities, map_actions=True)
        for target in ("51", "E51"):
            self.assertEqual(parse_decision(dict(answer, target=target), snapshot.entities, map_actions=True), decision)
        self.assertEqual(map_command(decision, snapshot, snapshot, (1280, 720)), SCOUT_MOVE)
        self.assertEqual(
            PACKET.unpack(encode(42, 1, SCOUT_MOVE, 51, (), decision["point"])),
            (MAGIC, 42, 1, SCOUT_MOVE, 51, 0, -1, 7000, 5500, -1, -1, -1, END),
        )
        with self.assertRaisesRegex(ValueError, "斥候已不可用"):
            map_command(decision, snapshot, sample(4), (1280, 720))
        with self.assertRaisesRegex(ValueError, "落点超出"):
            map_command(dict(decision, point=[200, 200]), snapshot, snapshot, (1280, 720))
        with self.assertRaisesRegex(ValueError, "己方斥候"):
            parse_decision(answer, {51: entity(51)}, map_actions=True)

    def test_scout_cannot_be_used_as_a_camera_anchor(self):
        scout = entity(51, "scout", position=(60, 65, 0))
        snapshot = sample(2, scout)
        for field, value in (("target", 51), ("target", "E51"), ("site", "E51")):
            with self.subTest(field=field, value=value), self.assertRaises(ActionCheckError) as blocked:
                parse_decision({"action": "camera", field: value}, snapshot.entities, map_actions=True, feudal=True)
            self.assertEqual(blocked.exception.reason_code, "scout_camera_disabled")
        replayed = dict(action="camera", target=51, point=[60, 65], actors=[])
        with self.assertRaises(ActionCheckError) as blocked:
            map_command(replayed, snapshot, snapshot, (1280, 720))
        self.assertEqual(blocked.exception.reason_code, "scout_camera_disabled")

    def test_can_return_to_own_town_center_from_distant_scout_view(self):
        center = entity(10, "town_center", position=(97, 174, 0))
        tree = entity(11, "wood", position=(98, 173, 0), wood=100)
        snapshot = replace(sample(20, center, tree), camera=(74, 108, 0))
        decision = parse_decision({"action": "camera", "target": 10}, snapshot.entities, map_actions=True, feudal=True)
        for feudal in (False, True):
            self.assertEqual(parse_decision({"action": "camera", "target": "T10"}, snapshot.entities,
                                            map_actions=True, feudal=feudal), decision)
        self.assertEqual(map_command(decision, snapshot, snapshot, (1304, 728)), 4)
        with self.assertRaisesRegex(ValueError, "目标离当前镜头"):
            map_command(decision, snapshot, replace(snapshot, entities={11: tree}), (1304, 728))
        other = parse_decision({"action": "camera", "target": 11}, snapshot.entities, map_actions=True, feudal=True)
        with self.assertRaisesRegex(ValueError, "目标离当前镜头"):
            map_command(other, snapshot, snapshot, (1304, 728))

    def test_reviewing_fogged_sighting_exposes_no_target_and_then_visible_target(self):
        sight = entity(77, "berries", food=125, position=(89.5, 164.5, 0))
        scout = entity(51, "scout", position=(93, 166, 0))
        before = replace(sample(18, scout), scout_berries={77: sight})
        looked = replace(sample(26, scout), camera=(89, 164, 0), view_scope="full")
        order = dict(action="camera", site="S1", point=[89.5, 164.5], game_s=25)
        missing = food_context(looked, [before], [order], set())
        self.assertEqual(missing["scout_berry_review"]["state"], "no_current_target")
        self.assertEqual(missing["scout_berry_review"]["site"], "S1")
        self.assertEqual(missing["scout_berry_review"]["target_ids"], [])
        prompt = feudal_prompt(looked, [order], {}, [], None, food_transition=missing)
        self.assertIn("没有可派工的浆果 ID", prompt)
        self.assertIn("再次选择同一位置不会扩大视野", prompt)
        offsite = replace(looked, game_s=28, camera=(95, 176, 0))
        observations = [before, looked]
        for view in (looked, offsite):
            evidence = food_context(view, observations, [order], set())
            reported = resource_report(view, observations, {}, (), evidence, (), {}, {})
            self.assertNotIn("camera_action", reported["food"]["sites"][0])
            self.assertEqual(reported["food"]["sites"][0]["state"], "reviewed_no_current_target")
        return_order = dict(action="camera", target=10, point=[95, 176], game_s=27)
        evidence = food_context(offsite, observations, [order, return_order], set())
        self.assertEqual(evidence["scout_berry_review"], dict(
            site="S1", tile=[89.5, 164.5], viewed_game_s=26, currently_centered=False,
            target_ids=[], state="no_current_target"))
        prompt = feudal_prompt(offsite, [order, return_order], {}, [], None, food_transition=evidence)
        self.assertIn("上次回查浆果点 S1", prompt)
        sighted_again = replace(offsite, scout_berries={77: sight})
        evidence = food_context(sighted_again, observations, [order], set())
        reported = resource_report(sighted_again, observations, {}, (), evidence, (), {}, {})
        self.assertEqual(reported["food"]["sites"][0]["camera_action"], dict(action="camera", site="S1"))
        with self.assertRaisesRegex(ValueError, "旧侦察记录"):
            parse_decision({"action": "gather", "target": 77, "actors": [21]}, looked.entities,
                           map_actions=True, feudal=True)

        far_berry = dict(sight, id=78, position=(98, 164, 0))
        revealed = replace(looked, game_s=27, entities={51: scout, 77: sight, 78: far_berry})
        visible = food_context(revealed, [before, looked], [order], {77, 78})
        self.assertEqual(visible["scout_berry_review"]["state"], "targets_visible")
        self.assertEqual(visible["scout_berry_review"]["target_ids"], [77])
        self.assertIsNone(food_context(offsite, [*observations, revealed], [order, return_order],
                                       set())["scout_berry_review"])
        compact = replace(revealed, view_scope="compact")
        self.assertIsNone(food_context(compact, [before, looked], [order], set())["scout_berry_review"])

    def test_same_berries_keep_one_site_through_camera_arrival_and_new_visibility(self):
        first = entity(77, "berries", food=125, position=(88.5, 164.5, 0))
        other = entity(78, "berries", food=125, position=(89.5, 164.5, 0))
        scout = entity(51, "scout", position=(93, 166, 0))
        worker = entity(11, position=(94, 165, 0))
        size = (1616, 909)
        before = replace(sample(18, first, other, scout, worker), scout_berries={78: other, 77: first})
        away = replace(sample(21, scout, worker), camera=(113, 175, 0), view_scope="full")
        waypoint = {"left": [103, 167]}
        food = food_context(away, [before], (), set(), camera_steps=waypoint)
        report = resource_report(away, [before], set(), (), food, (), {}, waypoint)
        site, = report["food"]["sites"]
        self.assertEqual((site["site"], site["aliases"]), ("berries-77", ["S1", "berries-78"]))
        for name in ("S1", "berries-77", "berries-78"):
            camera = parse_decision(dict(action="camera", site=name), away.entities, map_actions=True, feudal=True,
                                    survey_sites=[site], camera_steps=waypoint)
            self.assertEqual(camera["site_destination"]["site"], "berries-77")
        pending = update_pending_item({"pending_item": dict(status="active", purpose="找果丛",
                                                           next_step="到浆果区核对", site="S1")}, None, [site])
        self.assertEqual(pending["site_tile"], [89.5, 164.5])
        observed_site = pending_item_view(pending, [site])["site_observation"]
        self.assertEqual(observed_site["matched_site"], "berries-77")
        self.assertEqual(observed_site["last_seen_remaining"], 250)
        self.assertIsNone(observed_site["current_remaining"])
        stale = pending_item_view(dict(pending, site_tile=[150, 150]), [site])
        self.assertEqual(stale["site_observation"]["state"], "reference_not_in_current_report")

        order = dict(camera, sequence=1, game_s=22, camera_before=away.camera[:2])
        partway = replace(away, game_s=23, camera=(*waypoint["left"], 0))
        self.assertIsNone(food_context(partway, [before, away], [order], set())["scout_berry_review"])
        arrived = replace(partway, game_s=26, camera=(89, 164, 0))
        for current in (arrived, replace(arrived, game_s=28, entities={**arrived.entities, 77: first, 78: other})):
            view = observe_turn(current, Image.new("RGB", size), [before, away], (), [order],
                                feudal_trial=True, map_actions=True)
            context = describe_feudal_turn(view, [before, away], [order], (), {}, None, post_feudal=False)
            review = context.food["scout_berry_review"]
            self.assertEqual(review["site"], "berries-77")
            site, = context.allocation["resource_report"]["food"]["sites"]
            self.assertIn("S1", site["aliases"])
            if current is arrived:
                self.assertEqual(review["target_ids"], [])
                self.assertNotIn("build_anchor", site)
                self.assertIsNone(site.get("current_remaining"))
                self.assertEqual(site["scout_action"], review["scout_action"])
                linked = pending_item_view(pending, [site])["site_observation"]
                self.assertEqual(linked["scout_action"], review["scout_action"])
                search_item = dict(status="active", purpose="补食物", next_step="找可采食物", search_for="food")
                search = resource_search_context(current, view.descriptions, view.look_options, (), commands=[order])
                following = pending_item_view(search_item, [site], resource_search=search)["search_review"]
                self.assertEqual(following["site_recheck"]["scout_action"], review["scout_action"])
                action = parse_unit_order(review["scout_action"], current)
                self.assertEqual(map_command(action, current, current, size), SCOUT_MOVE)
            else:
                self.assertEqual(review["target_ids"], [77, 78])
                self.assertNotIn("scout_action", site)
                build = dict(action="build", building="mill", actors=[11], site="S1", point=[92, 165])
                decision = resolve_build_site(build, view.targets, current, size, {},
                                              resource_report=context.allocation["resource_report"])
                self.assertEqual(decision["site_grounding"]["site"], "berries-77")

    def test_feedback_waits_for_real_positions_and_counts_only_available_food_targets(self):
        scout = entity(51, "scout", position=(4, 4, 0))
        order = dict(action="scout", target=51, start=[4, 4], point=[7, 5.5], game_s=5)
        before = sample(5, scout, entity(31, "berries", food=0), food=25)
        _, targets, descriptions = build_observation(before, Image.new("RGB", (1280, 720)), {}, map_actions=True)
        self.assertNotIn(31, targets)
        prompt = feudal_prompt(before, [order], {}, descriptions, None)
        self.assertIn('"visible_wild_food_choices": 0', prompt)
        self.assertIn('"town_center_production"', prompt)
        self.assertIn('"villager_food_cost": 50', prompt)
        self.assertEqual(scout_feedback(before, [order])["state"], "waiting_for_movement")
        self.assertEqual(scout_feedback(sample(14, scout), [order])["state"], "progress_unconfirmed")
        moving = dict(scout, position=(5.5, 4, 0))
        self.assertEqual(scout_feedback(sample(9, moving), [order])["state"], "moved_toward_point")
        self.assertEqual(scout_feedback(sample(12, dict(scout, position=(7, 5.5, 0))), [order])["state"], "arrived")
