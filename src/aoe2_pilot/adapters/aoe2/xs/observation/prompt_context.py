"""Fixed field descriptions and shared references in the model prompt."""

import json

from .pending_item import OBJECTIVES_EXAMPLE
from .review_condition import METRICS, STOCK_METRICS
from .resource_sites import RESOURCE_RECOVERY_FIELDS
from ..actions.building_space import MIN_TOWN_CENTER_DROPOFF_GAP_TILES


REVIEW_CONDITION_GUIDE = (
    '\n待办中可观察的回查条件写在 "review_if":{"all":[{"metric":"wood_stock","op":"gte","value":你选择的数值}]}。'
    'next_step 写准备做的事。all 表示全部满足，any 表示满足任一项，每组一至四项。op 可用 gte、gt、lte、lt。'
    '可核对的指标有 ' + '、'.join(f"{key}（{name}）" for key, (_, name) in METRICS.items()) + '。'
    '每项也可用下方 wait_for 同样的游戏事件格式，按保存回查条件以来的观察核对。'
    '还可用 {"event":"resources_depleted","targets":["B40","B41"]} 等所列自然资源全部耗尽，或用 site 选一个已知资源区，工具按所选区域的已知对象核对。'
    'review 是本轮核对结果，readings 按条件原顺序列出读数，null 表示未知。review_due_since 表示条件曾满足，待你决定下一步。'
    'training_review 表示已有村民和已受理队列覆盖了村民任务，请核对原续训安排是否还要继续。'
    '要推进该事项，用同一 id 和 status:"active"，并用 action_step 关联本轮动作序号（单条动作为 1）。'
    'next_step 是你写的计划。last_action 为 null 表示这项待办没有关联动作。派斥候时用 action_step 关联实际提交的 move，'
    '根据 last_action 的 delivery 和 receipt_status 核对下令。已受理或结果未知时先核对实际效果，未发送或被拒时可修改后再做。'
    '继续暂缓时用 deferred 和新的 review_if。用 review_if:null 可取消这项回查。'
    '可附 planned_buildings 列出尚未下令的建筑，费用按你当前列的计划合计。'
    '可在 pending_items 列表的对应事项内填写 planned_villager_target。它表示计划达到的在场村民总数，'
    '含已出生的村民、已受理的队列和任务还需补的人。用 null 清除。'
    '建设目标的 build_feedback.latest_attempt 给出该建筑的最近一次结果。'
    'resource_options 按本轮视野提供可绑定区域和回查动作，采用同区候选时自行选择建造者。'
)


SELF_TASK_GUIDE = (
    "\n按用户给的总目标和当前局势，自己定一组可核对的阶段任务，并在同一份回复里提交本轮动作。"
    "在 pending_items 列表的对应事项内用一个 objectives 对象保存定量任务，三个属性可按需并列填写。"
    "buildings 填建筑类型到己方完工总数的映射，"
    "villagers 填希望达到的在场村民总数，stockpile 填 food、wood、gold、stone 中所需资源的当前库存目标。"
    "task_progress 显示实际进度，task_training_progress 区分待出生、尚未排单和完成，task_actions 列出相关动作。"
    "地基和待出生队列分别在完工和出生后计入完成数。新事项省略 id。"
    "局势改变时，用原 id 和理由替换整组 objectives，省略则沿用。可暂缓、结束或用 null 清除这组任务。"
    "单纯设定任务可省略 planned_buildings 和 review_if。"
    "格式有误时，待办反馈的 correction.path 给出目标位置，correction.example 展示该字段的写法。"
    "\n下面是一份完整的回复示例。按本局情况决定动作、建筑类型和数量。\n"
    + json.dumps({
        "action": "observe",
        "reason": "先记录下一阶段任务",
        "pending_items": [{
            "status": "active",
            "purpose": "安排新增采集人手",
            "next_step": "核对住房和生产队列",
            "objectives": OBJECTIVES_EXAMPLE,
        }],
    }, ensure_ascii=False, separators=(",", ":"))
    + "\n"
)


