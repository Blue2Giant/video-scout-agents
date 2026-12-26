# 参与 Video Scout

功能建议请说明你要完成的任务和验收方法。报告异常时，请用虚构示例给出复现步骤、期望结果和实际行为。安全问题请遵循[私下报告流程](./SECURITY.md)。

## 在本地验证

以下命令在源码仓库根目录执行，适用于 macOS 和 Linux。首次安装需要 Bash、uv、curl、tar、gzip、unzip 和网络。安装脚本会创建独立的 `.runtime/`。可选装 Node.js 以运行看板 DOM 测试。

```bash
bash install.sh
export SCOUT_WORK="$PWD/.runtime"
.runtime/py/bin/python -B -m pytest -q -p no:cacheprovider
bash run --plan-only 游泳 --platform youtube --total-hours 1 --loops 2
bash run --demo --loops 2 --no-dashboard --no-open
```

安装完成后的这些验证使用本机模型文件、测试桩和模拟回执，无需网关密钥。演示数据写入 `demos/`。直接给出主题且省略 `--plan-only` 可能发起付费寻源。

GitHub Actions 会先安装锁定的 Python 依赖并校验 CLIP 权重，再在禁止联网的 Linux 容器内运行测试、构建安装包和执行解包后的离线演示。CI 不注入用户凭据，也不验证真实网站的可用性。

## 准备改动

- 在 `src/` 修改程序，在 `tests/` 补充最小回归测试。网页位于 `static/`。新增运行时文件时同步检查 `scripts/copy-source.sh` 的打包清单。
- 调整检索或审查时，请保留证据不足的待核分支。用相同的模拟输入比较通过、拒绝、待核和 Token 消耗，区分估算与真实账单。
- 调整并发、预算或断点时，覆盖暂停、重启和重复回执。验证同一笔已结算请求不会再次计费。
- 提交前运行 `python3 -I -B scripts/check_release.py` 检查 Git 暂存区，再检查 `git diff --cached` 和 `git status --short`。不要提交真实配置、密钥、内部网关、历史清单、任务目录或含个人信息的附件。

在 PR 中说明改动对旧任务和用户操作的影响，附上已运行的测试及尚未验证的部分。
