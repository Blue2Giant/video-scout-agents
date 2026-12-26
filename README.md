![Video Scout · Multi-agent video search](docs/assets/banner.png)

<p align="center"><strong>用自然语言找视频，拿到可核对的原页链接和画面时间点。</strong></p>
<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="INSTALL.md">安装与网关</a> ·
  <a href="docs/guide.md">操作手册</a> ·
  <a href="docs/reviews.md">审核与成本</a> ·
  <a href="SECURITY.md">安全说明</a>
</p>

Video Scout 是一个在本机运行的多 Agent 视频寻源工具。它把需求分成多个检索方向，核验原页和公开预览，按视频 ID 与画面去重，边找边生成 CSV 和 Excel。支持 macOS 和 Linux，使用 Python 3.12 与 Hugging Face smolagents。

> 帮我在 YouTube 找 20 条游泳比赛视频，优先蛙泳和蝶泳，每条至少 3 分钟。排除我手里的清单，每位作者最多 2 条。

把这句话粘到任务窗口，选择已有的表格，再核对系统识别的条件与预算。点击下面的动图可以查看完整看板。

[![合成演示中四个分支并行检索、初审、画面复审和提交结果](docs/assets/dashboard.gif)](docs/assets/dashboard.png)

*演示使用合成数据。运行真实任务时，看板会按分支显示已收集的整片时长、待处理候选、模型用量和预估费用。*

## 快速开始

准备好 Bash、[uv](https://docs.astral.sh/uv/)、curl、tar、gzip 和 unzip，在仓库根目录执行以下命令。首次安装联网获取依赖及本地视觉模型。

```bash
bash setup-cli.sh --standalone
export PATH="$HOME/.local/bin:$PATH"
video-scout
```

点击 **离线演示**，无需 API Key 即可看完一次寻源流程。也可以直接用终端测算任务规模，下面的命令不会联系模型或搜索网站。

```bash
video-scout --plan-only 游泳 --platform youtube --total-hours 10 --loops 4
```

### 开始真实寻源

1. 在终端运行 `video-scout configure`，输入支持 Responses API 的网关、精确模型 ID、费率和密钥环境变量名。详见[配置指南](INSTALL.md#模型和密钥)。
2. 重新启动 `video-scout`，输入需求。先用 **识别需求** 检查主题、平台、单条时长和累计目标。附加 CSV、TSV 或 XLSX 可预先排重。
3. 核对 Token 与美元上限，点击 **开始寻源**。确认后可能产生模型费用。可以随时 **暂停并保存**，在 **全部任务** 中查看或继续。

| 你关心的事 | 程序如何处理 |
| --- | --- |
| 一直搜到同一批链接 | 启动时建立历史索引。规划器按新增量调整关键词，各分支共用候选队列 |
| 只想找指定画风的动画 | 元信息初审排除明显教程，画面复审分别检查画风和动画场景 |
| 预算和进度 | 各分支共用账本，调用前预留，收到回执后结算。达到执行上限或预算不足会停止派单 |
| 中途需要拿到结果 | 入选后更新 CSV，定期写出阶段 Excel。暂停或结束时生成工作簿和离线回放 |

## Agent 如何协作

![全局规划、并行检索、独立审核、去重与写入的流程](docs/assets/pipeline.png)

一个全局 Planner 给 1–8 个 Loop 分配互补的关键词。[Agent Reach](https://github.com/Panniantong/Agent-Reach) 和 [SearXNG](https://github.com/searxng/searxng) 各自排队，可以并行工作。每个 Loop 可以使用初审、画面复审和重复仲裁三个角色。程序负责联网、校验、计费和写入，模型只返回结构化判断。

严格模式使用 YouTube 或 B 站的公开时间轴预览。入选项必须有足够的可辨画面，命中位置超过一半。模型抽样可能误判，**入选时长是整片时长**。请打开时间点确认是否适合使用。程序不下载视频文件，不判断素材授权。

## 常用命令

```bash
# 只读取已有表格，统计可排除的视频和频道
video-scout --index-only --existing previous.xlsx

# 查看历史任务
video-scout --list-sessions

# Linux 服务器上启动本机看板
video-scout ui --no-open --port 8978
```

下面是会直接使用网关的命令。先确认费率、限额和目标任务。

```bash
video-scout "工笔画风的动画" --count 5 --loops 3 --vision strict \
  --token-budget 100000 --budget-usd 0.50

# 将 RUN_ID 替换成实际的任务编号
video-scout --resume RUN_ID
```

## 项目导航

| 目录 | 内容 |
| --- | --- |
| `src/` | 规划、工具调度、画面复审、CLIP 与 FAISS 索引、SQLite 断点、预算和导出 |
| `static/` | 本地任务窗口、实时看板、多分类进度与流程动画 |
| `tests/` | 离线回归测试、故障注入和模拟模型回执 |
| `docs/` | [操作手册](docs/guide.md)、[审核与成本](docs/reviews.md)、看板演示与设计源文件 |
| `scripts/` | 安装文件清单、发布检查和可选工具依赖 |

查看[贡献指南](CONTRIBUTING.md)了解测试与打包。分享前请阅读[安全说明](SECURITY.md)，尤其是网关凭据、表格和本地任务目录的处理。

---

**English** · Video Scout is a local-first video research tool for macOS and Linux. Run `bash setup-cli.sh --standalone`, then `~/.local/bin/video-scout --demo --loops 4` for a synthetic walkthrough. Live searches require a compatible Responses API provider. The app exports original links, sampled timestamps and review evidence without downloading video files.
