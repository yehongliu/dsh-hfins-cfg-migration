# -*- coding: utf-8 -*-
"""HFINS（HZERO 平台）多环境登录 / token / API 调用基础库 —— 仅依赖标准库。

> 拷贝自 hsae-suite 技能（2026-11-18 版）并做适配：自检接口从 hsae 换成 hpfm 值集接口。
> 登录逻辑、本地配置格式、token 缓存与 hsae-suite 完全一致，同一份 .hfins/envs.local.json 两边共用。

设计：**技能里不存地址、不存凭据。**
    KNOWN_ENVS  只描述环境"形状"（是否带网关前缀、token 文件名、自检接口、默认登录方式）
    本地配置     存 api_base / host / 账号 / 密码（默认 .hfins/envs.local.json，技能目录之外）
    命令行参数   最高优先级，可用于首次登记

作为库使用::

    import hfins_envs as H
    cfg = H.resolve("206")                        # 没登记会抛 NeedsSetup
    tok = H.token(cfg)
    st, obj = H.call(cfg, "GET", "/hsae/v1/0/post-keys-groups?page=0&size=1")

登录方式（同一套代码按顺序回退）：
    oauth  OAuth 密码授权：POST <api_base>/oauth/oauth/token，Basic client:secret
    form   表单登录：GET/POST <host>/oauth/login → 302 authorize → Location 里的 access_token
    cdp    浏览器 CDP 自动化：仅当前两者都不可用时手工执行，见 references/methods.md

命令行入口是 hfins_token.py（登记 + 换 token）与 hfins_call.py（调接口）。
"""
import base64
import getpass
import http.cookiejar
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:  # Windows 控制台默认 cp936，统一按 UTF-8 输出，避免上层抓到乱码
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) HFINS-Agent"

# ---------------------------------------------------------------------------
# 环境"形状"：**刻意不含任何地址与账号密码**（--selftest 会检查这一点）
# 新环境两种加法：① 跑一次 --base/--user/--pass 自动登记进本地配置；
#                 ② 在这里加一条形状，再到本地配置里补地址账密。
# ---------------------------------------------------------------------------
KNOWN_ENVS = {
    "zhy": {
        "label": "生产环境（无网关，页面 80 / API 8080）",
        "method": "auto",
        "token_file": "hfins_token.json",
        "verify_path": "/hpfm/v1/0/lov-headers?page=0&size=1",
        "note": "端口坑：页面 80 / API 8080。expires_in 实测约 2h（各环境不同，只信响应）。",
    },
    "206": {
        "label": "开发环境（无网关）",
        "method": "auto",
        "token_file": "env206_token.json",
        "verify_path": "/hpfm/v1/0/lov-headers?page=0&size=1",
        "note": "expires_in 实测约 22h（各环境不同，只信响应）。",
    },
    "sld": {
        "label": "DEV 环境（网关前缀 /gtw，仅表单登录）",
        "method": "form",
        "token_file": "sld_token.json",
        "verify_path": "/hpfm/v1/0/lov-headers?page=0&size=1",
        "note": "该形态的 /oauth/oauth/token 不返回 JSON → 必须走表单登录；api_base 要带 /gtw。",
    },
}

REQUIRED = ("api_base", "username", "password")
DEFAULT_VERIFY = "/hpfm/v1/0/lov-headers?page=0&size=1"
CONFIG_README = ("HFINS 登录凭据。纯文本，勿提交进版本库、勿随技能分发。"
                 "由 hfins_token.py 首次登记时写入；可手工增删 environments 下的条目。")

OAUTH_CLIENT_ID = "client"
OAUTH_CLIENT_SECRET = "secret"


class LoginError(RuntimeError):
    """登录失败。hard=True 表示账号密码本身被拒，不要再换方式重试。"""

    def __init__(self, message, hard=False):
        super().__init__(message)
        self.hard = hard


class NeedsSetup(Exception):
    """缺地址或账密：必须由人提供，不能猜。"""

    def __init__(self, name, missing, cfg, reason=""):
        self.name = name
        self.missing = list(missing)
        self.cfg = dict(cfg or {})
        self.cfg.setdefault("name", name)
        self.reason = reason or ("环境 %s 缺少 %s" % (name, "、".join(missing)))
        super().__init__(self.reason)


