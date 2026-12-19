# OptPilot

**在相同条件下比较方案，并查看每项结果对应的试验记录。**

[![Core CI](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml/badge.svg)](https://github.com/MINDS-THU/OptPilot/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/optpilot)](https://pypi.org/project/optpilot/)
[![Core license: Apache-2.0](https://img.shields.io/badge/Core_license-Apache--2.0-blue.svg)](LICENSE)

[English](README.md) · 简体中文

[项目网站](https://minds-thu.github.io/OptPilot/zh-CN/) · [技术文档（英文）](https://minds-thu.github.io/OptPilot/reference/) · [下载桌面客户端](https://github.com/MINDS-THU/OptPilot/releases/latest) · [路线图](ROADMAP.md)

OptPilot Core 是用于比较程序、策略和参数设置的 Python 库与命令行工具。每次试验都记录候选方案、案例和评测程序的确切版本，以及测量值、失败原因和证据。Desktop 客户端提供独立的工作区，用于管理项目文件、助手对话和评测结果。

## 运行一次工厂调度比较

在三层机加装配厂模型中，空闲车辆可以先接最近的任务，也可以多跑一段路，先处理更紧急的任务。这个命令行示例在常规需求下比较三种调度规则，每种规则使用相同的五个随机种子。记录中的 15 次试验全部完成。

| 调度规则 | 每小时出货批次：平均值（范围） | 平均准时出货率 |
| --- | ---: | ---: |
| 紧急优先 | 16.6（11–21） | 81.32% |
| 行程优先 | 19.2（5–33） | 92.83% |
| 综合调度 | 9.6（2–21） | 90.84% |

行程优先的平均出货量最高，试验间的差异也最大。这五组种子可以说明这次比较中的取舍，还不足以判断哪条规则在其他场景下更好。

需要 Python 3.11+、Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。试验在本机运行，不需要模型账号或 Docker。

```sh
git clone https://github.com/MINDS-THU/OptPilot.git
cd OptPilot
uv sync --locked --project catalog/asteria_factory
uv run --locked --project catalog/asteria_factory optpilot experiment run \
  --project catalog/asteria_factory --study compare-normal \
  --store ./asteria-case-records --run-id asteria-normal-case
```

[案例说明（英文）](docs/case-study-asteria.md)介绍如何查看运行结果、导出报告。[逐次试验数据](docs/case-studies/asteria.json)包含随机种子、测量值和候选方案的确切版本。要另跑一轮独立试验，请使用新的存储目录和运行编号。

## 仿真场景

预览 Desktop 0.3.0 计划内置的三个仿真场景。

| 晶圆厂 | 自动化学实验室 | 三层机加装配厂 |
| :---: | :---: | :---: |
| [![晶圆厂的光刻设备](website/static/media/scenes/wafer-fab.webp)](website/static/media/scenes/wafer-fab.webp) | [![自动化学实验室的机器人和仪器](website/static/media/scenes/automated-lab.webp)](website/static/media/scenes/automated-lab.webp) | [![三层机加装配厂剖视图](website/static/media/scenes/asteria-factory.webp)](website/static/media/scenes/asteria-factory.webp) |

[了解各场景与评测目标](website/i18n/zh-CN/docusaurus-plugin-content-docs/current/scenes/index.mdx) · [查看一条已保存的客户端评测](https://minds-thu.github.io/OptPilot/zh-CN/#measurement-title)

## 选择 Core 或 Desktop

| | Core | Desktop |
| --- | --- | --- |
| 适用场景 | 脚本、自定义评测程序、可复现的实验及集成 | 在本地工作区中管理项目文件、助手对话和评测结果 |
| 获取方式 | [PyPI](https://pypi.org/project/optpilot/) 或本仓库源码 | [下载安装包](https://github.com/MINDS-THU/OptPilot/releases/latest) |
| 平台 | Python 3.10+；部分执行器有额外要求 | macOS Apple 芯片、Windows x64、Linux x64 |
| 源码与许可 | 源码按 [Apache-2.0](LICENSE) 公开 | 源码仓库保持私有。二进制许可见下文。 |

本仓库的技术文档面向 Core 0.3.0 开发版。参见[安装说明（英文）](docs/installation.md)。上面的工厂调度示例使用项目清单。[版本化定义](docs/definition-contracts.md)和[本地评测](docs/local-evaluation.md)介绍 Desktop 对应的 Core 接口。

随附 `LICENSE-DESKTOP.txt` 的 Desktop 0.3.0 客户端中，OptPilot 自有代码的二进制文件使用 [Apache 2.0 许可](https://www.apache.org/licenses/LICENSE-2.0)。第三方组件和参考资料适用各自的条款。

## 可以检查哪些内容

- **比较所用的输入：** 候选方案、案例、评测程序和环境的确切版本，以及指标和重复次数。
- **每次试验的结果：** 输入、指标、失败原因和证据。测得零分与缺失评分分别记录。
- **下一轮迭代：** 运行修改后的方案、恢复中断的运行，或让生成器在预算内提出方案。
- **执行过程：** 在本机或 SSH 工作节点运行可信 Python 评测程序，通过 Harbor 执行基于 Docker 的评测，记录人工测量，或按明确的版本对应关系导入外部结果。

OptPilot 保留实验产生的证据。案例是否有代表性、指标是否合理、运行隔离是否充分，仍需在实验设计中考虑。[实验模型（英文）](docs/concepts.md) · [选择执行器（英文）](docs/capabilities.md)

## 示例与贡献

- [工厂模型源码](catalog/asteria_factory/)：查看调度规则、仿真模型和评测程序。
- [共享仪器（英文）](docs/resource-tutorial.md)：使用模拟色度计协调多次试验。
- [诊断与报告（英文）](docs/diagnostics-and-reports.md)：在开发分支中检查本地环境，并导出已记录的比较。
- [可选 Optuna 集成（英文）](docs/optuna.md)：调整合成库存模型的策略参数，并用独立留出案例评测选中的冻结版本。
- [贡献指南](CONTRIBUTING.md)：开发环境、改动范围和验证方法。
- [适合首次贡献的具体任务（英文）](docs/contributor-starter-tasks.md)：包含复现方法和验收标准。
- [获取帮助](SUPPORT.md)、[安全问题报告](SECURITY.md)、[社区行为准则](CODE_OF_CONDUCT.md)及[更新记录](CHANGELOG.md)。

欢迎提交问题复现、改进示例和翻译，也欢迎分享实际评测流程。[路线图](ROADMAP.md)列出了当前优先事项，但不代表发布时间承诺。中文和英文问题报告均可。
