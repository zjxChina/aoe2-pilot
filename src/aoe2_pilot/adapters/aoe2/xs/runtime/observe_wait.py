"""Wait locally for an observation explicitly requested by the model."""

from itertools import chain

from ..actions.action_feedback import ActionCheckError
from ..observation.observed_event import event_evidence, event_history
from ..observation.resource_depletion import DEPLETION_EVENT
from ..observation.resource_ledger import stocks
from ..observation.review_condition import STOCK_METRICS, evaluate_metric, read_check


OBSERVE_WAIT_SECONDS = 10.0


def read_wait_conditions(raw, observed):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ActionCheckError("invalid_wait_condition", "wait_for 请提供等待条件的列表。")
    conditions = []
    for row in raw:
        if isinstance(row, dict) and row.get("event") == DEPLETION_EVENT:
            raise ActionCheckError("invalid_wait_condition", "资源耗尽需要跨轮观察，请写进待办的 review_if。")
        condition = read_check(row, snapshot=observed)
        if condition is None:
            raise ActionCheckError("invalid_wait_condition", "请使用入库、建筑完工、单位出生或到位、研发变化、村民停止、开采或交付、资源库存比较。")
        if "metric" in condition and condition["metric"] not in STOCK_METRICS:
            raise ActionCheckError("invalid_wait_condition", "短等待支持四种资源的库存比较。此指标可在待办的 review_if 中核对。")
        conditions.append(condition)
    return conditions


def first_wait_match(conditions, history):
    if not history:
        return None
    current = history[-1]
    facts = {resource: dict(stock=amount) for resource, amount in stocks(current).items()}
    matches = []
    for condition in conditions:
        if "event" in condition:
            if evidence := event_evidence(condition, history):
                matches.append(evidence)
        else:
            state, reading = evaluate_metric(condition, facts)
            if state == "met":
                matches.append(dict(condition, game_s=current.game_s, observed_value=reading))
    return min(matches, key=lambda row: row["game_s"], default=None)


def wait_for_observation(collector, observed, conditions, timeout):
    """Check samples accrued during the model request and then wait for new XS samples."""
    latest_checked = None
    matched = None

    def inspect(latest):
        nonlocal latest_checked, matched
        if latest is latest_checked:
            return False
        samples = collector.samples()
        latest_checked = samples[-1]
        history = event_history(latest_checked, chain((observed,), samples), observed.game_s)
        matched = first_wait_match(conditions, history)
        return matched is not None

    try:
        collector.wait(inspect, timeout=timeout)
    except TimeoutError:
        return dict(status="timeout")
    return dict(status="observed", matched=matched)
