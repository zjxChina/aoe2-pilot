from collections import deque
from unittest import TestCase
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.actions.action_preflight import check_batch_conflicts, require_market_review
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.action_evidence import recent_action_summary
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import pending_item_view, update_pending_items
from aoe2_pilot.adapters.aoe2.xs.runtime.action_batch import decision_actions, run_batch
from xs_fixtures import entity, sample


class ActionBatchTests(TestCase):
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

    def test_batch_order_and_observation_boundary(self):
        answers = [dict(action="gather"), dict(action="build"), dict(action="camera")]
        actions, deferred = decision_actions(dict(action="batch", actions=answers), allow_batch=True)
        self.assertEqual(deferred, ())
        execute = Mock(side_effect=[None, None, "camera_requires_new_view"])
        skipped = Mock()
        run_batch(actions, 171, execute, skipped)
        self.assertEqual([call.args for call in execute.call_args_list],
                         list(zip(answers, ["171.1", "171.2", "171.3"])))
        skipped.assert_not_called()
        for bad in ([answers[2], answers[0]], [], [dict(action="cancel_villager")]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decision_actions(dict(action="batch", actions=bad), allow_batch=True)
        self.assertEqual(decision_actions(answers[0], allow_batch=True), ((answers[0],), ()))

    def test_batch_budget_preserves_order_and_defers_the_rest(self):
        first = [dict(action="build", building="farm"), dict(action="build", building="farm"),
                 dict(action="build", building="mining_camp")]
        rest = [dict(action="gather", target="G27326"), None]
        actions, deferred = decision_actions(dict(action="batch", actions=[*first, *rest]), allow_batch=True)
        self.assertEqual(actions, tuple(first))
        self.assertEqual(deferred, tuple(rest))
        execute = Mock(return_value=None)
        skipped = Mock()
        run_batch(actions, 122, execute, skipped)
        self.assertEqual([call.args for call in execute.call_args_list],
                         list(zip(first, ["122.1", "122.2", "122.3"])))
        skipped.assert_not_called()

        camera = dict(action="camera")
        actions, deferred = decision_actions(dict(action="batch", actions=[*first[:2], camera, *rest]),
                                            allow_batch=True)
        self.assertEqual(actions[-1], camera)
        self.assertEqual(deferred, tuple(rest))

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
