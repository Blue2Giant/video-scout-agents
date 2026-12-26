"""Codex Enterprise app-server adapter. No API keys or gateway fallback.

One isolated process per decision. Only app-server's v2 stdio messages cross the
boundary. The CLI owns authentication and workspace controls. The parent owns
tool execution, SQL checkpoints and validation of the single structured reply.
"""
import hashlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

_PROVIDER="openai"
NO_ACCESS="请通过受信任的运行环境提供 CODEX_ACCESS_TOKEN。仅企业 Codex 自动化凭据可用于此通道。"
ENTERPRISE_PLANS={"enterprise","ent26","enterprise_cbp_automation","enterprise_cbp_usage_based"}


class CodexFailure(RuntimeError):
    """Expose only fixed, redacted diagnostics to the scheduler."""
    def __init__(self,code,reason,*,unknown=False,usage=None):
        super().__init__(reason)
        self.code,self.usage,self.pause=code,usage,True
        self.kind="unknown" if unknown and usage is None else "permanent"


def _token():
    token=os.environ.get("CODEX_ACCESS_TOKEN","")
    if not re.fullmatch(r"[!-~]{16,16384}",token) or token.startswith(("sk-","sk_")):
        raise CodexFailure("codex_auth",NO_ACCESS)
    return token


def _fingerprint(label,token):
    # Only the identifier is persisted. Rotation requires a new task, so a
    # checkpoint cannot silently charge another workspace.
    return hashlib.sha256(("video-scout/enterprise/v1\0"+label+"\0"+token).encode()).hexdigest()


def credential_id(label):
    if "CODEX_ACCESS_TOKEN" in os.environ:
        return _fingerprint(label,_token())
    return _local_login(label)


def _account(rpc,label):
    data=rpc.request("account/read",dict(refreshToken=False))
    account=data.get("account") or {}
    plan=account.get("planType")
    email=account.get("email")
    if (data.get("requiresOpenaiAuth") is not True or account.get("type")!="chatgpt"
            or plan not in ENTERPRISE_PLANS or not isinstance(email,str) or not email.strip()):
        raise CodexFailure("codex_auth","未确认官方 Codex CLI 的企业登录。请检查 codex login status 或配置企业访问令牌。")
    return _fingerprint(label,"cli\0"+plan+"\0"+email.strip().casefold())


def _binary():
    path=shutil.which("codex")
    if not path or not os.path.isabs(path):
        raise CodexFailure("codex_cli","找不到官方 Codex CLI。请检查安装及 PATH。")
    return path


def _initialize(rpc):
    rpc.request("initialize",{"clientInfo":{"name":"video_scout","title":"Video Scout","version":"2.9.0"}})
    rpc.send(method="initialized",params={})


def _local_login(label):
    """Query only the official account interface. Do not export credentials or initiate sign-in."""
    try:
        with tempfile.TemporaryDirectory(prefix="scout-auth-") as folder:
            child=_launch(folder,_binary(),None)
            try:
                rpc=_RPC(child,timeout=25)
                _initialize(rpc)
                return _account(rpc,label)
            finally:_stop(child)
    except CodexFailure:
        raise
    except Exception:
        raise CodexFailure("codex_auth","无法确认本机 Codex 企业登录，请检查官方 CLI 与权限。") from None


def check_access(label,expected):
    if credential_id(label)!=expected:
        raise CodexFailure("codex_identity","Codex 企业凭据与本任务不同。请切回原凭据或另建增量任务。")
    return _binary(),_token() if "CODEX_ACCESS_TOKEN" in os.environ else None


