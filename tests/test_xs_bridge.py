"""Check XS file communication, model actions and dispatch without AoE2."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from, resource_to_recheck
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import starting_workers
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import (
    Collector, EARLY_ECONOMY_INBOX, EARLY_ECONOMY_SCENE, EARLY_ECONOMY_VIEW_INBOX, END, INBOX, MAGIC, ROW,
    VIEW_PACKET, available_worker, decode, encode, idle, prepare, prepared_token,
)
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from xs_fixtures import entity, sample


class XSBridgeTests(unittest.TestCase):
    def test_construction_order_takes_precedence_over_apparent_idle_state(self):
        available = entity(11)
        ordered = dict(available, order=702)
        working = dict(available, action=602, target=99)
        self.assertTrue(idle(available))
        for worker in (ordered, working):
            self.assertFalse(idle(worker))
            self.assertFalse(available_worker(worker, reassign=True))
            self.assertFalse(available_worker(worker, reassign=False))
            view = sample(30, worker, entity(20, "wood", wood=100))
            with self.assertRaises(ActionCheckError):
                command_from(dict(action="gather", target=20, actors=[11], reassign=True), view, view)

    def test_large_gather_requires_explicit_group_reassignment(self):
        view = sample(30, entity(20, "wood", wood=100), *(entity(worker) for worker in range(1, 8)))
        answer = dict(action="gather", target="W20", actors=list(range(1, 8)))
        with self.assertRaisesRegex(ActionCheckError, "reassign:true") as invalid:
            parse_decision(answer, view.entities, map_actions=True, feudal=True)
        self.assertEqual(invalid.exception.reason_code, "gather_actor_limit")
        decision = parse_decision(dict(answer, reassign=True), view.entities, map_actions=True, feudal=True)
        self.assertEqual(decision["actors"], list(range(1, 7)))
        self.assertEqual(decision["remaining_actors"], [7])

    def test_training_accepts_current_town_center_labels(self):
        view = sample(4, entity(61, "town_center"), entity(11), food=200)
        for target in (61, "61", "T61"):
            decision = parse_decision(dict(action="train", target=target), view.entities, feudal=True)
            self.assertEqual(decision, dict(action="train", target=61, actors=[]))
            self.assertEqual(command_from(decision, view, view), 2)
        for target in ("T11", "V11", "T62", True):
            with self.assertRaisesRegex(ValueError, "本轮己方城镇中心"):
                parse_decision(dict(action="train", target=target), view.entities, feudal=True)

    def test_animal_life_state_is_backward_compatible(self):
        head = ROW.pack(MAGIC, 42, 2, 1, 6, 1000, 7, 15, 150, 0, 1000, 2000, 0, 6, END)
        tail = ROW.pack(MAGIC, 42, 2, 8, 3, *([0] * 9), END)
        for flag, state in ((0, "unknown"), (1, "alive"), (2, "dead")):
            hunt = ROW.pack(MAGIC, 42, 2, 22, 15, 2737, flag, -1, 0, 380, 5000, 5000, 0, 910, END)
            sheep = ROW.pack(MAGIC, 42, 2, 5, 16, 594, flag, -1, 0, 100, 6000, 5000, 0, 0, END)
            entities = decode(head + hunt + sheep + tail, 42).entities
            self.assertEqual(entities[15]["life_state"], state)
            self.assertTrue(entities[15]["predator"])
            self.assertEqual(entities[16]["life_state"], state)
            self.assertNotIn("predator", entities[16])

    def test_incomplete_and_foreign_snapshots_are_ignored(self):
        header = [MAGIC, 42, 2, 1, 6, 1000, 7, 15, 150, 0, 1000, 2000, 0, 6, END]
        trailer = [MAGIC, 42, 2, 8, 1, *([0] * 9), END]
        payload = ROW.pack(*header) + ROW.pack(*trailer)
        self.assertIsNone(decode(payload[:-1], 42))
        self.assertIsNone(decode(payload, 43))
        decoded = decode(payload, 42)
        self.assertEqual((decoded.civ, decoded.camera, decoded.population, decoded.cap),
                         (6, (1, 2, 0), 7, 22))
        self.assertEqual(decoded.view_scope, "legacy")

    def test_observation_scope_comes_from_complete_snapshot_trailer(self):
        head = ROW.pack(MAGIC, 42, 2, 1, 6, 1000, 7, 15, 150, 0, 1000, 2000, 0, 6, END)
        for code, request, scope in ((1, 0, "compact"), (2, 4, "full"), (3, 9, "focused")):
            with self.subTest(scope=scope):
                payload = head + ROW.pack(MAGIC, 42, 2, 8, 1, request, code, *([0] * 7), END)
                decoded = decode(payload, 42)
                self.assertEqual((decoded.view_request, decoded.view_scope), (request, scope))
        self.assertIsNone(decode(head + ROW.pack(MAGIC, 42, 2, 8, 1, 0, 2, *([0] * 7), END), 42))

    def test_feudal_uses_the_actual_starting_roster_and_checks_expected_civ(self):
        franks = replace(sample(1, entity(11), entity(12), entity(13), entity(61, "town_center"),
                                wood=200, food=200), civ=2, age=0, created=3)
        self.assertEqual(starting_workers(franks, feudal=True, expected_civ=2), {11, 12, 13})
        with self.assertRaisesRegex(ValueError, "Expected civilization 6"):
            starting_workers(franks, feudal=True, expected_civ=6)
        with self.assertRaisesRegex(ValueError, "Dark Age"):
            starting_workers(replace(franks, age=1), feudal=True)

    def test_arabia_collector_reads_its_own_outbox(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            collector = Collector(profile, 42, profile / "log", scene="GVA_XS_Arabia")
            self.assertEqual(collector.path, profile / "GVA_XS_Arabia.xsdat")

    def test_early_economy_prepare_and_collector_use_separate_mailboxes(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            rms_token = prepare(profile)
            campaign_token = prepare(profile, scene=EARLY_ECONOMY_SCENE)
            collector = Collector(profile, campaign_token, profile / "log", scene=EARLY_ECONOMY_SCENE)
            self.assertEqual(collector.path, profile / "PromiDE.xsdat")
            self.assertEqual(collector.command_path, profile / EARLY_ECONOMY_INBOX)
            self.assertEqual(collector.view_path, profile / EARLY_ECONOMY_VIEW_INBOX)
            self.assertEqual(collector.command_path.read_bytes(), encode(campaign_token))
            self.assertEqual(prepared_token(profile, scene=EARLY_ECONOMY_SCENE), campaign_token)
            self.assertEqual((profile / INBOX).read_bytes(), encode(rms_token))

    def test_early_economy_prepare_preserves_a_foreign_ai_file(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            outbox = profile / "PromiDE.xsdat"
            outbox.write_bytes(b"unrelated AI data")
            with self.assertRaisesRegex(ValueError, "outside AoE2 Pilot"):
                prepare(profile, scene=EARLY_ECONOMY_SCENE)
            self.assertEqual(outbox.read_bytes(), b"unrelated AI data")
            self.assertFalse((profile / EARLY_ECONOMY_INBOX).exists())
            outbox.write_bytes(ROW.pack(MAGIC, 42, 2, 1, *([0] * 10), END))
            campaign_token = prepare(profile, scene=EARLY_ECONOMY_SCENE)
            self.assertEqual(prepared_token(profile, scene=EARLY_ECONOMY_SCENE), campaign_token)

    def test_view_requests_preserve_gameplay_mailbox_and_match_the_exact_response(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            gameplay = encode(42, 2, 8, 61)
            (profile / INBOX).write_bytes(gameplay)
            compact = replace(sample(2), view_scope="compact")
            collector = Collector(profile, 42, profile / "log", [compact])
            collector.view_path.write_bytes(VIEW_PACKET.pack(MAGIC, 42, 6, -1, END))
            collector = Collector(profile, 42, profile / "log", [compact])

            def respond(path, data):
                magic, token, request, target, end = VIEW_PACKET.unpack(data)
                self.assertEqual((path, magic, token, end), (collector.view_path, MAGIC, 42, END))
                self.assertEqual(target, -1 if request == 7 else 51)
                scope = "full" if target == -1 else "focused"
                collector._samples.extend([
                    replace(compact, view_request=request - 1, view_scope=scope),
                    replace(compact, view_request=request, view_scope=scope),
                    compact,
                ])

            with patch("aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge.publish", side_effect=respond):
                self.assertEqual(collector.request_view(timeout=1).view_request, 7)
                self.assertEqual(collector.request_view(timeout=1, target=51).view_request, 8)
            self.assertEqual((profile / INBOX).read_bytes(), gameplay)

    def test_missing_action_is_reported_before_checking_target(self):
        with self.assertRaisesRegex(ValueError, "missing_action"):
            parse_decision({"type": "json_object", "reason": "准备安排采集"}, {}, map_actions=True, feudal=True)
        for action in (None, "", True, []):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "invalid_action"):
                parse_decision({"action": action}, {})
        with self.assertRaisesRegex(ValueError, "本轮己方城镇中心"):
            parse_decision({"action": "train", "target": 99}, {})

    def test_observation_can_retry_once_without_writing_gameplay_orders(self):
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            collector = Collector(profile, 42, profile / "log")
            recent = replace(sample(8), view_scope="focused")
            calls = []

            def respond(path, data):
                _, _, request, target, _ = VIEW_PACKET.unpack(data)
                self.assertEqual((path, target), (collector.view_path, 51))
                calls.append(request)
                if len(calls) == 2:
                    collector._samples.append(replace(recent, view_request=request))

            with patch("aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge.publish", side_effect=respond):
                self.assertEqual(collector.request_view(timeout=0.5, target=51).view_request, 2)
            self.assertEqual(calls, [1, 2])
            self.assertFalse((profile / INBOX).exists())

    def test_gather_checks_resource_in_the_focused_response(self):
        tree = entity(51, "wood", wood=100)
        worker = entity(11)
        full = sample(4, worker, tree)
        decision = parse_decision({"action": "gather", "actors": [11], "target": 51}, full.entities)
        self.assertEqual(resource_to_recheck(decision, full), 51)
        self.assertIsNone(resource_to_recheck({"action": "observe"}, full))
        self.assertIsNone(resource_to_recheck({"action": "train", "target": 61}, full))
        self.assertEqual(command_from(decision, full, sample(5, worker, tree)), 1)
        with self.assertRaisesRegex(ValueError, "Target no longer present"):
            command_from(decision, full, sample(6, worker))

    def test_gather_normalizes_numeric_strings_only_for_current_targets(self):
        targets = sample(4, entity(11), entity(51, "wood", wood=100)).entities
        answer = {"action": "gather", "actors": [11], "resource": "wood"}
        for reference in (51, "51", "W51"):
            with self.subTest(reference=reference):
                decision = parse_decision({**answer, "target": reference}, targets, map_actions=True, feudal=True)
                self.assertEqual(decision["target"], 51)
        for reference in (52, "52", "W52", "B51", True):
            with self.subTest(reference=reference), self.assertRaisesRegex(ValueError, "未匹配本帧资源编号"):
                parse_decision({**answer, "target": reference}, targets, map_actions=True, feudal=True)

    def test_hunt_uses_fresh_visible_target_and_normal_work_order(self):
        head = ROW.pack(MAGIC, 42, 2, 1, 2, 1000, 4, 1, 200, 200, 5000, 5000, 0, 3, END)
        hunt = ROW.pack(MAGIC, 42, 2, 22, 51, 48, 0, -1, 0, 140, 6200, 5000, 0, 909, END)
        tail = ROW.pack(MAGIC, 42, 2, 8, 2, 1, 2, *([0] * 7), END)
        decoded = decode(head + hunt + tail, 42)
        resource = decoded.records("hunt")[51]
        self.assertEqual((resource["food"], resource["predator"]), (140, False))
        worker = entity(11)
        full = replace(decoded, entities={11: worker, 51: resource})
        order = parse_decision({"action": "gather", "actors": [11], "target": 51},
                               full.entities, map_actions=True, feudal=True)
        self.assertEqual(resource_to_recheck(order, full), 51)
        self.assertEqual(command_from(order, full, full), 1)
        with self.assertRaisesRegex(ValueError, "无可采食物"):
            depleted = replace(full, entities={11: worker, 51: dict(resource, food=0)})
            command_from(order, full, depleted)

    def test_batch_cannot_reassign_a_worker_that_started_moving(self):
        tree = entity(51, "wood", wood=100)
        observed = sample(4, entity(11), entity(12), tree)
        decision = parse_decision({"action": "gather", "actors": [11, 12], "target": 51}, observed.entities)
        self.assertEqual(command_from(decision, observed, observed), 1)
        latest = sample(5, entity(11, action=613, target=52), entity(12), tree)
        with self.assertRaisesRegex(ValueError, "村民 11 未确认空闲.*reassign:true"):
            command_from(decision, observed, latest)

    def test_new_worker_is_available_on_the_first_observation_after_birth(self):
        tree = entity(51, "wood", wood=100)
        before = sample(4, entity(11), tree)
        current = sample(5, entity(11), entity(42), tree)
        decision = parse_decision({"action": "gather", "actors": [42], "target": 51}, current.entities)
        with self.assertRaisesRegex(ValueError, "村民 42 在游戏 4 秒的校验观察中不可用"):
            command_from(decision, before, current)
        self.assertEqual(command_from(decision, current, current), 1)


if __name__ == "__main__":
    unittest.main()
