"""Ground a delegated gather order in the model's chosen resource area."""

from math import dist

from ..bridge.xs_bridge import LABELS, MAX_GATHER_ACTORS, STOCK_BY_SOURCE
from ..observation.resource_sites import find_resource_site, site_recheck, site_targets
from .action_feedback import ActionCheckError


def resolve_gather_site(request, view, context, commands):
    if request.get("target") is not None or request.get("point") is not None:
        raise ActionCheckError("ambiguous_gather_target", "请用 site 指定区域，或用 target 指定具体资源，两项选一。")
    stock, area = find_resource_site(context.allocation["resource_report"], context.work_areas, request["site"])
    if area is None:
        raise ActionCheckError("unknown_resource_site", "本轮没有这个资源区。请从 resource_report 或工作区域中选用编号。")
    kind = area.get("resource_kind")
    resource = request.get("resource")
    if resource is not None and (not isinstance(resource, str) or STOCK_BY_SOURCE.get(resource, resource) != stock
                                 or kind is not None and resource not in (stock, kind)):
        raise ActionCheckError("resource_type_mismatch", "所选区域与声明的采集类型不符。")
    rows = [row for row in site_targets(area, view.targets) if resource in (None, stock, row["kind"])]
    if not rows:
        raise ActionCheckError("site_without_gather_target", "这片资源区目前没有符合条件的可派工编号。",
                               stage="site_resolution", details=dict(site=area["site"], **site_recheck(view, area, commands)))
    if len({row["kind"] for row in rows}) > 1:
        kinds = sorted({row["kind"] for row in rows})
        raise ActionCheckError("mixed_gather_site", "这片工作区有多种采集对象，请明确指定具体 resource 类型。",
                               stage="site_resolution", details=dict(site=area["site"], resource_kinds=kinds))
    actors = request.get("actors")
    worker_ids = actors[:MAX_GATHER_ACTORS] if isinstance(actors, list) else ()
    origins = [row["position"][:2] for ident in worker_ids if type(ident) is int
               and (row := view.targets.get(ident)) and row["kind"] == "worker"]
    rejected = context.allocation["resources"][stock].get("recently_rejected_targets", ())
    target = min(rows, key=lambda row: (f"{LABELS[row['kind']]}{row['id']}" in rejected,
                                       sum(dist(point, row["position"][:2]) for point in origins), row["id"]))
    return dict(request, target=target["id"], site=area["site"])
