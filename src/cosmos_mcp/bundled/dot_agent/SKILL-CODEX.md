---
name: dot-astra
description: 将任务委派给用户的 ChatGPT Dot，由 Dot 并行派出 N 个 Astra 子代理（默认 GPT-6.3 Astra，思考强度 Max；点名 6.2 时用 GPT-6.2 Astra，默认 Ultra）并在本机工作区读写文件与自检。当用户说"用 Dot / Astra 做…""发 N 个 astra""开 2 个 astra max""发 2 个 astra xhigh""用 6.2 astra""让 Dot 审一下""接续 Dot 任务 T…"或输入 /dot-astra 时使用。
---

# ChatGPT Dot · Astra 调度技能（Codex）

本技能负责在 Codex 主会话中触发与编排 ChatGPT Dot / Astra 子代理，避免把长篇传话细则常驻写入 `AGENTS.md` 占用普通对话上下文。

## 1. 触发后第一步：加载传话细则

1. 读取 `~/.cosmos-mcp/RELAY-CODEX.md`（若状态目录自定义，以 `DOTWEB2PC_STATE_DIR` 为准）掌握完整 `dotctl` 命令、任务书格式、错误处理与核查规则。
2. 若同目录存在 `~/.cosmos-mcp/RELAY-LOCAL.md`，一并读取并作为本机覆盖说明（插件名、工作区、环境约束等）。
3. 首次运行或不确定通道状态时，先执行 `dotctl status`（或 `dotctl pool`）确认当前活跃槽位与 `driver` 状态（推荐 `driver=api` 免浏览器直连）。

## 2. 派发与编排规则

- **模型与思考强度**：默认 **GPT-6.3 Astra**（`--effort Max`）；仅在用户明确点名 6.2 时传 `--model 6.2`（默认 `Ultra`）；用户指定强度（`xhigh` / `ultra` / `max` 等）时按用户指定值传递。
- **单轮合并并行**：同一轮交给 Dot 的 N 个子任务合并成一次 `dotctl run` 调用（一条消息派 N 个并行 Astra），不要连续拆成多次调用互相排队。
- **只读与独立审查**：
  - 纯分析、代码审查、调研任务加 `--readonly`（不与同项目改文件任务互斥排队）。
  - 需要独立审查、不延续前轮 Astra 上下文时加 `--fresh`。
- **任务书模式**：开发、多 Astra 分工、有硬性验收标准或可能返工的任务，使用 `--goal <目标文件>` 与多个 `--astra <分任务文件>`，写清项目路径、文件归属与验证命令，不要依赖 Dot 口头转述。
- **直连 API 与失败处理**：命令行参数错误（退出码 2）先修正参数再运行，不要误判为业务失败；限额退出码 7 时按 `RELAY-CODEX.md` 切号并 `dotctl retry <TID>`；绝不在任务书或日志中写入明文密钥、Token 或密码。

## 3. 核查、返工与结单

- **核查后再汇报**：Astra 声称改了文件或跑了测试时，按 `RELAY-CODEX.md` 抽查改动与检查结果；向用户汇报时用直白简洁的语言，去除 GPT 客套话与免责声明，并附上任务号（`T…`）、轮次和上下文文档路径。
- **多轮返工**：在同一任务号下用 `--task <TID>` 续发下一轮（可附 `--review` 审核意见），不要另开新任务。
- **验收后结单**：用户确认任务完成后，运行 `dotctl close <TID>` 结单并自动清理已核实的临时 scratch 文件；若仍需保留 scratch 报告或截图，加 `--keep-scratch`。
