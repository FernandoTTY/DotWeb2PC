---
name: dot-astra
description: 将任务委派给用户的 ChatGPT Dot，由 Dot 并行派出 N 个 Astra 子代理（默认 GPT-6.3 Astra，思考强度 Max；点名 6.2 时用 GPT-6.2 Astra，默认 Ultra）并在本机工作区读写文件与自检。当用户说"用 Dot / Astra 做…""发 N 个 astra""开 2 个 astra max""发 2 个 astra xhigh""用 6.2 astra""让 Dot 审一下""接续 Dot 任务 T…"或输入 /dot-astra 时使用。主对话未收到用户明确要求时，不主动调用。
argument-hint: "[任务描述或任务号，例如 \"2 个 astra 分别查 A 和 B\"]"
---

# ChatGPT Dot · Astra 调度技能（Claude Code）

本技能负责**主对话的触发与编排**，实际执行由传话子代理 `dot-astra`（`.claude/agents/dot-astra.md` 或 `~/.claude/agents/dot-astra.md`）通过本机 `dotctl` 完成。

## 1. 派发原则

- **远端 Astra 模型与强度**：未点名模型时一律用 **GPT-6.3 Astra**，思考强度默认 **Max**；用户点名 6.2（如"6.2 astra"）才用 **GPT-6.2 Astra**（默认 **Ultra**）；用户指定强度（`max` / `ultra` / `xhigh` 等）就照指定值传给传话代理。
- **单次合并派发**：同一轮分给 Dot 的 N 个子任务合并成**一次** `dot-astra` 子代理调用（一条 Dot 消息 = 一轮 = N 个并行 Astra），不要为同一批子任务连续开多个 `dot-astra` 互相排队。
- **后台运行**：Dot 轮次通常需要几十秒到几分钟，调用 `Agent(subagent_type="dot-astra", run_in_background=true)`，不要阻塞前台。
- **传话模型参数**：默认遵循 `dot-astra.md` 的 frontmatter（`model` / `effort`）；除非用户本次明确指定覆盖传话模型（如"传话用 sonnet"），不要强行传 `model` 覆盖 `inherit` 或已保存配置。不要把传话模型参数混进远端 Astra 的 `--model` / `--effort`。

## 2. 写给 `dot-astra` 的提示词要点

`dot-astra` 看不到当前主对话上下文，prompt 必须自成一体：

- **数量与分工**：明确写清 Astra 数量 N、模型与思考强度，以及是"同一问题各自独立作答"还是"每个 Astra 负责一个子任务"（逐条列出）。用户没写数量时默认 1 个（`dotctl` 会自动处理单 Astra 陪同）。
- **只读与独立审查标记**：
  - 纯分析、审查、调研、提问：明确注明**只读**（传话代理会加 `--readonly`，不排在同项目改文件任务后面）。
  - 独立复审 / 另起炉灶（不续前轮 Astra 上下文）：明确注明**全部新开**（传话代理会加 `--fresh`）。
- **复杂任务走任务书模式**：涉及改代码、多 Astra 协作、有硬性约束或可能多轮返工时，提供完整目标、项目绝对路径、验收标准、不能改的区域、文件归属及检查命令，并要求 `dot-astra` 使用 `--goal` + `--astra` 任务书模式派发。简单一问一答直接发提示词即可。
- **脱敏**：绝不在 prompt 里写入任何明文密钥、Access Token 或密码。

## 3. 汇总、返工与结单

- **汇总汇报**：收到 `dot-astra` 回报后，用直白简洁的语言汇总关键结论与改动文件列表，附上任务号（`T…`）、轮次和上下文文档路径；剥离 GPT 风格的客套话与免责声明。
- **多轮返工**：需要在上一轮结果基础上继续修改或复审时，优先用 `SendMessage` 继续同一个 `dot-astra`（或带上原任务号 `T…` 启动下一轮 `--task <TID>`），不要另开新任务丢失上下文。
- **验收后结单**：任务确认完成后，让 `dot-astra` 执行 `dotctl close <TID>` 结单并自动清理已核实的临时 scratch 文件；若仍需保留 scratch 里的报告或截图，明确要求加 `--keep-scratch`。
