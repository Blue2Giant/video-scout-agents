![Video Scout · 四个 Agent Loop 并行检索游泳比赛，首轮无入选后按泳姿换词，再核验画面并汇总](docs/assets/agent-loop.gif)

<p align="center"><strong>用一句话找视频，导出带时间点的核验清单。</strong></p>
<p align="center">
  <a href="INSTALL.md">安装配置</a> ·
  <a href="docs/guide.md">使用手册</a> ·
  <a href="docs/reviews.md">审核与成本</a> ·
  <a href="SECURITY.md">安全</a> ·
  <a href="CONTRIBUTING.md">贡献</a>
</p>

**Video Scout** 是基于 [smolagents](https://github.com/huggingface/smolagents) 的本地视频寻源工具。在这段合成演示中，首轮只搜到赛事公告。Planner 随即按泳姿拆分关键词，四个分支各找到一条比赛视频。

<details>
<summary>展开实时看板动图与 Agent 分工</summary>

[![四个分支的检索进度、入选时长与 Token 用量，点击查看完整看板](docs/assets/dashboard.gif)](docs/assets/dashboard.png)

- **规划与检索**　一个 Planner 协调 1–8 个 Loop。各分支共享候选队列，[Agent Reach](https://github.com/Panniantong/Agent-Reach) 和 [SearXNG](https://github.com/searxng/searxng) 分别排队、并行检索。
- **独立复审**　初审检查原页标题、简介和时长。画面复审只看需求和抽样画面，不看标题或初审结论。CLIP 和 FAISS 找出相似视频，疑似重复项交给仲裁 Agent。
- **进度与预算**　看板按分支显示入选时长、Token 和预估费用。各分支共用任务预算，可暂停并从断点继续。

[查看完整看板](docs/assets/dashboard.png) · [查看静态架构图](docs/assets/pipeline.png)

</details>

## 快速开始

在 macOS 或 Linux 上先安装 [uv](https://docs.astral.sh/uv/)。首次安装会联网下载依赖和视觉模型，离线演示无需 API Key。

```bash
git clone https://github.com/Blue2Giant/video-scout-agents.git
cd video-scout-agents
bash setup-cli.sh --standalone
export PATH="$HOME/.local/bin:$PATH"
video-scout --demo --loops 4
```

## 发起一次寻源

> 只在 YouTube 找 20 条游泳比赛视频，每条至少 3 分钟，每位作者最多 2 条，排除教学和赛事预告。

1. 运行 `video-scout configure` [配置网关与模型](INSTALL.md#模型和密钥)，再运行 `video-scout` 打开任务窗口。
2. 粘贴需求，点击 **识别需求**。可在 **已有结果** 中选择旧任务或导入 XLSX、CSV、TSV 排重。
3. 真实任务可能产生模型费用。核对平台、数量、时长和预算后，点击 **开始寻源**。

每入选一条视频，程序就把原页链接、时长和命中时间点写入 CSV，并定期更新 Excel。任务可随时暂停、断点续跑。

默认严格模式使用 YouTube 或 B 站公开的时间轴预览，无需下载视频。**累计时长按整片计算**。使用素材前，请按命中时间点回看并确认授权。
