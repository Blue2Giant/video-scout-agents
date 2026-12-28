# Codex 企业通道与 Compass

新安装默认使用 `codex-enterprise` 和 `gpt-6.1-sol`。已保存的配置优先。Video Scout 通过官方 Codex CLI 的 `app-server` 标准输入输出调用模型。模型作出结构化判断，公开检索、核验、去重、断点和导出由本机程序完成。

## 启动与切换

安装官方 Codex CLI，在受信任的个人工作站可用已有的企业登录。启动程序前用 `codex login status` 检查登录。启动新任务会向企业模型发送任务内容、公开元信息和时间轴拼图。请确认工作区允许使用该模型和这些数据。

```bash
video-scout configure --show
video-scout
video-scout ui --provider compass
video-scout configure --provider codex-enterprise --model gpt-6.1-sol
```

第三条命令只对本次窗口选择已配置的 Compass。第四条会保存 Codex 为启动默认值。要恢复为已保存的 Compass，运行 `video-scout configure --provider compass`。更改默认值后重启窗口。已启动任务不会切换计费通道。

首次配置 Compass 时需指定自己的网关地址、模型、四档费率和凭据来源，见[网关设置](../INSTALL.md#模型和密钥)。已有外部配置文件时，可用 `--compass-env-file /path/to/.env` 代替 `--api-key-env`。仅保存文件路径。文件须归当前用户所有，其他用户不可写。仅调用 Compass 时才读取 `OPENAI_API_KEY`，并核对 `COMPASS_BASE_URL` 与所选 HTTPS 网关一致。

## 身份、权限与用量

- 在无人值守的 Linux 环境中，由密钥管理器向运行进程提供 `CODEX_ACCESS_TOKEN`。需有本地 Codex 及令牌权限。不要把令牌写入命令行、聊天、配置、网关或表格凭据。环境变量一旦设置便优先使用，失效时不尝试其他凭据。
- 没有设置令牌时，由官方 CLI 管理自己的本机登录。每次调用前通过 `account/read` 确认企业套餐与身份。应用仅记录身份摘要，不读取登录文件。摘要按本地标签、套餐类型和邮箱生成，同一邮箱下相同套餐的不同工作区可能无法区分。切换工作区前请核实当前登录，也可用 `--plan-account` 指定不同的本地标签。
- 每次调用启动独立的只读临时线程，禁用执行、搜索、插件和本机 MCP 工具。工具请求、模型改派、额度受限或回执不完整时暂停，不转发给其他网关。回执未知时保留预估用量，需确认重发风险后再续跑。
- 输入量包括缓存和图片，各项不重复累加。CLI 附带的上下文也会计入回执。Token 目标用于限制继续派单，并发在途调用可能导致实际用量高于目标。企业通道不估算美元费用，实际额度与计费由工作区决定。
- 原断点须匹配原身份、模型和通道。需要改用另一通道时另开任务，选择旧任务排重。

## 并发审核与共享记录

设为 10 个 Loop 时，默认有 10 个链接核验线程、10 个元信息初审工作位、10 个画面复审工作位。各 Loop 共享两组审核工作位。链接核验使用平台公开页面。两个模型阶段可合计并发 20 个请求，仲裁使用画面工作位。可用 `--link-workers`、`--review-workers` 和 `--vision-workers` 分别指定 1–10。站点访问节奏、预算、可用候选和剩余目标仍会限制实际并发。

03 和 04 通过同一个 SQLite 候选池交接。每项候选在领取时绑定任务、来源 ID、批次、Loop 和编号。调度器在一个事务中保存领取状态与断点。原页核验后保存元信息，初审后将同一批次移交复审。模型每次重置上下文。复审独立看拼图，不接收标题和初审判断。工作线程只读候选，统一提交时重新核对已入选 ID、视觉索引和目标缺口。断点恢复会核对全部领取记录和已到账的模型回执。预览图和临时签名 URL 不写入断点。

实测环境为 macOS arm64 与官方 Codex CLI 0.164.0。本机企业登录已验证。Linux 实机和企业访问令牌模式仍须在对应环境下核实。参考 [Codex 企业访问令牌](https://developers.openai.com/codex/enterprise/access-tokens) 与 [app-server 协议](https://developers.openai.com/codex/app-server/)。
