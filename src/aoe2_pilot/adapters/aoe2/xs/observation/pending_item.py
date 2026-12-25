"""Keep model-authored items across decision rounds."""

import re
import unicodedata
from math import dist

from ..actions.action_protocol import action_id, entity_reference
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, LABELS, SOURCES, STOCK_BY_SOURCE, available_worker
from .gather_after import depletion_condition, gather_after_status, normalize_saved_gather, read_gather_after
from .game_observation import resource_search_evidence, valid_search_kind
from .observed_event import event_history
from .resource_depletion import depletion_targets
from .resource_report import referenced_site
from .review_condition import conflicting_step_condition, evaluate_review, read_review_if
from .staffing_balance import farm_build_options
from .work_area import WORK_AREA_TILES
from .work_continuity import delivery_review
from .workforce import observed_actor_jobs, worker_jobs

OPEN_STATUSES = ("active", "deferred")
CLOSED_STATUSES = ("completed", "closed")
MAX_PENDING_ITEMS = 3
OBJECTIVES_EXAMPLE = {"buildings": {"house": 1}, "villagers": 8, "stockpile": {"food": 240}}
ITEM_FIELDS = ("purpose", "next_step", "site", "temporary_work", "staffing_intent", "after_delivery",
               "review_if", "planned_buildings", "planned_villager_target", "search_for", "food_recovery_work",
               "staffing_dispatches", "staffing_dispatch_turn", "objectives", "berry_recheck", "gather_after")
PENDING_ITEMS_SCHEMA = 3
STAGE_NAMES = ("黑暗", "封建", "城堡", "帝王")
STAGE_PURPOSE = re.compile(
    r"(?:升(?:级)?(?:到|至)?|进入|到达|迈入|研发|研究)\s*(封建|城堡|帝王)(?:时代)?"
    r"|(黑暗|封建|城堡|帝王)(?:时代)?前置"
)
VILLAGER_TRAINING_STEP = re.compile(
    r"出村(?:民)?|续训(?:村民)?|(?:训练|续排|补排|追加|出)\s*(?:(?:下一|[0-9一二两三四五六七八九十]+)\s*[名个]?\s*)?新?村民"
)
TRAINING_STOP = re.compile(r"暂停|停止|暂缓|避免|无需|不用|不必|不再|暂时不|暂不|先不|取消")


def purpose_key(purpose):
    return "".join(char for char in unicodedata.normalize("NFKC", purpose).casefold() if char.isalnum())


def pending_sites(context):
    return [site for row in context.allocation["resource_report"].values() for site in row["sites"]] + context.survey_sites


def keep_food_recovery_work(items, episode, *, first_delivery=None):
    """Attach accepted redirects to an existing food item without changing its staffing intent."""
    if not episode or not episode["redirected"]:
        return items
    ident = episode.get("pending_item_id")
    if ident is None and first_delivery is not None:
        explicit = [ident for ident, item in items.items()
                    if (work := item.get("temporary_work")) and work["review_resource"] == "food"
                    and episode["redirected"].keys() & set(work["actors"])]
        if len(explicit) == 1:
            ident = explicit[0]
    if ident is None:
        ident = next((ident for ident, item in items.items()
                      if (item.get("staffing_intent") or {}).get("expected_resource") == "food"
                      and not item.get("temporary_work")), None)
    item = items.get(ident)
    if item is None:
        return items
    if (work := item.get("temporary_work")) and (first_delivery is None or work["review_resource"] != "food"):
        return items
    previous = item.get("food_recovery_work", {})
    since_turn = episode["start_turn"]
    if previous.get("since_turn") == since_turn and not previous["assignments"]:
        return items  # The model cleared this cohort.
    assignments = {row["actor"]: row for row in previous.get("assignments", ())}
    assignments.update((actor, dict(actor=actor, **order)) for actor, order in episode["redirected"].items())
    work = dict(previous, since_turn=since_turn, assignments=[assignments[actor] for actor in sorted(assignments)])
    if previous.get("since_turn") != since_turn:
        work.pop("first_delivery", None)
    if first_delivery is not None:
        work["first_delivery"] = first_delivery
    if not previous and item["status"] == "deferred" and item.get("review_if"):
        work["use_review_if"] = True
    episode["pending_item_id"] = ident
    return dict(items, **{ident: dict(item, food_recovery_work=work)}) if work != previous else items


