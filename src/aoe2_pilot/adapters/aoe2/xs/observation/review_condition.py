"""Evaluate model-authored review conditions against the facts available this turn."""

from math import isfinite
from operator import ge, gt, le, lt
import re

from .observed_event import event_evidence, read_event_condition, worker_deliveries
from .resource_depletion import DEPLETION_EVENT, depletion_evidence, read_depletion

STOCK_NAMES = {"木材": "wood", "食物": "food", "黄金": "gold", "石料": "stone"}
STOCK_METRICS = {f"{resource}_stock": ((resource, "stock"), f"{name}库存") for name, resource in STOCK_NAMES.items()}
METRICS = {
    **STOCK_METRICS,
    "food_workers": (("food", "workers"), "采食人数"),
    "wood_workers": (("wood", "workers"), "伐木人数"),
    "gold_workers": (("gold", "workers"), "采金人数"),
    "stone_workers": (("stone", "workers"), "采石人数"),
    "farm_wood_shortfall": (("farm", "wood_shortfall"), "造一块田的木材缺口"),
    "farm_sites": (("farm", "dropoff_sites"), "可委托造田的交粮点数量"),
    "open_farms": (("farm", "open_farms"), "可接手的空田数"),
    "population_room": (("housing", "population_room"), "空余人口"),
    "population_room_after_pending_births": (
        ("housing", "population_room_after_pending_births"), "扣除已受理待出生村民后的空位上界"),
    "game_s": (("game_s",), "游戏秒数"),
}
OPERATORS = {"gte": (ge, "≥"), "gt": (gt, ">"), "lte": (le, "≤"), "lt": (lt, "<")}
STOCK_OPERATORS = {
    "达到": "gte", "至少": "gte", ">=": "gte", "≥": "gte", "到": "gte", "达": "gte", "够": "gte",
    "回到": "gte", "回": "gte",
    "超过": "gt", "超": "gt", ">": "gt", "不超过": "lte", "至多": "lte", "<=": "lte", "≤": "lte",
    "少于": "lt", "低于": "lt", "<": "lt",
}
STOCK_THRESHOLD = re.compile(
    rf"({'|'.join(STOCK_NAMES)})(?:库存)?\s*({'|'.join(map(re.escape, STOCK_OPERATORS))})\s*(\d{{1,9}}(?:\.\d{{1,3}})?)"
)
STEP_WAIT = re.compile(STOCK_THRESHOLD.pattern + r"\s*(?:木|粮)?\s*(?:之后|以后|后|时|再|即)")
LEGACY_FARM_CHECKS = {
    "木材够造田": ("farm_wood_shortfall", "lte", 0),
    "木材够造一块田": ("farm_wood_shortfall", "lte", 0),
    "有可用田位": ("farm_sites", "gte", 1),
}


def read_check(raw, *, allow_legacy_text=False, snapshot=None, sites=(), previous=None):
    """Read a condition shared by short waits and saved reviews."""
    if not isinstance(raw, dict):
        return None
    if (allow_legacy_text and isinstance(text := raw.get("text"), str)
            and text.strip() and len(raw) == 1):
        return dict(text=text.strip()[:120])
    if "event" in raw:
        if "metric" in raw:
            return None
        if raw["event"] == DEPLETION_EVENT:
            return read_depletion(raw, snapshot, sites, previous)
        return read_event_condition(raw, snapshot)
    metric, op, value = (raw.get(key) for key in ("metric", "op", "value"))
    if (not isinstance(metric, str) or metric not in METRICS or not isinstance(op, str) or op not in OPERATORS
            or type(value) not in (int, float) or isinstance(value, float) and not isfinite(value)):
        return None
    return dict(metric=metric, op=op, value=value)


