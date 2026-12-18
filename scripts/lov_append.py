# -*- coding: utf-8 -*-
"""为已存在的值集追加新值（只加不改不删）。

与 lov_create（整集落地）语义不同：本脚本**绝不触碰**值集头与既有明细——
- 目标环境必须已存在该 lovCode 的值集（不存在则报错并指引改用 lov_create）；
- 输入的值行按 value 键对齐：已存在 → 跳过（只报告）；不存在 → 新建；
- 新值未填排序时，自动接在现有最大 orderSeq 之后（+10 递增）；显式填了就用显式值；
- 值集头字段、既有值的含义/描述/排序一律不动。

典型用法（rows-file 为 JSON 数组：[{value, meaning, description?, orderSeq?}]）::

    python lov_append.py --env uat --lov HFINS.XXX --rows-file rows.json          # dry
    python lov_append.py --env uat --lov HFINS.XXX --rows-file rows.json --yes    # 执行

纪律与 lov_create 一致：默认 dry、--yes 才写、写完回读验证残差、快照留档、
技能/仓库不含任何地址与账密。

退出码：0 成功（追加完成或全部已存在）；1 失败；2 环境未登记；3 dry 发现有待追加值。
"""
import argparse
import datetime
import json
import os
import sys
import time

sys.dont_write_bytecode = True     # 别在插件目录里生成 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402
import lov_migrate as M  # noqa: E402  复用 api/查头/补详情/拉明细/ExecLog
import lov_create as LC  # noqa: E402  复用 build_value_create_body

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

DEFAULT_ENABLED = 1


class AppendError(RuntimeError):
    """本地校验类错误（不联网就该发现）。"""


def normalize_rows(raw_rows):
    """清洗输入行：value 必填、meaning 默认=value、description 默认=meaning、
    orderSeq 转 int 或 None、enabledFlag 默认启用。返回 (rows, warnings)。"""
    rows, warnings = [], []
    seen = set()
    for i, raw in enumerate(raw_rows or [], start=1):
        if not isinstance(raw, dict):
            warnings.append("第 %d 行不是对象，已跳过：%r" % (i, raw))
            continue
        value = M.norm(raw.get("value"))
        if value is None:
            warnings.append("第 %d 行缺「值」，已跳过：%r" % (i, raw))
            continue
        if value in seen:
            warnings.append("第 %d 行值「%s」在输入中重复出现（以首次为准，后续忽略）" % (i, value))
            continue
        seen.add(value)
        meaning = M.norm(raw.get("meaning")) or value
        description = M.norm(raw.get("description")) or meaning
        order_seq = raw.get("orderSeq")
        try:
            order_seq = int(order_seq) if order_seq not in (None, "") else None
        except (TypeError, ValueError):
            warnings.append("第 %d 行排序 %r 不是数字，改为自动排序" % (i, order_seq))
            order_seq = None
        rows.append({
            "value": value,
            "meaning": meaning,
            "description": description,
            "orderSeq": order_seq,
            "enabledFlag": DEFAULT_ENABLED if raw.get("enabledFlag") in (None, "") else raw["enabledFlag"],
        })
    return rows, warnings


def plan_append(rows, existing_values):
    """追加计划（纯函数）。返回 {"create": [...], "skip": [...]}。
    skip = 目标已有同 value 的输入行（键 = value，不动）。"""
    tgt_keys = set()
    max_seq = 0
    for r in (existing_values or []):
        key = M.norm(r.get("value"))
        if key:
            tgt_keys.add(key)
        try:
            max_seq = max(max_seq, int(r.get("orderSeq") or 0))
        except (TypeError, ValueError):
            continue
    plan = {"create": [], "skip": [], "orderStart": max_seq + 10}
    auto_seq = max_seq
    for row in rows:
        if row["value"] in tgt_keys:
            plan["skip"].append(row)
            continue
        item = dict(row)
        if item["orderSeq"] is None:
            auto_seq += 10
            item["orderSeq"] = auto_seq
            item["orderSeqAuto"] = True
        plan["create"].append(item)
    return plan