# ---------------------------------------------------------------- 本地配置（技能外）

def config_path(explicit=None):
    """本地配置文件路径。优先级：--config > $HFINS_ENVS_FILE > 项目 .hfins/ > 用户 ~/.dsh/。"""
    if explicit:
        return os.path.abspath(explicit)
    env_file = os.environ.get("HFINS_ENVS_FILE")
    if env_file:
        return os.path.abspath(env_file)
    project = os.path.join(os.getcwd(), ".hfins", "envs.local.json")
    if os.path.exists(project):
        return os.path.abspath(project)
    user = os.path.join(os.path.expanduser("~"), ".dsh", "hfins-login", "envs.local.json")
    if os.path.exists(user):
        return os.path.abspath(user)
    return os.path.abspath(project)


def load_config(path=None):
    """读本地配置，返回 (environments dict, 实际路径)。文件缺失或损坏不抛异常。"""
    p = config_path(path)
    try:
        # utf-8-sig：PowerShell 5.1 的 Set-Content/重定向会带 BOM，普通 utf-8 解析会失败
        with open(p, encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, p
    except Exception as e:  # noqa: BLE001
        print("[warn] 本地配置 %s 无法解析（%s），按未登记处理" % (p, e), file=sys.stderr)
        return {}, p
    envs = data.get("environments") if isinstance(data, dict) else None
    return (envs if isinstance(envs, dict) else {}), p


def save_config(envs, path=None):
    p = config_path(path)
    parent = os.path.dirname(p)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"_readme": CONFIG_README, "environments": envs}, f, ensure_ascii=False, indent=2)
    return p


def register_env(cfg, path=None):
    """把已跑通的环境写进本地配置（幂等）。返回 (路径, 是否有变化)。

    只存"身份"信息（地址/账号/密码，必要时 label）；形状（method/token_file/verify_path）
    留在 KNOWN_ENVS 里，避免两处漂移。自定义环境名不在形状表里，才把形状一起存。
    """
    name = cfg.get("name")
    if not name or name == "custom":
        return config_path(path), False
    envs, _p = load_config(path)
    entry = {key: cfg[key] for key in REQUIRED if cfg.get(key)}
    if cfg.get("host"):
        entry["host"] = cfg["host"]
    shape = KNOWN_ENVS.get(name)
    if shape is None:
        for key in ("label", "method", "token_file", "verify_path"):
            if cfg.get(key):
                entry[key] = cfg[key]
    elif cfg.get("label") and cfg["label"] != shape.get("label"):
        entry["label"] = cfg["label"]          # 本地给环境起个好认的名字
    if envs.get(name) == entry:
        return config_path(path), False
    envs[name] = entry
    return save_config(envs, path), True


def forget_env(name, path=None):
    envs, p = load_config(path)
    if name not in envs:
        return p, False
    del envs[name]
    save_config(envs, path)
    return p, True


def environments(path=None):
    """KNOWN_ENVS + 本地配置的合并视图；configured 表示地址与账密齐全。"""
    local, _p = load_config(path)
    merged = {}
    for name, shape in KNOWN_ENVS.items():
        entry = {k: v for k, v in shape.items() if v}
        entry["name"] = name
        merged[name] = entry
    for name, entry in local.items():
        cur = merged.setdefault(name, {
            "name": name, "label": name, "method": "auto",
            "token_file": "%s_token.json" % name, "verify_path": DEFAULT_VERIFY,
        })
        cur.update({k: v for k, v in (entry or {}).items() if v not in (None, "")})
        cur["name"] = name
    for cfg in merged.values():
        cfg["configured"] = all(cfg.get(k) for k in REQUIRED)
    return merged


