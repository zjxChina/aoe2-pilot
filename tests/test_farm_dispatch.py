"""Offline tests for explicit worker-to-farm assignments and next-observation evidence."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import PACKET
from aoe2_pilot.adapters.aoe2.xs.observation.staffing_balance import staffing_change
from aoe2_pilot.adapters.aoe2.xs.observation.staffing_review import StaffingReview
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import farm_staffing_choices, preview_work_assignment
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import StepResult, decision_actions, run_farm_group
from aoe2_pilot.adapters.aoe2.xs.runtime.batch_preview import batch_preview
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from xs_fixtures import entity, sample


SIZE = (1616, 909)


def farm_scene(backend="xs"):
    farms = [dict(entity(ident, "farm", position=(x, 25, 0)), build_points=15, required_points=15,
                  hit_points=480, max_hit_points=480) for ident, x in ((40, 21), (41, 29), (42, 32))]
    rows = [entity(10, "town_center", position=(25, 25, 0)), *farms,
            entity(20, "wood", position=(26, 28, 0), wood=80),
            entity(30, position=(26, 28, 0), action=609, target=20),
            entity(31, position=(21, 25, 0), action=609, target=40),
            entity(32, position=(24, 24, 0))]
    return replace(sample(10, *rows), camera=(25, 25, 0), age=0, feudal_state=0,
                   farm_available=True, backend=backend)


def assign(actors, farms, **options):
    return dict(action="assign_farms", actors=actors, farms=farms, **options)


def preview(snapshot, *actions, staffing_plan=None):
    view = observe_turn(snapshot, Image.new("RGB", SIZE), [snapshot], set(snapshot.records("worker")), [],
                        feudal_trial=True, map_actions=True)
    context = describe_feudal_turn(view, [snapshot], (), (), {}, None, post_feudal=False)
    result = batch_preview(dict(actions=list(actions)), view, context, [snapshot], [], turn=1, site_reviews={},
                           staffing_plan=staffing_plan)
    assert result["sent_actions"] == 0
    return result["actions"]


class FarmDispatchTests(TestCase):
    def test_wrong_shape_or_repeated_pair_is_rejected_before_dispatch(self):
        execute = Mock()
        for request in (assign([], []), assign([30, 31], ["P41"]), assign([30, 30], [41, 42]),
                        assign([30, 31], [41, "P41"]), assign([30], ["W41"]), assign([30], [False]),
                        assign([30], [41], queue=True), assign([True], [41]), assign([30], [41], reassign="true"),
                        assign([30], [41], target=42), dict(action="assign_farms")):
            with self.subTest(request=request), self.assertRaises(ActionCheckError):
                run_farm_group(request, "1.1", 3, execute)
        execute.assert_not_called()

    def test_preserves_order_and_reports_unsent_pairs_or_stops_on_unknown(self):
        request = assign([30, 31, 32], ["P42", 41, 40], reassign=True)
        self.assertEqual(decision_actions(request, allow_batch=True), ((request,), ()))
        execute = Mock(side_effect=[StepResult("not_sent", "worker_unavailable"), StepResult("accepted")])
        result, rows = run_farm_group(request, "5.1", 2, execute)
        self.assertEqual(result.status, "partial")
        self.assertEqual([(r["actor"], r["farm"], r["status"]) for r in rows],
                         [(30, "P42", "not_sent"), (31, "P41", "accepted"), (32, "P40", "not_sent")])
        self.assertEqual(rows[-1]["reason_code"], "batch_budget_exceeded")
        self.assertEqual(execute.call_args.args, (dict(action="gather", actors=[31], target="P41",
                                                      resource="farm", reassign=True), "5.1.2"))
        execute = Mock(return_value=StepResult("unknown", "timeout", "receipt_unknown"))
        result, rows = run_farm_group(request, "5.1", 3, execute)
        self.assertEqual((execute.call_count, result.status, result.boundary), (1, "unknown", "receipt_unknown"))
        self.assertEqual([r["status"] for r in rows], ["unknown", "not_attempted", "not_attempted"])

    def test_preview_counts_only_ready_pairs_and_checks_live_jobs_on_both_backends(self):
        for backend in ("xs", "aoe2control"):
            with self.subTest(backend=backend):
                snapshot = farm_scene(backend)
                mixed, = preview(snapshot, assign([30, 31], ["P42", "P41"], reassign=True))
                self.assertEqual(mixed["status"], "ready_to_attempt")
                self.assertEqual(mixed["workforce_change"]["resource_worker_delta_if_applied"], dict(food=1, wood=-1))
                self.assertEqual([c["resolved"]["target"] for c in mixed["children"]], [42, 41])
                for request in (assign([30, 32], [41, 42]), assign([30, 32], [40, 42], reassign=True)):
                    row, = preview(snapshot, request)
                    self.assertEqual(row["status"], "partial_preview")
                    self.assertEqual([c["status"] for c in row["children"]], ["blocked", "ready_to_attempt"])
                    self.assertEqual(row["workforce_change"]["resource_worker_delta_if_applied"], dict(food=1))

    def test_group_shares_workers_farms_and_budget_with_regular_actions(self):
        snapshot = farm_scene()
        prior = dict(action="gather", actors=[32], target="P41")
        for request, reason in ((assign([30, 31], [41, 42], reassign=True), "batch_farm_conflict"),
                                (assign([32, 31], [42, 41], reassign=True), "batch_actor_conflict")):
            first, rest = preview(snapshot, prior, request)
            self.assertEqual(first["status"], "ready_to_attempt")
            self.assertEqual(rest["children"][0]["reason_code"], reason)
        group, later = preview(snapshot, assign([32, 30, 31], [41, 42, 40], reassign=True),
                               dict(action="train", target="T10"))
        self.assertEqual(group["children"][2]["reason_code"], "batch_budget_exceeded")
        self.assertEqual(later["status"], "ready_to_attempt")

    def test_verification_uses_matching_target_and_does_not_credit_an_unrelated_increase(self):
        before = dict(turn=9, idle_ids=[32], assigned_workers=dict(food=[31, 33], wood=[30]))
        prior_jobs = {30: dict(resource="wood"), 31: dict(resource="food", source_kind="farm", previous_source=40)}
        farm = dict(kind="farm", resource="food", source_status="farm_target_confirmed", source_id=41)
        order = dict(action="gather", resource="farm", actors=[31], turn=9, target=41, code=1)

        def check(worker, job, **fields):
            joined = 35 if worker == 31 or not job.get("resource") else worker
            allocation = dict(resources=dict(
                food=dict(worker_ids=[31, 33, 34, joined], worker_source_status={"target_depleted": [34]}),
                wood=dict(worker_ids=[] if joined == 30 else [30])))
            result = staffing_change(before, prior_jobs, allocation, {worker: job},
                                     [dict(order, actors=[worker], **fields)], 10, None)
            if result:
                self.assertEqual(result["resources"]["food"], dict(before=2, now=3, net=1, joined_ids=[joined]))
                return result["farm_orders"][0]["state"]

        self.assertEqual(check(31, farm), "farm_switch")
        self.assertEqual(check(30, farm), "new_food_worker")
        self.assertEqual(check(32, farm), "new_food_worker")
        self.assertEqual(check(39, farm), "previous_job_unknown")
        self.assertEqual(check(31, farm, work_reassignment=dict(previous_jobs=[
            dict(worker=31, resource="food", kind="berries", source_id=20)])), "food_source_change")
        for job in ({}, dict(farm, source_id=42), dict(farm, source_unconfirmed=True),
                    dict(farm, source_status="returning_to_dropoff")):
            self.assertEqual(check(30, job), "target_unconfirmed")
        self.assertIsNone(check(31, farm, code=-1))
        self.assertIsNone(check(31, farm, queue=True))
        self.assertIsNone(check(31, farm, turn=8))

    def test_depleted_target_and_last_delivery_match_the_assignment_count(self):
        state = farm_scene()
        request = dict(action="gather", actors=[30], resource="farm", target=41)
        for phase, role, delta in (("depleted", "target_depleted", 1), ("returning_to_dropoff", "food", 0)):
            jobs = {30: dict(resource="food", kind="berries", source_status="target_depleted", phase=phase)}
            choices = farm_staffing_choices({30: state.entities[30]}, jobs)
            self.assertEqual(choices[role]["food_workers_delta_if_assigned"], delta)
            projected = preview_work_assignment(request, state, jobs)
            self.assertEqual(projected["resource_worker_delta_if_applied"], dict(food=delta))

    def test_equal_headcount_can_hide_a_replacement_and_resume_preserves_ids(self):
        before = dict(turn=7, assigned_workers=dict(gold=[10, 11]))
        allocation = dict(resources=dict(gold=dict(worker_ids=[11, 13])))
        plan = dict(targets=dict(gold=2))
        restored = StaffingReview(json.loads(json.dumps(dict(previous=before, staffing_plan=plan))))
        after = staffing_change(restored.previous, restored.jobs, allocation, {}, [], 8, restored.staffing_plan)
        self.assertEqual(after["resources"]["gold"], dict(before=2, now=2, net=0, joined_ids=[13], left_ids=[10]))
        self.assertIsNone(staffing_change(dict(turn=7), {}, allocation, {}, [], 8, plan))

    def run_proposal(self, first, proposal, *, preflight_entities=None):
        history, sent = [], []
        collector = Mock(token=42)

        def report_view(**_):
            state = history[-1] if history else first
            state = replace(state, game_s=state.game_s + bool(history), view_scope="full")
            history.append(state)
            return state

        def mailbox(_path, data):
            _, _, seq, verb, target, count, actor, *_ = PACKET.unpack(data)
            self.assertEqual(count, 1)
            sent.append((actor, target))
            state = history[-1]
            receipt = dict(sequence=seq, verb=verb, code=1, target=target, game_s=state.game_s,
                           food_before=state.food, wood_before=state.wood)
            entities = dict(state.entities)
            # Only the farmer switches. The lumberjack has a receipt but no new observed work yet.
            if actor == 31:
                entities[actor] = dict(entities[actor], target=target)
            history.append(replace(state, receipt=receipt, entities=entities))

        def wait(predicate, **_):
            state = history[-1]
            if not predicate(state):
                state = replace(state, game_s=state.game_s + 1, receipt=None, view_scope="compact")
                if preflight_entities is not None:
                    state = replace(state, entities=preflight_entities)
                self.assertTrue(predicate(state))
                history.append(state)
            return state

        collector.request_view.side_effect = report_view
        collector.samples.side_effect = lambda: history or [first]
        collector.wait.side_effect = wait
        model = Mock()
        model.ask.side_effect = [dict(action="preview_batch", actions=proposal.get("actions", [proposal])),
                                 dict(proposal, staffing_targets=dict(food=3, wood=0, gold=0, stone=0)),
                                 dict(action="observe")]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=SIZE, foreground=True)
        capture = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", SIZE), None, None, None,
                   SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=capture),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish", side_effect=mailbox)):
            resolver.return_value.resolve.return_value = window
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=output, profile=output,
                                   turns=2, max_model_requests=3, model_seconds=4, map="arena")
            result = play(args, collector, model, first, time.monotonic() + 30, initial=set(first.records("worker")))
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(model.ask.call_count, 3)
        return sent, result, events, model.ask.call_args.kwargs["prompt"]

    def test_runner_sends_only_explicit_pairs_and_checks_actual_work_on_the_next_turn(self):
        sent, result, events, prompt = self.run_proposal(farm_scene(), assign([30, 31], [41, "P42"], reassign=True))
        self.assertEqual(sent, [(30, 41), (31, 42)])
        self.assertEqual([r["action"] for r in result["commands"]], ["gather", "gather"])
        receipt = next(r for r in events if r.get("reason_code") == "farm_assignment_accepted")
        pairs = receipt["details"]["farm_assignment_results"]
        self.assertEqual([(p["actor"], p["farm"], p["status"], p["sequence"]) for p in pairs],
                         [(30, "P41", "accepted", 1), (31, "P42", "accepted", 2)])
        self.assertNotIn('"staffing_check"', prompt)
        self.assertIn("farm_assignment_results", prompt)
        comparison = json.loads(next(s.split("：", 1)[1] for s in prompt.splitlines() if s.startswith("资源与岗位对照：")))
        self.assertEqual(comparison["staffing_plan"]["resources"]["food"]["gap"], 2)
        change = comparison["staffing_change"]
        self.assertEqual(change["resources"]["food"], dict(before=1, now=1, net=0))
        self.assertEqual([o["state"] for o in change["farm_orders"]], ["target_unconfirmed", "farm_switch"])

    def test_rejected_farmer_pair_reaches_next_prompt_without_blocking_an_independent_job(self):
        first = farm_scene()
        first.entities[43] = dict(first.entities[40], id=43, position=(21, 29, 0))
        first.entities[33] = entity(33, position=(21, 29, 0), action=609, target=43)
        invalid = dict(action="gather", actors=[31, 33], resource="food", target="P40", reassign=True)
        proposal = dict(action="batch", actions=[invalid, assign([30], ["P41"], reassign=True)])
        sent, _, events, prompt = self.run_proposal(first, proposal)
        self.assertEqual(sent, [(30, 41)])
        blocked = next(row for row in events if row.get("reason_code") == "farm_worker_count")
        self.assertEqual(blocked["delivery"], "not_sent")
        check = blocked["details"]["staffing_check"]
        self.assertEqual((check["target_workers"], check["assigned"], check["gap"]), (3, 2, 1))
        self.assertEqual(check["new_workers_if_each_assigned"], 0)
        self.assertEqual([w["change"] for w in check["selected"]], ["same_farm", "farm_switch"])
        self.assertEqual(check["requested_farm"], dict(target="P40", state="occupied", workers=[31]))
        self.assertEqual(set(check["options"]["open_farm_ids"]), {"P41", "P42"})
        summary = json.loads(prompt.split("近期行动简报\n", 1)[1].splitlines()[0])
        followup = next(row["staffing_check"] for row in summary if row.get("reason_code") == "farm_worker_count")
        self.assertEqual(followup["selected"], check["selected"])
        self.assertGreater(followup["options"]["game_s"], check["game_s"])
        self.assertEqual(followup["options"]["open_farm_ids"], ["P42"])
        self.assertEqual(followup["options"]["available_by_job"], {"idle": 1})
        self.assertIn("assign_farms", followup["options"]["tool"])

    def test_rejection_does_not_invent_a_goal_or_override_live_and_batch_conflicts(self):
        first = farm_scene()
        prior = dict(action="gather", actors=[32], target="P41")
        other = assign([30, 31], [41, 42], reassign=True)
        _, group = preview(first, prior, other)
        bad, good = group["children"]
        self.assertEqual(bad["reason_code"], "batch_farm_conflict")
        check = bad["details"]["staffing_check"]
        self.assertNotIn("target_workers", check)
        self.assertEqual(check["options"]["open_farm_ids"], ["P42"])
        self.assertEqual(check["options"]["available_by_job"], {"wood": 1})
        self.assertEqual(good["status"], "ready_to_attempt")
        unknown, = preview(first, assign([999], [41]))
        failed = unknown["children"][0]["details"]["staffing_check"]
        self.assertNotIn("new_workers_if_each_assigned", failed)
        self.assertEqual(failed["selected"], [dict(id=999, job="unavailable")])
        occupied, = preview(first, dict(action="assign_farm", actor=32, target="P40"))
        self.assertEqual(occupied["details"]["farm"]["workers"], [31])
        self.assertEqual(occupied["details"]["staffing_check"]["selected"], [dict(id=32, job="idle")])

    def test_new_occupant_during_preflight_removes_the_farm_and_worker_from_options(self):
        first = farm_scene()
        current = dict(first.entities)
        current[32] = dict(current[32], action=609, target=41)
        proposal = dict(action="gather", actors=[30], target="P41", reassign=True)
        sent, _, events, _ = self.run_proposal(first, proposal, preflight_entities=current)
        self.assertEqual(sent, [])
        blocked = next(row for row in events if row.get("reason_code") == "farm_occupied")
        self.assertEqual(blocked["stage"], "preflight")
        self.assertEqual(blocked["details"]["farm"]["workers"], [32])
        check = blocked["details"]["staffing_check"]
        self.assertEqual(check["requested_farm"]["state"], "open")
        self.assertEqual(check["options"]["open_farm_ids"], ["P42"])
        self.assertEqual(check["options"]["available_by_job"], {"wood": 1})

    def test_rejected_gather_uses_the_resolved_resource_and_only_the_model_goal(self):
        plan = dict(set_turn=1, targets=dict(food=3, wood=1, gold=1, stone=0))
        for tag, stock, kind in (("W", "wood", "wood"), ("G", "gold", "gold"), ("S", "stone", "stone"),
                                 ("B", "food", "berries")):
            first = farm_scene()
            first.entities[44] = entity(44, kind, position=(26, 28, 0), wood=100, food=100)
            row, = preview(first, dict(action="gather", actors=[31], target=tag+"44"), staffing_plan=plan)
            self.assertEqual(row["status"], "blocked")
            check = row["details"]["staffing_check"]
            self.assertEqual((check["resource"], check["target_workers"]), (stock, plan["targets"][stock]))
            self.assertEqual(check["new_workers_if_each_assigned"], int(stock != "food"))
            if stock != "food":
                self.assertNotIn("open_farm_ids", check["options"])
