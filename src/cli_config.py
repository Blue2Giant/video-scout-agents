"""Command-line model profile. Only settings() is safe to pass to logs and agents."""
import argparse
import getpass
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
PRICES = {"input": 1.5, "cached": 0.075, "write": 1.875, "output": 7.5}
_DEFAULT = dict(provider=PROVIDER, model=MODEL, gateway=BASE, rates=PRICES)
_active = _DEFAULT
_SETUP = "模型配置未完成。请执行 video-scout configure，设置网关、模型、四档费率和密钥来源。"


def settings():
    """Return a detached, non-secret snapshot, including the selected price table."""
    return {k: _active[k] for k in ("provider", "model", "gateway")} | {"rates": dict(_active["rates"])}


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


def _select(previous, overrides):
    if not overrides:
        return previous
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
    auth = overrides if {"api_key_env", "key"} & overrides.keys() else (previous if same else {})
    if "api_key_env" in auth and "key" in auth:
        raise ValueError("同一配置只能指定一个密钥来源。")
    if "api_key_env" in auth:
        name = auth["api_key_env"]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
            raise ValueError("--api-key-env 应为环境变量名。")
        result["api_key_env"] = name
    elif "key" in auth:
        result["key"] = _secret(auth["key"])
    return result


def api_key():
    """Only a saved or explicit source can supply credentials for this gateway."""
    if not _active["gateway"] or _active["model"] == MODEL:
        raise RuntimeError(_SETUP)
    if "api_key_env" in _active:
        return _secret(os.getenv(_active["api_key_env"]))
    if "key" in _active:
        return _active["key"]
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
            if (not isinstance(profile, dict) or not _DEFAULT.keys() <= profile.keys()
                    or profile.keys() - _DEFAULT.keys() - {"api_key_env", "key"}):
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
        ("model", "网关回执中的确切模型 ID"), ("provider", f"服务商标识，默认 {PROVIDER}"),
        ("gateway", "兼容 OpenAI Responses 的 HTTPS API 根地址"),
        ("rates", "每百万 Token 美元单价，输入,缓存命中,缓存写入,输出"),
    ):
        group.add_argument("--" + key, default=argparse.SUPPRESS, help=help_text)
    auth = group.add_mutually_exclusive_group()
    auth.add_argument("--api-key-env", metavar="NAME", default=argparse.SUPPRESS, help="从指定的环境变量读取密钥")
    auth.add_argument("--api-key-stdin", action="store_true", default=argparse.SUPPRESS,
                      help="从标准输入读取一行密钥，终端输入不回显")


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
    if configure and (remaining or ((show or reset) and opts) or (show and reset)):
        parser.error("")
    try:
        current = _DEFAULT if reset else _load()
        if configure and not argv:
            opts = _interactive(current)
        if opts.pop("api_key_stdin", False):
            opts["key"] = (_prompt_key("API Key  ") if sys.stdin.isatty()
                           else sys.stdin.readline(8194).rstrip("\r\n"))
        _active = _select(current, opts)
        if not configure:
            return remaining
        if not show:
            _save({} if reset else _active)
            print("配置已保存至", _path())
        if not _active["gateway"]:
            print("尚未配置模型。以下费率仅为离线演示示例。真实寻源前请执行 video-scout configure。")
        print(json.dumps(settings(), ensure_ascii=False, indent=2))
        if "api_key_env" in _active:
            print("密钥来源为指定环境变量。")
        elif "key" in _active:
            print("密钥已保存在本机私有配置中。")
        elif _active["gateway"]:
            print("此网关尚未配置密钥。运行时请使用 --api-key-env 或 --api-key-stdin。")
        raise SystemExit(0)
    except (OSError, EOFError, getpass.GetPassWarning):
        parser.exit(2, "无法安全读写配置或读取密钥，请检查当前终端及配置权限。\n")
    except ValueError as e:
        parser.exit(2, str(e) + "\n")
