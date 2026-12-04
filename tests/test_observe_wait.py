from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.observation.pending_item import review_pending_items, update_pending_items
from aoe2_pilot.adapters.aoe2.xs.observation.review_condition import read_review_if
from aoe2_pilot.adapters.aoe2.xs.runtime.observe_wait import read_wait_conditions, wait_for_observation
from xs_fixtures import entity, sample


class ObserveWaitTests(TestCase):
    def setUp(self):
        self.mill = dict(entity(20, "mill"), build_points=19, required_points=35)
        self.observed = replace(sample(46, self.mill, entity(5, food=10), food=0), feudal_state=1)
        self.conditions = read_wait_conditions([
            dict(event="resource_income", resource="food"),
            dict(event="building_finished", target="M20"),
        ], self.observed)

    def test_reads_income_during_the_model_call_even_if_a_later_sample_spent_it(self):
        deposited = sample(47, self.mill, entity(5, food=0), food=10)
        spent = sample(48, self.mill, entity(5, food=0), food=0)
        collector = Mock()
        collector.samples.return_value = [self.observed, deposited, spent]

        def wait(predicate, timeout):
            self.assertTrue(predicate(spent))
            return spent

        collector.wait.side_effect = wait
        self.assertEqual(wait_for_observation(collector, self.observed, self.conditions, 3), dict(
            status="observed", matched=dict(event="resource_income", resource="food", game_s=47, amount=10)))

    def test_waits_until_either_condition_matches(self):
        unchanged = replace(self.observed, game_s=47, food=10)
        finished = replace(sample(48, dict(self.mill, build_points=35), entity(5, food=10)), food=10)
        collector = Mock()
        history = [self.observed]
        collector.samples.side_effect = lambda: list(history)

        def wait(predicate, timeout):
            history.append(unchanged)
            self.assertFalse(predicate(unchanged))
            self.assertFalse(predicate(unchanged))
            history.append(finished)
            self.assertTrue(predicate(finished))
            return finished

        collector.wait.side_effect = wait
        self.assertEqual(wait_for_observation(collector, self.observed, self.conditions, 3), dict(
            status="observed", matched=dict(event="building_finished", target=20, game_s=48)))

    def test_validates_target_and_reports_research_transition_or_timeout(self):
        with self.assertRaisesRegex(ActionCheckError, "地|建筑") as error:
            read_wait_conditions([dict(event="building_finished", target="M29")], self.observed)
        self.assertEqual(error.exception.reason_code, "invalid_wait_condition")
        conditions = read_wait_conditions([dict(event="research_state_changed", target="feudal")], self.observed)
        researching = replace(self.observed, game_s=47, feudal_state=2)
        collector = Mock()
        collector.samples.return_value = [self.observed, researching]
        collector.wait.side_effect = lambda predicate, timeout: predicate(researching)
        self.assertEqual(wait_for_observation(collector, self.observed, conditions, 1), dict(status="observed", matched=dict(
            event="research_state_changed", target="feudal", game_s=47, previous=1, current=2)))
        collector.wait.side_effect = TimeoutError
        self.assertEqual(wait_for_observation(collector, self.observed, conditions, 1), dict(status="timeout"))
        self.assertEqual(collector.wait.call_args.kwargs["timeout"], 1)

    def test_saved_review_and_short_wait_recognize_the_same_past_completion(self):
        condition = dict(event="building_finished", target="M20")
        item = dict(status="deferred", purpose="安排采集", next_step="核对交付点",
                    review_if={"all": [condition, dict(metric="wood_stock", op="gte", value=60)]})
        items, _ = update_pending_items(dict(pending_items=[item]), {}, (), 8, snapshot=self.observed)
        ident, = items
        self.assertEqual(items[ident]["review_since_game_s"], 46)
        finished = sample(47, dict(self.mill, build_points=35), wood=55)
        later = sample(48, wood=65)
        history = [self.observed, finished, later]
        collector = Mock()
        collector.samples.return_value = history
        collector.wait.side_effect = lambda predicate, timeout: predicate(later)
        short = wait_for_observation(collector, self.observed, read_wait_conditions([condition], self.observed), 2)
        updated, reviews = review_pending_items(items, dict(wood=dict(stock=65)), 9, snapshot=later, samples=history)
        self.assertEqual(reviews[ident], dict(status="met", readings=[short["matched"], 65]))
        self.assertEqual(updated[ident]["review_due_since"], 9)

    def test_named_worker_deliveries_accumulate_in_the_same_wait_and_review(self):
        center = entity(40, "town_center")
        farmer = entity(1, target=40, action=609, food=8)
        peer = entity(2, target=40, action=609, food=5)
        start = sample(100, center, farmer, peer, food=30)
        midway = sample(101, center, farmer, dict(peer, food=0), food=35)
        done = sample(102, center, dict(farmer, food=0), dict(peer, food=0), food=43)
        event = dict(event="workers_delivered", actors=[1, 2], resource="food")
        plan = dict(status="deferred", purpose="改派前确认交粮", next_step="决定新岗位", review_if={"all": [event]})
        saved, _ = update_pending_items(dict(pending_items=[plan]), {}, (), 8, snapshot=start)
        ident, = saved
        _, checks = review_pending_items(saved, {}, 9, snapshot=midway, samples=[start])
        self.assertEqual(checks[ident], dict(status="pending", readings=[dict(delivery_game_s={2: 101},
                                                                           unconfirmed_actors=[1])]))
        _, checks = review_pending_items(saved, {}, 10, snapshot=done, samples=[start, midway])
        collector = Mock()
        collector.samples.return_value = [start, midway, done]
        collector.wait.side_effect = lambda predicate, timeout: predicate(done)
        short = wait_for_observation(collector, start, read_wait_conditions([event], start), 2)
        self.assertEqual(short["matched"]["delivery_game_s"], {1: 102, 2: 101})
        self.assertEqual(checks[ident], dict(status="met", readings=[dict(delivery_game_s={1: 102, 2: 101},
                                                                       unconfirmed_actors=[])]))

    def test_wait_and_saved_review_use_the_same_newer_sample_in_one_game_second(self):
        center = entity(40, "town_center")
        worker = entity(5, target=40, action=609, food=10)
        start = replace(sample(46, center, self.mill, worker, food=0), feudal_state=1)
        compact = replace(start, game_s=47, view_scope="compact")
        updated = replace(sample(47, center, dict(self.mill, build_points=35), dict(worker, food=0), food=10),
                          view_scope="full", view_request=1, feudal_state=2)
        later = replace(sample(48, center, dict(worker, food=0), food=0), feudal_state=2)
        history = [start, compact, updated, later]
        for event in (dict(event="resource_income", resource="food"),
                      dict(event="workers_delivered", resource="food", actors=[5]),
                      dict(event="building_finished", target="M20"),
                      dict(event="research_state_changed", target="feudal")):
            with self.subTest(event=event):
                collector = Mock()
                collector.samples.return_value = history

                def wait(predicate, timeout):
                    if not predicate(later):
                        raise TimeoutError
                    return later

                collector.wait.side_effect = wait
                short = wait_for_observation(collector, start, read_wait_conditions([event], start), 2)
                self.assertEqual(short["status"], "observed")
                self.assertEqual(short["matched"]["game_s"], 47)
                expected = short["matched"]
                if event["event"] == "workers_delivered":
                    expected = dict(delivery_game_s={5: 47}, unconfirmed_actors=[])
                plan = dict(status="deferred", purpose="回查进度", next_step="继续安排", review_if={"all": [event]})
                saved, _ = update_pending_items(dict(pending_items=[plan]), {}, (), 8, snapshot=start)
                ident, = saved
                _, checks = review_pending_items(saved, {}, 9, snapshot=later, samples=history)
                self.assertEqual(checks[ident], dict(status="met", readings=[expected]))

    def test_mixed_wait_ends_on_either_confirmed_income_or_current_stock(self):
        worker = entity(5, food=10)
        start = sample(46, worker, food=35)
        income = dict(event="resource_income", resource="food")
        stock = dict(metric="food_stock", op="gte", value=50)
        conditions = read_wait_conditions([income, stock], start)
        self.assertEqual(read_review_if({"any": [income, stock]}, snapshot=start), {"any": conditions})
        for current, matched in (
            (sample(47, dict(worker, food=0), food=45), dict(income, game_s=47, amount=10)),
            (sample(47, worker, food=51), dict(stock, game_s=47, observed_value=51)),
        ):
            with self.subTest(matched=matched):
                collector = Mock()
                collector.samples.return_value = [start, current]

                def wait(predicate, timeout):
                    self.assertTrue(predicate(current))
                    return current

                collector.wait.side_effect = wait
                self.assertEqual(wait_for_observation(collector, start, conditions, 2),
                                 dict(status="observed", matched=matched))

    def test_stock_wait_reads_four_resources_from_the_latest_sample(self):
        start = sample(46, food=40, wood=55)
        previous = replace(sample(47, food=60), minerals={"gold": 0})
        current = replace(sample(48, food=49, wood=62), minerals={"stone": 10})
        collector = Mock()
        collector.samples.return_value = [start, previous, current]

        def wait(predicate, timeout):
            if not predicate(current):
                raise TimeoutError
            return current

        collector.wait.side_effect = wait
        for check, observed_value in (
            (dict(metric="food_stock", op="gte", value=50), None),
            (dict(metric="gold_stock", op="lte", value=0), None),
            (dict(metric="wood_stock", op="gt", value=60), 62),
            (dict(metric="stone_stock", op="lt", value=11), 10),
        ):
            with self.subTest(check=check):
                result = wait_for_observation(collector, start, read_wait_conditions([check], start), 2)
                expected = dict(status="timeout") if observed_value is None else dict(
                    status="observed", matched=dict(check, game_s=48, observed_value=observed_value))
                self.assertEqual(result, expected)

    def test_wait_rejects_invalid_comparisons_and_frame_dependent_metrics(self):
        for condition in (dict(metric="food_stock", op="gte", value=True),
                          dict(metric="food_stock", op="eq", value=50),
                          dict(metric="food_stock", op="gte", value=float("nan")),
                          dict(metric="farm_sites", op="gt", value=0)):
            with self.subTest(condition=condition):
                with self.assertRaises(ActionCheckError) as error:
                    read_wait_conditions([condition], self.observed)
                self.assertEqual(error.exception.reason_code, "invalid_wait_condition")