def read_review_if(raw, *, allow_legacy_text=False, snapshot=None, sites=(), previous=None):
    if not isinstance(raw, dict) or len(raw) != 1:
        return None
    mode, checks = next(iter(raw.items()))
    if mode not in ("all", "any") or not isinstance(checks, list) or not 1 <= len(checks) <= 4:
        return None
    parsed = [read_check(check, allow_legacy_text=allow_legacy_text, snapshot=snapshot, sites=sites, previous=previous)
              for check in checks]
    return {mode: parsed} if all(check is not None for check in parsed) else None


def stock_comparison(match):
    name, op, amount = match.groups()
    return dict(metric=f"{STOCK_NAMES[name]}_stock", op=STOCK_OPERATORS[op], value=float(amount))


def legacy_review(text):
    """Check only complete, unambiguous clauses in older free-text plans."""
    original = text.strip()
    text = original.rstrip("。").removesuffix("回查").removesuffix("时").strip() or original
    has_or, has_and = "或" in text, "且" in text
    if has_or and has_and:
        return {"all": [dict(text=text)]}
    clauses = re.split(r"或者|或" if has_or else r"并且|且", text)
    if len(clauses) > 4 or any(not clause.strip() for clause in clauses):
        return {"all": [dict(text=text)]}
    checks = []
    for clause in clauses:
        clause = clause.strip()
        if match := STOCK_THRESHOLD.fullmatch(clause):
            checks.append(stock_comparison(match))
        elif clause in LEGACY_FARM_CHECKS:
            metric, op, value = LEGACY_FARM_CHECKS[clause]
            checks.append(dict(metric=metric, op=op, value=value))
        else:
            checks.append(dict(text=clause))
    return {("any" if has_or else "all"): checks}


def evaluate_metric(check, facts):
    current = facts
    path, _ = METRICS[check["metric"]]
    for field in path:
        current = current.get(field) if isinstance(current, dict) else None
    if isinstance(current, list):
        current = len(current)
    if type(current) not in (int, float):
        return "unknown", current
    compare, _ = OPERATORS[check["op"]]
    return ("met" if compare(current, check["value"]) else "pending"), current


def evaluate_review(condition, facts, *, history=()):
    mode, checks = next(iter(condition.items()))
    readings, states = [], set()
    for check in checks:
        if "event" in check:
            if check["event"] == DEPLETION_EVENT:
                state, reading = depletion_evidence(check, history)
                states.add(state)
                readings.append(reading)
                continue
            if check["event"] == "workers_delivered":
                progress = worker_deliveries(history, check["resource"], check["actors"])
                readings.append(progress)
                states.add("met" if not progress["unconfirmed_actors"] else "pending" if history else "unknown")
                continue
            evidence = event_evidence(check, history)
            readings.append(evidence)
            if evidence is not None:
                states.add("met")
            else:
                states.add("pending" if history and read_event_condition(check, history[-1]) is not None else "unknown")
            continue
        if "metric" not in check:
            readings.append(None)
            states.add("unknown")
            continue
        state, current = evaluate_metric(check, facts)
        readings.append(current)
        states.add(state)

    status = "unknown"
    if states == {"met"} or (mode == "any" and "met" in states):
        status = "met"
    elif states == {"pending"} or (mode == "all" and "pending" in states):
        status = "pending"
    return dict(status=status, readings=readings)


def comparison_text(check):
    _, name = METRICS[check["metric"]]
    _, symbol = OPERATORS[check["op"]]
    return f"{name} {symbol} {str(check['value']).removesuffix('.0')}"


def conflicting_step_condition(plan):
    """Compare clear stock waits that the model supplied in both plan fields."""
    checks = next(iter(plan["review_if"].values()))
    for wait in STEP_WAIT.finditer(plan["next_step"]):
        described = stock_comparison(wait)
        related = [check for check in checks if check.get("metric") == described["metric"]]
        if related and described not in related:
            expected = "、".join(map(comparison_text, related))
            return (f"下一步写了「{comparison_text(described)}」，回查条件填的是「{expected}」。"
                    "请在 review_if 选定条件，next_step 写准备做的事。")
    return None
