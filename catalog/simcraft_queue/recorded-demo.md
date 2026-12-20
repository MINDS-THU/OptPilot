# Recorded SimCraft queue · SimCraft 队列重放

## English

In OptPilot Desktop, choose **Open project** and select this folder. Open **Evaluation results**, choose either sealed report, then select **Assignment details** and expand its measurement. Choose **Play in simulator** to inspect the saved queue states. The peer report covers ticks 1–2 and the creator report covers ticks 3–4. Each report shows its own measurements from the same queue.

The demo is a read-only archive generated from public OptPilot example code and actual SimCraft events. Viewing it needs no Docker, SDK installation, agent account, or network connection. The archived runs used test providers for the controller and score functions. Their interpreter and runtime paths refer to a temporary build directory. To author and run a new Evaluation, follow the [SimCraft queue guide](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/simcraft_queue) in a separate project.

`manifest.json` identifies the saved reports and lists the ledger checksum. The archive is stored in the hidden `.optpilot` folder. Keep that folder when moving or sharing the project. OptPilot source and the example use the Apache 2.0 license in `LICENSE`.

## 简体中文

在 OptPilot 客户端中选择「打开项目」，然后选择这个文件夹。打开「评测结果」，选中任意一份已封存报告，再进入「分配明细」并展开测量。点击「在仿真中重放」即可查看保存的队列状态。接入方报告记录第 1、2 步，创建方报告记录第 3、4 步。两份报告各自记录了同一条队列中的一段测量。

这是用公开的 OptPilot 示例代码和真实的 SimCraft 事件生成的只读归档。查看时无需 Docker、SimCraft SDK、智能体账号或网络。归档中的控制方案和评分函数使用了测试执行器。归档记录的解释器和运行路径属于临时构建目录。如需编写并运行一轮新评测，请在独立项目中按 [SimCraft 队列指南](https://github.com/MINDS-THU/OptPilot/tree/main/catalog/simcraft_queue) 操作。

`manifest.json` 列出了归档报告和账本校验值。复制或分享时请保留隐藏的 `.optpilot` 文件夹。OptPilot 源码和该示例使用 `LICENSE` 中的 Apache 2.0 许可证。