def _isolated_options(home):
    # The CLI deep-merges tables, so an empty mcp_servers table alone can
    # still inherit user tools. Disable each configured server for this
    # process only. Never pass its command, env or URL to the subprocess.
    config=Path(home)/"config.toml"
    options=["--enable","skip_host_skill_discovery","-c","notify=[]"]
    if config.is_file():
        with config.open("rb") as file:
            settings=tomllib.load(file)
        for server in settings.get("mcp_servers",{}):
            if not re.fullmatch(r"[a-zA-Z0-9_-]+",server):
                raise CodexFailure("codex_policy","无法安全隔离当前 CLI 的 MCP 配置，请改用独立的 Codex 企业环境。")
            options.extend(["-c",f"mcp_servers.{server}.enabled=false"])
        if settings.get("chatgpt_base_url") or "openai" in settings.get("model_providers",{}):
            raise CodexFailure("codex_policy","本机存在自定义官方服务地址，请使用干净的企业 CLI 配置。")
    return options


def _launch(folder,binary,token):
    env={"PATH":os.environ.get("PATH",os.defpath),"HOME":folder,"CODEX_HOME":folder,
         "TMPDIR":folder,"LANG":"C.UTF-8"}
    args=[binary,"app-server","--listen","stdio://","-c",f'model_provider="{_PROVIDER}"',
          "-c",'web_search="disabled"',"-c",'history.persistence="none"',
          "-c",'project_doc_max_bytes=0',"-c",'mcp_servers={}',"-c",'plugins={}',
          "-c",'analytics.enabled=false',"-c",'otel.exporter="none"',"-c",'developer_instructions=""',
          "-c",'shell_environment_policy.inherit="none"',"-c",'check_for_update_on_startup=false']
    if token is not None:
        env["CODEX_ACCESS_TOKEN"]=token
        args+=["-c",'cli_auth_credentials_store="file"']
    else:
        # The CLI owns the session. Never copy or parse its auth files.
        env["CODEX_HOME"]=str(Path(os.getenv("CODEX_HOME") or Path.home()/".codex").expanduser().resolve())
        args+=_isolated_options(env["CODEX_HOME"])
    for name in ("shell_tool","unified_exec","apps","plugins","hooks","multi_agent","shell_snapshot",
                 "skill_search","sleep_tool","standalone_web_search","image_generation","view_image",
                 "browser_use","in_app_browser","goals","memories","code_mode"):
        args.extend(["--disable",name])
    return subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                            cwd=folder,env=env,start_new_session=True,bufsize=0)


def _stop(child):
    # Also terminate the native child when the installed CLI uses a Node launcher.
    for sig in (signal.SIGTERM,signal.SIGKILL):
        try:os.killpg(child.pid,sig)
        except ProcessLookupError:break
        try:
            child.wait(timeout=1)
            if sig==signal.SIGTERM:
                try:os.killpg(child.pid,signal.SIGKILL)
                except ProcessLookupError:pass
            break
        except subprocess.TimeoutExpired:pass
    child.stdin.close()
    child.stdout.close()
    child.wait(timeout=2)


class _RPC:
    """Bound both directions. No diagnostics ever include raw JSON, paths or stderr."""
    def __init__(self,child,timeout=125):
        self.child=child
        self.deadline=time.monotonic()+timeout
        self.buffer=bytearray()
        self.events=0
        self.id=0
        self.started=False
        os.set_blocking(child.stdin.fileno(),False)

    def wait(self,pipe,mode):
        remaining=self.deadline-time.monotonic()
        with selectors.DefaultSelector() as sel:
            sel.register(pipe,mode)
            if remaining<=0 or not sel.select(remaining):raise TimeoutError

    def send(self,**message):
        packet=memoryview((json.dumps(message,ensure_ascii=False,separators=(",",":"))+"\n").encode())
        if len(packet)>8_000_000:raise ValueError
        while packet:
            self.wait(self.child.stdin,selectors.EVENT_WRITE)
            packet=packet[os.write(self.child.stdin.fileno(),packet):]

    def read(self):
        while b"\n" not in self.buffer:
            self.wait(self.child.stdout,selectors.EVENT_READ)
            chunk=os.read(self.child.stdout.fileno(),65536)
            if not chunk or len(self.buffer)+len(chunk)>8_000_000:raise ValueError
            self.buffer.extend(chunk)
        self.events+=1
        if self.events>20000 or time.monotonic()>self.deadline:raise TimeoutError
        raw,_,self.buffer=self.buffer.partition(b"\n")
        msg=json.loads(raw)
        if "id" in msg and "method" in msg:
            raise CodexFailure("codex_action","Codex 请求额外权限或工具，已停止。",unknown=self.started)
        return msg

    def request(self,method,params):
        self.id+=1
        if method=="turn/start":self.started=True
        self.send(id=self.id,method=method,params=params)
        while True:
            msg=self.read()
            if "id" not in msg:
                if msg.get("method") in {"error","model/rerouted","turn/completed","item/completed"}:
                    raise CodexFailure("codex_order","Codex 回执顺序异常。",unknown=self.started)
                continue
            if msg["id"]!=self.id or msg.get("error") or not isinstance(msg.get("result"),dict):
                raise CodexFailure("codex_rpc","Codex 未接受请求，请检查 CLI 版本、企业权限和模型。",unknown=self.started)
            return msg["result"]


