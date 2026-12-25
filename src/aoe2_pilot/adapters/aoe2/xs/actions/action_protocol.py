"""Parse model decisions against the current AoE2 observation."""

from aoe2_pilot.core.model import require_decision_action

from ..bridge.xs_bridge import BUILDINGS, ECONOMIC_TECHS, FEUDAL_BUILDINGS, LABELS, MAP_RESOURCES, MAX_GATHER_ACTORS
from ..bridge.xs_bridge import RESOURCES, STOCK_BY_SOURCE, available_worker, idle
from ..observation.farm_work import require_open_farm
from ..observation.production import town_center_targets, training_intent
from ..observation.resource_report import referenced_site
from ..trials.build_evidence import unfinished_building
from .action_feedback import ActionCheckError
from .economic_research import research_building


WORK_ACTIONS_GUIDE = """
派工用 {"action":"gather","actors":[村民数字ID],"target":本轮资源编号,"reason":"依据"}。从本轮 current_targets 选可派工目标。resource 可省略，也可填与目标匹配的资源大类或具体类型。调动正在工作的村民时填 reassign:true。单条采集命令最多发送六人。提交超过六人时可拆成多条，或用 reassign:true 显式整组改派，由回执列出尚未发送的人选。
村民的 assignment_state 是派工校验状态。idle 可直接指派，requires_reassign 要显式附 reassign:true，building 正在施工。work_target 给出当前目标编号；目标相同的村民可先观察进展。
也可用 {"action":"gather","actors":[村民数字ID],"site":本轮资源区或工作区编号}，由工具在同一区选具体采集对象。site 与 target 两项选一。工作区内有多种食物时用 resource 指定具体类型，例如 berries。没有可派工编号时可用结果里的回看或补视野动作。
编号失效时，若 action_summary 有 camera_action，可回查旧地点。last_seen_resource 是上次读数，回查后用新观察提供的编号派工。
派村民耕田也用 gather，从 farm_targets 选空田，每块田只派一人。造新田用 {"action":"build","building":"farm","actors":[村民数字ID],"site":交粮点编号}，从 farm_jobs 的 new_farm.dropoff_sites 选已完工的城镇中心或磨坊。手选田位时给 point:[地图X,地图Y] 并省略 site。farm_jobs 的 open_farms_to_recheck 和 new_farm.sites_to_recheck 提供回看动作，切回后按新画面核对。
同一交粮点连续开田时，在这条 build 的 actors 填你选的多个村民。每人一块，逐块使用本轮剩余执行名额。farm_build_results 列出每个人的落点和受理、拒绝或未发送状态。
批量接手空田用 {"action":"assign_farms","actors":[12,18],"farms":["P30","P31"],"reassign":true}。示例编号换成本轮自选人选和空田，等长、按位置一一对应、不重复。每对用一个执行名额，farm_assignment_results 逐对列回执。单人也可用 gather。
派工被拒时，staffing_check 对照当时的分工和人选。new_workers_if_each_assigned 是这些人各自接上岗位时能新增的人数，options 按最新观察给出可选工作。实际人数变化见 staffing_change。
staffing_review 汇总岗位中断、近期调动、资源缺口和可补的岗位。结合当前在岗人手、来源和近期收支决定怎么分工。"""


def entity_reference(value, targets):
    if type(value) is int:
        return value
    if not isinstance(value, str) or not 1 <= len(value) <= 12:
        return None
    if value.isascii() and value.isdecimal():
        ident = int(value)
        return ident if ident in targets else None
    suffix = value[1:]
    if not suffix.isascii() or not suffix.isdecimal():
        return None
    ident = int(suffix)
    row = targets.get(ident)
    if row and value == f"{LABELS.get(row['kind'])}{ident}":
        return ident
    return None


def action_id(turn, index):
    return f"{turn}.{index}"


def appends_to_current_gather(request):
    return request.get("action") == "gather" and request.get("queue") is True and "depends_on" not in request


def map_point(answer):
    point = answer.get("point")
    if not isinstance(point, list) or len(point) != 2 or any(
        type(value) not in (int, float) or not 1 <= value <= 1000 or (value * 2) % 1 for value in point
    ):
        raise ValueError("point 请使用画面的地图坐标，精确到半格，例如 [120, 84.5]")
    return point


def remembered_mine(reference, survey_sites, kind=None):
    """Resolve only an actionable and unambiguous historical mine for camera movement."""
    label = str(reference) if type(reference) is int else reference
    if not isinstance(label, str) or not label.isascii() or len(label) > 24:
        return None
    tag = {"G": "gold", "S": "stone"}.get(label[:1])
    if tag:
        label = label[1:]
    if kind and tag and tag != kind:
        return None
    if not label.isdecimal():
        return None
    number = int(label)
    matches = {}
    for site in survey_sites:
        resource, _, anchor = site["site"].partition("-")
        if (resource not in ("gold", "stone") or ((kind or tag) and resource != (kind or tag))
                or not site.get("camera_action")):
            continue
        if str(number) == anchor or number in site.get("historical_mine_ids", ()):
            matches[site["site"]] = site
    return next(iter(matches.values())) if len(matches) == 1 else None


