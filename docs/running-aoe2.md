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

更新项目后重新运行 `install`，再开新局加载新版 XS。新版报告提供本局建筑、村民和封建费用。回放旧日志时会用标准费用作为参考，并标记哪些费用来自游戏。

## 启动和查看结果

实机运行默认向 DeepSeek 发送游戏截图。若当前 PowerShell 还没有 `DEEPSEEK_API_KEY`，可以先执行这一行，输入时终端会遮盖密钥。

```powershell
$env:DEEPSEEK_API_KEY = [Net.NetworkCredential]::new('', (Read-Host 'DeepSeek API key' -AsSecureString)).Password
```

```powershell
aoe2-pilot --profile $profilePath run --map arena --civ-id 2 --feudal --output runs/arena-first --confirm-offline-single-player
```

在等待时间内开始新局，并保持窗口化游戏在前台。每局先执行 `prepare`，并使用新的输出目录。没有将命令加入 `PATH` 时，可以用 `python -m aoe2_pilot.adapters.aoe2.xs` 运行同一入口。

`run` 需要明确选择任务。以下默认值可用对应参数覆盖。`--seconds` 是连接对局后用于运行的现实秒数，`--post-feudal-game-seconds` 才是游戏内秒数。预算用尽时，报告区分运行时长用尽和决策轮数用尽。

| 模式 | `--seconds` | `--turns` | `--model-seconds` | `--listen-wait` |
| --- | ---: | ---: | ---: | ---: |
| `--feudal` | 780 | 150 | 24 | 120 |
| `--feudal --resume --post-feudal-game-seconds N` | 600 | 120 | 24 | 120 |
| `--build-dropoffs` | 600 | 100 | 24 | 120 |
| `--xs-smoke-test` | 360 | 38 | 18 | 30 |

`--xs-smoke-test` 用两名村民采木、再训练并派遣一名新村民来检查 XS 链路。开局自动侦察的按钮识别适用于目前标定的客户区尺寸 `1616×909`、`1621×909` 和 `1628×909`，并要求命令栏布局与模板匹配。动作日志会记录实际状态，包括布局不支持、按钮未确认、已发送待核对和已确认开启。

### 使用其他模型 API

指定 `--provider openai-compatible`，并将地址和模型名替换为服务实际提供的值。该服务须支持 Chat Completions 的图片输入和 JSON 对象输出。游戏截图会发给你配置的服务。

```powershell
$env:AOE2_PILOT_API_KEY = [Net.NetworkCredential]::new('', (Read-Host 'Model API key' -AsSecureString)).Password
aoe2-pilot --profile $profilePath run --map arena --feudal --output runs/arena-other-model --confirm-offline-single-player `
  --provider openai-compatible --api-base-url 'https://api.example.com/v1' --model 'your-vision-model'
```

使用无需鉴权的本机服务时，可把 API 地址设为 `http://127.0.0.1:端口/v1`，并让当前终端的 `AOE2_PILOT_API_KEY` 保持为空。

### 查看结果

`actions.jsonl` 记录模型决策、执行指令和游戏回执。`telemetry.jsonl` 记录游戏观察。`result.json` 给出停止原因和验收证据。日志与关键截图保存在 `--output` 指定的本地目录。

- 模型请求改派超过六人时，`dispatch` 分别记录请求、已发、未发的人选及游戏回执。已发只表示指令写入，游戏确认接受也仍需后续观察工作结果。未发人选由模型在新一轮决定是否继续安排。
- 封建报告用 `goal_status` 记录是否到达封建，用 `research_command_status` 记录本次命令的证据，用 `standard_checks` 核对标准费用、时长和采样。观测到的食物净扣减会受到同时入库的影响。
- 封建研发中，`research_economy` 给出四种资源当前在岗人数、最近最多 30 游戏秒内确认的入库量和实际观察窗口。
- 调配表的 `work_areas` 把各采集区的人数、最近一次确认的交付、交付点直线距离与最近一次转场放在一起。`site` 可供模型回查或委托选址。
- 封建后续跑写入 `post-feudal-result.json`。`run_status` 表示是否达到指定游戏时长并保持封建或以上，宽泛的经营目标保留 `goal_status: unverified`，经济变化汇总在同份报告中。
- `visible_resource_stats` 汇总当前画面内可见资源的数量和余量，`current_targets` 提供本轮可用编号，包括图上省略的标号。最近的派工拒绝作为历史反馈。侦察看到的旧资源点可用来回查，派工使用新画面的编号。
- 委托选址会记录搜索范围、筛掉的占地和近期落点反馈。模型可以扩大搜索、放宽贴近资源的偏好或自己选点。住房和兵营可用 `preserve_farm_space:true` 优先保留潜在田区。距离和田区等取舍记入 `site_advice`，疑似占地冲突需要确认。

```powershell
aoe2-pilot audit runs/arena-first --feudal
```

回放可以使用本地日志离线复算，无需启动游戏或配置模型。XS 通信的设计参考 [XSLiveCommands](https://github.com/prelusion/XSLiveCommands)。

### 策略参考资料

运行时知识卡收录可直接用于决策的游戏知识，参考资料链接集中放在这里。

- 村民训练与分工。[官方教学：城镇中心与持续生产](https://www.ageofempires.com/learn-to-play/match-goals-advanced-controls-xbox/) · [Capoch 开局攻略：村民分工与生产节奏](https://ageofnotes.com/wp-content/uploads/2017/11/Capochs_Build_Orders_Guide_-_English_-_June_2024.pdf)
