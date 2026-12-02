"""Prompt and acceptance checks for the legacy wood-gathering XS smoke trial."""

import json
from math import dist

from ..observation.food_transition import FOOD_CONTINUITY_GUIDE
from ..observation.production import TRAINING_QUEUE_GUIDE


GOAL = """你是游戏 Agent，操作《帝国时代 II：决定版》蓝方离线开局。看真实截图，结合可见对象的 XS 编号。你自己决定采什么、派谁、用哪片树林和何时下令。
本局目标：两名初始闲置村民一起接受同一条采木命令并真正采到木；然后正常训练一名村民，认出新 ID，把他也派去采木。第一次对两人下令前，至少另有一名村民已经在采集，之后两次木材派工都保留这名村民的原工作。若全员空闲，先自行安排别的工人并观察，等至少一人携有采到的资源再发两人命令。直到新村民采到木并实际交木，已有工作继续。
每次返回一条 JSON，无额外文字。采集：{"action":"gather","actors":[数字村民ID,数字村民ID],"target":数字资源ID,"reason":"游戏内依据"}，人数可按任务选，只有闲置村民能下令。训练：{"action":"train","target":数字城镇中心ID,"reason":"依据"}，费用见 costs.villager_food，需要空余人口。等待或观察：{"action":"observe","reason":"正在等什么"}。
第二张图的字母标记是近似落点，用原图核对。W 是树，B 是浆果，F 是家畜，V 是村民，T 是城镇中心。列表里 new=true 只在新村民已经出生时出现。已接收派工不等于采到资源。已经入队就等出生，模型应优先避免重复训练。"""


def safe_summary(snapshot, commands, evidence, initial, prior_error, production):
    working = [unit["id"] for unit in snapshot.records("worker").values()
               if unit["action"] >= 0 and max(unit["wood"], unit["food"]) > 0]
    queued = next((cmd for cmd in reversed(commands) if cmd["action"] == "train"), None)
    return dict(game_s=snapshot.game_s, food=snapshot.food, wood=snapshot.wood,
                population=snapshot.population, cap=snapshot.cap, initial_workers=sorted(initial),
                workers_confirmed_carrying_resources=working,
                costs=snapshot.cost_context(),
                training_available=bool(production["centers"]) and not production["preflight_blockers"],
                town_center_production=production,
                latest_commands=commands[-3:], latest_error=prior_error,
                first_wood=evidence.get("first_wood"), queued_training=queued, training=evidence.get("trained"),
                new_wood=evidence.get("new_wood"), recent_deposits=evidence.get("deposits", [])[-3:])


def smoke_prompt(observed, commands, evidence, initial, previous_error, descriptions, *, production, food_continuity,
                 action_feedback=()):
    context = safe_summary(observed, commands, evidence, initial, previous_error, production)
    context["food_continuity"] = food_continuity
    if action_feedback:
        context["recent_action_feedback"] = action_feedback
    prompt = GOAL + "\n" + TRAINING_QUEUE_GUIDE + FOOD_CONTINUITY_GUIDE + "\n当前局面：" + json.dumps(context, ensure_ascii=False)
    prompt += "\n可用编号：" + json.dumps(descriptions, ensure_ascii=False)
    if not context["training_available"]:
        prompt += (f"\n当前库存食物 {observed.food}、木材 {observed.wood}，训练当前不可用。"
                   "如果食物不足且无人采食，等待无法解决；请在画面中找可采食物并自行安排。")
    first_wood = evidence.get("first_wood") or {}
    if len(first_wood.get("started", ())) == 2 and not evidence.get("trained"):
        if production["accepted_pending_birth_at_least"]:
            prompt += "\n已观察到两名初始村民采到木，已有训练订单待观察出生。"
        elif production["accepted_pending_birth_at_least"] == 0:
            prompt += "\n已观察到两名初始村民采到木；还需要训练新村民和给新村民派工。"
    return prompt


def wood_started(samples, command, actor):
    for sample in samples:
        if sample.game_s < command["game_s"]:
            continue
        row = sample.entities.get(actor)
        if row and row["wood"] > 0 and row["target"] == command["target"]:
            return dict(id=actor, game_s=sample.game_s, carried=row["wood"], target=row["target"])
    return None


