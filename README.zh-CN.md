# <img src="https://raw.githubusercontent.com/MINDS-THU/OptPilot/main/website/static/img/optpilot-mark.png" alt="" width="36" height="36" align="absmiddle"> OptPilot

**优化复杂系统中的决策。**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](LICENSE)

[English](README.md) · 简体中文

[项目网站](https://minds-thu.github.io/OptPilot/zh-CN/) · [技术文档（英文）](https://minds-thu.github.io/OptPilot/reference/) · [下载桌面客户端](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo/) · [路线图](ROADMAP.md)

OptPilot 帮助团队和智能体定义并评测系统设计、运行调度和执行控制中的决策。项目可以明确方案能改什么、系统会提供哪些信息、结果如何测量。保存的评测会把结果关联到运行时使用的版本。

同一套定义可以用来描述智能体的工具流程、网络调度或物理系统仿真。具体环境和评测条件由项目提供。

## 运行智能体工具流程案例

示例比较工具流程、请求准入和重试策略。工具在合成用量数据上执行真实的 SQLite 查询，各方案处理同一组固定请求。试验无需模型账号或远程服务，每次运行使用新的输出目录。

```sh
git clone --branch v0.3.0 --depth 1 https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv run python catalog/agent_tool_workflow/run.py ./reporting-workflow-results
```

打开 `report.html` 查看结果。[技术指南（英文）](https://minds-thu.github.io/OptPilot/reference/agent-tool-workflow/)介绍如何核对请求记录以及评测用过的版本。

## 仿真场景

在 [Desktop 0.3.0](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo/) 的**首页 → 项目库**中，可以下载三个示例项目的中文版或英文版。也可以[从 GitHub 下载项目包](https://github.com/MINDS-THU/OptPilot/releases/tag/examples-v0.3.0)，再选择**首页 → 导入项目包**。

| 晶圆厂 | 自动化学实验室 | 三层机加装配厂 |
| :---: | :---: | :---: |
| [![晶圆厂的光刻设备](website/static/media/scenes/wafer-fab.webp)](website/static/media/scenes/wafer-fab.webp) | [![自动化学实验室的机器人和仪器](website/static/media/scenes/automated-lab.webp)](website/static/media/scenes/automated-lab.webp) | [![三层机加装配厂剖视图](website/static/media/scenes/asteria-factory.webp)](website/static/media/scenes/asteria-factory.webp) |

[浏览示例项目](https://minds-thu.github.io/OptPilot/zh-CN/docs/scenes/)

## 选择 Core 或 Desktop

| | Core | Desktop |
| --- | --- | --- |
| 适用场景 | 脚本、自定义评测程序、可复现的实验及集成 | 在本地工作区中管理项目文件、助手对话和评测结果 |
| 获取方式 | [PyPI · 0.3.0](https://pypi.org/project/optpilot/0.3.0/) 或本仓库源码 | [下载安装包](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo/) |
| 平台 | Python 3.10+。部分执行器有额外要求 | macOS Apple 芯片、Windows x64、Linux x64 |
| 源码与许可 | 源码按 [Apache-2.0](LICENSE) 公开 | 闭源，按专有许可免费使用。 |

本仓库的技术文档适用于 Core 0.3.0。参见[安装说明（英文）](docs/installation.md)。[版本化定义](docs/definition-contracts.md)和[本地评测](docs/local-evaluation.md)介绍 Desktop 对应的 Core 接口。

个人和机构均可免费安装和使用 Desktop 0.3.0，用于科研、教学或商业项目。机构可在内部部署原版客户端，须保留随附的许可和声明。除非另获授权或适用法律允许，否则不得修改、重新打包或再分发 OptPilot 自有的客户端软件。完整条款以随附的 [`LICENSE-DESKTOP.txt`](https://github.com/MINDS-THU/OptPilot/releases/download/v0.3.0/LICENSE-DESKTOP.txt) 为准。第三方组件和参考资料适用各自的条款。

## 技术参考与贡献

- [定义契约](docs/definition-contracts.md)介绍环境、任务、方案和评测之间的关系。
- [执行器能力](docs/capabilities.md)列出不同评测方式的运行环境和要求。
- [结果与证据](docs/evidence.md)介绍如何从已保存的得分找到对应的测量。
- [贡献指南](CONTRIBUTING.md)涵盖开发及验证步骤。另见[获取帮助](SUPPORT.md)、[安全问题报告](SECURITY.md)和[更新记录](CHANGELOG.md)。
