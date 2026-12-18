# OptPilot

**在相同条件下比较候选方案，并沿着每个分数找到产生它的具体试验。**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE)

[English](https://github.com/MINDS-THU/OptPilot/blob/main/README.md) · 简体中文

[项目网站](https://minds-thu.github.io/OptPilot/zh-CN/) · [技术文档（英文）](https://minds-thu.github.io/OptPilot/reference/) · [下载桌面客户端](https://github.com/MINDS-THU/OptPilot/releases/latest) · [路线图](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md)

OptPilot Core 是用于迭代优化的 Python 库和命令行工具。你可以定义候选方案、评测案例和指标，在运行前保存它们的确切版本，运行后检查测量值、失败记录和证据。它可以比较程序、策略或参数设置，也可以评测 AI 助手提出的方案。

## 仿真场景

预览 Desktop 0.3.0 计划内置的三个仿真场景。

| 晶圆厂 | 自动化学实验室 | 三层机加装配厂 |
| :---: | :---: | :---: |
| [![晶圆厂的光刻设备](website/static/media/scenes/wafer-fab.webp)](website/static/media/scenes/wafer-fab.webp) | [![自动化学实验室的机器人和仪器](website/static/media/scenes/automated-lab.webp)](website/static/media/scenes/automated-lab.webp) | [![Asteria 多层工厂剖视图](website/static/media/scenes/asteria-factory.webp)](website/static/media/scenes/asteria-factory.webp) |

[了解各场景与评测目标](website/i18n/zh-CN/docusaurus-plugin-content-docs/current/scenes/index.mdx) · [观看客户端演示](https://minds-thu.github.io/OptPilot/zh-CN/#walkthrough-title)

## 运行第一个实验

开发分支包含离线文档检索示例：两个排序算法、六篇文章、五个带标签的问题。需要 Python 3.10+、Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。不需要模型账号、API 密钥或 Docker；首次安装依赖需要联网。

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync
uv run optpilot demo ./my-first-experiment
```

`init` 和 `demo` 可在开发版源码中使用。如果从 PyPI 安装了 Core **0.2.0**，可以使用已安装的 CLI 和该发行版的示例文件完成同一组比较。[Core 0.2.0 中文上手指南](https://minds-thu.github.io/OptPilot/zh-CN/docs/start#core-020)

该命令创建可编辑的项目，审阅输入版本并执行 10 次试验。摘要结果为：

| 候选方案 | 有效评分试验 | 平均倒数排名 |
| --- | ---: | ---: |
| 词频排序 | 5 / 5 | 0.7667 |
| BM25 | 5 / 5 | 1.0000 |

修改项目中的排序程序后，再次运行同一命令即可保留一轮新的比较。版本和试验证据保存在 `my-first-experiment/.optpilot/experiments`。这五个问题用于演示评测流程，不能据此断言一般场景下的检索质量。[中文上手指南](https://minds-thu.github.io/OptPilot/zh-CN/docs/start)

## 选择 Core 或 Desktop

| | Core | Desktop |
| --- | --- | --- |
| 适用场景 | 脚本、自定义评测程序、可复现的实验及集成 | 在本地工作区中管理项目文件、助手对话和评测结果 |
| 获取方式 | [PyPI](https://pypi.org/project/optpilot/) 或本仓库源码 | [下载安装包](https://github.com/MINDS-THU/OptPilot/releases/latest) |
| 平台 | Python 3.10+；部分执行器有额外要求 | macOS Apple 芯片、Windows x64、Linux x64 |
| 源码与许可 | 源码按 [Apache-2.0](https://github.com/MINDS-THU/OptPilot/blob/main/LICENSE) 公开 | 源码仓库保持私有。二进制许可见下文。 |

在 Python 虚拟环境中运行 `python -m pip install "optpilot==0.2.0"` 可安装已发布的 Core。源码安装和执行器要求见[安装文档（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/installation.md)。

Desktop 0.2.0 自带托管 Python 环境。[下载指南](https://minds-thu.github.io/OptPilot/zh-CN/docs/demo)说明了校验方式和签名状态。中英文切换仍在开发中，0.2.0 安装包不包含此功能。

计划发布的 Desktop 0.3.0 系列中，随附 `LICENSE-DESKTOP.txt` 的 OptPilot 自有客户端二进制文件采用 [Apache 2.0 许可](https://www.apache.org/licenses/LICENSE-2.0)。你可以免费商用，并按许可条款修改和再分发。第三方组件和随附参考资料适用各自的条款。旧版本仍适用原有条款。

## 可以检查哪些内容

- **比较所用的输入：** 候选方案、案例、评测程序和环境的确切版本，以及指标和重复次数。
- **每次试验的结果：** 输入、指标、失败原因和证据。测得零分与缺失评分分别记录。
- **下一轮迭代：** 运行修改后的方案、恢复中断的运行，或让生成器在预算内提出方案。
- **执行过程：** 在本机或 SSH 工作节点运行可信 Python 评测程序，通过 Harbor 执行基于 Docker 的评测，记录人工测量，或按明确的版本对应关系导入外部结果。

OptPilot 保留实验产生的证据。案例是否有代表性、指标是否合理、运行隔离是否充分，仍需在实验设计中考虑。[实验模型（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/concepts.md) · [选择执行器（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/capabilities.md)

## 示例与贡献

- [文档检索（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/getting-started.md)：从一条排序结果解释评分。
- [工厂调度](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/asteria_factory/)：在相同随机种子下比较三种调度规则。
- [共享仪器（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/resource-tutorial.md)：使用模拟色度计协调多次试验。
- [诊断与报告（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/diagnostics-and-reports.md)：在开发分支中检查本地环境，并导出已记录的比较。
- [有记录的评测案例（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-study-document-search.md)：检查检索结果和[工厂调度比较](https://github.com/MINDS-THU/OptPilot/blob/main/docs/case-study-asteria.md)，包括确切版本、覆盖范围和结论限制。
- [可选 Optuna 集成（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/optuna.md)：调整合成库存模型的策略参数，并用独立留出案例评测选中的冻结版本。
- [贡献指南](https://github.com/MINDS-THU/OptPilot/blob/main/CONTRIBUTING.md)：开发环境、改动范围和验证方法。
- [适合首次贡献的具体任务（英文）](https://github.com/MINDS-THU/OptPilot/blob/main/docs/contributor-starter-tasks.md)：包含复现方法和验收标准。
- [获取帮助](https://github.com/MINDS-THU/OptPilot/blob/main/SUPPORT.md)、[安全问题报告](https://github.com/MINDS-THU/OptPilot/blob/main/SECURITY.md)、[社区行为准则](https://github.com/MINDS-THU/OptPilot/blob/main/CODE_OF_CONDUCT.md)及[更新记录](https://github.com/MINDS-THU/OptPilot/blob/main/CHANGELOG.md)。

欢迎提交问题复现、改进示例和翻译，也欢迎分享实际评测流程。[路线图](https://github.com/MINDS-THU/OptPilot/blob/main/ROADMAP.md)列出了当前优先事项，但不代表发布时间承诺。中文和英文问题报告均可。
