from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.actions.economic_research import economic_research_options
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import ECONOMIC_RESEARCH, ECONOMIC_TECHS, END, MAGIC, PACKET, ROW, decode, encode
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import observed_action_feedback
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import resource_ledger
from xs_fixtures import entity, sample


class EconomicResearchTests(TestCase):
    def setUp(self):
        camp = dict(entity(62, "lumber_camp"), build_points=35, required_points=35)
        foundation = dict(camp, id=63, build_points=0)
        self.ready = replace(sample(20, entity(61, "town_center"), camp, foundation, food=110),
                             minerals={"gold": 50, "stone": 200}, economic_techs={
                                 "loom": dict(state=1, seconds=25, cost={"gold": 50}),
                                 "double_bit_axe": dict(state=1, seconds=25, cost={"food": 100, "wood": 50}),
                             })

    def decision(self, technology, target):
        return parse_decision(dict(action="research", technology=technology, target=target),
                              self.ready.entities, feudal=True)

    def test_live_eligibility_and_cost_change_before_sending(self):
        loom = self.decision("loom", "T61")
        axe = self.decision("double_bit_axe", "L62")
        self.assertEqual(command_from(loom, self.ready, self.ready), ECONOMIC_RESEARCH)
        self.assertEqual(command_from(axe, self.ready, self.ready), ECONOMIC_RESEARCH)
        self.assertEqual(axe["research_cost"], {"food": 100, "wood": 50})
        with self.assertRaises(ActionCheckError) as blocked:
            command_from(axe, self.ready, replace(self.ready, food=60))
        self.assertEqual(blocked.exception.reason_code, "insufficient_research_resources")
        for technology, target in (("loom", "L62"), ("double_bit_axe", "L63"), ("town_watch", "T61")):
            with self.subTest(technology=technology, target=target), self.assertRaises(ActionCheckError):
                self.decision(technology, target)
        with self.assertRaises(ActionCheckError) as blocked:
            command_from(loom, self.ready, replace(self.ready, economic_techs={}))
        self.assertEqual(blocked.exception.reason_code, "research_not_ready")

    def test_all_supported_technologies_use_their_own_building_and_live_costs(self):
        buildings = {"town_center": (61, "T61"), "lumber_camp": (62, "L62"),
                     "mill": (64, "M64"), "mining_camp": (65, "C65")}
        entities = dict(self.ready.entities)
        entities.update({ident: dict(entity(ident, kind), build_points=35, required_points=35)
                         for kind, (ident, _) in buildings.items()})
        live = dict(state=1, seconds=40, cost={"food": 90})
        current = replace(self.ready, entities=entities, economic_techs=dict.fromkeys(ECONOMIC_TECHS, live))
        options = economic_research_options(current, [])
        for technology, (tech_id, kind) in ECONOMIC_TECHS.items():
            ident, tag = buildings[kind]
            with self.subTest(technology=technology):
                self.assertEqual(options[technology]["targets"], [tag])
                decision = parse_decision(dict(action="research", technology=technology, target=tag),
                                          entities, feudal=True)
                verb = command_from(decision, current, current)
                packet = PACKET.unpack(encode(42, 7, verb, decision["target"], tech_id=tech_id))
                self.assertEqual(packet[3:8], (ECONOMIC_RESEARCH, ident, 0, tech_id, -1))
                self.assertEqual(decision["research_cost"], {"food": 90})

        locked = replace(current, economic_techs={"wheelbarrow": live,
                                                  "hand_cart": dict(state=0, seconds=None, cost=None),
                                                  "stone_mining": dict(state=-1, seconds=None, cost=None),
                                                  "horse_collar": dict(state=1, seconds=None, cost=None),
                                                  "double_bit_axe": dict(state=3, seconds=None, cost=None)})
        self.assertEqual(set(economic_research_options(locked, [])), {"wheelbarrow"})

    def test_observation_offers_buildings_and_reports_native_queue_state(self):
        options = economic_research_options(self.ready, [])
        self.assertEqual(options["double_bit_axe"]["targets"], ["L62"])
        self.assertFalse(economic_research_options(replace(self.ready, food=50), [])["double_bit_axe"]["affordable"])
        train = dict(action="train", target=61, actors=[])
        axe = self.decision("double_bit_axe", "L62")
        loom = self.decision("loom", "T61")
        check_batch_conflicts(axe, [train])
        with self.assertRaises(ActionCheckError) as blocked:
            check_batch_conflicts(loom, [train])
        self.assertEqual(blocked.exception.reason_code, "batch_queue_conflict")

        order = dict(loom, sequence=7, game_s=20)
        feedback = dict(sequence=7, receipt_status="accepted")
        for state, label in ((4, "queued"), (2, "researching"), (3, "done")):
            current = replace(self.ready, game_s=21,
                              economic_techs={"loom": dict(self.ready.economic_techs["loom"], state=state)})
            options = economic_research_options(current, [order])
            self.assertEqual(options.get("loom"), None if state == 3 else dict(state=label, target=61))
            effects = observed_action_feedback(SimpleNamespace(snapshot=current), None, [order], [feedback])
            self.assertEqual(effects[0]["observed_effect"]["state"], label)

    def test_technology_is_encoded_separately_from_the_building_and_cost_is_observed(self):
        packet = PACKET.unpack(encode(42, 7, ECONOMIC_RESEARCH, 61, tech_id=22))
        self.assertEqual(packet[3:8], (ECONOMIC_RESEARCH, 61, 0, 22, -1))
        with self.assertRaises(ValueError):
            encode(42, 7, ECONOMIC_RESEARCH, 61, tech_id=102)
        with self.assertRaises(ValueError):
            encode(42, 7, 8, 61, tech_id=22)

        header = ROW.pack(MAGIC, 42, 21, 1, 6, 1000, 7, 8, 150, 110, 5000, 5000, 0, 6, END)
        tech = ROW.pack(MAGIC, 42, 21, 31, 22, 2, 25, 0, -1, -1, 0, 50000, -1000, 0, END)
        receipt = ROW.pack(MAGIC, 42, 21, 7, 7, ECONOMIC_RESEARCH, 9, 61, 21, 110, 150000, 50000, 200000, 0, END)
        trailer = ROW.pack(MAGIC, 42, 21, 8, 3, *([0] * 9), END)
        decoded = decode(header + tech + receipt + trailer, 42)
        self.assertEqual(decoded.economic_techs["loom"], dict(
            state=2, seconds=25, cost=dict(food=0, wood=0, gold=50, stone=0)))
        self.assertEqual(decoded.receipt["gold_before"], 50)
        current = replace(self.ready, game_s=21, minerals={"gold": 0, "stone": 200}, receipt=decoded.receipt)
        order = dict(self.decision("loom", "T61"), sequence=7, game_s=21, research_cost={"gold": 50})
        ledger = resource_ledger(current, [self.ready], [order])["resources"]
        self.assertEqual(ledger["gold"]["spending_by_action"], {"research": 50})
        self.assertEqual(ledger["food"]["spending_by_action"], {})
