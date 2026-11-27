from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.bridge.xs_bridge import encode
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import resource_ledger
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import resource_allocation, workforce_context
from xs_fixtures import entity, sample


class ResourceLedgerTests(unittest.TestCase):
    def test_economy_prompts_surface_observed_training_spending_in_both_phases(self):
        center = entity(61, "town_center")
        before = sample(100, center, food=420)
        receipt = {"sequence": 3, "code": 2, "target": 61, "food_before": 420}
        after = replace(sample(101, center, food=380, receipt=receipt),
                        villager_food_cost=40)
        orders = [dict(action="train", sequence=3, game_s=101, target=61)]
        ledger = resource_ledger(after, [before], orders)

        self.assertEqual(command_from(dict(action="train", target=61), after, after), 2)
        for post_feudal in (False, True):
            with self.subTest(post_feudal=post_feudal):
                prompt = feudal_prompt(after, orders, {}, [], None, economy=ledger, post_feudal=post_feudal)
                self.assertIn("确认入库 0，确认训练支出 40，实际库存净变动 -40", prompt)
                self.assertIn("新人可接的工作", prompt)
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
        prompt = feudal_prompt(end, commands, {}, [], None, economy=totals)
        self.assertIn('"resource_ledger"', prompt)
        self.assertIn('"current_stock": 359', prompt)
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
        prompt = feudal_prompt(after, orders, {}, descriptions, None, economy=ledger, workforce=workforce,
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
        self.assertEqual(rejected["current_targets"], ["B51"])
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