def update_pending_items(answer, items, sites, turn, *, worker_ids=None, game_s=None, snapshot=None, commands=()):
    """Apply explicit changes in order and return a result for every proposed change."""
    feedback = []
    for field in ("planned_villager_target", "objectives", "gather_after"):
        misplaced = ["回复顶层"] if field in answer else []
        if answer.get("action") == "batch" and isinstance(actions := answer.get("actions"), list):
            misplaced.extend(f"actions[{index}]" for index, action in enumerate(actions)
                             if isinstance(action, dict) and field in action)
        if misplaced:
            locations = "、".join(misplaced)
            error = dict(status="invalid",
                         reason=f"{locations}的 {field} 未保存，请填写在 pending_items 列表的对应事项中。")
            if field == "objectives":
                error["correction"] = dict(path="pending_items[i].objectives", example=OBJECTIVES_EXAMPLE)
            feedback.append(error)
    updates = answer.get("pending_items")
    if "pending_items" not in answer:
        if "pending_item" not in answer:
            return items, feedback
        if len(items) > 1:
            feedback.append(dict(status="invalid", reason="请用 pending_items 和事项编号更新。"))
            return items, feedback
        old_id = next(iter(items), None)
        request = answer["pending_item"]
        updates = [dict(request, id=old_id) if isinstance(request, dict) else request]
    if not isinstance(updates, list) or len(updates) > MAX_PENDING_ITEMS:
        feedback.append(dict(status="invalid", reason="pending_items 必须是最多三条更新的列表。"))
        return items, feedback
    result = dict(items)
    for index, request in enumerate(updates, 1):
        path = f"pending_items[{index - 1}]"
        if not isinstance(request, dict):
            feedback.append(dict(index=index, status="invalid", reason=f"{path} 必须是对象。"))
            continue
        ident = request.get("id")
        if ident is not None and (not isinstance(ident, str) or ident not in result):
            feedback.append(dict(index=index, status="invalid", reason=f"{path}.id 请使用现有事项编号，新事项省略 id。"))
            continue
        previous = result.get(ident)
        top_reason = answer.get("reason")
        inherited_reason = ("pending_items" in answer and previous is not None
                            and "reason" not in request
                            and isinstance(top_reason, str) and bool(top_reason.strip()))
        if inherited_reason:
            request = dict(request, reason=top_reason)
        work = request.get("temporary_work")
        bind_on_receipt = isinstance(work, dict) and "actors" not in work and "action_id" not in work
        if bind_on_receipt and request.get("status") == "active" and "action_step" not in request:
            if (step := temporary_gather_step(answer, work.get("resource"), snapshot)) is not None:
                request = dict(request, action_step=step)
        step = request.get("action_step")
        proposal = action_at_step(answer, step)
        item, problem = parse_pending_item(request, previous, sites, worker_ids=worker_ids, game_s=game_s,
                                           snapshot=snapshot, proposal=proposal, commands=commands, turn=turn)
        intent = request.get("staffing_intent")
        track_dispatches = (problem is None and isinstance(intent, dict) and bool(intent.get("actors"))
                            and (item or previous or {}).get("review_if") is not None)
        if item is None and track_dispatches:
            item = previous
        if item is None:
            result_row = dict(index=index, id=ident, status="invalid" if problem else "unchanged",
                              reason=f"{path}.{problem}，修改尚未保存。" if problem else "原事项已保留。")
            if problem and problem.startswith("objectives"):
                result_row["correction"] = dict(path=f"{path}.objectives", example=OBJECTIVES_EXAMPLE)
            feedback.append(result_row)
            continue
        matches = [old_id for old_id, old in result.items() if old_id != ident
                   and purpose_key(old["purpose"]) == purpose_key(item["purpose"])
                   and (not item.get("site") or not old.get("site") or item["site"] == old["site"])]
        changed_subject = previous is None or any(item.get(key) != previous.get(key) for key in ("purpose", "site"))
        if matches and changed_subject and item["status"] in OPEN_STATUSES:
            feedback.append(dict(index=index, id=matches[0], status="duplicate",
                                 reason="已有同目的事项。请用该编号更新下一步、地点或状态。"))
            continue
        if ident is None and len(result) >= MAX_PENDING_ITEMS:
            feedback.append(dict(index=index, status="invalid", reason="待办已满，请先明确关闭或修改已有事项。"))
            continue
        ident = ident or f"todo-{turn}-{index}"
        if item["status"] in CLOSED_STATUSES:
            del result[ident]
        else:
            if track_dispatches:
                item = dict(item, staffing_dispatch_turn=turn)
            if step is not None:
                link = proposed_action_link(proposal, turn, step)
                item = dict(item, last_action=link)
                if bind_on_receipt:
                    proposed = item.pop("temporary_work")
                    link["temporary_work_request"] = {key: proposed[key] for key in ("resource", "review_resource")}
                    if previous and "temporary_work" in previous:
                        item["temporary_work"] = previous["temporary_work"]
            result[ident] = item
        feedback.append(dict(index=index, id=ident, status="applied", item=item,
                             **({"action_step": request["action_step"]} if "action_step" in request else {}),
                             **({"reason_source": "answer.reason"} if inherited_reason else {})))
    return result, feedback


