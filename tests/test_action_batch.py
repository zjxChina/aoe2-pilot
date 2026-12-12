from collections import deque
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
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts, require_market_review
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.building_space import footprint_bounds, footprint_tiles
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import FOUNDATION_ORDER_ATTEMPTED, PACKET, command_verb
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import (
    pending_item_view, review_pending_items, settle_pending_actions, update_pending_items,
)
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production
from aoe2_pilot.adapters.aoe2.xs.observation.work_continuity import recent_resource_reassignments
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import StepResult, decision_actions, linked_step_outcomes, run_batch, run_farm_group
from aoe2_pilot.adapters.aoe2.xs.runtime.runner import play
from xs_fixtures import entity, sample


class ActionBatchTests(TestCase):
    def test_runner_checks_each_short_queue_receipt_before_sending_independent_opening_actions(self):
        first = replace(sample(10, entity(10, "town_center", position=(25, 25, 0)),
                               dict(entity(51, "house", position=(25, 19, 0)), build_points=0, required_points=25,
                                    hit_points=1, max_hit_points=550),
                               entity(61, "livestock", position=(22, 25, 0), food=100),
                               *(entity(actor, position=(24, 25, 0)) for actor in (30, 31, 32)), food=150),
                        camera=(25, 25, 0), age=0, feudal_state=0, population=4, cap=5, created=3)
        actions = [dict(action="production", operation="train", item="villager", target="T10", count=3),
                   dict(action="continue_build", target="H51", actors=[30]),
                   dict(action="gather", resource="livestock", target="F61", actors=[31, 32])]
        size = (1616, 909)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=size, foreground=True)
        capture = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", size), None, None, None,
                   SimpleNamespace(window=window))
        training = command_verb("train")
        building = command_verb("continue_build")
        gathering = command_verb("gather")
        cases = ((2, "accepted", [training, training, training, building, gathering]),
                 (3, "partial", [training, training, building, gathering]),
                 (None, "unknown", [training, training]))
        for second_receipt, expected, expected_verbs in cases:
            with self.subTest(second_receipt=second_receipt):
                reports = [first]
                requests = []
                checked_sequences = []
                collector = Mock(token=42)

                def report_view(**_):
                    view = replace(reports[-1], game_s=reports[-1].game_s + 1, view_scope="full")
                    reports.append(view)
                    return view

                def publish(_path, packet):
                    _, _, sequence, verb, target, *_ = PACKET.unpack(packet)
                    self.assertEqual(len(checked_sequences), len(requests))
                    requests.append(verb)
                    code = {training: 2, building: FOUNDATION_ORDER_ATTEMPTED, gathering: 1}[verb]
                    if verb == training and len(requests) == 2:
                        code = second_receipt
                    if code is None:
                        return
                    state = reports[-1]
                    reports.append(replace(state, food=state.food - (50 if code == 2 else 0),
                                           receipt=dict(sequence=sequence, verb=verb, code=code, target=target,
                                                        game_s=state.game_s, food_before=state.food)))

                def wait(predicate, **_):
                    current = reports[-1]
                    if len(checked_sequences) != len(requests):
                        if not predicate(current):
                            raise TimeoutError("receipt unavailable")
                        checked_sequences.append(current.receipt["sequence"])
                        return current
                    current = replace(current, game_s=current.game_s + 1, receipt=None, view_scope="compact")
                    self.assertTrue(predicate(current))
                    reports.append(current)
                    return current

                collector.request_view.side_effect = report_view
                collector.samples.side_effect = lambda: reports
                collector.wait.side_effect = wait
                model = Mock()
                model.ask.return_value = dict(action="batch", actions=actions)
                with (TemporaryDirectory() as tmp,
                      patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=capture),
                      patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
                      patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish", side_effect=publish)):
                    resolver.return_value.resolve.return_value = window
                    output = Path(tmp)
                    args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=output, profile=output,
                                           turns=1, max_model_requests=1, model_seconds=4, map="arena")
                    result = play(args, collector, model, first, time.monotonic() + 30, initial={30, 31, 32})
                    self.assertTrue((output / "actions.jsonl").exists(), result["status"])
                    journal = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(requests, expected_verbs)
                report = next(row for row in journal if "training_orders" in row.get("details", {}))
                self.assertEqual(report["status"], expected)
                orders = report["details"]["training_orders"]
                self.assertEqual(orders[0]["sequence"], checked_sequences[0])
                if second_receipt is not None:
                    self.assertEqual(orders[1]["receipt_code"], second_receipt)
                self.assertEqual(orders[2]["status"], "accepted" if expected == "accepted" else "not_attempted")
                production = town_center_production(reports[-1], reports, result["commands"])
                self.assertEqual(production["accepted_pending_birth_at_least"], 3 if expected == "accepted" else 1)

    def test_pending_scout_plan_uses_only_its_linked_dispatch(self):
        plan_text = "派斥候向浆果点补视野"
        ident = "todo-30-1"
        planned = dict(status="active", purpose="接续食物", next_step=plan_text, site="berries-31")
        move = dict(action="move", actors=[50], point=[25, 32])
        sent = dict(action="scout", target=50, point=move["point"], turn=35, game_s=365,
                    sequence=22, action_id="35.1", code=13)
        other_order = {sent["action_id"]: recent_action_summary([sent], [])[0]}
        view = pending_item_view(planned, (), linked_actions=other_order)
        self.assertEqual(view["next_step"], plan_text)
        self.assertIsNone(view["last_action"])

        answer = dict(move, pending_items=[dict(id=ident, status="active", action_step=1)])
        items, updates = update_pending_items(answer, {ident: planned}, (), 35)
        rejected = StepResult("not_sent", "view_changed")
        failed = settle_pending_actions(items, linked_step_outcomes(updates, 35, {1: rejected}))
        self.assertEqual(pending_item_view(failed[ident], ())["last_action"]["delivery"], "not_sent")
        accepted = settle_pending_actions(items, linked_step_outcomes(updates, 35, {1: StepResult("accepted")}),
                                           commands=[sent])
        view = pending_item_view(accepted[ident], (), linked_actions=other_order)
        self.assertEqual(view["next_step"], plan_text)
        self.assertEqual((view["last_action"]["action"], view["last_action"]["status"], view["last_action"]["delivery"],
                          view["last_action"]["sequence"], view["last_action"]["target"], view["last_action"]["point"]),
                         ("scout", "accepted", "sent", 22, 50, [25, 32]))

    def test_extra_market_requires_an_explicit_purpose_even_if_site_is_confirmed(self):
        market = dict(entity(51, "market", position=(23, 24, 0)), build_points=60, required_points=60)
        worker = entity(31)
        first = sample(10, worker)
        existing = sample(11, worker, market)
        request = dict(action="build", building="market", actors=[31], point=[30, 34],
                       accept_site_tradeoff=True, reason="市场换金")
        order = parse_decision(request, existing.entities, map_actions=True, feudal=True)
        require_market_review(order, first, ())
        pending = dict(building="market", state="sent_pending", point=[23, 24])
        for snapshot, placements, expected in ((existing, (), {"tag": "K51", "tile": [23, 24], "state": "completed"}),
                                               (first, (pending,), {"tile": [23, 24], "state": "sent_pending"})):
            with self.subTest(expected=expected):
                with self.assertRaises(ActionCheckError) as blocked:
                    require_market_review(order, snapshot, placements)
                self.assertEqual(blocked.exception.reason_code, "market_already_planned")
                self.assertEqual(blocked.exception.details["existing_markets"], [expected])
                self.assertFalse(blocked.exception.details["market_trade_supported"])
        extra = parse_decision(dict(request, additional_market_purpose="封住外墙缺口"), existing.entities,
                               map_actions=True, feudal=True)
        require_market_review(extra, existing, ())

        underway = sample(11, worker, dict(market, build_points=12))
        continuation = parse_decision(dict(action="continue_build", target=51, actors=[31]), underway.entities,
                                      map_actions=True, feudal=True)
        require_market_review(continuation, underway, ())

    def test_batch_order_and_observation_boundary(self):
        answers = [dict(action="gather"), dict(action="camera"), dict(action="build")]
        actions, deferred = decision_actions(dict(action="batch", actions=answers), allow_batch=True)
        self.assertEqual(deferred, ())
        execute = Mock(side_effect=[StepResult("accepted"), StepResult("accepted")])
        skipped = Mock()
        results = run_batch(actions, 171, execute, skipped)
        self.assertEqual([call.args for call in execute.call_args_list],
                         list(zip(answers[:2], ["171.1", "171.2"])))
        self.assertEqual(results[3], StepResult("not_attempted", "camera_requires_new_view"))
        skipped.assert_called_once_with(answers[2], "171.3", "camera_requires_new_view")
        for bad in ([], {}, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decision_actions(dict(action="batch", actions=bad), allow_batch=True)
        self.assertEqual(decision_actions(answers[0], allow_batch=True), ((answers[0],), ()))

    def test_bad_batch_items_keep_their_ids_and_only_skip_dependent_steps(self):
        dependent = dict(action="build", depends_on=[1])
        train = dict(action="train")
        for invalid in (None, dict(action=[]), dict(action="observe"), dict(action="cancel_villager")):
            with self.subTest(invalid=invalid):
                actions, _ = decision_actions(dict(action="batch", actions=[invalid, dependent, train]),
                                              allow_batch=True)
                execute = Mock(return_value=StepResult("accepted"))
                skipped = Mock()
                run_batch(actions, 21, execute, skipped)
                execute.assert_called_once_with(train, "21.3")
                invalid_step, dependent_step = skipped.call_args_list
                self.assertEqual(invalid_step.args, (invalid, "21.1", "invalid_batch_action"))
                self.assertTrue(invalid_step.kwargs["validation_error"])
                self.assertEqual(dependent_step.args, (dependent, "21.2", "batch_dependency_unmet"))
                self.assertEqual(dependent_step.kwargs["dependencies"],
                                 [dict(action_id="21.1", status="not_sent", reason_code="invalid_batch_action")])

    def test_batch_budget_preserves_order_and_defers_the_rest(self):
        first = [dict(action="build", building="farm"), dict(action="build", building="farm"),
                 dict(action="build", building="mining_camp")]
        rest = [dict(action="gather", target="G27326"), None]
        actions, deferred = decision_actions(dict(action="batch", actions=[*first, *rest]), allow_batch=True)
        self.assertEqual(actions, tuple(first))
        self.assertEqual(deferred, tuple(rest))
        execute = Mock(return_value=StepResult("accepted"))
        skipped = Mock()
        results = run_batch(actions, 122, execute, skipped)
        self.assertEqual([call.args for call in execute.call_args_list],
                         list(zip(first, ["122.1", "122.2", "122.3"])))
        skipped.assert_not_called()
        outcomes = linked_step_outcomes([dict(action_step=3), dict(action_step=4), dict(action_step=99)],
                                        122, results, overflow=len(deferred))
        self.assertEqual(outcomes, {
            "122.3": dict(status="accepted", delivery="sent", receipt_status="accepted", reason_code=None),
            "122.4": dict(status="not_sent", delivery="not_sent", receipt_status="not_applicable",
                          reason_code="batch_budget_exceeded"),
            "122.99": dict(status="not_sent", delivery="not_sent", receipt_status="not_applicable",
                           reason_code="action_step_missing"),
        })

        camera = dict(action="camera")
        actions, deferred = decision_actions(dict(action="batch", actions=[*first[:2], camera, *rest]),
                                            allow_batch=True)
        self.assertEqual(actions[-1], camera)
        self.assertEqual(deferred, tuple(rest))

    def test_uncertain_receipt_leaves_remaining_steps_unattempted(self):
        actions = [dict(action="train"), dict(action="build"), dict(action="camera")]
        execute = Mock(return_value=StepResult("unknown", "receipt_timeout", "receipt_unknown"))
        skipped = Mock()
        results = run_batch(actions, 172, execute, skipped)
        execute.assert_called_once_with(actions[0], "172.1")
        self.assertEqual([call.args for call in skipped.call_args_list],
                         [(actions[1], "172.2", "receipt_unknown"),
                          (actions[2], "172.3", "receipt_unknown")])
        self.assertEqual(results, {1: StepResult("unknown", "receipt_timeout", "receipt_unknown"),
                                   2: StepResult("not_attempted", "receipt_unknown"),
                                   3: StepResult("not_attempted", "receipt_unknown")})

    def test_grouped_farms_do_not_retry_after_an_unknown_receipt(self):
        request = dict(action="build", building="farm", actors=[30, 31, 32], site="T10")
        execute = Mock(side_effect=[StepResult("accepted"), StepResult("unknown", "receipt_timeout", "receipt_unknown")])
        result, rows = run_farm_group(request, "2.1", 3, execute)
        self.assertEqual((result.status, result.boundary), ("unknown", "receipt_unknown"))
        self.assertEqual([(row["actor"], row["status"]) for row in rows],
                         [(30, "accepted"), (31, "unknown"), (32, "not_attempted")])
        self.assertEqual([call.args[0]["actors"] for call in execute.call_args_list], [[30], [31]])

    def test_runner_previews_then_delegates_separate_farm_footprints(self):
        rows = [entity(10, "town_center", position=(25, 25, 0)),
                *(entity(ident, position=(25, 24, 0)) for ident in (30, 31, 32))]
        first = replace(sample(10, *rows, wood=120), camera=(25, 25, 0), age=0, feudal_state=0, farm_available=True)
        history = []
        collector = Mock(token=42)

        def report_view(**_):
            state = history[-1] if history else first
            observed = replace(state, game_s=state.game_s + bool(history), view_scope="full")
            history.append(observed)
            return observed

        def mailbox(_path, data):
            _, _, seq, verb, target, *_ = PACKET.unpack(data)
            code = {3: 4, 2: 2}[verb]
            state = history[-1]
            receipt = dict(sequence=seq, verb=verb, code=code, target=target, game_s=state.game_s,
                           food_before=state.food, wood_before=state.wood)
            history.append(replace(state, receipt=receipt, wood=state.wood - (60 if verb == 3 else 0)))

        def wait(predicate, **_):
            state = history[-1]
            if predicate(state):
                return state
            state = replace(state, game_s=state.game_s + 1, receipt=None, view_scope="compact")
            self.assertTrue(predicate(state))
            history.append(state)
            return state

        collector.request_view.side_effect = report_view
        collector.samples.side_effect = lambda: history or [first]
        collector.wait.side_effect = wait
        model = Mock()
        decision = dict(action="batch", actions=[
            dict(action="build", building="farm", site="T10", actors=[30, 31, 32]),
            dict(action="production", operation="train", item="villager", target="T10"),
        ])
        model.ask.side_effect = [dict(decision, action="preview_batch"), decision]
        size = (1616, 909)
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=size, foreground=True)
        capture = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", size), None, None, None,
                   SimpleNamespace(window=window))
        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=capture),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish", side_effect=mailbox)):
            resolver.return_value.resolve.return_value = window
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=output, profile=output,
                                   turns=2, max_model_requests=2, model_seconds=4, map="arena")
            objectives = {"todo-grow": dict(status="active", purpose="扩充采食", next_step="开田和补人",
                                            objectives=dict(buildings={"farm": 2}, villagers=4))}
            result = play(args, collector, model, first, time.monotonic() + 30, initial={30, 31, 32},
                          pending_items=objectives)
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(result["status"], "model_request_budget")
        orders = result["commands"]
        self.assertEqual([(row["action"], row["actors"]) for row in orders],
                         [("build", [30]), ("build", [31]), ("train", [])])
        self.assertEqual(orders[-1]["production_order"], {"operation": "train", "item": "villager", "target": 10})
        a, b = [footprint_tiles(footprint_bounds(row["point"], "farm")) for row in orders[:2]]
        self.assertFalse(a & b)
        preview = next(row for row in events if row.get("event") == "batch_preview")
        first_sent = next(row for row in events if row.get("submitted"))
        self.assertLess(events.index(preview), events.index(first_sent))
        grouped = preview["result"]["actions"][0]["children"]
        self.assertEqual([row["resolved"]["point"] for row in grouped[:2]], [row["point"] for row in orders[:2]])
        self.assertEqual(grouped[0]["matched_tasks"], ["todo-grow/build/farm"])
        training = next(row for row in events if (row.get("decision") or {}).get("action") == "train")
        self.assertEqual(training["matched_tasks"], ["todo-grow/villagers"])
        self.assertIn("当前观察的只读批次预检", model.ask.call_args.kwargs["prompt"])
        report = next(row for row in events if row.get("reason_code") == "farm_group_partial")
        self.assertEqual(report["status"], "partial")
        self.assertEqual([(row["actor"], row["status"]) for row in report["details"]["farm_build_results"]],
                         [(30, "accepted"), (31, "accepted"), (32, "not_sent")])

    def test_batch_dependencies_require_unique_earlier_step_numbers(self):
        first = dict(action="gather")
        for invalid in (1, None, [False], [0], [2], [3], [1, 1], ["1"]):
            with self.subTest(invalid=invalid):
                second = dict(first, depends_on=invalid)
                actions, _ = decision_actions(dict(action="batch", actions=[first, second]), allow_batch=True)
                execute = Mock(return_value=StepResult("accepted"))
                skipped = Mock()
                run_batch(actions, 16, execute, skipped)
                execute.assert_called_once_with(first, "16.1")
                self.assertEqual(skipped.call_args.args, (second, "16.2", "invalid_batch_action"))
                self.assertIn("depends_on", skipped.call_args.kwargs["validation_error"])
        with self.assertRaisesRegex(ValueError, "depends_on"):
            decision_actions(dict(first, depends_on=[1]), allow_batch=True)

    def test_full_acceptance_unlocks_dependencies_and_partial_results_do_not(self):
        gather = dict(action="gather")
        build = dict(action="build", depends_on=[1])
        train = dict(action="train", depends_on=[1, 2])
        for first_result in (StepResult("accepted"), StepResult("partial", "gather_partial"),
                             StepResult("rejected", "xs_rejected")):
            with self.subTest(first_result=first_result):
                execute = Mock(side_effect=[first_result, StepResult("accepted"), StepResult("accepted")])
                skipped = Mock()
                actions, _ = decision_actions(dict(action="batch", actions=[gather, build, train]), allow_batch=True)
                run_batch(actions, 14, execute, skipped)
                if first_result.status == "accepted":
                    self.assertEqual(execute.call_count, 3)
                    skipped.assert_not_called()
                else:
                    execute.assert_called_once_with(gather, "14.1")
                    first = dict(action_id="14.1", status=first_result.status, reason_code=first_result.reason_code)
                    second = dict(action_id="14.2", status="not_attempted", reason_code="batch_dependency_unmet")
                    self.assertEqual([call.kwargs["dependencies"] for call in skipped.call_args_list],
                                     [[first], [first, second]])

    def test_runner_skips_failed_farm_handoff_and_reports_dependency_in_next_prompt(self):
        center = entity(10, "town_center")
        field = dict(entity(20, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        farmer = entity(30, target=20, action=609, food=4)
        newcomer = entity(31)
        berries = entity(40, "berries", food=100)
        first = replace(sample(10, center, field, farmer, newcomer, berries), age=0, feudal_state=0)
        current = replace(first, game_s=11)
        followup = replace(first, game_s=12)
        history = [first]
        collector = Mock(token=42)

        def view_at(snapshot):
            history.append(snapshot)
            return snapshot

        views = iter([first, followup])
        collector.request_view.side_effect = lambda **kwargs: view_at(next(views))
        collector.samples.side_effect = lambda: [*history, current] if history[-1] == first else history[:]
        collector.wait.return_value = replace(current, receipt=dict(sequence=1, code=2, game_s=11))
        model = Mock()
        model.ask.side_effect = [dict(action="batch", actions=[
            dict(action="gather", actors=[31], target="P20", resource="food"),
            dict(action="gather", actors=[30], target="B40", resource="food", reassign=True, depends_on=[1]),
            dict(action="train", target="T10"),
        ], pending_items=[
            dict(status="active", purpose="采食转场", next_step="交接农田后调人采果", action_step=2),
            dict(status="active", purpose="增加一名村民", next_step="核对城镇中心队列", action_step=3),
        ]), dict(action="observe")]
        window = SimpleNamespace(handle=1, process_id=2, process="aoe2", title="fixture",
                                 client_origin=(0, 0), client_size=(800, 600), foreground=True)
        capture = (SimpleNamespace(frame_id="fixture"), Image.new("RGB", (800, 600)),
                   None, None, None, SimpleNamespace(window=window))

        with (TemporaryDirectory() as tmp,
              patch("aoe2_pilot.adapters.aoe2.live_capture.capture_window", return_value=capture),
              patch("aoe2_pilot.adapters.windows.capture.WindowCapture") as resolver,
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish") as publish,
              patch("aoe2_pilot.adapters.aoe2.xs.runtime.runner.time.sleep")):
            resolver.return_value.resolve.return_value = window
            output = Path(tmp)
            args = SimpleNamespace(build_dropoffs=False, castle=False, feudal=True, output=output, profile=output,
                                   turns=3, max_model_requests=2, model_seconds=4, map="arena")
            result = play(args, collector, model, first, time.monotonic() + 30, initial={30, 31})
            events = [json.loads(line) for line in (output / "actions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(result["status"], "model_request_budget")
        self.assertEqual(result["model_requests"], dict(attempted=2, limit=2))
        publish.assert_called_once()
        self.assertEqual([command["action"] for command in result["commands"]], ["train"])
        failure, skip, train = [row for row in events if row.get("event") == "action_feedback"]
        self.assertEqual((failure["action_id"], failure["reason_code"]), ("1.1", "farm_occupied"))
        self.assertEqual((skip["action_id"], skip["delivery"], skip["reason_code"]),
                         ("1.2", "not_attempted", "batch_dependency_unmet"))
        self.assertEqual(skip["details"]["dependency_outcomes"],
                         [dict(action_id="1.1", status="not_sent", reason_code="farm_occupied")])
        self.assertEqual(train["receipt_status"], "accepted")
        next_prompt = model.ask.call_args_list[1].kwargs["prompt"]
        self.assertIn("dependency_outcomes", next_prompt)
        self.assertIn("batch_dependency_unmet", next_prompt)
        handoff, production = json.loads(next(line.partition("：")[2] for line in next_prompt.splitlines()
                                             if line.startswith("你提出的未完成事项：")))
        self.assertEqual(handoff["last_action"], dict(action_id="1.2", action="gather", status="not_attempted",
                                                    delivery="not_attempted", receipt_status="not_applicable",
                                                    reason_code="batch_dependency_unmet"))
        self.assertEqual(production["last_action"]["action_id"], "1.3")
        self.assertEqual((production["status"], production["last_action"]["status"]), ("active", "accepted"))

    def test_receipts_and_unsent_attempts_do_not_share_a_summary_entry(self):
        sent = [dict(turn=172, action_id="172.1", sequence=20, game_s=181, action="train", target=9776)]
        feedback = [dict(turn=172, action_id="172.2", game_s=182, action="build", delivery="not_sent",
                         receipt_status="not_applicable", reason_code="invalid_parameters", message="Choose one")]
        summary = recent_action_summary(sent, feedback)
        self.assertEqual([(row["action_id"], row["action"], row["delivery"]) for row in summary],
                         [("172.1", "train", "sent"), ("172.2", "build", "not_sent")])

    def test_conflict_checks_use_the_actual_actors_and_full_footprint(self):
        camp = dict(action="build", building="lumber_camp", actors=[31], point=[10, 12], target=87)
        for decision, reason in (
                (dict(action="gather", actors=[31], target=41, reassign=True), "batch_actor_conflict"),
                (dict(camp, building="house", actors=[32], point=[11, 12]), "batch_footprint_conflict")):
            with self.subTest(reason=reason), self.assertRaises(ActionCheckError) as raised:
                check_batch_conflicts(decision, [camp])
            self.assertEqual(raised.exception.reason_code, reason)
        check_batch_conflicts(dict(action="gather", actors=[32], target=41), [camp])

    def test_two_workers_cannot_take_over_the_same_farm_in_one_batch(self):
        gather = dict(action="gather", actors=[31], target=41, resource="farm")
        with self.assertRaises(ActionCheckError) as blocked:
            check_batch_conflicts(dict(gather, actors=[32]), [gather])
        self.assertEqual(blocked.exception.reason_code, "batch_farm_conflict")
        check_batch_conflicts(dict(gather, actors=[32], target=42), [gather])

    def test_pending_items_survive_other_actions_and_report_invalid_updates(self):
        item = dict(status="active", purpose="回查伐木区", next_step="切镜头后重新选址", site="W1")
        sites = [dict(site="W1", tile=[22, 34])]
        pending, feedback = update_pending_items(dict(pending_items=[item]), {}, sites, 171)
        first_id = feedback[0]["id"]
        self.assertEqual(pending[first_id]["site_tile"], [22, 34])
        second = dict(status="active", purpose="盖住房", next_step="找空地")
        pending, feedback = update_pending_items(dict(pending_items=[second]), pending, sites, 172)
        second_id = feedback[0]["id"]
        for turn in range(173, 181):
            pending, feedback = update_pending_items(dict(action="train"), pending, sites, turn)
            self.assertEqual(feedback, [])
        pending, feedback = update_pending_items(dict(pending_items=[dict(id=first_id, status="deferred")]),
                                                 pending, sites, 181)
        self.assertEqual(feedback[0]["status"], "invalid")
        self.assertEqual(pending[first_id]["status"], "active")
        pending, feedback = update_pending_items(
            dict(pending_items=[dict(id=second_id, status="closed", reason="住房已开始施工")]), pending, sites, 182)
        self.assertEqual(feedback[0]["status"], "applied")
        self.assertEqual(list(pending), [first_id])

    def test_villager_target_outside_a_pending_item_returns_feedback_without_changing_the_plan(self):
        item = dict(status="active", purpose="补采食人手", next_step="核对空岗", planned_villager_target=23)
        items = {"todo-12-1": item}
        for answer, location in (
            (dict(action="observe", planned_villager_target=21), "回复顶层"),
            (dict(action="batch", actions=[dict(action="train", planned_villager_target=21)]), "actions[0]"),
        ):
            with self.subTest(location=location):
                preserved, (feedback,) = update_pending_items(answer, items, (), 13)
                self.assertEqual(preserved, items)
                self.assertEqual(feedback["status"], "invalid")
                self.assertIn(f"{location}的 planned_villager_target 未保存", feedback["reason"])
                self.assertIn("pending_items 列表的对应事项", feedback["reason"])

    def test_existing_items_can_reuse_model_reason_with_precise_errors(self):
        item = dict(status="active", purpose="建磨坊", next_step="确认旧地基")
        items = {"todo-27-1": item}
        edit = dict(id="todo-27-1", status="active", next_step="换人核对新点")
        reason = "让空闲人去果丛，原人继续采木"
        rejected, feedback = update_pending_items({"pending_items": [edit]}, items, (), 28)
        self.assertEqual(rejected, items)
        self.assertIn("pending_items[0].reason 缺失", feedback[0]["reason"])
        saved, feedback = update_pending_items({"pending_items": [edit], "reason": reason}, items, (), 28)
        self.assertEqual(saved["todo-27-1"], dict(item, next_step=edit["next_step"], reason=reason))
        self.assertEqual(feedback[0]["reason_source"], "answer.reason")
        self.assertNotIn("reason", edit)
        items["todo-27-2"] = dict(item, purpose="复查交粮点")
        second = dict(id="todo-27-2", status="active", next_step="去现有磨坊", reason="游戏已确认完工")
        saved, feedback = update_pending_items({"pending_items": [edit, second], "reason": reason}, items, (), 28)
        self.assertEqual([row["status"] for row in feedback], ["applied", "applied"])
        self.assertEqual(saved["todo-27-1"]["reason"], reason)
        self.assertEqual(feedback[0]["reason_source"], "answer.reason")
        self.assertEqual(saved["todo-27-2"]["reason"], second["reason"])
        self.assertNotIn("reason_source", feedback[1])
        _, feedback = update_pending_items({"pending_items": [edit, second]}, items, (), 28)
        self.assertEqual([row["status"] for row in feedback], ["invalid", "applied"])
        self.assertIn("pending_items[0].reason 缺失", feedback[0]["reason"])
        _, feedback = update_pending_items({"pending_items": [dict(edit, next_step=None)], "reason": reason},
                                           items, (), 28)
        self.assertIn("pending_items[0].next_step", feedback[0]["reason"])

    def test_temporary_work_keeps_model_selected_workers_and_reports_fresh_jobs_on_review(self):
        workers = list(range(21, 29))
        mine = dict(site="gold-70", tile=[25, 30], historical_mine_ids=[70, 71, 72])
        request = dict(status="active", purpose="补黄金", next_step="看到可采金矿后评估是否调人", site="gold-70",
                       temporary_work=dict(actors=workers, resource="wood", review_resource="gold"))
        items, feedback = update_pending_items(dict(pending_items=[request]), {}, [mine], 141, worker_ids=workers)
        ident = feedback[0]["id"]
        item = items[ident]
        self.assertEqual(item["temporary_work"]["actors"], workers)
        items, feedback = update_pending_items(dict(action="observe"), items, [], 142, worker_ids=workers)
        self.assertEqual((items[ident], feedback), (item, []))

        tree = entity(50, "wood", wood=100)
        observed = sample(1587, tree, *(entity(i, target=50) for i in workers))
        allocation = dict(resources={"wood": {"worker_ids": workers}, "gold": {"worker_ids": [], "current_targets": []}},
                          staffing=dict(idle_ids=[], stalled_ids=[]))
        view = pending_item_view(item, [mine], snapshot=observed, allocation=allocation)
        self.assertEqual(view["temporary_work_review"]["state"], "waiting_for_targets")
        self.assertEqual([row["job"] for row in view["temporary_work_review"]["current_jobs"]], ["wood"] * len(workers))

        later = sample(3313, tree, entity(21, target=50), entity(22), entity(23, action=602),
                       entity(24, action=604), entity(71, "gold", wood=100), entity(72, "gold", wood=100),
                       entity(91, "gold", wood=100))
        current_site = dict(mine, site="gold-71", tile=[26, 30], state="visible")
        allocation["resources"]["gold"].update(current_targets=["G71", "G72", "G91"], recently_rejected_targets=["G72"])
        allocation["staffing"] = dict(idle_ids=[22], stalled_ids=[24])
        view = pending_item_view(item, [current_site], snapshot=later, allocation=allocation)
        review = view["temporary_work_review"]
        self.assertEqual((review["state"], review["current_targets"]), ("targets_visible", ["G71"]))
        self.assertEqual(view["site_observation"]["matched_site"], "gold-71")
        self.assertEqual([row["job"] for row in review["current_jobs"][:5]],
                         ["wood", "idle", "building", "stalled", "not_observed"])
        self.assertEqual(item["status"], "active")

        reset = dict(id=ident, status="active", temporary_work=None, reason="先用原采集区")
        updated, _ = update_pending_items(dict(pending_items=[reset]), items, [], 227, worker_ids=[21])
        self.assertNotIn("temporary_work", updated[ident])
        bad = dict(request, temporary_work=dict(actors=[99], resource="wood", review_resource="gold"))
        rejected, feedback = update_pending_items(dict(pending_items=[bad]), {}, [mine], 141, worker_ids=workers)
        self.assertFalse(rejected)
        self.assertEqual(feedback[0]["status"], "invalid")

    def test_due_temporary_food_work_reuses_dispatch_actors_and_shows_current_options(self):
        actors = [31, 24, 35]
        condition = {"all": [dict(metric="wood_stock", op="gte", value=73)]}
        original = {"todo-4-1": dict(status="active", purpose="接续食物", next_step="回看后再选岗位",
                                     review_if=condition)}
        update = dict(id="todo-4-1", status="active", action_step=2,
                      temporary_work=dict(resource="wood", review_resource="food"))
        answer = dict(action="batch", reason="现在缺建造木材，之后复核采食岗位", pending_items=[update],
                      actions=[dict(action="train", target=10),
                               dict(action="gather", actors=actors, target="W50", resource="wood", reassign=True)])
        items, feedback = update_pending_items(answer, original, (), 5, worker_ids=actors)
        self.assertEqual(feedback[0]["status"], "applied")
        ident = update["id"]
        item = items[ident]
        self.assertNotIn("temporary_work", item)
        self.assertEqual(item["review_if"], condition)
        self.assertEqual(item["last_action"]["status"], "unknown")
        failed = settle_pending_actions(items, {"5.2": dict(status="not_sent", reason_code="worker_unavailable")})
        self.assertNotIn("temporary_work", failed[ident])
        self.assertEqual(failed[ident]["last_action"]["status"], "not_sent")
        accepted = dict(action="gather", action_id="5.2", actors=actors, resource="wood")
        items = settle_pending_actions(items, {"5.2": dict(status="accepted", receipt_status="accepted")},
                                       commands=[accepted])
        self.assertEqual(items[ident]["temporary_work"],
                         dict(actors=actors, resource="wood", review_resource="food", action_id="5.2"))

        snapshot = sample(100, entity(31, target=50), entity(24, action=602), entity(50, "wood", wood=40))
        staffing = dict(idle_ids=[], stalled_ids=[], open_farm_ids=["P90", "P91"], pending_births_at_least=2,
                        centers_with_unknown_pending_births=[12],
                        farm_jobs=dict(new_farm=dict(wood_cost=65, dropoff_sites=["T10", "M11"])))
        allocation = dict(resources={"wood": {"worker_ids": [31]}, "food": {
            "worker_ids": [], "current_targets": ["P90", "P91"], "recently_rejected_targets": ["P91"],
        }}, staffing=staffing)
        items, reviews = review_pending_items(items, dict(wood=dict(stock=72)), 6)
        waiting = pending_item_view(items[ident], (), snapshot=snapshot, allocation=allocation, review=reviews[ident])
        self.assertNotIn("food_options", waiting["temporary_work_review"])
        items, reviews = review_pending_items(items, dict(wood=dict(stock=73)), 7)
        view = pending_item_view(items[ident], (), snapshot=snapshot, allocation=allocation, review=reviews[ident])
        review = view["temporary_work_review"]
        self.assertEqual(view["review_due_since"], 7)
        self.assertEqual(view["review"], dict(status="met", readings=[73]))
        self.assertEqual([(row["id"], row["job"]) for row in review["current_jobs"]],
                         [(31, "wood"), (24, "building"), (35, "not_observed")])
        self.assertEqual(review["food_options"], dict(
            open_farms=["P90"], farm_builds=[dict(action="build", building="farm", site="T10"),
                                            dict(action="build", building="farm", site="M11")],
            farm_wood_cost=65, wood_stock=150, wood_after_one_farm=85,
            farm_sites_to_recheck=[], pending_births_at_least=2,
            centers_with_unknown_pending_births=[12],
        ))
        self.assertEqual(view["last_action"]["status"], "accepted")

        invalid = dict(answer, pending_items=[dict(update, action_step=1)])
        unchanged, feedback = update_pending_items(invalid, original, (), 5, worker_ids=actors)
        self.assertEqual(unchanged, original)
        self.assertEqual(feedback[0]["status"], "invalid")

    def test_temporary_work_uses_the_single_matching_receipt_and_only_its_accepted_actors(self):
        actors = [31, 24, 35, 36, 37, 38, 39]
        condition = {"any": [dict(metric="food_stock", op="lte", value=100)]}
        request = dict(status="active", purpose="接续食物", next_step="回查采食岗位", review_if=condition,
                       temporary_work=dict(resource="wood", review_resource="food"))
        gather = dict(action="gather", target="W50", resource="wood", actors=actors)
        answer = dict(action="batch", actions=[dict(action="build", building="lumber_camp"), gather],
                      pending_items=[request])
        items, feedback = update_pending_items(answer, {}, (), 32, worker_ids=actors)
        self.assertEqual(feedback[0]["action_step"], 2)
        ident = feedback[0]["id"]
        self.assertNotIn("temporary_work", items[ident])
        unknown = settle_pending_actions(items, {"32.2": dict(status="unknown", receipt_status="unknown")})
        self.assertNotIn("temporary_work", unknown[ident])
        accepted = dict(gather, action_id="32.2", actors=actors[:6])
        partial = settle_pending_actions(unknown, {"32.2": dict(status="partial", receipt_status="accepted")},
                                        commands=[accepted])
        self.assertEqual(partial[ident]["temporary_work"]["actors"], actors[:6])
        self.assertEqual(partial[ident]["temporary_work"]["action_id"], "32.2")
        self.assertEqual(partial[ident]["review_if"], condition)

        ambiguous = dict(answer, actions=[gather, dict(gather, target="W51")])
        items, feedback = update_pending_items(ambiguous, {}, (), 32, worker_ids=actors)
        self.assertFalse(items)
        self.assertEqual(feedback[0]["status"], "invalid")

    def test_pending_can_link_an_earlier_reassignment_using_only_its_accepted_actors(self):
        order = dict(action="gather", action_id="8.2", game_s=110, actors=[31, 24], resource="wood",
                     dispatch={"unsent_actors": [35]}, work_reassignment=dict(previous_jobs=[
                         dict(worker=31, resource="food"), dict(worker=24, resource="food")]))
        resources = {"wood": {"worker_ids": [31]}}
        offers = recent_resource_reassignments([order], resources)
        self.assertEqual(offers, [dict(action_id="8.2", game_s=110, actors=[31, 24], resource="wood",
                                      from_resources={31: "food", 24: "food"}, currently_assigned=[31])])
        condition = {"all": [dict(metric="wood_stock", op="gte", value=92)]}
        request = dict(status="deferred", purpose="接续食物", next_step="回查可开的田", review_if=condition,
                       temporary_work=dict(action_id="8.2", review_resource="food"))
        answer = dict(action="observe", pending_items=[request])
        items, feedback = update_pending_items(answer, {}, (), 16, worker_ids=[31], commands=[order])
        ident = feedback[0]["id"]
        self.assertEqual(items[ident]["temporary_work"], dict(action_id="8.2", actors=[31, 24],
                                                             resource="wood", review_resource="food"))
        self.assertEqual(items[ident]["review_if"], condition)
        self.assertFalse(recent_resource_reassignments([order], resources, linked={"8.2"}))

        update = dict(id=ident, status="active", next_step="回查当前岗位和田位", reason="出现新田位")
        updated, _ = update_pending_items(dict(pending_items=[update]), items, (), 17)
        self.assertEqual(updated[ident]["temporary_work"], items[ident]["temporary_work"])
        self.assertEqual(updated[ident]["review_if"], condition)
        rejected, feedback = update_pending_items(answer, {}, (), 16)
        self.assertFalse(rejected)
        self.assertEqual(feedback[0]["status"], "invalid")

    def test_duplicate_purpose_points_to_the_existing_task(self):
        item = dict(status="active", purpose="升封建所需500食物", next_step="先继续生产", site="F1")
        items, feedback = update_pending_items(dict(pending_items=[item]), {}, (), 16)
        ident = feedback[0]["id"]
        request = dict(item, purpose="升封建所需 ５００ 食物。", next_step="现在留粮")
        items, feedback = update_pending_items(dict(pending_items=[request]), items, (), 116)
        self.assertEqual(feedback[0]["status"], "duplicate")
        self.assertEqual(feedback[0]["id"], ident)
        self.assertEqual(items[ident], item)
        request.update(id=ident, reason="现有人手足够")
        items, feedback = update_pending_items(dict(pending_items=[request]), items, (), 117)
        self.assertEqual(feedback[0]["status"], "applied")
        self.assertEqual(items[ident]["next_step"], "现在留粮")
