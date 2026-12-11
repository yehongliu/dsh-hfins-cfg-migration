# -*- coding: utf-8 -*-
"""事件规则（hpfm 平台事件，表 hpfm_event/hpfm_event_rule）跨环境迁移：源 → 目标。

与 lov_migrate.py 的关系：同走 hpfm 网关路由，但对象是平台事件规则
（【事件规则】页面：事件头 + 规则行两级）。复用 lov_migrate 的登录库、
api()（HTTP 200 但 failed=True 也抛错）、分页封装与执行日志。

对象模型（两级）::
    事件头 hpfm_event（键 = eventCode，如 HFINS.ACRU_AMORTIZE_POST_AUDIT）
      └── 规则行 hpfm_event_rule（键 = orderSeq，独立接口 /events/{eventId}/rules）
          规则三种调用类型：M 方法（beanName/methodName）、A API（apiUrl/apiMethod）、
          W WebHook（serverCode/messageCode）；公共字段 matchingRule/orderSeq/
          syncFlag/resultFlag/enabledFlag/ruleDescription。

对齐规则（与其他迁移同款纪律）：
- 业务键 = eventCode / orderSeq，不认平台加密 id；eventId/eventRuleId/
  objectVersionNumber/_token 是环境内数据，更新时用目标环境回读值整行回传。
- 规则行没有强唯一业务键，按 orderSeq 对齐；源端同一事件 orderSeq 重复 → 拒绝
  该事件（人工处理，不猜）。
- 模式 upsert（默认，只增改）/ align（对齐）：目标多余**规则行**删除
  （DELETE /events/{eventId}/rules 批量，body 数组）；**事件头永不删**。
- 站点级：事件挂租户 0（本部署 /hpfm/v1/0/events 实证）；非 0 租户事件拒绝
  （v1 不支持）。
- 加密 id 进路径/query 要整体 URL 编码（`=` → `%3D`）。

注意：事件规则 enabledFlag=1 时业务动作触发就会执行（如摊销单审核通过回调
archiveEvent）——迁移启用中的规则前想清楚目标环境是否准备好对应 bean；
路径 /hpfm 说明走的是 hpfm 服务，与 hevt（hzero-event，事件管理）不是一套。

典型用法::

    python evt_migrate.py --selftest                                    # 离线自检（不联网）
    python evt_migrate.py --from uat --to dev --codes HFINS.ACRU_AMORTIZE_POST_AUDIT
    python evt_migrate.py --from uat --to dev --codes HFINS.A,B --yes   # 确认后执行（upsert）
    python evt_migrate.py --from uat --to dev --codes HFINS.A --yes --mode align
    # align：目标多余的规则行也删掉（事件头永不删），保持两端一致

退出码：0 成功（无差异或执行后残差 0 且无拒绝项）；1 失败；2 环境未登记；3 dry 有差异。
"""
import argparse
import datetime
import json
import os
import sys
import time
import urllib.parse

sys.dont_write_bytecode = True     # 别在技能目录里生成 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402
import lov_migrate as M  # noqa: E402  复用 api/paged/ExecLog/norm/ApiError

try:  # Windows 控制台统一 UTF-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ------------------------------------------------------------------ 平台常量

# 本部署实证（2026-12-10 UAT/DEV）：事件挂租户 0，路径 /hpfm/v1/0/events
EVENT_PATH = "/hpfm/v1/0/events"

# 事件头：迁移/对比关注字段（eventCode 是键，不在此列）
EVENT_SYNC_FIELDS = ["eventDescription", "enabledFlag"]
EVENT_INT_FIELDS = {"enabledFlag"}
# 规则行：orderSeq 是键
RULE_SYNC_FIELDS = ["syncFlag", "callType", "beanName", "methodName", "apiUrl",
                    "apiMethod", "serverCode", "messageCode", "matchingRule",
                    "resultFlag", "enabledFlag", "ruleDescription"]
RULE_INT_FIELDS = {"syncFlag", "resultFlag", "enabledFlag", "orderSeq"}