def valid_actors(actors, allowed, previous=()):
    return (isinstance(actors, list) and all(type(ident) is int and ident > 0 for ident in actors)
            and len(set(actors)) == len(actors)
            and (allowed is None or all(ident in allowed or ident in previous for ident in actors)))


def valid_planned_buildings(buildings):
    return isinstance(buildings, list) and len(buildings) <= 6 and all(
        isinstance(kind, str) and kind in FEUDAL_BUILDINGS for kind in buildings)


def parse_objectives(raw):
    if not isinstance(raw, dict) or raw.keys() - {"buildings", "villagers", "stockpile"}:
        return None, "objectives 需为一个 JSON 对象，按需将 buildings、villagers、stockpile 写成并列属性，或用 null 清除"
    targets = {}
    for field, supported in (("buildings", FEUDAL_BUILDINGS), ("stockpile", SOURCES)):
        if field not in raw:
            continue
        counts = raw[field]
        if not isinstance(counts, dict) or any(
                kind not in supported or type(count) is not int or count <= 0 for kind, count in counts.items()):
            return None, f"objectives.{field} 需为有效类型到正整数目标的映射"
        targets[field] = dict(counts)
    if "villagers" in raw:
        villagers = raw["villagers"]
        if type(villagers) is not int or villagers <= 0:
            return None, "objectives.villagers 需为正整数的在场村民目标"
        targets["villagers"] = villagers
    return targets, None


def action_at_step(answer, step):
    if type(step) is not int or step < 1:
        return None
    actions = answer.get("actions") if answer.get("action") == "batch" else [answer]
    if isinstance(actions, list) and step <= len(actions):
        proposal = actions[step - 1]
        if isinstance(proposal, dict):
            return proposal
    return None


def temporary_gather_step(answer, resource, snapshot):
    """Use an implicit link only when exactly one immediate gather could match."""
    actions = answer.get("actions") if answer.get("action") == "batch" else [answer]
    if not isinstance(actions, list) or not isinstance(resource, str) or resource not in SOURCES:
        return None
    matches = []
    for step, action in enumerate(actions, 1):
        if not isinstance(action, dict) or action.get("action") != "gather" or action.get("queue"):
            continue
        kind = action.get("resource")
        if kind is None and snapshot is not None:
            target = entity_reference(action.get("target"), snapshot.entities)
            kind = snapshot.entities.get(target, {}).get("kind")
        if kind is None or isinstance(kind, str) and STOCK_BY_SOURCE.get(kind, kind) == resource:
            matches.append(step)
    return matches[0] if len(matches) == 1 else None


def proposed_action_link(proposal, turn, step):
    link = dict(action_id=action_id(turn, step), status="unknown")
    if proposal and isinstance(name := proposal.get("action"), str):
        link["action"] = name
    return link


def update_pending_item(answer, previous, sites=(), *, worker_ids=None):
    """Return an explicit update, or None when there is no valid change."""
    request = answer.get("pending_item")
    if not isinstance(request, dict):
        return None
    item, _ = parse_pending_item(request, previous, sites, worker_ids=worker_ids,
                                 proposal=action_at_step(answer, request.get("action_step")))
    return item


def parse_temporary_work(work, previous, worker_ids, proposal, commands):
    if not isinstance(work, dict):
        return None, "temporary_work 需为对象或 null"
    actors, resource, review_resource = (work.get(key) for key in ("actors", "resource", "review_resource"))
    reference = work.get("action_id")
    if "action_id" in work:
        if not isinstance(reference, str) or not reference.strip():
            return None, "temporary_work.action_id 需填写已受理的采集动作编号"
        order = next((order for order in reversed(commands) if order.get("action_id") == reference
                      and order["action"] == "gather" and not order.get("queue")), None)
        if order is None or (destination := STOCK_BY_SOURCE.get(order.get("resource"))) is None:
            return None, "temporary_work.action_id 未找到已受理的即时采集动作"
        if (actors is not None and actors != order["actors"]) or (resource is not None and resource != destination):
            return None, "temporary_work 的人选或资源与引用动作不一致"
        # A historical order supplies the actual recipients, even if someone is now unavailable.
        actors, resource = order["actors"], destination
    elif "actors" not in work:
        if not proposal or proposal.get("action") != "gather" or proposal.get("queue"):
            return None, "temporary_work 需填写 actors、已受理的 action_id，或用 action_step 指向本轮即时采集"
        actors = proposal.get("actors")
    allowed = None if reference is not None else worker_ids
    if not actors or not valid_actors(actors, allowed, (previous or {}).get("actors", ())):
        return None, "temporary_work.actors 需提供有效且不重复的人选"
    for field, value in (("resource", resource), ("review_resource", review_resource)):
        if not isinstance(value, str) or value not in SOURCES:
            return None, f"temporary_work.{field} 需为有效资源类型"
    parsed = dict(actors=list(actors), resource=resource, review_resource=review_resource)
    if reference is not None:
        parsed["action_id"] = reference
    return parsed, None