GAME_ACTIONS_GUIDE = """\n每轮只返回一个JSON对象。action 是本轮请求执行的操作，reason 用一句话解释同一个决定，批次内逐项适用。决定等待时用 observe；以后再做的事可写进待办，由你在后续轮次决定是否下令。工具：
需要连续操作时，可提交 {"action":"batch","actions":[一到三条完整动作]}，按你给的顺序逐条发令。每轮只处理前三条，超出的动作会逐条反馈为未发送。同一个村民或斥候本批只分配一次即时指令。如果某项以本批前面的指令被接受为前提，在这项写 "depends_on":[1]（引用本批前序动作，从 1 开始，可写多个）。单项格式错误按原序号反馈。前项被拒、未发送或部分执行时，跳过依赖它的动作，独立动作仍可执行。先用新观察核实施工、出生或研发等结果。执行到 camera 时结束本批，后面的动作按原序号反馈为未发送。需要新视野的事项写入待办。observe、auto_scout 和取消村民单独提交。
不同村民分别补房和造田时，独立提交，无需互相引用。已想好村民盖完住房、兵营等建筑后的采集工作时，可以同批提前排好。例如用一名空闲村民盖房，完工后接手你选好的资源。
{"action":"batch","actions":[{"action":"build","building":"house","actors":[村民数字ID],"site":"view","reason":"建房依据"},{"action":"gather","actors":[同一名村民数字ID],"target":你已选定的本轮可采资源编号,"queue":true,"depends_on":[1],"reason":"后续派工依据"}]}
村民的 move、build、gather 可用 queue:true 追加。接在本批前一项动作后时，每条追加只指定同一名村民，并用 depends_on 指向那一项。省略 reassign。例如让一人先移动、再盖房、最后接采集。资源建筑完工后，建造者通常会自行采集附近对应资源。
给已经在采集的村民安排后续可用 {"action":"gather","actors":[村民数字ID],"target":本轮可采资源编号,"queue":true,"reason":"完成当前采集后接手下一处"}。省略 depends_on 和 reassign，可单独提交或放进批次，最多六人，耕田仍一田一人。原生 Shift 接在该村民的当前任务或队尾，按观测条件派工用下方的 gather_after。recent_worker_queue_requests 记录已请求追加的动作与原采集目标 queue_after_target，queued_gather_requests 记录施工后的追加。实际接手以后续观察为准。
{"action":"build","building":"mill","actors":[一名村民ID],"point":[地图X,地图Y],"reason":"依据"}。建筑可选 mill、lumber_camp、mining_camp、house、barracks、farm。资源建筑的服务区见下一条。木材费用见 costs.building_wood。用原图选空地，用标注图白色十字确认中心坐标，允许半格。build 改变施工者的工作。房屋与资源营地占2×2格，兵营和农田3×3格。
伐木场、采矿营地、服务指定资源的磨坊须用本轮 resource_id 或 site 绑定服务区，用作升级前置时也一样。wood-* 只用于采木或回查。伐木场须绑定本轮确认的连片树林，自选 point 也一样。采矿营地可绑定当前矿点及其所在矿区。site 可用本轮资源区、工作区编号或资源标签。resource_id 用本轮资源 ID 或标签。两项选一。工作区编号会随分工变化，继续建设前要核对实际区域。可同时给 point 自选落点，也可省略 point 让工具找空地。只知道历史位置时先回查或补视野。也可先建独立磨坊、日后再开田。此时用 point 和 unbound_purpose:"farm_area"，省略 site 和 resource_id，复核会显示周边有没有看得到的田位和已有交粮点。
""" + (f"磨坊、伐木场和采矿营地的占地边缘须与己方城镇中心至少相隔 {MIN_TOWN_CENTER_DROPOFF_GAP_TILES} 格。"
       "间距不足会直接拒绝，满足间距的提案才可确认选址取舍。农田可以贴着交粮点建。"
       "同一服务区已有实际交付，且拟建落点对逐个资源均无改善、也没有可受益的其他资源时，工具会拒绝重复建造。") + """
委托选址可用 search_radius 指定 6 到 17 格的搜索范围，或用 allow_farther_resource_site:true 取消近资源边缘的优先排序。仍可直接给 point 手选。搜索反馈包含范围、占地筛掉的候选数及近期未见地基的记录。
住房和兵营可以省略 point，用 site:"view" 在当前视野找空地，或用 site:[地图X,地图Y] 指定大致区域。工具先比较对已观察到的采食活动的影响，再比较施工距离与周边空间。要优先保留潜在田区，可设置 preserve_farm_space:true。也可自行指定 point。
{"action":"production","operation":"train","item":"villager","target":生产建筑编号,"reason":"依据"}。从 production_queues 选建筑和项目。train 可训练村民或本轮开放的兵种，research 的 item 是科技键（含时代）。经济科技的费用和可用性见 economic_research。默认训练一名。若该建筑有 train_queue_total，可在同一动作加 queue_total，填该类单位希望达到的待出生总数（己方合计）。例如已有 1 个待出生并希望排到 2 个，填 queue_total:2。回执表示受理，实际待出生数以后续观察为准。城镇中心的科技、出村、升时代共用队列。town_center_production 列出人口、费用和已受理待出生下界，null 表示采样不足。
有 villager_train_count 的城镇中心可以填 "count":2 等，表示新增几单村民。看 maximum_per_request，省略就新增一单。同一请求占批次一项，每单核对实际食物、人口和回执。停在哪一单以及后面哪些没发会一起反馈。
{"action":"camera","target":本轮实体ID,"reason":"依据"}。己方城镇中心 T 可从远处直接回看。也可用 point 选地图白十字，或从 camera_steps 选 direction。回查可用 {"action":"camera","site":"S1","reason":"回看浆果"}，site 也接受本轮实体 ID。W1 是当前伐木区，F1 是当前采食区。远处工作区会先接近一段，last_camera 记录原目的地。换过去后用新画面判断能做什么。
{"action":"auto_scout","target":己方开局斥候编号,"reason":"依据"}。target 可用数字 ID 或 E 标签。开局有斥候时优先开启一次游戏自带的自动侦察，之后经营基地。已开启时让它独立探路，无需重复发送。
{"action":"move","actors":[己方单位数字ID],"point":[地图X,地图Y],"reason":"依据"}。可选一名斥候，或 1 到 4 名同类村民、家畜或军事单位。point 选本轮画面内的地面。立刻改变忙碌村民的工作时填 reassign:true。视野回查仍用 camera。
{"action":"stop","actors":[村民数字ID],"reason":"依据"}。停止指定村民的当前指令和后续追加，用后续状态核对是否已停。
{"action":"move","actors":[家畜数字ID],"target":交粮点编号,"reason":"依据"}。赶家畜可从 food_continuity.owned_livestock 选已归己方的活家畜，从 livestock_dropoffs 选己方已完工城镇中心或磨坊。家畜和交粮点可以在画面外，工具会在交粮点边选落脚点。送达以随后观察的家畜位置为准。
{"action":"set_rally","building":生产建筑编号,"point":[地图X,地图Y],"reason":"依据"}。建筑从 production_rallies 选择。destination_fields 含 target 时，城镇中心可选本轮可采资源并省略 point。只有 point 时，新人只走到地面坐标，采集可在出生后用 gather 指派。game_readback 是游戏读回的设置，last_accepted_point 是上次受理的地面坐标。随后出产的单位是否到达，查看 new_units_at_rally。
生产摘要的 new_villager_assignment 表示当前集结点给新人的安排，实际到岗等后续观察。available_villager_jobs 列出当前可采目标示例、能接手的空田和能建田的交粮点。rally_recheck 表示资源缺口有变化，请结合待出生人数和可用岗位，看是否保留或更新集结点。
需要进一步核对交付点时可请求 {"action":"inspect_site","site":资源区编号}，或给 resource:"food" 查看该资源的区域。也可请求 {"action":"preview_build","building":"lumber_camp","site":林区编号}，按 build 的选址参数比较至多三个候选，查看占地、通路、交付距离和造价。选择后再用 build 提交，需要时补施工者。
{"action":"inspect_action","action_id":"12.1"} 回查历史提案、投递、游戏回执和已观察到的效果。也可用 sequence 查 XS 序号，或用 entity 查单位、建筑相关的近期六条记录，每次选一种编号。
{"action":"inspect_workers","actors":[村民数字ID]} 回查这些人的当前岗位、携带和交付状态、可确认的原岗位与其占用情况。
{"action":"inspect_ledger","resource":"food","window_game_s":30} 查所选资源近期已确认的入库、花费和未归因库存变化。window_game_s 可省略，实际覆盖时长见 observed_window_game_s，采样不够时可能更短。
{"action":"preview_batch","actions":[与 batch 相同的动作]} 按当前观察估算花费、余量和岗位变化，核对人选、队列、占地、镜头和依赖。workforce_change 给出提案生效后的岗位差额，null 表示原岗位未确认。carcasses_left_unattended 表示本步会调走某只尚有余量尸体的最后一批已知采集者，已计入本批前面各步。建造后的采集、追加任务和新人到岗由后续观察核对。requires_live_check 表示发令前还有条件需核对。选定后提交 batch。所有只读查询和查卡共用本轮一次查阅机会。
派工和建造按村民实际位置选目标。直线超过34格时，先评估是否值得转场，确认后可附 allow_long_travel:true 并写明用途。
production 的 operation:"cancel" 请单独提交。目前可从 production_queues 的 cancel 取消一个画面已确认的村民训练项，结果不明时先重新观察。
{"action":"observe","reason":"等待什么或重新核对什么"}
本轮有明确的跨轮后续安排时，把它写在顶层 "pending_items":[{"status":"active","purpose":"要解决的问题","next_step":"准备做的事","site":"可选的资源区编号"}]，尤其是切镜头后才能做的事。最多保留三条。新事项省略 id，同一目的用已有 id 更新。顶层 reason 可作为多条更新的共同理由，个别事项可以写自己的 reason。暂缓用 deferred，确认完成用 completed，放弃用 closed。省略某事项会保留它。可以一边执行其他动作一边更新待办。""" + REVIEW_CONDITION_GUIDE + """
需要等条件满足后自动派工时，在 active 待办里同时写 review_if 和 "gather_after":{"actors":[12,13],"target":"B50"}。例如等伐木场完工可用 "review_if":{"all":[{"event":"building_finished","target":"L40"}]}，后续 target 选树的编号。也可用资源耗尽、库存和上述其他条件。工具复核条件、人选和目标后发令。可用 deferred 暂停或 gather_after:null 撤销。目标失去视野时可按待办回查。实际采集和交付由后续观察确认。
若要跨轮补某类采集人手，可在待办附 "staffing_intent":{"expected_resource":"food","actors":[]}。资源可选 food、wood、gold、stone。尚未选人时 actors 留空，选定后填你决定的村民编号。staffing_intent_review 对照期望岗位与已观察的实际岗位。有 review_if 的事项会保留同轮人选和岗位相符的已受理派工，条件到期时显示当前岗位。可修改期望、人选或暂缓，更新时附 reason。临时岗位可沿用 temporary_work，期待的后续岗位仍保留。待办完成由你明确提交。staffing_intent 可设为 null 清除期望岗位。
临时改派可在 active 待办写 review_if，并用 "temporary_work":{"resource":"wood","review_resource":"food"} 声明临时岗位和待回查的资源。只有一条符合的本轮即时采集时，程序在受理后记录实际人选。有多条时用 action_step 指定。也可以填 actors 指定希望跟踪的人，或用 {"action_id":"已受理动作编号","review_resource":"food"} 关联旧派工。资源可选 food、wood、gold、stone，回查指定区域可填 site。temporary_work_review 给出实际岗位，采食待办到期时还给出空田、新田、木材与待出生人数下界。清除临时安排可将 temporary_work 设为 null。
采食待办里的 accepted_recovery_dispatches 来自采食中断后实际受理的改派。出现可接手的空田时，可结合这批人现在的岗位决定是否改派。要暂缓，用同一待办的 deferred 和新的 review_if 保存回查条件。
如果需要跨轮寻找资源，在相应待办写 search_for，例如 berries、food 或 gold。search_review 按这个目标提供当前视野可选数量和以前见过候选的镜头。用 site 指定已知地点，设 search_for:null 取消这项搜索。
W树、B浆果、F家畜、D猎物、G金矿、S石矿、V村民、T城镇中心、L伐木场、M磨坊、C采矿场、H住房、A兵营、P农田、E斥候。可对 D 使用 gather。hunt_with_retaliation_risk 中的活猎物会反击，普通采集命令会直接接近目标。资源只能使用当前列表里的编号。根据新画面和状态区分已发送、已施工、已完成。
stalled_ids 是连续约20游戏秒无目标、无携带、位置未明显改变的村民，即使游戏 idle 为 false 也值得核对，改派时用 reassign。村民的 current_job 记录当前资源目标、携带量和已能辨认的返回状态。农田的 uncertain 表示可能有人在交粮或返回。回执的 work_reassignment 并列记录改派前的工作和已复核的新目标，last_seen_source 是旧来源的上次观察。农田的实际占用以随后观察为准。研发期间仍可继续经营。
按用途选址。建交付点先选接下来要持续采的林区、食物区或矿区，再比较是否需要新建筑。城镇中心收四种资源，采矿营地收金和石。可以先回查成片资源。农田靠交粮点。其他建筑选址时，先看完整占地和周围间隙，给村民往返城镇中心、交付点和工作区留出通路。距离为直线格数。"""


