"""Project live construction assignments independently of build-order receipts."""

from collections import defaultdict

from ..bridge.xs_bridge import LABELS
from ..trials.build_evidence import construction_workers, unfinished_building


FOUNDATION_TOOL = (
    '未完工己方建筑见 foundations。想获得同类建筑或腾出人口时，先看已有地基的进度和施工者。'
    '同一座仍能满足用途且无人施工时，优先用 {"action":"continue_build","target":地基标号,'
    '"actors":[村民数字ID],"reason":"依据"} 接续，也可为在建地基加人。选择一至六人；'
    '要调动正在做其他工作的村民时附 reassign:true。续建不需要再放地基或支付新建费用。'
)


def foundation_observation(snapshot, *, kinds=None):
    workers_by_target = defaultdict(list)
    for worker, target in construction_workers(snapshot).items():
        workers_by_target[target].append(worker)
    foundations = []
    for ident, row in sorted(snapshot.entities.items()):
        kind = row["kind"]
        if (kinds is not None and kind not in kinds) or not unfinished_building(row):
            continue
        builders = workers_by_target[ident]
        foundations.append(dict(id=ident, tag=f"{LABELS[kind]}{ident}", kind=kind, tile=list(row["position"][:2]),
                                build_points=row["build_points"], required_points=row["required_points"],
                                builder_ids=builders, state="has_builders" if builders else "no_builder_observed"))
    return foundations
