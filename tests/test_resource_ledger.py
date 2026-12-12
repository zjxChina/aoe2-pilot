from dataclasses import replace
import json
import unittest

from PIL import Image

from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import encode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.actions.action_feedback import ActionCheckError
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import resource_comparison, resource_ledger
from aoe2_pilot.adapters.aoe2.xs.observation.turn_observation import describe_feudal_turn, observe_turn
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import resource_allocation, staffing_context, workforce_context
from xs_fixtures import entity, sample


class ResourceLedgerTests(unittest.TestCase):
    def test_resource_comparison_distinguishes_known_costs_and_current_work_for_every_stock(self):
        stocks = {"food": 359, "wood": 1285, "gold": 100, "stone": None}
        targets = {"food": ["B51"], "wood": ["W52", "W52"], "gold": [], "stone": ["S53"]}
        allocation = dict(resources={kind: dict(stock=stock, workers=i, current_targets=targets[kind])
                                     for i, (kind, stock) in enumerate(stocks.items())})
        allocation["resources"]["food"]["recently_rejected_targets"] = ["B51"]
        ledger = dict(window_game_s=180, resources={
            kind: dict(observed_income=10, observed_spending=spending, orders_without_confirmed_cost={})
            for kind, spending in zip(stocks, (100, 25, 0, 0))})
        ledger["resources"]["wood"]["orders_without_confirmed_cost"] = {"build_lumber_camp": 1}
        comparison = resource_comparison(ledger, allocation, {"food": 500, "wood": 120, "gold": 200, "stone": 750})
        rows = comparison["resources"]
        self.assertEqual(comparison["window_game_s"], 180)
        self.assertEqual(rows["food"]["known_plan_shortfall"], 141)
        self.assertEqual(rows["food"]["available_target_count"], 0)
        self.assertEqual(rows["wood"]["stock_as_multiple_of_confirmed_spending"], 51.4)
        self.assertEqual(rows["wood"]["known_plan_shortfall"], 0)
        self.assertEqual(rows["wood"]["available_target_count"], 1)
        self.assertEqual(rows["wood"]["orders_without_confirmed_cost"], {"build_lumber_camp": 1})
        self.assertEqual(rows["gold"]["known_plan_shortfall"], 100)
        self.assertNotIn("stock_as_multiple_of_confirmed_spending", rows["gold"])
        self.assertEqual(rows["stone"]["known_plan_cost"], 750)
        self.assertNotIn("known_plan_shortfall", rows["stone"])

    def test_staffing_pairs_unassigned_workers_with_pending_births_and_food(self):
        workforce = dict(idle_ids=[11], stalled_ids=[12, 13], stall_window_game_s=20)
        production = dict(centers=[dict(id=10, accepted_pending_birth_at_least=2),
                                   dict(id=20, accepted_pending_birth_at_least=None)],
                          population_room=5, villager_food_cost=50)
        food = dict(stock=110, workers=3, net=-40, income_seen=60, spending_seen=100, spending_by_action={"train": 100},
                    current_targets=["P50", "B56", "F70"], recently_rejected_targets=["F70"])
        wood = dict(stock=3200, workers=23, net=160, current_targets=["W90"])
        allocation = dict(window_game_s=30, resources={"food": food, "wood": wood})
        context = staffing_context(workforce, production, allocation, ["P50"])
        self.assertEqual(context["waiting_for_work"], 3)
        self.assertEqual(context["pending_births_at_least"], 2)
        self.assertEqual(context["centers_with_unknown_pending_births"], [20])
        self.assertEqual(context["food_window"]["training_spent_confirmed"], 100)
        self.assertEqual(context["current_gather_targets"], {"food": ["B56"], "wood": ["W90"]})
        self.assertEqual(context["resource_balance"], {"food": {"stock": 110, "net": -40, "workers": 3},
                                                       "wood": {"stock": 3200, "net": 160, "workers": 23}})
        prompt = feudal_prompt(sample(30), [], {}, [], None, allocation=dict(allocation, staffing=context))
        self.assertLess(prompt.index('"resource_balance"'), prompt.index('"resources"'))

    def test_economy_distinguishes_old_jobs_from_confirmed_sources_and_tracks_transfer(self):
        deer = dict(entity(51, "hunt", food=40), predator=False)
        farm = dict(entity(52, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        unfinished = dict(farm, id=53, build_points=3, hit_points=96)
        tree = entity(54, "wood", wood=100)
        hunter = entity(21, action=609, target=51)
        farmer = entity(22, action=609, target=52)
        prior = sample(98, deer, farm, unfinished, tree, hunter, farmer)
        before = sample(100, farm, unfinished, tree, hunter, farmer)
        after = sample(102, farm, unfinished, tree, dict(hunter, target=54), farmer)
        order = dict(action="gather", resource="wood", target=54, actors=[21], game_s=101)
        for snap, history, commands in ((before, [prior], []), (after, [prior, before], [order])):
            view = observe_turn(snap, Image.new("RGB", (1616, 909)), history, (), commands,
                                feudal_trial=True, map_actions=True)
            observation = describe_feudal_turn(view, history, commands, (), {}, None, post_feudal=False)
            rows = observation.allocation["resources"]
            expected = {"farm_target_confirmed": [22]}
            if snap is before:
                expected["source_unconfirmed"] = [21]
            self.assertEqual(rows["food"]["worker_source_status"], expected)
            options = observation.allocation["resource_report"]["food"]
            self.assertEqual((options["farms_open_in_view"], options["farms_in_construction"],
                              options["farms_occupied"]), (0, 1, 1))
            if snap is after:
                self.assertEqual(rows["wood"]["worker_source_status"], {"resource_target_confirmed": [21]})
                dispatch = observation.allocation["recent_gather_order"]
                self.assertEqual(dispatch["previous_recorded_jobs"], {"food": [21]})
                self.assertEqual(dispatch["current_target_matches"], [21])

    def test_explicit_resource_must_match_the_kind_or_its_stock(self):
        sheep = entity(51, "livestock", food=100)
        deer = dict(entity(52, "hunt", food=100), predator=False)
        worker = entity(21)
        snapshot = sample(100, sheep, deer, worker)
        for target, kind in (("F51", "livestock"), ("D52", "hunt")):
            answer = dict(action="gather", target=target, actors=[21])
            for resource in ("food", kind):
                with self.subTest(target=target, resource=resource):
                    order = parse_decision(dict(answer, resource=resource), snapshot.entities,
                                           map_actions=True, feudal=True)
                    self.assertEqual(order["resource"], kind)
                    self.assertEqual(command_from(order, snapshot, snapshot), 1)
            unrelated = "hunt" if kind == "livestock" else "livestock"
            with self.assertRaisesRegex(ValueError, "与所声明"):
                parse_decision(dict(answer, resource=unrelated), snapshot.entities, map_actions=True, feudal=True)

    def test_economy_prompt_surfaces_recent_observed_income_in_every_research_state(self):
        food = entity(51, "berries", food=100)
        gold = entity(52, "gold", wood=100)
        worker = entity(21, action=609, target=51, food=10)
        miner = dict(entity(22, action=609, target=52), gold=10)
        earlier = replace(sample(50, food, gold, worker, miner, food=100), minerals={"gold": 20})
        outside_window = replace(sample(51, food, gold, dict(worker, food=0), miner, food=110), minerals={"gold": 20})
        before = replace(sample(99, food, gold, dict(worker, food=0), miner, food=110), minerals={"gold": 20})
        after = replace(sample(100, food, gold, dict(worker, food=0), dict(miner, gold=0), food=110),
                        minerals={"gold": 30}, age=0, feudal_state=2)
        history = [earlier, outside_window, before]
        for state in (1, 2, 4):
            with self.subTest(state=state):
                current = replace(after, feudal_state=state)
                view = observe_turn(current, Image.new("RGB", (1616, 909)), history, (), (),
                                    feudal_trial=True, map_actions=True)
                observation = describe_feudal_turn(view, history, (), (), {}, None, post_feudal=False)
                prompt = feudal_prompt(current, [], {}, [], None, research_queue=observation.research_queue,
                                       allocation=observation.allocation)
                line = next(line for line in prompt.splitlines() if line.startswith("当前调配表："))
                economy = json.loads(line.removeprefix("当前调配表："))
                self.assertEqual(economy["window_game_s"], 1)
                self.assertEqual({kind: (row["workers"], row["income_seen"]) for kind, row in economy["resources"].items()},
                                 {"food": (1, 0), "wood": (0, 0), "gold": (1, 10), "stone": (0, 0)})
                self.assertNotIn("研发期间经济：", prompt)

    def test_economy_prompts_surface_observed_training_spending_in_both_phases(self):
        center = entity(61, "town_center")
        before = sample(100, center, food=420)
        receipt = {"sequence": 3, "code": 2, "target": 61, "food_before": 420}
        after = replace(sample(101, center, food=380, receipt=receipt),
                        villager_food_cost=40)
        orders = [dict(action="train", sequence=3, game_s=101, target=61)]
        ledger = resource_ledger(after, [before], orders)
        allocation = resource_allocation(workforce_context(after, [before]), ledger, [])

        self.assertEqual(command_from(dict(action="train", target=61), after, after), 2)
        for post_feudal in (False, True):
            with self.subTest(post_feudal=post_feudal):
                prompt = feudal_prompt(after, orders, {}, [], None, allocation=allocation, post_feudal=post_feudal)
                self.assertIn('"net": -40, "income_seen": 0, "spending_seen": 40, "spending_by_action": {"train": 40}', prompt)
                self.assertNotIn("再排一名村民", prompt)

    def test_matches_farmer_delivery_and_accounts_for_training_once(self):
        worker = entity(21, target=45, food=10)
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        before = sample(100, worker, farm, food=399)
        delivery = sample(101, dict(worker, food=0), farm, food=409)
        receipt = {"sequence": 3, "code": 2, "target": 61, "food_before": 409}
        train = sample(102, dict(worker, food=0), farm, food=359, receipt=receipt)
        end = replace(train, game_s=103)
        commands = [dict(action="train", sequence=3, game_s=102, target=61)]

        totals = resource_ledger(end, [before, delivery, train], commands)
        food = totals["resources"]["food"]
        self.assertEqual(food["income_by_source"], {"farm": 10})
        self.assertEqual(food["spending_by_action"], {"train": 50})
        self.assertEqual(food["unattributed_net_change"], 0)
        self.assertEqual(totals["farms_with_current_worker"], 1)
        allocation = resource_allocation(workforce_context(end, []), totals, [])
        prompt = feudal_prompt(end, commands, {}, [], None, allocation=allocation)
        self.assertIn('"stock": 359', prompt)
        self.assertIn('"spending_by_action": {"train": 50}', prompt)
        self.assertNotIn("can_research_now", prompt)
        self.assertNotIn("还差", prompt)

    def test_does_not_guess_cost_when_a_carry_change_masks_the_debit(self):
        worker = entity(21, food=10)
        before = sample(100, worker, food=100)
        receipt = {"sequence": 3, "code": 2, "target": 61, "food_before": 100}
        after = sample(101, dict(worker, food=0), food=60, receipt=receipt)
        commands = [dict(action="train", sequence=3, game_s=101, target=61)]
        food = resource_ledger(after, [before], commands)["resources"]["food"]
        self.assertEqual(food["observed_spending"], 0)
        self.assertEqual(food["orders_without_confirmed_cost"], {"train": 1})
        self.assertEqual(food["unattributed_net_change"], -40)

    def test_control_joins_receipt_and_delayed_training_cost_once(self):
        before = replace(sample(16, food=200), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=1, code=2, target=61, game_s=17, food_before=200, backend="aoe2control")
        accepted = replace(before, game_s=18, receipt=receipt)
        paid = replace(before, game_s=19, food=150, queued_units={"villager": 1})
        order = dict(action="train", sequence=1, target=61, game_s=17)
        old = resource_ledger(accepted, [before], [order])["resources"]["food"]
        self.assertEqual(old["orders_without_confirmed_cost"], {"train": 1})
        current = resource_ledger(paid, [before, accepted], [order, order.copy()], include_order_evidence=True)
        self.assertEqual(current["resources"]["food"]["spending_by_action"], {"train": 50})
        proof, = current["order_evidence"]
        self.assertEqual((proof["command_game_s"], proof["receipt_observed_game_s"], proof["effect_game_s"]),
                         (17, 18, 19))

    def test_control_counts_delayed_debit_only_when_opening_stock_excludes_it(self):
        before = replace(sample(16, food=200), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=1, code=2, target=61, game_s=17, food_before=200)
        accepted = replace(before, game_s=18, receipt=receipt)
        debited = replace(before, game_s=19, food=150)
        enqueued = replace(debited, game_s=20, queued_units={"villager": 1})
        end = replace(enqueued, game_s=48)
        order = dict(action="train", sequence=1, target=61, game_s=17)
        for seconds, prior, spending in ((32, 200, 50), (30, 200, 50), (29, 150, 0)):
            with self.subTest(seconds=seconds):
                ledger = resource_ledger(end, [before, accepted, debited, enqueued], [order],
                                         window_game_s=seconds, include_order_evidence=True)
                food = ledger["resources"]["food"]
                self.assertEqual((food["opening_stock"], food["observed_spending"], food["unattributed_net_change"]),
                                 (prior, spending, 0))
                if spending:
                    proof, = ledger["order_evidence"]
                    self.assertEqual((proof["debit_game_s"], proof["effect_game_s"]), (19, 20))
                else:
                    self.assertEqual(ledger["order_evidence"], [])

    def test_control_uses_unchanged_receipt_queue_to_isolate_a_later_debit(self):
        worker = entity(21, food=10)
        before = replace(sample(234, worker, food=84), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=22, code=2, target=61, game_s=235, food_before=84, training_queue=dict(
            item="villager", pending_before=0, pending_after=0,
        ))
        accepted = replace(before, game_s=236, food=94, receipt=receipt, entities={21: dict(worker, food=0)})
        paid = replace(accepted, game_s=237, food=44, receipt=None, queued_units={"villager": 1})
        order = dict(action="train", sequence=22, target=61, game_s=235)
        for opening_s in (234, 233):
            with self.subTest(opening_s=opening_s):
                result = resource_ledger(paid, [replace(before, game_s=opening_s), accepted],
                                         [order], include_order_evidence=True)
                proof, = result["order_evidence"]
                self.assertEqual((proof["amount"], proof["effect_game_s"]), (50, 237))
                self.assertEqual(result["resources"]["food"]["observed_spending"], 50)

        late = replace(paid, game_s=239)
        result = resource_ledger(late, [before, accepted], [order], include_order_evidence=True)
        self.assertEqual(result["resources"]["food"]["observed_spending"], 0)
        inconsistent = replace(accepted, queued_units={"villager": 1})
        result = resource_ledger(paid, [replace(before, game_s=233), inconsistent],
                                 [order], include_order_evidence=True)
        self.assertEqual(result["order_evidence"][0]["reason"], "effect_window_unobserved")

    def test_control_leaves_simultaneous_deliveries_and_overlapping_orders_uncertain(self):
        worker = entity(21, food=10)
        before = replace(sample(16, worker, food=200), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=1, code=2, target=61, game_s=17, food_before=200, training_queue=dict(
            item="villager", pending_before=0, pending_after=0,
        ))
        accepted = replace(before, game_s=18, receipt=receipt)
        paid = replace(accepted, game_s=19, receipt=None, food=160, queued_units={"villager": 1},
                       entities={21: dict(worker, food=0)})
        order = dict(action="train", sequence=1, target=61, game_s=17)
        result = resource_ledger(paid, [before, accepted], [order], include_order_evidence=True)
        self.assertEqual(result["order_evidence"][0]["reason"], "possible_delivery")

        second = dict(order, sequence=2, game_s=18)
        overlapping = replace(paid, food=150, entities=before.entities,
                              receipt=dict(receipt, sequence=2, game_s=18))
        result = resource_ledger(overlapping, [before, accepted], [order, second], include_order_evidence=True)
        self.assertEqual(result["resources"]["food"]["observed_spending"], 0)
        self.assertEqual([row["reason"] for row in result["order_evidence"]],
                         ["effect_window_unobserved", "overlapping_orders"])

    def test_control_keeps_pre_window_order_as_overlap_evidence(self):
        before = replace(sample(16, food=200), backend="aoe2control", queued_units={"villager": 0})
        receipt = dict(sequence=1, code=2, target=61, game_s=17, food_before=200)
        accepted = replace(before, game_s=18, receipt=receipt)
        second_accepted = replace(before, game_s=20, receipt=dict(receipt, sequence=2, game_s=19))
        paid = replace(before, game_s=21, food=150, queued_units={"villager": 1})
        order = dict(action="train", sequence=1, target=61, game_s=17)
        second = dict(order, sequence=2, game_s=19)
        ledger = resource_ledger(paid, [before, accepted, second_accepted], [order, second],
                                 window_game_s=3, include_order_evidence=True)
        proof, = ledger["order_evidence"]
        self.assertEqual((proof["sequence"], proof["reason"]), (2, "overlapping_orders"))
        self.assertEqual(ledger["resources"]["food"]["observed_spending"], 0)

    def test_gather_feedback_lists_all_blocked_workers_and_existing_targets(self):
        ready, stalled, builder, gathering = (entity(21), entity(22, action=613), entity(23, action=602),
                                               entity(24, target=51, action=609))
        berries = entity(51, "berries", food=70)
        snapshot = sample(100, ready, stalled, builder, gathering, berries)
        view = observe_turn(snapshot, Image.new("RGB", (800, 600)), (), (), (),
                            feudal_trial=True, map_actions=True)
        states = {row["id"]: row["assignment_state"] for row in view.descriptions if row["kind"] == "worker"}
        self.assertEqual(states, {21: "idle", 22: "requires_reassign", 23: "building", 24: "requires_reassign"})
        gather = dict(action="gather", actors=[21, 22, 23, 24], target=51)
        with self.assertRaises(ActionCheckError) as blocked:
            command_from(gather, snapshot, snapshot)
        self.assertEqual(blocked.exception.reason_code, "worker_unavailable")
        self.assertEqual([row["id"] for row in blocked.exception.details["workers"]], [22, 23, 24])
        self.assertEqual(blocked.exception.details["already_targeted"], [24])

        with self.assertRaises(ActionCheckError) as duplicate:
            command_from(dict(gather, actors=[24], reassign=True), snapshot, snapshot)
        self.assertEqual(duplicate.exception.reason_code, "gather_already_targeted")
        self.assertEqual(command_from(dict(gather, actors=[21, 22], reassign=True), snapshot, snapshot), 5)

    def test_military_spending_replays_actual_debits_and_leaves_masked_cost_unknown(self):
        worker = entity(21, food=10)
        before = replace(sample(100, worker, food=117), minerals={"gold": 190})
        receipt = dict(sequence=47, code=2, target=61, food_before=117, gold_before=190)
        paid = replace(sample(101, worker, food=67, receipt=receipt), minerals={"gold": 170},
                       military_options={"militia": {"cost": {"food": 50, "gold": 20, "stone": -1}}})
        old = dict(action="train_military", sequence=47, game_s=101, unit="militia", target=61)
        rows = resource_ledger(paid, [before], [old])["resources"]
        self.assertEqual(rows["food"]["spending_by_action"], {"train_military": 50})
        self.assertEqual(rows["gold"]["spending_by_action"], {"train_military": 20})
        self.assertEqual(rows["stone"]["orders_without_confirmed_cost"], {})

        new = dict(old, training_cost={"food": 50, "gold": 20})
        masked = replace(paid, food=77, entities={21: dict(worker, food=0)})
        rows = resource_ledger(masked, [before], [new])["resources"]
        self.assertEqual(rows["food"]["orders_without_confirmed_cost"], {"train_military": 1})
        self.assertEqual(rows["gold"]["spending_by_action"], {"train_military": 20})

    def test_allocation_pairs_current_workforce_with_new_typed_destinations(self):
        quarry, berries = entity(41, "stone"), entity(51, "berries")
        worker = entity(21, target=41)
        before = replace(sample(100, quarry, worker, food=240), minerals={"stone": 300})
        receipt = {"sequence": 3, "code": 2, "target": 61, "food_before": 240}
        after = replace(sample(101, worker, berries, food=190, receipt=receipt), minerals={"stone": 320})
        orders = [dict(action="train", sequence=3, game_s=101, target=61)]
        workforce = workforce_context(after, [before])
        ledger = resource_ledger(after, [before], orders)
        descriptions = [berries, dict(id=61, kind="farm", work_state="occupied"),
                        dict(id=62, kind="farm", work_state="open")]
        allocation = resource_allocation(workforce, ledger, descriptions)
        self.assertEqual(allocation["resources"]["food"]["current_targets"], ["B51", "P62"])
        self.assertEqual(allocation["resources"]["stone"]["worker_ids"], [21])
        self.assertEqual(allocation["resources"]["stone"]["current_targets"], [])
        self.assertEqual(allocation["resources"]["stone"]["net"], 20)
        prompt = feudal_prompt(after, orders, {}, descriptions, None, workforce=workforce,
                               allocation=allocation)
        self.assertIn('"current_targets": ["B51", "P62"]', prompt)

        proposed = dict(action="gather", actors=[21], resource="food", target="B51", reassign=True)
        parsed = parse_decision(proposed, after.entities, feudal=True, map_actions=True)
        self.assertEqual(parsed, dict(action="gather", actors=[21], target=51, resource="berries", reassign=True))
        with self.assertRaisesRegex(ValueError, "属于 stone"):
            parse_decision(dict(proposed, target="S41"), {**after.entities, 41: quarry}, feudal=True, map_actions=True)
        with self.assertRaisesRegex(ValueError, "本帧"):
            parse_decision(dict(proposed, target="S41"), after.entities, feudal=True, map_actions=True)

        rejected = resource_allocation(workforce, ledger, descriptions, rejected_targets={62})["resources"]["food"]
        self.assertEqual(rejected["current_targets"], ["B51", "P62"])
        self.assertEqual(rejected["recently_rejected_targets"], ["P62"])

    def test_whole_group_reassignment_keeps_the_model_order_and_xs_limit(self):
        selected = [27, 24, 21, 26, 23, 25, 22]
        miners = [entity(ident, target=41) for ident in selected]
        tree = entity(51, "wood", wood=100)
        view = sample(101, *miners, entity(41, "stone"), tree)
        proposed = dict(action="gather", actors=selected, target="W51", resource="wood", reassign=True)
        parsed = parse_decision(proposed, view.entities, feudal=True, map_actions=True)
        self.assertEqual(parsed["actors"], selected[:6])
        self.assertEqual(parsed["remaining_actors"], selected[6:])
        verb = command_from(parsed, view, view)
        self.assertEqual(encode(123, 1, verb, parsed["target"], parsed["actors"]),
                         encode(123, 1, 5, 51, selected[:6]))
        with self.assertRaisesRegex(ValueError, "己方村民"):
            parse_decision(dict(proposed, actors=selected + [99]), view.entities, feudal=True, map_actions=True)

    def test_pairs_wood_and_mineral_deliveries_and_matches_a_house_debit(self):
        logger = entity(21, target=45, wood=10)
        miner = dict(entity(22, target=46), gold=10)
        quarryman = dict(entity(23, target=47), stone=5)
        sources = [entity(45, "wood"), entity(46, "gold"), entity(47, "stone")]
        before = replace(sample(100, logger, miner, quarryman, *sources, wood=100),
                         minerals={"gold": 0, "stone": 0})
        delivery = replace(sample(101, dict(logger, wood=0), dict(miner, gold=0),
                                  dict(quarryman, stone=0), wood=110), minerals={"gold": 10, "stone": 5})
        house_order = dict(action="build", building="house", sequence=3, game_s=102, target=70, point=[6.5, 5])
        receipt = {"sequence": 3, "code": 4, "target": 70, "wood_before": 110}
        house = entity(51, "house", position=(6, 5, 0))
        end = replace(sample(102, house, wood=85, receipt=receipt), minerals=delivery.minerals)
        stocks = resource_ledger(end, [before, delivery], [house_order])["resources"]
        self.assertEqual(stocks["wood"]["income_by_source"], {"wood": 10})
        self.assertEqual(stocks["wood"]["spending_by_action"], {"build_house": 25})
        self.assertEqual(stocks["gold"]["income_by_source"], {"gold": 10})
        self.assertEqual(stocks["stone"]["income_by_source"], {"stone": 5})
        self.assertEqual(stocks["wood"]["unattributed_net_change"], 0)

        failed = replace(end, entities={})
        wood = resource_ledger(failed, [before, delivery], [house_order])["resources"]["wood"]
        self.assertEqual(wood["orders_without_confirmed_cost"], {"build_house": 1})
        self.assertEqual(wood["unattributed_net_change"], -25)

    def test_missing_mineral_stock_does_not_become_zero_or_create_income(self):
        before = sample(100)
        after = replace(sample(101), minerals={"gold": 10})
        stocks = resource_ledger(after, [before], [])["resources"]
        self.assertIsNone(stocks["gold"]["opening_stock"])
        self.assertIsNone(stocks["gold"]["net_change"])
        self.assertIsNone(stocks["stone"]["current_stock"])
        self.assertEqual(stocks["gold"]["observed_income"], 0)

    def test_counts_only_matched_load_when_the_stock_gain_is_larger(self):
        miner = dict(entity(22, target=46), gold=9)
        before = replace(sample(100, miner, entity(46, "gold")), minerals={"gold": 100})
        after = replace(sample(101, dict(miner, gold=0)), minerals={"gold": 110})
        gold = resource_ledger(after, [before], [])["resources"]["gold"]
        self.assertEqual(gold["income_by_source"], {"gold": 9})
        self.assertEqual(gold["unattributed_net_change"], 1)
