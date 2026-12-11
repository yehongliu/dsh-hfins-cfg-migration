# -*- coding: utf-8 -*-
"""值集（LOV）跨环境迁移：UAT → PROD 一条命令。

基于 hfins_envs 登录库（与 hsae-suite 共用 .hfins/envs.local.json 登记），走 hpfm 平台接口：
读源环境值集（头 + IDP 明细，可选值集视图）→ 与目标环境按 lovCode/value 对比 →
dry-run 出差异清单 → --yes 执行（新建/更新/按模式删除）→ 回读验证 → 快照留档。

典型用法::

    python lov_migrate.py --selftest                          # 离线自检（不联网）
    python lov_migrate.py --list-envs                         # 看已登记环境
    python lov_migrate.py --from uat --to zhy --prefix RA.    # dry-run（默认）：按前缀
    python lov_migrate.py --from uat --to zhy --codes RA.PAY_TYPE,RA.SOURCE
    python lov_migrate.py --from uat --to zhy --all           # 全量（谨慎，先看 dry 报告）
    python lov_migrate.py --from uat --to zhy --prefix RA. --mode upsert --yes   # 执行：只增改
    python lov_migrate.py --from uat --to zhy --prefix RA. --mode align  --yes   # 执行：全量对齐（含删）

环境未登记时**首次运行会逐项提示输入**（API Base、前台地址、账号、密码），
登录成功才自动登记进本地配置（与 hsae-suite 共用同一份），之后一条命令直迁。
非交互/管道场景（Agent 调用）自动退码 2 并打印登记指引，或显式 --no-input。

设计原则（与 hsae-suite 一致）：
  - 跨环境按业务编码对齐（lovCode / value / viewCode），不认平台 ID；
  - HTTP 200 ≠ 成功，每次写完检查 body 的 failed/message，并回读验证；
  - 默认 dry-run，写 PROD 必须显式 --yes；
  - 每次运行都留快照（源/目标前后/差异单/执行日志），可追溯可回滚；
  - 技能与仓库不含任何地址与账号密码。

退出码：0 成功（dry 无差异或执行后残差为 0）；1 失败；2 环境未登记；3 dry-run 发现差异。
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

try:  # Windows 控制台统一 UTF-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ------------------------------------------------------------------ 常量

# 值集头：迁移/对比关注字段（lovCode 是键；平台字段 lovId/objectVersionNumber/审计字段不比）
HEADER_SYNC_FIELDS = [
    "lovName", "lovTypeCode", "routeName", "customUrl", "requestMethod",
    "customSql", "translationSql", "parentLovCode", "description",
    "valueField", "displayField", "mustPageFlag", "publicFlag",
    "enabledFlag", "encryptField", "decryptField",
]
# 值集明细：迁移/对比关注字段（value 是键）
VALUE_SYNC_FIELDS = [
    "meaning", "orderSeq", "tag", "description", "parentValue",
    "startDateActive", "endDateActive", "enabledFlag",
]
# 值集视图头：迁移/对比关注字段（viewCode 是键；lovId 单独按 lovCode 映射处理）
VIEW_SYNC_FIELDS = [
    "viewName", "valueField", "displayField", "childrenFieldName",
    "title", "pageSize", "height", "delayLoadFlag", "enabledFlag",
]
# 值集视图行：迁移/对比关注字段（fieldName 是行内键）
VIEW_LINE_SYNC_FIELDS = [
    "display", "tableFieldWidth", "orderSeq", "mobileOrderSeq",
    "dataType", "sourceCode", "queryFieldFlag", "tableFieldFlag", "enabledFlag",
]

INT_FIELDS = {"mustPageFlag", "publicFlag", "enabledFlag", "orderSeq",
              "pageSize", "height", "delayLoadFlag", "tableFieldWidth",
              "mobileOrderSeq", "queryFieldFlag", "tableFieldFlag"}
DATE_FIELDS = {"startDateActive", "endDateActive"}


class ApiError(RuntimeError):
    """接口调用失败（含 HTTP 非 2xx 与 200 但 body 报业务失败）。"""


# ------------------------------------------------------------------ 归一化

def norm(v):
    """字符串去空白、空串归 None；其他类型原样。"""
    if isinstance(v, str):
        s = v.strip()
        return s if s else None
    return v


def norm_cmp(field, v):
    """对比用归一化：文本 trim、数值 int、日期截到天。"""
    v = norm(v)
    if v is None:
        return None
    if field in INT_FIELDS:
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    if field in DATE_FIELDS:
        s = str(v)
        return s[:10] if len(s) >= 10 else s
    return v


def norm_body(field, v):
    """写接口用归一化：保持原值结构，只做 trim/空串归 None。"""
    v = norm(v)
    if v is None and field in ("mustPageFlag", "enabledFlag"):
        return 1
    if v is None and field == "publicFlag":
        return 1
    return v


def pick_sync(row, fields, body=False):
    """从源行挑出关注字段并归一化。body=True 用于构造写请求体。"""
    fn = norm_body if body else (lambda f, v: norm_cmp(f, v))
    out = {}
    for f in fields:
        out[f] = fn(f, row.get(f))
    return out


def row_missing_fields(row, fields):
    """列表响应可能不含全部字段（如 customSql）；缺哪些返回哪些。"""
    return [f for f in fields if f not in row]


# ------------------------------------------------------------------ 接口封装

def prefix_path(org, site):
    return "/hpfm/v1" if site else "/hpfm/v1/%s" % org


def api(cfg, method, path, body=None, desc="", insecure=False, timeout=90):
    """调 hpfm 接口；200 但 failed=True 也当失败抛出。返回解析后的 obj。"""
    status, obj = H.call(cfg, method, path, body=body,
                         timeout=timeout, insecure=insecure)
    if status == -1 and isinstance(obj, dict) and obj.get("transport_error"):
        raise ApiError("%s 请求失败：%s" % (desc or path, obj["transport_error"]))
    if isinstance(obj, dict) and obj.get("failed") is True:
        raise ApiError("%s 业务失败：HTTP %s %s %s" % (
            desc or path, status, obj.get("code", ""), str(obj.get("message", ""))[:200]))
    if not (200 <= status < 300):
        raise ApiError("%s HTTP %s：%s" % (desc or path, status, str(obj)[:200]))
    return obj


def paged(cfg, path, params=None, size=500, max_pages=400, desc="",
          insecure=False):
    """GET 分页接口聚齐所有行；兼容 content 分页对象与纯数组两种响应。"""
    rows, page = [], 0
    while True:
        q = dict(params or {})
        q["page"], q["size"] = page, size
        sep = "&" if "?" in path else "?"
        full = path + sep + urllib.parse.urlencode(q)
        obj = api(cfg, "GET", full, desc="%s(page=%d)" % (desc or path, page),
                  insecure=insecure)
        if isinstance(obj, list):
            rows.extend(obj)
            break
        if not isinstance(obj, dict) or "content" not in obj:
            raise ApiError("%s 响应非分页对象（keys=%s），接口形态与预期不符"
                           % (desc or path, list(obj)[:8] if isinstance(obj, dict) else type(obj).__name__))
        content = obj.get("content") or []
        rows.extend(content)
        total = obj.get("totalElements")
        if not content or len(content) < size:
            break
        if total is not None and len(rows) >= int(total):
            break
        page += 1
        if page > max_pages:
            raise ApiError("%s 翻页超过 %d 页，中止（疑似死循环）" % (desc or path, max_pages))
    return rows


# ------------------------------------------------------------------ 拉取

def pull_lov_index(cfg, org, site, insecure=False):
    """拉全部值集头列表（分页），返回 {lovCode: row}。只建索引，不补详情。"""
    p = prefix_path(org, site)
    rows = paged(cfg, p + "/lov-headers", desc="值集头列表", insecure=insecure)
    index = {}
    for r in rows:
        code = norm(r.get("lovCode"))
        if code:
            index[code] = r
    return index


def enrich_headers(cfg, index, scope, org, site, insecure=False):
    """给 index 中 scope 范围内的行补详情：列表 DTO 不全时（以字段是否缺失为准）。
    scope=None 补全部；范围外只用于存在性/tgt_only 判断，不需要比对字段。
    原地更新并返回 index。"""
    p = prefix_path(org, site)
    scope_set = set(scope) if scope is not None else None
    need_detail = [c for c, r in index.items()
                   if (scope_set is None or c in scope_set)
                   and row_missing_fields(r, HEADER_SYNC_FIELDS)]
    for i, code in enumerate(need_detail):
        r = index[code]
        lov_id = r.get("lovId")
        if lov_id is None:
            continue
        detail = api(cfg, "GET", "%s/lov-headers/%s" % (p, lov_id),
                     desc="值集头详情 %s" % code, insecure=insecure)
        if isinstance(detail, dict) and detail.get("lovCode"):
            index[code] = detail
        if (i + 1) % 50 == 0:
            print("  …详情补齐 %d/%d" % (i + 1, len(need_detail)))
    return index


def pull_lov_values(cfg, org, site, lov_id, code, insecure=False):
    """拉某个值集的全部明细行。"""
    p = prefix_path(org, site)
    return paged(cfg, "%s/lov-headers/%s/values" % (p, lov_id),
                 desc="值集明细 %s" % code, insecure=insecure)


def pull_views(cfg, org, site, scope_codes, lov_index, insecure=False):
    """拉值集视图（只留引用值集在范围内的），返回 [{header, lines}]。"""
    p = prefix_path(org, site)
    rows = paged(cfg, p + "/lov-view-headers", desc="值集视图列表", insecure=insecure)
    scope = set(scope_codes or [])
    id2code = {r.get("lovId"): norm(r.get("lovCode")) for r in lov_index.values()}
    views = []
    for r in rows:
        vcode = norm(r.get("viewCode"))
        if not vcode:
            continue
        lov_code = norm(r.get("lovCode")) or id2code.get(r.get("lovId"))
        if scope and (lov_code is None or lov_code not in scope):
            continue
        vh = r.get("viewHeaderId")
        lines = (api(cfg, "GET", "%s/lov-view-headers/%s/lines" % (p, vh),
                     desc="视图行 %s" % vcode, insecure=insecure)
                 if vh is not None else [])
        if not isinstance(lines, list):
            lines = lines.get("content") if isinstance(lines, dict) else []
        views.append({"header": r, "lovCode": lov_code, "lines": lines or []})
    return views


def pull_scope(cfg, org, site, codes, insecure=False):
    """拉一个环境中指定编码范围的值集（头 + IDP 明细）。返回 {code: {"header", "values"}}。"""
    headers = pull_lov_index(cfg, org, site, insecure=insecure)
    enrich_headers(cfg, headers, codes, org, site, insecure=insecure)
    out = {}
    for code in codes:
        row = headers.get(code)
        if row is None:
            out[code] = None
            continue
        item = {"header": row, "values": []}
        if norm(row.get("lovTypeCode")) == "IDP" and row.get("lovId") is not None:
            item["values"] = pull_lov_values(cfg, org, site, row["lovId"], code,
                                             insecure=insecure)
        out[code] = item
    return out


# ------------------------------------------------------------------ 对比

def diff_header(src, tgt, org_to):
    """对比单个值集头。返回 None=一致，或 {"action": create|update, "changes": {...}}。"""
    if tgt is None:
        return {"action": "create", "changes": None}
    changes = {}
    src_f = pick_sync(src, HEADER_SYNC_FIELDS)
    tgt_f = pick_sync(tgt, HEADER_SYNC_FIELDS)
    for f in HEADER_SYNC_FIELDS:
        s, t = src_f[f], tgt_f[f]
        if s != t:
            changes[f] = [s, t]
    # parentTenantId 只在有父值集时比较（父随迁时父租户应等于目标 org；无父时该字段无意义）
    if src.get("parentLovCode") and norm_cmp("x", org_to) != norm_cmp("x", tgt.get("parentTenantId")):
        changes["parentTenantId"] = [org_to, tgt.get("parentTenantId")]
    return {"action": "update", "changes": changes} if changes else None


def diff_values(src_rows, tgt_rows, mode):
    """对比明细。键=value。delete 仅 align 模式计入。"""
    def key(r):
        return norm(r.get("value"))
    src_by = {key(r): r for r in src_rows if key(r)}
    tgt_by = {key(r): r for r in tgt_rows if key(r)}
    create, update, delete = [], [], []
    same = 0
    for k, s in src_by.items():
        t = tgt_by.get(k)
        if t is None:
            create.append(s)
            continue
        changes = {}
        for f in VALUE_SYNC_FIELDS:
            if norm_cmp(f, s.get(f)) != norm_cmp(f, t.get(f)):
                changes[f] = [s.get(f), t.get(f)]
        if changes:
            update.append({"src": s, "tgt": t, "changes": changes})
        else:
            same += 1
    if mode == "align":
        for k, t in tgt_by.items():
            if k not in src_by:
                delete.append(t)
    return {"create": create, "update": update, "delete": delete, "same": same}


def diff_view(src_v, tgt_v):
    """对比视图（头按 viewCode 键）。返回 None=一致 或 {"action", "changes"}。"""
    if tgt_v is None:
        return {"action": "create", "changes": None}
    changes = {}
    for f in VIEW_SYNC_FIELDS:
        if norm_cmp(f, src_v["header"].get(f)) != norm_cmp(f, tgt_v["header"].get(f)):
            changes[f] = [src_v["header"].get(f), tgt_v["header"].get(f)]
    return {"action": "update", "changes": changes} if changes else None


def diff_view_lines(src_rows, tgt_rows, mode):
    """对比视图行。键=fieldName（视图内唯一）。"""
    def key(r):
        return norm(r.get("fieldName"))
    src_by = {key(r): r for r in src_rows if key(r)}
    tgt_by = {key(r): r for r in tgt_rows if key(r)}
    create, update, delete = [], [], []
    for k, s in src_by.items():
        t = tgt_by.get(k)
        if t is None:
            create.append(s)
            continue
        changes = {}
        for f in VIEW_LINE_SYNC_FIELDS:
            if norm_cmp(f, s.get(f)) != norm_cmp(f, t.get(f)):
                changes[f] = [s.get(f), t.get(f)]
        if changes:
            update.append({"src": s, "tgt": t, "changes": changes})
    if mode == "align":
        for k, t in tgt_by.items():
            if k not in src_by:
                delete.append(t)
    return {"create": create, "update": update, "delete": delete}


# ------------------------------------------------------------------ 排序

def topo_order(codes, header_by_code):
    """按 parentLovCode 链排序（父在前）。只处理集合内部依赖；环安全（环成员保持相对原序）。"""
    by = {c: header_by_code.get(c) for c in codes if header_by_code.get(c)}
    order, seen, temp = [], set(), set()

    def visit(code):
        if code in seen or code not in by:
            return
        if code in temp:      # 环：此点立即输出并标记，外层帧靠 seen 检查跳过重复
            temp.discard(code)
            seen.add(code)
            order.append(code)
            return
        temp.add(code)
        parent = norm(by[code].get("parentLovCode"))
        if parent and parent in by:
            visit(parent)
        temp.discard(code)
        if code not in seen:
            seen.add(code)
            order.append(code)

    for c in codes:
        visit(c)
    # 未进 order 的（理论不会发生）原样补在后面
    for c in codes:
        if c not in seen:
            order.append(c)
    return order


# ------------------------------------------------------------------ 计划构建

def build_plan(args, src_data, tgt_data, tgt_headers_full, src_views, tgt_views):
    """构建差异计划。src_data/tgt_data: {code: {"header","values"}|None}。"""
    mode = args.mode
    plan = {"lovs": [], "views": [], "tgt_only": []}
    for code, s in src_data.items():
        if s is None:
            continue  # 范围里源不存在的编码（--codes 手滑），报告里说明
        t = tgt_data.get(code)
        item = {"lovCode": code, "lovTypeCode": norm(s["header"].get("lovTypeCode"))}
        item["header"] = diff_header(s["header"], t["header"] if t else None, args.org)
        item["values"] = diff_values(s["values"], t["values"] if t else [], mode)
        item["src"] = s
        item["tgt"] = t
        plan["lovs"].append(item)
    # 目标独有 = 目标环境命中同一范围过滤条件、但源环境没有的编码（只报告，不删）
    for code in tgt_headers_full:
        if code in src_data:
            continue
        if args.codes_list:
            if code not in args.codes_list:
                continue
        elif args.prefix_list:
            if not any(code.startswith(p) for p in args.prefix_list):
                continue
        else:
            if args.exclude_list and any(code.startswith(p) for p in args.exclude_list):
                continue
        plan["tgt_only"].append(code)
    plan["tgt_only"] = sorted(set(plan["tgt_only"]))
    # 视图
    if args.with_views:
        src_by = {norm(v["header"].get("viewCode")): v for v in src_views}
        tgt_by = {norm(v["header"].get("viewCode")): v for v in tgt_views}
        for vcode, sv in src_by.items():
            tv = tgt_by.get(vcode)
            vplan = {"viewCode": vcode, "lovCode": sv.get("lovCode"),
                     "header": diff_view(sv, tv),
                     "lines": diff_view_lines(sv["lines"], tv["lines"] if tv else [], mode),
                     "src": sv, "tgt": tv}
            plan["views"].append(vplan)
    return plan


def plan_counts(plan):
    h = {"create": 0, "update": 0, "same": 0}
    v = {"create": 0, "update": 0, "delete": 0, "same": 0}
    for item in plan["lovs"]:
        if item["header"]:
            h[item["header"]["action"]] += 1
        else:
            h["same"] += 1
        v["create"] += len(item["values"]["create"])
        v["update"] += len(item["values"]["update"])
        v["delete"] += len(item["values"]["delete"])
        v["same"] += item["values"]["same"]
    w = {"create": 0, "update": 0, "same": 0,
         "line_create": 0, "line_update": 0, "line_delete": 0}
    for item in plan["views"]:
        if item["header"]:
            w[item["header"]["action"]] += 1
        else:
            w["same"] += 1
        w["line_create"] += len(item["lines"]["create"])
        w["line_update"] += len(item["lines"]["update"])
        w["line_delete"] += len(item["lines"]["delete"])
    return {"headers": h, "values": v, "views": w,
            "tgt_only": len(plan["tgt_only"])}


def has_work(plan):
    c = plan_counts(plan)
    return (c["headers"]["create"] + c["headers"]["update"]
            + c["values"]["create"] + c["values"]["update"] + c["values"]["delete"]
            + c["views"]["create"] + c["views"]["update"]
            + c["views"]["line_create"] + c["views"]["line_update"]
            + c["views"]["line_delete"]) > 0


# ------------------------------------------------------------------ 报告

def fmt_val(v):
    if v is None:
        return "—"
    if isinstance(v, str) and len(v) > 60:
        return v[:57] + "…"
    return str(v)


def write_report(path, args, plan, counts):
    lines = []
    ap = lines.append
    ap("# 值集迁移差异报告")
    ap("")
    ap("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    ap("- 迁移方向：`%s` → `%s`（organizationId=%s，%s）"
       % (args.frm, args.to, args.org, "站点级" if args.site else "租户级"))
    ap("- 范围：%s" % scope_desc(args))
    ap("- 模式：%s%s" % (args.mode, "（未执行，仅清单）" if not args.yes else ""))
    ap("")
    ap("## 汇总")
    ap("")
    ap("| 对象 | 新建 | 更新 | 删除 | 一致 |")
    ap("|---|---|---|---|---|")
    ap("| 值集头 | %d | %d | 0（不删头） | %d |"
       % (counts["headers"]["create"], counts["headers"]["update"], counts["headers"]["same"]))
    ap("| 值集明细 | %d | %d | %d | %d |"
       % (counts["values"]["create"], counts["values"]["update"],
          counts["values"]["delete"], counts["values"]["same"]))
    if args.with_views:
        ap("| 值集视图 | %d | %d | 0（不删头） | %d |"
           % (counts["views"]["create"], counts["views"]["update"], counts["views"]["same"]))
        ap("| 视图行 | %d | %d | %d | — |"
           % (counts["views"]["line_create"], counts["views"]["line_update"],
              counts["views"]["line_delete"]))
    ap("")
    if plan["tgt_only"]:
        ap("> 目标环境存在、源环境没有的值集编码 %d 个（本工具不删除值集头，仅列出备查）：%s"
           % (len(plan["tgt_only"]), "、".join(plan["tgt_only"][:40])
              + ("…" if len(plan["tgt_only"]) > 40 else "")))
        ap("")
    ap("## 明细")
    for item in plan["lovs"]:
        h = item["header"]
        vs = item["values"]
        head_txt = "一致" if not h else ("新建" if h["action"] == "create" else "更新")
        ap("")
        ap("### %s（%s）— 头：%s；明细 增 %d / 改 %d / 删 %d / 同 %d"
           % (item["lovCode"], item["lovTypeCode"] or "?", head_txt,
              len(vs["create"]), len(vs["update"]), len(vs["delete"]), vs["same"]))
        if h and h["action"] == "update":
            ap("")
            ap("| 字段 | 源值 | 目标值 |")
            ap("|---|---|---|")
            for f, (s, t) in sorted(h["changes"].items()):
                ap("| %s | %s | %s |" % (f, fmt_val(s), fmt_val(t)))
        for tag, rows in (("新增", vs["create"]), ("更新", vs["update"]), ("删除", vs["delete"])):
            if rows:
                ap("")
                ap("**明细·%s（%d）**" % (tag, len(rows)))
                ap("")
                ap("| value | meaning | orderSeq | 启用 | 有效期 |")
                ap("|---|---|---|---|---|")
                for r in rows:
                    src = r["src"] if isinstance(r, dict) and "src" in r else r
                    ap("| %s | %s | %s | %s | %s~%s |" % (
                        fmt_val(src.get("value")), fmt_val(src.get("meaning")),
                        fmt_val(src.get("orderSeq")),
                        fmt_val(src.get("enabledFlag")),
                        fmt_val(norm_cmp("startDateActive", src.get("startDateActive"))),
                        fmt_val(norm_cmp("endDateActive", src.get("endDateActive")))))
    for item in plan["views"]:
        h = item["header"]
        ls = item["lines"]
        head_txt = "一致" if not h else ("新建" if h["action"] == "create" else "更新")
        ap("")
        ap("### 视图 %s（值集 %s）— 头：%s；行 增 %d / 改 %d / 删 %d"
           % (item["viewCode"], item.get("lovCode") or "?", head_txt,
              len(ls["create"]), len(ls["update"]), len(ls["delete"])))
    ap("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def scope_desc(args):
    if args.codes:
        return "--codes %s（%d 个）" % (args.codes, len(args.codes_list))
    if args.prefix:
        return "--prefix %s" % args.prefix
    return "--all（源环境全部值集）"


# ------------------------------------------------------------------ 执行

class ExecLog(object):
    def __init__(self, path):
        self.path = path
        self.calls = []

    def add(self, action, method, path, body, ok, note=""):
        self.calls.append({"ts": datetime.datetime.now().strftime("%H:%M:%S"),
                           "action": action, "method": method, "path": path,
                           "body": body, "ok": ok, "note": str(note)[:200]})
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(self.calls[-1], ensure_ascii=False) + "\n")


def find_header_by_code(cfg, org, site, code, insecure=False):
    """新建后拿不到 lovId 时，按编码回查目标环境头。"""
    p = prefix_path(org, site)
    rows = paged(cfg, p + "/lov-headers", params={"lovCode": code}, size=100,
                 desc="回查 %s" % code, insecure=insecure)
    for r in rows:
        if norm(r.get("lovCode")) == code:
            return r
    return None


def execute(args, plan, cfg_to, org, site, snap_dir, insecure=False):
    """按计划写目标环境。头（拓扑序）→ 明细 → 视图。"""
    p = prefix_path(org, site)
    xlog = ExecLog(os.path.join(snap_dir, "execute.log"))
    sleep = args.sleep

    def w(action, method, path, body, note=""):
        try:
            api(cfg_to, method, path, body=body, desc=action,
                insecure=insecure, timeout=args.timeout)
            xlog.add(action, method, path, body, True, note)
            return True, None
        except ApiError as e:
            xlog.add(action, method, path, body, False, e)
            return False, str(e)

    header_by_code = {item["lovCode"]: item["src"]["header"] for item in plan["lovs"]}
    order = topo_order([i["lovCode"] for i in plan["lovs"]], header_by_code)
    by_code = {i["lovCode"]: i for i in plan["lovs"]}

    # 目标 lovId 映射（新建后回填）
    tgt_lov_ids = {}
    for code, item in by_code.items():
        if item["tgt"]:
            tgt_lov_ids[code] = item["tgt"]["header"].get("lovId")

    errors = []

    # ---- 值集头 ----
    for code in order:
        item = by_code[code]
        h = item["header"]
        if not h:
            continue
        src = item["src"]["header"]
        if h["action"] == "create":
            body = {"lovCode": code, "tenantId": int(org or 0)}
            body.update(pick_sync(src, HEADER_SYNC_FIELDS, body=True))
            body.pop("parentTenantId", None)
            if src.get("parentLovCode"):
                body["parentTenantId"] = int(org or 0)
            ok, err = w("新建值集头 %s" % code, "POST", p + "/lov-headers", body)
            if not ok and ("存在" in (err or "") or "duplicate" in (err or "").lower()
                           or "unique" in (err or "").lower()):
                row = find_header_by_code(cfg_to, org, site, code, insecure=insecure)
                if row:
                    tgt_lov_ids[code] = row.get("lovId")
                    body_u = dict(body)
                    body_u["lovId"] = row.get("lovId")
                    body_u["objectVersionNumber"] = row.get("objectVersionNumber")
                    ok, err = w("新建冲突转更新 %s" % code, "PUT", p + "/lov-headers", body_u)
            if ok:
                row = find_header_by_code(cfg_to, org, site, code, insecure=insecure)
                if row:
                    tgt_lov_ids[code] = row.get("lovId")
            else:
                errors.append("值集头 %s：%s" % (code, err))
        else:
            tgt_h = item["tgt"]["header"]
            body = {"lovCode": code, "lovId": tgt_h.get("lovId"),
                    "objectVersionNumber": tgt_h.get("objectVersionNumber"),
                    "tenantId": tgt_h.get("tenantId", int(org or 0))}
            body.update(pick_sync(src, HEADER_SYNC_FIELDS, body=True))
            body.pop("parentTenantId", None)
            if src.get("parentLovCode"):
                body["parentTenantId"] = int(org or 0)
            ok, err = w("更新值集头 %s" % code, "PUT", p + "/lov-headers", body)
            if not ok:
                errors.append("值集头 %s：%s" % (code, err))
        time.sleep(sleep)

    # ---- 值集明细 ----
    for code in order:
        item = by_code[code]
        lov_id = tgt_lov_ids.get(code)
        tenant = int(org or 0)
        vs = item["values"]
        has_value_work = bool(vs["create"] or vs["update"] or vs["delete"])
        if lov_id is None:
            if has_value_work:
                errors.append("明细 %s 跳过：目标环境拿不到 lovId（头未建成/回查失败）" % code)
            continue
        for srow in vs["create"]:
            body = {"value": srow.get("value"), "lovId": lov_id, "lovCode": code,
                    "tenantId": tenant}
            body.update(pick_sync(srow, VALUE_SYNC_FIELDS, body=True))
            ok, err = w("新增明细 %s.%s" % (code, srow.get("value")),
                        "POST", p + "/lov-values", body)
            if not ok:
                errors.append("明细 %s.%s：%s" % (code, srow.get("value"), err))
            time.sleep(sleep)
        for u in vs["update"]:
            srow, trow = u["src"], u["tgt"]
            body = {"value": srow.get("value"),
                    "lovValueId": trow.get("lovValueId"),
                    "objectVersionNumber": trow.get("objectVersionNumber"),
                    "lovId": lov_id, "lovCode": code,
                    "tenantId": trow.get("tenantId", tenant)}
            body.update(pick_sync(srow, VALUE_SYNC_FIELDS, body=True))
            ok, err = w("更新明细 %s.%s" % (code, srow.get("value")),
                        "PUT", p + "/lov-values", body)
            if not ok:
                errors.append("明细 %s.%s：%s" % (code, srow.get("value"), err))
            time.sleep(sleep)
        if vs["delete"]:
            ok, err = w("删除明细 %s（%d 行）" % (code, len(vs["delete"])),
                        "DELETE", p + "/lov-values", vs["delete"])
            if not ok:
                errors.append("删除明细 %s：%s" % (code, err))
            time.sleep(sleep)

    # ---- 值集视图 ----
    if args.with_views:
        for vp in plan["views"]:
            vcode = vp["viewCode"]
            lov_code = vp.get("lovCode")
            tgt_lov_id = tgt_lov_ids.get(lov_code)
            if tgt_lov_id is None:
                # 目标按编码再找一次（值集可能本轮没迁但目标已有）
                row = find_header_by_code(cfg_to, org, site, lov_code,
                                          insecure=insecure) if lov_code else None
                if row:
                    tgt_lov_id = row.get("lovId")
                else:
                    errors.append("视图 %s 跳过：目标环境找不到值集 %s" % (vcode, lov_code))
                    continue
            sh = vp["src"]["header"]
            if vp["header"] and vp["header"]["action"] == "create":
                body = {"viewCode": vcode, "tenantId": int(org or 0),
                        "lovId": tgt_lov_id,
                        "delayLoadFlag": norm_body("delayLoadFlag", sh.get("delayLoadFlag")) or 0,
                        "enabledFlag": norm_body("enabledFlag", sh.get("enabledFlag")) or 1,
                        "pageSize": norm_body("pageSize", sh.get("pageSize")) or 10}
                body.update(pick_sync(sh, ["viewName", "valueField", "displayField",
                                           "childrenFieldName", "title", "height"],
                                      body=True))
                ok, err = w("新建视图头 %s" % vcode, "POST", p + "/lov-view-headers", body)
                if not ok:
                    errors.append("视图 %s：%s" % (vcode, err))
                    continue
                row = None
                try:
                    row = find_view_by_code(cfg_to, org, site, vcode, insecure=insecure)
                except ApiError as e:
                    errors.append("视图 %s 回查失败：%s" % (vcode, e))
                if row is None:
                    errors.append("视图 %s 新建后回查不到 viewHeaderId，行未迁移" % vcode)
                    continue
                tgt_vh = row.get("viewHeaderId")
            elif vp["header"]:
                th = vp["tgt"]["header"]
                tgt_vh = th.get("viewHeaderId")
                body = {"viewCode": vcode, "viewHeaderId": tgt_vh,
                        "objectVersionNumber": th.get("objectVersionNumber"),
                        "tenantId": th.get("tenantId", int(org or 0)),
                        "lovId": tgt_lov_id}
                body.update(pick_sync(sh, VIEW_SYNC_FIELDS, body=True))
                ok, err = w("更新视图头 %s" % vcode, "PUT", p + "/lov-view-headers", body)
                if not ok:
                    errors.append("视图 %s：%s" % (vcode, err))
            else:
                tgt_vh = vp["tgt"]["header"].get("viewHeaderId")
            # 视图行
            ls = vp["lines"]
            tenant = int(org or 0)
            for lrow in ls["create"]:
                body = {"lovId": tgt_lov_id, "viewHeaderId": tgt_vh, "tenantId": tenant}
                body.update(pick_sync(lrow, VIEW_LINE_SYNC_FIELDS, body=True))
                body["fieldName"] = norm(lrow.get("fieldName"))
                ok, err = w("新增视图行 %s.%s" % (vcode, lrow.get("fieldName")),
                            "POST", p + "/lov-view-lines", body)
                if not ok:
                    errors.append("视图行 %s.%s：%s" % (vcode, lrow.get("fieldName"), err))
                time.sleep(sleep)
            for u in ls["update"]:
                srow, trow = u["src"], u["tgt"]
                body = {"viewLineId": trow.get("viewLineId"),
                        "objectVersionNumber": trow.get("objectVersionNumber"),
                        "viewHeaderId": tgt_vh,
                        "tenantId": trow.get("tenantId", tenant),
                        "lovId": tgt_lov_id,
                        "fieldName": norm(srow.get("fieldName"))}
                body.update(pick_sync(srow, VIEW_LINE_SYNC_FIELDS, body=True))
                ok, err = w("更新视图行 %s.%s" % (vcode, srow.get("fieldName")),
                            "PUT", p + "/lov-view-lines", body)
                if not ok:
                    errors.append("视图行 %s.%s：%s" % (vcode, srow.get("fieldName"), err))
                time.sleep(sleep)
            if ls["delete"]:
                ok, err = w("删除视图行 %s（%d 行）" % (vcode, len(ls["delete"])),
                            "DELETE", p + "/lov-view-lines", ls["delete"])
                if not ok:
                    errors.append("删除视图行 %s：%s" % (vcode, err))
                time.sleep(sleep)
    return errors


def find_view_by_code(cfg, org, site, view_code, insecure=False):
    p = prefix_path(org, site)
    rows = paged(cfg, p + "/lov-view-headers", params={"viewCode": view_code},
                 size=100, desc="回查视图 %s" % view_code, insecure=insecure)
    for r in rows:
        if norm(r.get("viewCode")) == view_code:
            return r
    return None


# ------------------------------------------------------------------ 自检

def selftest():
    """离线自检：不联网，只测归一化/对比/排序逻辑与 CLI 守卫。"""
    problems = []

    def check(cond, msg):
        if not cond:
            problems.append(msg)

    # 归一化
    check(norm("  ") is None, "norm 空白串应归 None")
    check(norm(" A ") == "A", "norm 应去空白")
    check(norm_cmp("orderSeq", "3") == 3, "数值字段应转 int")
    check(norm_cmp("startDateActive", "2020-01-01 00:00:00") == "2020-01-01",
          "日期应截到天")
    check(norm_cmp("meaning", None) is None, "None 保持 None")
    check(norm_body("enabledFlag", None) == 1, "enabledFlag 缺省应为 1")
    check(norm_body("mustPageFlag", None) == 1, "mustPageFlag 缺省应为 1")

    # 头对比
    src = {"lovCode": "A", "lovName": "名称", "lovTypeCode": "IDP", "mustPageFlag": 1,
           "publicFlag": 1, "enabledFlag": 1, "customSql": None, "parentLovCode": None}
    tgt_same = dict(src, lovId=1, objectVersionNumber=1)
    check(diff_header(src, tgt_same, 0) is None, "字段一致时头 diff 应为 None")
    tgt_diff = dict(src, lovName="改名")
    d = diff_header(src, tgt_diff, 0)
    check(d and d["action"] == "update" and "lovName" in d["changes"],
          "名称不同应报 update+changes")
    check(diff_header(src, None, 0)["action"] == "create", "目标缺失应报 create")
    # parentTenantId 映射
    src_p = dict(src, parentLovCode="P", parentTenantId=0)
    tgt_p = dict(src, parentLovCode="P", parentTenantId=0)
    check(diff_header(src_p, tgt_p, 0) is None, "父租户按 org 映射后应一致")
    tgt_p9 = dict(src, parentLovCode="P", parentTenantId=9)
    d = diff_header(src_p, tgt_p9, 0)
    check(d and "parentTenantId" in d["changes"], "父租户不同应报差异")

    # 明细对比
    s_rows = [{"value": "Y", "meaning": "是", "orderSeq": 1, "enabledFlag": 1,
               "startDateActive": "2020-01-01 00:00:00"},
              {"value": "N", "meaning": "否", "orderSeq": 2, "enabledFlag": 1}]
    t_rows = [{"value": "Y", "meaning": "是", "orderSeq": 1, "enabledFlag": 1,
               "startDateActive": "2020-01-01"},
              {"value": "OLD", "meaning": "旧值", "orderSeq": 3, "enabledFlag": 0}]
    r = diff_values(s_rows, t_rows, "upsert")
    check(len(r["create"]) == 1 and r["create"][0]["value"] == "N", "应识别新增 N")
    check(len(r["update"]) == 0, "日期格式不同应视为一致")
    check(len(r["delete"]) == 0, "upsert 模式不计删除")
    r = diff_values(s_rows, t_rows, "align")
    check(len(r["delete"]) == 1 and r["delete"][0]["value"] == "OLD", "align 应识别删除 OLD")
    t_rows2 = [dict(t_rows[0], meaning="耶"), t_rows[1]]
    r = diff_values(s_rows, t_rows2, "upsert")
    check(len(r["update"]) == 1 and "meaning" in r["update"][0]["changes"],
          "含义不同应报 update")
    r = diff_values(s_rows, [], "align")
    check(len(r["create"]) == 2 and r["delete"] == [], "目标空时全部为新增")

    # 视图行对比
    sl = [{"fieldName": "code", "display": "编码", "orderSeq": 1, "tableFieldWidth": 100}]
    tl = [{"fieldName": "code", "display": "编码", "orderSeq": 1, "tableFieldWidth": 100},
          {"fieldName": "extra", "display": "多余", "orderSeq": 2, "tableFieldWidth": 50}]
    r = diff_view_lines(sl, tl, "upsert")
    check(len(r["delete"]) == 0, "upsert 模式视图行不计删除")
    r = diff_view_lines(sl, tl, "align")
    check(len(r["delete"]) == 1 and r["delete"][0]["fieldName"] == "extra",
          "align 模式应识别多余视图行")

    # 拓扑排序
    hb = {"A": {"lovCode": "A", "parentLovCode": "B"},
          "B": {"lovCode": "B", "parentLovCode": None},
          "C": {"lovCode": "C", "parentLovCode": "A"},
          "X": {"lovCode": "X", "parentLovCode": "EXT"}}     # 外部父
    o = topo_order(["A", "B", "C"], hb)
    check(o.index("B") < o.index("A") < o.index("C"), "父应排在子前：%s" % o)
    hb_cyc = {"A": {"lovCode": "A", "parentLovCode": "B"},
              "B": {"lovCode": "B", "parentLovCode": "A"}}
    o = topo_order(["A", "B"], hb_cyc)
    check(sorted(o) == ["A", "B"], "环不应死循环：%s" % o)
    check(topo_order(["EXT2"], hb) == ["EXT2"], "未知编码原样输出")

    # 计划汇总
    plan = {"lovs": [
        {"lovCode": "A", "lovTypeCode": "IDP", "header": {"action": "create", "changes": None},
         "values": {"create": [{"value": "1"}], "update": [], "delete": [], "same": 0},
         "src": {"header": hb["A"], "values": []}, "tgt": None},
        {"lovCode": "B", "lovTypeCode": "IDP", "header": None,
         "values": {"create": [], "update": [], "delete": [{"value": "z"}], "same": 3},
         "src": {"header": hb["B"], "values": []}, "tgt": {"header": hb["B"], "values": []}},
    ], "views": [], "tgt_only": ["GHOST"]}
    c = plan_counts(plan)
    check(c["headers"]["create"] == 1 and c["headers"]["same"] == 1, "头计数不对：%s" % c["headers"])
    check(c["values"]["create"] == 1 and c["values"]["delete"] == 1 and c["values"]["same"] == 3,
          "明细计数不对：%s" % c["values"])
    check(has_work(plan), "有差异时 has_work 应为 True")

    if problems:
        for p in problems:
            print("FAIL %s" % p)
        print("自检失败：%d 项。" % len(problems))
        return 1
    print("自检通过：归一化/头明细视图对比/拓扑排序/计划汇总 共 %d 组断言全过。" % 22)
    return 0


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="值集（LOV）跨环境迁移：dry-run 差异清单 → --yes 执行 → 回读验证")
    ap.add_argument("--from", dest="frm", help="源环境名（如 uat，需先在 hfins_token.py 登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（如 zhy）")
    ap.add_argument("--codes", help="只迁这些值集编码，逗号分隔（大小写不敏感）")
    ap.add_argument("--prefix", help="只迁这些前缀的值集，逗号分隔（如 RA.,HFINS.）")
    ap.add_argument("--all", action="store_true", help="源环境全部值集（谨慎）")
    ap.add_argument("--exclude-prefix", dest="exclude_prefix",
                    help="剔除这些前缀（逗号分隔），仅配合 --all 使用")
    ap.add_argument("--mode", choices=["dry", "upsert", "align"], default="dry",
                    help="dry=只出清单（默认）；upsert=只增改不删；align=全量对齐（多余的删）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（upsert/align 必须显式给）")
    ap.add_argument("--with-views", dest="with_views", action="store_true",
                    help="连值集视图（lov-view-headers/lines）一起迁")
    ap.add_argument("--org", default="0", help="organizationId（租户级路径段），默认 0")
    ap.add_argument("--site", action="store_true", help="站点级部署（URL 无组织段）")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--size", type=int, default=500, help="分页大小，默认 500")
    ap.add_argument("--timeout", type=int, default=90, help="请求超时秒数")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--no-input", dest="no_input", action="store_true",
                    help="环境未登记时不提示输入，直接打印登记指引并退出（脚本/Agent 用）")
    ap.add_argument("--mask", action="store_true",
                    help="交互输入密码时不回显（仅限真实终端；管道/Agent 别加）")
    ap.add_argument("--snap-dir", dest="snap_dir", help="快照目录（默认 .tmp/lov-migration/<时间戳>）")
    ap.add_argument("--list-envs", dest="list_envs", action="store_true", help="列出已登记环境")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    args = ap.parse_args(argv)
    args.codes_list = ([c.strip().upper() for c in args.codes.split(",") if c.strip()]
                       if args.codes else [])
    args.prefix_list = ([p.strip().upper() for p in args.prefix.split(",") if p.strip()]
                        if args.prefix else [])
    args.exclude_list = ([p.strip().upper() for p in args.exclude_prefix.split(",") if p.strip()]
                         if args.exclude_prefix else [])
    return args


def main(argv=None):
    args = parse_args(argv)

    if args.selftest:
        return selftest()

    if args.list_envs:
        envs = H.environments(args.config)
        print("%-10s %-8s %-10s %s" % ("env", "状态", "账号", "API Base"))
        for name, cfg in envs.items():
            print("%-10s %-8s %-10s %s" % (
                name, "已登记" if cfg.get("configured") else "待登记",
                (cfg.get("username") or "—")[:3] + "…", cfg.get("api_base") or "—"))
        print("")
        print("配置文件  %s" % H.config_path(args.config))
        return 0

    # ---- 参数守卫 ----
    if not args.frm or not args.to:
        print("必须同时给 --from <源环境> 与 --to <目标环境>", file=sys.stderr)
        return 1
    if args.frm.strip().lower() == args.to.strip().lower():
        print("源环境与目标环境不能相同（%s）" % args.frm, file=sys.stderr)
        return 1
    if not (args.codes_list or args.prefix_list or args.all):
        print("必须指定迁移范围：--codes <编码> / --prefix <前缀> / --all 三选一。\n"
              "先跑一次小范围 dry-run 看差异清单，再决定是否 --yes 执行。", file=sys.stderr)
        return 1
    if args.mode != "dry" and not args.yes:
        print("模式为 %s 但未给 --yes：拒绝写操作。请先 dry-run 看清单，确认后加 --yes 重跑。"
              % args.mode, file=sys.stderr)
        return 1
    if args.yes and args.mode == "dry":
        print("--yes 只在 --mode upsert|align 下有意义（dry 不写任何数据，去掉 --yes 即可）。",
              file=sys.stderr)
        return 1
    if not args.site:
        try:
            int(args.org)
        except (TypeError, ValueError):
            print("--org 必须是数字（organizationId），当前值：%r" % args.org, file=sys.stderr)
            return 1

    # ---- 环境就绪（未登记 → 交互提示输入，登录成功才登记；非交互退码 2 给指引）----
    def print_setup(err):
        print("环境 %s 未登记：%s" % (err.name, err.reason), file=sys.stderr)
        print("需要 4 项（不存进技能目录）：API Base、前台地址（可空）、账号、密码。", file=sys.stderr)
        print("两种继续方式：", file=sys.stderr)
        print("  1) 在交互终端里重跑本命令 → 会逐项提示输入，登录成功后自动登记；", file=sys.stderr)
        print("  2) 拿到答案后非交互登记：", file=sys.stderr)
        print("     python hfins_token.py --env %s --base <API Base> --host <前台地址>"
              " --user <账号> --pass <密码>" % err.name, file=sys.stderr)
        print("本地配置文件：%s" % H.config_path(args.config), file=sys.stderr)

    def ready(env_name):
        """解析环境；未登记时交互补齐并登记。返回 (cfg, exit_code)。"""
        try:
            return H.resolve(env=env_name, config=args.config), 0
        except H.NeedsSetup as err:
            if args.no_input:
                print_setup(err)
                return None, 2
            try:
                cfg = H.prompt_missing(err, mask=args.mask)
            except (EOFError, OSError):
                print("", file=sys.stderr)
                print("[无法读取输入] 当前不是可交互终端，改为按指引登记：", file=sys.stderr)
                print("", file=sys.stderr)
                print_setup(err)
                return None, 2
            try:
                data = H.login(cfg, method=cfg.get("method") or "auto",
                               timeout=30, insecure=args.insecure)
            except H.LoginError as e:
                print("环境 %s 登录失败：%s" % (env_name, e), file=sys.stderr)
                print("未写入本地配置（避免把错地址/错密码记下来）。核对后重跑本命令。",
                      file=sys.stderr)
                return None, 1
            H.save_cache(cfg, data)
            H.register_env(cfg, args.config)
            print("已登记    %s → %s（登录 %s，token 已缓存）"
                  % (cfg.get("name"), H.config_path(args.config), data.get("source")))
            return cfg, 0

    cfg_from, rc = ready(args.frm)
    if cfg_from is None:
        return rc
    cfg_to, rc = ready(args.to)
    if cfg_to is None:
        return rc

    print("环境      %s → %s" % (cfg_from.get("name"), cfg_to.get("name")))
    print("路径      org=%s%s" % (args.org, "（站点级）" if args.site else ""))

    # ---- 建快照目录 ----
    if args.snap_dir:
        snap_dir = args.snap_dir
    else:
        snap_dir = os.path.join(".tmp", "lov-migration",
                                datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    # ---- 0) 源端拉取 + 圈范围 ----
    print("拉取源环境值集头 …")
    src_headers = pull_lov_index(cfg_from, args.org, args.site, insecure=args.insecure)
    if args.codes_list:
        scope = [c for c in args.codes_list if c in src_headers]
        missing = [c for c in args.codes_list if c not in src_headers]
        if missing:
            print("[warn] 源环境不存在这些编码：%s" % "、".join(missing), file=sys.stderr)
    elif args.prefix_list:
        scope = [c for c in src_headers if any(c.startswith(p) for p in args.prefix_list)]
    else:
        scope = list(src_headers.keys())
        if args.exclude_list:
            scope = [c for c in scope
                     if not any(c.startswith(p) for p in args.exclude_list)]
    if not scope:
        print("范围内没有值集，结束。（范围：%s）" % scope_desc(args))
        return 0
    print("范围      %s" % scope_desc(args))
    print("源环境    %d 个值集头" % len(scope))
    # 范围定了才补详情：只补范围内编码，避免全量逐个 GET（列表 DTO 缺字段的环境尤甚）
    enrich_headers(cfg_from, src_headers, scope, args.org, args.site, insecure=args.insecure)

    src_data = {}
    for i, code in enumerate(scope):
        row = src_headers[code]
        item = {"header": row, "values": []}
        if norm(row.get("lovTypeCode")) == "IDP" and row.get("lovId") is not None:
            item["values"] = pull_lov_values(cfg_from, args.org, args.site,
                                             row["lovId"], code, insecure=args.insecure)
        src_data[code] = item
        if (i + 1) % 20 == 0:
            print("  …源明细 %d/%d" % (i + 1, len(scope)))

    src_views = []
    if args.with_views:
        print("拉取源环境值集视图 …")
        src_views = pull_views(cfg_from, args.org, args.site, scope, src_headers,
                               insecure=args.insecure)
        print("源环境    %d 个视图" % len(src_views))

    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump({"lovs": src_data, "views": src_views}, f, ensure_ascii=False, indent=1)

    # ---- 1) 目标端拉取 ----
    print("拉取目标环境值集头 …")
    tgt_headers = pull_lov_index(cfg_to, args.org, args.site, insecure=args.insecure)
    enrich_headers(cfg_to, tgt_headers, scope, args.org, args.site, insecure=args.insecure)
    tgt_data = {}
    for i, code in enumerate(scope):
        row = tgt_headers.get(code)
        if row is None:
            tgt_data[code] = None
            continue
        item = {"header": row, "values": []}
        if norm(row.get("lovTypeCode")) == "IDP" and row.get("lovId") is not None:
            item["values"] = pull_lov_values(cfg_to, args.org, args.site,
                                             row["lovId"], code, insecure=args.insecure)
        tgt_data[code] = item
        if (i + 1) % 20 == 0:
            print("  …目标明细 %d/%d" % (i + 1, len(scope)))

    tgt_views = []
    if args.with_views:
        print("拉取目标环境值集视图 …")
        tgt_views = pull_views(cfg_to, args.org, args.site, scope, tgt_headers,
                               insecure=args.insecure)

    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump({"lovs": tgt_data, "views": tgt_views}, f, ensure_ascii=False, indent=1)

    # ---- 2) 对比 ----
    plan = build_plan(args, src_data, tgt_data, tgt_headers, src_views, tgt_views)
    counts = plan_counts(plan)
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1, default=str)

    print("")
    print("对比结果（mode=%s）" % args.mode)
    print("  值集头   新建 %d | 更新 %d | 一致 %d"
          % (counts["headers"]["create"], counts["headers"]["update"],
             counts["headers"]["same"]))
    print("  值集明细 新建 %d | 更新 %d | 删除 %d | 一致 %d"
          % (counts["values"]["create"], counts["values"]["update"],
             counts["values"]["delete"], counts["values"]["same"]))
    if args.with_views:
        print("  视图头   新建 %d | 更新 %d | 一致 %d | 行 增 %d 改 %d 删 %d"
              % (counts["views"]["create"], counts["views"]["update"],
                 counts["views"]["same"], counts["views"]["line_create"],
                 counts["views"]["line_update"], counts["views"]["line_delete"]))
    if plan["tgt_only"]:
        print("  目标独有 %d 个编码（本工具不删值集头，详见报告）" % len(plan["tgt_only"]))
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan, counts)
    print("  报告     %s" % report_path)

    if not has_work(plan):
        print("")
        print("无差异，目标环境已与源对齐。")
        return 0

    # ---- 3) 执行 / 或止步于 dry ----
    if args.mode == "dry":
        print("")
        print("dry-run 结束（未写任何数据）。确认清单后执行：")
        print("  python lov_migrate.py --from %s --to %s %s --mode %s --yes%s"
              % (args.frm, args.to, scope_flag(args),
                 "upsert", " --with-views" if args.with_views else ""))
        return 3

    print("")
    print("开始写目标环境 %s（mode=%s）…" % (cfg_to.get("name"), args.mode))
    errors = execute(args, plan, cfg_to, args.org, args.site, snap_dir,
                     insecure=args.insecure)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败项：" % len(errors))
        for e in errors[:20]:
            print("  - %s" % e)
        if len(errors) > 20:
            print("  …共 %d 项，详见 %s" % (len(errors), os.path.join(snap_dir, "execute.log")))

    # ---- 4) 回读验证 ----
    print("")
    print("回读目标环境验证 …")
    tgt_after = pull_scope(cfg_to, args.org, args.site, scope, insecure=args.insecure)
    if args.with_views:
        tgt_after_views = pull_views(cfg_to, args.org, args.site, scope, tgt_headers,
                                     insecure=args.insecure)
    else:
        tgt_after_views = []
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump({"lovs": tgt_after, "views": tgt_after_views}, f,
                  ensure_ascii=False, indent=1)
    plan2 = build_plan(args, src_data, tgt_after, tgt_headers, src_views, tgt_after_views)
    counts2 = plan_counts(plan2)
    residual = (counts2["headers"]["create"] + counts2["headers"]["update"]
                + counts2["values"]["create"] + counts2["values"]["update"]
                + counts2["values"]["delete"])
    if args.with_views:
        residual += (counts2["views"]["create"] + counts2["views"]["update"]
                     + counts2["views"]["line_create"] + counts2["views"]["line_update"]
                     + counts2["views"]["line_delete"])
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        report2 = os.path.join(snap_dir, "residual_report.md")
        write_report(report2, args, plan2, counts2)
        print("  残差报告 %s" % report2)
        return 1
    print("")
    print("迁移完成：目标环境已与源对齐，残差 0。快照留档于 %s" % snap_dir)
    return 0


def scope_flag(args):
    if args.codes:
        return "--codes %s" % args.codes
    if args.prefix:
        return "--prefix %s" % args.prefix
    return "--all"


if __name__ == "__main__":
    sys.exit(main())
