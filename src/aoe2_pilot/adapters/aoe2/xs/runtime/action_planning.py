"""Resolve model proposals using the same rules for execution and preview."""

from ..actions.action_feedback import ActionCheckError
from ..actions.action_protocol import parse_decision
from ..actions.build_site import resolve_build_site
from ..actions.production_orders import is_training_group, production_request
from ..actions.rally import parse_rally
from ..actions.resource_orders import resolve_gather_site
from ..actions.unit_orders import UNIT_ACTIONS, parse_unit_order
from ..observation.action_evidence import resource_recheck
from ..trials.placement_feedback import placement_constraints


def resolve_action(request, view, economy, samples, commands, sent, *, farm_failures=None,
                   map_actions=False, castle=False, task_mode=False):
    feudal = economy is not None
    game_request = production_request(request) if feudal else request
    name = game_request["action"]
    observed = view.snapshot
    if feudal and "gather_after" in request:
        raise ActionCheckError("misplaced_gather_after", "请把 gather_after 写进 pending_items 的对应事项，后续派工尚未发送。")
    if feudal and is_training_group(request):
        raise ActionCheckError("backend_action_unavailable", "此训练数量须通过 XS 短队列提交。AoE2Control 请使用 queue_total。")
    placements = economy.placements if feudal else ()
    construction = ()
    if feudal and name == "build":
        sites = economy.construction
        placements = placement_constraints(placements, (site for site in sites if site["state"] == "sent_pending"), sent)
        construction = placement_constraints((), sites, sent)
        decision = resolve_build_site(request, view.targets, observed, view.capture_size, economy.work_areas, placements,
                                      samples=samples, farm_failures=farm_failures,
                                      resource_report=economy.allocation["resource_report"])
        if decision is None:
            raise ActionCheckError("invalid_parameters",
                                   "新建需指定可用建筑类型和落点或选址范围。续建已有地基请用 continue_build，并填写 target。",
                                   stage="site_resolution")
    elif feudal and (name == "move" or name in UNIT_ACTIONS):
        decision = parse_unit_order(game_request, observed)
        name = decision["action"]
    elif feudal and name == "set_rally":
        decision = parse_rally(request, view)
    else:
        delegated = feudal and name == "gather" and request.get("site") is not None
        resolved = resolve_gather_site(request, view, economy, commands) if delegated else game_request
        try:
            decision = parse_decision(resolved, view.targets, map_actions=map_actions, feudal=feudal,
                                      castle=castle or (task_mode and name == "research_castle"),
                                      survey_sites=economy.survey_sites if feudal else (),
                                      farm_targets=economy.farm_targets if feudal else (),
                                      farm_states=view.farm_states, camera_steps=view.look_options)
        except ActionCheckError as error:
            if feudal and name == "gather" and not delegated and error.reason_code == "invalid_target":
                rejection = dict(action=name, reason_code=error.reason_code, requested_target=resolved.get("target"),
                                 requested_parameters=resolved)
                recovery = resource_recheck(view, economy.allocation["resource_report"], samples, rejection, commands)
                if recovery and "berry_site" in recovery:
                    error.details = dict(error.details or {}, **recovery)
            raise
        if delegated:
            decision["site"] = resolved["site"]
    if "queue_total" in game_request and feudal:
        if observed.backend != "aoe2control":
            raise ActionCheckError("backend_action_unavailable", "XS 的 production 训练可用 count 指定新增村民单数，请省略 queue_total。")
        decision["queue_total"] = game_request["queue_total"]
    return decision, name, placements, construction


def require_army_mode(action, *, task_mode, army):
    if action == "rally_army" and not (army or task_mode):
        raise ActionCheckError("military_trial_required", "移动军事单位在 first-army 模式可用。")
