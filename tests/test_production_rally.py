from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import time

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import validate_action
from aoe2_pilot.adapters.aoe2.xs.actions.rally import parse_rally
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import END, MAGIC, PACKET, RALLY_SET, ROW, SET_RALLY, decode, encode_command
from aoe2_pilot.adapters.aoe2.xs.observation.production_rally import production_rallies, rally_evidence
from aoe2_pilot.adapters.aoe2.xs.trials.army_goal import evaluate_army
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import action_options, actions_for_tasks, matched_tasks
from xs_fixtures import entity, sample


class ProductionRallyTests(TestCase):
    def test_packet_separates_producer_from_resource_and_readback(self):
        def row(*values):
            return ROW.pack(MAGIC, 42, 30, *values, END)

        data = b"".join((
            row(1, 6, 1000, 7, 8, 150, 100, 5000, 5000, 0, 6),
            row(6, 10, 109, -1, -1, 0, 0, 4000, 4000, 0, 0),
            row(4, 21, 59, -1, -1, 0, 100, 6500, 5500, 0, 0),
            row(35, 10, 0, 1, 0, 0, 0, 6500, 5500, 21000, 0),
            row(7, 7, SET_RALLY, RALLY_SET, 10, 29, 100, 0, 0, 0, 0),
            row(8, 5, 2, 2, *([0] * 7)),
        ))
        snapshot = decode(data, 42)
        self.assertEqual(snapshot.rally_points, {10: (6.5, 5.5, 21)})
        self.assertEqual((snapshot.receipt["verb"], snapshot.receipt["target"]), (SET_RALLY, 10))
        self.assertEqual(production_rallies(snapshot)[0]["tag"], "T10")
        view = SimpleNamespace(snapshot=snapshot, targets=snapshot.entities, capture_size=(1616, 909))
        resource = parse_rally(dict(building="T10", target="B21"), view)
        ground = parse_rally(dict(building="T10", point=[6.5, 5.5]), view)
        self.assertEqual(PACKET.unpack(encode_command(42, 8, SET_RALLY, resource))[3:9], (SET_RALLY, 10, 0, 21, -1, -1))
        self.assertEqual(PACKET.unpack(encode_command(42, 9, SET_RALLY, ground))[3:9], (SET_RALLY, 10, 0, -1, 6500, 5500))

        allowed = actions_for_tasks(EARLY_ECONOMY, ("stockpile_food",))
        self.assertEqual(matched_tasks(allowed, resource), ["stockpile_food"])
        self.assertIn(dict(action="set_rally", subject="food", tasks=["stockpile_food"]),
                      action_options(allowed, rally_kinds={"town_center"}))
        current = replace(snapshot, game_s=31)
        collector = Mock()
        collector.samples.return_value = [current]
        collector.request_view.return_value = current
        self.assertEqual(validate_action(resource, view, collector, time.monotonic() + 2)[0], SET_RALLY)
        self.assertEqual(collector.request_view.call_args.kwargs["target"], 21)
        collector.request_view.return_value = replace(current, entities={10: snapshot.entities[10]})
        with self.assertRaises(ActionCheckError) as unavailable:
            validate_action(resource, view, collector, time.monotonic() + 2)
        self.assertEqual(unavailable.exception.reason_code, "rally_resource_unavailable")
        with self.assertRaises(ActionCheckError):
            parse_rally(dict(building="T10", target="B21", point=[6.5, 5.5]), view)
        with self.assertRaisesRegex(ActionCheckError, "模组版本"):
            parse_rally(dict(building="T10", point=[6.5, 5.5]),
                        SimpleNamespace(snapshot=replace(snapshot, rally_points={})))

    def test_setting_and_new_worker_are_separate_observations(self):
        center = entity(10, "town_center")
        old = entity(11, target=21)
        berries = entity(21, "berries", food=90, position=(8, 6, 0))
        first = replace(sample(20, center, old, berries), rally_points={10: None})
        order = dict(action="set_rally", sequence=1, game_s=20, target=10, production_kind="town_center",
                     rally_target=21, resource="berries", rally_resource="food", actors=[])
        midway = replace(first, game_s=21, rally_points={10: (8, 6, 21)})
        born = entity(12, target=21, position=(5, 5, 0))
        later = replace(midway, game_s=22, created=midway.created + 1, entities={**midway.entities, 12: born})
        self.assertEqual(rally_evidence(order, first, [first], [order])["state"], "rally_setting_unconfirmed")
        verified = rally_evidence(order, midway, [first, midway], [order])
        self.assertEqual((verified["state"], verified["new_units_at_rally"]), ("rally_setting_observed", []))
        summary, = production_rallies(later, [first, midway], [order])
        self.assertEqual(summary["new_units_at_rally"], [dict(id=12, first_seen_game_s=22, state="target_observed")])
        self.assertEqual(summary["new_villager_assignment"], dict(action="gather", resource="food", target="B21"))
        offscreen = replace(later, entities={10: center, 11: old, 12: born})
        self.assertEqual(production_rallies(offscreen, commands=[order])[0]["new_villager_assignment"],
                         summary["new_villager_assignment"])
        self.assertEqual(production_rallies(offscreen)[0]["new_villager_assignment"], dict(action="unknown", target=21))
        gathering = replace(later, game_s=23, entities={**later.entities, 12: dict(born, food=2)})
        self.assertEqual(rally_evidence(order, gathering, [first, midway, later], [order])
                         ["new_units_at_rally"][0]["state"], "carrying_resource")
        redirect = dict(action="gather", actors=[12], game_s=22)
        self.assertEqual(rally_evidence(order, later, [first, midway], [order, redirect])["new_units_at_rally"], [])
        second_center = entity(13, "town_center", position=(7, 5, 0))
        ambiguous = replace(later, entities={**later.entities, 13: second_center})
        self.assertEqual(rally_evidence(order, ambiguous, [first, midway], [order])["new_units_at_rally"], [])

    def test_castle_army_can_be_observed_arriving_at_a_native_rally(self):
        building = dict(entity(30, "archery_range", position=(16, 16, 0)), build_points=30, required_points=30)
        ready = replace(sample(10, building), age=1, castle_state=1)
        research = dict(action="research_castle", target=42, sequence=1, game_s=20)
        receipt = dict(sequence=1, verb=10, code=9, target=42, game_s=20, food_before=806, gold_before=202)
        researching = replace(ready, game_s=20, castle_state=2, receipt=receipt)
        castle = replace(researching, game_s=180, age=2, castle_state=3)
        order = dict(action="set_rally", target=30, production_kind="archery_range", point=[23, 22],
                     sequence=2, game_s=182, actors=[])
        begin = replace(castle, game_s=183, rally_points={30: (23, 22, 0)})
        trains = [dict(action="train_military", target=30, unit="archer", sequence=3 + index, game_s=184 + index)
                  for index in range(3)]
        before_birth = replace(begin, game_s=210)
        recruits = {ident: dict(id=ident, unit="archer", position=(18, 17, 0)) for ident in (20, 21, 22)}
        born = replace(begin, game_s=211, military=recruits)
        arrived = replace(born, game_s=217, military={ident: dict(unit, position=(23, 22, 0)) for ident, unit in recruits.items()})
        history = [ready, researching, castle, begin, before_birth, born]
        self.assertFalse(evaluate_army(history, [research, order, *trains])["verified"])
        proof = evaluate_army([*history, arrived], [research, order, *trains])
        self.assertTrue(proof["verified"])
        self.assertEqual(proof["rallied_ids"], [20, 21, 22])
