"""Command-line model profile. Only settings() is safe to pass to logs and agents."""
import argparse
import getpass
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit
import warnings

# Offline planning and the synthetic demo work without any service account.
# These sample prices are never inherited when configuring a real endpoint.
BASE = ""
MODEL = "unconfigured"
PROVIDER = "custom"
PLAN = "codex-enterprise"
PLAN_MODEL = "gpt-6.1-sol"
PRICES = {"input": 1.5, "cached": 0.075, "write": 1.875, "output": 7.5}
_DEFAULT = dict(provider=PROVIDER, model=MODEL, gateway=BASE, rates=PRICES)
_AUTH_FIELDS = {"api_key_env", "key", "compass_env_file"}
_ENV_LIMIT = 65536
_active = _DEFAULT
_SETUP = "模型配置未完成。请执行 video-scout configure，设置网关、模型、四档费率和密钥来源。"


def settings():
    """Return a detached, non-secret snapshot, including the selected price table."""
    result = {k: _active[k] for k in ("provider", "model", "gateway")} | {"rates": dict(_active["rates"])}
    if is_plan():
        result["plan_id"] = _active["plan_id"]
    return result


def is_plan():
    return _active["provider"] == PLAN


def plan_account():
    if not is_plan():
        raise RuntimeError("当前未选择 Codex 企业通道。")
    return _active["plan_account"]


def _plan_profile(account, model, identity):
    if (not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", account)
            or not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}", model)
            or model == MODEL or not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)):
        raise ValueError("Codex 企业通道账号或模型无效。")
    return dict(provider=PLAN, gateway="codex-app-server-stdio", model=model,
                plan_id=identity, plan_account=account, rates=dict.fromkeys(PRICES, 0.0))


def require_access():
    """Only at task start. Never hand a plan token to the API-key client."""
    if is_plan():
        from codex_provider import check_access
        check_access(plan_account(),_active["plan_id"])
    else:
        api_key()


def _path():
    return Path(os.getenv("SCOUT_CONFIG", "~/.config/video-scout/public-profile.json")).expanduser()


