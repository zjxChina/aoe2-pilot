"""Let a model consult strategy references before returning a game action."""

import time

from aoe2_pilot.core.model import ModelError

from ..observation.economy_knowledge import consult_knowledge, knowledge_context


class KnowledgeDecision:
    def __init__(self, knowledge, plan=None, *, instructions="", pinned_cards=()):
        self.knowledge = knowledge
        self.plan = plan
        self.pinned_cards = tuple(pinned_cards)
        self.system_prompt = instructions
        if self.pinned_cards:
            self.system_prompt += "\n\n通用参考知识。\n" + "\n\n".join(knowledge[card] for card in self.pinned_cards)

    def ask(self, model, *, images, prompt, cards, deadline, record, clock=time.monotonic):
        def ask(note=""):
            remaining = deadline - clock()
            if remaining <= 0:
                raise ModelError("model_timeout", "No time remains for this decision")
            context = knowledge_context(self.knowledge, cards, self.plan, note, pinned=self.pinned_cards)
            return model.ask(images=images, prompt=prompt + context, timeout_seconds=remaining,
                             system_prompt=self.system_prompt, record_usage=record)

        started = clock()
        answer = ask()
        if isinstance(answer, dict) and answer.get("action") == "consult_knowledge":
            self.plan, status, note = consult_knowledge(answer, self.plan)
            record(dict(event="knowledge_lookup", request=answer, status=status, plan=self.plan,
                        elapsed_s=round(clock() - started, 3)))
            answer = ask(f"\n{note} 本轮查阅已结束，请提交游戏动作、短批次或 observe。")
            if isinstance(answer, dict) and answer.get("action") == "consult_knowledge":
                raise ValueError("本轮的策略查阅次数已用完，请选择游戏动作或 observe。")
        if self.plan is not None and isinstance(answer, dict) and answer.get("knowledge_plan", False) is None:
            self.plan = None
            record(dict(event="knowledge_plan_closed", plan=None))
        return answer
