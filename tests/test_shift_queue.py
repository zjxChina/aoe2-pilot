from dataclasses import replace
from types import SimpleNamespace
import time
from unittest import TestCase
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError, action_feedback_entry
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts, validate_action
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import acknowledged_command, command_from
from aoe2_pilot.adapters.aoe2.xs.actions.unit_orders import parse_unit_order, worker_stop_result
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import (
    END, MAGIC, PACKET, QUEUE_BUILD, QUEUE_GATHER, QUEUE_GATHER_ATTEMPTED, QUEUE_WORKER_MOVE,
    WORKER_MOVE, WORKER_MOVE_REASSIGN, WORKER_STOP, encode_command,
)
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import action_facts, action_records, observed_action_feedback
from aoe2_pilot.adapters.aoe2.xs.observation.staffing_review import accepted_dispatches
from aoe2_pilot.adapters.aoe2.xs.observation.task_observation import task_instructions
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import queued_gather_requests, recent_worker_queue_requests
from aoe2_pilot.adapters.aoe2.xs.trials.placement_feedback import placement_history
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import StepResult, decision_actions, run_batch
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import opening_instructions
from aoe2_pilot.adapters.aoe2.xs.trials.task_profiles import TASK_PROFILES
from xs_fixtures import entity, sample


