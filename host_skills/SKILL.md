---
name: cosmos-mcp-guide
description: DotWeb2PC · ChatGPT Work 配置指南。适用于首次连接 ChatGPT Dot、切换网关后更新插件，以及核对设备和工作目录。
---

# DotWeb2PC · ChatGPT Work 配置指南

## 1. 生成 Agent 部署提示词

在本机控制台点「接入向导」→「懒人式 Agent 一键部署」步骤 1。按实际情况勾选 VPS / 域名（都没有也能用内置 OpenSSH 网关或 Cloudflare Workers 网关），选择开发环境（Claude Code / Codex）、Dot 自动化浏览器（Firefox 推荐 / Chrome / Edge / Safari）、工作目录与认证方式（默认 OAuth）。需要多账号轮换时，可勾选「启用多号池（多个 ChatGPT 账号轮换）」并填账号数量（2–10）。

点「生成 Agent 一键部署提示词」并复制。表单或网关变动后，请重新生成并复制。

## 2. 交给本地 Agent 配置

把提示词发给本地的 Claude Code 或 Codex。Agent 会同步配套文件、准备 Dot 专用浏览器窗口（你在该窗口登录 ChatGPT 并打开 Dot 页面）、部署传话子代理并核验网关，最后给出一段「连接指令」。

## 3. 在 ChatGPT Work 授权并测试连接

在自己的 ChatGPT Work（Dot）里新建对话，粘贴并发送 Agent 给出的连接指令，创建仅本人可用的 DotWeb2PC 插件。核对设备、域名和访问范围后亲自授权。配对码只在授权页填写，PAT 只填在服务端 Secrets 中，不要发进聊天。

回到向导点「测试连接」，再在 ChatGPT Dot 新对话里选中插件并发送：

> @DotWeb2PC 请调用 pc_get_status，确认电脑名称和开放的工作目录。

工具实际返回的设备和目录都正确，才算接通。若改过插件名或工具前缀，请按实际的 `@连接器名称` 和工具列表操作。只读连接不需要写入或执行权限。

## 4. 多号池（可选）

需要多个 ChatGPT 账号轮换时，在主控台首页「多号池」卡片添加槽位（浏览器模式使用独立隔离 Profile，由浏览器自身保留会话与 Cookie，不保存明文密码，导入的外部 Profile 仍留于本地浏览器目录；API 模式通过 `core/crypto_box.py`（有 `cryptography` 时用 `AES-256-GCM`，缺省回退标准库 Encrypt-then-MAC，配合 DPAPI / Keychain / POSIX `0600` 本地根密钥）加密保存 Access Token 及可选会话 Cookie，并保存非敏感槽位元数据，支持**逐槽位删除**与 `cosmos-mcp uninstall --purge` 清理状态目录）并打开「登录窗口」登录。每个号都要单独在 ChatGPT Work 粘贴连接指令创建并授权插件、打开一次 Dot 页面；开启「自动切号」后，遇限额会自动切号，未完成的一轮用 `dotctl retry` 在新号上重发。

**核对工具范围**：用 `tools/list` 查看授权结果，不必逐个调用。默认前缀为 `pc_`，实际可用项以本机设置为准。

- 状态与读取：`pc_get_status`、`pc_find_files`、`pc_search_code`、`pc_code_intel`、`pc_read_file`、`pc_batch_probe`。
- 检索与技能：`pc_web_research`、`pc_think`、`pc_skill_hub`、`pc_skill_manage`。
- 文件与任务：`pc_edit_file`、`pc_write_file`、`pc_manage_files`、`pc_run_command`、`pc_run_python`、`pc_bg_command`。