def _gateway(value):
    bad = ValueError("网关须为 HTTPS API 根地址，不能带账号、密码、参数或片段。仅本机可用 HTTP。")
    if not re.fullmatch(r"[A-Za-z0-9:/._\[\]-]{1,512}", value):
        raise bad
    try:
        u = urlsplit(value)
        host, port = u.hostname, u.port
    except ValueError:
        raise bad from None
    if not host or port == 0 or u.netloc.endswith(":"):
        raise bad
    if any(host == suffix or host.endswith("." + suffix)
           for suffix in ("example", "invalid", "example.com", "example.net", "example.org")):
        raise ValueError("请把示例网关换成实际使用的 API 根地址，再执行 video-scout configure。")
    if u.scheme != "https" and not (u.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
        raise bad
    if host != "::1" and not all(re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", s) for s in host.split(".")):
        raise bad
    if "//" in u.path or set(u.path.split("/")) & {".", ".."}:
        raise bad
    if u.path.rstrip("/").endswith("/responses"):
        raise ValueError("网关请填写 API 根地址，省略末尾的 /responses。")
    if host == "::1":
        host = "[::1]"
    if u.netloc.lower() != host + (f":{port}" if port else ""):
        raise bad
    return f"{u.scheme}://{u.netloc.lower()}{u.path.rstrip('/')}"


def _rates(value):
    bad = ValueError("--rates 需要以逗号分隔的四档美元单价。输入、输出须大于零，缓存费率不能为负。")
    try:
        if isinstance(value, dict):
            if value.keys() != PRICES.keys() or any(type(v) not in (int, float) for v in value.values()):
                raise bad
            value = [value[k] for k in PRICES]
        else:
            value = value.split(",")
        prices = dict(zip(PRICES, map(float, value), strict=True))
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise bad from None
    if not all(math.isfinite(x) and 0 <= x <= 1e6 for x in prices.values()):
        raise bad
    if min(prices["input"], prices["output"]) < 1e-9:
        raise bad
    return prices


def _secret(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,8192}", value):
        raise ValueError("API Key 缺失或包含无效字符。请检查密钥环境变量或执行 video-scout configure。")
    return value


def _compass_path(value):
    if not value or any(ord(c) < 32 for c in value):
        raise ValueError("Compass 凭据文件路径无效。")
    try:
        # Do not resolve symlinks. The actual open must enforce O_NOFOLLOW.
        return str(Path(value).expanduser().absolute())
    except (OSError, RuntimeError):
        raise ValueError("Compass 凭据文件路径无效。") from None


def _compass_key(profile):
    """Read only the named file, without shell expansion or changing the environment."""
    from dotenv import dotenv_values
    gateway = profile["gateway"]
    if profile["provider"].casefold() != "compass" or not gateway.startswith("https://"):
        raise ValueError("Compass 凭据文件只能用于指定的 HTTPS Compass 网关。")
    try:
        fd = os.open(profile["compass_env_file"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o022 or st.st_size > _ENV_LIMIT):
                raise ValueError
            raw = stream.read(_ENV_LIMIT + 1)
            if len(raw) > _ENV_LIMIT:
                raise ValueError
        values = dotenv_values(stream=StringIO(raw.decode("utf-8-sig")), interpolate=False)
    except (OSError, ValueError):
        raise ValueError("无法安全读取 Compass 凭据文件。请检查所有者、权限、大小和编码。") from None
    if (values.get("COMPASS_BASE_URL") or "").rstrip("/") != gateway:
        raise ValueError("Compass 凭据文件中的 COMPASS_BASE_URL 与当前网关不符。")
    return _secret(values.get("OPENAI_API_KEY"))


def _select(previous, overrides):
    if not overrides:
        return previous
    if overrides.get("provider", previous["provider"]) == PLAN:
        if overrides.keys() - {"provider", "model", "plan_account"}:
            raise ValueError("Codex 企业通道不能同时指定自定义网关、费率或 API Key。")
        from codex_provider import credential_id
        label = overrides.get("plan_account", previous.get("plan_account", "default"))
        model = overrides.get("model", previous["model"] if previous["provider"] == PLAN else PLAN_MODEL)
        profile = _plan_profile(label, model, credential_id(label))
        if previous["provider"] == PLAN and label == previous["plan_account"] and profile["plan_id"] != previous["plan_id"]:
            raise ValueError("企业凭据已变更，请使用新标签另建任务或恢复原凭据。")
        return profile
    if "plan_account" in overrides:
        raise ValueError("--plan-account 仅用于 --provider codex-enterprise。")
    if previous["provider"] == PLAN:
        raise ValueError("请先运行 video-scout configure --use-gateway 恢复原网关配置。")
    raw_gateway = overrides.get("gateway", previous["gateway"])
    if not raw_gateway:
        raise ValueError(_SETUP)
    gateway = _gateway(raw_gateway)
    model = overrides.get("model", previous["model"])
    same = gateway == previous["gateway"]
    provider = overrides.get("provider", previous["provider"] if same else PROVIDER)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", provider):
        raise ValueError("服务商标识只能含英文字母、数字、点、下划线和短横线。")
    if not model or model.lower().replace("_", "-") in {
            MODEL, "example-model", "your-model", "your-model-id", "model-id", "replace-me", "change-me"}:
        raise ValueError(_SETUP)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,159}", model):
        raise ValueError("模型名称格式有误。")
    if "rates" in overrides:
        rates = _rates(overrides["rates"])
    elif same and model == previous["model"]:
        rates = previous["rates"]
    else:
        raise ValueError("首次配置或切换模型、网关时，请用 video-scout configure 指定 --rates 输入,缓存命中,缓存写入,输出（美元/百万 Token）。")
    result = dict(provider=provider, gateway=gateway, model=model, rates=rates)
    # A gateway override must never inherit a key or key variable from another endpoint.
    inherit = same and provider.casefold() == previous["provider"].casefold()
    auth = overrides if _AUTH_FIELDS & overrides.keys() else (previous if inherit else {})
    if len(_AUTH_FIELDS & auth.keys()) > 1:
        raise ValueError("同一配置只能指定一个密钥来源。")
    if "api_key_env" in auth:
        name = auth["api_key_env"]
        if name == "CODEX_ACCESS_TOKEN":
            raise ValueError("企业令牌仅用于官方 Codex 进程，不能作为网关 API Key。")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
            raise ValueError("--api-key-env 应为环境变量名。")
        result["api_key_env"] = name
    elif "key" in auth:
        result["key"] = _secret(auth["key"])
    elif "compass_env_file" in auth:
        path = auth["compass_env_file"]
        if (provider.casefold() != "compass" or not gateway.startswith("https://")
                or not isinstance(path, str) or not Path(path).is_absolute() or any(ord(c) < 32 for c in path)):
            raise ValueError("--compass-env-file 需要有效的文件路径和 HTTPS Compass 网关。")
        result["compass_env_file"] = path
    return result


def api_key():
    """Only a saved or explicit source can supply credentials for this gateway."""
    if is_plan():
        raise RuntimeError("Codex 企业通道不使用网关 API Key。")
    if not _active["gateway"] or _active["model"] == MODEL:
        raise RuntimeError(_SETUP)
    if "api_key_env" in _active:
        return _secret(os.getenv(_active["api_key_env"]))
    if "key" in _active:
        return _active["key"]
    if "compass_env_file" in _active:
        return _compass_key(_active)
    raise RuntimeError("模型配置未完成。请执行 video-scout configure，或用 --api-key-env 或 --api-key-stdin 为当前网关指定密钥。")


def _load():
    path = _path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return _DEFAULT
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("配置须为当前用户私有文件，请检查所有者和权限（建议 chmod 600）。")
        try:
            if st.st_size > 32768:
                raise ValueError
            profile = json.loads(f.read(32768))
            if profile == {}:
                return _DEFAULT
            if isinstance(profile, dict) and profile.get("provider") == PLAN:
                if set(profile) != {"provider","model","plan_id","plan_account","saved_gateway"}:
                    raise ValueError
                plan = _plan_profile(profile["plan_account"], profile["model"], profile["plan_id"])
                stored = profile["saved_gateway"]
                if not isinstance(stored, dict) or stored.get("provider") == PLAN:
                    raise ValueError
                if stored and (not _DEFAULT.keys() <= stored.keys()
                               or stored.keys() - _DEFAULT.keys() - _AUTH_FIELDS):
                    raise ValueError
                plan["saved_gateway"] = _select(_DEFAULT, stored) if stored else {}
                return plan
            if (not isinstance(profile, dict) or not _DEFAULT.keys() <= profile.keys()
                    or profile.keys() - _DEFAULT.keys() - _AUTH_FIELDS):
                raise ValueError
            return _select(_DEFAULT, profile)
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise ValueError("配置内容无效。请检查配置或执行 video-scout configure --reset。") from None


def _save(profile):
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("配置路径不得为符号链接。")
    temp = tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False)
    tmp_path = Path(temp.name)
    try:
        with temp:
            os.fchmod(temp.fileno(), 0o600)
            json.dump(profile, temp, ensure_ascii=False, indent=2)
        tmp_path.replace(path)
    finally:
        tmp_path.unlink(missing_ok=True)


def add_arguments(parser):
    group = parser.add_argument_group("模型配置（永久设置请用 video-scout configure）")
    for key, help_text in (
        ("model", "回执中的确切模型 ID"), ("provider", "未配置时默认 codex-enterprise，可用 compass 选择已配置的 Compass 网关"),
        ("plan-account", "本次 Codex 企业凭据的本地标签，默认 default"),
        ("gateway", "兼容 OpenAI Responses 的 HTTPS API 根地址"),
        ("rates", "每百万 Token 美元单价，输入,缓存命中,缓存写入,输出"),
    ):
        group.add_argument("--" + key, default=argparse.SUPPRESS, help=help_text)
    auth = group.add_mutually_exclusive_group()
    auth.add_argument("--api-key-env", metavar="NAME", default=argparse.SUPPRESS, help="从指定的环境变量读取密钥")
    auth.add_argument("--api-key-stdin", action="store_true", default=argparse.SUPPRESS,
                      help="从标准输入读取一行密钥，终端输入不回显")
    # Process private paths in this module only, never in a job's argparse namespace.
    def private_path(value):
        if not isinstance(parser, _Parser):
            raise argparse.ArgumentTypeError("请在程序启动时指定 Compass 凭据文件。")
        return _compass_path(value)
    auth.add_argument("--compass-env-file", metavar="PATH", type=private_path, default=argparse.SUPPRESS,
                      help="仅 Compass 可用，运行时读取与 HTTPS 网关匹配的外部 .env 文件")


def _prompt_key(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _interactive(profile):
    if not sys.stdin.isatty():
        raise ValueError("非交互配置请传入参数。查看帮助请用 video-scout configure --help。")
    print("回车沿用当前选项。建议仅保存密钥的环境变量名，直接输入的密钥将以明文保存在权限为 0600 的配置中。")
    choices = {}
    for key, label in (("gateway", "网关"), ("provider", "服务商"), ("model", "模型")):
        default = profile[key]
        if key == "provider" and "gateway" in choices:
            default = profile["provider"] if choices["gateway"] == profile["gateway"] else PROVIDER
        value = input(f"{label} [{default if default and default != MODEL else '必填'}]  ").strip()
        if value:
            choices[key] = _gateway(value) if key == "gateway" else value
    rates = input("每百万 Token 美元价（输入,命中,写入,输出），首次配置或切换模型、网关时必填  ").strip()
    if rates:
        choices["rates"] = rates
    selected = _select(profile, choices)
    if not selected["gateway"]:
        raise ValueError(_SETUP)
    print("当前网关", selected["gateway"])
    name = input("密钥环境变量名，留空可改用不回显输入或保留同一网关的密钥来源  ").strip()
    if name:
        choices["api_key_env"] = name
    else:
        key = _prompt_key("新 API Key，留空沿用同一网关的密钥来源  ")
        if key:
            choices["key"] = key
    return choices


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse errors can otherwise include a pasted credential.
        self.exit(2, "模型配置参数有误。请用 video-scout configure --help 查看可用参数。\n")


def main(argv):
    global _active
    argv = list(argv)
    configure = argv[:1] in (["configure"], ["--configure"])
    parser = _Parser(prog="video-scout configure", add_help=configure, allow_abbrev=False,
                     description="保存启动默认值。推荐 --api-key-env，仅保存变量名。输入的密钥将明文保存到权限 0600 的配置文件。")
    add_arguments(parser)
    if configure:
        argv = argv[1:]
        parser.add_argument("--show", action="store_true", help="显示当前配置，不显示密钥")
        parser.add_argument("--reset", action="store_true", help="恢复未配置状态并清除配置中的密钥")
        parser.add_argument("--use-gateway", action="store_true", help="从企业通道切回此前保存的 API 网关配置")
    if any(x.split("=", 1)[0] in ("--api-key", "--key", "--token") for x in argv):
        parser.exit(2, "请勿在命令行传入密钥。请使用 --api-key-env 或 --api-key-stdin。\n")
    args, remaining = parser.parse_known_args(argv)
    opts = vars(args)
    # Help, replay and demo have no model client. Do not open even a saved
    # private profile, or consume data from stdin, for these commands.
    if not configure and any(x.split("=", 1)[0] in ("--help", "-h", "--demo", "--replay", "--plan-only", "--index-only", "--list-sessions", "--flow")
                             for x in remaining):
        _active = _DEFAULT
        return remaining
    show, reset = opts.pop("show", False), opts.pop("reset", False)
    restore = opts.pop("use_gateway", False)
    if configure and (remaining or ((show or reset or restore) and opts) or sum((show, reset, restore)) > 1):
        parser.error("")
    try:
        current = _DEFAULT if reset else _load()
        if restore:
            if current["provider"] != PLAN:
                raise ValueError("当前未启用持久化的 Codex 企业通道配置。")
            current = current.get("saved_gateway") or _DEFAULT
        if not configure and current is _DEFAULT and opts.keys() <= {"model", "plan_account"}:
            # Offline commands returned above. Never try a gateway if Codex is unavailable.
            opts["provider"] = PLAN
        if opts.get("provider", "").casefold() == "compass":
            # Only restore an explicitly named Compass profile. A different
            # gateway must not donate its endpoint, rates or API key.
            saved = current.get("saved_gateway", current)
            if saved.get("provider", "").casefold() == "compass":
                current = saved
                opts["provider"] = saved["provider"]
            elif "gateway" in opts:
                current = _DEFAULT
            else:
                raise ValueError("尚未配置 Compass。请用 video-scout configure --provider compass 指定网关、模型、费率和密钥来源。")
        if (opts.get("provider",current["provider"]) == PLAN and
                ({"api_key_stdin","api_key_env","compass_env_file","gateway","rates"} & opts.keys())):
            raise ValueError("Codex 企业通道不能同时指定自定义网关、费率或 API Key。")
        if configure and not argv:
            if current["provider"] == PLAN:
                raise ValueError("已选择 Codex 企业通道。可用 --model 更改模型，或 --use-gateway 切回网关。")
            opts = _interactive(current)
        if opts.pop("api_key_stdin", False):
            opts["key"] = (_prompt_key("API Key  ") if sys.stdin.isatty()
                           else sys.stdin.readline(8194).rstrip("\r\n"))
        _active = _select(current, opts)
        if not configure:
            return remaining
        if not show:
            if is_plan():
                saved = {k:_active[k] for k in ("provider","model","plan_account","plan_id")}
                saved["saved_gateway"] = current.get("saved_gateway", current if current["gateway"] else {})
            else:
                saved = {} if reset or _active == _DEFAULT else _active
            _save(saved)
            print("配置已保存至", _path())
        if is_plan():
            print(f"Codex 企业通道 · 账号 {plan_account()} · 模型 {_active['model']}。按企业工作区计量。")
            print("企业权限说明  https://developers.openai.com/codex/enterprise/access-tokens")
            raise SystemExit(0)
        if not _active["gateway"]:
            print(f"默认通道 {PLAN} · 模型 {PLAN_MODEL}。未验证企业授权。可用 --provider compass 选择已配置的 Compass 网关。")
            raise SystemExit(0)
        print(json.dumps(settings(), ensure_ascii=False, indent=2))
        if "api_key_env" in _active:
            print("密钥来源为指定环境变量。")
        elif "compass_env_file" in _active:
            print("密钥来源为外部 Compass 凭据文件，调用时读取并校验网关。")
        elif "key" in _active:
            print("密钥已保存在本机私有配置中。")
        elif _active["gateway"]:
            print("此网关尚未配置密钥。运行时请使用 --api-key-env 或 --api-key-stdin。")
        raise SystemExit(0)
    except (OSError, EOFError, getpass.GetPassWarning):
        parser.exit(2, "无法安全读写配置或读取密钥，请检查当前终端及配置权限。\n")
    except (ValueError, RuntimeError) as e:
        parser.exit(2, str(e) + "\n")