def _usage(value):
    raw=value["total"] # an ephemeral thread has exactly one turn
    i,o,c,w=(raw.get(k,0) for k in ("inputTokens","outputTokens","cachedInputTokens","cacheWriteInputTokens"))
    if (not all(type(v) is int and 0<=v<2**31 for v in (i,o,c,w)) or c+w>i
            or i+o<1 or raw.get("totalTokens")!=i+o or "inputTokens" not in raw or "outputTokens" not in raw):
        raise ValueError
    return SimpleNamespace(input_tokens=i,output_tokens=o,
        input_tokens_details=SimpleNamespace(cached_tokens=c,cache_write_tokens=w))


def _turn(rpc,thread,turn,model,image_count):
    usage=None
    replies={}
    error=None
    confirmed_images=0
    def item_done(item):
        nonlocal confirmed_images
        if item["type"]=="userMessage":
            confirmed_images=sum(x["type"]=="image" for x in item.get("content",[]))
        if item["type"]=="agentMessage" and item.get("phase") in (None,"final_answer"):
            if not isinstance(item.get("text"),str) or replies.get(item["id"],item["text"])!=item["text"]:
                raise ValueError
            replies[item["id"]]=item["text"]
    while True:
        msg=rpc.read()
        method=msg.get("method")
        params=msg.get("params",{})
        if method not in ("item/started","item/completed","turn/completed","thread/tokenUsage/updated","model/rerouted","error"):
            continue
        if params.get("threadId")!=thread:raise ValueError
        if method=="turn/completed":
            done=params["turn"]
            if done["id"]!=turn:raise ValueError
            if done.get("status")!="completed" or done.get("error") or error:
                info=(done.get("error") or error or {}).get("codexErrorInfo")
                if info in ("usageLimitExceeded","sessionBudgetExceeded","rateLimitExceeded"):
                    raise CodexFailure("codex_limit","Codex 企业额度或速率受限，已暂停。请核对工作区用量。",unknown=True,usage=usage)
                if info=="unauthorized":
                    raise CodexFailure("codex_auth","Codex 企业认证失败，请核对权限和令牌。",unknown=True,usage=usage)
                raise CodexFailure("codex_incomplete","Codex 未正常完成本轮，已暂停。",unknown=True,usage=usage)
            for item in done.get("items") or []:item_done(item)
            break
        if params.get("turnId")!=turn:raise ValueError
        if method=="error":
            if not params.get("willRetry"):error=params["error"]
        elif method=="thread/tokenUsage/updated":
            if params.get("tokenUsage",{}).get("total",{}).get("totalTokens")!=0:
                usage=_usage(params["tokenUsage"])
        elif method=="model/rerouted":
            raise CodexFailure("model_mismatch","Codex 通知模型已切换，本次不采纳。",unknown=True,usage=usage)
        else:
            item=params["item"]
            if item["type"] not in ("userMessage","agentMessage","reasoning","plan"):
                raise CodexFailure("codex_action","本次出现额外工具或操作，已暂停。",unknown=True,usage=usage)
            if method=="item/completed":item_done(item)
    if usage is None:
        raise CodexFailure("missing_usage","Codex 未提供完整用量，保留预留并暂停。",unknown=True)
    if confirmed_images!=image_count:
        raise CodexFailure("codex_image","Codex 事件中的图片数不符，暂停复审。",usage=usage)
    if len(replies)!=1:
        raise CodexFailure("codex_shape","未取得唯一的 Codex 结构化决策。",usage=usage)
    # A typed final answer is not an executed tool. Normalize the result so
    # existing role schemas, row-ID checks and the meter stay authoritative.
    call=SimpleNamespace(type="function_call",name="final_answer",call_id=turn,status="completed",
                         arguments=next(iter(replies.values())))
    return SimpleNamespace(model=model,status="completed",usage=usage,output=[call])


