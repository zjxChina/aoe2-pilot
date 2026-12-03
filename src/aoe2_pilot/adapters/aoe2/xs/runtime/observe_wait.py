"""Wait locally for an observation explicitly requested by the model."""

from ..actions.action_feedback import ActionCheckError
from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, SOURCES
from ..observation.resource_ledger import carried_drops, confirmed_income_amount, stocks
from ..trials.build_evidence import complete


OBSERVE_WAIT_SECONDS = 10.0
RESEARCH_STATE_FIELDS = {"feudal": "feudal_state", "castle": "castle_state"}


def read_wait_conditions(raw, observed):
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(row, dict) for row in raw):
        raise ActionCheckError("invalid_wait_condition", "wait_for 请提供等待条件的列表。")
    conditions = []
    for row in raw:
        event = row.get("event")
        if event == "resource_income":
            resource = row.get("resource")
            if isinstance(resource, str) and resource in SOURCES and resource in stocks(observed):
                conditions.append(dict(event=event, resource=resource))
                continue
        elif event == "building_finished":
            target = entity_reference(row.get("target"), observed.entities)
            if observed.entities.get(target, {}).get("kind") in FEUDAL_BUILDINGS:
                conditions.append(dict(event=event, target=target))
                continue
        elif event == "research_state_changed":
            age = row.get("target")
            if isinstance(age, str) and age in RESEARCH_STATE_FIELDS and getattr(observed, RESEARCH_STATE_FIELDS[age]) is not None:
                conditions.append(dict(event=event, target=age))
                continue
        raise ActionCheckError(
            "invalid_wait_condition",
            "请指定可观察的入库资源、场上已有建筑编号，或当前可读取的 feudal/castle 研发状态。")
    return conditions


def matched_wait_event(conditions, before, after):
    for condition in conditions:
        event = condition["event"]
        if event == "building_finished":
            unit = after.entities.get(condition["target"], {})
            if unit.get("kind") in FEUDAL_BUILDINGS and complete(unit):
                return dict(condition, game_s=after.game_s)
        elif event == "research_state_changed":
            field = RESEARCH_STATE_FIELDS[condition["target"]]
            previous, current = getattr(before, field), getattr(after, field)
            if current is not None and previous is not None and current != previous:
                return dict(condition, game_s=after.game_s, previous=previous, current=current)
        elif 0 < after.game_s - before.game_s <= 2:
            resource = condition["resource"]
            changes = carried_drops(before, after, resource)
            amount = confirmed_income_amount(stocks(before), stocks(after), resource, changes)
            if amount:
                return dict(condition, game_s=after.game_s, amount=amount)
    return None


def wait_for_observation(collector, observed, conditions, timeout):
    """Check samples accrued during the model request and then wait for new XS samples."""
    if match := matched_wait_event(conditions, observed, observed):
        return dict(status="observed", matched=match)
    previous = observed
    latest_checked = None
    next_index = None
    matched = None

    def inspect(latest):
        nonlocal previous, latest_checked, next_index, matched
        if latest is latest_checked:
            return False
        samples = collector.samples()
        latest_checked = samples[-1]
        if next_index is None:
            next_index = next((index + 1 for index in range(len(samples) - 1, -1, -1)
                               if samples[index].game_s <= observed.game_s), 0)
        for after in samples[next_index:]:
            if after.game_s > previous.game_s:
                if matched := matched_wait_event(conditions, previous, after):
                    return True
                previous = after
        next_index = len(samples)
        return False

    try:
        collector.wait(inspect, timeout=timeout)
    except TimeoutError:
        return dict(status="timeout")
    return dict(status="observed", matched=matched)