def parse_pending_item(request, previous, sites, *, worker_ids=None, game_s=None, snapshot=None, proposal=None,
                       commands=(), turn=None):
    status = request.get("status")
    if status not in (*OPEN_STATUSES, *CLOSED_STATUSES):
        return None, "status 需使用 active、deferred、completed 或 closed"
    step = request.get("action_step")
    if "action_step" in request and (status != "active" or type(step) is not int or step < 1):
        return None, "action_step 仅用于推进 active 事项，需填写从 1 开始的本轮动作序号"
    current = normalize_saved_gather(previous) if previous and previous["status"] in OPEN_STATUSES else None
    old_review = (current or {}).get("review_if")
    if isinstance(gather := request.get("gather_after"), dict) and "sources" in gather:
        if "review_if" in request:
            return None, "gather_after 的触发条件只需写一次，请填写 review_if"
        gather = dict(gather)
        sources = gather.pop("sources")
        request = dict(request, gather_after=gather, review_if=depletion_condition(sources))
    condition = request.get("review_if", old_review)
    if condition is not None and "review_if" in request:
        condition = read_review_if(condition, snapshot=snapshot, sites=sites, previous=old_review)
        if condition is None:
            return None, "review_if 需用 all 或 any 列出一至四项比较或事件。核对已知编号和区域，资源耗尽需要支持该遥测的新版 XS"
    if current is None and not (status == "active" or status == "deferred" and condition is not None):
        return None, "status 在新建事项时须为 active，或用 deferred 并给出 review_if"

    item = {"status": status}
    for key, limit in (("purpose", 120), ("next_step", 160), ("reason", 120)):
        value = request.get(key, (current or {}).get(key) if key != "reason" else None)
        if isinstance(value, str) and value.strip():
            item[key] = value.strip()[:limit]
        elif key in request or key != "reason":
            return None, f"{key} 需提供非空文字"
    if condition is not None:
        item["review_if"] = condition
        if any("event" in check for check in next(iter(condition.values()))):
            since = (current or {}).get("review_since_game_s") if condition == old_review else None
            since = snapshot.game_s if since is None and snapshot is not None else since
            item["review_since_game_s"] = game_s if since is None else since
        if status in OPEN_STATUSES and (condition != old_review or item["next_step"] != (current or {}).get("next_step")):
            if conflict := conflicting_step_condition(item):
                return None, f"review_if {conflict}"
    objectives = request.get("objectives", (current or {}).get("objectives"))
    if objectives is not None:
        targets, problem = parse_objectives(objectives)
        if problem:
            return None, problem
        if targets:
            item["objectives"] = targets
    buildings = request.get("planned_buildings", (current or {}).get("planned_buildings"))
    if buildings is not None:
        if not valid_planned_buildings(buildings):
            return None, 'planned_buildings 需为最多六个建筑类型字符串的列表，例如 ["house"]，或用 null 清除'
        item["planned_buildings"] = list(buildings)
    villager_target = request.get("planned_villager_target", (current or {}).get("planned_villager_target"))
    if villager_target is not None:
        if type(villager_target) is not int or villager_target < 0:
            return None, "planned_villager_target 需为非负整数，或用 null 清除"
        item["planned_villager_target"] = villager_target
    site = request.get("site", (current or {}).get("site"))
    if site is not None:
        if not isinstance(site, str) or not 1 <= len(site.strip()) <= 32:
            return None, "site 需为长度不超过 32 的非空区域编号，或为 null"
        item["site"] = site.strip()
    search = request.get("search_for", (current or {}).get("search_for"))
    if search is not None:
        if not valid_search_kind(search):
            return None, "search_for 需为 food、berries、livestock、hunt、wood、gold、stone 或 null"
        item["search_for"] = search
    old_work = (current or {}).get("temporary_work")
    clear_work = "temporary_work" in request and request["temporary_work"] is None
    if "temporary_work" not in request:
        if old_work is not None:
            item["temporary_work"] = old_work
    elif request["temporary_work"] is not None:
        work, problem = parse_temporary_work(request["temporary_work"], old_work, worker_ids, proposal, commands)
        if problem:
            return None, problem
        item["temporary_work"] = work
    if (current and (recheck := current.get("berry_recheck"))
            and purpose_key(item["purpose"]) == purpose_key(current["purpose"])
            and site in (current.get("site"), recheck["site"])):
        item["berry_recheck"] = recheck
    if recovery := (current or {}).get("food_recovery_work"):
        item["food_recovery_work"] = recovery
        if clear_work:
            item["food_recovery_work"] = dict(recovery, assignments=[])
            item["food_recovery_work"].pop("first_delivery", None)
        elif "review_if" in request and (status == "deferred" or condition is None):
            item["food_recovery_work"] = dict(recovery, use_review_if=condition is not None)
    if not clear_work and (dispatches := (current or {}).get("staffing_dispatches")):
        item["staffing_dispatches"] = dispatches
    old_intent = (current or {}).get("staffing_intent")
    staffing = request.get("staffing_intent", old_intent)
    if staffing is not None:
        if not isinstance(staffing, dict):
            return None, "staffing_intent 需为对象或 null"
        resource = staffing.get("expected_resource")
        actors = staffing.get("actors", [])
        if not isinstance(resource, str) or resource not in SOURCES:
            return None, "staffing_intent.expected_resource 需为有效资源类型"
        if not valid_actors(actors, worker_ids, (old_intent or {}).get("actors", ())):
            return None, "staffing_intent.actors 需提供有效且不重复的人选，尚未选人可用空列表"
        item["staffing_intent"] = dict(expected_resource=resource, actors=list(actors))
        dispatch_turn = (current or {}).get("staffing_dispatch_turn")
        if not clear_work and condition is not None and item["staffing_intent"] == old_intent and dispatch_turn is not None:
            item["staffing_dispatch_turn"] = dispatch_turn
    old_delivery = (current or {}).get("after_delivery")
    delivery = request.get("after_delivery", old_delivery)
    if delivery is not None:
        if not isinstance(delivery, dict):
            return None, "after_delivery 需为对象或 null"
        actors, resource = delivery.get("actors"), delivery.get("resource")
        if not actors or not valid_actors(actors, worker_ids, (old_delivery or {}).get("actors", ())):
            return None, "after_delivery.actors 需提供有效且不重复的人选"
        if not isinstance(resource, str) or resource not in SOURCES:
            return None, "after_delivery.resource 需为有效资源类型"
        since = game_s
        if old_delivery and old_delivery["resource"] == resource and old_delivery["actors"] == actors:
            since = old_delivery["since_game_s"]
        if since is None:
            return None, "after_delivery 缺少本轮观察时间"
        item["after_delivery"] = dict(actors=list(actors), resource=resource, since_game_s=since)
    old_gather = (current or {}).get("gather_after")
    if "gather_after" not in request:
        if old_gather is not None:
            item["gather_after"] = old_gather
    elif request["gather_after"] is not None:
        gather = read_gather_after(request["gather_after"], snapshot, turn)
        if gather is None:
            return None, "gather_after 需填写村民 actors 和已知的采集目标 target"
        same_order = (old_gather and condition == old_review and gather["target"] == old_gather["target"]
                      and set(gather["actors"]) == set(old_gather["actors"]))
        item["gather_after"] = old_gather if same_order else gather
    if (gather := item.get("gather_after")) and status in OPEN_STATUSES:
        if condition is None or any("text" in check for check in next(iter(condition.values()))):
            return None, "gather_after 需要结构化的 review_if 作为发令条件"
        if "all" in condition and gather["target"] in depletion_targets(condition):
            return None, "gather_after.target 请选采空后要去的下一处资源"
    if current:
        if all(current.get(key) == item.get(key) for key in (*ITEM_FIELDS, "status")):
            return (current, None) if step is not None else (None, None)
        if "reason" not in item:
            return None, "reason 缺失"
        if condition is not None and condition == old_review and "review_due_since" in current:
            item["review_due_since"] = current["review_due_since"]
        if "last_action" in current and purpose_key(item["purpose"]) == purpose_key(current["purpose"]):
            item["last_action"] = current["last_action"]
    if item.get("site") is not None:
        same_site = current and item["site"] == current.get("site")
        if same_site and "site_tile" in current:
            item["site_tile"] = current["site_tile"]
        else:
            anchor = referenced_site(sites, item["site"])
            if anchor and anchor.get("tile"):
                item["site_tile"] = list(anchor.get("scout_alias_tiles", {}).get(item["site"], anchor["tile"]))
    return item, None