def _decision(rpc,folder,model,messages,schema,local=None):
    _initialize(rpc)
    if local and _account(rpc,local[0])!=local[1]:
        raise CodexFailure("codex_identity","当前 CLI 企业身份发生变化，未发送模型请求。")
    instructions=["仅输出符合指定结构的 JSON，不调用工具，不读取文件，不采取其他操作。"]
    inputs=[]
    for msg in messages:
        data=msg["content"]
        if msg["role"] in ("system","developer"):
            instructions.append(data.replace("只调用一次 final_answer","返回一次 JSON").replace("只调一次final_answer","只输出 JSON"))
        elif isinstance(data,str):
            inputs.append({"type":"text","text":data})
        else:
            for part in data:
                if part["type"]!="input_image" or not re.fullmatch(r"data:image/(jpeg|png);base64,[A-Za-z0-9+/=]+",part["image_url"]):
                    raise ValueError
                # CLI 0.164 accepts "low" in its schema but drops the image at runtime.
                inputs.append({"type":"image","url":part["image_url"]})
    start=rpc.request("thread/start",dict(cwd=folder,ephemeral=True,model=model,modelProvider=_PROVIDER,
                approvalPolicy="never",sandbox="read-only",baseInstructions="\n".join(instructions)))
    if start["model"]!=model or start["modelProvider"]!=_PROVIDER:
        raise CodexFailure("model_mismatch","Codex 返回的线程模型或服务商与配置不一致。")
    sandbox=start["sandbox"]
    if start["approvalPolicy"]!="never" or sandbox["type"]!="readOnly" or sandbox.get("networkAccess",False):
        raise CodexFailure("codex_policy","Codex 未确认只读且禁止工具联网的执行环境。")
    thread=start["thread"]["id"]
    response=rpc.request("turn/start",dict(threadId=thread,input=inputs,outputSchema=schema,
                                          serviceTierForTurn="default",effort="low"))
    return _turn(rpc,thread,response["turn"]["id"],start["model"],sum(x["type"]=="image" for x in inputs))


class CodexClient:
    def __init__(self,account,plan_id):
        self.account,self.plan_id=account,plan_id
        self.halted=threading.Event()

    def close(self):
        self.halted.set()

    def infer(self,model,messages,tool):
        if self.halted.is_set():
            raise CodexFailure("codex_stopped","企业通道已暂停，未发出新请求。")
        rpc=None
        try:
            if "CODEX_ACCESS_TOKEN" in os.environ:
                binary,token=check_access(self.account,self.plan_id)
            else:
                binary,token=_binary(),None
            with tempfile.TemporaryDirectory(prefix="scout-codex-") as folder:
                child=_launch(folder,binary,token)
                try:
                    rpc=_RPC(child)
                    local=(self.account,self.plan_id) if token is None else None
                    return _decision(rpc,folder,model,messages,tool["parameters"],local)
                finally:_stop(child)
        except CodexFailure:
            self.halted.set()
            raise
        except Exception:
            self.halted.set()
            raise CodexFailure("codex_transport","Codex 本地进程中断或协议不兼容，已暂停。",
                               unknown=bool(rpc and rpc.started)) from None
