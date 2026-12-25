# AoE2 Pilot

*An experimental autonomous AI player for Age of Empires II: Definitive Edition.*

一个自主游玩《帝国时代 II：决定版》的实验性 AI 玩家。模型根据真实游戏画面和当前局势决定如何探索、派工和建造。运行器可通过 XS 或 AoE2Control 下令，并读取游戏反馈。

`v0.3.0` 新增 **AoE2Control 实验支持**，已在原版「快速城堡时代」实机跑到关卡判胜。[AoE2Control 上游仓库](https://github.com/aoe2control/AoE2Control)

XS 支持 Windows 上的定制竞技场和阿拉伯半岛，已实机验证从黑暗时代自主升到城堡时代、建造资源建筑和就地交付。模型可以跨轮保留待办，每轮按顺序提交一组短批次动作，并根据采集区和实际交付反馈调整经济。完整对局仍待验证。

## 快速开始

实机运行需要 Windows、Python 3.11 或更高版本和本机安装的游戏。默认通过 DeepSeek API 的 `deepseek-flash` 处理游戏截图，使用 `DEEPSEEK_API_KEY`。也可配置支持图片输入和 JSON 输出的 OpenAI 兼容 API。

```powershell
python -m pip install -e .
aoe2-pilot --help
```

按[实机运行指南](docs/running-aoe2.md)从本机游戏生成定制地图，或通过本地模组运行原版「早期经济」。仓库附带项目自己的 XS 监听脚本。原版地图由本机游戏安装提供。

使用 AoE2Control 时，按[原版快速城堡时代运行步骤](docs/running-aoe2.md#运行原版快速城堡时代)连接游戏。两种后端共用模型动作格式、任务流程和日志。

## 离线开发

安装项目后，可以先跑[固定场景回归](docs/running-aoe2.md#固定场景回归)。命令会用四盘「早期经济」的 25 个场景检查观察、分工反馈和动作预检，自动对比内置基线。无需保留本地对局、配置密钥或启动游戏。

```powershell
aoe2-pilot regress
```

打开 `runs/regression/early-economy/report.html` 查看变化字段、轮次和原始日志行号。运行全部单元测试可用以下命令。

```powershell
python -m unittest discover -s tests
```

正常对局结束后，打开该局目录里的 `postgame/report.html` 即可查看分工、空闲、食物收支和模型费用。也可用本地日志[对比多盘并定位到具体轮次](docs/running-aoe2.md#赛后分析)，无需启动游戏或调用模型。

```powershell
aoe2-pilot analyze --map early-economy --latest 4 --output runs/postgame/early-economy-4
```

| 路径 | 职责 |
| --- | --- |
| [`src/aoe2_pilot/adapters/aoe2/xs/`](src/aoe2_pilot/adapters/aoe2/xs/) | 共用运行器、XS 通信和日志回放 |
| [`src/aoe2_pilot/adapters/aoe2/aoe2control/`](src/aoe2_pilot/adapters/aoe2/aoe2control/) | AoE2Control 命名管道、观测转换和镜头模块 |
| [`src/aoe2_pilot/adapters/aoe2/knowledge/`](src/aoe2_pilot/adapters/aoe2/knowledge/) | 按当前局势提供给模型的经济知识卡 |
| [`src/aoe2_pilot/adapters/windows/`](src/aoe2_pilot/adapters/windows/) | 窗口截图和受控输入 |
| [`src/aoe2_pilot/providers/`](src/aoe2_pilot/providers/) | DeepSeek 和 OpenAI 兼容模型 API |
| [`tests/`](tests/) | 离线回归 |

## 许可证

AoE2 Pilot 的项目代码和文档采用 [MIT 许可证](LICENSE)。
