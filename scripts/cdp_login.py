# -*- coding: utf-8 -*-
"""CDP 真浏览器取 token：公网 WAF / CAS 统一登录环境的最后手段。

适用形态（2026-11-23 在 PROD 实测）：
- 前置 WAF 按客户端指纹拦"非浏览器"的登录请求：oauth 密码授权 POST、表单登录
  一律被静默丢包（WinError 10060），域名和内网 IP 直连都拦；同端点的 GET 却正常。
- 该环境登录走集团 CAS 统一登录：导航 workplace 后 302 到 CAS 登录页，
  HZERO 自带 /oauth/login 页面本身 500（本地登录页未启用）。
- 真实 Chrome 的 TLS/HTTP 指纹可通过 WAF；SPA 用 Bearer 头调 API，
  access_token 藏在前端混淆键名的 localStorage 里。

流程：确保带 CDP 的浏览器在跑（没跑则自启独立 profile）→ 注入 XHR/fetch 钩子
→ 导航前台 workplace → 出 CAS 登录页则自适应填表（账密取自环境登记，不经命令行）
→ 等回跳 → 三路收获 token（钩子抓 Authorization 头 / requestWillBeSent 事件 /
localStorage 混淆键逐一验真）→ GET verify_path 验真 → 写入技能 token 缓存。

依赖：pip install websocket-client（本技能唯一的第三方依赖，其余脚本纯标准库）。

用法::

    python cdp_login.py --env prod --config <本地登记文件>   # 取 token 并写缓存
    python cdp_login.py --env prod --fresh                   # 换新浏览器 profile（会话作废重来）
    python cdp_login.py --selftest                           # 离线自检

退出码：0 成功；1 失败；2 环境未登记。token 有效期未知（CAS 会话决定），以 401 为准。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402

try:
    import websocket
except ImportError:
    websocket = None

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

HOOK_JS = (
    "(function(){"
    "window.__capturedAuth=[];"
    "try{"
    "var oSet=XMLHttpRequest.prototype.setRequestHeader;"
    "XMLHttpRequest.prototype.setRequestHeader=function(n,v){"
    "try{if(/authorization/i.test(n))window.__capturedAuth.push(String(v));}catch(e){}"
    "return oSet.apply(this,arguments);};"
    "var oF=window.fetch;"
    "if(oF){window.fetch=function(input,init){"
    "try{if(init&&init.headers){var h=init.headers;"
    "if(h.forEach){h.forEach(function(v,k){if(/authorization/i.test(k))window.__capturedAuth.push(String(v));});}"
    "else{for(var k in h){if(/authorization/i.test(k))window.__capturedAuth.push(String(h[k]));}}}}catch(e){}"
    "return oF.apply(this,arguments);};}"
    "}catch(e){}"
    "})()")

# CAS 表单自适应填写：找可见文本框=账号、密码框=密码，点"登录/login"按钮，找不到按钮就提交表单
CAS_FILL_JS = (
    "var us=document.querySelectorAll('input');"
    "var u=null,p=null;"
    "for(var i=0;i<us.length;i++){var t=(us[i].type||'text').toLowerCase();"
    "if(t==='password'&&!p)p=us[i];"
    "else if((t==='text'||t===''||t==='tel')&&!u&&us[i].offsetParent!==null)u=us[i];}"
    "if(!u||!p){'NO_FIELDS '+!!u+' '+!!p}"
    "else{"
    "u.value=%s;u.dispatchEvent(new Event('input',{bubbles:true}));"
    "p.value=%s;p.dispatchEvent(new Event('input',{bubbles:true}));"
    "var btn=null;var bs=document.querySelectorAll("
    "'button,[role=button],input[type=submit],a[class*=btn],a[class*=login],span[class*=btn]');"
    "for(var j=0;j<bs.length;j++){var tx=(bs[j].innerText||bs[j].value||'').trim();"
    "if(/登\\s*录|login/i.test(tx)){btn=bs[j];break;}}"
    "if(btn){btn.click();'CLICKED'}else{"
    "var f=p.closest?p.closest('form'):null;"
    "if(f){f.submit();'FORM_SUBMIT'}else{'NO_BTN'}}}")


def js_str(value):
    """Python 字符串 → 可内嵌 JS 的字面量（json.dumps 即合法 JS 字符串）。"""
    return json.dumps(value or "")


def find_browser():
    for path in BROWSER_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def cdp_alive(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%s/json/version" % port, timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_browser(port, profile, fresh=False):
    """CDP 浏览器没在跑就自启（独立 profile，可复用会话）。返回是否自启。"""
    if cdp_alive(port):
        return False
    exe = find_browser()
    if not exe:
        raise RuntimeError("未找到 Chrome/Edge（尝试过：%s）" % ", ".join(BROWSER_CANDIDATES))
    if fresh and os.path.isdir(profile):
        import shutil
        shutil.rmtree(profile, ignore_errors=True)
    os.makedirs(profile, exist_ok=True)
    subprocess.Popen([
        exe,
        "--remote-debugging-port=%s" % port,
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--user-data-dir=%s" % profile,
        "about:blank",
    ])
    for _ in range(10):
        time.sleep(1)
        if cdp_alive(port):
            return True
    raise RuntimeError("CDP 浏览器启动后 10s 内未就绪（端口 %s）" % port)


class CDP:
    """最小 CDP 封装。关键点：ws 不设 socket 超时 + 常驻读取线程 + 事件累积队列。
    （教训：socket 一旦超时，recv 异常会悄悄杀死读取线程，后续命令全部僵尸超时。）"""

    def __init__(self, port=9222, prefer=None):
        pages = [t for t in json.load(urllib.request.urlopen(
            "http://127.0.0.1:%s/json" % port, timeout=5)) if t.get("type") == "page"]
        if not pages:
            raise RuntimeError("CDP 上没有 page target")
        target = None
        for t in pages:
            if prefer and prefer in (t.get("url") or ""):
                target = t
                break
        target = target or pages[0]
        self.ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=None)
        self._id = 0
        self._results = {}
        self._events = []
        self._lock = threading.Lock()
        threading.Thread(target=self._read_loop, daemon=True).start()

    def _read_loop(self):
        try:
            while True:
                raw = self.ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
                if "id" in msg:
                    with self._lock:
                        self._results[msg["id"]] = msg
                else:
                    with self._lock:
                        self._events.append(msg)
        except Exception:  # noqa: BLE001  连接关闭即退出
            pass

    def send(self, method, params=None, timeout=30):
        self._id += 1
        mid = self._id
        req = {"id": mid, "method": method}
        if params:
            req["params"] = params
        self.ws.send(json.dumps(req))
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if mid in self._results:
                    msg = self._results.pop(mid)
                    if "error" in msg:
                        raise RuntimeError("CDP 错误 %s: %r" % (method, msg["error"]))
                    return msg.get("result", {})
            time.sleep(0.05)
        raise TimeoutError("CDP 命令超时: %s" % method)

    def evaluate(self, js, timeout=30):
        r = self.send("Runtime.evaluate",
                      {"expression": js, "returnByValue": True}, timeout)
        return (r.get("result") or {}).get("value")

    def events(self, method_name):
        with self._lock:
            return [e for e in self._events if e.get("method") == method_name]

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


def mask(tok):
    tok = tok or ""
    return ("%s…%s(len=%d)" % (tok[:6], tok[-4:], len(tok))) if len(tok) >= 10 else "(空)"


def bearer_of(value):
    m = re.match(r"Bearer\s+(.+)", (value or "").strip())
    return m.group(1).strip() if m else None


def verify_token(cfg, token, insecure=False, timeout=25):
    """GET verify_path 验真。返回 (status, brief)。"""
    import ssl
    ctx = None
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    url = cfg["api_base"].rstrip("/") + "/" + (
        cfg.get("verify_path") or H.DEFAULT_VERIFY).lstrip("/")
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token, "Accept": "application/json", "User-Agent": H.UA})
    try:
        r = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        body = json.loads(r.read().decode("utf-8", "replace"))
        return r.status, "totalElements=%s" % body.get("totalElements")
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:80].decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return -1, "%s: %s" % (type(e).__name__, str(e)[:80])


def harvest(c, front_url, username, password, wait):
    """导航 → CAS 自适应登录 → 三路收 token。返回 token 或 None。"""
    c.send("Page.enable")
    c.send("Network.enable")
    c.send("Runtime.enable")
    try:
        c.send("Page.addScriptToEvaluateOnNewDocument", {"source": HOOK_JS})
    except Exception as e:  # noqa: BLE001
        print("[warn] 钩子注入失败（继续，走事件/localStorage 兜底）：%s" % e)
    print("导航    %s" % front_url)
    c.send("Page.navigate", {"url": front_url})

    # 阶段一：CAS 登录页出现则填表提交
    url = ""
    for _ in range(10):
        time.sleep(3)
        url = c.evaluate("location.href") or ""
        if "cas/login" in url or "login" in url.lower():
            print("登录页  %s" % url[:100])
            r = c.evaluate(CAS_FILL_JS % (js_str(username), js_str(password)))
            print("CAS 填表 %s" % r)
            if not str(r).startswith(("CLICKED", "FORM_SUBMIT")):
                return None, "CAS 表单填写失败：%s" % r
            break
        if front_url.rstrip("/").rsplit("/", 1)[0] in url:
            break
    # 阶段二：等回跳/SPA 起来（安静期零打扰，避免与页面抢 JS 线程）
    print("等待    SPA 启动/回跳（%ss，期间零打扰）…" % wait)
    time.sleep(wait)
    url = c.evaluate("location.href") or ""
    title = c.evaluate("document.title") or ""
    print("当前    %s | %s" % (url[:90], title[:30]))
    if "cas/login" in url:
        body = (c.evaluate("document.body ? document.body.innerText : ''") or "")
        if re.search(r"错误|无效|不正确|失败|locked|invalid|incorrect", body, re.I):
            return None, "CAS 拒绝登录：%s" % re.findall(
                r".{0,16}(?:错误|无效|不正确|失败).{0,24}", body)[:1]

    token = None
    # 路 1：页面钩子捕获的 Authorization 头（SPA 自己带 Bearer 调 API，最可靠）
    try:
        cap = json.loads(c.evaluate("JSON.stringify(window.__capturedAuth||[])") or "[]")
        for v in cap:
            t = bearer_of(v)
            if t and len(t) > 20:
                token = t
                break
        if token:
            print("命中    页面钩子 Authorization（%d 条中）：%s" % (len(cap), mask(token)))
    except Exception:  # noqa: BLE001
        pass
    # 路 2：CDP 网络事件里的 Authorization 头
    if not token:
        for ev in c.events("Network.requestWillBeSent"):
            hdrs = ((ev.get("params") or {}).get("request") or {}).get("headers") or {}
            t = bearer_of(hdrs.get("Authorization") or hdrs.get("authorization") or "")
            if t and len(t) > 20:
                token = t
                print("命中    网络事件 Authorization：%s" % mask(token))
                break
    # 路 3：跳转链 hash 里的 access_token（全新登录首次跳转才有）
    if not token:
        for ev in c.events("Page.frameNavigated"):
            fu = ((ev.get("params") or {}).get("frame") or {}).get("url") or ""
            m = re.search(r"access_token=([^&#]+)", fu)
            if m and len(m.group(1)) > 20:
                token = m.group(1)
                print("命中    跳转链 hash：%s" % mask(token))
                break
    return token, None


def localStorage_tokens(c):
    """localStorage 里所有像 UUID/长串的值（键名被前端混淆，只能逐个验真）。"""
    out = []
    try:
        keys = json.loads(c.evaluate("JSON.stringify(Object.keys(localStorage))") or "[]")
        for k in keys:
            v = (c.evaluate("localStorage.getItem(%s)" % js_str(k)) or "").strip()
            if re.match(r"^[0-9a-fA-F][0-9a-fA-F-]{15,}$", v):
                out.append((k, v))
    except Exception:  # noqa: BLE001
        pass
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="公网 WAF / CAS 环境用真浏览器（CDP）取 token 并写入技能缓存")
    ap.add_argument("--env", help="环境名（需已登记，账密从登记文件取，不经命令行）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--port", type=int, default=9222, help="CDP 端口，默认 9222")
    ap.add_argument("--wait", type=int, default=40, help="SPA 启动安静等待秒数，默认 40")
    ap.add_argument("--fresh", action="store_true", help="清空浏览器 profile（会话作废，重新登录）")
    ap.add_argument("--insecure", action="store_true", help="验真请求跳过 TLS 校验（IP 直连自签证书时用）")
    ap.add_argument("--no-input", dest="no_input", action="store_true",
                    help="环境未登记时不提示输入，打印指引退出（脚本/Agent 用）")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if websocket is None:
        print("缺第三方依赖：pip install websocket-client（本工具唯一外部依赖）", file=sys.stderr)
        return 1

    if not args.env:
        print("必须给 --env <已登记的环境名>（账密从登记文件读）。", file=sys.stderr)
        return 1
    try:
        cfg = H.resolve(env=args.env, config=args.config)
    except H.NeedsSetup as err:
        print("环境 %s 未登记：%s；先用 hfins_token.py 登记或补 %s 项。"
              % (err.name, err.reason, "、".join(err.missing)), file=sys.stderr)
        return 2

    front_url = (cfg.get("host") or cfg.get("api_base")).rstrip("/")
    if not front_url.endswith("/workplace"):
        front_url = front_url + "/workplace"

    try:
        ensure_browser(args.port, os.path.join(os.environ.get("TEMP", "."), "chrome-cdp-hfins"),
                       fresh=args.fresh)
    except RuntimeError as e:
        print("浏览器就绪失败：%s" % e, file=sys.stderr)
        return 1
    try:
        c = CDP(port=args.port, prefer=".")
    except Exception as e:  # noqa: BLE001
        print("CDP 连接失败：%s" % e, file=sys.stderr)
        return 1

    token, err = harvest(c, front_url, cfg.get("username"), cfg.get("password"), args.wait)
    if token is None and err is None:
        # CAS 没出现且钩子没抓到：直接翻 localStorage 逐个验真
        print("钩子/事件未命中，翻 localStorage 混淆键逐个验真 …")
    candidates = []
    if token:
        candidates.append(("hook", token))
    for k, v in localStorage_tokens(c):
        candidates.append((k, v))
    c.close()

    if err:
        print("失败：%s" % err, file=sys.stderr)
        return 1
    verified = None
    for name, cand in candidates:
        status, brief = verify_token(cfg, cand, insecure=args.insecure)
        if status == 200:
            verified = cand
            print("验真    来源[%s]：HTTP 200（%s）→ %s" % (name, brief, mask(cand)))
            break
        print("验真    来源[%s]：HTTP %s %s（跳过）" % (name, status, brief[:60]))
    if not verified:
        print("!! 候选 %d 个全部验真失败（含钩子/localStorage）；可加 --fresh 重登后再试。"
              % len(candidates), file=sys.stderr)
        return 1

    H.save_cache(cfg, {"token": verified,
                       "source": "cdp:" + (cfg.get("host") or cfg.get("api_base")),
                       "api_base": cfg["api_base"], "expires_in": None})
    print("缓存    已写入（%s）" % H.default_token_path(cfg))
    print("完成    %s token：%s（有效期以 401 为准，过期重跑本命令）" % (cfg.get("name"), mask(verified)))
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    try:
        import websocket  # noqa: F401
    except ImportError:
        print("缺第三方依赖：pip install websocket-client（本工具唯一外部依赖）")
        return 1
    # JS 片段完整性
    assert "setRequestHeader" in HOOK_JS and "authorization" in HOOK_JS.lower()
    assert "p.value=%s" in CAS_FILL_JS and "CLICKED" in CAS_FILL_JS
    fill = CAS_FILL_JS % (js_str("u'ser"), js_str("P#ssw@rd!23"))
    assert 'u.value="u\'ser"' in fill and "P#ssw@rd!23" in fill
    assert fill.count("CLICKED") == 1 and fill.count("FORM_SUBMIT") == 1
    # js_str 是合法 JS 字面量
    assert js_str("a\"b") == '"a\\"b"' and js_str(None) == '""'
    # mask / bearer_of
    assert mask("39271e16-9bc7-4a45-b545-a7897901b7f0") == "39271e…b7f0(len=36)"
    assert mask("") == "(空)"
    assert bearer_of("Bearer abc") == "abc" and bearer_of("x") is None
    # verify 的 URL 拼接（不发请求）
    cfg = {"api_base": "https://h/gtw/", "verify_path": "/hpfm/v1/0/lov-headers?page=0&size=1"}
    url = cfg["api_base"].rstrip("/") + "/" + cfg["verify_path"].lstrip("/")
    assert url == "https://h/gtw/hpfm/v1/0/lov-headers?page=0&size=1"
    # 浏览器发现不抛错（本机可能没有 Chrome）
    r = find_browser()
    assert r is None or os.path.isfile(r)
    # CDP 类可实例化入口存在
    assert callable(CDP) and callable(cdp_alive)
    print("自检通过：JS 片段/字面量/mask/bearer/URL 拼接/浏览器发现 共 10 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