# ------------------------------------------------------------------ 归一化

def norm_evt(field, v):
    """对比/写共用归一化：trim、空串归 None、数值转 int。"""
    v = M.norm(v)
    if v is not None:
        try:
            return int(v)
        except (TypeError, ValueError):
            pass
    return v


def pick_evt(row, fields):
    return {f: norm_evt(f, row.get(f)) for f in fields}


def index_by_code(rows):
    out = {}
    for r in rows or []:
        code = M.norm(r.get("eventCode"))
        if code:
            out.setdefault(code, r)
    return out


def index_by_int(rows, key):
    out = {}
    for r in rows or []:
        k = norm_evt(key, r.get(key))
        if k is not None:
            out.setdefault(k, r)
    return out


# ------------------------------------------------------------------ 拉取

def pull_events(cfg, insecure=False):
    """分页拉全部事件列表（列表行不含 ruleList，diff 前须补详情）。"""
    return M.paged(cfg, EVENT_PATH, size=500, desc="事件规则列表", insecure=insecure)


def enc_path(path, enc_id):
    return path + "/" + urllib.parse.quote(enc_id, safe="")


def fetch_event_detail(cfg, code, enc_id, insecure=False, timeout=90):
    """按加密 eventId 拉事件详情（含 ruleList 规则行）。"""
    return M.api(cfg, "GET", enc_path(EVENT_PATH, enc_id),
                 desc="事件详情 %s" % code,
                 insecure=insecure, timeout=timeout)


def enrich_events(cfg, list_rows, insecure=False, timeout=90):
    """范围内每个事件：补详情（含规则行）。返回 {code: {"header":…,"rules":[…]}}."""
    out = {}
    for row in list_rows:
        code = M.norm(row.get("eventCode"))
        enc = M.norm(row.get("eventId"))
        if not code or not enc:
            print("[warn] 事件行缺 eventCode/eventId，跳过：%r" % (row.get("eventDescription"),),
                  file=sys.stderr)
            continue
        try:
            detail = fetch_event_detail(cfg, code, enc, insecure=insecure, timeout=timeout)
        except M.ApiError as e:
            print("[warn] %s 详情拉取失败（规则差异将不可见）：%s" % (code, e), file=sys.stderr)
            detail = {}
        header = dict(row)
        if isinstance(detail, dict):
            header.update(detail)
        rules = header.pop("ruleList", None) or []
        out[code] = {"header": header, "rules": rules}
    return out


# ------------------------------------------------------------------ 计划

def diff_event(src, tgt):
    """单事件两级 diff。返回 {action, header_changes, rule_plans, tgt_only_rules}。"""
    src_h, tgt_h = src["header"], (tgt or {}).get("header", {})
    reason = None
    if M.norm(src_h.get("tenantId")) not in (None, 0):
        reason = "源事件 tenantId=%r 非 0，v1 仅支持租户 0 事件" % src_h.get("tenantId")
    elif tgt and M.norm(tgt_h.get("tenantId")) not in (None, 0):
        reason = "目标事件 tenantId=%r 非 0，v1 仅支持租户 0" % tgt_h.get("tenantId")
    if reason:
        return {"action": "refused", "reason": reason, "header_changes": {},
                "rule_plans": {}, "tgt_only_rules": []}

    src_f, tgt_f = pick_evt(src_h, EVENT_SYNC_FIELDS), pick_evt(tgt_h, EVENT_SYNC_FIELDS)
    header_changes = {f: {"src": src_f[f], "tgt": tgt_f.get(f)}
                      for f in EVENT_SYNC_FIELDS if src_f[f] != tgt_f.get(f)}
    src_rules = index_by_int(src["rules"], "orderSeq")
    if len(src_rules) != len(src["rules"]):
        return {"action": "refused",
                "reason": "源事件规则行 orderSeq 重复（规则行无强唯一键，人工处理）",
                "header_changes": {}, "rule_plans": {}, "tgt_only_rules": []}
    tgt_rules = index_by_int((tgt or {}).get("rules", []), "orderSeq") if tgt else {}
    rule_plans = {}
    for k, srow in src_rules.items():
        trow = tgt_rules.get(k)
        slf, tlf = pick_evt(srow, RULE_SYNC_FIELDS), pick_evt(trow, RULE_SYNC_FIELDS) if trow else {}
        r_changes = {f: {"src": slf[f], "tgt": tlf.get(f)}
                     for f in RULE_SYNC_FIELDS if slf[f] != tlf.get(f)}
        rule_plans[k] = {"action": "update" if (trow and r_changes) else
                         ("same" if trow else "create"),
                         "changes": r_changes, "src": srow, "tgt": trow}
    tgt_only_rules = [trow for k, trow in tgt_rules.items() if k not in src_rules]
    action = "create" if not tgt else ("update" if (header_changes or any(
        p["action"] != "same" for p in rule_plans.values())) else "same")
    return {"action": action, "header_changes": header_changes,
            "rule_plans": rule_plans, "tgt_only_rules": tgt_only_rules}