def review_pending_items(items, facts, turn, *, snapshot=None, samples=()):
    """Latch the first satisfied observation until the model changes the condition or ends the item."""
    updated = items
    reviews = {}
    for ident, item in items.items():
        if not item.get("review_if"):
            continue
        review = reviews[ident] = evaluate_pending_item(item, facts, snapshot, samples)
        if review["status"] == "met" and "review_due_since" not in item:
            if updated is items:
                updated = dict(items)
            updated[ident] = dict(item, review_due_since=turn)
    return updated, reviews


def evaluate_pending_item(item, facts, snapshot, samples):
    since = item.get("review_since_game_s")
    history = event_history(snapshot, samples, since) if since is not None else ()
    return evaluate_review(item["review_if"], facts, history=history)


def settle_pending_actions(items, outcomes, *, commands=(), feedback=()):
    """Record accepted staffing dispatches and update the exact linked action."""
    updated = items
    for ident, item in items.items():
        gather = item.get("gather_after") or {}
        pending = gather.get("outcome") or {}
        if pending.get("status") == "dispatching" and (outcome := outcomes.get(pending["action_id"])):
            if updated is items:
                updated = dict(items)
            updated[ident] = item = dict(item, gather_after=dict(gather, outcome=dict(pending, **outcome)))
        settled = settle_staffing_dispatches(item, commands)
        if settled is not item:
            if updated is items:
                updated = dict(items)
            updated[ident] = item = settled
        link = item.get("last_action")
        if link and (outcome := outcomes.get(link["action_id"])):
            if updated is items:
                updated = dict(items)
            link = dict(link, **outcome)
            updated_item = updated[ident] = dict(item, last_action=link)
            if outcome["status"] == "unknown":
                continue
            request = link.pop("temporary_work_request", None)
            if request and outcome.get("receipt_status") == "accepted":
                work, problem = parse_temporary_work(dict(request, action_id=link["action_id"]), None, None, None, commands)
                if work is not None:
                    updated_item["temporary_work"] = work
                else:
                    link["temporary_work_error"] = problem
    return keep_berry_rechecks(updated, feedback)