def camera_center(tile):
    # XS rejects coordinate-based camera requests below one on either axis.
    return [max(1, value) for value in tile[:2]]


def camera_target(answer, targets, survey_sites, camera_steps):
    if answer.get("point") is not None or ("site" in answer and answer.get("target") is not None):
        raise ValueError("换视野请只指定 direction、point、target 或 site 其中一种")
    reference = answer.get("site", answer.get("target"))
    site = referenced_site(survey_sites, reference)
    if site is None:
        ident = entity_reference(reference, targets)
        if ident in targets:
            if targets[ident]["kind"] == "scout":
                raise ActionCheckError("scout_camera_disabled", "斥候独立探路。请按城镇中心、已知资源区或地图方向切镜头。")
            return dict(action="camera", point=camera_center(targets[ident]["position"]), target=ident, actors=[])
        if "site" not in answer:
            site = remembered_mine(reference, survey_sites)
    if site is None:
        raise ActionCheckError("invalid_target", "请使用本轮给出的侦察点、工作区域或资源编号。")
    if site.get("camera_reachable") is False:
        direction = site.get("toward")
        step = (camera_steps or {}).get(direction)
        if step is None:
            raise ActionCheckError("site_out_of_reach", "该地点离当前镜头太远，本轮没有可用的接近方向")
        return dict(action="camera", target=-1, point=list(step), direction=direction,
                    site_destination=dict(site=site["site"], tile=list(site["tile"])), actors=[])
    tile = list(site["tile"])
    point = camera_center(tile)
    decision = dict(action="camera", target=-1, point=point, site=site["site"], actors=[])
    if point != tile:
        decision["site_destination"] = dict(site=site["site"], tile=tile)
    return decision


def build_intent(answer, *, feudal):
    """Identify the building before resolving its site or checking the budget."""
    kinds = FEUDAL_BUILDINGS if feudal else BUILDINGS
    building = answer.get("building")
    if not isinstance(building, str) or building not in kinds:
        raise ValueError("Unknown building")
    return dict(action="build", building=building, target=kinds[building])