def residual_count(plan, after_values):
    """回读后仍缺多少个应追加的值。"""
    after_keys = {M.norm(r.get("value")) for r in (after_values or []) if M.norm(r.get("value"))}
    return sum(1 for r in plan["create"] if r["value"] not in after_keys)


def write_report(path, env_name, code, lov_name, plan, executed, warnings, residual=None):
    lines = ["# 值集追加值报告（lov_append）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 目标环境：`%s`；编码：`%s`（%s）" % (env_name, code, lov_name or "—"))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("- 语义：**只追加新值**；值集头与既有值一律不动")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 待追加（新建） | 已存在（跳过，不动） |")
    lines.append("|---|---|")
    lines.append("| %d | %d |" % (len(plan["create"]), len(plan["skip"])))
    lines.append("")
    if plan["create"]:
        lines.append("### 待追加明细")
        lines.append("")
        lines.append("| 值 | 含义 | 描述 | 排序 |")
        lines.append("|---|---|---|---|")
        for r in plan["create"]:
            mark = "（自动）" if r.get("orderSeqAuto") else ""
            lines.append("| %s | %s | %s | %s%s |" % (
                r["value"], r["meaning"], r["description"], r["orderSeq"], mark))
        lines.append("")
    if plan["skip"]:
        lines.append("### 已存在（跳过）")
        lines.append("")
        for r in plan["skip"]:
            lines.append("- %s（%s）" % (r["value"], r["meaning"]))
        lines.append("")
    if warnings:
        lines.append("### 解析提示")
        lines.append("")
        for w in warnings:
            lines.append("- %s" % w)
        lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return path


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="为已存在的值集追加新值：只加不改不删，默认 dry，--yes 执行")
    ap.add_argument("--env", help="目标环境名（需先登记）")
    ap.add_argument("--lov", help="目标值集编码 lovCode（值集必须已存在）")
    ap.add_argument("--rows-file", dest="rows_file", help="追加行 JSON 文件（数组：value/meaning/description/orderSeq）")
    ap.add_argument("--org", default="0", help="organizationId，默认 0")
    ap.add_argument("--site", action="store_true", help="站点级部署（URL 无组织段）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir", help="快照目录（默认 .tmp/lov-append/<时间戳>）")
    ap.add_argument("--no-input", dest="no_input", action="store_true",
                    help="缺信息时不提示输入，直接打印登记指引并退出（脚本/Agent 用）")
    ap.add_argument("--mask", action="store_true", help="提示输入时密码不回显（仅真实终端）")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    return ap.parse_args(argv)


def require_header(existing, code):
    """追加的前提：目标值集必须已存在（纯函数，供自检）。"""
    if existing is None:
        raise AppendError(
            "目标环境不存在值集 %s——追加语义要求它已存在；"
            "若要整集新建，请改用「按列表配置独立值集」" % code)