def keep_berry_rechecks(items, feedback):
    """Save the known area on the item associated with a stale berry dispatch."""
    updated = items
    for entry in feedback:
        details = entry.get("details") or {}
        if not (site := details.get("berry_site")) or not (action := entry.get("action_id")):
            continue
        open_items = {ident: item for ident, item in updated.items() if item["status"] in OPEN_STATUSES}
        matches = [ident for ident, item in open_items.items()
                   if (item.get("last_action") or {}).get("action_id") == action]
        if not matches:
            matches = [ident for ident, item in open_items.items() if item.get("site") == site]
        if not matches:
            matches = [ident for ident, item in open_items.items() if item.get("search_for") == "berries"]
        if not matches:
            matches = [ident for ident, item in open_items.items()
                       if item.get("search_for") == "food"
                       or (item.get("staffing_intent") or {}).get("expected_resource") == "food"
                       or (item.get("temporary_work") or {}).get("review_resource") == "food"]
        if len(matches) == 1:
            ident = matches[0]
            item = updated[ident]
            recheck = dict(site=site, action_id=action, requested_target=entry["requested_target"])
            if item.get("berry_recheck") != recheck:
                if updated is items:
                    updated = dict(items)
                updated[ident] = dict(item, berry_recheck=recheck)
    return updated


def settle_staffing_dispatches(item, commands):
    """Match the model's declared staffing in this decision to accepted immediate orders."""
    if (turn := item.get("staffing_dispatch_turn")) is None:
        return item
    intent = item["staffing_intent"]
    actors = set(intent["actors"])
    previous = item.get("staffing_dispatches", {})
    dispatches = dict(previous)
    for order in commands:
        if (order.get("turn") != turn or order["action"] != "gather" or order.get("queue")
                or not (ident := order.get("action_id"))):
            continue
        resource = order.get("resource")
        if STOCK_BY_SOURCE.get(resource, resource) != intent["expected_resource"]:
            continue
        if matched := [actor for actor in order["actors"] if actor in actors]:
            dispatches[ident] = dict(resource=intent["expected_resource"], actors=matched)
    return dict(item, staffing_dispatches=dispatches) if dispatches != previous else item


def pending_item_site(item, sites):
    site = next((row for row in sites if row["site"] == item["site"]
                 and ("site_tile" not in item or list(row.get("tile", ())) == item["site_tile"])), None)
    if site is None and (berry := referenced_site(sites, item["site"])) and berry.get("resource_kind") == "berries":
        if (item["site"].startswith("berries-") or "site_tile" not in item
                or berry.get("scout_alias_tiles", {}).get(item["site"]) == item["site_tile"]):
            site = berry
    if site is not None or "temporary_work" not in item:
        return site
    # The representative mine can change as a new part of the same patch becomes visible.
    kind, _, anchor = item["site"].partition("-")
    if kind in ("gold", "stone") and anchor.isascii() and anchor.isdecimal():
        matches = {row["site"]: row for row in sites
                   if row["site"].startswith(kind + "-") and int(anchor) in row.get("historical_mine_ids", ())}
        if len(matches) == 1:
            return next(iter(matches.values()))
    return None


