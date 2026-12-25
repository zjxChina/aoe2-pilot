# 运行 AoE2 离线单机

## 安装定制地图

在游戏所在的 Windows 上完成 [README](../README.md) 的安装步骤。将以下占位符换成本机路径。

```powershell
$profilePath = Join-Path $env:USERPROFILE 'Games/Age of Empires 2 DE/<SteamID>/profile'
$gamePath = 'C:/path/to/Steam/steamapps/common/AoE2DE'
$stockMap = Join-Path $gamePath 'resources/_common/drs/gamedata_x2/Arena.rms'
aoe2-pilot --profile $profilePath install --stock-map $stockMap
aoe2-pilot --profile $profilePath prepare
```

启用本地模组 `GVA XS Arena Fixture`。在离线单人小试锋芒中选定制地图 `GVA_XS_Arena`。以下示例使用玩家 1 蓝方法兰克、标准资源和黑暗时代。在阿拉伯半岛可用同样流程，安装时指定 `Arabia.rms`，游戏内选 `GVA_XS_Arabia`，运行参数改为 `--map arabia`。

更新项目后重新运行对应的安装命令，再开新局加载新版 XS。各模式都会提供训练回执推算的待出生数，以及现有采食工作和当前可派工食物。支持建造的模式还可用已有地基的编号派村民继续施工。新版报告提供本局建筑、村民和封建费用。回放旧日志时会用标准费用作为参考，并标记哪些费用来自游戏。

新版监听脚本使用《决定版》更新 `#185872` 起提供的集结点接口。`set_rally` 设置己方生产建筑的游戏原生集结点，后续观察分别记录游戏读回的设置和新单位实际接上的证据。

开局模式和任务模式共用 `move`、`stop` 和 `production`。单个村民的移动、建造与采集可在同一短批次用 `queue:true` 和 `depends_on` 追加。`unit_born` 可作为短等待或待办回查条件。当前可确认的取消操作是队列中的单个村民训练项。`preview_build` 基于已有画面给出占地候选，实际建造时重新核对。

两种模式都可按需用 `inspect_action` 查历史提案、投递、回执与实际证据，用 `inspect_workers` 查当前和原岗位，用 `inspect_ledger` 查所选资源的已确认收支及未归因变化。`preview_batch` 基于当前观察估算花费并检查人选、队列、占地和动作依赖。预检只读，实际提交时会重新检查。只读查询与查卡共用每轮一次的查阅机会。

## 运行原版早期经济

游戏版本 `#188329` 的「孙子兵法 → 早期经济」可通过本地模组加载同一个 XS 执行器。用上节定义的 `$profilePath` 和 `$gamePath` 安装模组。

```powershell
aoe2-pilot --profile $profilePath install-early-economy --game-root $gamePath
aoe2-pilot --profile $profilePath prepare --map early-economy
aoe2-pilot --profile $profilePath run --map early-economy --task-mode --output runs/early-economy-first --confirm-offline-single-player
```

在游戏内启用 `AoE2 Pilot Early Economy`，从「游戏教程 → 高级技术」打开原版「早期经济」。运行器和关卡可先后启动，在等待时间内关掉开局弹出的任务介绍，并保持游戏在前台。

在上述任务模式命令中加上 `--task-medal bronze`，可以将游戏内 13:00 前取得铜牌或更高奖牌设为目标。

任务模式在同一次模型回复中读取右上角的任务行与勾选状态，并提交动作。关卡定义将读到的项目关联到 XS 进度。任务栏暂时看不清时，保留最近的确认读数。动作匹配记录本次操作可能推进的项目。住房、交付点、侦察等准备动作沿用通用执行检查，行动顺序由模型决定。

「早期经济」是第一个已接入的关卡。要给其他关卡的屏幕任务补充 XS 进度，可以在场景配置中提供任务行的匹配格式和对应的游戏证据。采食中断期间，`food_recovery_options` 每轮汇总可委托的田位、当前采食目标、回查动作和可选村民。

