from dataclasses import replace
import unittest

from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import load_economy_knowledge, select_economy_cards
from aoe2_pilot.adapters.aoe2.xs.observation.farm_work import farm_assignments
from aoe2_pilot.adapters.aoe2.xs.trials.feudal_goal import feudal_prompt
from aoe2_pilot.adapters.aoe2.xs.observation.food_transition import food_context, food_status, update_food_plan
from aoe2_pilot.adapters.aoe2.xs.observation.resource_ledger import resource_ledger
from aoe2_pilot.adapters.aoe2.xs.actions.command_dispatch import command_from
from aoe2_pilot.adapters.aoe2.xs.actions.action_protocol import parse_decision
from aoe2_pilot.adapters.aoe2.xs.observation.workforce import dispatch_descriptions, resource_allocation, workforce_context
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
        with self.assertRaisesRegex(ValueError, "无法确认空置"):
            command_from(order, occupied, delivering)

    def test_farm_action_takes_one_villager_and_only_an_offered_farm(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        view = full(10, farm, entity(21), entity(22))
        answer = dict(action="assign_farm", actor=21, target="P45")
        prompt = feudal_prompt(view, [], {}, [], None, farm_targets=("P45",))
        self.assertIn('"action":"assign_farm","actor":', prompt)
        self.assertNotIn('"action":"assign_farm"', feudal_prompt(view, [], {}, [], None))
        with self.assertRaisesRegex(ValueError, "没有可接手的空田"):
            parse_decision(answer, view.entities, feudal=True)
        with self.assertRaisesRegex(ValueError, "从本轮 farm_targets"):
            parse_decision(answer, view.entities, feudal=True, farm_targets=("P46",))
        with self.assertRaisesRegex(ValueError, "指定一名"):
            parse_decision(dict(answer, actor=[21, 22]), view.entities, feudal=True, farm_targets=("P45",))
        with self.assertRaisesRegex(ValueError, "指定一名"):
            parse_decision(dict(action="gather", actors=[21, 22], target="P45"), view.entities, feudal=True)
        decision = parse_decision(answer, view.entities, feudal=True, farm_targets=("P45",))
        self.assertEqual(decision["actors"], [21])
        self.assertEqual(command_from(decision, view, view), 1)

    def test_current_source_interruption_is_visible_even_if_older_food_was_delivered(self):
        worker, berry = entity(21), entity(45, "berries", food=10)
        before = replace(full(100, dict(worker, food=10, target=45), berry, food=380), age=0)
        delivery = replace(full(101, worker, berry, food=390), age=0)
        now = replace(full(120, worker, food=390), age=0)
        history = [before, delivery]
        foods = food_context(now, history, [], set())
        allocation = resource_allocation(workforce_context(now, history), resource_ledger(now, history, []), [])
        summary = food_status(foods, allocation)
        self.assertGreater(summary["net_change"], 0)
        self.assertFalse(summary["active_food_work_seen"])
        prompt = feudal_prompt(now, [], {}, [], None, food_status=summary)
        self.assertIn('"active_food_work_seen": false', prompt)
        self.assertNotIn("restore_food_income", prompt)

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

    def test_economy_cards_follow_model_intent_and_explicit_requests(self):
        knowledge = load_economy_knowledge()
        cases = (
            (None, None, None, ("economy-allocation",)),
            ({"action": "train"}, None, None, ("economy-allocation", "villager-production")),
            ({"action": "observe", "knowledge_card": "villager-production"}, None, None,
             ("economy-allocation", "villager-production")),
            ({"action": "build", "building": "lumber_camp"}, None, None,
             ("economy-allocation", "resource-dropoff", "building-layout")),
            ({"action": "build", "building": "farm"}, None, None,
             ("economy-allocation", "food-income", "building-layout")),
            ({"action": "gather", "resource": "stone"}, None, None, ("economy-allocation", "stone-income")),
            ({"action": "camera"}, {"resource": "berries"}, None,
             ("economy-allocation", "food-income", "find-food-xs")),
            ({"action": "observe"}, None, {"purpose": "转场采食"}, ("economy-allocation", "food-income")),
            ({"action": "observe", "knowledge_card": "gold-income"}, None, None,
             ("economy-allocation", "gold-income")),
            ({"action": "gather", "resource": {}, "knowledge_card": "../private"}, None, None,
             ("economy-allocation",)),
        )
        for choice, intent, plan, expected in cases:
            with self.subTest(choice=choice, intent=intent, plan=plan):
                cards = select_economy_cards(choice, search_intent=intent, food_plan=plan)
                self.assertEqual(cards, expected)
                prompt = feudal_prompt(full(9), [], {}, [], None,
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

    def test_recently_rejected_farm_is_consistent_in_all_model_views(self):
        farm = dict(entity(45, "farm"), build_points=15, required_points=15, hit_points=480, max_hit_points=480)
        berry = entity(46, "berries", food=125)
        snapshot = full(30, entity(21), farm, berry)
        descriptions = [dict(id=45, tag="P45", kind="farm", work_state="open"),
                        dict(id=46, tag="B46", kind="berries")]
        ledger = resource_ledger(snapshot, [], [])
        workforce = workforce_context(snapshot, [])
        food = food_context(snapshot, [], [], {46})
        allocation = resource_allocation(workforce, ledger, descriptions, rejected_targets={45})
        summary = food_status(food, allocation)
        self.assertEqual(summary["current_targets"], ["B46"])
        self.assertEqual(summary["recently_rejected_targets"], ["P45"])
        model_objects = dispatch_descriptions(descriptions, allocation)
        self.assertEqual(model_objects[0]["work_state"], "no_worker_observed")
        self.assertEqual(model_objects[0]["dispatch_status"], "recently_rejected")
        self.assertEqual(model_objects[1], descriptions[1])
        prompt = feudal_prompt(snapshot, [], {}, model_objects, None, allocation=allocation, food_status=summary)
        self.assertNotIn('"work_state": "open"', prompt)
        self.assertIn('"dispatch_status": "recently_rejected"', prompt)
        refreshed = resource_allocation(workforce, ledger, descriptions)
        self.assertEqual(dispatch_descriptions(descriptions, refreshed)[0]["work_state"], "open")
        self.assertEqual(food_status(food, refreshed)["current_targets"], ["P45", "B46"])
        self.assertEqual(command_from(dict(action="gather", target=45, actors=[21]), snapshot, snapshot), 1)
