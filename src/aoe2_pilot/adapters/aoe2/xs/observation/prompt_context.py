"""Fixed field descriptions and shared references in the model prompt."""

from .review_condition import METRICS, STOCK_METRICS


REVIEW_CONDITION_GUIDE = (
    '\n待办中可观察的回查条件写在 "review_if":{"all":[{"metric":"wood_stock","op":"gte","value":你选择的数值}]}。'
    'next_step 写准备做的事。all 表示全部满足，any 表示满足任一项，每组一至四项。op 可用 gte、gt、lte、lt。'
    '可核对的指标有 ' + '、'.join(f"{key}（{name}）" for key, (_, name) in METRICS.items()) + '。'
    '每项也可用下方 wait_for 同样的游戏事件格式，按保存回查条件以来的观察核对。'
    'review 是本轮核对结果，readings 按条件原顺序列出读数，null 表示未知。review_due_since 表示条件曾满足，待你决定下一步。'
    '要推进该事项，用同一 id 和 status:"active"，并用 action_step 关联本轮动作序号（单条动作为 1）。'
    'last_action 给出关联动作的回执和可见结果。已受理或结果未知时先核对实际效果，未发送或被拒时可修改后再做。'
    '继续暂缓时用 deferred 和新的 review_if。用 review_if:null 可取消这项回查。'
    '可附 planned_buildings 列出尚未下令的建筑，费用按你当前列的计划合计。'
)