结束时，运行器用本机 Windows OCR 读取简中或英文的获胜或失败横幅，识别后的画面存为 `task-result.jpg`。确认「继续」后会读取统计页，保存含用时的页眉 `task-statistics.png`。识别依赖本机 OCR 的语言支持。`scenario_result` 记录关卡判定，缺少可读的对应画面时保留 `unknown`。`player_age` 单独记录 XS 最后读到的时代和封建研发状态。`xs_objectives_observed` 记录已读任务的 XS 条件是否达标，`task_victory` 表示读取到了官方获胜横幅。若关卡判胜时仍在研发，封建仍记为尚未观测到。

`feudal_order_accepted_game_s` 取自游戏接受封建研发的回执，`settlement_game_s` 取自统计页的用时，两者均以游戏秒计。`medal_awarded` 记录结算画面可辨认的本局奖牌，读不到时 `medal_status` 为 `unknown`。

```powershell
aoe2-pilot audit runs/early-economy-first --task-mode
```

该模组让关卡内的 AI 加载 XS。命令、观察请求和回传都在账号的 `profile` 目录。回传使用该 AI 的 `PromiDE.xsdat`，`prepare` 会保留其中已有的其他来源数据并报错。测完可在游戏模组管理器中关闭此模组。

## 运行原版快速城堡时代

