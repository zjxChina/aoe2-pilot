from collections import deque
from unittest import TestCase
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import update_pending_items
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import decision_actions, run_batch


class ActionBatchTests(TestCase):
    def test_batch_order_and_observation_boundary(self):
        answers = [dict(action="gather"), dict(action="build"), dict(action="camera")]
        actions = decision_actions(dict(action="batch", actions=answers), allow_batch=True)
        execute = Mock(side_effect=[None, None, "camera_requires_new_view"])
        skipped = Mock()
        run_batch(actions, 171, execute, skipped)
        self.assertEqual([call.args for call in execute.call_args_list],
                         list(zip(answers, ["171.1", "171.2", "171.3"])))
        skipped.assert_not_called()
        for bad in ([answers[2], answers[0]], [answers[0]] * 4, [dict(action="cancel_villager")]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decision_actions(dict(action="batch", actions=bad), allow_batch=True)
        self.assertEqual(decision_actions(answers[0], allow_batch=True), (answers[0],))

    def test_uncertain_receipt_leaves_remaining_steps_unattempted(self):
        actions = [dict(action="train"), dict(action="build"), dict(action="camera")]
        execute = Mock(return_value="receipt_unknown")
        skipped = Mock()
        run_batch(actions, 172, execute, skipped)
        execute.assert_called_once_with(actions[0], "172.1")
        self.assertEqual([call.args for call in skipped.call_args_list],
                         [(actions[1], "172.2", "receipt_unknown"),
                          (actions[2], "172.3", "receipt_unknown")])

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