DROPOFF_COMPARISON_GUIDE = (
    "\n交付点比较中的 current_delivery 关联实际工作区，distance_basis 区分已观察交付与最近交付点估算。"
    "delivery_history 记录交付次数、人选和首末时间。交付距离按已知占地估算到可用交付格的单程直线。"
    "选址预览的 delivery 显示服务区余量和预计少走的格数。负数表示更远，null 表示待确认。"
    "visible_sites 列出目前可选的资源区及新建筑的本局造价，can_recheck 指向可回看的其他区域。"
    "按 work_site 或 site 查对应区域。research_budget 是尚未支付的时代研发费用。"
)


OBSERVATION_GUIDE = (
    "\n观察字段。existing_work 是已有岗位及证据。available_target_count 只计本轮可用的新派工目标。"
    "切换视野后目标可为零，已有采集仍可继续。source_unconfirmed 和余量 null 表示尚待核对。"
    "position_only_resources 是只知道位置的资源，须看到本轮可用编号后再派工或绑定。"
    "农田 staffing_choices 按当前岗位列出可改派人选。food_workers_delta_if_assigned 是采食岗位接上后的预计人手变化。"
    "施工期间看 food_workers_delta_while_building。queued_followup 是建造者的追加请求，实际岗位和农田占用由新观察确认。"
    "库存倍数依据近期已确认的支出，缺少支出证据时省略。计划费用只计已明确的部分。携带量与已交付量分别核对。"
    "\nstaffing_balance 对照当前分工、库存覆盖、其他资源缺口及可用岗位。coverage 只覆盖所列费用，"
    "demand 为 not_observed 表示近期未见支出或已知需求。reassign_worker_ids 是当前可调的人，"
    "调动时填 reassign:true。选择维持、开岗或改派由你决定。"
    "\n近期行动简报中 receipt_status 是游戏回执，observed 是后续观察。not_sent 表示未发送，"
    "game_rejected 表示游戏收到后拒绝。结合新观察决定是否重试。采集旧编号失效后可用所附 camera_action 回查，"
    "再从新画面的 current_targets 选择编号。已回查且没有新视野时，scout_action 是可直接提交的补视野 move，"
    "scout_state 为 no_available_move 表示本轮没有可用的补视野动作。"
    "resource_options 和 farm_options 是当时复核得到的备选位置。"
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
    '{"event":"workers_delivered","actors":[你选的村民编号],"resource":"food"}、'
    '{"event":"unit_born","unit":"villager","target":可选的生产建筑编号}、'
    '{"event":"unit_arrived","actors":[己方单位数字ID],"point":[地图X,地图Y]}、'
    '{"event":"workers_stopped","actors":[村民数字ID]}、'
    '{"event":"work_started","actors":[村民数字ID],"target":本轮可采资源编号}。'
    '资源可选 food、wood、gold、stone，研发可选 feudal 或 castle。workers_delivered 等指定村民各交付一次。'
    'unit_born 也可指定受支持的兵种。填 target 时要求新单位的位置证据能归到该建筑。'
    '到位按所有指定单位进入目标约 2.5 格核对，停止按村民实际动作和目标核对。'
    '开采也可用 resource 替代 target，要求每名指定村民都有该资源的携带增长证据。'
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


def action_summary_for_prompt(actions, placements, farm_builds=(), *, current_wood_report=False):
    """Present recent outcomes alongside the current observation."""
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
        if (current_wood_report and action.get("building") == "lumber_camp" and action.get("reason_code") in
                ("service_area_required", "site_resources_unconfirmed", "woodline_unconfirmed")):
            action = {key: value for key, value in action.items() if key not in ("resource_options", *RESOURCE_RECOVERY_FIELDS)}
            action["feedback"] = "伐木场指令未发送。本轮可绑定林区与可用动作见 resource_report.wood。"
        result.append(action)
    return result