def staffing_intent_review(item, snapshot, allocation, worker_states):
    intent = item["staffing_intent"]
    expected = intent["expected_resource"]
    jobs = observed_actor_jobs(intent["actors"], snapshot, allocation, worker_states)
    temporary = item.get("temporary_work") or {}
    for row in jobs:
        actual = row["job"]
        if actual == expected:
            state = "expected_job_observed"
        elif (actual == temporary.get("resource") and expected == temporary.get("review_resource")
              and row["id"] in temporary.get("actors", ())):
            state = "temporary_assignment_observed"
        elif actual in SOURCES:
            state = "different_resource"
        elif actual in ("idle", "stalled", "building"):
            state = "expected_job_pending"
        else:
            state = "job_unconfirmed"
        row["state"] = state
    return dict(expected_resource=expected, state="actors_bound" if jobs else "awaiting_actor_choice",
                current_jobs=jobs)


def staffing_dispatch_review(dispatches, snapshot, allocation, worker_states):
    latest = {actor: dict(action_id=ident, resource=order["resource"])
              for ident, order in dispatches.items() for actor in order["actors"]}
    current_jobs = observed_actor_jobs(sorted(latest), snapshot, allocation, worker_states)
    for job in current_jobs:
        job["accepted_dispatch"] = latest[job["id"]]
    return current_jobs


def temporary_work_review(item, site, snapshot, allocation, worker_states, *, due=False):
    recovery = item.get("food_recovery_work", {}) if "temporary_work" not in item else {}
    assignments = {row["actor"]: row for row in recovery.get("assignments", ())}
    work = item.get("temporary_work") or dict(actors=list(assignments), review_resource="food")
    resource = work["review_resource"]
    resources = allocation["resources"]

    balance = resources[resource]
    offered = set(balance["current_targets"]) - set(balance.get("recently_rejected_targets", ()))
    anchor = (site or {}).get("tile") or item.get("site_tile")
    mine_ids = (site or {}).get("historical_mine_ids") if resource in ("gold", "stone") else None
    candidates = []
    if assignments or "site" not in item:
        candidates = [tag for tag in balance["current_targets"] if tag in offered]
    elif anchor is not None:
        for ident, row in snapshot.entities.items():
            if row["kind"] not in SOURCES[resource]:
                continue
            tag = f"{LABELS[row['kind']]}{ident}"
            if tag in offered and (ident in mine_ids if mine_ids else
                                   dist(row["position"][:2], anchor) <= WORK_AREA_TILES):
                candidates.append(tag)
    review = dict(game_s=snapshot.game_s, resource=resource,
                  state="targets_visible" if candidates else "waiting_for_targets",
                  current_targets=candidates,
                  current_jobs=observed_actor_jobs(work["actors"], snapshot, allocation, worker_states))
    if assignments:
        review["source"] = "accepted_recovery_dispatches"
        for job in review["current_jobs"]:
            order = assignments[job["id"]]
            job["accepted_temporary_assignment"] = dict(resource=order["resource"], turn=order["turn"])
    if resource != "food":
        return review
    if delivery := item.get("food_recovery_work", {}).get("first_delivery"):
        review["first_delivery"] = delivery
    staffing = allocation["staffing"]
    open_farms = [tag for tag in staffing.get("open_farm_ids", ()) if tag in offered]
    if assignments and open_farms and not recovery.get("use_review_if"):
        review["recheck_trigger"] = "open_farm_observed"
        due = True
    if due:
        farm = staffing.get("farm_jobs", {}).get("new_farm", {})
        options = farm_build_options(staffing)
        cost = options.get("farm_wood_cost")
        review["food_options"] = dict(
            open_farms=open_farms,
            **options, wood_stock=snapshot.wood,
            wood_after_one_farm=snapshot.wood - cost if cost is not None and snapshot.wood >= cost else None,
            farm_sites_to_recheck=farm.get("sites_to_recheck", []),
            pending_births_at_least=staffing.get("pending_births_at_least"),
            centers_with_unknown_pending_births=staffing.get("centers_with_unknown_pending_births", []),
        )
    return review


def pending_target_age(item):
    stages = []
    for text in (item["purpose"], item["next_step"]):
        for match in STAGE_PURPOSE.finditer(text):
            upgrade, prerequisite = match.groups()
            if upgrade and text[match.end():].lstrip().startswith(("后", "以后", "之后", "完成后", "完毕后")):
                continue  # The age is a timing condition for a different task.
            stages.append(1 if prerequisite == "黑暗" else STAGE_NAMES.index(upgrade or prerequisite))
    # A more advanced explicit goal in either field can explain a lower-age building in the other.
    return max(stages, default=None)


