import json
from unittest import TestCase

from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import (
    OBJECTIVES_EXAMPLE, PENDING_ITEMS_SCHEMA, pending_item_view, review_pending_items, update_pending_items,
)
from aoe2_pilot.adapters.aoe2.xs.observation.prompt_context import SELF_TASK_GUIDE
from aoe2_pilot.adapters.aoe2.xs.observation.review_condition import evaluate_review, legacy_review, read_review_if
from aoe2_pilot.adapters.aoe2.xs.trials.records import pending_items_history
from xs_fixtures import entity, sample


class PendingReviewTests(TestCase):
    def test_objective_reply_example_is_valid_and_errors_point_to_the_field(self):
        reply = json.loads(next(line for line in SELF_TASK_GUIDE.splitlines() if line.startswith("{")))
        plan, = reply["pending_items"]
        parsed, feedback = update_pending_items(reply, {}, (), 7)
        self.assertEqual(feedback[0]["status"], "applied")
        self.assertEqual(parsed["todo-7-1"]["objectives"], plan["objectives"])

        for broken, path in (
                (dict(action="observe", objectives=plan["objectives"]), "pending_items[i].objectives"),
                (dict(action="batch", actions=[dict(action="gather", objectives=plan["objectives"])]),
                 "pending_items[i].objectives"),
                (dict(reply, pending_items=[dict(plan, objectives=[plan["objectives"]])]),
                 "pending_items[0].objectives")):
            with self.subTest(broken=broken):
                items, rows = update_pending_items(broken, {}, (), 8)
                self.assertEqual(items, {})
                self.assertEqual(rows[0]["status"], "invalid")
                self.assertEqual(rows[0]["correction"], dict(path=path, example=OBJECTIVES_EXAMPLE))

    def test_objective_edits_are_persisted_and_invalid_edits_keep_the_previous_tasks(self):
        plan = dict(status="active", purpose="发展经济", next_step="确认落点",
                    objectives=dict(buildings={"mill": 1}, villagers=8))
        items, _ = update_pending_items(dict(pending_items=[plan]), {}, (), 1)
        ident, = items
        change = dict(id=ident, status="active", reason="调整建筑", objectives=dict(buildings={"barracks": True}))
        unchanged, feedback = update_pending_items(dict(pending_items=[change]), items, (), 2)
        self.assertEqual(unchanged, items)
        self.assertIn("objectives.buildings", feedback[0]["reason"])

        change["objectives"] = dict(buildings={"barracks": 1}, villagers=8, stockpile={"food": 320})
        changed, _ = update_pending_items(dict(pending_items=[change]), items, (), 3)
        saved, _ = pending_items_history([dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA,
                                              items=changed)])
        self.assertEqual(saved[ident]["objectives"], change["objectives"])
        followup = dict(id=ident, status="active", reason="已有落点", next_step="让村民施工")
        carried, _ = update_pending_items(dict(pending_items=[followup]), saved, (), 4)
        self.assertEqual(carried[ident]["objectives"], change["objectives"])

    def test_legacy_disjunction_keeps_uncertain_branch_separate_from_wood_threshold(self):
        condition = legacy_review("食物入库明显增加或木材到60时")
        self.assertIsNone(read_review_if(condition))
        for wood, status in ((54, "unknown"), (60, "met"), (64, "met")):
            with self.subTest(wood=wood):
                self.assertEqual(evaluate_review(condition, dict(wood=dict(stock=wood))),
                                 dict(status=status, readings=[None, wood]))

    def test_all_checks_keep_missing_observations_unknown(self):
        condition = {"all": [dict(metric="gold_stock", op="gte", value=150),
                             dict(metric="farm_sites", op="gt", value=0)]}
        for gold, sites, status in ((None, ["T2"], "unknown"), (None, [], "pending"),
                                    (150, [], "pending"), (150, ["T2"], "met")):
            with self.subTest(gold=gold, sites=sites):
                facts = dict(gold=dict(stock=gold), farm=dict(dropoff_sites=sites))
                self.assertEqual(evaluate_review(condition, facts), dict(status=status, readings=[gold, len(sites)]))

    def test_unrecognized_legacy_text_cannot_trigger_review(self):
        for text in ("木材未到60时", "食物下降且农田完工或木材到60", "木材差不多够了"):
            with self.subTest(text=text):
                plan = dict(purpose="接续采食", next_step="回查", review_when=text,
                            review_if={"all": [dict(metric="unobserved", op="gte", value=1)]})
                items, _ = pending_items_history([dict(event="food_plan", plan=plan)])
                item, = items.values()
                self.assertNotIn("review_when", item)
                self.assertEqual(item["review_if"], {"all": [dict(text=text.removesuffix("时"))]})
                self.assertEqual(evaluate_review(item["review_if"], dict(wood=dict(stock=64)))["status"], "unknown")

    def test_conflicting_wait_keeps_prior_condition_and_does_not_affect_the_action(self):
        ident = "todo-1-1"
        before = dict(status="active", purpose="接续采食", next_step="回查田位", review_due_since=24,
                      review_if={"all": [dict(metric="wood_stock", op="gte", value=80)]})
        proposed = dict(id=ident, status="deferred", next_step="回查浆果；木材达 60 后开田",
                        review_if={"any": [dict(metric="wood_stock", op="gte", value=100),
                                           dict(metric="food_stock", op="lt", value=60)]})
        answer = dict(action="train", target=1, reason="调整建造预算", pending_items=[proposed])
        items, feedback = update_pending_items(answer, {ident: before}, (), 25)
        self.assertEqual(items, {ident: before})
        self.assertIn("木材库存 ≥ 60", feedback[0]["reason"])
        self.assertIn("木材库存 ≥ 100", feedback[0]["reason"])
        self.assertEqual(answer["action"], "train")

        for step in ("木材回 100 后开田", "准备开田，单块农田费用 60 木"):
            with self.subTest(step=step):
                corrected = dict(proposed, next_step=step)
                items, feedback = update_pending_items(dict(answer, pending_items=[corrected]), items, (), 26)
                self.assertEqual(items[ident]["review_if"], proposed["review_if"])
                self.assertNotIn("review_due_since", items[ident])
                self.assertEqual(items[ident]["next_step"], step)
                self.assertEqual(feedback[0]["status"], "applied")

    def test_new_condition_is_evaluated_at_the_next_observation(self):
        ident = "todo-25-2"
        stock = lambda value: dict(wood=dict(stock=value))
        before = dict(status="deferred", purpose="接续采食", next_step="确认田位", review_due_since=26,
                      review_if={"all": [dict(metric="wood_stock", op="gte", value=100)]})
        answer = dict(action="build", building="farm", reason="开第一块田，交付后再看能不能开第二块",
                      pending_items=[dict(id=ident, status="deferred", next_step="回查下一块田位",
                                          review_if={"all": [dict(metric="wood_stock", op="gte", value=60)]})])
        items, _ = update_pending_items(answer, {ident: before}, (), 26)
        items, reviews = review_pending_items(items, stock(45), 27)
        self.assertEqual(reviews[ident], dict(status="pending", readings=[45]))
        self.assertNotIn("review_due_since", items[ident])
        items, reviews = review_pending_items(items, stock(65), 29)
        self.assertEqual(reviews[ident], dict(status="met", readings=[65]))
        self.assertEqual(items[ident]["review_due_since"], 29)

    def test_resume_preserves_legacy_items_even_at_capacity_and_adopts_the_saved_condition(self):
        items = {f"todo-{index}-1": dict(status="active", purpose=f"其他事项 {index}", next_step="回看")
                 for index in range(1, 4)}
        plan = dict(purpose="接续采食", next_step="回查补粮", review_when="食物达100或确认羊群可采时",
                    review_if={"any": [dict(metric="food_stock", op="gte", value=100),
                                       dict(metric="farm_sites", op="gte", value=1)]})
        events = [dict(event="pending_items", turn=3, items=items), dict(event="food_plan", turn=4, plan=plan),
                  dict(event="food_plan_review", turn=5, status="met")]
        saved, feedback = pending_items_history(events)
        self.assertFalse(feedback)
        self.assertEqual({ident: saved[ident] for ident in items}, items)
        legacy = saved["legacy-food-plan"]
        self.assertNotIn("review_when", legacy)
        self.assertEqual((legacy["review_due_since"], legacy["review_if"]), (5, plan["review_if"]))
        self.assertEqual(evaluate_review(legacy["review_if"], dict(food=dict(stock=43), farm=dict(dropoff_sites=["M28"]))),
                         dict(status="met", readings=[43, 1]))
        ended = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items=items)
        self.assertEqual(pending_items_history([*events, ended]), (items, []))

        same = {"todo-3-1": dict(status="active", purpose=plan["purpose"], next_step=plan["next_step"], site="F1")}
        merged, _ = pending_items_history([dict(events[0], items=same), *events[1:]])
        self.assertEqual(merged, {"todo-3-1": dict(legacy, **same["todo-3-1"])})

    def test_resume_recovers_recorded_receipt_without_assuming_construction_completed(self):
        link = dict(action_id="43.1", action="build", status="unknown")
        item = dict(status="active", purpose="接续采食", next_step="造田", last_action=link, review_due_since=29)
        checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items={"todo-25-2": item})
        receipt = dict(turn=43, command=dict(action_id="43.1"), receipt=dict(sequence=9, code=4))
        feedback = dict(event="action_feedback", action_id="43.1", delivery="sent", receipt_status="accepted",
                        reason_code="build_attempted")
        self.assertEqual(pending_items_history([checkpoint])[0]["todo-25-2"]["last_action"], link)
        saved = pending_items_history([checkpoint, receipt])[0]["todo-25-2"]
        self.assertEqual(saved["last_action"]["status"], "accepted")
        saved = pending_items_history([checkpoint, receipt, feedback])[0]["todo-25-2"]
        self.assertEqual(saved["last_action"], dict(link, status="accepted", delivery="sent", receipt_status="accepted",
                                                 reason_code="build_attempted"))
        self.assertEqual((saved["status"], saved["review_due_since"]), ("active", 29))

    def test_resume_recovers_temporary_workers_from_receipt_after_the_item_checkpoint(self):
        link = dict(action_id="32.2", action="gather", status="unknown",
                    temporary_work_request=dict(resource="wood", review_resource="food"))
        item = dict(status="active", purpose="接续采食", next_step="回看田区", last_action=link)
        checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items={"todo-27-2": item})
        command = dict(action_id="32.2", action="gather", resource="wood", actors=[25, 26])
        receipt = dict(turn=32, command=command, receipt=dict(sequence=23, code=1))
        saved = pending_items_history([checkpoint, receipt])[0]["todo-27-2"]
        self.assertEqual(saved["temporary_work"], dict(action_id="32.2", resource="wood", review_resource="food",
                                                       actors=[25, 26]))
        self.assertNotIn("temporary_work_request", saved["last_action"])

    def test_staffing_dispatch_review_accumulates_only_matching_accepted_workers(self):
        condition = {"all": [dict(metric="wood_stock", op="gte", value=85)]}
        plan = dict(status="active", purpose="接续采食", next_step="回看田区", review_if=condition,
                    staffing_intent=dict(expected_resource="wood", actors=[11, 12, 13, 14]))
        items, _ = update_pending_items(dict(pending_items=[plan]), {}, (), 4)
        ident, = items

        def resume(items, *orders):
            checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items=items)
            return pending_items_history([checkpoint, *orders])[0]

        def receipt(turn, step, code, actors, **parameters):
            command = dict(action_id=f"{turn}.{step}", action="gather", resource="wood", actors=actors)
            command.update(parameters)
            return dict(turn=turn, receipt=dict(code=code), command=command)

        partial = receipt(4, 1, 1, [11, 12], remaining_actors=[13])
        refused = receipt(4, 2, 99, [13])
        queued = receipt(4, 3, 1, [14], queue=True)
        items = resume(items, partial, refused, queued)
        self.assertEqual(items[ident]["staffing_dispatches"], {"4.1": dict(resource="wood", actors=[11, 12])})
        self.assertEqual(resume(items, partial), items)

        change = dict(id=ident, status="active", reason="还需要补木材",
                      staffing_intent=dict(expected_resource="wood", actors=[12, 15]))
        follow_up = dict(id=ident, status="active", reason="已有交粮点", next_step="回看磨坊旁田区")
        items, _ = update_pending_items(dict(pending_items=[change, follow_up]), items, (), 5)
        items = resume(items, receipt(5, 1, 1, [12, 15, 16]))
        defer = dict(id=ident, status="deferred", reason="再看采食岗位",
                     staffing_intent=dict(expected_resource="food", actors=[]))
        items, _ = update_pending_items(dict(pending_items=[defer]), items, (), 6)

        snapshot = sample(20, entity(11, target=21), entity(12, target=22), entity(21, "wood"), entity(22, "farm"))
        allocation = dict(resources={"wood": dict(worker_ids=[11]), "food": dict(worker_ids=[12])},
                          staffing=dict(idle_ids=[], stalled_ids=[]))
        for wood, due in ((84, False), (85, True)):
            with self.subTest(wood=wood):
                items, reviews = review_pending_items(items, dict(wood=dict(stock=wood)), 7)
                view = pending_item_view(items[ident], (), snapshot=snapshot, allocation=allocation,
                                         jobs={}, review=reviews[ident])
                self.assertEqual("staffing_dispatch_review" in view, due)
        self.assertEqual(view["review_if"], condition)
        self.assertEqual([(row["id"], row["job"], row["accepted_dispatch"]["action_id"])
                          for row in view["staffing_dispatch_review"]],
                         [(11, "wood", "4.1"), (12, "food", "5.1"), (15, "not_observed", "5.1")])

    def test_legacy_search_enters_pending_list_once_and_closing_it_survives_resume(self):
        old = dict(event="resource_search_intent", intent=dict(resource="berries", since_game_s=13))
        saved, feedback = pending_items_history([old])
        ident, = saved
        self.assertEqual((saved[ident]["search_for"], feedback[0]["id"]), ("berries", ident))
        closed, _ = update_pending_items(dict(pending_items=[dict(id=ident, status="closed", reason="找到田位")]),
                                         saved, (), 9)
        checkpoint = dict(event="pending_items", schema_version=PENDING_ITEMS_SCHEMA, items=closed)
        self.assertEqual(pending_items_history([old, checkpoint]), ({}, []))