使用与本机游戏版本匹配的 [AoE2Control](https://github.com/aoe2control/AoE2Control/releases)。先启动游戏和 AoE2Control，确认工具就绪。独立实机探针验证的版本为 AoE2Control 1.1.5 和游戏 `101.103.57257.0`（`#188329`）。

```powershell
aoe2-pilot install-aoe2control
```

这会把项目的镜头模块安装到 AoE2Control 的用户模块目录。打开 CONTROL 的 **MODULES**，启用 **Enabled**、**Agent Bridge** 和 **Player 1 → Agent Bridge**，并把 `aoe2_pilot_view` 分配给 Player 1。**Multithreading**、**Modules See Everything** 和 **Auto Move Camera** 应关闭，以取得玩家 1 的镜头与玩家视野。指令框线可通过 **Command Visualization** 关闭。[AoE2Control 设置](https://aoe2control.github.io/interface-options/)

进入「游戏教程 → 高级技术 → 快速城堡时代」，关掉开场任务介绍，保持游戏在前台。配置模型密钥后启动运行器。

```powershell
aoe2-pilot run --backend aoe2control --map fast-castle --task-mode --output runs/fast-castle-first --confirm-offline-single-player
aoe2-pilot audit runs/fast-castle-first --task-mode
```

这个入口通过命名管道连接蓝方，使用当前任务栏和教学提示，逐轮选择动作，结算用时和奖牌按游戏画面核对。它直接使用当前打开的关卡。`--profile` 和 `prepare` 属于 XS 入口。普通离线对局也可选 AoE2Control 并使用 `--feudal`、`--castle` 或 `--first-army`。

快速城堡的报告用 `castle_order_accepted_game_s` 记录研发受理时间，用 `player_age.first_castle_game_s` 记录首次实际观测到城堡时代的时间，用 `settlement_game_s` 记录官方统计页的用时。确认「继续」后会保存统计页页眉供离线复核。`medal_awarded` 取自本局结算画面，读不到时 `medal_status` 为 `unknown`。指定了 `--task-medal` 时，`medal_target_status` 单独报告奖牌目标，离线审计沿用原局设置。

当前接入派工、续建、建造、移动、停止、自动探路、生产、研发、镜头和生产建筑的地面集结点。地面集结点用 `set_rally` 的 `point` 设置，分别记录命令受理和新单位到达。采集可以在单位出生后另行指派。Shift 追加可用于采集和移动。追加建造、按资源对象设置集结点、直接读回集结点、跨运行恢复和精确交付点归因现阶段使用 XS。如果窗口标题匹配到多个窗口，可以用 `--window-handle` 指定游戏窗口。[Agent Bridge 接口文档](https://aoe2control.github.io/agent-bridge/)

AoE2Control 的 `production` 训练可设置 `queue_total`，表示该类单位在己方队列中希望达到的待出生总数。例如有 1 名待出生村民，填 `queue_total: 2` 请求补到 2 名。用 `production_queues` 和后续实读核对队列。镜头或 Bridge 的观测暂时中断时，运行器在本局时间预算内重试读取，并在 `runner-diagnostics.log` 记录通道和错误。迷雾中只能读取位置的静态资源可用于回查，余量和当前可派工目标由新视野确认。

## 启动和查看结果

实机运行默认向 DeepSeek 发送游戏截图。若当前 PowerShell 还没有 `DEEPSEEK_API_KEY`，可以先执行这一行，输入时终端会遮盖密钥。

```powershell
$env:DEEPSEEK_API_KEY = [Net.NetworkCredential]::new('', (Read-Host 'DeepSeek API key' -AsSecureString)).Password
```

```powershell
aoe2-pilot --profile $profilePath run --map arena --civ-id 2 --feudal --output runs/arena-first --confirm-offline-single-player
```

测试升城堡时，使用已更新的定制地图，将任务选为 `--castle`。可从封建时代开局单独验证升城堡，也可从黑暗时代开局。模型自行决定经济和建设，游戏负责判定研发条件。

```powershell
aoe2-pilot --profile $profilePath run --map arabia --civ-id 2 --castle --output runs/arabia-castle --confirm-offline-single-player
```

首支部队模式用 `--first-army`。使用带新版 XS 的定制地图，并准备新局。第一阶段尽快升到城堡时代，报告记录到达时代的游戏时间。第二阶段由大肥鱼选择兵种、生产建筑和集结地。确认至少三名在到达城堡后下令训练的军事单位已出生，并在同一地点集结，即完成验收。兵营、射箭场和马厩仍可按本局开放状态提前准备，训练选项和费用以游戏反馈为准。

```powershell
aoe2-pilot --profile $profilePath run --map arena --civ-id 6 --first-army --output runs/china-first-army --confirm-offline-single-player
aoe2-pilot audit runs/china-first-army --first-army
```

新版地图的开局模式会列出已归己方的活家畜。大肥鱼可以让一至四只羊走到当前画面选定的空地，例如城镇中心或磨坊旁，仍按游戏正常途径取得家畜所有权。移动回执记录下令，后续位置记录哪些单位到达。

在等待时间内开始新局，并保持窗口化游戏在前台。每局先执行 `prepare`，并使用新的输出目录。没有将命令加入 `PATH` 时，可以用 `python -m aoe2_pilot.adapters.aoe2.xs` 运行同一入口。

`run` 需要明确选择任务。以下默认值可用对应参数覆盖。`--seconds` 是连接对局后用于运行的现实秒数，`--post-feudal-game-seconds` 才是游戏内秒数。预算用尽时，报告区分运行时长用尽和决策轮数用尽。

| 模式 | `--seconds` | `--turns` | `--model-seconds` | `--listen-wait` |
| --- | ---: | ---: | ---: | ---: |
| `--feudal` 或「早期经济」任务 | 780 | 150 | 24 | 120 |
| `--castle` 或「快速城堡时代」任务 | 1320 | 220 | 24 | 120 |
| `--first-army` | 1620 | 270 | 24 | 120 |
| `--feudal --resume --post-feudal-game-seconds N` | 600 | 120 | 24 | 120 |
| `--build-dropoffs` | 600 | 100 | 24 | 120 |
| `--xs-smoke-test` | 360 | 38 | 18 | 30 |

`--xs-smoke-test` 用两名村民采木、再训练并派遣一名新村民来检查 XS 链路。开局自动侦察的按钮识别支持客户区尺寸 `1609×906`、`1616×909`、`1621×909`、`1628×909` 和 `1920×1080`，并要求命令栏布局与模板匹配。动作日志会记录原始客户区像素尺寸和实际状态，包括布局不支持、按钮未确认、已发送待核对和已确认开启。

### 使用其他模型 API

指定 `--provider openai-compatible`，并将地址和模型名替换为服务实际提供的值。该服务须支持 Chat Completions 的图片输入和 JSON 对象输出。游戏截图会发给你配置的服务。

```powershell
$env:AOE2_PILOT_API_KEY = [Net.NetworkCredential]::new('', (Read-Host 'Model API key' -AsSecureString)).Password
aoe2-pilot --profile $profilePath run --map arena --feudal --output runs/arena-other-model --confirm-offline-single-player `
  --provider openai-compatible --api-base-url 'https://api.example.com/v1' --model 'your-vision-model'
```

使用无需鉴权的本机服务时，可把 API 地址设为 `http://127.0.0.1:端口/v1`，并让当前终端的 `AOE2_PILOT_API_KEY` 保持为空。

自主开局把本局目标、动作格式和通用经济知识放在固定的系统消息里。当前状态、待办、按需知识和截图随轮次发送。DeepSeek 根据相同的请求前缀自动复用缓存。[DeepSeek 前缀缓存](https://api-docs.deepseek.com/guides/kv_cache/)

`actions.jsonl` 的 `model_usage` 记录每次模型请求的固定前缀摘要、图片张数和接口返回的 token 计数。结果 JSON 的 `model_usage` 汇总了本局已记录请求。命中率以返回完整缓存计数的响应为准，使用命中输入 token 除以命中和未命中输入 token 之和。

联调可给原来的 `run` 命令加 `--max-model-requests 30`。这个上限按本次运行尝试的请求计数，包含查阅知识后的追加请求和超时请求。`--resume` 实行本次指定的上限，`model_usage` 仍汇总目录中累积的请求。

用量记录包含请求的 UTC 时间和费用估算。DeepSeek Flash 采用北京时间的人民币峰谷价，工作日高峰按普通工作日估算。GPT-6 Luna 采用标准美元价格。报告分别汇总不同币种和缺少费用估算的次数，实际扣费以服务商账单为准。[DeepSeek 定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [GPT-6 Luna 定价](https://developers.openai.com/api/docs/models/gpt-6-luna)

模型选择 `observe` 时，可在 `wait_for` 列表混用游戏事件和库存比较，条件格式与待办的 `review_if` 一致。事件包括已确认入库、指定地基完工、时代研发状态变化、单位出生或到位、村民停止、开始采集或交付。开始采集以指定目标上观察到的携带量增长为准。库存比较使用最新读数，例如 `{"metric":"food_stock","op":"gte","value":50}`。任一条件满足就刷新画面，最多等 10 秒且受整局时间预算限制。`observe_wait` 记录匹配的条件和证据，或等候到期。

### 查看结果

`actions.jsonl` 记录模型决策、执行指令和游戏回执。`telemetry.jsonl` 记录游戏观察。`result.json` 给出停止原因和验收证据。日志与关键截图保存在 `--output` 指定的本地目录。

`runner-diagnostics.log` 逐条写入抓屏开始（`capture_started`）、抓屏完成（`capture_completed`）和模型图片编码完成（`encoding_completed`）。记录带有 UTC 时间、进程号以及适用的轮次、游戏时间和观察编号。运行器遇到可由 `faulthandler` 捕获的致命错误时，线程堆栈也写入这份日志。`--resume` 会接着追加。

- 模型请求改派超过六人时，`dispatch` 分别记录请求、已发、未发的人选及游戏回执。已发只表示指令写入，游戏确认接受也仍需后续观察工作结果。未发人选由模型在新一轮决定是否继续安排。
- 封建报告用 `goal_status` 记录是否到达封建，用 `research_command_status` 记录本次命令的证据，用 `standard_checks` 核对标准费用、时长和采样。观测到的食物净扣减会受到同时入库的影响。
- 城堡报告沿用 `goal_status` 和 `research_command_status`。验收需要匹配本次 XS 研发回执，随后从游戏观测到城堡时代及研发完成。报告中的末次封建和首次城堡采样给出升级时间范围。
- 更新 XS 模组后，`economic_research` 提供城镇中心、磨坊、伐木场和采矿营地的常规经济科技。当前可研究的项目列出已完工建筑和本局费用，进行中的项目列出队列状态。模型可自行选择发出 `research`，科技的时代要求、前置和文明差异以游戏报告为准。城镇中心共用出村和研发队列，各资源建筑使用自己的队列。
- 训练从 `town_center_production.centers` 选择本轮可用的城镇中心。生产摘要与执行检查共用食物、实时费用、人口和余量。`action_feedback` 记录模型原始目标、实际目标、检查阶段、发送状态、回执和当时的事实。已接受训练后，生产摘要还记录待核对出生的订单下界及随后观察到的己方出生数量。
- 实验性 `cancel_villager` 仅在 `1616×909` 客户区、单座城镇中心、记录显示一笔待出生订单且队首识别为村民时提供。运行器用游戏原生的 Ctrl 加左键取消一项，并在新帧核对队列、退款和出生记录。证据不足时保留未确认状态。
- 派工、建造、封建研发和换镜头也写入 `action_feedback`。`review` 表示落点等待确认，`receipt` 表示 XS 回执阶段，`sent` 加 `unknown` 表示已发送但尚无可核对的回执。后续采样的 `observed_effect` 按原命令序号补上村民目标、施工、研发或镜头证据。
- 封建研发中，`research_economy` 给出四种资源当前在岗人数、最近最多 30 游戏秒内确认的入库量和实际观察窗口。
- 调配表的 `work_areas` 把各采集区的人数、最近一次确认的交付、交付点直线距离与最近一次转场放在一起。`site` 可供模型回查或委托选址。
- `staffing` 汇总闲置和持续停工的村民、待核对出生的订单、可选采集目标和空田，以及最近的食物收支。模型据此安排工作和训练。
- 普通对局和关卡共用一份自定分工。模型可在最终回复顶层用 `staffing_targets` 同时填写 `food`、`wood`、`gold`、`stone` 的非负整数人数。省略保留，整组替换，`null` 清除。计划不占待办名额，也不自动派工或改变关卡目标。下一轮的 `resource_allocation.comparison.staffing_plan` 列出目标、当前岗位和差额。正数表示少于目标，负数表示多于目标。返仓计入当前岗位，来源待核对者计入并标明数量，已知目标耗尽者单列。
- 人数未达自定目标时，对应资源的 `jobs` 列出本轮可采目标，缺视野时可提供回查动作。食物还会列出可接空田、按原岗位分组的人选和开田预算。`affordable_by_wood` 只按现有木材和每块田木耗计算。占地、施工人选和本批其他支出仍由动作校验核对。
- 批量接手已有空田可提交 `{"action":"assign_farms","actors":[12,18],"farms":["P30","P31"],"reassign":true}`。示例中 12 接 P30，18 接 P31。村民和田块由模型逐对选定，名单等长且各自唯一。每对共用现有批次的一个执行名额，可通过 `preview_batch` 预检。单项被拒不妨碍其他独立配对，超额、未发送及结果未知均在 `farm_assignment_results` 单列。
- 即时派工被拒时，`staffing_check` 对照决策时的岗位、所选村民和模型自定的分工目标。能核实原岗位时，`new_workers_if_each_assigned` 估算这些人各自接上工作后能新增多少人。下一轮用新观察刷新 `options`，保留原拒绝原因，由模型决定是否改派。
- `resource_allocation.comparison.staffing_change` 对比相邻观察的岗位人数，`joined_ids` 和 `left_ids` 分别列出进入和离开该岗位的村民。即时派工被受理后，`farm_orders` 另按村民核对农田目标。农夫换田或从其他食物转入农田都不算增加采食人手。目标已观察到仍需另看采集和交粮证据。
- `staffing_balance` 将四种资源的当前分工、库存覆盖、缺口和岗位选项放在一起。已有采集者随当前观察列入复核，近期派工提醒仍按回执记录。回查动作指向需要重新观察的位置，农田选项来自当前视野中已找到的田位。模型自行决定是否调整人手。
- 斥候独立探路。镜头按基地、固定资源区或方向移动。派工或派建造者的直线距离超过 34 格时，须明确附 `allow_long_travel:true` 才会下令。工作区把已到资源附近的人和仍在外面的人分开计数。
- 封建后续跑写入 `post-feudal-result.json`。`run_status` 表示是否达到指定游戏时长并保持封建或以上，宽泛的经营目标保留 `goal_status: unverified`，经济变化汇总在同份报告中。
- `visible_resource_stats` 汇总当前画面内可见资源的数量和余量，`current_targets` 提供本轮可用编号，包括图上省略的标号。最近的派工拒绝作为历史反馈。侦察看到的旧资源点可用来回查，派工使用新画面的编号。
- `wood-*` 标记尚未确认成片的木材点，`forest-*` 标记已观察到连片的林区。伐木场须绑定当前能确认的连片树林，`build_anchor` 给出本轮可用的建造锚点。
- 委托选址会记录搜索范围、筛掉的占地和近期落点反馈。建造共用同一套选址复核，提供本局造价、估计占地、按建筑用途计算的交付或布局证据，以及可回查的替代资源区。已知区域的历史数量带观察时间。一般取舍记入 `site_advice`。出现待复核落点时，模型可以换点、回查或暂缓。如选择继续同一提案，须显式附 `accept_site_tradeoff:true`，仍须通过游戏动作校验。
- 资源区的交付证据变化时，`site_review_invalidated` 记录更新后的距离比较。对已服务同片资源的相邻营地，再建时按当前收益复核。农田找不到空地时，`farm_options` 给出已核对的更大范围、其他交粮点或回查动作。
- 封建及其续跑中，模型可先从短目录查阅一至两张策略卡，再决定游戏动作。一次查阅可增加一次模型请求。模型决策格式出错时，时间和请求预算允许则可纠正一次，日志记为 `model_format_retry`。本轮请求共用同一份模型时间预算。卡片正文随当前计划复用，新的游戏观察仍逐轮更新。`knowledge_lookup` 记录查询、命中和首次请求耗时，`knowledge_plan_closed` 记录计划结束。
- 已有村民在较远处工作、散木旁有可回查林区，或某处交付建筑待复核时，`dropoff_resources` 记录触发提前发卡的资源。`dropoff_comparisons` 给出当前人手、资源规模、历史候选和可直接调用的镜头动作。交付建筑复核先比较服务区、余量和人手，再给同片资源的距离差。
- 封建运行器用 `action_summary` 合并最近的动作、回执、观察和模型理由，原始记录留在日志。已回查且没有当前目标的浆果点保留时间和位置，新侦察证据出现后可重新提示回查。造田区域在视野外时，反馈附上可用的镜头动作。
- 自主开局每轮处理至多前三条批次动作。运行器按返回顺序逐条复核、发令和等回执。超出预算的动作逐条反馈为未发送，由模型根据新观察决定是否重提。每条从提案起使用独立的 `action_id`，并用 XS `sequence` 核对实际发令的回执。回执不确定时停止本批并结束此次运行，本轮余项记为未尝试。换镜头只能放在本轮执行的最后，之后使用新画面继续决策。
- 不同村民分别补房和造田时，两项各自检查。前项明确未发送或被拒时，后项即使误填了 `depends_on` 也会继续检查，反馈会保留原请求和解除的依赖。
- 更新 XS 模组后，如果已选好某名村民盖完房屋后的采集目标，可以在同一批先发 `build`，再给同一人发 `gather`，填写 `queue: true` 和 `depends_on: [1]`。目标使用本轮可采编号。资源建筑完工后的自动采集符合当前安排时，可以让村民自然接续。执行器核对实际施工并用游戏原生 Shift 队列追加。`queued_gather_requests` 显示仍在施工的村民的追加请求，新观察确认接手后才出现采集证据。
- 已在采集的村民也可以直接追加采集。`gather` 填 `queue: true`，省略 `depends_on` 和 `reassign`，选本轮可采目标和仍在原岗位的村民，动作加到游戏队尾。可单独提交或放入批次，每条最多六人，空田仍只接一人。多人追加需要新版 XS 模组。`recent_worker_queue_requests` 记录原采集目标和追加请求，实际到岗以后续观察为准。
- 要等条件满足后自动派工，可在 `active` 待办里填写 `review_if` 和 `"gather_after":{"actors":[12,13],"target":"P50"}`。要等一片浆果采完，可用 `{"all":[{"event":"resources_depleted","targets":["B40","B41"]}]}`。资源耗尽条件也接受 `site`，按选定区域当时已知的成员核对。树木、家畜、猎物、金矿和石矿同样支持。`review_if` 也可使用建筑完工、库存等已有条件。开始发令前会复核最新状态，暂缓可用 `deferred`，撤销可填 `gather_after: null`。XS 需要新版模组以读取指定对象的耗尽或移除证据。AoE2Control 以实读余量为零为准，余量未知时继续等待。
- 模型可用 `pending_items` 保留最多三条跨轮事项，写明目的、下一步或回查条件，以及可选的资源区编号。现有事项按编号增量更新，修改、暂缓、完成或结束时附理由。更新结果反馈给模型，事项随同一局续跑恢复。
- 普通对局由模型在待办的 `objectives` 内写阶段任务，可分别指定建筑完工总数、在场村民总数和库存目标。例如 `{"buildings":{"mill":1,"barracks":1},"villagers":8,"stockpile":{"food":500}}`。关卡从屏幕取得任务，两种来源共用进度、生产队列和相关动作反馈。普通对局的库存目标按当前余额核对。
- 同一地点与目的的重复待办会返回已有编号。城堡研发条件汇总游戏上报的状态、当前费用和建筑完成情况。
- 常规封建前置写在可查阅的 `feudal-prerequisites` 知识卡。游戏回报封建尚未就绪时会附上该卡。运行时汇报建筑进度、研发状态和本局费用，升级下令仍使用游戏回报的研发状态。

```powershell
aoe2-pilot audit runs/arena-first --feudal
```

回放可以使用本地日志离线复算，无需启动游戏或配置模型。XS 通信的设计参考 [XSLiveCommands](https://github.com/prelusion/XSLiveCommands)。

### 赛后分析

运行器在保存正常对局的 `result.json` 后，自动生成该局的 `postgame/report.html`。报告生成失败时，控制台的 `postgame_error` 会给出原因，原始日志、判胜和退出码不受影响。

下面的两种用法分别读取最近四盘早期经济，或手动指定一个或多个日志目录。只读本地文件，无需游戏、模型或密钥。

```powershell
aoe2-pilot analyze --map early-economy --latest 4 --output runs/postgame/early-economy-4
aoe2-pilot analyze runs/arena-first runs/arena-second --output runs/postgame/arena
```

`--latest` 在 `--runs-root`（默认 `runs`）的子目录里查找含 `result.json`、`actions.jsonl` 和 `telemetry.jsonl` 的对局，按首个有时间戳的模型请求排序，缺少时间时用动作日志修改时间。可选 `--map` 按记录中的场景筛选。直接指定目录时可以缺少 `result.json`，结算信息会留空。

- **report.html** 可离线打开。先看整局人力占比，再选相同的游戏分钟比较库存和岗位。点轮号可查看村民编号、当轮可用空田、动作反馈、重试和两个原始日志的行号。
- **summary.json** 保存每局汇总、整分钟快照和重点轮次。**turns.jsonl** 每行是一局中的一个轮次，按 `run` 和 `turn` 查找。首轮前的采样单列为 `turn: null`。
- 村民岗位按共享的观察逻辑识别，包括交付途中。空闲仅按游戏空闲标志累计。两名村民同时空闲 5 秒合计 10 人秒。超过 2 个游戏秒的采样间隔不计入人秒，跨缺口的空闲分段计算。整分钟没有采样时不插值。
- 食物用整盘账本复算，按实际入库、扣费的观测时刻归入相邻两轮之间，避免重复累加滚动窗口。未核实的订单和未归因净变动单列。岗位、库存和空田显示轮初状态，动作按原始轮次记录。
- 模型费用汇总所有 `model_usage`，包含格式重试和续跑。估算按日志中的币种分别相加，缺失的成本不推算。奖牌只读官方记录，和点升级、结算用时分别显示。

### 固定场景回归

改动后在项目根目录执行一次即可。评测使用包内固定的游戏状态，在本地重建观察、任务进度和分工反馈，调用正式的 `batch_preview` 逐条预检。全程无需游戏、模型或 API 密钥。

```powershell
aoe2-pilot regress
```

默认和包内的已核对基线比较，输出到 `runs/regression/early-economy/`。正常运行不会更新基线。新对局不会顶替已有样本。

| 官方用时 | 代表场景 |
| --- | --- |
| 15:48 | 羊耗尽、浆果回查、木材预算、接空田与换田、拒绝反馈、同批冲突 |
| 11:07 | 并行出村与派工、住房地基、换镜头、转采浆果、升级留粮 |
| 12:07 | 果丛磨坊和 Shift 追加、短队列、补房和开田、扣粮待核对 |
| 10:59 | 接续施工、羊和浆果同时采集、天然食物仍在产出时开田、临近升本时交粮 |

[场景清单](../src/aoe2_pilot/adapters/aoe2/xs/analysis/fixtures/early-economy.json)固定了 25 个场景，涉及 45 个不同的原局轮次。同一轮可测试不同提案。第 62 轮的 `farm-rejection` 使用先前保存的离线答复，`new-farmers` 和 `move-farmers` 使用构造的配对动作，其余采用原局动作参数。场景中的分工目标只供测试使用。

- `report.html` 将有差异的场景排在前面。展开后可查游戏时间、原局目录、`actions.jsonl` 观察行和 `telemetry.jsonl` 采样行。原局动作及回执行号列在本轮数据里。
- `diff.json` 列出变化字段、基线值、本次值和回放异常。命令退出码 0 表示所选场景都与基线一致，1 表示出现差异或回放异常，2 表示参数、基线或文件有误。
- `results.json` 保存当前代码的结构化结果。只跑个别场景时可以多次指定 `--case`。如需直接比较某次修改前后的两个工作区状态，先保留修改前的输出，再指定它作为参考。

```powershell
aoe2-pilot regress --case farm-rejection --case new-farmers --output runs/regression/farms

# 修改前
aoe2-pilot regress --output runs/regression/before
# 修改后
aoe2-pilot regress --baseline runs/regression/before/results.json --output runs/regression/after
```

评测按轮截断遥测和命令，沿用原客户区尺寸，使用空白图进行坐标投影。连续轮次保留分工状态和场景指定的拒绝反馈。下一轮的游戏世界仍取自原局。预检与原局实机回执可能因发令前的库存、人口或视野变化而不同。预期中的拒绝可通过回归，行为变化需要逐条判断。这套检查不验证模型会如何选择、截图识别或实际通关时间。

维护时可用 [导出脚本](../tools/freeze_early_economy.py) 从清单中的四份原始记录重新提取游戏数据。导出只写新文件，排除截图、密钥、自由文本和模型原文。参考结果必须匹配同一组输入且覆盖所有选中轮次，更新基线前请人工核对差异。

### 策略参考资料

运行时知识卡收录可直接用于决策的游戏知识，参考资料链接集中放在这里。

- 村民训练与分工。[官方教学：城镇中心与持续生产](https://www.ageofempires.com/learn-to-play/match-goals-advanced-controls-xbox/) · [Capoch 开局攻略：村民分工与生产节奏](https://ageofnotes.com/wp-content/uploads/2017/11/Capochs_Build_Orders_Guide_-_English_-_June_2024.pdf)
