from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import load_economy_knowledge, select_economy_cards
from aoe2_pilot.adapters.aoe2.xs.observation.farm_work import farm_assignments
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.food_transition import (
    food_context, food_dispatch_summary, update_food_plan, update_food_recovery,
)
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import food_budget, resource_ledger
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import workforce_context
from xs_fixtures import entity, sample


def full(second, *entities, food=25):
    return replace(sample(second, *entities, food=food), view_scope="full")


class FoodTransitionTests(unittest.TestCase):
    def test_farm_gather_uses_newest_occupation_and_rejects_multiple_workers(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        worker, farmer = entity(21), entity(22, target=45)
        open_view = full(10, farm, worker, entity(22))
        occupied = full(11, farm, worker, farmer)
        order = dict(action="gather", target=45, actors=[21])
        self.assertEqual(command_from(order, open_view, open_view), 1)
        with self.assertRaisesRegex(ValueError, "农田 45 已有村民 22"):
            command_from(order, open_view, occupied)
        with self.assertRaisesRegex(ValueError, "一次只能安排一名村民"):
            command_from(dict(order, actors=[21, 22]), open_view, open_view)
        incomplete = full(11, dict(farm, build_points=0, hit_points=1), worker)
        with self.assertRaisesRegex(ValueError, "尚未完工"):
            command_from(order, open_view, incomplete)

        center = entity(10, "town_center")
        delivering = full(11, center, farm, worker, dict(farmer, target=10, food=10))
        assignments = farm_assignments(delivering, occupied)
        self.assertEqual(assignments[45], dict(state="uncertain", workers=[], possible_workers=[22]))
        self.assertEqual(command_from(order, occupied, delivering), 1)

    def test_current_source_interruption_is_visible_even_if_older_food_was_delivered(self):
        worker, berry = entity(21), entity(45, "berries", food=10)
        before = replace(full(100, dict(worker, food=10, target=45), berry, food=380), age=0)
        delivery = replace(full(101, worker, berry, food=390), age=0)
        now = replace(full(120, worker, food=390), age=0)
        history = [before, delivery]
        foods = food_context(now, history, [], set())
        budget = food_budget(now, resource_ledger(now, history, []), 500)
        summary = food_dispatch_summary(now, foods, workforce_context(now, history), budget, {}, ())
        self.assertGreater(budget["net_change"], 0)
        self.assertFalse(summary["active_food_work_seen"])
        self.assertEqual(update_food_recovery(now, foods, None, budget=budget)["state"], "needs_food_source")

    def test_model_plan_is_visible_after_temporary_actions_and_can_be_cleared(self):
        plan = dict(purpose="恢复采食", next_step="攒木后造田", review_when="木材够造田")
        saved = update_food_plan({"action": "gather", "food_plan": plan}, None)
        for action in ("build", "camera", "observe"):
            saved = update_food_plan({"action": action}, saved)
        self.assertEqual(saved, plan)
        self.assertEqual(update_food_plan({"food_plan": {"purpose": "未写完"}}, saved), saved)
        prompt = feudal_prompt(full(20), [], {}, [], None, food_plan=saved)
        self.assertIn(plan["next_step"], prompt)
        self.assertIsNone(update_food_plan({"food_plan": None}, saved))

    def test_arrival_and_discovery_are_independent_and_berry_site_survives_view_change(self):
        scout = entity(31, "scout", position=(5, 5, 0))
        order = dict(action="scout", target=31, game_s=4, start=[5, 5], point=[8, 5])
        start = full(3, scout)
        arrived = full(8, dict(scout, position=(8, 5, 0)))
        checked = food_context(arrived, [start], [order], set())
        self.assertEqual(checked["last_scout"]["state"], "arrived")
        self.assertEqual(checked["last_scout"]["food_result"], "no_new_food_in_checked_view")

        berry = entity(45, "berries", food=125, position=(9, 7, 0))
        discovery = full(9, dict(scout, position=(8, 5, 0)), berry)
        current = food_context(discovery, [start, arrived], [order], {45})
        self.assertEqual(current["last_scout"]["food_result"], "new_food_seen_near_scout")
        self.assertEqual(current["actionable_wild_food"]["berries"]["remaining"], 125)
        continued = replace(full(11, scout), camera=(40, 40, 0))
        recalled = food_context(continued, [start, arrived, discovery], [order], set())
        self.assertEqual(recalled["berry_sites"][0]["last_seen_game_s"], 9)
        self.assertFalse(recalled["berry_sites"][0]["currently_actionable"])
        self.assertEqual(recalled["actionable_wild_food"]["berries"]["targets"], 0)
        depleted = full(12, scout, dict(berry, food=0))
        self.assertEqual(food_context(depleted, [discovery, continued], [order], set())["berry_sites"], [])

    def test_feudal_prompt_always_has_the_four_resources_and_dropoff_strategy(self):
        knowledge = load_economy_knowledge()
        core_cards = ("economy-allocation", "food-income", "wood-income", "gold-income",
                      "stone-income", "resource-dropoff", "building-layout")
        berry = entity(45, "berries", food=125)
        for visible_food, expected in ((set(), (*core_cards, "find-food-xs")), ({45}, core_cards)):
            with self.subTest(visible_food=visible_food):
                snapshot = full(9, berry)
                context = food_context(snapshot, [], [], visible_food)
                cards = select_economy_cards(context)
                self.assertEqual(cards, expected)
                prompt = feudal_prompt(snapshot, [], {}, [], None,
                                       references=tuple(knowledge[card] for card in cards))
                for card, body in knowledge.items():
                    self.assertTrue(body)
                    self.assertEqual(body in prompt, card in cards)

    def test_stock_increase_reports_observed_delivery_and_ignores_future_samples(self):
        center = entity(10, "town_center", position=(5, 5, 0))
        worker = entity(21, food=10, position=(6, 5, 0))
        before = full(10, center, worker)
        after = full(11, center, dict(worker, food=0), food=35)
        future = full(13, center, dict(worker, food=0), food=100)
        proof = food_context(after, [before, future], [], set())["recent_stock"]
        self.assertEqual(proof["observed_delivery_game_s"], 11)
        self.assertEqual(proof["now"], 35)
        self.assertEqual(proof["increases"], 1)

    def test_one_delivery_keeps_food_recovery_open_until_stock_is_ready(self):
        def recover(snapshot, history, targets, previous):
            food = food_context(snapshot, history, [], targets)
            budget = food_budget(snapshot, resource_ledger(snapshot, history, []), 500)
            return update_food_recovery(snapshot, food, previous, budget=budget)

        center = entity(10, "town_center", position=(5, 5, 0))
        worker = entity(21, food=0, position=(6, 5, 0))
        stalled = replace(full(40, center, worker), age=0)
        recovery = recover(stalled, [full(20, center, worker)], set(), None)
        self.assertEqual(recovery["state"], "needs_food_source")

        berries = entity(45, "berries", food=125, position=(8, 8, 0))
        carrying = replace(full(50, center, dict(worker, target=45, food=10), berries), age=0)
        recovery = recover(carrying, [stalled], {45}, recovery)
        self.assertEqual((recovery["state"], recovery["since_game_s"]), ("awaiting_food_delivery", 40))
        after = replace(full(51, center, worker, food=35), age=0, camera=(30, 30, 0))
        recovery = recover(after, [stalled, carrying], set(), recovery)
        self.assertEqual((recovery["state"], recovery["since_game_s"]), ("awaiting_food_delivery", 40))
        ready = replace(after, food=500)
        self.assertEqual(recover(ready, [stalled, carrying], set(), recovery)["state"], "stock_ready")
        self.assertIsNone(recover(replace(ready, food=0, feudal_state=2), [ready], set(), recovery))

    def test_food_recovery_reopens_when_a_worker_cannot_offset_spending(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15,
                    hit_points=480, max_hit_points=480)
        worker = entity(21, target=45, food=10)
        before = full(10, worker, farm, food=70)
        carry = full(99, worker, farm, food=25)
        after = replace(full(100, dict(worker, food=0), farm, food=35), age=0)
        food = food_context(after, [before, carry], [], set())
        budget = food_budget(after, resource_ledger(after, [before, carry], []), 500)
        recovery = update_food_recovery(after, food, None, budget=budget)
        self.assertEqual(recovery["state"], "stock_not_accumulating")
        paid_for_training = {**budget, "observed_income": 10, "observed_spending": 50}
        offset = update_food_recovery(after, food, None, budget=paid_for_training)
        self.assertEqual(offset["food_income_state"], "observed_income_offset")
        self.assertIn("支出足以抵消", feudal_prompt(after, [], {}, [], None, recovery=offset))
        growing = replace(after, game_s=101, food=90)
        budget = food_budget(growing, resource_ledger(growing, [before, carry, after], []), 500)
        continued = update_food_recovery(growing, food, recovery, budget=budget)
        self.assertEqual((continued["state"], continued["since_game_s"]), ("stock_growing", 100))