GAME_ACTIONS_GUIDE = """\n每轮只返回一个JSON对象。action 是本轮请求执行的操作，reason 用一句话解释同一个决定，批次内逐项适用。决定等待时用 observe；以后再做的事可写进待办，由你在后续轮次决定是否下令。工具：
需要连续操作时，可提交 {"action":"batch","actions":[一到三条完整动作]}，按你给的顺序逐条发令。每轮只处理前三条，超出的动作会逐条反馈为未发送。同一个村民或斥候本批只分配一次即时指令。如果某项以本批前面的指令被接受为前提，在这项写 "depends_on":[1]（引用本批前序动作，从 1 开始，可写多个）。单项格式错误按原序号反馈。前项被拒、未发送或部分执行时，跳过依赖它的动作，独立动作仍可执行。若决定依赖已有人接手、施工完工、出生或研发结果，先用新观察核实，接受回执只表示指令获接受。camera 要放在本轮排定动作的最后；需要去新视野继续的事项写入待办。observe、auto_scout 和取消村民单独提交。
已想好村民盖完住房、兵营等建筑后的采集工作时，可以同批提前排好。例如用一名空闲村民盖房，完工后接手你选好的资源。
{"action":"batch","actions":[{"action":"build","building":"house","actors":[村民数字ID],"site":"view","reason":"建房依据"},{"action":"gather","actors":[同一名村民数字ID],"target":你已选定的本轮可采资源编号,"queue":true,"depends_on":[1],"reason":"后续派工依据"}]}
depends_on 填同一名村民的建造动作序号，追加采集省略 reassign。资源建筑完工后，建造者通常会自行采集附近对应资源。符合你的安排时，可以让游戏自然接续。执行器核对关联施工后用游戏原生 Shift 队列追加采集。queued_gather_requests 记录仍在施工的村民的追加请求，是否接手以新观察为准。
{"action":"build","building":"mill","actors":[一名村民ID],"point":[地图X,地图Y],"reason":"依据"}。建筑可选 mill、lumber_camp、mining_camp、house、barracks、farm。资源建筑的服务区见下一条。木材费用见 costs.building_wood。用原图选空地，用标注图白色十字确认中心坐标，允许半格。build 改变施工者的工作。房屋与资源营地占2×2格，兵营和农田3×3格。
伐木场、采矿营地、磨坊须用本轮 resource_id 或 site 绑定要服务的资源区，即使用作升级前置也需要绑定。伐木场要确认连片树林，单株或不相连的散树可继续采集，但不能当作林区绑定。采矿营地可绑定当前矿点及其所在矿区。site 可用本轮资源区、工作区编号或资源标签。resource_id 用本轮资源 ID 或标签。两项选一。工作区编号会随分工变化，继续建设前要核对实际区域。可同时给 point 自选落点，也可省略 point 让工具找空地。只知道历史位置时先回查或补视野。磨坊若用于在周围发展农田，可给 point 和 unbound_purpose:"farm_area"，省略 site 和 resource_id。在 reason 写明准备在哪里造田，先复核周围空间和已有交粮点。
委托选址可用 search_radius 指定 6 到 17 格的搜索范围，或用 allow_farther_resource_site:true 取消近资源边缘的优先排序。仍可直接给 point 手选。搜索反馈包含范围、占地筛掉的候选数及近期未见地基的记录。
住房和兵营可以省略 point，用 site:"view" 在当前视野找空地，或用 site:[地图X,地图Y] 指定大致区域。工具先比较对已观察到的采食活动的影响，再比较施工距离与周边空间。要优先保留潜在田区，可设置 preserve_farm_space:true。也可自行指定 point。
{"action":"train","target":城镇中心编号,"reason":"依据"}。target 从本轮 town_center_production.centers 取 tag 或 id。preflight_blockers 列出当前人口或食物限制，空列表表示这两项已满足。accepted_pending_birth_at_least 是已接受但尚未核对到出生的订单下界，0 表示目前没有这类证据，null 表示采样不足。player_births_since_last_training_receipt 是收到该城镇中心最近一条训练回执后，己方全局观察到的出生数量。
{"action":"research","technology":科技键,"target":建筑编号,"reason":"依据"}。可选经济科技，从本轮科技选项中状态为 ready 且 affordable 的项目选择科技和 targets。城镇中心的科技、出村、升时代共用队列，各资源建筑使用自己的队列。用途可查 economic-research。
{"action":"camera","target":本轮实体ID,"reason":"依据"}。己方城镇中心 T 可从远处直接回看。也可用 point 选地图白十字，或从 camera_steps 选 direction。回查可用 {"action":"camera","site":"S1","reason":"回看浆果"}，site 也接受本轮实体 ID。W1 是当前伐木区，F1 是当前采食区。远处工作区会先接近一段，last_camera 记录原目的地。换过去后用新画面判断能做什么。
{"action":"auto_scout","target":己方开局斥候编号,"reason":"依据"}。target 可用数字 ID 或 E 标签。开局有斥候时优先开启一次游戏自带的自动侦察，之后经营基地。已开启时让它独立探路，无需重复发送。
{"action":"bring_livestock","actors":[家畜编号],"point":[地图X,地图Y],"reason":"依据"}。从 food_continuity.owned_livestock 选 1 到 4 只已归己方且仍活着的家畜。家畜可以来自画面外，point 用当前画面内的空地坐标，可参考 livestock_dropoffs 选择交粮点旁的地面。
{"action":"scout","target":己方斥候编号,"point":[地图X,地图Y],"reason":"想探的方向"}。target 可用数字 ID 或 E 标签。在当前白色网格选一处可行走地面，可以朝相邻未探明区域前进。切镜头时按基地、固定资源区或地图方向查看，斥候单独行动。
派工和建造按村民实际位置选目标。直线超过34格时，先评估是否值得转场，确认后可附 allow_long_travel:true 并写明用途。
{"action":"cancel_villager","target":城镇中心编号,"reason":"依据"}。只可用本轮 town_center_production.cancel_villager_target，尝试取消一个已识别的村民训练项。结果不明时先重新观察。
{"action":"observe","reason":"等待什么或重新核对什么"}
本轮有明确的跨轮后续安排时，把它写在顶层 "pending_items":[{"status":"active","purpose":"要解决的问题","next_step":"准备做的事","site":"可选的资源区编号"}]，尤其是切镜头后才能做的事。最多保留三条。新事项省略 id，同一目的用已有 id 更新。顶层 reason 可作为多条更新的共同理由，个别事项可以写自己的 reason。暂缓用 deferred，确认完成用 completed，放弃用 closed。省略某事项会保留它。可以一边执行其他动作一边更新待办。""" + REVIEW_CONDITION_GUIDE + """
若要跨轮补某类采集人手，可在待办附 "staffing_intent":{"expected_resource":"food","actors":[]}。资源可选 food、wood、gold、stone。尚未选人时 actors 留空，选定后填你决定的村民编号。staffing_intent_review 对照期望岗位与已观察的实际岗位。可修改期望、人选或暂缓，更新时附 reason。临时岗位可沿用 temporary_work，期待的后续岗位仍保留。待办完成由你明确提交。staffing_intent 可设为 null 清除。
临时改派可在同一待办用 review_if 写回查条件，用 "temporary_work":{"resource":"wood","review_resource":"food"} 记临时岗位和想回查的资源。若本轮正下达这条采集命令，用 status:"active" 和 action_step 指向它，即可沿用其人选。也可直接在 temporary_work 填 actors。资源可选 food、wood、gold、stone，回查指定区域可填 site。temporary_work_review 给出这批人的实际岗位。采食待办到期时，food_options 同时给出空田、新田选项与待出生人数下界，可比较现在调人或等待新人。清除临时安排可将 temporary_work 设为 null。
如果需要跨轮寻找资源，在相应待办写 search_for，例如 berries、food 或 gold。search_review 按这个目标提供当前视野可选数量和以前见过候选的镜头。用 site 指定已知地点，设 search_for:null 取消这项搜索。
W树、B浆果、F家畜、D猎物、G金矿、S石矿、V村民、T城镇中心、L伐木场、M磨坊、C采矿场、H住房、A兵营、P农田、E斥候。可对 D 使用 gather。hunt_with_retaliation_risk 中的活猎物会反击，普通采集命令会直接接近目标。资源只能使用当前列表里的编号。根据新画面和状态区分已发送、已施工、已完成。
stalled_ids 是连续约20游戏秒无目标、无携带、位置未明显改变的村民，即使游戏 idle 为 false 也值得核对，改派时用 reassign。村民的 current_job 记录当前资源目标、携带量和已能辨认的返回状态。农田的 uncertain 表示可能有人在交粮或返回。回执的 work_reassignment 并列记录改派前的工作和已复核的新目标，last_seen_source 是旧来源的上次观察。农田的实际占用以随后观察为准。研发期间仍可继续经营。
按用途选址。建交付点先选接下来要持续采的林区、食物区或矿区，再比较是否需要新建筑。城镇中心收四种资源，采矿营地收金和石。可以先回查成片资源。农田靠交粮点。其他建筑选址时，先看完整占地和周围间隙，给村民往返城镇中心、交付点和工作区留出通路。距离为直线格数。"""


