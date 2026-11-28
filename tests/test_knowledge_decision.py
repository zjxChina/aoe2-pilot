import unittest
from unittest.mock import Mock

from aoe2_pilot.adapters.aoe2.xs.observation.economy_knowledge import load_economy_knowledge
from aoe2_pilot.adapters.aoe2.xs.runtime.knowledge_decision import KnowledgeDecision
from aoe2_pilot.core.model import ModelError


class KnowledgeDecisionTests(unittest.TestCase):
    def setUp(self):
        self.knowledge = load_economy_knowledge()
        self.consultation = KnowledgeDecision(self.knowledge)
        self.lookup = dict(action="consult_knowledge", question="散木耗尽后如何接续？",
                           cards=["wood-income", "resource-dropoff"])
        self.events = []

    def ask(self, model, *, clock=lambda: 10, automatic_cards=("economy-allocation",)):
        return self.consultation.ask(model, images=(), prompt="本轮观察", cards=automatic_cards,
                                     deadline=20, record=self.events.append, clock=clock)

    def test_consultation_precedes_action_and_plan_reuses_card_bodies(self):
        camera = dict(action="camera", site="S1")
        observe = dict(action="observe")
        model = Mock()
        model.ask.side_effect = [self.lookup, camera, observe]
        self.assertEqual(self.ask(model, automatic_cards=("wood-income",)), camera)
        first, second = [call.kwargs["prompt"] for call in model.ask.call_args_list]
        self.assertNotIn(self.knowledge["resource-dropoff"], first)
        self.assertIn(self.knowledge["resource-dropoff"], second)
        self.assertEqual(second.count(self.knowledge["wood-income"]), 1)
        self.assertEqual(self.events[0]["status"], "loaded")

        self.assertEqual(self.ask(model), observe)
        self.assertEqual(model.ask.call_count, 3)
        next_prompt = model.ask.call_args.kwargs["prompt"]
        self.assertIn(self.lookup["question"], next_prompt)
        self.assertIn(self.knowledge["resource-dropoff"], next_prompt)
        self.assertEqual(len(self.events), 1)

    def test_new_question_replaces_plan_and_null_closes_it(self):
        self.consultation.plan = dict(question="原木材计划", cards=["wood-income"])
        lookup = dict(action="consult_knowledge", question="粮食交付点怎样选？", cards=["food-income"])
        model = Mock()
        model.ask.side_effect = [lookup, dict(action="observe", knowledge_plan=None), dict(action="observe")]
        self.ask(model)
        self.assertIn(self.knowledge["food-income"], model.ask.call_args.kwargs["prompt"])
        self.assertNotIn(self.knowledge["wood-income"], model.ask.call_args.kwargs["prompt"])
        self.assertIsNone(self.consultation.plan)
        self.assertEqual(self.events[-1]["event"], "knowledge_plan_closed")
        self.ask(model)
        self.assertNotIn(self.knowledge["food-income"], model.ask.call_args.kwargs["prompt"])

    def test_unknown_card_is_reported_and_second_lookup_cannot_execute(self):
        bad_lookup = dict(self.lookup, cards=["../wood-income"])
        model = Mock()
        model.ask.side_effect = [bad_lookup, self.lookup]
        with self.assertRaisesRegex(ValueError, "查阅次数已用完"):
            self.ask(model)
        self.assertEqual(model.ask.call_count, 2)
        self.assertEqual(self.events[0]["status"], "no_match")
        self.assertIn("未找到所选资料", model.ask.call_args.kwargs["prompt"])
        self.assertIsNone(self.consultation.plan)

    def test_lookup_and_action_share_one_deadline(self):
        ticks = iter((10, 10, 21, 21))
        model = Mock()
        model.ask.return_value = self.lookup
        with self.assertRaises(ModelError) as error:
            self.ask(model, clock=lambda: next(ticks))
        self.assertEqual(error.exception.code, "model_timeout")
        self.assertEqual(model.ask.call_count, 1)
        self.assertEqual(self.consultation.plan["cards"], self.lookup["cards"])