def resolve(env=None, base=None, host=None, username=None, password=None, name=None,
            token_file=None, verify_path=None, config=None):
    """把 --env / 本地配置 / 显式参数合并成配置；缺项抛 NeedsSetup。"""
    key = (env or "").strip().lower()
    known = environments(config)
    # 大小写兜底：登记名带大小写（如 MyEnv-DEV）而查询写法不同时也能找到，
    # 多项目各登记一套环境（项目A-dev、项目B-dev…）时手输名字不用纠结大小写。
    if key and key not in known:
        alias = {entry_name.lower(): entry_name for entry_name in known}
        if key in alias:
            key = alias[key]
    if key and key not in known and not base:
        raise NeedsSetup(key, list(REQUIRED), {"name": key},
                         "环境 %r 未登记，且没有给 --base" % key)
    cfg = dict(known.get(key) or {})
    if name or key:
        cfg["name"] = (name or key)
    if base:
        cfg["api_base"] = base.rstrip("/")
    if host:
        cfg["host"] = host.rstrip("/")
    for field, value in (("username", username), ("password", password),
                         ("token_file", token_file), ("verify_path", verify_path)):
        if value:
            cfg[field] = value
    if not cfg.get("name"):
        cfg["name"] = "custom"
    if not cfg.get("host"):
        cfg["host"] = cfg.get("api_base") or ""
    cfg.setdefault("method", "auto")
    cfg.setdefault("verify_path", DEFAULT_VERIFY)
    cfg.setdefault("token_file", "%s_token.json" % cfg["name"])
    cfg.setdefault("label", cfg["name"])
    missing = [k for k in REQUIRED if not cfg.get(k)]
    if missing:
        raise NeedsSetup(cfg["name"], missing, cfg)
    return cfg


def prompt_missing(err, mask=False):
    """交互式补齐缺项（人工输入），返回补全后的 cfg；不落盘。

    mask=True 时密码用 getpass 不回显（只在真实终端里可靠；拿不到控制台会卡住，
    所以默认走 input()，管道/Agent 传答案也能用）。
    读不到输入（stdin 关闭/管道已空）时抛 EOFError，由调用方转成"给指引并退出"。
    """
    cfg = dict(err.cfg)
    name = cfg.get("name") or "newenv"
    sys.stdout.flush()          # 让提示语与已输出的行保持顺序
    print("", file=sys.stderr)
    print("[首次使用] 环境 %s：%s" % (name, err.reason), file=sys.stderr)
    print("  需要四项（不会存进技能目录）：API Base、前台地址（可空）、账号、密码。", file=sys.stderr)

    def ask(label, secret=False, allow_empty=False):
        while True:
            if secret and mask:
                value = getpass.getpass("  %s: " % label)
            else:
                value = input("  %s: " % label)
            value = (value or "").strip()
            if value or allow_empty:
                return value
            print("  不能为空。", file=sys.stderr)

    if not cfg.get("api_base"):
        cfg["api_base"] = ask("API Base（如 http://10.0.0.5:8080，含网关前缀）").rstrip("/")
    if not cfg.get("host") or cfg.get("host") == cfg.get("api_base"):
        given = ask("前台地址（回车＝同 API Base）", allow_empty=True)
        cfg["host"] = (given or cfg["api_base"]).rstrip("/")
    if not cfg.get("username"):
        cfg["username"] = ask("账号")
    if not cfg.get("password"):
        cfg["password"] = ask("密码（回车提交；要静默输入请加 --mask）", secret=True)
    cfg.setdefault("method", "auto")
    cfg.setdefault("verify_path", DEFAULT_VERIFY)
    cfg.setdefault("token_file", "%s_token.json" % cfg["name"])
    cfg.setdefault("label", cfg["name"])
    cfg["configured"] = True
    return cfg


# --------------------------------------------------------------------------- HTTP

def _opener(jar=None, insecure=False):
    handlers = []
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    if jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(jar))
    return urllib.request.build_opener(*handlers)