def plan_events(src_map, tgt_map, codes):
    plan = {}
    for code in codes:
        src = src_map.get(code)
        if src is None:
            plan[code] = {"action": "refused", "reason": "源环境不存在该 eventCode"}
            continue
        plan[code] = diff_event(src, tgt_map.get(code))
    return plan


def plan_work_count(plan, mode="upsert"):
    """工作量：upsert 只算 create/update/refused；align 连目标独有规则行一起算。
    事件头的目标独有不计——永不删，只报告。"""
    n = 0
    for p in plan.values():
        if p["action"] in ("create", "update", "refused"):
            n += 1
        if mode == "align":
            n += len(p.get("tgt_only_rules") or [])
    return n


# ------------------------------------------------------------------ 请求体

def build_event_create_body(src):
    """新建事件头（body 单对象）。"""
    body = {"eventCode": M.norm(src["header"].get("eventCode")),
            "tenantId": norm_evt("tenantId", src["header"].get("tenantId")) or 0}
    body.update(pick_evt(src["header"], EVENT_SYNC_FIELDS))
    return body


def build_event_update_body(src, tgt_header):
    """更新事件头：目标行整行回传（保 eventId/_token/版本）+ 同步字段覆盖。"""
    body = dict(tgt_header)
    body.update(pick_evt(src["header"], EVENT_SYNC_FIELDS))
    body["eventCode"] = M.norm(src["header"].get("eventCode"))
    return body


def build_rule_body(src_rule, enc_event_id, tgt_rule=None):
    """规则行新建/更新 body：新建带 eventId + 同步字段 + orderSeq；
    更新整行回传（保 eventRuleId/_token/版本）+ 覆盖。"""
    if tgt_rule:
        body = dict(tgt_rule)
    else:
        body = {"eventId": enc_event_id,
                "tenantId": norm_evt("tenantId", src_rule.get("tenantId")) or 0,
                "orderSeq": norm_evt("orderSeq", src_rule.get("orderSeq"))}
    body.update(pick_evt(src_rule, RULE_SYNC_FIELDS))
    return body


# ------------------------------------------------------------------ 报告