DROPOFF_COMPARISON_GUIDE = (
    "\n交付点比较中的 current_delivery 关联实际工作区，distance_basis 区分已观察交付与最近交付点估算。"
    "delivery_history 记录交付次数、人选和首末时间，距离为直线格数。"
    "visible_sites 列出目前可选的资源区及新建筑的本局造价，can_recheck 指向可回看的其他区域。"
    "按 work_site 或 site 查对应区域。research_budget 是尚未支付的时代研发费用。"
)


OBSERVATION_GUIDE = (
    "\n观察字段。existing_work 是已有岗位及证据。available_target_count 只计本轮可用的新派工目标。"
    "切换视野后目标可为零，已有采集仍可继续。source_unconfirmed 和余量 null 表示尚待核对。"
    "库存倍数依据近期已确认的支出，缺少支出证据时省略。计划费用只计已明确的部分。携带量与已交付量分别核对。"
    "\nstaffing_balance 对照当前分工、库存覆盖、其他资源缺口及可用岗位。coverage 只覆盖所列费用，"
    "demand 为 not_observed 表示近期未见支出或已知需求。reassign_worker_ids 是当前可调的人，"
    "调动时填 reassign:true。选择维持、开岗或改派由你决定。"
    "\n近期行动简报中 receipt_status 是游戏回执，observed 是后续观察。not_sent 表示未发送，"
    "game_rejected 表示游戏收到后拒绝。结合新观察决定是否重试。采集旧编号失效后可用所附 camera_action 回查，"
    "再从新画面的 current_targets 选择编号。resource_options 和 farm_options 是当时复核得到的备选位置。"
    "\nrecent_build_sites 中 sent_pending 表示已发待核对，no_foundation_seen 表示等过仍未见地基，"
    "foundation_seen 表示已看到地基，completed 表示已完工。资源建筑的 delivery 才是实际交付证据。"
    "action_id、sequence 对应落点的最近指令，observed.build_site 可按 action_id 查同一条记录。"
    "施工改派记录会回看原岗位和旧田占用，food_workers_net_change 包含这期间全队的分工变化。"
    "builder_other_structure_id 表示建造者当前在建另一座建筑。红叉标出画面内的旧失败落点。"
    "nearby_visible_resources 统计下令时锚点周围的可采目标。"
    "\nresource_search 记录各镜头看到的目标，省略的类型在该视野没有可操作候选。"
    "largest_wood_group 是可见树锚点周围最大的可采树组。"
    "last_view_intent 记录上次换镜头或派斥候时的理由。"
    "历史地点用来回查，派工用本轮有效编号。"
    "\n可引用对象每行依次为 [标签, 数字ID, 类型, 地图坐标, 其他字段]，命名对象按字段读取。"
    "actors 仍用所选对象的数字ID，地图坐标仍为 [X, Y]。"
    '\n短等待的 wait_for 和跨轮 review_if 共用游戏事件与库存比较格式。可用 {"event":"resource_income","resource":"food"}、'
    '{"event":"building_finished","target":已有建筑或地基编号}、{"event":"research_state_changed","target":"feudal"}、'
    '{"event":"workers_delivered","actors":[你选的村民编号],"resource":"food"}。'
    '资源可选 food、wood、gold、stone，研发可选 feudal 或 castle。workers_delivered 等指定村民各交付一次。'
    '短等待可在同一个 wait_for 列表混用游戏事件和库存比较（' + '、'.join(STOCK_METRICS) + '）。'
    '库存按最新读数核对，阈值由你选。选 observe 时，任一项满足或短等待到期即回到新观察。'
    '近期行动简报的 wait_result 给出命中的条件及证据，或到期时仍待确认的条件。'
)