def trained_worker(samples, command, initial):
    accepted = next((s for s in samples if s.receipt and s.receipt["sequence"] == command["sequence"]
                     and s.receipt["code"] == 2), None)
    if accepted is None:
        return None
    spent = accepted.receipt["food_before"] - accepted.food
    expected = accepted.training_food
    if not max(0, expected - 15) <= spent <= expected:
        return None
    for sample in samples:
        if sample.game_s <= command["game_s"]:
            continue
        ids = set(sample.records("worker")) - initial
        if ids:
            # A work tick or trigger-created villager is not a normal training interval.
            if sample.game_s - command["game_s"] < 10:
                return None
            training_ticks = []
            for tick in samples:
                if not command["game_s"] <= tick.game_s < sample.game_s:
                    continue
                center = tick.entities.get(command["target"], {})
                if center.get("action") == 619 or center.get("order") == 719:
                    training_ticks.append(tick.game_s)
            return dict(ids=sorted(ids), queued_game_s=command["game_s"], born_game_s=sample.game_s,
                        food_before=accepted.receipt["food_before"], food_after=accepted.food,
                        town_center=command["target"], sequence=command["sequence"], training_ticks=training_ticks)
    return None


def worker_preserved(samples, first, second):
    before = [s for s in samples if s.game_s < first["game_s"]]
    if not before:
        return None
    exclude = set(first["actors"]) | set(second["actors"])
    for actor, row in before[-1].records("worker").items():
        if actor in exclude or row["action"] < 0:
            continue
        if not any((item := s.entities.get(actor)) and max(item["wood"], item["food"]) > 0 for s in before):
            continue
        windows = [[s for s in samples if order["game_s"] - 2 <= s.game_s <= order["game_s"] + 2]
                   for order in (first, second)]
        if all(window and window[0].game_s < order["game_s"] < window[-1].game_s
               and all((worker := s.entities.get(actor)) and worker["master"] == row["master"]
                       and worker["action"] >= 0 for s in window)
               for window, order in zip(windows, (first, second))):
            return dict(id=actor, profession_type=row["master"], windows=[
                [{"game_s": s.game_s, "target": s.entities[actor]["target"],
                  "wood": s.entities[actor]["wood"], "food": s.entities[actor]["food"]} for s in window]
                for window in windows])
    return None


def wood_deposits(samples, since, actors):
    events = []
    for before, after in zip(samples, samples[1:]):
        if after.game_s < since or after.game_s - before.game_s > 2 or after.wood <= before.wood:
            continue
        centers = list(after.records("town_center").values())
        attributable = []
        for actor in actors:
            a, b = before.entities.get(actor), after.entities.get(actor)
            if not a or not b or a["wood"] <= b["wood"]:
                continue
            if any(dist(c["position"][:2], b["position"][:2]) <= 3.75 for c in centers):
                attributable.append(dict(id=actor, carried_before=a["wood"], carried_after=b["wood"]))
        events.append(dict(game_s=after.game_s, before=before.wood, after=after.wood, actors=attributable))
    return events


def evaluate(samples, commands, initial):
    """Return partial evidence throughout the game and succeed only on all criteria."""
    first = next((c for c in commands if c.get("resource") == "wood" and len(c["actors"]) == 2
                  and set(c["actors"]) <= initial), None)
    if first is None:
        return {"verified": False, "first_wood": None}
    first_evidence = [proof for unit in first["actors"] if (proof := wood_started(samples, first, unit))]
    born = next((proof for c in commands if c["action"] == "train" and c["game_s"] >= first["game_s"]
                 if (proof := trained_worker(samples, c, initial))), None)
    second = next((c for c in commands if born and c.get("resource") == "wood"
                   and c["game_s"] >= born["born_game_s"] and set(c["actors"]) & set(born["ids"])), None)
    new_evidence = [] if not second else [proof for actor in second["actors"] if actor in born["ids"]
                                          if (proof := wood_started(samples, second, actor))]
    protected = worker_preserved(samples, first, second) if second else None
    deposits = wood_deposits(samples, first["game_s"], set(first["actors"]) | {p["id"] for p in new_evidence})
    new_workers = {row["id"] for row in new_evidence}
    new_deposit = any(actor["id"] in new_workers for row in deposits for actor in row["actors"])
    return dict(verified=bool(len(first_evidence) == 2 and born and new_evidence and protected
                              and len(deposits) >= 2 and new_deposit),
                first_wood=dict(actors=first["actors"], target=first["target"], command_s=first["game_s"],
                                started=first_evidence), trained=born, new_wood=new_evidence,
                preserved=protected, deposits=deposits)