def _raw(req, timeout=30, insecure=False):
    """发请求，不因 4xx/5xx 抛异常。返回 (status, headers, body_bytes)。"""
    try:
        with _opener(insecure=insecure).open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except Exception as e:  # noqa: BLE001  DNS/连接/TLS
        raise LoginError("%s: %s" % (type(e).__name__, str(e)[:200]))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """表单登录需要读 302 的 Location，不能自动跟随。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# ------------------------------------------------------------------------ 登录实现

def _oauth_urls(cfg):
    """密码授权端点候选：先网关前缀，再前台根（去重、保序）。"""
    urls = []
    for b in (cfg.get("api_base"), cfg.get("host")):
        if b:
            u = b.rstrip("/") + "/oauth/oauth/token"
            if u not in urls:
                urls.append(u)
    return urls


def _oauth(url, username, password, timeout=30, insecure=False):
    body = urllib.parse.urlencode({
        "grant_type": "password",
        "username": username,
        "password": password,
        "scope": "default",
    }).encode()
    auth = base64.b64encode(("%s:%s" % (OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET)).encode()).decode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Basic " + auth,
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": UA,
    })
    status, _headers, raw = _raw(req, timeout, insecure=insecure)
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001  返回 HTML → 该环境没有这个端点
        raise LoginError("%s 不返回 JSON（%s）：该环境未开放 OAuth 密码授权" % (url, status))
    if isinstance(data, dict) and data.get("access_token"):
        return data
    desc = (data.get("error_description") or data.get("message") or "") if isinstance(data, dict) else ""
    err = (data.get("error") or "") if isinstance(data, dict) else ""
    hard = status in (400, 401) and err in ("invalid_grant", "invalid_request", "unauthorized")
    raise LoginError("%s → HTTP %s %s %s" % (url, status, err, desc[:120]), hard=hard)


def _form_login(host, username, password, timeout=30, insecure=False):
    """表单登录（免验证码环境）：POST /oauth/login → 302 authorize → Location 带 token。"""
    host = (host or "").rstrip("/")
    if not host:
        raise LoginError("表单登录需要前台地址 --host")
    jar = http.cookiejar.CookieJar()   # HZERO 靠会话 cookie 串起 login → authorize
    handlers = [urllib.request.HTTPCookieProcessor(jar), _NoRedirect()]
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    login_url = host + "/oauth/login"
    try:
        opener.open(urllib.request.Request(login_url, headers={"User-Agent": UA}), timeout=timeout)
    except Exception:  # noqa: BLE001  登录页取不到不致命，继续 POST
        pass
    body = urllib.parse.urlencode({"username": username, "password": password}).encode()
    try:
        opener.open(urllib.request.Request(login_url, data=body, method="POST", headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": login_url,
        }), timeout=timeout)
        raise LoginError("表单登录未返回跳转：账号密码可能不正确")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") or ""
        snippet = "" if loc else e.read()[:200].decode("utf-8", "replace")
        if "/oauth/authorize" not in loc:
            hard = "/oauth/login" in loc or e.code in (401, 403)
            raise LoginError("表单登录失败：HTTP %s Location=%s %s" % (e.code, loc[:120], snippet), hard=hard)
    loc2 = ""
    try:
        opener.open(urllib.request.Request(loc, headers={"User-Agent": UA}), timeout=timeout)
        raise LoginError("authorize 未返回跳转（token 可能不再放 URL 里）")
    except urllib.error.HTTPError as e2:
        loc2 = e2.headers.get("Location") or ""
    m = re.search(r"access_token=([^&]+)", loc2) or re.search(r"access_token=([^&]+)", loc)
    if not m:
        raise LoginError("未取到 access_token：Location=%s" % loc2[:160])
    return m.group(1)


def login(cfg, method="auto", timeout=30, insecure=False):
    """登录并返回 {token, source, expires_in, api_base}。method: auto|oauth|form。"""
    method = (method or cfg.get("method") or "auto").lower()
    errors = []
    if method in ("auto", "oauth"):
        for url in _oauth_urls(cfg):
            try:
                data = _oauth(url, cfg["username"], cfg["password"], timeout, insecure)
            except LoginError as e:
                if e.hard:                     # 端点对但账密被拒 → 直接失败，别换方式硬撞
                    raise LoginError("账号或密码被拒绝：%s" % e, hard=True)
                errors.append(str(e))
                continue
            return {"token": data["access_token"], "source": "oauth:" + url,
                    "expires_in": data.get("expires_in"), "api_base": cfg["api_base"],
                    "refresh_token": data.get("refresh_token")}
        if method == "oauth":
            raise LoginError("OAuth 密码授权失败：\n  " + "\n  ".join(errors))
    if method in ("auto", "form"):
        try:
            tok = _form_login(cfg.get("host") or cfg["api_base"], cfg["username"],
                              cfg["password"], timeout, insecure)
        except LoginError as e:
            errors.append("form: %s" % e)
            raise LoginError("登录失败（已尝试：\n  " + "\n  ".join(errors) + "\n)"
                             "\n提示：两者都不可用时改用 CDP 浏览器方式，见 references/methods.md")
        return {"token": tok, "source": "form:" + (cfg.get("host") or cfg["api_base"]),
                "expires_in": None, "api_base": cfg["api_base"]}
    raise LoginError("未知 method %r（auto|oauth|form）" % method)


# ---------------------------------------------------------------------- token 缓存

def default_token_path(cfg):
    """默认缓存路径：$HFINS_TOKEN_DIR > cwd/scripts/ > cwd/。

    $HFINS_TOKEN_DIR 是插件加的：token 不该落在被提交/分发的目录里
    （插件包、技能目录、仓库根），所以由调用方显式指定一个私有目录。
    """
    fname = cfg.get("token_file") or ("%s_token.json" % cfg.get("name", "hfins"))
    token_dir = os.environ.get("HFINS_TOKEN_DIR")
    if token_dir:
        return os.path.join(os.path.abspath(token_dir), fname)
    scripts = os.path.join(os.getcwd(), "scripts")
    return os.path.join(scripts if os.path.isdir(scripts) else os.getcwd(), fname)


def read_cache(cfg, path=None):
    path = path or default_token_path(cfg)
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("token") else None
    except Exception:  # noqa: BLE001
        return None


def save_cache(cfg, data, path=None):
    path = path or default_token_path(cfg)
    payload = {
        "token": data["token"],
        "source": data.get("source"),
        "api_base": data.get("api_base") or cfg["api_base"],
        "env": cfg.get("name"),
        "username": cfg.get("username"),
        "expires_in": data.get("expires_in"),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if data.get("refresh_token"):
        payload["refresh_token"] = data["refresh_token"]
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return path


def token(cfg, force=False, path=None, method="auto", timeout=30, insecure=False):
    """取 token：缓存优先；force/缺缓存时重新登录并写回。"""
    if not force:
        cached = read_cache(cfg, path)
        if cached:
            return cached["token"]
    data = login(cfg, method=method, timeout=timeout, insecure=insecure)
    save_cache(cfg, data, path)
    return data["token"]


# -------------------------------------------------------------------------- 调接口

def call(cfg, method, path, body=None, token_override=None, retry=True,
         timeout=90, insecure=False, path_override=None):
    """调 API。path 相对 api_base（如 /hsae/v1/0/...），也可传 http(s):// 绝对地址。

    返回 (status, obj|text)；obj 是解析后的 JSON。401 自动重登一次后重试。
    """
    if path.startswith("http://") or path.startswith("https://"):
        url = path
    else:
        url = cfg["api_base"].rstrip("/") + "/" + path.lstrip("/")
    headers = {"Authorization": "Bearer " + (token_override or token(
        cfg, path=path_override, insecure=insecure)),
        "Accept": "application/json", "User-Agent": UA}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json;charset=UTF-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        status, _h, raw = _raw(req, timeout, insecure=insecure)
    except LoginError as e:
        return -1, {"transport_error": str(e)}
    if status == 401 and retry:
        token(cfg, force=True, path=path_override, insecure=insecure)
        return call(cfg, method, path, body, None, False, timeout, insecure, path_override)
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except Exception:  # noqa: BLE001
        return status, text


def verify(cfg, path=None, timeout=20, insecure=False):
    """登录后自检：打一个已知可用的只读接口。返回 (status, 摘要文本, 命中路径)。"""
    candidates = [path] if path else [cfg.get("verify_path") or DEFAULT_VERIFY,
                                      "/iam/hzero/v1/menus/tree",
                                      "/hpfm/v1/0/lov-headers?page=0&size=1"]
    last = (-1, "未执行", "")
    for p in candidates:
        status, obj = call(cfg, "GET", p, timeout=timeout, insecure=insecure)
        if status == 200:
            if isinstance(obj, dict):
                if "totalElements" in obj:
                    brief = "totalElements=%s" % obj["totalElements"]
                elif isinstance(obj.get("body"), dict) and "totalElements" in obj["body"]:
                    brief = "totalElements=%s" % obj["body"]["totalElements"]
                else:
                    brief = "keys=" + ",".join(list(obj)[:6])
            else:
                brief = "len=%s" % (len(obj) if hasattr(obj, "__len__") else "?")
            return status, brief, p
        last = (status, str(obj)[:160], p)
    return last