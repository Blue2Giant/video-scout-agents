# 安装与网关配置

## 安装

在仓库或解压后的项目根目录执行命令。使用普通用户即可。需提前安装 Bash、[uv](https://docs.astral.sh/uv/)、curl、tar、gzip 和 unzip，并允许访问 Python 软件源、GitHub 和 Hugging Face。默认路径无需 Node.js、浏览器扩展或 OpenCLI。

```bash
bash setup-cli.sh --standalone
export PATH="$HOME/.local/bin:$PATH"
video-scout --help
video-scout --demo --loops 4
```

脚本建立隔离的 Python 3.12 环境，安装 Agent Reach、SearXNG 与项目依赖，下载并校验 CLIP 视觉模型。启动器位于 `~/.local/bin/video-scout`，默认安装位置为 `~/.local/lib/video-scout`。脚本不会修改 shell 启动文件。重新打开终端后也可以直接通过启动器的绝对路径调用。

| 用途 | 安装方式 |
| --- | --- |
| 在新机器独立安装 | `bash setup-cli.sh --standalone` |
| 给不同版本分开保存运行环境和结果 | `bash setup-cli.sh --prefix "$HOME/Apps/scout" --standalone`，启动 `~/Apps/scout/bin/video-scout` |
| 显式复用完整运行环境 | `bash setup-cli.sh --runtime /path/to/runtime`，保留该目录 |
| 在源码目录开发 | `bash install.sh` 建立本地 `.runtime/`，随后执行 `./run` |

不同安装前缀默认仍共用当前用户的公开版配置。可用 `SCOUT_CONFIG` 为每个环境指定独立配置文件，建议放在仓库外。重复安装前先暂停真实任务并退出服务。安装脚本保留已有结果目录。迁移到另一台机器时需复制完整的 `runs/` 和 SQLite 库，并在目标系统单独安装运行环境。

## 模型和密钥

新安装默认使用 [Codex 企业通道](docs/codex-enterprise.md) 和 `gpt-6.1-sol`。需单独安装[官方 Codex CLI](https://developers.openai.com/codex/cli/)。可用现有企业登录，或在受信任的自动化环境中配置企业令牌。已有持久配置优先。运行 `video-scout configure --show` 查看当前选择。默认模型需要工作区授权，若不可用，用 `--model` 指定工作区支持的模型。

离线演示与容量测算无需密钥。需要使用常规 API 网关时，可在终端执行以下命令。

```bash
video-scout configure
video-scout configure --show
```

- **网关** 填写兼容 OpenAI Responses API 的 HTTPS 根地址，省略最后的 `/responses`。仅本机回环地址允许使用 HTTP。
- **服务商标识** Compass 请使用 `compass`，其他兼容网关可使用 `custom`。模型须支持严格函数调用并返回输入和输出 Token 统计。严格画面复审还需图片输入。模型 ID 须与回执完全一致。
- **价格** 按每百万 Token 的美元价格填写输入、缓存命中、缓存写入、输出四个数字。服务没有特殊缓存价时，前面三项可按相同输入单价填入。换网关或模型需要重新确认单价。
- **凭据** 优先填写由终端或密钥管理器提供的环境变量名，例如 `SCOUT_MODEL_KEY`。配置中只保存变量名。留空后也可选择不回显输入，直接保存的密钥将以明文写入权限 0600 的用户配置。

也可以通过下列命令设置。需要提前提供实际网关、模型、费率和密钥对应的环境变量。命令参数里只出现密钥的变量名。

```bash
video-scout configure --provider compass \
  --gateway "$SCOUT_GATEWAY" --model "$SCOUT_MODEL" \
  --rates "$SCOUT_RATES" --api-key-env SCOUT_MODEL_KEY
```

上面的命令会把 Compass 设为默认网关。用 `video-scout configure --provider codex-enterprise` 切回企业通道并保留该网关配置。之后可用 `video-scout ui --provider compass` 仅为本次窗口切换。

默认配置在 `~/.config/video-scout/public-profile.json`。执行 `video-scout configure --reset` 会清除当前配置。若已配置服务但只想本次临时提供密钥，可用 `video-scout ui --api-key-stdin`。切换网关不会继承前一个网关的凭据。修改配置后重新启动任务窗口。

## 服务器访问

在服务器运行下列命令，只监听本机。

```bash
video-scout ui --no-open --port 8978
```

在个人电脑执行 SSH 转发，请把 `user@server` 换成自己的服务器登录地址。

```bash
ssh -N -L 127.0.0.1:8978:127.0.0.1:8978 user@server
```

打开 [http://127.0.0.1:8978/](http://127.0.0.1:8978/)。保留服务进程，不要直接向公网开放看板。关闭浏览器不会停止真实任务。需要停止时请在看板中暂停并等待在途回执结算。

## 验证和打包

- `video-scout --plan-only 游泳 --platform youtube --total-hours 1` 仅做本地容量测算。
- `video-scout --list-sessions` 只列出本机已有的真实任务。
- `bash make-package.sh /path/to/video-scout.zip` 按文件白名单构建安装包，不含环境、历史数据和测试套件。需要 Python 3。
- 完整开发仓库包含离线测试和 GitHub Actions，详见[贡献指南](CONTRIBUTING.md)。

返回[项目首页](README.md) · [操作手册](docs/guide.md) · [安全说明](SECURITY.md)
