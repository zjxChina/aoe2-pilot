"""Let a model consult strategy references before returning a game action."""

import json
import time

from aoe2_pilot.core.model import ModelError

from ..observation.economy_knowledge import (
    FOOD_TRANSITION_EXPERIENCE, cards_for_context, consult_knowledge, knowledge_context,
)


READ_ONLY_QUERIES = {"inspect_site": ("site_lookup", "当前资源区查询结果。"),
                     "preview_build": ("build_preview", "当前建造选址预览。"),
                     "inspect_action": ("action_lookup", "历史动作、回执和游戏证据查询结果。"),
                     "inspect_workers": ("worker_lookup", "所选村民的岗位和旧来源查询结果。"),
                     "inspect_ledger": ("ledger_lookup", "资源收支查询结果。"),
                     "preview_batch": ("batch_preview", "当前观察的只读批次预检结果。")}


class KnowledgeDecision:
    def __init__(self, knowledge, plan=None, *, instructions="", pinned_cards=()):
        self.knowledge = knowledge
        self.plan = plan
        self.pinned_cards = tuple(pinned_cards)
        self.system_prompt = instructions
        if self.pinned_cards:
            self.system_prompt += "\n\n通用参考知识。\n" + "\n\n".join(knowledge[card] for card in self.pinned_cards)

    def ask(self, model, *, images, prompt, cards, deadline, record, food_facts=None, queries=None,
            on_answer=None, clock=time.monotonic):
        def ask(note=""):
            remaining = deadline - clock()
            if remaining <= 0:
                raise ModelError("model_timeout", "No time remains for this decision")
            context = knowledge_context(self.knowledge, cards, self.plan, note, pinned=self.pinned_cards)
            if food_facts is not None and FOOD_TRANSITION_EXPERIENCE in cards_for_context(cards, self.plan):
                context += "\n当前采食与开田预算（入库为已观测量，剩余为 null 时未知）\n"
                context += json.dumps(food_facts, ensure_ascii=False)
            answer = model.ask(images=images, prompt=prompt + context, timeout_seconds=remaining,
                               system_prompt=self.system_prompt, record_usage=record)
            if on_answer is not None:
                on_answer(answer)
            return answer

        started = clock()
        answer = ask()
        lookup = answer.get("action") if isinstance(answer, dict) else None
        if lookup == "consult_knowledge":
            self.plan, status, note = consult_knowledge(answer, self.plan)
            record(dict(event="knowledge_lookup", request=answer, status=status, plan=self.plan,
                        elapsed_s=round(clock() - started, 3)))
        elif isinstance(lookup, str) and lookup in READ_ONLY_QUERIES and lookup in (queries or {}):
            event, heading = READ_ONLY_QUERIES[lookup]
            result = queries[lookup](answer)
            record(dict(event=event, request=answer, result=result, elapsed_s=round(clock() - started, 3)))
            note = heading + "\n" + json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        else:
            note = None
        if note is not None:
            answer = ask(f"\n{note} 本轮查阅已结束，请提交游戏动作、短批次或 observe。")
            if isinstance(answer, dict) and answer.get("action") in ("consult_knowledge", *READ_ONLY_QUERIES):
                raise ValueError("本轮的查阅次数已用完，请选择游戏动作或 observe。")
        if self.plan is not None and isinstance(answer, dict) and answer.get("knowledge_plan", False) is None:
            self.plan = None
            record(dict(event="knowledge_plan_closed", plan=None))
        return answer