class ShiftQueueTests(TestCase):
    def setUp(self):
        self.worker = entity(11, position=(5, 5, 0))
        self.tree = entity(20, "wood", wood=100, position=(44, 40, 0))
        self.foundation = dict(entity(30, "house", position=(42, 40, 0)), build_points=0, required_points=25)
        self.build = dict(action="build", building="house", action_id="8.1", actors=[11], point=[42, 40], game_s=51)
        self.request = dict(action="gather", actors=[11], target="W20", queue=True, depends_on=[1])
        self.observed = replace(sample(50, self.worker, self.tree), view_scope="full")
        builder = dict(self.worker, action=602, order=702, target=30)
        self.current = replace(sample(52, builder, self.tree, self.foundation), view_scope="focused")
        self.decision = parse_decision(self.request, self.observed.entities, feudal=True, map_actions=True)

    def preflight(self, current):
        collector = Mock()
        collector.samples.return_value = [self.observed, current]
        collector.request_view.return_value = current
        build = check_batch_conflicts(self.decision, [self.build], depends_on=["8.1"])
        result = validate_action(self.decision, SimpleNamespace(snapshot=self.observed), collector,
                                 time.monotonic() + 5, queue_predecessor=build)
        self.assertEqual(collector.request_view.call_args.kwargs["target"], 20)
        return result

    def test_both_opening_modes_tell_the_model_how_to_queue_gather(self):
        for instructions in (opening_instructions(), task_instructions(TASK_PROFILES["early-economy"])):
            self.assertIn('"action":"batch","actions":[{"action":"build","building":"house"', instructions)
            self.assertIn('"target":你已选定的本轮可采资源编号,"queue":true,"depends_on":[1]', instructions)
            self.assertIn("资源建筑完工后，建造者通常会自行采集附近对应资源。", instructions)
            self.assertIn("queued_gather_requests", instructions)
            self.assertIn("省略 depends_on 和 reassign，可单独提交或放进批次", instructions)

    def test_appends_berries_after_each_selected_workers_current_source(self):
        sheep, berries = entity(40, "livestock", food=30), entity(41, "berries", food=90)
        workers = [entity(actor, target=40, action=609) for actor in (11, 12)]
        observed = sample(50, *workers, sheep, berries)
        # A focused destination read need not include the original sheep.
        current = sample(51, *workers, berries)
        request = dict(action="gather", actors=[11, 12], target="B41", queue=True)
        self.assertEqual(decision_actions(request, allow_batch=True), ((request,), ()))
        execute = Mock(return_value=StepResult("accepted"))
        run_batch([request], 8, execute, Mock())
        execute.assert_called_once_with(request, "8.1")

        decision = parse_decision(request, observed.entities, feudal=True, map_actions=True)
        decision["action_id"] = "8.1"
        self.assertIsNone(check_batch_conflicts(decision, []))
        verb = command_from(decision, observed, current)
        self.assertEqual(decision["queue_after_targets"], {"11": 40, "12": 40})
        self.assertEqual(PACKET.unpack(encode_command(42, 1, verb, decision)),
                         (MAGIC, 42, 1, QUEUE_GATHER, 41, 2, 11, 12, -1, -1, -1, -1, END))
        receipt = dict(sequence=1, verb=verb, target=41, code=QUEUE_GATHER_ATTEMPTED, game_s=51)
        command, result = acknowledged_command(decision, replace(current, receipt=receipt), 8, [])
        feedback = action_feedback_entry(8, "frame-8", observed, request, action_facts, action_id="8.1", **result)
        self.assertEqual([row["queue_after_target"] for row in recent_worker_queue_requests(current, [command])], [40, 40])
        pending = observed_action_feedback(SimpleNamespace(snapshot=current), None, [command], [feedback])[0]
        self.assertNotIn("observed_effect", pending)
        resumed = sample(60, *(dict(worker, target=41) for worker in workers), berries)
        effect = observed_action_feedback(SimpleNamespace(snapshot=resumed), None, [command], [feedback])[0]
        self.assertEqual(effect["observed_effect"]["workers_matching_target"], [11, 12])

    def test_existing_gather_append_rechecks_the_source_and_deduplicates_requests(self):
        sheep, berries = entity(40, "livestock", food=25), entity(41, "berries", food=90)
        shepherd = entity(11, target=40, action=609)
        observed = sample(50, shepherd, sheep, berries)
        request = dict(action="gather", actors=[11], target="B41", queue=True)
        decision = parse_decision(request, observed.entities, feudal=True, map_actions=True)
        queued = dict(decision, queue_after_targets={"11": 40}, game_s=50, action_id="7.1")
        cases = (
            (sample(51, self.worker, sheep, berries), [], "queue_current_work_changed"),
            (sample(51, shepherd, dict(sheep, food=0), berries), [], "queue_current_work_changed"),
            (sample(51, shepherd, sheep, berries), [queued], "gather_already_queued"),
        )
        for current, orders, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ActionCheckError) as error:
                    command_from(decision.copy(), observed, current, commands=orders)
                self.assertEqual(error.exception.reason_code, reason)
        with self.assertRaises(ActionCheckError) as error:
            command_from(decision, sample(50, self.worker, sheep, berries), observed)
        self.assertEqual(error.exception.reason_code, "queue_current_work_unconfirmed")

    def test_valid_construction_queues_using_its_foundation_and_keeps_one_actor(self):
        verb, _ = self.preflight(self.current)
        self.assertEqual((verb, self.decision["queue_after"], self.decision["queue_foundation_id"]), (QUEUE_GATHER, "8.1", 30))
        packet = encode_command(42, 2, verb, self.decision)
        self.assertEqual(PACKET.unpack(packet), (MAGIC, 42, 2, QUEUE_GATHER, 20, 1, 11, 30, -1, -1, -1, -1, END))
        with self.assertRaises(ValueError):
            encode_command(42, 2, 5, self.decision)

    def test_anchor_must_match_unfinished_work_and_the_resource_must_remain_available(self):
        for current in (
            sample(52, self.worker, self.tree),
            replace(self.current, entities={**self.current.entities, 30: dict(self.foundation, build_points=25)}),
            replace(self.current, entities={**self.current.entities, 30: dict(self.foundation, position=(7, 7, 0))}),
        ):
            with self.subTest(current=current):
                with self.assertRaises(ActionCheckError) as error:
                    self.preflight(current)
                self.assertEqual(error.exception.reason_code, "queue_construction_unconfirmed")
        depleted = replace(self.current, entities={**self.current.entities, 20: dict(self.tree, wood=0)})
        with self.assertRaises(ActionCheckError) as error:
            self.preflight(depleted)
        self.assertEqual(error.exception.reason_code, "resource_depleted")

    def test_only_the_linked_build_exempts_a_worker_from_the_batch_conflict(self):
        without_queue = {key: value for key, value in self.decision.items() if key != "queue"}
        cases = (
            (without_queue, [self.build], ["8.1"], "batch_actor_conflict"),
            (self.decision, [self.build], ["8.2"], "queue_build_required"),
            (self.decision, [dict(self.build, actors=[12])], ["8.1"], "queue_build_required"),
            (self.decision, [self.build, self.decision], ["8.1"], "batch_actor_conflict"),
        )
        for decision, sent, dependencies, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ActionCheckError) as error:
                    check_batch_conflicts(decision, sent, depends_on=dependencies)
                self.assertEqual(error.exception.reason_code, reason)
        for request in (dict(self.request, actors=[11, 12]), dict(self.request, reassign=True)):
            with self.assertRaises(ActionCheckError) as error:
                parse_decision(request, self.observed.entities, feudal=True, map_actions=True)
            self.assertEqual(error.exception.reason_code, "invalid_queue_gather")

    def test_linked_gather_is_skipped_when_build_fails_and_queue_requires_a_dependency(self):
        execute = Mock(return_value=StepResult("not_sent", "building_footprint_occupied"))
        build = dict(action="build", building="house", actors=[11])
        skipped = Mock()
        result = run_batch([build, self.request, dict(self.request, depends_on=[])], 8, execute, skipped)
        execute.assert_called_once_with(build, "8.1")
        self.assertEqual(result[2].reason_code, "batch_dependency_unmet")
        self.assertEqual(result[3].reason_code, "invalid_batch_action")
        with self.assertRaisesRegex(ValueError, "queue:true"):
            decision_actions(dict(self.request, depends_on=[]), allow_batch=True)

    def test_shift_to_a_different_worker_reports_the_wrong_dependency(self):
        build = dict(action="build", building="lumber_camp", actors=[12], site="forest-20")
        queued_gather = dict(self.request, reassign=True)
        independent = dict(action="gather", actors=[13], target="W20")
        for first in (StepResult("not_sent", "site_resources_unconfirmed"), StepResult("accepted")):
            with self.subTest(first=first):
                execute = Mock(side_effect=[first, StepResult("accepted")])
                skipped = Mock()
                results = run_batch([build, queued_gather, independent], 34, execute, skipped)
                self.assertEqual([entry.args for entry in execute.call_args_list], [(build, "34.1"), (independent, "34.3")])
                self.assertEqual(results[2], StepResult("not_sent", "invalid_batch_action"))
                self.assertEqual(skipped.call_args.args, (queued_gather, "34.2", "invalid_batch_action"))
                error = skipped.call_args.kwargs["validation_error"]
                self.assertIn("第 1 项没有指定村民 11", error)
                self.assertIn("省略 queue 和 depends_on", error)

    def test_queue_receipt_is_separate_from_observed_work(self):
        self.decision["action_id"] = "8.2"
        self.preflight(self.current)
        at_receipt = replace(self.current, receipt=dict(sequence=2, verb=QUEUE_GATHER, target=20,
                                                        code=QUEUE_GATHER_ATTEMPTED, game_s=52))
        command, outcome = acknowledged_command(self.decision, at_receipt, 8, [self.build])
        feedback = action_feedback_entry(8, "frame-8", self.observed, self.request, action_facts,
                                         action_id="8.2", **outcome)
        self.assertEqual(feedback["reason_code"], "queued_gather_attempted")
        self.assertEqual(feedback["awaiting_evidence"], "awaiting_queued_work")
        self.assertEqual(feedback["applied_parameters"]["queue_foundation_id"], 30)

        current = replace(self.current, game_s=53)
        orders = [self.build, command]
        requests = queued_gather_requests(current, orders)
        self.assertEqual(requests, [dict(actor=11, target=20, resource="wood", action_id="8.2",
                                         queue_after="8.1", foundation_id=30)])
        view = SimpleNamespace(snapshot=current)
        before = action_records(orders, observed_action_feedback(view, None, orders, [feedback]))[-1]
        self.assertNotIn("observed", before)
        self.assertEqual(list(accepted_dispatches([before], 8, 9)), [])

        work = sample(70, dict(self.worker, target=20, action=607), self.tree, dict(self.foundation, build_points=25))
        after = action_records(orders, observed_action_feedback(SimpleNamespace(snapshot=work), None, orders, [feedback]))[-1]
        self.assertEqual(after["observed"]["workers_matching_target"], [11])
        self.assertEqual(list(accepted_dispatches([after], 8, 9)), [(8, "wood", [11])])
        self.assertEqual(queued_gather_requests(work, orders), [])
        replaced = dict(action="gather", target=21, actors=[11], game_s=53)
        self.assertEqual(queued_gather_requests(current, [*orders, replaced]), [])

    def test_worker_move_then_queued_house_then_gather_preserves_the_chain(self):
        center = entity(10, "town_center", position=(23, 24, 0))
        worker = entity(11, position=(23, 22, 0))
        tree = entity(20, "wood", position=(32, 22, 0), wood=90)
        observed = replace(sample(50, center, worker, tree), camera=(26, 23, 0), view_scope="full")
        moving = dict(worker, action=610, order=710)
        current = replace(observed, game_s=51, entities={10: center, 11: moving, 20: tree})
        view = SimpleNamespace(snapshot=observed, capture_size=(1616, 909))
        collector = Mock()
        collector.samples.return_value = [observed, replace(observed, game_s=51)]
        collector.request_view.return_value = current
        move = parse_unit_order(dict(action="move", point=[29, 22], actors=[11]), observed)
        self.assertEqual(validate_action(move, view, collector, time.monotonic() + 2)[0], WORKER_MOVE)
        self.assertEqual(PACKET.unpack(encode_command(42, 1, WORKER_MOVE, move))[3:12],
                         (WORKER_MOVE, -1, 1, 11, -1, -1, -1, 29000, 22000))
        collector.samples.return_value = [observed, current]
        first = dict(move, game_s=51, action_id="8.1", sequence=1)
        build = parse_decision(dict(action="build", building="house", actors=[11], point=[31, 22], queue=True),
                               observed.entities, feudal=True, map_actions=True)
        prior = check_batch_conflicts(build, [first], depends_on=["8.1"])
        self.assertEqual(validate_action(build, view, collector, time.monotonic() + 2, queue_predecessor=prior)[0], QUEUE_BUILD)
        self.assertEqual(PACKET.unpack(encode_command(42, 2, QUEUE_BUILD, build))[3:12],
                         (QUEUE_BUILD, 70, 1, 11, 31000, 22000, -1, -1, -1))
        second = dict(build, game_s=51, action_id="8.2", sequence=2)
        gather = parse_decision(dict(action="gather", actors=[11], target="W20", queue=True), observed.entities,
                                feudal=True, map_actions=True)
        prior = check_batch_conflicts(gather, [first, second], depends_on=["8.2"])
        self.assertEqual(validate_action(gather, view, collector, time.monotonic() + 2, queue_predecessor=prior)[0], QUEUE_GATHER)
        self.assertEqual(PACKET.unpack(encode_command(42, 3, QUEUE_GATHER, gather))[3:12],
                         (QUEUE_GATHER, 20, 1, 11, -1, -1, -1, -1, -1))
        self.assertEqual((second["queue_after"], gather["queue_after"]), ("8.1", "8.2"))

        still_moving = replace(current, game_s=75)
        self.assertEqual(placement_history(still_moving, [observed, current], [first, second])[0]["state"], "sent_pending")
        stop = parse_unit_order(dict(action="stop", actors=[11]), still_moving)
        self.assertEqual(validate_action(stop, view, collector, time.monotonic() + 2)[0], WORKER_STOP)
        self.assertEqual(worker_stop_result(stop, still_moving)["state"], "stop_unconfirmed")
        stopped = replace(still_moving, game_s=76, entities={10: center, 11: worker, 20: tree})
        self.assertEqual(worker_stop_result(stop, stopped)["stopped_ids"], [11])
        latest = dict(stop, game_s=75, sequence=4)
        self.assertEqual(recent_worker_queue_requests(stopped, [first, second, latest]), [])
        self.assertEqual(placement_history(stopped, [observed, current], [first, second, latest])[0]["state"], "no_foundation_seen")

    def test_worker_move_requires_reassign_or_shift_for_a_busy_villager(self):
        collector = Mock()
        collector.samples.return_value = [self.current]
        snapshot = replace(self.current, camera=(42, 40, 0))
        later = replace(snapshot, game_s=53)
        collector.samples.return_value = [later]
        view = SimpleNamespace(snapshot=snapshot, capture_size=(1616, 909))
        request = dict(action="move", actors=[11], point=[45, 40])
        with self.assertRaises(ActionCheckError) as busy:
            validate_action(parse_unit_order(request, snapshot), view, collector, time.monotonic() + 2)
        self.assertEqual(busy.exception.reason_code, "worker_unavailable")
        immediate = parse_unit_order(dict(request, reassign=True), snapshot)
        self.assertEqual(validate_action(immediate, view, collector, time.monotonic() + 2)[0], WORKER_MOVE_REASSIGN)
        queued = parse_unit_order(dict(request, queue=True), snapshot)
        predecessor = check_batch_conflicts(queued, [self.build], depends_on=["8.1"])
        self.assertEqual(validate_action(queued, view, collector, time.monotonic() + 2, queue_predecessor=predecessor)[0],
                         QUEUE_WORKER_MOVE)
        self.assertEqual(PACKET.unpack(encode_command(42, 3, QUEUE_WORKER_MOVE, queued))[6:12],
                         (11, 30, -1, -1, 45000, 40000))
