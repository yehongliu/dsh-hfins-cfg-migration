# -*- coding: utf-8 -*-
"""导入模板（hzero himp，表 himp_template_header/target/line）跨环境迁移：源 → 目标。

与 lov_migrate.py 的关系：值集走 hpfm，本脚本走导入服务（网关路由 /himp，
服务名 hzero-import）。复用 lov_migrate 的登录库、api()（HTTP 200 但 failed=True
也抛错）、分页封装与执行日志。

对象模型（三级）::
    模板头 template_header（键 = templateCode，如 RA.CUX_PAY_INFO_DETAIL）
      └ Sheet 页 template_target（键 = sheetIndex，随头一起提交/级联保存）
            └ 列 template_line（键 = columnIndex，独立接口，外键 targetId）

对齐规则（与其他迁移同款纪律）：
- 业务键 = templateCode / sheetIndex / columnIndex，不认平台加密 id；
  id/_token/objectVersionNumber 是环境内数据，更新时用目标环境回读值整行回传。
- 模式 upsert（默认，只增改）/ align（对齐）：目标**列**多余时，align 会删掉
  （DELETE /himp/v1/template-lines 单对象整行回传，204 无 body，2026-12-10 DEV
  实测）；**Sheet 页与模板头永不删**——头 PUT 的 templateTargetList 是合并语义
  （不带某页不会删页，DEV 实测）、产品无删页接口（页面无按钮、三种 DELETE 形态
  全 404），页级差异只报告需人工。
- 站点级：模板挂租户 0（HZERO平台）；源模板 tenantId 非 0 时拒绝（v1 不支持）。
- templateType 两端不一致（客户端 C ↔ 服务端 S）是结构性变化，拒绝。
- 加密 id 进路径要整体 URL 编码（`=` → `%3D`），与 job_migrate 同款。

不迁的东西：模板权限分配（租户/用户/角色）——数据在各环境页面自行分配；
多语言只迁当前登录语言（templateName/sheetName/columnName 是 intl 字段）。

典型用法::

    python imp_migrate.py --selftest                                    # 离线自检（不联网）
    python imp_migrate.py --from uat --to dev --codes RA.CUX_PAY_INFO_DETAIL
    python imp_migrate.py --from uat --to dev --codes RA.A,RA.B --yes   # 确认后执行（upsert）
    python imp_migrate.py --from uat --to dev --codes RA.A --yes --mode align
    # align：UAT 删了的列，DEV 上也删掉（页/头永不删），保持两端一致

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

HEADER_PATH = "/himp/v1/template-headers"   # 模板头 CRUD（站点级路径，无 {org} 段）
LINE_PATH = "/himp/v1/template-lines"       # 模板列 CRUD（?targetId= 圈定页）
# 权限分配接口（template-permissions）存在但 v1 不迁：各环境页面自行分配

# 模板头：迁移/对比关注字段（templateCode 是键，不在此列）
HEADER_SYNC_FIELDS = [
    "templateName", "templateType", "prefixPatch", "description", "templateUrl",
    "enabledFlag", "fragmentFlag", "batchCheckFlag", "parseMode", "fileFormat",
]
HEADER_INT_FIELDS = {"enabledFlag", "fragmentFlag", "batchCheckFlag"}
# Sheet 页（template_target）：sheetIndex 是键
TARGET_SYNC_FIELDS = ["sheetName", "startLine", "enabledFlag", "datasourceCode",
                      "tableName", "ruleScriptCode"]
TARGET_INT_FIELDS = {"startLine", "enabledFlag"}
# 列（template_line）：columnIndex 是键
LINE_SYNC_FIELDS = [
    "columnCode", "columnName", "columnType", "sampleData", "description",
    "formatMask", "bucket", "directory", "length", "maxValue", "minValue",
    "validateSet", "regularExpression", "nullableFlag", "validateFlag",
    "changeDataFlag", "enabledFlag",
]
LINE_INT_FIELDS = {"length", "maxValue", "minValue", "nullableFlag",
                   "validateFlag", "changeDataFlag", "enabledFlag"}


# ------------------------------------------------------------------ 归一化

def norm_imp(field, v):
    """对比/写共用归一化：trim、空串归 None、数值转 int。"""
    v = M.norm(v)
    if v is not None:
        try:
            return int(v)
        except (TypeError, ValueError):
            pass
    return v


def pick_imp(row, fields):
    return {f: norm_imp(f, row.get(f)) for f in fields}


def index_by_code(rows):
    out = {}
    for r in rows or []:
        code = M.norm(r.get("templateCode"))
        if code:
            out.setdefault(code, r)
    return out


def index_by_int(rows, key):
    """页/列按整数键（sheetIndex/columnIndex）建索引。"""
    out = {}
    for r in rows or []:
        k = norm_imp(key, r.get(key))
        if k is not None:
            out.setdefault(k, r)
    return out


# ------------------------------------------------------------------ 拉取

def pull_headers(cfg, insecure=False):
    """分页拉全部模板头列表（列表行不含列，diff 前须补详情）。"""
    return M.paged(cfg, HEADER_PATH, size=500, desc="导入模板列表", insecure=insecure)


def enc_path(path, enc_id):
    return path + "/" + urllib.parse.quote(enc_id, safe="")


def fetch_header_detail(cfg, code, enc_id, insecure=False, timeout=90):
    """按加密 id 拉模板头详情（含 templateTargetList）。"""
    return M.api(cfg, "GET", enc_path(HEADER_PATH, enc_id),
                 desc="模板头详情 %s" % code,
                 insecure=insecure, timeout=timeout)


def pull_lines(cfg, code, enc_target_id, insecure=False, timeout=90):
    """拉某 Sheet 页全部列（targetId 是加密 id，进 query 要 URL 编码）。"""
    path = LINE_PATH + "?targetId=" + urllib.parse.quote(enc_target_id, safe="")
    return M.paged(cfg, path, size=500, desc="模板列 %s" % code, insecure=insecure)


def enrich_templates(cfg, list_rows, insecure=False, timeout=90):
    """范围内每个头：补详情（含 Sheet 页）→ 每页补列。返回 {code: {"header":…,"targets":[…]}}."""
    out = {}
    for row in list_rows:
        code = M.norm(row.get("templateCode"))
        enc = M.norm(row.get("id"))
        if not code or not enc:
            print("[warn] 模板行缺 templateCode/id，跳过：%r" % (row.get("templateName"),),
                  file=sys.stderr)
            continue
        try:
            detail = fetch_header_detail(cfg, code, enc, insecure=insecure, timeout=timeout)
        except M.ApiError as e:
            print("[warn] %s 头详情拉取失败（列差异将不可见）：%s" % (code, e), file=sys.stderr)
            detail = {}
        header = dict(row)
        if isinstance(detail, dict):
            header.update(detail)
        targets = []
        for tgt in header.get("templateTargetList") or []:
            enc_t = M.norm(tgt.get("id"))
            try:
                lines = pull_lines(cfg, code, enc_t,
                                   insecure=insecure, timeout=timeout) if enc_t else []
            except M.ApiError as e:
                print("[warn] %s Sheet%s 列拉取失败：%s" % (code, tgt.get("sheetIndex"), e),
                      file=sys.stderr)
                lines = []
            targets.append({"target": tgt, "lines": lines or []})
        header.pop("templateTargetList", None)
        out[code] = {"header": header, "targets": targets}
    return out


# ------------------------------------------------------------------ 计划

def _key_by_int(rows, key):
    return index_by_int(rows, key)


def diff_template(src, tgt):
    """单模板三级 diff。返回 {action, header_changes, target_plans, tgt_only_*}。

    action ∈ create / update / same / refused（refused 时带 reason）。"""
    src_h, tgt_h = src["header"], (tgt or {}).get("header", {})
    reason = None
    if M.norm(src_h.get("tenantId")) not in (None, 0):
        reason = "源模板 tenantId=%r 非 0，v1 仅支持站点级（租户 0）模板" % src_h.get("tenantId")
    elif tgt and M.norm(tgt_h.get("tenantId")) not in (None, 0):
        reason = "目标模板 tenantId=%r 非 0，v1 仅支持站点级" % tgt_h.get("tenantId")
    elif tgt and (M.norm(src_h.get("templateType")) != M.norm(tgt_h.get("templateType"))):
        reason = ("模板类型不一致（%s → %s，客户端↔服务端），结构性变化不自动改"
                  % (M.norm(tgt_h.get("templateType")), M.norm(src_h.get("templateType"))))
    if reason:
        return {"action": "refused", "reason": reason, "header_changes": {},
                "target_plans": {}, "tgt_only_targets": [], "tgt_only_lines": []}

    src_f, tgt_f = pick_imp(src_h, HEADER_SYNC_FIELDS), pick_imp(tgt_h, HEADER_SYNC_FIELDS)
    header_changes = {f: {"src": src_f[f], "tgt": tgt_f[f]}
                      for f in HEADER_SYNC_FIELDS if src_f[f] != tgt_f[f]}
    target_plans = {}
    tgt_targets = {norm_imp("sheetIndex", t["target"].get("sheetIndex")): t
                   for t in (tgt or {}).get("targets", [])}
    for st in src["targets"]:
        idx = norm_imp("sheetIndex", st["target"].get("sheetIndex"))
        tt = tgt_targets.get(idx)
        sf, tf = (pick_imp(st["target"], TARGET_SYNC_FIELDS),
                  pick_imp(tt["target"], TARGET_SYNC_FIELDS) if tt else {})
        t_changes = {f: {"src": sf[f], "tgt": tf.get(f)}
                     for f in TARGET_SYNC_FIELDS if sf[f] != tf.get(f)}
        src_lines = _key_by_int(st["lines"], "columnIndex")
        tgt_lines = _key_by_int(tt["lines"], "columnIndex") if tt else {}
        line_plans = {}
        for c, srow in src_lines.items():
            trow = tgt_lines.get(c)
            slf, tlf = pick_imp(srow, LINE_SYNC_FIELDS), pick_imp(trow, LINE_SYNC_FIELDS) if trow else {}
            l_changes = {f: {"src": slf[f], "tgt": tlf.get(f)}
                         for f in LINE_SYNC_FIELDS if slf[f] != tlf.get(f)}
            line_plans[c] = {"action": "update" if (trow and l_changes) else
                             ("same" if trow else "create"),
                             "changes": l_changes, "src": srow, "tgt": trow}
        tgt_only = [trow for c, trow in tgt_lines.items() if c not in src_lines]
        target_plans[idx] = {"action": "update" if (tt and t_changes) else
                             ("same" if tt else "create"),
                             "changes": t_changes, "src": st, "tgt": tt,
                             "line_plans": line_plans, "tgt_only_lines": tgt_only}
    tgt_only_targets = [tt for idx, tt in tgt_targets.items()
                        if idx not in {norm_imp("sheetIndex", st["target"].get("sheetIndex"))
                                       for st in src["targets"]}]
    action = "create" if not tgt else ("update" if (header_changes or any(
        p["action"] == "update" or any(lp["action"] != "same" for lp in p["line_plans"].values())
        for p in target_plans.values())) else "same")
    return {"action": action, "header_changes": header_changes,
            "target_plans": target_plans,
            "tgt_only_targets": tgt_only_targets,
            "tgt_only_lines": [lp for p in target_plans.values() for lp in p["tgt_only_lines"]]}


def plan_templates(src_map, tgt_map, codes):
    plan = {}
    for code in codes:
        src = src_map.get(code)
        if src is None:
            plan[code] = {"action": "refused", "reason": "源环境不存在该 templateCode"}
            continue
        plan[code] = diff_template(src, tgt_map.get(code))
    return plan


def plan_work_count(plan, mode="upsert"):
    """工作量：upsert 只算 create/update/refused；align 连目标独有列一起算
    （删完才算对齐）。页/模板头的目标独有不计——永不删，只报告。"""
    n = 0
    for p in plan.values():
        if p["action"] in ("create", "update", "refused"):
            n += 1
        if mode == "align":
            n += len(p.get("tgt_only_lines") or [])
    return n


def find_tgt_only_lines(src, tgt):
    """执行时刻重算：目标有、源没有的列（仅页级对齐内的页）。返回 [(sheetIndex, columnIndex, 行)]。"""
    out = []
    for tt in (tgt or {}).get("targets", []):
        idx = norm_imp("sheetIndex", tt["target"].get("sheetIndex"))
        st = next((x for x in src["targets"]
                   if norm_imp("sheetIndex", x["target"].get("sheetIndex")) == idx), None)
        if st is None:
            continue          # 源没这页——页级差异，报告不删
        src_cols = set(_key_by_int(st["lines"], "columnIndex"))
        for c, lrow in _key_by_int(tt["lines"], "columnIndex").items():
            if c not in src_cols:
                out.append((idx, c, lrow))
    return out


def line_work_count(p):
    if p["action"] not in ("create", "update"):
        return 0
    if p["action"] == "create":
        return sum(len(st["lines"]) for st in p["src"]["targets"]) if "src" in p else 0
    return sum(1 for lp in p["line_plans"].values() if lp["action"] != "same") \
        if "line_plans" in p else 0


# ------------------------------------------------------------------ 请求体

def build_header_create_body(src):
    """新建模板头：头字段 + Sheet 页数组。必带 templateCode/tenantId/页 sheetIndex
    （后端校验非空，2026-12-10 DEV 实测）。"""
    body = {"templateCode": M.norm(src["header"].get("templateCode")),
            "tenantId": norm_imp("tenantId", src["header"].get("tenantId")) or 0}
    body.update(pick_imp(src["header"], HEADER_SYNC_FIELDS))
    body["templateTargetList"] = [
        dict(pick_imp(t["target"], TARGET_SYNC_FIELDS),
             sheetIndex=norm_imp("sheetIndex", t["target"].get("sheetIndex")),
             tenantId=norm_imp("tenantId", t["target"].get("tenantId")) or 0)
        for t in src["targets"]]
    return body


def build_header_update_body(src, tgt_header, tgt_targets_rows):
    """更新模板头：目标行整行回传（保 id/_token/版本）+ 同步字段覆盖 + 页合并。

    页合并：目标已有页带目标平台字段 + 源同步字段覆盖；源新页不带平台字段。"""
    body = dict(tgt_header)
    body.update(pick_imp(src["header"], HEADER_SYNC_FIELDS))
    body["templateCode"] = M.norm(src["header"].get("templateCode"))
    tgt_by_idx = index_by_int(tgt_targets_rows, "sheetIndex")
    merged = []
    for t in src["targets"]:
        idx = norm_imp("sheetIndex", t["target"].get("sheetIndex"))
        base = dict(tgt_by_idx.get(idx, {}))
        base.update(pick_imp(t["target"], TARGET_SYNC_FIELDS))
        if "id" in base:
            base["headerId"] = tgt_header.get("id")
        base["sheetIndex"] = idx
        base["tenantId"] = norm_imp("tenantId", t["target"].get("tenantId")) or 0
        merged.append(base)
    body["templateTargetList"] = merged
    return body


def build_line_create_body(src_line, enc_target_id):
    """新建列：必带 targetId/columnIndex/tenantId（后端校验，2026-12-10 DEV 实测）。"""
    body = {"targetId": enc_target_id,
            "columnIndex": norm_imp("columnIndex", src_line.get("columnIndex")),
            "tenantId": norm_imp("tenantId", src_line.get("tenantId")) or 0}
    body.update(pick_imp(src_line, LINE_SYNC_FIELDS))
    return body


def build_line_update_body(src_line, tgt_line):
    body = dict(tgt_line)
    body.update(pick_imp(src_line, LINE_SYNC_FIELDS))
    return body


# ------------------------------------------------------------------ 报告

def write_report(path, args, plan, executed=False, residual=None):
    def v(x):
        return "—" if x is None else repr(x)
    lines = ["# 导入模板迁移报告（imp_migrate）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 方向：`%s` → `%s`；范围：%s" % (
        args.frm, args.to, args.codes and "--codes %s" % args.codes or
        ("--prefix %s" % args.prefix if args.prefix else "（全部）")))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    lines.append("- 模式：%s" % (args.mode == "align" and
                                 "align（目标多余**列**会删；页/模板头永不删）" or
                                 "upsert（只增改，目标多余列只报告）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    del_cols = sum(len(p.get("tgt_only_lines") or []) for p in plan.values())
    lines.append("| 动作 | 数量 |")
    lines.append("|---|---|")
    for k, label in (("create", "新建"), ("update", "更新"), ("same", "一致"),
                     ("refused", "拒绝（需人工）")):
        lines.append("| %s | %d |" % (label, counts[k]))
    lines.append("| %s | %d |" % ("将删除列（align 才执行）" if args.mode == "align"
                                 else "目标独有列（不动）", del_cols))
    lines.append("")
    for code, p in plan.items():
        if p["action"] == "same":
            continue
        if p["action"] == "refused":
            lines.append("- **%s** 拒绝：%s" % (code, p["reason"]))
            continue
        tag = "新建" if p["action"] == "create" else "更新"
        lines.append("- **%s**（%s）" % (code, tag))
        if p["action"] == "create":
            for idx in sorted(p.get("target_plans", {})):
                tp = p["target_plans"][idx]
                st = tp["src"]
                lines.append("  - Sheet%s「%s」起始行 %s，列 %d 个"
                             % (st["target"].get("sheetIndex"), st["target"].get("sheetName"),
                                st["target"].get("startLine"), len(st["lines"])))
        else:
            for f, d in p.get("header_changes", {}).items():
                lines.append("  - 头 %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
            for idx, tp in p.get("target_plans", {}).items():
                if tp["action"] == "same" and not any(
                        lp["action"] != "same" for lp in tp["line_plans"].values()):
                    continue
                lines.append("  - Sheet%s（%s）" % (idx, tp["action"]))
                for f, d in tp["changes"].items():
                    lines.append("    - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
                for c, lp in tp["line_plans"].items():
                    if lp["action"] == "same":
                        continue
                    lines.append("    - 列%s（%s）" % (c, lp["action"]))
                    for f, d in lp["changes"].items():
                        lines.append("      - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        for t in p.get("tgt_only_targets", []):
            lines.append("  - 目标独有 Sheet%s（**不删**——产品无删页接口，人工决定；"
                         "整模板删了重建是唯一途径）" % t["target"].get("sheetIndex"))
        for lrow in p.get("tgt_only_lines", []):
            lines.append("  - 目标独有列%s「%s」%s"
                         % (lrow.get("columnIndex"), lrow.get("columnName"),
                            "（**align 将删除**）" if args.mode == "align"
                            else "（不删，人工决定）"))
    lines.append("")
    lines.append("> 模板权限分配（租户/用户/角色）不迁移；需要时在目标环境页面自行分配。")
    lines.append("> 本工具永不删除模板头/Sheet 页（产品无删页接口）；align 只删目标多余的**列**。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="导入模板（hzero himp）跨环境迁移："
                                        "按 templateCode 对齐，先 dry 后 --yes")
    ap.add_argument("--from", dest="frm", help="源环境名（需先登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（需先登记）")
    ap.add_argument("--codes", help="要迁的 templateCode，逗号分隔（如 RA.CUX_PAY_INFO_DETAIL）")
    ap.add_argument("--prefix", help="按 templateCode 前缀圈范围（如 RA.）")
    ap.add_argument("--mode", choices=("upsert", "align"), default="upsert",
                    help="upsert=只增改（默认，目标多余列只报告）；align=对齐，"
                         "目标多余的列也删掉（Sheet 页/模板头永不删，页级差异只报告）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry，不写）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/imp-template-migration/<时间戳>）")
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
    """拉一侧：列表 → 圈范围 → enrich（头详情+列）。返回 (rows, enriched_map)。"""
    rows = pull_headers(cfg, insecure=args.insecure)
    idx = index_by_code(rows)
    codes, _ = select_codes(idx.keys(), args)
    print("范围      %d 个（%s列表 %d 个）" % (len(codes), side, len(rows)))
    enriched = enrich_templates(cfg, [idx[c] for c in codes if c in idx],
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
        print("必须用 --codes <templateCode,...> 或 --prefix <前缀> 圈范围；导入模板不提供 --all。",
              file=sys.stderr)
        return 1

    cfg_src = ready_env(args.frm, args)
    cfg_tgt = ready_env(args.to, args)
    if cfg_src is None or cfg_tgt is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "imp-template-migration", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    print("拉取源环境 %s 模板列表 …" % args.frm)
    src_rows, src_map = pull_side(cfg_src, args, "源")
    print("拉取目标环境 %s 模板列表 …" % args.to)
    tgt_rows, tgt_map = pull_side(cfg_tgt, args, "目标")
    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump({"list": src_rows, "enriched": src_map}, f,
                  ensure_ascii=False, indent=1, default=str)
    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump({"list": tgt_rows, "enriched": tgt_map}, f,
                  ensure_ascii=False, indent=1, default=str)

    codes, wanted = select_codes(index_by_code(src_rows).keys(), args)
    plan = plan_templates(src_map, tgt_map, codes)
    for c in wanted:
        if c not in src_map:
            plan.setdefault(c, {"action": "refused", "reason": "源环境不存在该 templateCode"})
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan)

    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    del_cols = sum(len(p.get("tgt_only_lines") or []) for p in plan.values())
    print("")
    print("计划（%s，mode=%s）" % ("dry" if not args.yes else "执行", args.mode))
    print("  新建 %d | 更新 %d | 一致 %d | 拒绝 %d | 目标独有列 %d（%s）"
          % (counts["create"], counts["update"], counts["same"], counts["refused"],
             del_cols, "align 将删除" if args.mode == "align" else "只报告不删"))
    print("  报告     %s" % report_path)

    if plan_work_count(plan, args.mode) == 0:
        print("")
        print("无差异，目标环境已与源一致（范围内）。")
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python imp_migrate.py --from %s --to %s %s --yes%s"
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
        # 执行时刻刷新目标行（拿最新平台字段）
        tgt_rows_fresh = index_by_code(pull_headers(cfg_tgt, insecure=args.insecure))
        tgt_row_fresh = tgt_rows_fresh.get(code)
        tgt_map_fresh = {}
        if tgt_row_fresh is not None:
            tgt_map_fresh = enrich_templates(cfg_tgt, [tgt_row_fresh],
                                             insecure=args.insecure, timeout=args.timeout)
        tgt_fresh = tgt_map_fresh.get(code)

        if p["action"] == "create":
            obj = w("新建模板头 %s" % code, "POST", HEADER_PATH,
                    build_header_create_body(src))
            # 回读拿新头/页加密 id（POST 响应不含列，且页 id 以回读为准）
            rows2 = index_by_code(pull_headers(cfg_tgt, insecure=args.insecure))
            row2 = rows2.get(code)
            if row2 is None or not M.norm(row2.get("id")):
                errors.append("%s：新建后回读不到模板头，列未写" % code)
                continue
            detail2 = fetch_header_detail(cfg_tgt, code, M.norm(row2.get("id")),
                                          insecure=args.insecure, timeout=args.timeout)
            tgt_after_h = dict(row2)
            if isinstance(detail2, dict):
                tgt_after_h.update(detail2)
            targets_after = []
            for t in (detail2 or {}).get("templateTargetList") or []:
                targets_after.append({"target": t, "lines": []})
            tgt_fresh_after = {"header": tgt_after_h, "targets": targets_after}
            if not targets_after:
                # 服务端没级联建页：PUT 补（头整行 + 源页清单）
                body = build_header_update_body(src, tgt_after_h, [])
                w("补建 Sheet 页 %s" % code, "PUT", HEADER_PATH, body)
                detail3 = fetch_header_detail(cfg_tgt, code, M.norm(row2.get("id")),
                                              insecure=args.insecure, timeout=args.timeout)
                targets_after = [{"target": t, "lines": []}
                                 for t in (detail3 or {}).get("templateTargetList") or []]
                tgt_fresh_after = {"header": tgt_after_h, "targets": targets_after}
        else:
            if tgt_fresh is None:
                errors.append("%s：目标环境找不到该模板（执行期间被人删了？），跳过" % code)
                continue
            w("更新模板头 %s" % code, "PUT", HEADER_PATH,
              build_header_update_body(src, tgt_fresh["header"],
                                       [t["target"] for t in tgt_fresh["targets"]]))
            detail_f = fetch_header_detail(cfg_tgt, code,
                                           M.norm(tgt_fresh["header"].get("id")),
                                           insecure=args.insecure, timeout=args.timeout)
            tgt_fresh_after = dict(tgt_fresh)
            if isinstance(detail_f, dict):
                tgt_fresh_after["header"] = dict(tgt_fresh["header"])
                tgt_fresh_after["header"].update(detail_f)
                tgt_fresh_after["targets"] = [
                    {"target": t, "lines": []} for t in detail_f.get("templateTargetList") or []]

        # 写列：源页 → 新目标页的 targetId（按 sheetIndex 映射）
        tgt_t_by_idx = index_by_int([t["target"] for t in tgt_fresh_after["targets"]],
                                    "sheetIndex")
        for st in src["targets"]:
            idx = norm_imp("sheetIndex", st["target"].get("sheetIndex"))
            tt = tgt_t_by_idx.get(idx)
            enc_t = M.norm(tt.get("id")) if tt else None
            if not enc_t:
                errors.append("%s Sheet%s：目标环境无该页（id 拿不到），列未写" % (code, idx))
                continue
            tgt_lines_now = _key_by_int(
                pull_lines(cfg_tgt, code, enc_t, insecure=args.insecure,
                           timeout=args.timeout), "columnIndex")
            for c, srow in _key_by_int(st["lines"], "columnIndex").items():
                trow = tgt_lines_now.get(c)
                if trow is None:
                    w("新建列 %s Sheet%s 列%s" % (code, idx, c), "POST", LINE_PATH,
                      build_line_create_body(srow, enc_t))
                else:
                    slf, tlf = pick_imp(srow, LINE_SYNC_FIELDS), pick_imp(trow, LINE_SYNC_FIELDS)
                    if slf != tlf:
                        w("更新列 %s Sheet%s 列%s" % (code, idx, c), "PUT", LINE_PATH,
                          build_line_update_body(srow, trow))
                time.sleep(args.sleep)

    # ---- align：删目标独有列（页/模板头永不删，产品无删页接口）----
    if args.mode == "align":
        print("")
        print("对齐阶段（--mode align）：删除目标独有列 …")
        for code, p in plan.items():
            if p["action"] == "refused":
                continue
            src = src_map[code]
            rows_f = index_by_code(pull_headers(cfg_tgt, insecure=args.insecure))
            row_f = rows_f.get(code)
            if row_f is None or not M.norm(row_f.get("id")):
                continue
            tgt_f = enrich_templates(cfg_tgt, [row_f], insecure=args.insecure,
                                     timeout=args.timeout).get(code)
            if not tgt_f:
                continue
            for idx, c, lrow in find_tgt_only_lines(src, tgt_f):
                # 执行时刻重拉的目标行已带最新 _token/版本，整行回传 DELETE（204 无 body）
                w("删除列 %s Sheet%s 列%s" % (code, idx, c), "DELETE", LINE_PATH, dict(lrow))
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
    plan_after = plan_templates(src_map, tgt_map_after, codes)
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
    print("完成：范围内导入模板已对齐（%s），残差 0。快照留档于 %s" % (args.mode, snap_dir))
    print("（模板权限分配不迁移；需要时在目标环境页面自行分配。）")
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    src_h = {"templateCode": "RA.CUX_PAY_INFO_DETAIL", "id": "=HHH===",
             "templateName": "待付明细登记", "templateType": "C", "prefixPatch": "/hfins",
             "parseMode": "INDEX", "enabledFlag": 1, "fragmentFlag": 0,
             "batchCheckFlag": 0, "fileFormat": "", "tenantId": 0,
             "objectVersionNumber": 2, "_token": "T1"}
    src_t = {"id": "=TTT===", "headerId": "=HHH===", "sheetIndex": 0,
             "sheetName": "待付明细登记", "startLine": 2, "enabledFlag": 1, "tenantId": 0}
    src_l0 = {"id": "=L0===", "targetId": "=TTT===", "columnIndex": 0,
              "columnName": "来源单据编号", "columnCode": "sourceDocNum",
              "columnType": "String", "enabledFlag": 1, "nullableFlag": 0,
              "validateFlag": 1, "changeDataFlag": 0}
    src_l1 = dict(src_l0, id="=L1===", columnIndex=1, columnName="单据编号",
                  columnCode="docNumber", nullableFlag=1)
    src = {"header": src_h, "targets": [{"target": src_t, "lines": [src_l0, src_l1]}]}

    # 归一化：字符串数字按 int 对比；空串归 None；fileFormat trim
    assert norm_imp("enabledFlag", "1") == 1 == norm_imp("enabledFlag", 1)
    assert norm_imp("fileFormat", " ") is None and norm_imp("fileFormat", " CSV ") == "CSV"
    assert norm_imp("columnIndex", "0") == 0 and norm_imp("startLine", "2") == 2

    # 索引与范围选择
    idx = index_by_code([src_h, {"templateCode": " RA.OTHER "}])
    assert set(idx) == {"RA.CUX_PAY_INFO_DETAIL", "RA.OTHER"}
    a = parse_args(["--from", "u", "--to", "d", "--codes", "RA.CUX_PAY_INFO_DETAIL"])
    codes, wanted = select_codes(idx.keys(), a)
    assert codes == ["RA.CUX_PAY_INFO_DETAIL"] and wanted == ["RA.CUX_PAY_INFO_DETAIL"]
    assert index_by_int([{"sheetIndex": "0"}, {"sheetIndex": 1}], "sheetIndex") == \
        {0: {"sheetIndex": "0"}, 1: {"sheetIndex": 1}}

    # 计划：目标没有 → create（头+页+列全新建；header_changes 此时无意义）
    p = diff_template(src, None)
    assert p["action"] == "create"
    assert set(p["target_plans"]) == {0}
    assert all(lp["action"] == "create" for lp in p["target_plans"][0]["line_plans"].values())

    # 计划：两端一致 → same
    tgt_same = {"header": dict(src_h, id="=H2==="),
                "targets": [{"target": dict(src_t, id="=T2===", headerId="=H2==="),
                             "lines": [dict(src_l0, id="=A==="), dict(src_l1, id="=B===")]}]}
    p = diff_template(src, tgt_same)
    assert p["action"] == "same", p
    assert not p["tgt_only_lines"] and not p["tgt_only_targets"]

    # 计划：头字段变 + 列字段变 + 目标独有列
    tgt_up = {"header": dict(src_h, id="=H2===", templateName="改名"),
              "targets": [{"target": dict(src_t, id="=T2===", headerId="=H2==="),
                           "lines": [dict(src_l0, id="=A===", columnType="Multi"),
                                     dict(src_l1, id="=B===", columnIndex=1),
                                     dict(src_l0, id="=C===", columnIndex=2,
                                          columnCode="extraCol")]}]}
    p = diff_template(src, tgt_up)
    assert p["action"] == "update"
    assert set(p["header_changes"]) == {"templateName"}
    lp = p["target_plans"][0]["line_plans"]
    assert lp[0]["action"] == "update" and set(lp[0]["changes"]) == {"columnType"}
    assert lp[1]["action"] == "same"
    assert [l.get("columnCode") for l in p["tgt_only_lines"]] == ["extraCol"]

    # 计划：目标多一页 → tgt_only_targets（不删）
    tgt_extra = {"header": dict(src_h, id="=H2==="),
                 "targets": [{"target": dict(src_t, id="=T2==="), "lines": []},
                             {"target": dict(src_t, id="=T3===", sheetIndex=1),
                              "lines": []}]}
    p = diff_template(src, tgt_extra)
    assert [t["target"].get("sheetIndex") for t in p["tgt_only_targets"]] == [1]

    # 计划：结构性/租户拒绝
    p = diff_template(src, {"header": dict(src_h, templateType="S"), "targets": []})
    assert p["action"] == "refused" and "模板类型不一致" in p["reason"]
    p = diff_template({"header": dict(src_h, tenantId=9), "targets": []}, None)
    assert p["action"] == "refused" and "站点级" in p["reason"]
    plan = plan_templates({}, {}, ["NOPE"])
    assert plan["NOPE"]["action"] == "refused"

    # 请求体：新建头不带平台字段，页数组随行；tenantId/sheetIndex 必带（后端校验）
    body = build_header_create_body(src)
    assert body["templateCode"] == "RA.CUX_PAY_INFO_DETAIL" and body["parseMode"] == "INDEX"
    assert body["tenantId"] == 0
    assert "id" not in body and "objectVersionNumber" not in body and "_token" not in body
    assert len(body["templateTargetList"]) == 1
    assert body["templateTargetList"][0]["sheetName"] == "待付明细登记"
    assert body["templateTargetList"][0]["sheetIndex"] == 0
    assert body["templateTargetList"][0]["tenantId"] == 0
    assert "id" not in body["templateTargetList"][0]

    # 请求体：更新头保留目标平台字段 + 覆盖同步字段 + 页合并（旧页带平台字段，新页不带）
    tgt_h_row = dict(src_h, id="=H2===", templateName="旧名",
                     objectVersionNumber=7, _token="T2")
    body = build_header_update_body(src, tgt_h_row, [dict(src_t, id="=T2==="
                     , headerId="=H2===", objectVersionNumber=3, _token="T3", sheetName="旧页")])
    assert body["id"] == "=H2===" and body["objectVersionNumber"] == 7 and body["_token"] == "T2"
    assert body["templateName"] == "待付明细登记"
    assert body["templateTargetList"][0]["id"] == "=T2==="
    assert body["templateTargetList"][0]["sheetName"] == "待付明细登记"

    # 请求体：新页合并进更新头（目标无该页 → 不带平台字段）
    body = build_header_update_body(src, tgt_h_row, [])
    assert "id" not in body["templateTargetList"][0]

    # 请求体：列新建带目标页 targetId、columnIndex/tenantId，不带平台字段
    body = build_line_create_body(src_l1, "=T2NEW===")
    assert body["targetId"] == "=T2NEW===" and body["columnCode"] == "docNumber"
    assert body["columnIndex"] == 1 and body["tenantId"] == 0
    assert "id" not in body and "objectVersionNumber" not in body and "_token" not in body

    # 请求体：列更新保留目标行平台字段 + 覆盖同步字段
    tgt_l_row = dict(src_l1, id="=B===", objectVersionNumber=4, _token="T4",
                     columnType="Multi")
    body = build_line_update_body(src_l1, tgt_l_row)
    assert body["id"] == "=B===" and body["objectVersionNumber"] == 4 and body["_token"] == "T4"
    assert body["columnType"] == "String"

    # 残差：迁移成功后的状态再计划 → 0
    after = {"header": dict(src_h, id="=H3==="),
             "targets": [{"target": dict(src_t, id="=T3===", headerId="=H3==="),
                          "lines": [dict(src_l0, id="=X==="), dict(src_l1, id="=Y===")]}]}
    assert plan_work_count(plan_templates({"RA.CUX_PAY_INFO_DETAIL": src},
                                          {"RA.CUX_PAY_INFO_DETAIL": after},
                                          ["RA.CUX_PAY_INFO_DETAIL"])) == 0

    # align 语义：same 模板也可有删除工作（目标独有列）；upsert 不计、align 计
    tgt_extra2 = {"header": dict(src_h, id="=H2==="),
                  "targets": [{"target": dict(src_t, id="=T2===", headerId="=H2==="),
                               "lines": [dict(src_l0, id="=A==="),
                                         dict(src_l1, id="=B==="),
                                         dict(src_l0, id="=Z===", columnIndex=7,
                                              columnCode="extraCol7")]}]}
    plan = plan_templates({"RA.CUX_PAY_INFO_DETAIL": src},
                          {"RA.CUX_PAY_INFO_DETAIL": tgt_extra2},
                          ["RA.CUX_PAY_INFO_DETAIL"])
    assert plan["RA.CUX_PAY_INFO_DETAIL"]["action"] == "same"
    assert plan_work_count(plan, "upsert") == 0
    assert plan_work_count(plan, "align") == 1
    got = find_tgt_only_lines(src, tgt_extra2)
    assert [(idx, c) for idx, c, _ in got] == [(0, 7)]
    assert got[0][2]["columnCode"] == "extraCol7"

    # find_tgt_only_lines：源没有的页不算列差（页级差异报告不删）
    tgt_off_page = {"header": dict(src_h, id="=H2==="),
                    "targets": [{"target": dict(src_t, id="=T2===", headerId="=H2==="),
                                 "lines": []},
                                {"target": dict(src_t, id="=T9===", headerId="=H2===",
                                                sheetIndex=9),
                                 "lines": [dict(src_l0, id="=Q===", columnIndex=0)]}]}
    assert find_tgt_only_lines(src, tgt_off_page) == []

    # align 执行后：目标独有列删光 → 残差 0
    plan_after = plan_templates({"RA.CUX_PAY_INFO_DETAIL": src},
                                {"RA.CUX_PAY_INFO_DETAIL": tgt_same},
                                ["RA.CUX_PAY_INFO_DETAIL"])
    assert plan_work_count(plan_after, "align") == 0

    print("自检通过：归一化/索引选择/三级计划/拒绝/请求体/残差/align 语义 共 26 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
