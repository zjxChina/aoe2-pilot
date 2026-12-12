from dataclasses import replace
from functools import partial
import json
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError, action_feedback_entry, record_action_feedback
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from, dispatch_command
from aoe2_pilot.adapters.aoe2.xs.observation.production import town_center_production, training_observation
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import (
    action_facts, action_records, observed_action_feedback, recent_action_summary,
)
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import PENDING_ITEMS_SCHEMA, pending_item_view, update_pending_item
from aoe2_pilot.adapters.aoe2.xs.observation.prompt_context import action_summary_for_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.runtime.action_planning import resolve_action
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.trials.records import pending_items_history, pending_journal_outcomes

from xs_fixtures import entity, sample


class DecisionContinuityTests(unittest.TestCase):
    def test_action_views_share_a_partial_receipt_without_claiming_an_observation(self):
        entry = dict(event="action_feedback", action_id="2.1", turn=2, game_s=15, action="gather",
                     delivery="sent", receipt_status="accepted", reason_code="gather_accepted",
                     effect="awaiting_gather_observation", dispatch=dict(unsent_actors=[18]))
        summary, = recent_action_summary([], [entry])
        self.assertEqual(summary["awaiting_evidence"], "awaiting_gather_observation")
        self.assertNotIn("observed", summary)
        self.assertEqual(summary["remaining_actors"], [18])
        result = pending_journal_outcomes([entry])["2.1"]
        self.assertEqual(result, dict(status="partial", delivery="sent", receipt_status="accepted",
                                      reason_code="gather_partial"))
        item = dict(status="active", purpose="派工", next_step="核对结果",
                    last_action=dict(action_id="2.1", status="unknown"))
        pending = pending_item_view(item, (), linked_actions={"2.1": summary})["last_action"]
        self.assertEqual({key: pending[key] for key in result}, result)
        self.assertNotIn("observed", pending)

    def test_prompt_references_a_matching_build_and_keeps_a_different_observation(self):
        completed = dict(action_id="3.1", state="completed", structure_id=55, delivery={"wood": 10})
        observed = dict(state="completed", structure_id=55, delivery={"wood": 10}, game_s=70)
        receipt = dict(action="build", action_id="3.1", observed=observed)
        summarized = action_summary_for_prompt([receipt], [completed])[0]
        self.assertEqual(summarized["observed"], dict(state="completed", game_s=70, build_site="3.1"))
        self.assertEqual(receipt["observed"], observed)
        different = dict(completed, state="foundation_seen")
        self.assertEqual(action_summary_for_prompt([receipt], [different]), [receipt])

    def test_two_build_receipts_at_the_same_site_and_second_keep_their_own_evidence(self):
        first = dict(action="build", building="farm", point=[7.5, 8.5], action_id="3.1", sequence=1, game_s=60)
        latest = dict(first, action_id="3.2", sequence=2)
        completed = dict(action_id="3.2", sequence=2, building="farm", point=[7.5, 8.5], last_sent_game_s=60,
                         state="completed", structure_id=55)
        view = SimpleNamespace(snapshot=sample(70))
        context = SimpleNamespace(placements=[completed], allocation={"resource_report": {}})
        receipts = [dict(action="build", turn=3, action_id=order["action_id"], sequence=order["sequence"],
                         receipt_status="accepted", delivery="sent", game_s=60) for order in (first, latest)]
        first_feedback, latest_feedback = observed_action_feedback(view, context, [first, latest], receipts)
        self.assertNotIn("observed_effect", first_feedback)
        self.assertEqual(latest_feedback["observed_effect"]["structure_id"], 55)

    def test_old_gather_link_receives_current_evidence_without_taking_a_recent_slot(self):
        linked_id = "4.1"
        order = dict(action="gather", turn=4, action_id=linked_id, game_s=72, sequence=3, target=2752,
                     actors=[2678], code=1, awaiting_evidence="awaiting_gather_observation")
        recent = [dict(action="observe", turn=turn, game_s=72 + turn, action_id=f"{turn}.1",
                       delivery="not_sent", receipt_status="not_applicable") for turn in range(5, 11)]
        view = SimpleNamespace(snapshot=sample(89, entity(2678, target=2752)))
        feedback = observed_action_feedback(view, None, [order], recent, linked={linked_id})
        rows = action_records([order], feedback, linked={linked_id})
        self.assertEqual([row["action_id"] for row in rows[-6:]], [row["action_id"] for row in recent])
        old, = (row for row in rows if row["action_id"] == linked_id)
        self.assertEqual(old["observed"], dict(state="target_observed", game_s=89, workers_matching_target=[2678]))
        self.assertNotIn("awaiting_evidence", old)
        self.assertNotIn("delivery", old["observed"])

    def test_stale_mine_feedback_points_to_its_own_camera_site_without_sending(self):
        mine = entity(9916, "gold", wood=800, position=(18, 12, 0))
        old = replace(sample(56, mine), view_scope="full")
        current = replace(sample(70), view_scope="full")
        camera = {"action": "camera", "site": "gold-9920"}
        site = dict(site=camera["site"], tile=[20, 12], camera_reachable=True, camera_action=camera)
        farther = dict(site="gold-77", tile=[9, 9], camera_action={"action": "camera", "site": "gold-77"})
        report = dict(gold={"sites": [farther, site]})
        context = SimpleNamespace(allocation={"resource_report": report})
        view = SimpleNamespace(snapshot=current, targets={})
        entry = dict(turn=108, game_s=69, action="gather", requested_target="G9916",
                     requested_parameters={"resource": "gold"}, reason_code="invalid_target",
                     message="旧编号", receipt_status="not_applicable", delivery="not_sent")
        feedback = observed_action_feedback(view, context, [], [entry], samples=[old])
        summary = recent_action_summary([], feedback)
        self.assertEqual(summary[0]["camera_action"], camera)
        self.assertEqual(summary[0]["delivery"], "not_sent")
        self.assertNotIn("details", entry)
        for prior in ([replace(old, game_s=71)], [replace(old, entities={9916: dict(mine, wood=0)})]):
            self.assertEqual(observed_action_feedback(view, context, [], [entry], samples=prior), [entry])
        view.targets = {9916: mine}
        self.assertEqual(observed_action_feedback(view, context, [], [entry], samples=[old]), [entry])

    def test_stale_resource_ids_offer_camera_actions_for_each_stock(self):
        dimensions = (1616, 909)
        center = entity(10, "town_center", position=(24, 94, 0))
        for kind, stock, prefix, quantity in (("wood", "wood", "W", "wood"), ("gold", "gold", "G", "wood"),
                                               ("stone", "stone", "S", "food"), ("berries", "food", "B", "food"),
                                               ("livestock", "food", "F", "food")):
            with self.subTest(kind=kind):
                source = entity(50, kind, position=(26.5, 82.5, 0), **{quantity: 100})
                nearby = dict(source, id=51, position=(27.5, 83.5, 0))
                earlier = replace(sample(8, center, source, nearby), camera=(26, 83, 0), view_scope="full")
                current = replace(sample(12, center), camera=(24, 94, 0), view_scope="full")
                entry = dict(turn=1, game_s=11, action="gather", requested_target=f"{prefix}50",
                             requested_parameters={"resource": stock}, reason_code="invalid_target",
                             message="旧编号", receipt_status="not_applicable", delivery="not_sent")
                view = observe_turn(current, Image.new("RGB", dimensions), [earlier], (), (),
                                    feudal_trial=True, map_actions=True)
                context = describe_feudal_turn(view, [earlier], (), (), {}, None, post_feudal=False)
                feedback = observed_action_feedback(view, context, (), [entry], samples=[earlier])
                row, = recent_action_summary((), feedback)
                target = parse_decision(row["camera_action"], view.targets, map_actions=True, feudal=True,
                                        survey_sites=context.survey_sites, camera_steps=view.look_options)
                point = source["position"][:2]
                self.assertLess(dist(target["point"], point), dist(current.camera[:2], point))
                self.assertEqual(row["last_seen_resource"], dict(kind=kind, remaining=100, game_s=8))
                depleted = replace(earlier, entities={10: center, 50: dict(source, **{quantity: 0}), 51: nearby})
                self.assertEqual(observed_action_feedback(view, context, (), [entry], samples=[depleted]), [entry])

    def test_stale_berry_receipt_retains_recheck_on_the_existing_food_item(self):
        worker = entity(11, position=(26, 88, 0))
        first = entity(50, "berries", food=100, position=(26.5, 82.5, 0))
        second = dict(first, id=51, position=(27.5, 83.5, 0))
        earlier = replace(sample(8, worker, first, second), camera=(26, 83, 0), view_scope="full")
        current = replace(sample(12, worker), camera=(24, 94, 0), view_scope="full")
        frame = Image.new("RGB", (1616, 909))
        view = observe_turn(current, frame, [earlier], (), (), feudal_trial=True, map_actions=True)
        context = describe_feudal_turn(view, [earlier], (), (), {}, None, post_feudal=False)
        camera = dict(action="camera", site="berries-50")
        for target in (51, "B51"):
            request = dict(action="gather", resource="food", target=target, actors=[11])
            with self.assertRaises(ActionCheckError) as raised:
                resolve_action(request, view, context, [earlier], (), (), map_actions=True)
            error = raised.exception
            self.assertEqual(error.reason_code, "invalid_target")
            self.assertEqual(error.details["camera_action"], camera)
            self.assertEqual(error.details["berry_site"], "berries-50")
        decision, *_ = resolve_action(camera, view, context, [earlier], (), (), map_actions=True)
        self.assertEqual(decision["point"], [26.5, 82.5])

        receipt = action_feedback_entry(30, "fixture", current, request, action_facts, current=current,
                                        stage="parse", reason_code=error.reason_code, message=str(error),
                                        action_id="30.1", details=error.details)
        food = dict(status="active", purpose="接续采食", next_step="等羊采完看下一处", site="F1",
                    staffing_intent=dict(expected_resource="food", actors=[11]))
        housing = dict(status="active", purpose="补住房", next_step="回基地补房")
        checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA,
                          items={"todo-2-1": food, "todo-5-2": housing})
        items, _ = pending_items_history([checkpoint, dict(event="action_feedback", **receipt)])
        self.assertEqual(items["todo-5-2"], housing)
        self.assertEqual(items["todo-2-1"]["site"], "F1")
        sites = context.allocation["resource_report"]["food"]["sites"]
        review = pending_item_view(items["todo-2-1"], sites)["berry_recheck"]
        self.assertEqual((review["action_id"], review["camera_action"]), ("30.1", camera))

        reopened = replace(earlier, game_s=16)
        new_view = observe_turn(reopened, frame, [earlier, current], (), (), feudal_trial=True, map_actions=True)
        new_context = describe_feudal_turn(new_view, [earlier, current], (), (), {}, None, post_feudal=False)
        sites = new_context.allocation["resource_report"]["food"]["sites"]
        review = pending_item_view(items["todo-2-1"], sites)["berry_recheck"]
        self.assertEqual((review["state"], review["build_anchor"]), ("visible", "B50"))
        self.assertNotIn("camera_action", review)
        refreshed, = observed_action_feedback(new_view, new_context, (), [receipt], samples=[earlier, current])
        self.assertNotIn("camera_action", refreshed["details"])
        gather, *_ = resolve_action(request, new_view, new_context, [earlier, current], (), (), map_actions=True)
        self.assertEqual((gather["target"], gather["actors"]), (51, [11]))

    def test_one_item_survives_other_actions_and_can_be_deferred_or_closed(self):
        plan = dict(status="active", purpose="核对林区", next_step="先看成片林", site="forest-42")
        saved = update_pending_item({"action": "train", "pending_item": plan}, None)
        self.assertEqual(saved, plan)
        self.assertIsNone(update_pending_item({"action": "build"}, saved))
        self.assertIsNone(update_pending_item({"pending_item": {"status": "completed"}}, saved))
        self.assertIsNone(update_pending_item({"pending_item": {"status": "active", "site": "forest-41"}}, saved))
        deferred = update_pending_item({"action": "build", "pending_item": {
            "status": "deferred", "reason": "先补人口", "next_step": "住房完工后再查"}}, saved)
        revealed = pending_item_view(deferred, [dict(site="forest-42", state="recheck",
                                                     camera_action={"action": "camera", "site": "forest-42"})])
        self.assertEqual(revealed["site_observation"]["state"], "recheck")
        self.assertEqual(revealed["status"], "deferred")
        completed = update_pending_item({"pending_item": {"status": "completed", "reason": "已核对新画面"}}, deferred)
        self.assertEqual(completed["status"], "completed")
        self.assertIsNone(pending_item_view(completed, []))

    def test_pending_stage_review_preserves_the_model_item_and_uses_confirmed_age(self):
        pending = dict(status="active", purpose="补第二封建前置伐木场并持续采木", next_step="核对工人交木")
        for age in (None, 0):
            self.assertNotIn("stage_review", pending_item_view(pending, (), snapshot=replace(sample(20), age=age)))
        feudal = replace(sample(21), age=1)
        view = pending_item_view(pending, (), snapshot=feudal)
        self.assertEqual(view["stage_review"], dict(status="needs_update", target_age="封建", observed_age="封建",
                                                   game_s=21))
        self.assertEqual((pending["status"], view["next_step"]), ("active", "核对工人交木"))
        self.assertNotIn("stage_review", pending)
        earlier = dict(pending, purpose="建磨坊补黑暗时代前置并提供食物交付点")
        self.assertNotIn("stage_review", pending_item_view(earlier, (), snapshot=replace(sample(20), age=0)))
        self.assertEqual(pending_item_view(earlier, (), snapshot=feudal)["stage_review"]["target_age"], "封建")
        for purpose in ("黑暗时代持续采木并核对交付", "用封建时代的马厩补城堡前置", "升封建后继续攒粮升城堡"):
            view = pending_item_view(dict(pending, purpose=purpose), (), snapshot=feudal)
            self.assertNotIn("stage_review", view)
        castle_task = dict(pending, purpose="封建前置建筑：市场与铁匠铺", next_step="完工后计入城堡前置",
                           stage_review={"target_age": "封建"})
        self.assertNotIn("stage_review", pending_item_view(castle_task, (), snapshot=feudal))
        castle = replace(sample(30), age=2)
        self.assertEqual(pending_item_view(castle_task, (), snapshot=castle)["stage_review"]["target_age"], "城堡")
        housing = dict(pending, purpose="升城堡后再补住房", next_step="观察人口余量")
        self.assertNotIn("stage_review", pending_item_view(housing, (), snapshot=castle))
        updated = update_pending_item({"pending_item": {"status": "active", "purpose": "核对新伐木场是否有人交木",
                                                       "reason": "已到封建，继续核对当前经济"}}, pending)
        self.assertNotIn("stage_review", pending_item_view(updated, (), snapshot=feudal))

    def test_covered_villager_task_marks_only_a_continuing_training_step_for_review(self):
        item = dict(status="active", purpose="补齐村民任务", next_step="食物够时继续在城镇中心训练村民")
        self.assertNotIn("training_review", pending_item_view(item, (), training_covered=False))
        shown = pending_item_view(item, (), training_covered=True)
        self.assertEqual(shown["training_review"], {"status": "needs_update", "reason_code": "villager_task_covered"})
        self.assertEqual((shown["status"], shown["next_step"]), (item["status"], item["next_step"]))
        self.assertNotIn("training_review", item)
        for next_step in ("暂不出村，等已排村民出生", "出村后派人接手空田", "核对出村队列", "食物够了后研发封建时代"):
            updated = dict(item, next_step=next_step)
            self.assertNotIn("training_review", pending_item_view(updated, (), training_covered=True))

    def test_summary_joins_receipts_but_keeps_distinct_gather_orders(self):
        first = dict(turn=26, sequence=13, game_s=320, action="gather", actors=[21], target=31, resource="wood")
        second = dict(first, sequence=14, turn=27, game_s=330, actors=[22])
        feedback = dict(turn=27, sequence=14, game_s=331, action="gather",
                        delivery="sent", receipt_status="accepted", target=31,
                        observed_effect=dict(state="target_observed", game_s=332, workers_matching_target=[22]))
        blocked = dict(turn=28, game_s=340, action="build", delivery="not_sent", receipt_status="not_applicable",
                       reason_code="site_review_required", message="待复核")
        reason = dict(turn=27, game_s=330, action="gather", reason="暂用散树")
        summary = recent_action_summary([first, second], [feedback, blocked], [reason])
        self.assertEqual([entry.get("sequence") for entry in summary], [13, 14, None])
        self.assertEqual([entry.get("actors") for entry in summary], [[21], [22], None])
        self.assertEqual(summary[1]["reason"], "暂用散树")
        self.assertEqual(summary[1]["observed"]["workers_matching_target"], [22])
        self.assertEqual(summary[2]["delivery"], "not_sent")


class TrainingFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.observed = replace(sample(100, entity(27535, "town_center"), food=150), view_request=21, age=0)
        self.request = dict(action="train", target="T27535")
        self.decision = parse_decision(self.request, self.observed.entities, feudal=True)
        self.recent = []
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        self.log = self.output / "actions.jsonl"

    def recorder(self, request):
        return partial(record_action_feedback, self.recent, self.log, 8, "frame-1", self.observed,
                       request, action_facts)

    def test_parse_uses_current_ids_and_keeps_original_target(self):
        request = dict(action="train", target="T10352")
        with self.assertRaises(ActionCheckError) as raised:
            parse_decision(request, self.observed.entities, feudal=True)
        feedback = self.recorder(request)(current=self.observed, stage="parse", reason_code=raised.exception.reason_code,
                                           message=str(raised.exception))
        self.assertEqual((feedback["reason_code"], feedback["delivery"]), ("invalid_target", "not_sent"))
        self.assertEqual(feedback["requested_target"], "T10352")
        self.assertIsNone(feedback["target"])
        self.assertEqual(feedback["facts"]["centers"], [{"id": 27535, "tag": "T27535"}])
        prompt = feudal_prompt(self.observed, [], {}, [], None, action_summary=recent_action_summary([], self.recent))
        self.assertIn('"tag": "T27535"', prompt)
        self.assertIn("近期行动简报", prompt)
        self.assertIn('"target": "T10352"', prompt)
        self.assertNotIn("T10352", feudal_prompt(self.observed, [], {}, [], None))

    def test_preflight_reports_blockers_from_the_same_fresh_facts(self):
        for changes, expected in ((dict(cap=7), ["population_full"]), (dict(food=42), ["insufficient_food"]),
                                   (dict(cap=7, food=42), ["population_full", "insufficient_food"])):
            with self.subTest(changes=changes):
                current = replace(self.observed, game_s=103, **changes)
                with self.assertRaises(ActionCheckError) as raised:
                    command_from(self.decision, self.observed, current)
                feedback = self.recorder(self.request)(current=current, stage="preflight", decision=self.decision,
                                                        reason_code=raised.exception.reason_code,
                                                        message=str(raised.exception))
                self.assertEqual(feedback["facts"]["preflight_blockers"], expected)
                self.assertEqual(feedback["facts"], training_observation(current))
                self.assertEqual((feedback["observation_game_s"], feedback["game_s"]), (100, 103))

    def dispatch(self, collector, commands):
        view = SimpleNamespace(snapshot=self.observed, image=Mock(), annotated=Mock())
        with patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish") as publish:
            result = dispatch_command(self.output, collector, 1, 2, self.decision, view, turn=8,
                                      log=self.log, commands=commands, action_failures=[], feudal_trial=True,
                                      feedback=self.recorder(self.request))
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args[0], collector.command_path)
            return result

    def test_accepted_receipt_and_later_birth_are_separate_observations(self):
        receipt = dict(sequence=1, verb=2, target=self.decision["target"], code=2, game_s=103)
        at_receipt = replace(self.observed, game_s=103, food=100, receipt=receipt)
        collector = Mock(token=42)

        def wait(predicate, timeout):
            self.assertFalse(predicate(replace(at_receipt, receipt=dict(receipt, target=999))))
            self.assertFalse(predicate(replace(at_receipt, receipt=dict(receipt, verb=1))))
            self.assertTrue(predicate(at_receipt))
            return at_receipt

        collector.wait.side_effect = wait
        commands = []
        self.dispatch(collector, commands)
        feedback = self.recent[-1]
        self.assertEqual(feedback["receipt_status"], "accepted")
        self.assertEqual(feedback["awaiting_evidence"], "awaiting_birth_observation")
        self.assertNotIn("observed_effect", feedback)
        pending = town_center_production(at_receipt, [self.observed], commands)["centers"][0]
        self.assertEqual(pending["accepted_pending_birth_at_least"], 1)
        self.assertEqual(pending["player_births_since_last_training_receipt"], 0)
        later = replace(at_receipt, game_s=130, created=at_receipt.created + 1)
        born = town_center_production(later, [self.observed, at_receipt], commands)["centers"][0]
        self.assertEqual(born["accepted_pending_birth_at_least"], 0)
        self.assertEqual(born["player_births_since_last_training_receipt"], 1)
        recorded = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(recorded[-1], {"event": "action_feedback", **feedback})

    def test_timeout_after_sending_keeps_the_receipt_unknown(self):
        collector = Mock(token=42)
        collector.wait.side_effect = TimeoutError("no receipt")
        collector.samples.return_value = [self.observed]
        commands = []
        result = self.dispatch(collector, commands)
        self.assertEqual((result["delivery"], result["receipt_status"]), ("sent", "unknown"))
        feedback = self.recent[-1]
        self.assertEqual((feedback["delivery"], feedback["receipt_status"]), ("sent", "unknown"))
        self.assertEqual(feedback["reason_code"], "receipt_timeout")
        self.assertEqual(commands, [])
        summary = recent_action_summary(commands, self.recent)
        self.assertEqual(summary[0]["receipt_status"], "unknown")
        self.assertNotIn("observed", summary[0])

    def test_receipts_carry_the_same_feedback_for_other_actions(self):
        cases = (
            (1, 1, dict(action="gather", target=30, actors=[11], resource="wood"), "gather_accepted"),
            (3, 4, dict(action="build", target=70, actors=[11], building="house", point=[5, 6]), "build_attempted"),
            (8, 9, dict(action="research_feudal", target=27535, actors=[]), "research_accepted"),
            (4, 7, dict(action="camera", target=-1, actors=[], site="S1", point=[9, 10]), "camera_accepted"),
        )
        for verb, code, decision, expected in cases:
            with self.subTest(action=decision["action"]):
                current = replace(self.observed, game_s=104, receipt=dict(
                    sequence=2, verb=verb, target=decision["target"], code=code, game_s=103))
                collector = Mock(token=42)
                collector.wait.return_value = current
                commands = []
                view = SimpleNamespace(snapshot=self.observed, image=Mock(), annotated=Mock())
                feedback = self.recorder(decision)
                with patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish"), patch(
                    "aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.mark_site"
                ):
                    dispatch_command(self.output, collector, 2, verb, decision, view, turn=8,
                                     log=self.log, commands=commands, action_failures=[], feudal_trial=True,
                                     feedback=feedback)
                result = self.recent[-1]
                self.assertEqual((result["stage"], result["delivery"], result["receipt_status"]),
                                 ("receipt", "sent", "accepted"))
                self.assertEqual(result["reason_code"], expected)
                self.assertEqual(result["receipt_game_s"], 103)
                self.assertEqual(commands[0]["sequence"], result["sequence"])

    def test_build_feedback_reads_the_resolved_anchor_and_keeps_the_requested_label(self):
        sheep = entity(21, "livestock", food=40)
        current = sample(103, entity(11), sheep)
        request = dict(action="build", building="mill", site="F21", actors=[11])
        decision = dict(action="build", building="mill", target=68, resource_id=21, resource="livestock",
                        actors=[11], point=[7, 5])
        entry = self.recorder(request)(current=current, stage="receipt", decision=decision,
                                       reason_code="build_attempted", message="等待观察地基。",
                                       delivery="sent", receipt_status="accepted")
        self.assertEqual(entry["requested_parameters"]["site"], "F21")
        self.assertEqual(entry["applied_parameters"]["resource_id"], 21)
        self.assertEqual(entry["facts"]["target_observation"], dict(id=21, kind="livestock", remaining=40))

    def test_native_build_rejection_does_not_create_a_pending_placement(self):
        decision = dict(action="build", target=68, actors=[11], building="mill", point=[5, 6])
        rejected = replace(self.observed, game_s=103, receipt=dict(sequence=2, verb=3, target=68, code=5, game_s=103))
        collector = Mock(token=42)
        collector.wait.return_value = rejected
        commands = []
        view = SimpleNamespace(snapshot=self.observed, image=Mock(), annotated=Mock())
        feedback = self.recorder(decision)
        with (patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.publish"),
              patch("aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch.mark_site")):
            result = dispatch_command(self.output, collector, 2, 3, decision, view, turn=8,
                                      log=self.log, commands=commands, action_failures=[], feudal_trial=True,
                                      feedback=feedback)
        self.assertEqual((result["delivery"], result["receipt_status"]), ("sent", "rejected"))
        self.assertEqual(self.recent[-1]["reason_code"], "xs_rejected")
        self.assertEqual(commands, [])

    def test_followup_uses_observed_targets_and_matching_camera_sequence(self):
        worker = entity(11, target=41)
        observed = sample(104, worker)
        view = SimpleNamespace(snapshot=observed, last_camera=dict(sequence=3, state="moved"))
        orders = [dict(action="gather", target=41, game_s=103, sequence=1, actors=[11, 12]),
                  dict(action="camera", game_s=102, sequence=2), dict(action="camera", game_s=103, sequence=3)]
        entries = [dict(sequence=seq, receipt_status="accepted") for seq in (1, 2, 3)]
        followup = observed_action_feedback(view, None, orders, entries)
        self.assertEqual(followup[0]["observed_effect"],
                         dict(state="target_observed", game_s=104, workers_matching_target=[11]))
        self.assertNotIn("observed_effect", followup[1])
        self.assertEqual(followup[2]["observed_effect"]["state"], "moved")
