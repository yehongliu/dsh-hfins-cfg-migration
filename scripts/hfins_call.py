# -*- coding: utf-8 -*-
"""HFINS 接口调用小工具：token 自动取/自动重登，省掉手拼 Authorization。

环境必须先在 hfins_token.py 里登记（技能里不含任何地址与账号密码）。

典型用法::

    python hfins_call.py --env zhy GET "/hpfm/v1/0/lov-headers?page=0&size=2"
    python hfins_call.py --env 206 GET /iam/hzero/v1/menus/tree --save .tmp/menus.json
    python hfins_call.py --env sld GET "/hpfm/v1/0/lov-headers?page=0&size=2"   # /gtw 已在 api_base 里
    python hfins_call.py --env 206 POST /hpfm/v1/0/lov-values --body-file .tmp/body.json

path 相对 API Base；也可直接给绝对 URL。写操作用 --body-file（PowerShell 传引号容易出错）。
退出码：0 HTTP 2xx；1 非 2xx；2 环境未登记（先跑 hfins_token.py）。
"""
import argparse
import json
import os
import sys

sys.dont_write_bytecode = True     # 别在技能目录里生成 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402


def truncate(text, limit):
    return text if len(text) <= limit else text[:limit] + "\n…（截断，共 %d 字符；用 --full 或 --save 看全文）" % len(text)


def main(argv=None):
    ap = argparse.ArgumentParser(description="HFINS 接口调用（自动登录取 token、401 自动重登）")
    ap.add_argument("--env", help="环境名：%s" % ", ".join(H.KNOWN_ENVS))
    ap.add_argument("--config", help="本地配置文件路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--base", help="临时覆盖 API Base（一般不需要）")
    ap.add_argument("method", help="GET / POST / PUT / DELETE / PATCH")
    ap.add_argument("path", help="接口路径（相对 API Base）或绝对 URL")
    ap.add_argument("--body", help="JSON 请求体（内联，注意 shell 引号）")
    ap.add_argument("--body-file", help="从文件读 JSON 请求体（推荐）")
    ap.add_argument("--save", help="把响应原文写入文件")
    ap.add_argument("--full", action="store_true", help="完整打印响应（默认截断 4000 字符）")
    ap.add_argument("--limit", type=int, default=4000, help="截断字符数，默认 4000")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验")
    ap.add_argument("--timeout", type=int, default=90, help="请求超时秒数")
    args = ap.parse_args(argv)

    try:
        cfg = H.resolve(env=args.env, base=args.base, config=args.config)
    except H.NeedsSetup as err:
        print("环境 %s 未登记：%s" % (err.name, err.reason), file=sys.stderr)
        print("先登记再调用（会要求人工输入地址与账密，成功后自动记住）：", file=sys.stderr)
        print("  python hfins_token.py --env %s" % err.name, file=sys.stderr)
        print("本地配置文件：%s" % H.config_path(args.config), file=sys.stderr)
        return 2

    body = None
    if args.body_file:
        with open(args.body_file, encoding="utf-8-sig") as f:   # 容忍 PowerShell 写的 BOM
            body = json.load(f)
    elif args.body:
        body = json.loads(args.body)

    status, obj = H.call(cfg, args.method.upper(), args.path, body=body,
                         timeout=args.timeout, insecure=args.insecure)
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1)
    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            f.write(text)
        print("%s %s → HTTP %s，已保存 %s" % (args.method.upper(), args.path, status, args.save))
        if not args.full:
            print(truncate(text, 600))
        return 0 if 200 <= status < 300 else 1
    print("HTTP %s" % status)
    print(text if args.full else truncate(text, args.limit))
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    sys.exit(main())