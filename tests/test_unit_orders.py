from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import time

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_action_snapshot, validate_action
from aoe2_pilot.adapters.aoe2.xs.actions.unit_orders import military_observation, parse_unit_order
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import (
    ARMY_MOVE, END, HERD_MOVE, MAGIC, MILITARY_TRAIN, PACKET, ROW, SCOUT_MOVE, decode, encode, encode_command,
)
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import observed_effect
from aoe2_pilot.adapters.aoe2.xs.trials.army_goal import army_progress, evaluate_army
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import opening_instructions
from aoe2_pilot.adapters.aoe2.xs.trials.records import uses_castle_recruitment
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import action_options, matched_tasks
from xs_fixtures import entity, sample


class UnitOrderTests(TestCase):
    def test_packet_and_telemetry_keep_owned_livestock_separate_from_gather_targets(self):
        node = PACKET.unpack(encode(42, 7, HERD_MOVE, -1, [20, 21, 22, 23], [5.5, 6]))
        self.assertEqual(node[3:12], (HERD_MOVE, -1, 4, 20, 21, 22, 23, 5500, 6000))
        node = PACKET.unpack(encode(42, 8, MILITARY_TRAIN, 51, unit_id=4))
        self.assertEqual(node[3:7], (MILITARY_TRAIN, 51, 0, 4))
        with self.assertRaises(ValueError):
            encode(42, 7, ARMY_MOVE, -1, [20, 21, 22, 23, 24], [5.5, 6])
        with self.assertRaises(ValueError):
            encode(42, 7, ARMY_MOVE, 51, [20], [5.5, 6])

        def row(*args):
            return ROW.pack(MAGIC, 42, 10, *args, END)

        snapshot = decode(b"".join((
            row(1, 6, 1000, 7, 8, 150, 0, 5000, 5000, 0, 6),
            row(32, 20, 594, -1, -1, 0, 100, 50000, 45000, 0, 0),
            row(33, 70, 4, -1, -1, 0, 0, 5000, 5000, 0, 0),
            row(34, 4, 87, 1, 0, 25000, 0, 0, 45000, 0, 0),
            row(8, 4, *([0] * 9)),
        )), 42)
        self.assertNotIn(20, snapshot.entities)
        self.assertEqual(snapshot.owned_livestock[20]["position"], (50, 45, 0))
        self.assertEqual(snapshot.military[70]["unit"], "archer")
        self.assertEqual(snapshot.military_options["archer"], {
            "available": True, "cost": {"food": 0, "wood": 25, "gold": 45, "stone": 0},
        })

    def test_herd_rechecks_ownership_and_reports_observed_arrival(self):
        herd = {20: {"id": 20, "position": (50, 45, 0), "food": 100},
                21: {"id": 21, "position": (50, 44, 0), "food": 100}}
        neutral = entity(22, "livestock", food=100)
        observed = replace(sample(10, neutral), owned_livestock=herd)
        current = replace(observed, game_s=11)
        view = SimpleNamespace(snapshot=observed, capture_size=(800, 600))
        collector = Mock()
        collector.samples.return_value = [current]
        request = dict(action="bring_livestock", actors=[20, 21], point=[5, 5])
        with self.assertRaises(ActionCheckError):
            parse_unit_order(dict(request, actors=[20, 22]), observed)
        decision = parse_unit_order(request, observed)
        verb, _ = validate_action(decision, view, collector, time.monotonic() + 1)
        self.assertEqual(verb, HERD_MOVE)
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=current), None, decision)["arrived_ids"], [])
        later = replace(current, owned_livestock={20: dict(herd[20], position=(5, 6, 0))})
        effect = observed_effect(SimpleNamespace(snapshot=later), None, decision)
        self.assertEqual((effect["arrived_ids"], effect["moved_ids"], effect["unavailable_ids"]), ([20], [20], [21]))
        collector.samples.return_value = [later]
        with self.assertRaisesRegex(ActionCheckError, "不再可用"):
            validate_action(decision, view, collector, time.monotonic() + 1)

    def test_herd_destination_grounds_an_offscreen_dropoff_and_keeps_arrival_evidence(self):
        center = entity(42, "town_center", position=(40, 40, 0))
        tree = entity(43, "wood", wood=100, position=(42.5, 39.5, 0))
        herd = {20: dict(id=20, position=(60, 39.5, 0), food=100),
                21: dict(id=21, position=(62, 39.5, 0), food=100)}
        observed = replace(sample(10, center, tree), owned_livestock=herd)
        current = replace(observed, game_s=11, view_scope="compact", entities={42: center})
        view = SimpleNamespace(snapshot=observed, capture_size=(800, 600))
        collector = Mock()
        collector.samples.return_value = [current]
        decision = parse_unit_order(dict(action="move", actors=[20, 21], target="T42"), observed)
        verb, _ = validate_action(decision, view, collector, time.monotonic() + 1)
        self.assertEqual(decision["point"], [42.5, 38.5])
        self.assertEqual(PACKET.unpack(encode_command(42, 7, verb, decision))[3:12],
                         (HERD_MOVE, 42, 2, 20, 21, -1, -1, 42500, 38500))
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=current), None, decision)["state"],
                         "arrival_unconfirmed")
        returned = replace(current, game_s=45, owned_livestock={
            20: dict(herd[20], position=(42.5, 38.5, 0)),
            21: dict(herd[21], position=(43, 40, 0)),
        })
        self.assertEqual(observed_effect(SimpleNamespace(snapshot=returned), None, decision)["arrived_ids"],
                         [20, 21])

    def test_herd_destination_must_name_a_finished_dropoff_that_is_still_available(self):
        center = entity(42, "town_center")
        mill = dict(entity(43, "mill", position=(10, 10, 0)), build_points=35, required_points=35)
        foundation = dict(mill, id=44, build_points=10)
        herd = {20: dict(id=20, position=(20, 20, 0), food=100)}
        observed = replace(sample(10, center, mill, foundation), owned_livestock=herd)
        request = dict(action="bring_livestock", actors=[20], target="M43")
        with self.assertRaises(ActionCheckError) as blocked:
            parse_unit_order(dict(request, target="M44"), observed)
        self.assertEqual(blocked.exception.reason_code, "livestock_dropoff_unavailable")
        with self.assertRaises(ActionCheckError) as ambiguous:
            parse_unit_order(dict(request, point=[6, 6]), observed)
        self.assertEqual(ambiguous.exception.reason_code, "ambiguous_livestock_destination")
        decision = parse_unit_order(request, observed)
        current = replace(observed, game_s=11, entities={42: center, 44: foundation})
        collector = Mock()
        collector.samples.return_value = [current]
        view = SimpleNamespace(snapshot=observed, capture_size=(800, 600))
        with self.assertRaises(ActionCheckError) as stale:
            validate_action(decision, view, collector, time.monotonic() + 1)
        self.assertEqual(stale.exception.reason_code, "livestock_dropoff_unavailable")

    def test_herd_on_the_way_skips_the_same_dropoff_and_can_change_destination(self):
        center = entity(42, "town_center", position=(40, 40, 0))
        mill = dict(entity(43, "mill", position=(52, 40, 0)), build_points=35, required_points=35)
        herd = {20: dict(position=(60, 40, 0)), 21: dict(position=(62, 40, 0))}
        initial = replace(sample(11, center, mill), owned_livestock=herd)
        request = dict(action="move", actors=[20, 21], target="T42")

        def preflight(snapshot, proposal, history, commands):
            view = SimpleNamespace(snapshot=snapshot, capture_size=(1616, 909))
            order = parse_unit_order(proposal, snapshot)
            self.assertEqual(check_action_snapshot(order, view, snapshot, samples=history, commands=commands), HERD_MOVE)
            return dict(order, game_s=snapshot.game_s)

        sent = preflight(initial, request, (), ())
        recent = replace(initial, game_s=19)
        moving = replace(recent, game_s=20, owned_livestock={
            actor: dict(position=(unit["position"][0] - 0.3, 40, 0)) for actor, unit in herd.items()})
        with self.assertRaisesRegex(ActionCheckError, "正在赶路") as duplicate:
            preflight(moving, dict(request, actors=[21, 20], target=42), (recent,), (sent,))
        self.assertEqual(duplicate.exception.reason_code, "livestock_already_en_route")
        self.assertEqual(duplicate.exception.details["livestock_route"]["in_transit_ids"], [21, 20])

        rerouted = preflight(moving, dict(request, target="M43"), (recent,), (sent,))
        after_reroute = replace(moving, game_s=21)
        preflight(after_reroute, request, (recent, moving), (sent, rerouted))
        with self.assertRaisesRegex(ActionCheckError, "位置仍待更新"):
            preflight(after_reroute, dict(request, target=43), (recent, moving), (sent, rerouted))

        stationary = replace(moving, game_s=27)
        preflight(stationary, request, (recent, moving), (sent,))
        arrived = replace(moving, game_s=24, owned_livestock={
            actor: dict(position=(*sent["point"], 0)) for actor in herd})
        preflight(stationary, request, (recent, moving, arrived), (sent,))

    def test_common_move_uses_the_existing_scout_army_and_objective_paths(self):
        scout = entity(42, "scout")
        soldier = dict(id=43, unit="militia", position=(4, 5, 0))
        observed = replace(sample(10, scout), military={43: soldier})
        current = replace(observed, game_s=11)
        view = SimpleNamespace(snapshot=observed, capture_size=(800, 600))
        collector = Mock()
        collector.samples.return_value = [current]
        allowed = {("scout", None): ["scouting"], ("bring_livestock", None): ["food"],
                   ("rally_army", None): ["army"]}
        self.assertEqual(action_options(allowed), [
            dict(action="move", subject="scout", tasks=["scouting"]),
            dict(action="move", subject="livestock", tasks=["food"]),
            dict(action="move", subject="military", tasks=["army"]),
        ])
        for actor, action, expected_verb, goal in (
            (42, "scout", SCOUT_MOVE, "scouting"), (43, "rally_army", ARMY_MOVE, "army"),
        ):
            with self.subTest(actor=actor):
                request = dict(action="move", actors=[actor], point=[5, 6])
                decision = parse_unit_order(request, observed)
                self.assertEqual(decision["action"], action)
                self.assertEqual(matched_tasks(allowed, decision), [goal])
                verb, _ = validate_action(decision, view, collector, time.monotonic() + 1)
                self.assertEqual(verb, expected_verb)
        with self.assertRaises(ActionCheckError) as mixed:
            parse_unit_order(dict(action="move", actors=[42, 43], point=[5, 6]), observed)
        self.assertEqual(mixed.exception.reason_code, "invalid_group")

    def test_live_age_availability_and_building_completion_control_orders(self):
        barracks = dict(entity(30, "barracks"), build_points=50, required_points=50)
        base = replace(sample(10, entity(31), barracks, food=150), age=0,
                       military_options={"militia": dict(available=True, cost={"food": 60, "gold": 20})},
                       minerals={"gold": 100}, buildable_castle_buildings={"barracks": True, "stable": False})
        current = replace(base, game_s=11)
        view = SimpleNamespace(snapshot=base, capture_size=(800, 600))
        collector = Mock()
        collector.samples.return_value = [current]
        self.assertEqual(military_observation(base)["training"]["militia"]["targets"], ["A30"])
        request = dict(action="train_military", target="A30", unit="militia")
        self.assertEqual(validate_action(parse_unit_order(request, base), view, collector, time.monotonic() + 1)[0],
                         MILITARY_TRAIN)
        decision = dict(action="build", building="stable", target=101, point=[7.5, 5.5], actors=[31], resource_id=None)
        collector.request_view.return_value = current
        with self.assertRaises(ActionCheckError) as blocked:
            validate_action(decision, view, collector, time.monotonic() + 1)
        self.assertEqual(blocked.exception.reason_code, "building_unavailable")
        unlocked = replace(current, age=1, castle_state=2, wood=200,
                           buildable_castle_buildings={"barracks": True, "stable": True})
        collector.request_view.return_value = unlocked
        collector.samples.return_value = [unlocked]
        self.assertEqual(validate_action(decision, view, collector, time.monotonic() + 1)[0], 3)

    def test_first_army_requires_observed_births_and_current_rally_after_verified_castle(self):
        initial = replace(sample(10), age=1, castle_state=1,
                          military={9: dict(id=9, unit="militia", position=(5, 5, 0))})
        train = [dict(action="train_military", unit="archer", sequence=i, game_s=10 + i) for i in range(1, 4)]
        research = dict(action="research_castle", target=42, sequence=4, game_s=20)
        receipt = dict(sequence=4, verb=10, code=9, target=42, game_s=20, food_before=806, gold_before=202)
        researching = replace(initial, game_s=20, castle_state=2, receipt=receipt)
        born = {i: dict(id=i, unit="archer", position=(12, 12, 0)) for i in (20, 21, 22)}
        castle = replace(researching, game_s=180, age=2, castle_state=3, military={**initial.military, **born})
        move = dict(action="rally_army", actors=[9, 20, 21, 22], point=[5, 5], game_s=181, sequence=5)
        arrival = replace(castle, game_s=188,
                          military={ident: dict(unit, position=(5, 5, 0)) for ident, unit in castle.military.items()})
        orders = [*train, research, move]
        self.assertFalse(evaluate_army([initial, researching, castle], orders, after_castle=False)["verified"])
        proof = evaluate_army([initial, researching, castle, arrival], orders, after_castle=False)
        self.assertTrue(proof["verified"])
        self.assertEqual(proof["rallied_ids"], [20, 21, 22])
        self.assertFalse(evaluate_army([initial, researching, castle, arrival], orders[1:], after_castle=False)["verified"])
        before_castle = [initial, researching, replace(castle, age=1, castle_state=2),
                         replace(arrival, age=1, castle_state=2)]
        pending = dict(action="train_military", unit="militia", sequence=6, game_s=184)
        early = evaluate_army(before_castle, [*orders, pending], after_castle=False)
        progress = army_progress(early, before_castle[-1])
        self.assertFalse(early["verified"])
        self.assertEqual((progress["castle_status"], progress["rally_status"]), ("not_reached", "achieved"))
        self.assertEqual((progress["remaining_to_rally"], progress["accepted_pending_birth_count"]), (0, 1))
        redirect = dict(move, actors=[21], point=[15, 15], sequence=6, game_s=185)
        dispersed = evaluate_army([initial, researching, castle, arrival], [*orders, redirect], after_castle=False)
        self.assertFalse(dispersed["verified"])
        self.assertEqual(army_progress(dispersed, arrival)["other_trained_unit_ids"], [21])
        prompt = opening_instructions(castle_trial=True, army_trial=True)
        self.assertIn("先尽快升到城堡时代", prompt)
        self.assertIn('"action":"move","actors":[家畜数字ID]', prompt)
        self.assertIn('"action":"production","operation":"train","item":"兵种名称"', prompt)
        self.assertIn("要集结时用 move", prompt)

    def test_castle_army_counts_only_post_castle_orders_even_when_earlier_units_spawn_late(self):
        initial = replace(sample(1), age=1, castle_state=1)
        research = dict(action="research_castle", target=42, sequence=1, game_s=10)
        receipt = dict(sequence=1, verb=10, code=9, target=42, game_s=10, food_before=806, gold_before=202)
        researching = replace(initial, game_s=10, castle_state=2, receipt=receipt)
        # Orders 2–5 are pre-Castle. Order 6 shares the age-change timestamp.
        orders = [research, *(dict(action="train_military", sequence=i, game_s=when, unit="militia")
                              for i, when in enumerate((12, 13, 14, 15, 30, 31, 32, 33), start=2))]
        ready = {i: dict(id=i, unit="militia", position=(5, 5, 0)) for i in (20, 21, 22)}
        first_group = dict(action="rally_army", sequence=10, game_s=17, actors=[20, 21, 22], point=[5, 5])
        before_castle = replace(researching, game_s=18, military=ready)
        opening = [initial, researching, before_castle]
        progress = army_progress(evaluate_army(opening, [*orders, first_group]), before_castle)
        self.assertEqual((progress["stage"], progress["rally_status"]), ("reach_castle", "not_started"))
        self.assertEqual(progress["accepted_pending_birth_count"], 0)
        castle = replace(researching, game_s=30, age=2, castle_state=3, military=ready)
        whole_group = {i: dict(id=i, unit="militia", position=(5, 5, 0)) for i in range(20, 27)}
        two_recruits = replace(castle, game_s=35, military=whole_group)
        second_group = dict(first_group, sequence=11, game_s=34, actors=[23, 25, 26])
        evidence = evaluate_army([*opening, castle, two_recruits], [*orders, first_group, second_group])
        progress = army_progress(evidence, two_recruits)
        self.assertEqual((progress["stage"], progress["castle_reached_game_s"]), ("develop_army", 30))
        self.assertEqual(progress["rallied_ids"], [25, 26])
        self.assertEqual(progress["accepted_pending_birth_count"], 1)
        self.assertFalse(evidence["verified"])
        third = dict(id=27, unit="militia", position=(5, 5, 0))
        recruits = replace(two_recruits, game_s=36, military={**whole_group, 27: third})
        final_group = dict(first_group, sequence=12, game_s=36, actors=[25, 26, 27])
        final = replace(recruits, game_s=37)
        proof = evaluate_army([*opening, castle, two_recruits, recruits, final],
                              [*orders, first_group, second_group, final_group])
        self.assertTrue(proof["verified"])
        self.assertEqual(set(proof["training_births"]), {7, 8, 9})
        self.assertEqual(proof["rallied_ids"], [25, 26, 27])
        self.assertTrue(uses_castle_recruitment({"evidence": proof}, ()))
        self.assertTrue(uses_castle_recruitment({}, ({"army_progress": progress},)))
        self.assertFalse(uses_castle_recruitment({"evidence": {"verified": True}}, ()))
        concurrent = [research, *(dict(order, target=100 if order["game_s"] <= 30 else 200) for order in orders[1:])]
        uncertain = evaluate_army([*opening, castle, two_recruits, recruits, final],
                                  [*concurrent, first_group, second_group, final_group])
        self.assertFalse(uncertain["verified"])
        self.assertEqual(uncertain["uncertain_training_births"], [7, 8, 9])
        self.assertEqual(uncertain["accepted_training_without_birth"], [])

    def test_control_first_army_counts_three_confirmed_births_from_one_queue_request(self):
        initial = replace(sample(10), age=1, castle_state=1, backend="aoe2control", queued_units={"archer": 0})
        research = dict(action="research_castle", target=42, sequence=1, game_s=20)
        research_receipt = dict(sequence=1, verb=10, code=9, target=42, game_s=20, food_before=806, gold_before=202)
        researching = replace(initial, game_s=20, castle_state=2, receipt=research_receipt)
        castle = replace(initial, game_s=180, age=2, castle_state=3)
        units = {ident: dict(id=ident, unit="archer", position=(5, 5, 0)) for ident in (21, 22, 23)}
        born = []
        for second, ident in enumerate(units, 210):
            military = {key: unit for key, unit in units.items() if key <= ident}
            born.append(replace(castle, game_s=second, military=military, queued_units={"archer": 3 - len(military)}))
        march = dict(action="rally_army", actors=list(units), point=[5, 5], game_s=215, sequence=3)
        final = replace(born[-1], game_s=216)

        for ordered, extra_gap, verified in ((181, 0, True), (182, 0, True), (182, 2, False)):
            with self.subTest(ordered=ordered, extra_gap=extra_gap):
                order = dict(action="train_military", unit="archer", sequence=2, game_s=ordered, target=50, queue_total=3)
                receipt = dict(sequence=2, code=2, target=50, game_s=ordered, training_queue=dict(
                    item="archer", pending_before=0, pending_after=0,
                ))
                accepted = replace(castle, game_s=ordered + 1, receipt=receipt)
                queued = replace(castle, game_s=ordered + 2 + extra_gap, queued_units={"archer": 3})
                history = [initial, researching, castle, accepted, queued]
                before_births = evaluate_army(history, [research, order])
                self.assertEqual(army_progress(before_births, queued)["accepted_pending_birth_count"], 3 if verified else 0)
                proof = evaluate_army([*history, *born, final], [research, order, march])
                self.assertEqual(proof["verified"], verified)
                if verified:
                    self.assertEqual(proof["rallied_ids"], [21, 22, 23])
                    self.assertEqual([row["id"] for row in proof["training_births"][2]["units"]], [21, 22, 23])
                    self.assertEqual(proof["accepted_pending_birth_count"], 0)
                else:
                    self.assertEqual(proof["unconfirmed_training_quantities"], [2])
