from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.aoe2control.collector import ControlCollector
from aoe2_pilot.adapters.aoe2.aoe2control.commands import gameplay_action
from aoe2_pilot.adapters.aoe2.aoe2control.observation import snapshot_from
from aoe2_pilot.adapters.aoe2.aoe2control.pipe import AgentBridge, BridgeError, MatchEnded, PipeError
from aoe2_pilot.adapters.aoe2.aoe2control.view import install_view_module
from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_action_snapshot
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import acknowledged_command
from aoe2_pilot.adapters.aoe2.xs.actions.rally import parse_rally, validate_rally
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import RALLY_SET, SET_RALLY
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.observation.production_rally import production_rallies, rally_evidence
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import read_task_panel, task_instructions, task_turn_context
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.runtime.action_planning import resolve_action
from aoe2_pilot.adapters.aoe2.xs.trials.build_evidence import complete, unfinished_building
from aoe2_pilot.adapters.aoe2.xs.trials.early_economy import EARLY_ECONOMY
from aoe2_pilot.adapters.aoe2.xs.trials.fast_castle import FAST_CASTLE
from aoe2_pilot.adapters.aoe2.xs.trials.task_mode import actions_for_tasks, evaluate_tasks, matched_tasks, task_progress


def entity(ident, kind, owner, **fields):
    return dict(dict(id=ident, access="full", owner=owner, type_id=kind, class_id=903, x=20.5, y=25.5,
                     z=0, alive=True, status=2, commandable=owner == 1, action=-1), **fields)


def observation(*, second=10, world=3):
    attributes = [0] * 249
    attributes[:4] = [540, 230, 150, 220]
    attributes[11] = 7
    attributes[248] = 6
    return dict(
        world=world, game_time_ms=second * 1000, information_policy="player_view",
        match=dict(map_width=120, map_height=120, replay=False),
        player=dict(id=1, civilization_id=6, current_age=0, attributes=attributes, housing_headroom=8),
        entities=[entity(1, 109, 1, train_count=0), entity(11, 83, 1, class_id=904),
                  entity(12, 293, 1, class_id=904),
                  entity(30, 350, 0, class_id=915, carry_resource=1, carry_amount=88),
                  entity(31, 59, 0, class_id=907, carry_resource=0, carry_amount=81),
                  entity(32, 102, 0, class_id=908, carry_resource=2, carry_amount=350),
                  dict(id=33, type_id=66, class_id=932, x=25, y=25, owner=0, access="position"),
                  entity(40, 70, 1, status=0, alive=False, hitpoints=25, max_hitpoints=25),
                  entity(41, 68, 1, hitpoints=500, max_hitpoints=1000)],
        object_types=[dict(id=83, available=True, count=2, count_with_queued=2, cost=[dict(resource=0, amount=48)]),
                      dict(id=50, available=True, cost=[dict(resource=1, amount=57)])],
        technologies=[dict(id=101, state=1, cost=[dict(resource=0, amount=500)]),
                      dict(id=102, state=0, cost=[dict(resource=0, amount=800), dict(resource=3, amount=200)])],
    )


class FakeBridge:
    def __init__(self):
        self.session = None
        self.game_time_ms = 10000
        self.world = 3
        self.won = False
        self.acts = []
        self.expire_next_observation = False

    def open(self, *, timeout):
        self.session = "session"
        return dict(player_id=1, information_policy="player_view")

    def close(self):
        self.session = None

    def call(self, name, data=None, *, timeout):
        if name == "status":
            return dict(state="ready", information_policy="player_view",
                        last_result=dict(world=self.world, won=True, winner=1) if self.won else None)
        if name == "act":
            self.acts.append(data)
            return dict(results=[dict(action_id=911, status="executed")])
        if self.won:
            raise BridgeError("observation_unavailable", "match ended")
        if self.expire_next_observation:
            self.expire_next_observation = False
            raise BridgeError("session_expired", "simulated session interruption")
        self.game_time_ms += 500
        raw = dict(observation(world=self.world), game_time_ms=self.game_time_ms)
        if self.acts and self.acts[-1]["actions"][0]["command"] == "gameplay.target.v1":
            actor = raw["entities"][1]
            actor.update(action=613, target_object_id=30, carry_resource=1, carry_amount=1)
        return raw


