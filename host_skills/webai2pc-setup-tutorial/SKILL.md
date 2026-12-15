---
name: webai2pc-setup-tutorial
description: DotWeb2PC · ChatGPT Work 配置指南。按本机向导填写 VPS、域名和工作目录，创建私有插件，排查网关在线但 ChatGPT Dot 无法调用的问题。
---

# DotWeb2PC · ChatGPT Work 配置指南

## 1. 生成 Agent 部署提示词

打开本机控制台的「接入向导」→「懒人式 Agent 一键部署」步骤 1，按实际情况填写：

- **VPS 与域名**：有云服务器（VPS）或自己的域名就勾选填写；都没有也能用，会走内置 OpenSSH 网关（`srv.us`）或 Cloudflare Workers 网关（`workers.dev`）。
- **开发环境与浏览器**：选 Claude Code 或 Codex，以及 Dot 自动化浏览器（Firefox 推荐 / Chrome / Edge / Safari）。
- **工作目录与认证**：点「选择文件夹」或填写本机路径（只写入提示词，不会改变已开放的目录或权限）。默认 OAuth；用 PAT 时只填在服务端 Secrets 里。
- **多号池（可选）**：需要多账号轮换时，勾选「启用多号池（多个 ChatGPT 账号轮换）」并填账号数量（2–10）。

点「生成 Agent 一键部署提示词」并点「复制提示词」。

## 2. 交给本地 Agent 配置

把提示词发给本地的 Claude Code 或 Codex。Agent 会同步配套文件（`dotctl.py`、浏览器适配说明、工作守则、Mac / Windows 工具链桥接脚本），准备 Dot 专用的自动化浏览器窗口（你在其中登录 ChatGPT 并打开 Dot 页面），部署传话子代理并核验网关，最后输出一段「连接指令」。

## 3. 在 ChatGPT Work 授权并测试连接

在自己的 ChatGPT Work（Dot）里新建对话，粘贴并发送 Agent 给出的连接指令，创建仅本人可用的 DotWeb2PC 插件。核对授权页的设备、域名和访问范围后亲自授权。配对码只在授权页填写，PAT 只填在服务端 Secrets 中，不要发到对话里。

回到向导点「测试连接」。在线后在 ChatGPT Dot 新对话里选中插件并发送：

> @DotWeb2PC 请调用 pc_get_status，确认电脑名称和开放的工作目录。

- **网关未就绪**：检查所选通道，例如 OpenSSH 直连（`srv.us`）或已配置的 Cloudflare 网关（`workers.dev`）。
- **网关在线但调用失败**：核对插件安装位置、授权状态和连接地址，刷新工具列表。使用自定义前缀时，以实际工具名称为准。
- **设备或目录不对**：停止操作，核对选中的插件和本机「开放工作目录」。不要为了通过测试而扩大授权。

## 4. 多号池与模型插件（可选）

- **多号池**：在主控台首页「多号池」卡片添加槽位（浏览器模式隔离本地 Profile，由浏览器自身保留会话与 Cookie，不存明文密码，外部 Profile 仍位于本地浏览器目录；API 模式通过 `core/crypto_box.py` 加密保存令牌与可选 Cookie 并记录非敏感槽位元数据，支持逐槽位删除）并点「登录窗口」登录。每个号都要单独在 ChatGPT Work 粘贴连接指令创建并授权插件、打开一次 Dot 页面；开启「自动切号」后，遇限额自动切号，未完成的一轮用 `dotctl retry` 在新号上重发。
- **模型与插件**：在「设置 → 模型与 Dot 插件」调整开发环境、传话模型与 7 项 Dot Astra Agent 优化插件，改完点「同步插件」。

工具返回的设备和工作目录都符合预期，才算接通。之后可用 `pc_get_status(guide="chatgpt_dot")` 或 `pc_get_status(guide="dot_pool")` 再次查看配置说明。