def parse_decision(answer, targets, *, map_actions=False, feudal=False, survey_sites=(), camera_steps=None,
                   farm_targets=(), farm_states=None, castle=False, site_preview=False):
    action = require_decision_action(answer)
    queued = answer.get("queue") is True
    if queued:
        actors = answer.get("actors")
        existing_gather = appends_to_current_gather(answer)
        if (not feudal or action not in ("gather", "build") or not isinstance(actors, list) or not actors
                or (not existing_gather and len(actors) != 1)
                or answer.get("reassign") is True):
            code = "invalid_queue_gather" if action == "gather" else "invalid_worker_queue"
            message = ("给当前采集追加工作时请指定村民并省略 reassign。" if existing_gather
                       else "追加本批动作须指定一名村民并省略 reassign。")
            raise ActionCheckError(code, message)
    if action == "observe":
        return dict(action=action)
    if map_actions and action == "camera" and "direction" in answer:
        direction = answer["direction"]
        if any(answer.get(key) is not None for key in ("point", "target", "site")):
            raise ValueError("换视野请只指定 direction、point、target 或 site 其中一种")
        if not isinstance(direction, str) or direction not in (camera_steps or {}):
            raise ActionCheckError("invalid_direction", "请使用本轮 camera_steps 中列出的方向")
        return dict(action=action, target=-1, point=list(camera_steps[direction]), direction=direction, actors=[])
    if feudal and map_actions and action == "auto_scout":
        target = entity_reference(answer.get("target"), targets)
        if targets.get(target, {}).get("kind") != "scout":
            raise ValueError("请指定当前列出的己方开局斥候 ID")
        return dict(action=action, target=target, actors=[])
    if feudal and map_actions and action == "camera" and ("site" in answer or "target" in answer):
        return camera_target(answer, targets, survey_sites, camera_steps)
    if map_actions and not feudal and action == "finish":
        assessments = {kind: answer.get(kind) for kind in ("mill", "mining_camp")}
        if any(not isinstance(value, str) or not value.strip() for value in assessments.values()):
            raise ValueError("Describe the outcome or rationale for both optional resource buildings")
        return dict(action=action, assessments=assessments)
    if map_actions and action == "camera" and "target" in answer:
        target = entity_reference(answer["target"], targets)
        if target not in targets:
            raise ValueError("镜头目标请用当前列出的资源或建筑 ID")
        if targets[target]["kind"] == "scout":
            raise ActionCheckError("scout_camera_disabled", "斥候独立探路。请按城镇中心、已知资源区或地图方向切镜头。")
        return dict(action=action, point=list(targets[target]["position"][:2]), target=target, actors=[])
    if map_actions and action in ("build", "camera", "scout"):
        point = map_point(answer)
        if action == "camera":
            return dict(action=action, point=point, target=-1, actors=[])
        if action == "scout":
            target = entity_reference(answer.get("target"), targets)
            if targets.get(target, {}).get("kind") != "scout":
                raise ValueError("请指定当前列出的己方斥候 ID")
            return dict(action=action, point=point, target=target, actors=[])
        intent = build_intent(answer, feudal=feudal)
        building = intent["building"]
        actors = answer.get("actors")
        raw_anchor = answer.get("resource_id")
        anchor = entity_reference(raw_anchor, targets) if feudal else raw_anchor
        preview_without_worker = site_preview and actors is None
        if not preview_without_worker and (not isinstance(actors, list) or len(actors) != 1 or type(actors[0]) is not int):
            raise ValueError("Construction requires exactly one worker ID")
        resource = targets.get(anchor, {}).get("kind") if type(anchor) is int else None
        anchor_optional = feudal and raw_anchor is None
        if building in RESOURCES and not anchor_optional and resource not in RESOURCES[building]:
            if feudal:
                matching_ids = [ident for ident, row in targets.items() if row["kind"] in RESOURCES[building]]
                if not matching_ids:
                    raise ValueError(f"本帧没有 {building} 对应的可用资源 ID。可换视野找资源，或改做其他操作。")
                raise ValueError(f"{building} 的 resource_id 应使用当前同类目标之一：{matching_ids}")
            raise ValueError("Choose a currently listed resource of the appropriate kind")
        actor = None if preview_without_worker else targets.get(actors[0])
        if not preview_without_worker and (not actor or actor["kind"] != "worker"):
            raise ValueError("请指定当前列出的己方村民 ID")
        order = dict(intent, point=point, actors=actors or [], resource_id=anchor if resource else None, resource=resource,
                     reassign=not queued and answer.get("reassign", actor is not None and not idle(actor)) is True,
                     **({"queue": True} if queued else {}),
                     **({"allow_long_travel": True} if answer.get("allow_long_travel") is True else {}))
        if building == "market" and "additional_market_purpose" in answer:
            purpose = answer["additional_market_purpose"]
            if not isinstance(purpose, str) or not purpose.strip():
                raise ValueError("additional_market_purpose 需要说明额外市场在本局的具体用途。")
            order["additional_market_purpose"] = purpose.strip()[:160]
        return order
    target = answer.get("target")
    if map_actions and action == "continue_build":
        target = entity_reference(target, targets)
        foundation = targets.get(target, {})
        if not unfinished_building(foundation) or (not feudal and foundation["kind"] not in BUILDINGS):
            raise ActionCheckError("foundation_unavailable", "请从 foundations 选择一座当前未完工的己方建筑。")
        if (answer.get("building", foundation["kind"]) != foundation["kind"]
                or any(answer.get(key) is not None for key in ("point", "site", "resource_id"))):
            raise ActionCheckError("construction_target_conflict", "续建只使用该已有地基，不需要另选位置或资源区。")
        actors = answer.get("actors")
        if (not isinstance(actors, list) or not 1 <= len(actors) <= MAX_GATHER_ACTORS
                or any(type(actor) is not int or targets.get(actor, {}).get("kind") != "worker" for actor in actors)
                or len(set(actors)) != len(actors)):
            raise ActionCheckError("invalid_construction_workers", "续建需要一至六个不重复的己方村民数字 ID。")
        return dict(action=action, target=target, building=foundation["kind"], actors=actors,
                    reassign=answer.get("reassign") is True,
                    **({"allow_long_travel": True} if answer.get("allow_long_travel") is True else {}))
    if feudal and action == "research":
        technology = answer.get("technology")
        if not isinstance(technology, str) or technology not in ECONOMIC_TECHS:
            raise ActionCheckError("unsupported_technology", "请从 economic_research 选择当前科技。")
        target = entity_reference(target, targets)
        if not research_building(technology, targets.get(target, {})):
            raise ActionCheckError("invalid_research_building", "请从该科技的 targets 选择对应的已完工己方建筑。")
        return dict(action=action, target=target, technology=technology, actors=[])
    if action == "train" or (feudal and action in ("research_feudal", "cancel_villager")) or (
        castle and action == "research_castle"
    ):
        if target is None:
            raise ActionCheckError("missing_target", "请从 town_center_production.centers 选择本轮己方城镇中心。")
        target = entity_reference(target, targets)
        if not any(center["id"] == target for center in town_center_targets(targets)):
            raise ActionCheckError("invalid_target", "目标编号无效，请使用本轮己方城镇中心的数字 ID 或 T 标号。")
        order = dict(action=action, target=target, actors=[])
        if feudal and action == "train" and (intent := training_intent(answer)):
            order["training_intent"] = intent
        return order
    if feudal and action in ("gather", "assign_farm"):
        target = entity_reference(target, targets)
        kind = targets.get(target, {}).get("kind")
        if action == "assign_farm" or kind == "farm":
            actors = [answer.get("actor")] if action == "assign_farm" else answer.get("actors")
            if not isinstance(actors, list) or len(actors) != 1 or (action == "assign_farm" and "actors" in answer):
                raise ActionCheckError("farm_worker_count", "耕田请指定一名村民。其他村民请各自选择空田或其他工作。")
            if type(actors[0]) is not int or targets.get(actors[0], {}).get("kind") != "worker":
                raise ActionCheckError("invalid_farm_worker", "耕田请指定一名当前列出的村民。")
            if farm_states is not None and target in farm_states and f"P{target}" not in farm_targets:
                farm = farm_states[target]
                require_open_farm(target, farm)
                if farm.get("on_screen") is False:
                    raise ActionCheckError("farm_outside_view", f"农田 P{target} 已观察为空田，但不在当前视野。"
                                           "可用 farm_jobs 的 open_farms_to_recheck 回看，再核对空闲状态。")
            if not farm_targets:
                raise ActionCheckError("no_open_farm", "本轮没有可接手的空田。可核对其他可采食物或委托建新田。")
            if kind != "farm" or f"P{target}" not in farm_targets:
                raise ActionCheckError("farm_not_offered", "请从本轮 farm_targets 选一块可接手的空田。")
            if "resource" in answer and answer["resource"] not in ("food", "farm"):
                raise ValueError("农田的 resource 可用 food 或 farm，也可省略")
            return dict(action="gather", target=target, resource="farm", actors=actors,
                        reassign=answer.get("reassign") is True,
                        **({"queue": True} if queued else {}),
                        **({"allow_long_travel": True} if answer.get("allow_long_travel") is True else {}))
    if type(target) is not int or target not in targets:
        if feudal and action == "gather":
            reference = repr(answer.get("target"))[:30]
            resource = answer.get("resource")
            mine = remembered_mine(answer.get("target"), survey_sites, resource) if resource in ("gold", "stone") else None
            raise ActionCheckError("invalid_target", f"采集目标 {reference} 未匹配本帧资源编号。"
                             "请从所需资源的 current_targets 原样选一个标签；为空时可换视野重新找。"
                             "旧侦察记录只用于回查。",
                             details={"camera_action": mine["camera_action"]} if mine else None)
        raise ValueError("Target must be a currently listed integer ID")
    kind = targets[target]["kind"]
    actors = answer.get("actors")
    gatherable = set(MAP_RESOURCES) if map_actions else {"wood", "berries", "livestock"}
    if action == "gather" and kind in gatherable and isinstance(actors, list):
        if feudal and "resource" in answer and answer["resource"] not in (kind, STOCK_BY_SOURCE[kind]):
            raise ActionCheckError("resource_type_mismatch", f"目标 {LABELS[kind]}{target} 属于 {STOCK_BY_SOURCE[kind]}，与所声明的采集资源不符。"
                             f"该目标对应类型 {kind}，也可省略 resource，由目标确定。")
        if not actors or any(type(actor) is not int for actor in actors):
            raise ValueError("Provide one to six numeric worker IDs")
        if len(set(actors)) != len(actors):
            raise ValueError("Do not repeat an actor ID")
        decision = dict(action=action, target=target, actors=actors, resource=kind)
        if queued:
            decision["queue"] = True
        if answer.get("allow_long_travel") is True:
            decision["allow_long_travel"] = True
        if map_actions and answer.get("reassign") is True:
            decision["reassign"] = True
        if len(actors) > MAX_GATHER_ACTORS:
            if not feudal or not decision.get("reassign"):
                message = f"单条派工最多发送 {MAX_GATHER_ACTORS} 人，请拆成多条。"
                if feudal and not queued:
                    message += "要提交更大的整组改派，请显式指定 reassign:true。"
                raise ActionCheckError("gather_actor_limit", message)
            if any(actor not in targets or not available_worker(targets[actor], reassign=True) for actor in actors):
                raise ValueError("整组改派须使用本轮仍可调动的己方村民 ID")
            decision["actors"] = actors[:MAX_GATHER_ACTORS]
            decision["remaining_actors"] = actors[MAX_GATHER_ACTORS:]
        return decision
    raise ValueError("Unsupported action or target type")