class FakeCamera:
    fail_next_read = False

    def read(self, *, timeout):
        if self.fail_next_read:
            self.fail_next_read = False
            raise PipeError("AoE2 Pilot view", TimeoutError("simulated camera interruption"))
        return (20, 25, 1)


class AoE2ControlTest(unittest.TestCase):
    def test_observes_only_current_targets_and_preserves_native_construction(self):
        raw = observation()
        snapshot = snapshot_from(raw, (20, 25, 1))
        self.assertEqual(set(snapshot.records("worker")), {11, 12})
        self.assertEqual((snapshot.population, snapshot.cap, snapshot.created), (7, 15, 6))
        self.assertEqual(snapshot.records("berries")[31]["food"], 81)
        self.assertEqual(snapshot.records("stone")[32]["stone"], 350)
        self.assertNotIn(33, snapshot.entities)
        self.assertEqual(snapshot.resource_positions[33], dict(id=33, kind="gold", position=(25, 25)))
        self.assertTrue(unfinished_building(snapshot.entities[40]))
        self.assertFalse(complete(snapshot.entities[40]))
        self.assertTrue(complete(snapshot.entities[41]))
        self.assertEqual((snapshot.training_food, snapshot.building_cost("farm"), snapshot.castle_gold_cost),
                         (48, 57, 200))

    def test_rejects_omniscient_observation(self):
        with self.assertRaisesRegex(ValueError, "player_view"):
            snapshot_from(dict(observation(), information_policy="omniscient"), (20, 25, 1))

    def test_fogged_mine_retains_recheck_then_requires_unit_vision(self):
        raw = observation()
        first = snapshot_from(raw, (20, 25, 1), view_request=1)
        centered = snapshot_from(dict(raw, game_time_ms=11000), (25, 25, 1), view_request=2)
        raw["entities"][6] = entity(33, 66, 0, class_id=932, x=25, y=25, carry_resource=3, carry_amount=800)
        revealed = snapshot_from(dict(raw, game_time_ms=12000), (25, 25, 1), view_request=3)
        image = Image.new("RGB", (1616, 909))
        samples = []
        for snapshot in (first, centered, revealed):
            view = observe_turn(snapshot, image, samples, (), (), feudal_trial=True, map_actions=True)
            economy = describe_feudal_turn(view, samples, (), (), {}, None, post_feudal=False)
            site, = economy.allocation["resource_report"]["gold"]["sites"]
            self.assertIn(32, view.targets)
            self.assertEqual(site["site"], "gold-33")
            if snapshot is revealed:
                self.assertIn(33, view.targets)
                self.assertEqual((site["build_anchor"], site["current_remaining"]), ("G33", 800))
            else:
                self.assertNotIn(33, view.targets)
                self.assertIsNone(site["last_seen_remaining"])
                self.assertIsNone(site["current_remaining"])
                self.assertNotIn("build_anchor", site)
                if snapshot is first:
                    self.assertEqual(site["camera_action"], dict(action="camera", site="gold-33"))
                else:
                    self.assertNotIn("camera_action", site)
                    self.assertEqual(site["scout_action"]["action"], "move")
            samples.append(snapshot)

    def test_preserves_queued_gather_and_rejects_queued_build(self):
        raw = observation()
        gather = gameplay_action(dict(action="gather", target=30, actors=[11], queue=True), raw)
        self.assertEqual(gather, dict(command="gameplay.target.v1", args=dict(actors=[11], target=30, queue=True)))
        with self.assertRaisesRegex(ActionCheckError, "不支持追加"):
            gameplay_action(dict(action="build", target=-1, actors=[11], queue=True), raw)

    def test_single_order_never_increases_a_nonempty_native_queue(self):
        raw = observation()
        train = dict(action="train", target=1, actors=[])
        self.assertEqual(gameplay_action(train, raw)["args"], dict(object_type=83, producers=[1], amount=1))
        raw["object_types"][0]["count_with_queued"] = 3
        with self.assertRaises(ActionCheckError) as raised:
            gameplay_action(train, raw)
        self.assertEqual(raised.exception.reason_code, "production_order_pending")
        retry = raised.exception.details["available_action"]
        self.assertEqual(retry, dict(action="production", operation="train", item="villager", target=1, queue_total=2))
        self.assertEqual(gameplay_action(dict(train, queue_total=2), raw)["args"]["amount"], 2)
        raw["object_types"][0]["count_with_queued"] = 4
        with self.assertRaises(ActionCheckError) as satisfied:
            gameplay_action(dict(train, queue_total=2), raw)
        self.assertEqual(satisfied.exception.reason_code, "production_queue_satisfied")

    def test_queue_total_keeps_existing_scenario_food_reserve(self):
        raw = observation()
        raw["object_types"][0]["count_with_queued"] = 3
        raw["player"]["attributes"][0] = 580
        snapshot = snapshot_from(raw, (20, 25, 1))
        view = SimpleNamespace(snapshot=snapshot, targets=snapshot.entities, capture_size=(1616, 909),
                               farm_states={}, look_options={})
        economy = SimpleNamespace(placements=(), survey_sites=(), farm_targets=())
        panel = dict(rows=[dict(objective="villagers", target=3, checked=True), dict(objective="feudal", checked=False)])
        request = dict(action="production", operation="train", item="villager", target="T1", queue_total=2)
        decision, *_ = resolve_action(request, view, economy, (), (), (), map_actions=True, task_mode=True)
        self.assertEqual(decision["queue_total"], 2)
        # Use a profile limited to these visible objectives; Early Economy's extra building gates are independent.
        objectives = tuple(task for task in EARLY_ECONOMY.objectives if task.key in ("villagers", "feudal"))
        profile = replace(EARLY_ECONOMY, objectives=objectives)
        with self.assertRaises(ActionCheckError) as blocked:
            check_action_snapshot(decision, view, snapshot, task_profile=profile, task_panel=panel)
        self.assertEqual(blocked.exception.reason_code, "upgrade_food_reserved")
        self.assertEqual(blocked.exception.details["food_after_training"], 484)
        current = replace(snapshot, food=650)
        check_action_snapshot(decision, view, current, task_profile=profile, task_panel=panel)
        self.assertEqual(decision["food_reserve"], 500)
        raw["player"]["attributes"][0] = 590
        with self.assertRaises(ActionCheckError) as stale_budget:
            gameplay_action(decision, raw)
        self.assertEqual(stale_budget.exception.reason_code, "upgrade_food_reserved")

    def test_ground_rally_uses_shared_tool_and_native_receipt(self):
        bridge = FakeBridge()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "telemetry.jsonl"
            with ControlCollector(path, bridge=bridge, camera=FakeCamera()) as collector:
                sample = collector.wait(lambda frame: frame.civ == 6, timeout=2)
                view = SimpleNamespace(snapshot=sample, targets=sample.entities)
                decision = parse_rally(dict(building="T1", point=[26, 28]), view)
                self.assertEqual(validate_rally(decision, sample, sample, (1616, 909)), SET_RALLY)
                with self.assertRaises(ActionCheckError) as denied:
                    parse_rally(dict(building="T1", target="B31"), view)
                self.assertEqual(denied.exception.reason_code, "rally_resource_unsupported")
                self.assertFalse(denied.exception.details["ground_rally_starts_work"])
                receipt = collector.send_action(8, SET_RALLY, decision, sample, timeout=1)
                self.assertEqual(bridge.acts[0]["actions"], [dict(command="gameplay.gather_point.v1",
                                                                  args=dict(actors=[1], position=dict(x=26, y=28)))])
                order, feedback = acknowledged_command(decision, receipt, 1, ())
                self.assertEqual((order["code"], feedback["receipt_status"], feedback["awaiting_evidence"]),
                                 (RALLY_SET, "accepted", "awaiting_rally_arrival"))

                rally, = production_rallies(receipt, commands=[order])
                self.assertEqual(rally["destination_fields"], ("point",))
                self.assertEqual(rally["last_accepted_point"], [26, 28])
                self.assertEqual(rally["readback_status"], "unavailable")
                self.assertEqual(rally["new_villager_assignment"], dict(action="unknown"))
                self.assertNotIn("game_readback", rally)

    def test_ground_rally_arrival_requires_a_new_unit_to_travel(self):
        first = snapshot_from(observation(second=20), (20, 25, 1))
        order = dict(action="set_rally", sequence=1, game_s=20, code=RALLY_SET, target=1,
                     point=[26, 28], production_kind="town_center", actors=[])
        newborn = dict(first.entities[11], id=13)
        born = replace(first, game_s=21, created=first.created + 1, entities={**first.entities, 13: newborn})
        arrived = replace(born, game_s=22, entities={**born.entities, 13: dict(newborn, position=(26, 28, 0))})
        waiting = rally_evidence(order, born, [first], [order])
        self.assertEqual(waiting, dict(state="rally_accepted_without_readback", new_units_at_rally=[]))
        result = rally_evidence(order, arrived, [first, born], [order])
        self.assertEqual(result["new_units_at_rally"], [dict(id=13, first_seen_game_s=21, state="arrived")])
        near_order = dict(order, point=[20.5, 25.5])
        self.assertEqual(rally_evidence(near_order, born, [first], [near_order])["new_units_at_rally"], [])

    def test_collector_logs_world_bound_actions_and_later_work_evidence(self):
        bridge = FakeBridge()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "telemetry.jsonl"
            with ControlCollector(path, bridge=bridge, camera=FakeCamera()) as collector:
                first = collector.wait(lambda sample: sample.civ == 6, timeout=2)
                view = collector.request_view(timeout=1)
                self.assertGreater(view.game_s, first.game_s)
                receipt = collector.send_action(8, 1, dict(action="gather", actors=[11], target=30), view, timeout=1)
                self.assertEqual((receipt.receipt["sequence"], receipt.receipt["native_action_id"]), (8, 911))
                self.assertEqual(bridge.acts[0]["world"], 3)
                self.assertEqual(receipt.records("worker")[11]["wood"], 1)
            self.assertIsNone(bridge.session)
            self.assertTrue(any((json.loads(line).get("receipt") or {}).get("native_action_id") == 911
                                for line in path.read_text(encoding="utf-8").splitlines()))

    def test_agent_keeps_pipe_failure_distinct_from_a_game_rejection(self):
        def interrupted(name, message, *, timeout):
            self.assertEqual((name, message["contract_version"], message["session"]),
                             ("AoE2ControlAgentV3.P1", 3, "session"))
            raise PipeError(name, "read failed", may_have_sent=True)

        bridge = AgentBridge(io=interrupted)
        bridge.session = "session"
        with self.assertRaises(PipeError) as raised:
            bridge.call("act", {"world": 3})
        self.assertTrue(raised.exception.may_have_sent)

    def test_match_end_keeps_previous_evidence_and_stops_reading(self):
        bridge = FakeBridge()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "telemetry.jsonl"
            with ControlCollector(path, bridge=bridge, camera=FakeCamera()) as collector:
                last = collector.wait(lambda sample: sample.civ == 6, timeout=2)
                bridge.won = True
                with self.assertRaises(MatchEnded):
                    collector.request_view(timeout=2)
                self.assertEqual(collector.match_result["status"], "victory")
                self.assertGreaterEqual(collector.samples()[-1].game_s, last.game_s)

    def test_camera_and_session_interruptions_recover_without_sending_actions(self):
        bridge, camera = FakeBridge(), FakeCamera()
        log = []
        with TemporaryDirectory() as directory:
            def diagnostic(event, **fields):
                log.append((event, fields["channel"], fields.get("code")))

            with ControlCollector(Path(directory) / "telemetry.jsonl", bridge=bridge, camera=camera,
                                  diagnostics=diagnostic) as collector:
                first = collector.wait(lambda sample: sample.civ == 6, timeout=2)
                bridge.expire_next_observation = True
                reopened = collector.request_view(timeout=2)
                camera.fail_next_read = True
                fresh = collector.request_view(timeout=2)
                self.assertLess(first.game_s, reopened.game_s)
                self.assertLess(reopened.game_s, fresh.game_s)
                self.assertEqual(bridge.acts, [])
        self.assertEqual(log, [("backend_observation_interrupted", "agent_bridge", "session_expired"),
                               ("backend_observation_recovered", "agent_bridge", None),
                               ("backend_observation_interrupted", "camera", "timeout"),
                               ("backend_observation_recovered", "camera", None)])

    def test_fast_castle_reads_dynamic_population_and_keeps_castle_tool(self):
        panel = read_task_panel(FAST_CASTLE, dict(screen_tasks=[
            dict(text="已训练 27/29 个村民。", mark="plain"), dict(text="升级到城堡时代。", mark="plain"),
        ]), 300)
        snapshot = snapshot_from(observation(), (20, 25, 1))
        progress = task_progress(FAST_CASTLE, snapshot, [snapshot], panel=panel)
        self.assertEqual(progress["tasks"]["villagers"]["target"], 29)
        self.assertEqual(progress["source"], "screen_with_aoe2control")
        self.assertIn('"item":"castle"', task_instructions(FAST_CASTLE))
        _, goals = task_turn_context(FAST_CASTLE, snapshot, [snapshot],
                                     production=town_center_production(snapshot, [snapshot], []),
                                     foundations=[], panel=panel)
        rallies = [entry["subject"] for entry in goals["task_actions"] if entry["action"] == "set_rally"]
        self.assertEqual(rallies, ["train"])

    def test_fast_castle_result_keeps_accepted_order_and_observed_age_separate(self):
        snapshot = snapshot_from(observation(), (20, 25, 1))
        researching = replace(snapshot, game_s=2653, age=1, castle_state=2)
        orders = [dict(action="research_castle", code=0, game_s=2637),
                  dict(action="research_castle", code=9, game_s=2638)]
        victory = dict(status="victory", settlement_game_s=2654)

        evidence = evaluate_tasks(FAST_CASTLE, [researching], orders, scenario_result=victory)
        self.assertTrue(evidence["verified"])
        self.assertEqual(evidence["castle_order_accepted_game_s"], 2638)
        self.assertEqual(evidence["settlement_game_s"], 2654)
        self.assertFalse(evidence["player_age"]["castle_observed"])
        self.assertIsNone(evidence["player_age"]["first_castle_game_s"])
        self.assertEqual(evidence["player_age"]["castle_research_state"], "researching")
        self.assertEqual((evidence["medal_awarded"], evidence["medal_status"]), (None, "unknown"))

        reached = replace(researching, game_s=2798, age=2, castle_state=3)
        evidence = evaluate_tasks(FAST_CASTLE, [researching, reached], orders)
        self.assertEqual(evidence["castle_order_accepted_game_s"], 2638)
        self.assertIsNone(evidence["settlement_game_s"])
        self.assertTrue(evidence["player_age"]["castle_observed"])
        self.assertEqual(evidence["player_age"]["first_castle_game_s"], 2798)
        self.assertEqual(evidence["player_age"]["castle_research_state"], "done")

    def test_fast_castle_keeps_worker_counts_distinct_from_screen_marks_and_telemetry(self):
        panel = read_task_panel(FAST_CASTLE, dict(screen_tasks=[
            dict(text="狩猎第一只野猪。", mark="plain"), dict(text="0/7 个猎人。", mark="plain"),
            dict(text="7/4 个伐木工。", mark="plain"), dict(text="0/3 个采果工。", mark="plain"),
            dict(text="1/6 个羊倌。", mark="plain"), dict(text="研究织布机。", mark="plain"),
        ]), 716)
        snapshot = snapshot_from(observation(), (20, 25, 1))
        progress = task_progress(FAST_CASTLE, snapshot, [], panel=panel)
        lumber = progress["tasks"]["lumberjacks"]
        self.assertEqual((lumber["screen_current"], lumber["screen_target"], lumber["screen_checked"]), (7, 4, False))
        self.assertEqual(lumber["workers_observed_at_least"], 0)
        self.assertNotIn("lumberjacks", progress["remaining_tasks"])
        self.assertFalse(progress["tasks"]["first_boar"]["complete"])
        allowed = actions_for_tasks(FAST_CASTLE, progress["remaining_tasks"])
        self.assertEqual(matched_tasks(allowed, dict(action="gather", resource="hunt")), ["hunters"])
        self.assertEqual(matched_tasks(allowed, dict(action="gather", resource="berries")), ["foragers"])
        self.assertEqual(matched_tasks(allowed, dict(action="gather", resource="livestock")), ["shepherds"])
        self.assertEqual(matched_tasks(allowed, dict(action="research", technology="loom")), ["loom"])

    def test_installs_discoverable_lua_module(self):
        with TemporaryDirectory() as directory:
            module = install_view_module(directory)
            self.assertEqual(module.relative_to(directory), Path("aoe2_pilot_view/aoe2_pilot_view.main.lua"))
            self.assertIn("function Init()", module.read_text(encoding="utf-8"))