OBJECT_COLUMNS = ("tag", "id", "kind", "tile")


def objects_for_prompt(objects):
    """Write common object fields positionally, retaining all per-object details."""
    result = []
    for row in objects:
        if all(column in row for column in OBJECT_COLUMNS):
            details = {key: value for key, value in row.items() if key not in OBJECT_COLUMNS}
            result.append([*(row[column] for column in OBJECT_COLUMNS), details])
        else:
            result.append(row)
    return result


def action_summary_for_prompt(actions, placements, farm_builds=()):
    """Refer to a placement only when it contains the same observed outcome."""
    by_action = {site["action_id"]: site for site in placements if site.get("action_id")}
    farm_reviews = {row["action_id"] for row in farm_builds if row.get("action_id") and row.get("work_reassignment")}
    result = []
    for action in actions:
        observed = action.get("observed") or {}
        site = by_action.get(action.get("action_id")) if action["action"] == "build" else None
        if site is not None and observed.get("state") == site.get("state"):
            repeated = {key for key in ("structure_id", "delivery") if key in observed and key in site
                        and observed[key] == site[key]}
            if repeated:
                details = {key: value for key, value in observed.items() if key not in repeated}
                action = dict(action, observed=dict(details, build_site=site["action_id"]))
        if action.get("action_id") in farm_reviews and "work_reassignment" in action:
            action = {key: value for key, value in action.items() if key != "work_reassignment"}
        result.append(action)
    return result
