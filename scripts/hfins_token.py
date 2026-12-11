# -*- coding: utf-8 -*-
"""HFINS 多环境一键取 token（无需浏览器）。

技能里**没有任何地址和账号密码**：首次使用某环境时必须由人提供，登录成功后自动登记到
本地配置文件（默认 .hfins/envs.local.json，技能目录之外），之后一条 --env 即可。

典型用法::

    python hfins_token.py --list                          # 看已登记 / 待登记环境
    python hfins_token.py --env zhy                       # 已登记：直接取 token
    python hfins_token.py --env zhy                       # 未登记：交互终端里会提示输入并登记
    python hfins_token.py --env zhy --base http://10.0.0.5:8080 --host http://10.0.0.5 \
        --user 账号 --pass 密码                           # 非交互登记（Agent 拿到人工答案后这样跑）
    python hfins_token.py --env zhy --check               # 只用缓存 token 验一下是否还有效
    python hfins_token.py --forget zhy                    # 从本地配置里删除该环境

退出码：0 成功；1 登录/自检失败；2 缺信息（需要人工提供地址或账密）。
"""
import argparse
import datetime
import json
import os
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True     # 别在技能目录里生成 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402


def mask(tok):
    return "…".join([tok[:8], tok[-4:]]) if tok and len(tok) > 14 else tok


def mask_user(user):
    if not user:
        return "—"
    return (user[:3] + "…") if len(user) > 4 else user


def expires_at(expires_in, ts=None):
    if not expires_in:
        return ""
    try:
        base = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") if ts else datetime.datetime.now()
        return (base + datetime.timedelta(seconds=int(expires_in))).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return ""


def print_setup_instructions(err, args):
    print("环境      %s" % err.name)
    print("状态      未登记/缺凭据：%s" % err.reason)
    print("")
    print("需要人工提供 4 项，不能猜：API Base、前台地址（可空）、账号、密码。")
    print("两种继续方式：")
    print("  1) 在交互终端里重跑本命令 → 会逐项提示输入，登录成功后自动登记；")
    print("  2) 拿到答案后非交互登记（登录成功才写入本地配置）：")
    print("     python hfins_token.py --env %s --base <API Base> --host <前台地址>" % err.name)
    print("         --user <账号> --pass <密码>")
    print("")
    print("本地配置文件：%s" % H.config_path(args.config))
    print("（纯文本，勿提交版本库；可用 --config 换位置，或设环境变量 HFINS_ENVS_FILE）")