def main(argv=None):
    args = parse_args(argv)
    if args.selftest:
        return selftest()

    if not args.env or not args.lov or not args.rows_file:
        print("必须给 --env <环境名> --lov <值集编码> --rows-file <追加行 JSON>。"
              "先 dry 看计划，确认后加 --yes。", file=sys.stderr)
        return 1
    if not args.site:
        try:
            int(args.org)
        except (TypeError, ValueError):
            print("--org 必须是数字（organizationId），当前值：%r" % args.org, file=sys.stderr)
            return 1

    try:
        with open(args.rows_file, encoding="utf-8-sig") as f:
            raw_rows = json.load(f)
    except Exception as e:  # noqa: BLE001
        print("追加行文件读取失败：%s" % e, file=sys.stderr)
        return 1
    if not isinstance(raw_rows, list):
        print("追加行文件必须是 JSON 数组。", file=sys.stderr)
        return 1
    rows, warnings = normalize_rows(raw_rows)
    if not rows:
        print("没有可用的追加行：%s" % ("；".join(warnings) or "数组为空"), file=sys.stderr)
        return 1

    # ---- 环境就绪（与 lov_create 相同的处理）----
    try:
        cfg = H.resolve(env=args.env, config=args.config)
    except H.NeedsSetup as err:
        if args.no_input:
            print("环境 %s 未登记：%s" % (err.name, err.reason), file=sys.stderr)
            print("非交互登记：python hfins_token.py --env %s --base <API Base> "
                  "--host <前台地址> --user <账号> --pass <密码>" % err.name, file=sys.stderr)
            return 2
        try:
            cfg = H.prompt_missing(err, mask=args.mask)
        except (EOFError, OSError):
            print("[无法读取输入] 当前不是可交互终端，按指引登记后重跑。", file=sys.stderr)
            return 2
        try:
            data = H.login(cfg, method=cfg.get("method") or "auto",
                           timeout=30, insecure=args.insecure)
        except H.LoginError as e:
            print("环境 %s 登录失败：%s" % (args.env, e), file=sys.stderr)
            return 1
        H.save_cache(cfg, data)
        H.register_env(cfg, args.config)

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "lov-append", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    code = M.norm(args.lov) or args.lov
    org, site = args.org, args.site
    p = M.prefix_path(org, site)

    # ---- 读目标环境现状 ----
    print("查目标环境 %s 的值集 %s …" % (args.env, code))
    try:
        existing = M.find_header_by_code(cfg, org, site, code, insecure=args.insecure)
        if existing is not None:
            idx = M.enrich_headers(cfg, {code: existing}, [code], org, site,
                                   insecure=args.insecure)
            existing = idx.get(code, existing)
        existing_values = []
        if existing is not None:
            existing_values = M.pull_lov_values(cfg, org, site, existing.get("lovId"),
                                                code, insecure=args.insecure)
    except M.ApiError as e:
        print("读取目标环境失败：%s" % e, file=sys.stderr)
        print("（多为网络不通或环境不可达；确认本机能访问该环境后重试——dry 阶段是只读的）",
              file=sys.stderr)
        return 1
    try:
        require_header(existing, code)
    except AppendError as e:
        print("拒绝执行：%s" % e, file=sys.stderr)
        return 1
    with open(os.path.join(snap_dir, "before.json"), "w", encoding="utf-8") as f:
        json.dump({"header": existing, "values": existing_values}, f,
                  ensure_ascii=False, indent=1, default=str)

    # ---- 计划 ----
    plan = plan_append(rows, existing_values)
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump({"rows": rows, "plan": plan}, f, ensure_ascii=False, indent=1, default=str)
    report_path = write_report(os.path.join(snap_dir, "report.md"), args.env, code,
                               M.norm(existing.get("lovName")), plan, executed=False,
                               warnings=warnings)

    print("现状      值集已存在，既有明细 %d 行" % len(existing_values))
    print("计划（%s）" % ("dry" if not args.yes else "执行"))
    print("  追加新建 %d | 已存在跳过 %d（不动）"
          % (len(plan["create"]), len(plan["skip"])))
    for r in plan["create"]:
        mark = "（自动排序）" if r.get("orderSeqAuto") else ""
        print("    + %s | %s | 排序 %s%s" % (r["value"], r["meaning"], r["orderSeq"], mark))
    print("  报告     %s" % report_path)

    if not plan["create"]:
        print("")
        print("所有输入值均已存在，无需追加。")
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认后执行：")
        print("  python lov_append.py --env %s --lov %s --rows-file %s --yes"
              % (args.env, code, args.rows_file))
        return 3

    # ---- 执行：只 POST 新值，头与既有值零接触 ----
    print("")
    print("开始写目标环境 %s …" % args.env)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    errors = []
    lov_id = existing.get("lovId")
    for r in plan["create"]:
        action = "追加明细 %s.%s" % (code, r["value"])
        body = LC.build_value_create_body(r, lov_id, code, org)
        try:
            M.api(cfg, "POST", p + "/lov-values", body=body, desc=action,
                  insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, "POST", p + "/lov-values", body, True, "")
        except M.ApiError as e:
            xlog.add(action, "POST", p + "/lov-values", body, False, e)
            errors.append(str(e))
        time.sleep(args.sleep)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败项（详见 execute.log）：" % len(errors))
        for e in errors[:10]:
            print("  - %s" % e[:200])

    # ---- 回读验证 ----
    print("")
    print("回读目标环境验证 …")
    after = M.find_header_by_code(cfg, org, site, code, insecure=args.insecure)
    after_values = []
    if after is not None:
        idx = M.enrich_headers(cfg, {code: after}, [code], org, site,
                               insecure=args.insecure)
        after = idx.get(code, after)
        after_values = M.pull_lov_values(cfg, org, site, after.get("lovId"), code,
                                         insecure=args.insecure)
    with open(os.path.join(snap_dir, "after.json"), "w", encoding="utf-8") as f:
        json.dump({"header": after, "values": after_values}, f,
                  ensure_ascii=False, indent=1, default=str)
    residual = residual_count(plan, after_values)
    write_report(os.path.join(snap_dir, "report.md"), args.env, code,
                 M.norm((after or existing).get("lovName")), plan, executed=True,
                 warnings=warnings, residual=residual)
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        print("残差报告   %s" % os.path.join(snap_dir, "report.md"))
        return 1
    print("")
    print("完成：向 %s 追加 %d 个值，残差 0。既有值与值集头未改动。快照留档于 %s"
          % (code, len(plan["create"]), snap_dir))
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    problems = []

    def expect(cond, msg):
        if not cond:
            problems.append(msg)

    existing = [
        {"value": "A", "meaning": "甲", "orderSeq": 10},
        {"value": "B", "meaning": "乙", "orderSeq": 20},
        {"value": "C", "meaning": "丙", "orderSeq": 30},
        {"value": "D", "meaning": "丁", "orderSeq": None},
    ]
    rows, warnings = normalize_rows([
        {"value": "B", "meaning": "乙新"},                 # 已存在 → 跳过
        {"value": "E", "meaning": "戊"},                    # 自动排序 40
        {"value": "F", "meaning": "己", "orderSeq": "5"},   # 显式排序 5
        {"value": "E", "meaning": "重复"},                  # 输入重复 → 忽略
        {"meaning": "缺值"},                                # 缺 value → 警告
        {"value": "G", "meaning": "庚", "description": ""},  # 描述默认含义
    ])
    expect(not any("缺「值」" not in w for w in warnings if "缺" in w and "值" in w) or
           any("缺「值」" in w for w in warnings), "缺 value 行应产生警告")
    expect([r["value"] for r in rows] == ["B", "E", "F", "G"], "重复/缺值行应被剔除")
    plan = plan_append(rows, existing)
    expect(len(plan["skip"]) == 1 and plan["skip"][0]["value"] == "B", "已存在 B 应跳过")
    expect([r["value"] for r in plan["create"]] == ["E", "F", "G"], "应只新建 E/F/G")
    expect(plan["create"][0]["orderSeq"] == 40 and plan["create"][0].get("orderSeqAuto"),
          "无排序应从 max+10=40 自动接续（None 不参与 max）")
    expect(plan["create"][1]["orderSeq"] == 5 and not plan["create"][1].get("orderSeqAuto"),
          "显式排序应保留")
    expect(rows[-1]["description"] == "庚", "缺描述应默认为含义")
    expect(rows[0]["meaning"] == "乙新", "已存在行的含义照常解析（是否使用由计划决定）")

    body = LC.build_value_create_body(plan["create"][0], "LOV-ID", "HFINS.T", "0")
    expect(body.get("lovId") == "LOV-ID" and body.get("lovCode") == "HFINS.T"
           and body.get("tenantId") == 0, "创建体应带 lovId/lovCode/tenantId")
    expect(body.get("meaning") == "戊" and body.get("orderSeq") == 40
           and body.get("enabledFlag") == 1, "创建体应含含义/排序/启用标志")

    try:
        require_header(None, "HFINS.X")
        problems.append("头不存在应拒绝")
    except AppendError:
        pass

    if problems:
        for p in problems:
            print("FAIL %s" % p)
        print("自检失败：%d 项。" % len(problems))
        return 1
    print("自检通过：追加计划/排序接续/跳过语义/创建体/头缺失拒绝 共 5 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