def write_report(path, args, plan, executed=False, residual=None):
    def v(x):
        return "—" if x is None else repr(x)
    lines = ["# 事件规则迁移报告（evt_migrate）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 方向：`%s` → `%s`；范围：%s" % (
        args.frm, args.to, args.codes and "--codes %s" % args.codes or
        ("--prefix %s" % args.prefix if args.prefix else "（全部）")))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    lines.append("- 模式：%s" % (args.mode == "align" and
                                 "align（目标多余**规则行**会删；事件头永不删）" or
                                 "upsert（只增改，目标多余规则行只报告）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    del_rules = sum(len(p.get("tgt_only_rules") or []) for p in plan.values())
    lines.append("| 动作 | 数量 |")
    lines.append("|---|---|")
    for k, label in (("create", "新建"), ("update", "更新"), ("same", "一致"),
                     ("refused", "拒绝（需人工）")):
        lines.append("| %s | %d |" % (label, counts[k]))
    lines.append("| %s | %d |" % ("将删除规则行（align 才执行）" if args.mode == "align"
                                 else "目标独有规则行（不动）", del_rules))
    lines.append("")
    for code, p in plan.items():
        if p["action"] == "same" and not p.get("tgt_only_rules"):
            continue
        if p["action"] == "refused":
            lines.append("- **%s** 拒绝：%s" % (code, p["reason"]))
            continue
        tag = "新建" if p["action"] == "create" else "更新"
        lines.append("- **%s**（%s）" % (code, tag))
        for f, d in p.get("header_changes", {}).items():
            lines.append("  - 头 %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        for k, rp in p.get("rule_plans", {}).items():
            if rp["action"] == "same":
                continue
            lines.append("  - 规则行 orderSeq=%s（%s）%s" % (
                k, rp["action"],
                "「%s」" % rp["src"].get("ruleDescription") if rp["src"].get("ruleDescription") else ""))
            for f, d in rp["changes"].items():
                lines.append("    - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        for rrow in p.get("tgt_only_rules", []):
            lines.append("  - 目标独有规则行 orderSeq=%s「%s」%s"
                         % (rrow.get("orderSeq"), rrow.get("ruleDescription"),
                            "（**align 将删除**）" if args.mode == "align" else "（不删，人工决定）"))
    lines.append("")
    lines.append("> 事件规则迁移不触发事件本身；但迁过去 enabledFlag=1 的规则，"
                  "目标环境业务动作发生时就会执行（bean/API 必须可用）。")
    lines.append("> 本工具永不删除事件头；align 只删目标多余的规则行。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="事件规则（hpfm 平台事件）跨环境迁移："
                                        "按 eventCode 对齐，先 dry 后 --yes")
    ap.add_argument("--from", dest="frm", help="源环境名（需先登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（需先登记）")
    ap.add_argument("--codes", help="要迁的 eventCode，逗号分隔（如 HFINS.ACRU_AMORTIZE_POST_AUDIT）")
    ap.add_argument("--prefix", help="按 eventCode 前缀圈范围（如 HFINS.ACRU）")
    ap.add_argument("--mode", choices=("upsert", "align"), default="upsert",
                    help="upsert=只增改（默认，目标多余规则行只报告）；align=对齐，"
                         "目标多余的规则行也删掉（事件头永不删）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry，不写）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/evt-migration/<时间戳>）")
    ap.add_argument("--no-input", dest="no_input", action="store_true",
                    help="环境未登记时不提示输入，打印登记指引并退出（脚本/Agent 用）")
    ap.add_argument("--mask", action="store_true", help="提示输入时密码不回显（仅真实终端）")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    return ap.parse_args(argv)


def print_setup(err, args):
    print("环境 %s 未登记：%s" % (err.name, err.reason), file=sys.stderr)
    print("需要 4 项：API Base、前台地址（可空）、账号、密码。两种继续方式：", file=sys.stderr)
    print("  1) 交互终端重跑本命令，按提示输入，登录成功自动登记；", file=sys.stderr)
    print("  2) 非交互登记：python hfins_token.py --env %s --base <API Base> "
          "--host <前台地址> --user <账号> --pass <密码>" % err.name, file=sys.stderr)
    print("本地配置文件：%s" % H.config_path(args.config), file=sys.stderr)


def ready_env(name, args):
    try:
        return H.resolve(env=name, config=args.config)
    except H.NeedsSetup as err:
        if args.no_input:
            print_setup(err, args)
            return None
        try:
            cfg = H.prompt_missing(err, mask=args.mask)
        except (EOFError, OSError):
            print("[无法读取输入] 当前不是可交互终端，按指引登记后重跑。", file=sys.stderr)
            print_setup(err, args)
            return None
        try:
            data = H.login(cfg, method=cfg.get("method") or "auto",
                           timeout=30, insecure=args.insecure)
        except H.LoginError as e:
            print("环境 %s 登录失败：%s" % (name, e), file=sys.stderr)
            print("未写入本地配置（避免把错地址/错密码记下来）。", file=sys.stderr)
            return None
        H.save_cache(cfg, data)
        H.register_env(cfg, args.config)
        print("已登记    %s → %s" % (cfg.get("name"), H.config_path(args.config)))
        return cfg


def select_codes(all_codes, args):
    codes, wanted = [], [M.norm(c) for c in (args.codes or "").split(",") if M.norm(c)]
    for c in all_codes:
        if c in wanted or (args.prefix and c.startswith(args.prefix)):
            codes.append(c)
    return codes, wanted


def pull_side(cfg, args, side):
    rows = pull_events(cfg, insecure=args.insecure)
    idx = index_by_code(rows)
    codes, _ = select_codes(idx.keys(), args)
    print("范围      %d 个（%s列表 %d 个）" % (len(codes), side, len(rows)))
    enriched = enrich_events(cfg, [idx[c] for c in codes if c in idx],
                             insecure=args.insecure, timeout=args.timeout)
    return rows, enriched


def main(argv=None):
    args = parse_args(argv)
    if args.selftest:
        return selftest()

    if not args.frm or not args.to:
        print("必须给 --from <源环境> --to <目标环境>。先 dry 看差异，确认后加 --yes。",
              file=sys.stderr)
        return 1
    if not args.codes and not args.prefix:
        print("必须用 --codes <eventCode,...> 或 --prefix <前缀> 圈范围；事件规则不提供 --all。",
              file=sys.stderr)
        return 1

    cfg_src = ready_env(args.frm, args)
    cfg_tgt = ready_env(args.to, args)
    if cfg_src is None or cfg_tgt is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "evt-migration", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    print("拉取源环境 %s 事件列表 …" % args.frm)
    src_rows, src_map = pull_side(cfg_src, args, "源")
    print("拉取目标环境 %s 事件列表 …" % args.to)
    tgt_rows, tgt_map = pull_side(cfg_tgt, args, "目标")
    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump({"list": src_rows, "enriched": src_map}, f,
                  ensure_ascii=False, indent=1, default=str)
    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump({"list": tgt_rows, "enriched": tgt_map}, f,
                  ensure_ascii=False, indent=1, default=str)

    codes, wanted = select_codes(index_by_code(src_rows).keys(), args)
    plan = plan_events(src_map, tgt_map, codes)
    for c in wanted:
        if c not in src_map:
            plan.setdefault(c, {"action": "refused", "reason": "源环境不存在该 eventCode"})
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan)

    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    del_rules = sum(len(p.get("tgt_only_rules") or []) for p in plan.values())
    print("")
    print("计划（%s，mode=%s）" % ("dry" if not args.yes else "执行", args.mode))
    print("  新建 %d | 更新 %d | 一致 %d | 拒绝 %d | 目标独有规则行 %d（%s）"
          % (counts["create"], counts["update"], counts["same"], counts["refused"],
             del_rules, "align 将删除" if args.mode == "align" else "只报告不删"))
    print("  报告     %s" % report_path)

    if plan_work_count(plan, args.mode) == 0:
        print("")
        print("无差异，目标环境已与源一致（范围内）。")
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python evt_migrate.py --from %s --to %s %s --yes%s"
              % (args.frm, args.to,
                 "--codes %s" % args.codes if args.codes else "--prefix %s" % args.prefix,
                 " --mode align" if args.mode == "align" else ""))
        return 3

    # ---- 执行：执行前重拉目标（拿最新 _token/版本，乐观锁纪律）----
    print("")
    print("开始写目标环境 %s …" % args.to)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    errors = []

    def w(action, method, path, body, note=""):
        try:
            obj = M.api(cfg_tgt, method, path, body=body, desc=action,
                        insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, method, path, body, True, note)
            return obj
        except M.ApiError as e:
            xlog.add(action, method, path, body, False, e)
            errors.append("%s：%s" % (action, e))
            return None

    for code, p in plan.items():
        if p["action"] not in ("create", "update"):
            continue
        src = src_map[code]
        rows_fresh = index_by_code(pull_events(cfg_tgt, insecure=args.insecure))
        row_fresh = rows_fresh.get(code)
        enc_evt = M.norm(row_fresh.get("eventId")) if row_fresh else None
        if p["action"] == "create":
            obj = w("新建事件头 %s" % code, "POST", EVENT_PATH,
                    build_event_create_body(src))
            rows2 = index_by_code(pull_events(cfg_tgt, insecure=args.insecure))
            row2 = rows2.get(code)
            enc_evt = M.norm(row2.get("eventId")) if row2 else None
            if not enc_evt:
                errors.append("%s：新建后回读不到事件头，规则行未写" % code)
                continue
            tgt_rules_now = {}
        else:
            if not enc_evt:
                errors.append("%s：目标环境找不到该事件（执行期间被人删了？），跳过" % code)
                continue
            detail_f = fetch_event_detail(cfg_tgt, code, enc_evt,
                                          insecure=args.insecure, timeout=args.timeout)
            header_f = dict(row_fresh)
            if isinstance(detail_f, dict):
                header_f.update(detail_f)
            w("更新事件头 %s" % code, "PUT", EVENT_PATH,
              build_event_update_body(src, header_f))
            tgt_rules_now = index_by_int(detail_f.get("ruleList") or [], "orderSeq") \
                if isinstance(detail_f, dict) else {}
        rules_path = enc_path(EVENT_PATH, enc_evt) + "/rules"
        for k, rp in p.get("rule_plans", {}).items():
            if rp["action"] == "same":
                continue
            trow = tgt_rules_now.get(k)
            method = "PUT" if trow else "POST"
            w("规则行 %s orderSeq=%s（%s）" % (code, k, "更新" if trow else "新建"),
              method, rules_path, build_rule_body(rp["src"], enc_evt, trow))
            time.sleep(args.sleep)

    # ---- align：删目标独有规则行（事件头永不删）----
    if args.mode == "align":
        print("")
        print("对齐阶段（--mode align）：删除目标独有规则行 …")
        for code, p in plan.items():
            if p["action"] == "refused" or not p.get("tgt_only_rules"):
                continue
            src = src_map[code]
            rows_f = index_by_code(pull_events(cfg_tgt, insecure=args.insecure))
            row_f = rows_f.get(code)
            enc_evt = M.norm(row_f.get("eventId")) if row_f else None
            if not enc_evt:
                continue
            detail_f = fetch_event_detail(cfg_tgt, code, enc_evt,
                                          insecure=args.insecure, timeout=args.timeout)
            rules_now = index_by_int(detail_f.get("ruleList") or [], "orderSeq") \
                if isinstance(detail_f, dict) else {}
            src_orders = set(index_by_int(src["rules"], "orderSeq"))
            doomed = [r for k, r in rules_now.items() if k not in src_orders]
            if doomed:
                w("删除规则行 %s（%d 条）" % (code, len(doomed)), "DELETE",
                  enc_path(EVENT_PATH, enc_evt) + "/rules", doomed)
                time.sleep(args.sleep)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败/跳过项：" % len(errors))
        for e in errors[:10]:
            print("  - %s" % e[:200])

    # ---- 回读验证：重拉 → 完整 diff → 残差 0 ----
    print("")
    print("回读目标环境验证 …")
    _, tgt_map_after = pull_side(cfg_tgt, args, "目标")
    plan_after = plan_events(src_map, tgt_map_after, codes)
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump({"enriched": tgt_map_after}, f, ensure_ascii=False, indent=1, default=str)
    residual = plan_work_count(plan_after, args.mode)
    write_report(report_path, args, plan_after, executed=True, residual=residual)
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        print("残差报告   %s" % report_path)
        return 1
    if errors:
        print("有失败/跳过项，见 execute.log；残差为 0 的部分已成功。")
        return 1
    print("")
    print("完成：范围内事件规则已对齐（%s），残差 0。快照留档于 %s" % (args.mode, snap_dir))
    print("（注意：enabledFlag=1 的规则在目标环境业务动作发生时会执行。）")
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    src_h = {"eventCode": "HFINS.ACRU_AMORTIZE_POST_AUDIT", "eventId": "=EH1===",
             "eventDescription": "摊销单审核通过", "enabledFlag": 1, "tenantId": 0,
             "objectVersionNumber": 2, "_token": "T1"}
    src_r1 = {"eventRuleId": "=R1===", "eventId": "=EH1===", "syncFlag": 1,
              "callType": "M", "beanName": "archiveEvent", "methodName": "handle",
              "orderSeq": 10, "matchingRule": "1==1", "resultFlag": 0,
              "enabledFlag": 1, "ruleDescription": "进入档案待归档任务池", "tenantId": 0}
    src_r2 = dict(src_r1, eventRuleId="=R2===", orderSeq=20,
                  ruleDescription="发送通知", beanName="notifyEvent")
    src = {"header": src_h, "rules": [src_r1, src_r2]}

    # 归一化
    assert norm_evt("enabledFlag", "1") == 1 == norm_evt("enabledFlag", 1)
    assert norm_evt("orderSeq", "10") == 10 and norm_evt("matchingRule", " 1==1 ") == "1==1"
    assert norm_evt("beanName", " ") is None

    # 索引与范围选择
    idx = index_by_code([src_h, {"eventCode": " HFINS.OTHER "}])
    assert set(idx) == {"HFINS.ACRU_AMORTIZE_POST_AUDIT", "HFINS.OTHER"}
    a = parse_args(["--from", "u", "--to", "d", "--codes", "HFINS.ACRU_AMORTIZE_POST_AUDIT"])
    codes, wanted = select_codes(idx.keys(), a)
    assert codes == ["HFINS.ACRU_AMORTIZE_POST_AUDIT"]

    # 计划：目标没有 → create
    p = diff_event(src, None)
    assert p["action"] == "create"
    assert set(p["rule_plans"]) == {10, 20}
    assert all(rp["action"] == "create" for rp in p["rule_plans"].values())

    # 计划：两端一致 → same
    tgt_same = {"header": dict(src_h, eventId="=EH2==="),
                "rules": [dict(src_r1, eventRuleId="=A===", eventId="=EH2==="),
                          dict(src_r2, eventRuleId="=B===", eventId="=EH2===")]}
    p = diff_event(src, tgt_same)
    assert p["action"] == "same", p
    assert not p["tgt_only_rules"]

    # 计划：头字段变 + 规则字段变 + 目标独有规则行
    tgt_up = {"header": dict(src_h, eventId="=EH2===", eventDescription="改描述"),
              "rules": [dict(src_r1, eventRuleId="=A===", eventId="=EH2===",
                             matchingRule="2==2"),
                        dict(src_r1, eventRuleId="=C===", eventId="=EH2===",
                             orderSeq=30, ruleDescription="多余规则")]}
    p = diff_event(src, tgt_up)
    assert p["action"] == "update"
    assert set(p["header_changes"]) == {"eventDescription"}
    assert p["rule_plans"][10]["action"] == "update"
    assert set(p["rule_plans"][10]["changes"]) == {"matchingRule"}
    assert p["rule_plans"][20]["action"] == "create"
    assert [r.get("orderSeq") for r in p["tgt_only_rules"]] == [30]

    # 计划：源 orderSeq 重复 → 拒绝（规则行无强唯一键）
    p = diff_event({"header": src_h, "rules": [src_r1, dict(src_r2, orderSeq=10)]}, None)
    assert p["action"] == "refused" and "orderSeq 重复" in p["reason"]

    # 计划：非 0 租户 → 拒绝
    p = diff_event({"header": dict(src_h, tenantId=9), "rules": []}, None)
    assert p["action"] == "refused"
    plan = plan_events({}, {}, ["NOPE"])
    assert plan["NOPE"]["action"] == "refused"

    # align 语义：same 事件也可有删除工作（目标独有规则行）
    tgt_extra = {"header": dict(src_h, eventId="=EH2==="),
                 "rules": [dict(src_r1, eventRuleId="=A===", eventId="=EH2==="),
                           dict(src_r2, eventRuleId="=B===", eventId="=EH2==="),
                           dict(src_r1, eventRuleId="=Z===", eventId="=EH2===",
                                orderSeq=30, ruleDescription="多余规则")]}
    plan = plan_events({"HFINS.ACRU_AMORTIZE_POST_AUDIT": src},
                       {"HFINS.ACRU_AMORTIZE_POST_AUDIT": tgt_extra},
                       ["HFINS.ACRU_AMORTIZE_POST_AUDIT"])
    assert plan["HFINS.ACRU_AMORTIZE_POST_AUDIT"]["action"] == "same"
    assert plan_work_count(plan, "upsert") == 0
    assert plan_work_count(plan, "align") == 1

    # 请求体：新建头不带平台字段
    body = build_event_create_body(src)
    assert body["eventCode"] == "HFINS.ACRU_AMORTIZE_POST_AUDIT"
    assert body["eventDescription"] == "摊销单审核通过" and body["enabledFlag"] == 1
    assert body["tenantId"] == 0
    assert "eventId" not in body and "objectVersionNumber" not in body and "_token" not in body

    # 请求体：更新头保留目标平台字段 + 覆盖同步字段
    tgt_h_row = dict(src_h, eventId="=EH2===", eventDescription="旧",
                     objectVersionNumber=7, _token="T2")
    body = build_event_update_body({"header": dict(src_h, eventDescription="新")}, tgt_h_row)
    assert body["eventId"] == "=EH2===" and body["objectVersionNumber"] == 7
    assert body["_token"] == "T2" and body["eventDescription"] == "新"

    # 请求体：规则行新建带 eventId/orderSeq/tenantId，不带平台字段
    body = build_rule_body(src_r2, "=EH2NEW===")
    assert body["eventId"] == "=EH2NEW===" and body["orderSeq"] == 20
    assert body["beanName"] == "notifyEvent" and body["tenantId"] == 0
    assert "eventRuleId" not in body and "objectVersionNumber" not in body and "_token" not in body

    # 请求体：规则行更新保留目标行平台字段 + 覆盖同步字段
    tgt_r_row = dict(src_r2, eventRuleId="=B===", objectVersionNumber=4,
                     _token="T4", matchingRule="9==9")
    body = build_rule_body(dict(src_r2, matchingRule="1==1"), "=EH2===", tgt_r_row)
    assert body["eventRuleId"] == "=B===" and body["objectVersionNumber"] == 4
    assert body["_token"] == "T4" and body["matchingRule"] == "1==1"

    # 残差：迁移成功后的状态再计划 → 0（两种模式都 0）
    after = {"header": dict(src_h, eventId="=EH3==="),
             "rules": [dict(src_r1, eventRuleId="=X===", eventId="=EH3==="),
                       dict(src_r2, eventRuleId="=Y===", eventId="=EH3===")]}
    plan_after = plan_events({"HFINS.ACRU_AMORTIZE_POST_AUDIT": src},
                             {"HFINS.ACRU_AMORTIZE_POST_AUDIT": after},
                             ["HFINS.ACRU_AMORTIZE_POST_AUDIT"])
    assert plan_work_count(plan_after, "upsert") == 0
    assert plan_work_count(plan_after, "align") == 0

    print("自检通过：归一化/索引选择/两级计划/拒绝/align 语义/请求体/残差 共 22 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