def selftest():
    """离线自检：形状表不含地址/凭据、配置读写与合并语义正确。不联网。"""
    problems = []

    def bad(msg):
        problems.append(msg)

    # 1) 形状表里不该有任何地址/凭据
    ipv4 = __import__("re").compile(r"\b\d{1,3}(\.\d{1,3}){3}\b")
    for name, shape in H.KNOWN_ENVS.items():
        for key in ("api_base", "host", "username", "password"):
            if shape.get(key):
                bad("KNOWN_ENVS[%s] 不应包含 %s（凭据只许放本地配置）" % (name, key))
        for key, value in shape.items():
            if not isinstance(value, str):
                continue
            if "http://" in value or "https://" in value or ipv4.search(value):
                bad("KNOWN_ENVS[%s][%s] 含地址字样：%r" % (name, key, value))
        if shape.get("method", "auto") not in ("auto", "oauth", "form"):
            bad("KNOWN_ENVS[%s] method 非法" % name)
        if not str(shape.get("token_file", "")).endswith(".json"):
            bad("KNOWN_ENVS[%s] token_file 不是 .json" % name)
        if not str(shape.get("verify_path", "")).startswith("/"):
            bad("KNOWN_ENVS[%s] verify_path 必须以 / 开头" % name)
        if not shape.get("label"):
            bad("KNOWN_ENVS[%s] 缺 label" % name)
    files = [s.get("token_file") for s in H.KNOWN_ENVS.values()]
    if len(files) != len(set(files)):
        bad("KNOWN_ENVS 里 token_file 撞车：%s" % files)

    # 2) 配置读写 / 合并 / 覆盖语义（用临时目录，不碰真实配置）
    #    不用 tempfile.mkdtemp：它建的目录是 0700，受限沙箱下连自己都读写不进
    tmp_root = os.path.join(os.getcwd(), ".hfins-selftest-%d" % os.getpid())
    shutil.rmtree(tmp_root, ignore_errors=True)
    os.makedirs(tmp_root)
    try:
        conf = os.path.join(tmp_root, ".hfins", "envs.local.json")
        try:
            envs = H.environments(conf)
            if not all(v.get("configured") is False for v in envs.values()):
                bad("空配置时不应有 configured=True 的环境")
            try:
                H.resolve("zhy", config=conf)
                bad("未登记时 resolve 应当抛 NeedsSetup")
            except H.NeedsSetup:
                pass
            cfg = H.resolve(env="zhy", base="http://127.0.0.1:8080", username="u",
                            password="p", config=conf)
            if cfg["name"] != "zhy" or cfg["token_file"] != H.KNOWN_ENVS["zhy"]["token_file"]:
                bad("显式参数未继承环境形状（token_file/name 不对）")
            path, changed = H.register_env(cfg, conf)
            if not changed or not os.path.exists(path):
                bad("register_env 未写盘")
            again, changed2 = H.register_env(cfg, conf)
            if changed2:
                bad("register_env 不幂等（重复登记仍写盘）")
            merged = H.environments(conf)
            if not merged["zhy"]["configured"] or merged["zhy"]["api_base"] != "http://127.0.0.1:8080":
                bad("登记后 environments() 未反映地址")
            if H.KNOWN_ENVS["zhy"].get("api_base"):
                bad("resolve/登记污染了 KNOWN_ENVS")
            cfg2 = H.resolve(env="zhy", username="override", config=conf)
            if cfg2["username"] != "override":
                bad("命令行参数未覆盖本地配置")
            if H.environments(conf)["zhy"]["username"] != "u":
                bad("覆盖操作写脏了本地配置")
            H.forget_env("zhy", conf)
            if H.environments(conf)["zhy"]["configured"]:
                bad("forget_env 未删除登记")
            # 全新环境名（不在形状表里）也能登记
            cfg3 = H.resolve(env="brandnew", base="http://127.0.0.1:9000", username="x",
                             password="y", config=conf)
            H.register_env(cfg3, conf)
            if "brandnew" not in H.environments(conf):
                bad("自定义环境名未登记")
        except Exception as e:  # noqa: BLE001
            bad("配置往返异常：%s: %s" % (type(e).__name__, e))
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    # 3) token 落点
    try:
        cfg = H.resolve(env="206", base="http://127.0.0.1:8080", username="u", password="p")
        if not H.default_token_path(cfg).endswith("env206_token.json"):
            bad("206 的默认 token 文件名不符")
    except Exception as e:  # noqa: BLE001
        bad("default_token_path 异常：%s" % e)

    if problems:
        for p in problems:
            print("FAIL %s" % p)
        print("自检失败：%d 项。" % len(problems))
        return 1
    print("自检通过：形状表不含地址/凭据、配置读写/合并/覆盖语义正确、token 落点正确。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="HFINS 多环境取 token（首次使用会要求输入地址与账密并登记）")
    ap.add_argument("--env", help="环境名：%s（也可自定义新名字）" % ", ".join(H.KNOWN_ENVS))
    ap.add_argument("--base", help="API Base，如 http://10.0.0.5:8080（含网关前缀）")
    ap.add_argument("--host", help="前台地址，如 http://10.0.0.5（表单登录用；默认同 --base）")
    ap.add_argument("--user", help="账号")
    ap.add_argument("--pass", dest="password", help="密码")
    ap.add_argument("--name", help="登记用的环境名（默认取 --env）")
    ap.add_argument("--config", help="本地配置文件路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--method", default=None, choices=["auto", "oauth", "form"], help="登录方式，默认按环境形状")
    ap.add_argument("--out", help="token 文件路径（默认 cwd/scripts/<token_file>）")
    ap.add_argument("--verify-path", help="自检接口路径")
    ap.add_argument("--force", action="store_true", help="忽略缓存，强制重登")
    ap.add_argument("--check", action="store_true", help="只验缓存 token 是否有效（失效则重登）")
    ap.add_argument("--list", action="store_true", help="列出环境（已登记/待登记）")
    ap.add_argument("--forget", metavar="ENV", help="从本地配置删除某环境")
    ap.add_argument("--mask", action="store_true",
                    help="提示输入时密码不回显（仅限真实终端；管道/Agent 别加）")
    ap.add_argument("--no-input", action="store_true",
                    help="缺信息时不提示输入，直接打印登记指引并退出（脚本/Agent 用）")
    ap.add_argument("--no-remember", action="store_true", help="登录成功后不写入本地配置")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=30, help="登录超时秒数")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    if args.list:
        envs = H.environments(args.config)
        print("%-8s %-40s %-8s %-10s %s" % ("env", "环境形状", "状态", "账号", "API Base"))
        for name, cfg in envs.items():
            print("%-8s %-40s %-8s %-10s %s" % (
                name, cfg.get("label", "")[:38],
                "已登记" if cfg.get("configured") else "待登记",
                mask_user(cfg.get("username")),
                cfg.get("api_base") or "—"))
        print("")
        print("配置文件  %s" % H.config_path(args.config))
        return 0

    if args.forget:
        path, ok = H.forget_env(args.forget, args.config)
        print("已删除    %s（%s）" % (args.forget, path) if ok else "未登记    %s（%s）" % (args.forget, path))
        return 0

    try:
        cfg = H.resolve(env=args.env, base=args.base, host=args.host, username=args.user,
                        password=args.password, name=args.name,
                        verify_path=args.verify_path, config=args.config)
        prompted = False
    except H.NeedsSetup as err:
        if args.no_input:
            print_setup_instructions(err, args)
            return 2
        try:
            cfg = H.prompt_missing(err, mask=args.mask)
            prompted = True
        except (EOFError, OSError):
            print("", file=sys.stdout)
            print("[无法读取输入] 当前不是可交互终端，改为按下面指引登记：", file=sys.stderr)
            print("", file=sys.stderr)
            print_setup_instructions(err, args)
            return 2

    out = args.out or H.default_token_path(cfg)
    method = args.method or cfg.get("method") or "auto"

    print("环境      %s · %s" % (cfg.get("name"), cfg.get("label")))
    print("API Base  %s" % cfg["api_base"])
    if prompted:
        print("登录      首次登记，刚由人工输入地址与账密")

    cached = H.read_cache(cfg, out)
    if not cached and os.path.exists(out):
        print("缓存      %s 存在但无法解析（非本工具格式/空文件）→ 重登并覆盖" % out)
    if args.check:
        if not cached:
            print("缓存      无 → 直接登录")
        else:
            print("缓存      %s（%s 获得）" % (mask(cached["token"]), cached.get("ts", "?")))
            st = H.call(cfg, "GET", cfg.get("verify_path"), token_override=cached["token"],
                        retry=False, insecure=args.insecure)[0]
            if st == 200:
                print("自检      200 缓存 token 仍有效，无需重登")
                return 0
            print("自检      %s 缓存已失效 → 重登" % st)
    elif cached and not args.force:
        print("缓存      %s（%s 获得）→ 命中，未重新登录（--force 强制重登）"
              % (mask(cached["token"]), cached.get("ts", "?")))
        return 0

    try:
        data = H.login(cfg, method=method, timeout=args.timeout, insecure=args.insecure)
    except H.LoginError as e:
        print("失败      %s" % e, file=sys.stderr)
        print("         未写入本地配置（避免把错地址/错密码记下来）", file=sys.stderr)
        return 1
    H.save_cache(cfg, data, out)

    print("登录      %s" % data["source"])
    print("token     %s（%d 字符）" % (mask(data["token"]), len(data["token"])))
    if data.get("expires_in"):
        print("有效期    expires_in=%s s ≈ %.1f h，到期 %s"
              % (data["expires_in"], float(data["expires_in"]) / 3600,
                 expires_at(data["expires_in"])))
    print("已保存    %s" % out)

    if not args.no_remember and cfg.get("name") and cfg["name"] != "custom":
        path, changed = H.register_env(cfg, args.config)
        if changed:
            print("已登记    %s → %s（含明文账密，注意权限）" % (cfg["name"], path))

    status, brief, hit = H.verify(cfg, path=cfg.get("verify_path"), insecure=args.insecure)
    print("自检      %s %s  %s" % (status, brief, hit))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())