def plans_villager_training(next_step):
    """Recognize a planned order in an existing free-text step."""
    for clause in re.split(r"[,，。；;]", unicodedata.normalize("NFKC", next_step)):
        for match in VILLAGER_TRAINING_STEP.finditer(clause):
            after = clause[match.end():].lstrip()
            if (not TRAINING_STOP.search(clause[:match.start()])
                    and not after.startswith(("后", "以后", "之后", "完成后", "队列", "所需", "开销", "空位"))):
                return True
    return False


def pending_item_view(item, sites, *, snapshot=None, allocation=None, samples=(), review=None, linked_actions=None,
                      jobs=None, resource_search=None, training_covered=False, commands=(), targets=None):
    if not item or item["status"] not in OPEN_STATUSES:
        return None
    site = pending_item_site(item, sites) if "site" in item else None
    result = dict(item, last_action=item.get("last_action"))
    result.pop("stage_review", None)
    result.pop("training_review", None)
    if training_covered and plans_villager_training(item["next_step"]):
        result["training_review"] = dict(status="needs_update", reason_code="villager_task_covered")
    recovery = result.pop("food_recovery_work", {})
    dispatches = result.pop("staffing_dispatches", {})
    result.pop("staffing_dispatch_turn", None)
    if review is not None:
        result["review"] = review
    if resource_search is not None and "search_for" in item:
        result["search_review"] = resource_search_evidence(resource_search, item["search_for"])
    if (link := item.get("last_action")) and (action := (linked_actions or {}).get(link["action_id"])):
        fields = ("action", "status", "reason_code", "delivery", "receipt_status", "awaiting_evidence", "observed")
        if action.get("action") == "scout":
            fields += ("sequence", "target", "point", "game_s")
        result["last_action"] = dict(link, **{key: action[key] for key in fields if action.get(key) is not None})
    if snapshot is not None and snapshot.age is not None and 0 <= snapshot.age < len(STAGE_NAMES):
        target_age = pending_target_age(item)
        if target_age is not None and target_age <= snapshot.age:
            result["stage_review"] = dict(status="needs_update", target_age=STAGE_NAMES[target_age],
                                          observed_age=STAGE_NAMES[snapshot.age], game_s=snapshot.game_s)
    keys = ("state", "last_seen_game_s", "sighting_game_s", "last_checked_game_s",
            "current_target_count", "last_seen_remaining", "current_remaining", "known_resources",
            "camera_action", "build_anchor", "scout_action", "scout_state", "scout_destination")
    if site:
        result["site_observation"] = {key: site[key] for key in keys if key in site}
        if site["site"] != item["site"]:
            result["site_observation"]["matched_site"] = site["site"]
    elif "site" in item:
        result["site_observation"] = {"state": "reference_not_in_current_report"}
    elif item.get("search_for") in ("food", "berries") and "search_review" in result:
        recheck = next((row for row in sites if row.get("resource_kind") == "berries"
                        and (row.get("scout_action") or row.get("scout_state"))), None)
        if recheck:
            result["search_review"]["site_recheck"] = {key: recheck[key] for key in ("site", *keys) if key in recheck}
    if saved := item.get("berry_recheck"):
        berry_site = referenced_site(sites, saved["site"])
        result["berry_recheck"] = (dict(saved, **{key: berry_site[key] for key in keys if key in berry_site})
                                   if berry_site else dict(saved, state="reference_not_in_current_report"))
        if berry_site and berry_site["site"] != saved["site"]:
            result["berry_recheck"]["matched_site"] = berry_site["site"]
    if snapshot is not None and "after_delivery" in item:
        result["after_delivery_review"] = delivery_review(item["after_delivery"], snapshot, samples)
    if snapshot is not None and (gather := item.get("gather_after")):
        status = gather_after_status(item, review, snapshot, samples, commands, targets=targets)
        result["gather_after"] = dict(actors=gather["actors"], target=gather["target"], **status)
    temporary = "temporary_work" in item or bool(recovery.get("assignments"))
    due = "review_due_since" in item or (review or {}).get("status") == "met"
    due_dispatches = dispatches if due else {}
    if snapshot is not None and allocation is not None and (temporary or "staffing_intent" in item or due_dispatches):
        jobs = worker_jobs(snapshot, samples, {}) if jobs is None else jobs
        if temporary:
            result["temporary_work_review"] = temporary_work_review(item, site, snapshot, allocation, jobs, due=due)
        if "staffing_intent" in item:
            result["staffing_intent_review"] = staffing_intent_review(item, snapshot, allocation, jobs)
        if due_dispatches:
            result["staffing_dispatch_review"] = staffing_dispatch_review(due_dispatches, snapshot, allocation, jobs)
    return result
