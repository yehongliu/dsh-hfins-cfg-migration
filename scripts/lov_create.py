# -*- coding: utf-8 -*-
"""值集（LOV）从规格文件新建/更新：spec → 目标环境，一条命令。

与 lov_migrate.py 的关系：迁移是「环境→环境」，本脚本是「规格→环境」。
没有源环境可拉时，用它在目标环境直接落地一个值集（头 + IDP 明细）。
复用 lov_migrate 的登录库、api()（HTTP 200 但 failed=True 也抛错）、分页拉取、
字段归一化、ExecLog、按编码查头。

典型用法::

    python lov_create.py --selftest                        # 离线自检（不联网）
    python lov_create.py --env dev --spec spec.json        # dry（默认）：查重 + 计划清单
    python lov_create.py --env dev --spec spec.json --yes  # 执行（upsert：只增改不删）

规格文件（JSON，UTF-8，一个文件一个值集）::

    {
      "lovCode": "HFINS.ACR_BILL_LOCK_TYPE",
      "lovName": "应收报账单业务锁类型",
      "lovTypeCode": "IDP",
      "description": null,
      "parentLovCode": null,
      "values": [
        {"value": "ADJUST", "meaning": "调整审批中", "orderSeq": 10,
         "description": "调整审批中", "tag": null, "enabledFlag": 1}
      ]
    }

设计原则（与 lov_migrate 一致）：
  - 按业务编码对齐：头键 = lovCode，明细键 = value；平台字段（lovId/lovValueId/
    objectVersionNumber）一律用目标环境回读值，更新必带乐观锁版本号；
  - HTTP 200 ≠ 成功：每次写检查 body failed/message（api() 已内置）；
  - 默认 dry-run，写目标环境必须显式 --yes；
  - upsert：目标多余的明细**只报告不删**（v1 不提供删除；要删用页面或迁移 align）；
  - 现有值集 lovTypeCode 与规格不一致 → 拒绝执行（IDP↔SQL/URL 是结构性变化，页面手工处理）；
  - 多语言字段（lovName/meaning/description）只写当前登录语言（默认 zh_CN）；
  - 每次运行留快照（before/plan/report[/execute.log/after]），可追溯可回滚。

退出码：0 成功（dry 无差异或执行后残差为 0）；1 失败；2 环境未登记；3 dry 发现差异。
"""
import argparse
import datetime
import json
import os
import sys
import time

sys.dont_write_bytecode = True     # 别在技能目录里生成 __pycache__
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hfins_envs as H  # noqa: E402
import lov_migrate as M  # noqa: E402  复用 api/paged/常量/ExecLog/查头/拉明细

try:  # Windows 控制台统一 UTF-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ------------------------------------------------------------------ 规格约束

SPEC_HEADER_KEYS = ("lovCode", "lovName", "lovTypeCode", "description",
                    "parentLovCode", "values")
SPEC_HEADER_SYNC_FIELDS = ("lovName", "lovTypeCode", "description", "parentLovCode")
SPEC_VALUE_KEYS = ("value", "meaning", "orderSeq", "description", "tag",
                   "parentValue", "startDateActive", "endDateActive", "enabledFlag")


class SpecError(RuntimeError):
    """规格文件不合法：改规格，别改代码。"""


# ------------------------------------------------------------------ 规格校验（纯函数）

def validate_spec(raw):
    """校验并归一化规格。返回 {"header": {...}, "values": [...]}。非法抛 SpecError。"""
    if not isinstance(raw, dict):
        raise SpecError("规格必须是 JSON 对象")
    unknown = [k for k in raw if k not in SPEC_HEADER_KEYS]
    if unknown:
        raise SpecError("规格头含未知字段：%s（允许：%s）" % (unknown, list(SPEC_HEADER_KEYS)))
    for k in ("lovCode", "lovName", "lovTypeCode"):
        if not M.norm(raw.get(k)):
            raise SpecError("规格缺必填字段 %s" % k)
    code = raw["lovCode"].strip().upper()
    if code != raw["lovCode"]:
        print("[info] lovCode 已归一化为大写：%s" % code)
    ltype = raw["lovTypeCode"].strip().upper()
    if ltype != "IDP":
        raise SpecError("v1 仅支持独立值集（lovTypeCode=IDP），当前：%s（SQL/URL 请用页面建）" % ltype)
    header = {"lovCode": code, "lovName": M.norm(raw["lovName"]),
              "lovTypeCode": ltype,
              "description": M.norm(raw.get("description")),
              "parentLovCode": M.norm(raw.get("parentLovCode"))}
    raw_values = raw.get("values", [])
    if raw_values is None:
        raw_values = []
    if not isinstance(raw_values, list):
        raise SpecError("values 必须是数组")
    values, seen = [], set()
    for i, v in enumerate(raw_values):
        if not isinstance(v, dict):
            raise SpecError("values[%d] 必须是对象" % i)
        bad = [k for k in v if k not in SPEC_VALUE_KEYS]
        if bad:
            raise SpecError("values[%d] 含未知字段：%s（允许：%s）" % (i, bad, list(SPEC_VALUE_KEYS)))
        key = M.norm(v.get("value"))
        if not key:
            raise SpecError("values[%d] 缺 value" % i)
        if not M.norm(v.get("meaning")):
            raise SpecError("values[%d]（%s）缺 meaning" % (i, key))
        if v.get("orderSeq") is None:
            raise SpecError("values[%d]（%s）缺 orderSeq" % (i, key))
        try:
            int(v["orderSeq"])
        except (TypeError, ValueError):
            raise SpecError("values[%d]（%s）orderSeq 必须是数字：%r" % (i, key, v["orderSeq"]))
        if key in seen:
            raise SpecError("values 中 value 重复：%s（同一值集内 value 唯一）" % key)
        seen.add(key)
        row = dict(v)
        row["value"] = key
        # enabledFlag 缺省视为 1（启用）：与平台行数据对齐，否则残差永远清不了零
        row.setdefault("enabledFlag", 1)
        values.append(row)
    return {"header": header, "values": values}


# ------------------------------------------------------------------ 计划（纯函数）

def plan_header(spec, existing):
    """对比头。返回 {"action": create|update|same, "changes": {...}}。类型冲突抛 SpecError。"""
    if existing is None:
        return {"action": "create", "changes": None}
    tgt_type = M.norm(existing.get("lovTypeCode"))
    if tgt_type and tgt_type.upper() != spec["header"]["lovTypeCode"]:
        raise SpecError(
            "目标环境已有同编码值集，类型为 %s，与规格 %s 不符——结构性变化，"
            "本工具不切换类型，请在页面手工处理" % (tgt_type, spec["header"]["lovTypeCode"]))
    src_f = M.pick_sync(spec["header"], SPEC_HEADER_SYNC_FIELDS)
    tgt_f = M.pick_sync(existing, SPEC_HEADER_SYNC_FIELDS)
    changes = {f: {"spec": src_f[f], "tgt": tgt_f[f]}
               for f in SPEC_HEADER_SYNC_FIELDS if src_f[f] != tgt_f[f]}
    return {"action": "update" if changes else "same", "changes": changes}


def plan_values(spec_values, existing_values):
    """对比明细（键 = value）。返回 {"create": [...], "update": [...], "same": n,
    "extras": [...]}。extras = 目标有、规格没有，只报告不删。"""
    tgt_index = {}
    for r in (existing_values or []):
        key = M.norm(r.get("value"))
        if key:
            tgt_index[key] = r
    plan = {"create": [], "update": [], "same": 0, "extras": []}
    for v in spec_values:
        tgt = tgt_index.get(v["value"])
        if tgt is None:
            plan["create"].append(v)
            continue
        src_f = M.pick_sync(v, M.VALUE_SYNC_FIELDS)
        tgt_f = M.pick_sync(tgt, M.VALUE_SYNC_FIELDS)
        changes = {f: {"spec": src_f[f], "tgt": tgt_f[f]}
                   for f in M.VALUE_SYNC_FIELDS if src_f[f] != tgt_f[f]}
        if changes:
            plan["update"].append({"value": v["value"], "changes": changes})
        else:
            plan["same"] += 1
    spec_keys = {v["value"] for v in spec_values}
    plan["extras"] = [r for key, r in tgt_index.items() if key not in spec_keys]
    return plan


def build_header_create_body(spec, org):
    body = {"lovCode": spec["header"]["lovCode"], "tenantId": int(org or 0),
            "mustPageFlag": 1, "publicFlag": 1, "enabledFlag": 1}
    body.update(M.pick_sync(spec["header"], SPEC_HEADER_SYNC_FIELDS, body=True))
    if body.get("parentLovCode"):
        body["parentTenantId"] = int(org or 0)
    return body


def build_header_update_body(spec, existing):
    """整行回传：保留目标行全部字段（含 lovId/objectVersionNumber），覆盖规格字段。"""
    body = dict(existing)
    body.update(M.pick_sync(spec["header"], SPEC_HEADER_SYNC_FIELDS, body=True))
    return body


def build_value_create_body(v, lov_id, code, org):
    body = {"value": v["value"], "lovId": lov_id, "lovCode": code,
            "tenantId": int(org or 0)}
    body.update(M.pick_sync(v, M.VALUE_SYNC_FIELDS, body=True))
    return body


def build_value_update_body(v, existing_row):
    """整行回传：保留目标行平台字段（lovValueId/objectVersionNumber），覆盖规格字段。"""
    body = dict(existing_row)
    body.update(M.pick_sync(v, M.VALUE_SYNC_FIELDS, body=True))
    body["value"] = v["value"]
    return body


def residual_count(hp, vp, delete_extras=False):
    """计划→残差（多少件事没做完）。extras 不算残差（按设计不删）；
    替换模式（delete_extras）下目标独有值要删除，计入残差。"""
    n = len(vp["create"]) + len(vp["update"])
    if delete_extras:
        n += len(vp["extras"])
    if hp["action"] in ("create", "update"):
        n += 1
    return n


# ------------------------------------------------------------------ 报告

def write_report(path, spec, env_name, hp, vp, executed, residual=None, delete_extras=False):
    lines = ["# 值集规格落地报告（lov_create）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 目标环境：`%s`；编码：`%s`（%s）" % (
        env_name, spec["header"]["lovCode"], spec["header"]["lovName"]))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 对象 | 新建 | 更新 | 一致 | 目标独有（不动） |")
    lines.append("|---|---|---|---|---|")
    lines.append("| 值集头 | %d | %d | %d | — |" % (
        1 if hp["action"] == "create" else 0, 1 if hp["action"] == "update" else 0,
        1 if hp["action"] == "same" else 0))
    lines.append("| 值集明细 | %d | %d | %d | %d |" % (
        len(vp["create"]), len(vp["update"]), vp["same"], len(vp["extras"])))
    lines.append("")
    if hp["action"] == "create":
        lines.append("头：**新建**（目标环境不存在该编码）")
    elif hp["action"] == "update":
        lines.append("头：**更新**，字段差异：")
        for f, d in hp["changes"].items():
            lines.append("- %s：%r → %r" % (f, d["tgt"], d["spec"]))
    else:
        lines.append("头：一致，不动。")
    lines.append("")
    if vp["create"]:
        lines.append("## 明细·新增（%d）" % len(vp["create"]))
        lines.append("")
        lines.append("| value | meaning | 描述 | 排序 | 启用 |")
        lines.append("|---|---|---|---|---|")
        for v in vp["create"]:
            lines.append("| %s | %s | %s | %s | %s |" % (
                v.get("value"), v.get("meaning", ""),
                v.get("description") or "—", v.get("orderSeq"),
                1 if v.get("enabledFlag") in (None, 1) else v.get("enabledFlag")))
        lines.append("")
    if vp["update"]:
        lines.append("## 明细·更新（%d）" % len(vp["update"]))
        lines.append("")
        for u in vp["update"]:
            lines.append("- **%s**" % u["value"])
            for f, d in u["changes"].items():
                lines.append("  - %s：%r → %r" % (f, d["tgt"], d["spec"]))
        lines.append("")
    if vp["extras"]:
        if delete_extras:
            lines.append("## 目标独有（替换模式：**将被删除**）")
            lines.append("")
            lines.append("| value | meaning |")
            lines.append("|---|---|")
            for r in vp["extras"]:
                lines.append("| %s | %s |" % (r.get("value"), r.get("meaning") or "—"))
            lines.append("")
        else:
            lines.append("## 目标独有（本工具不删，只报告）")
            lines.append("")
            for r in vp["extras"]:
                lines.append("- %s（%s）" % (r.get("value"), r.get("meaning") or "—"))
            lines.append("")
    lines.append("> 多语言字段（lovName/meaning/description）只写当前登录语言（默认 zh_CN）。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="从规格文件在目标环境新建/更新单个独立值集")
    ap.add_argument("--env", help="目标环境名（需先在 hfins_token.py 登记）")
    ap.add_argument("--spec", help="规格文件路径（JSON，UTF-8）")
    ap.add_argument("--org", default="0", help="organizationId（租户级路径段），默认 0")
    ap.add_argument("--site", action="store_true", help="站点级部署（URL 无组织段）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省为 dry，不写）")
    ap.add_argument("--delete-extras", dest="delete_extras", action="store_true",
                    help="替换模式：删除目标环境中不在规格里的既有值（危险；dry 报告会列出删除清单）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/lov-create/<时间戳>）")
    ap.add_argument("--no-input", dest="no_input", action="store_true",
                    help="环境未登记时不提示输入，打印登记指引并退出（脚本/Agent 用）")
    ap.add_argument("--mask", action="store_true", help="提示输入时密码不回显（仅真实终端）")
    ap.add_argument("--selftest", action="store_true", help="离线自检（不联网）")
    args = ap.parse_args(argv)
    return args


def load_spec(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise SpecError("规格文件不存在：%s" % path)
    except json.JSONDecodeError as e:
        raise SpecError("规格文件不是合法 JSON（%s）：%s" % (path, e))
    return validate_spec(raw)


def main(argv=None):
    args = parse_args(argv)

    if args.selftest:
        return selftest()

    # ---- 参数守卫 ----
    if not args.env or not args.spec:
        print("必须给 --env <环境名> --spec <规格文件>。先 dry 看计划，确认后加 --yes。",
              file=sys.stderr)
        return 1
    if not args.site:
        try:
            int(args.org)
        except (TypeError, ValueError):
            print("--org 必须是数字（organizationId），当前值：%r" % args.org, file=sys.stderr)
            return 1

    # ---- 规格校验（先于登录：本地错误不用联网就能发现）----
    try:
        spec = load_spec(args.spec)
    except SpecError as e:
        print("规格不合法：%s" % e, file=sys.stderr)
        return 1

    # ---- 环境就绪（未登记 → 交互补齐；非交互退码 2 给指引）----
    def print_setup(err):
        print("环境 %s 未登记：%s" % (err.name, err.reason), file=sys.stderr)
        print("需要 4 项：API Base、前台地址（可空）、账号、密码。两种继续方式：", file=sys.stderr)
        print("  1) 交互终端重跑本命令，按提示输入，登录成功自动登记；", file=sys.stderr)
        print("  2) 非交互登记：python hfins_token.py --env %s --base <API Base> "
              "--host <前台地址> --user <账号> --pass <密码>" % err.name, file=sys.stderr)
        print("本地配置文件：%s" % H.config_path(args.config), file=sys.stderr)

    try:
        cfg = H.resolve(env=args.env, config=args.config)
    except H.NeedsSetup as err:
        if args.no_input:
            print_setup(err)
            return 2
        try:
            cfg = H.prompt_missing(err, mask=args.mask)
        except (EOFError, OSError):
            print("[无法读取输入] 当前不是可交互终端，按指引登记后重跑。", file=sys.stderr)
            print_setup(err)
            return 2
        try:
            data = H.login(cfg, method=cfg.get("method") or "auto",
                           timeout=30, insecure=args.insecure)
        except H.LoginError as e:
            print("环境 %s 登录失败：%s" % (args.env, e), file=sys.stderr)
            print("未写入本地配置（避免把错地址/错密码记下来）。", file=sys.stderr)
            return 1
        H.save_cache(cfg, data)
        H.register_env(cfg, args.config)
        print("已登记    %s → %s" % (cfg.get("name"), H.config_path(args.config)))

    # ---- 快照目录 ----
    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "lov-create", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    code = spec["header"]["lovCode"]
    org, site = args.org, args.site
    p = M.prefix_path(org, site)

    # ---- 读目标环境现状 ----
    print("查目标环境现状 …")
    existing = M.find_header_by_code(cfg, org, site, code, insecure=args.insecure)
    if existing is not None:
        # 该环境头列表行缺同步字段（含乐观锁版本号），须按范围补详情（复用迁移脚本逻辑）
        idx = M.enrich_headers(cfg, {code: existing}, [code], org, site,
                               insecure=args.insecure)
        existing = idx.get(code, existing)
    existing_values = []
    if existing is not None:
        existing_values = M.pull_lov_values(cfg, org, site, existing.get("lovId"),
                                            code, insecure=args.insecure)
    with open(os.path.join(snap_dir, "before.json"), "w", encoding="utf-8") as f:
        json.dump({"header": existing, "values": existing_values}, f,
                  ensure_ascii=False, indent=1, default=str)
    state = "已存在（头）" if existing else "不存在（全新建）"
    print("现状      %s，明细 %d 行" % (state, len(existing_values)))

    # ---- 计划 ----
    try:
        hp = plan_header(spec, existing)
    except SpecError as e:
        print("拒绝执行：%s" % e, file=sys.stderr)
        return 1
    vp = plan_values(spec["values"], existing_values)
    plan = {"header": hp, "values": vp}
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump({"spec": spec, "plan": plan}, f, ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, spec, args.env, hp, vp, executed=False,
                 delete_extras=args.delete_extras)

    print("")
    print("计划（%s）" % ("dry" if not args.yes else "执行"))
    print("  值集头   %s" % hp["action"])
    print("  值集明细 新建 %d | 更新 %d | 一致 %d | 目标独有 %d（%s）"
          % (len(vp["create"]), len(vp["update"]), vp["same"], len(vp["extras"]),
             "待删除" if args.delete_extras else "不动"))
    if args.delete_extras and vp["extras"]:
        for r in vp["extras"]:
            print("    - 删除 %s（%s）" % (r.get("value"), r.get("meaning") or "—"))
    print("  报告     %s" % report_path)

    if residual_count(hp, vp, delete_extras=args.delete_extras) == 0:
        print("")
        print("无差异，目标环境已符合规格。")
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python lov_create.py --env %s --spec %s --yes" % (args.env, args.spec))
        return 3

    # ---- 执行 ----
    if spec["header"].get("parentLovCode") and existing is None:
        parent = M.find_header_by_code(cfg, org, site, spec["header"]["parentLovCode"],
                                        insecure=args.insecure)
        if parent is None:
            print("父值集 %s 在目标环境不存在，中止（先建/迁父值集）"
                  % spec["header"]["parentLovCode"], file=sys.stderr)
            return 1

    print("")
    print("开始写目标环境 %s …" % args.env)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    errors = []

    def w(action, method, path, body, note=""):
        try:
            obj = M.api(cfg, method, path, body=body, desc=action,
                        insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, method, path, body, True, note)
            return obj, None
        except M.ApiError as e:
            xlog.add(action, method, path, body, False, e)
            errors.append(str(e))
            return None, str(e)

    # 1) 头
    lov_id = existing.get("lovId") if existing else None
    if hp["action"] == "create":
        body = build_header_create_body(spec, org)
        obj, err = w("新建值集头 %s" % code, "POST", p + "/lov-headers", body)
        if err is None:
            cand = obj.get("lovId") if isinstance(obj, dict) else None
            if cand is None:
                row = M.find_header_by_code(cfg, org, site, code, insecure=args.insecure)
                cand = row.get("lovId") if row else None
            lov_id = cand
        else:
            conflict = ("存在" in err) or ("duplicate" in err.lower()) or ("unique" in err.lower())
            if conflict:
                row = M.find_header_by_code(cfg, org, site, code, insecure=args.insecure)
                if row is not None:
                    idx = M.enrich_headers(cfg, {code: row}, [code], org, site,
                                          insecure=args.insecure)
                    row = idx.get(code, row)
                    print("  头新建报已存在 → 转更新（%s）" % err)
                    body2 = build_header_update_body(spec, row)
                    try:
                        M.api(cfg, "PUT", p + "/lov-headers", body=body2,
                              desc="新建冲突转更新 %s" % code,
                              insecure=args.insecure, timeout=args.timeout)
                        xlog.add("新建冲突转更新 %s" % code, "PUT", p + "/lov-headers",
                                 body2, True, "")
                        lov_id = row.get("lovId")
                    except M.ApiError as e2:
                        xlog.add("新建冲突转更新 %s" % code, "PUT", p + "/lov-headers",
                                 body2, False, e2)
                        errors.append(str(e2))
    elif hp["action"] == "update":
        obj, err = w("更新值集头 %s" % code, "PUT", p + "/lov-headers",
                     build_header_update_body(spec, existing))
        if err:
            print("  头更新失败：%s" % err, file=sys.stderr)
    if lov_id is None:
        print("拿不到目标环境 lovId（头写入失败？），明细中止。详见 execute.log。",
              file=sys.stderr)
        return 1

    # 2) 明细
    tgt_rows = {M.norm(r.get("value")): r for r in existing_values}
    for v in vp["create"]:
        w("新建明细 %s.%s" % (code, v["value"]), "POST", p + "/lov-values",
          build_value_create_body(v, lov_id, code, org))
        time.sleep(args.sleep)
    for u in vp["update"]:
        row = tgt_rows.get(u["value"])
        if row is None:
            continue
        w("更新明细 %s.%s" % (code, u["value"]), "PUT", p + "/lov-values",
          build_value_update_body(next(x for x in spec["values"] if x["value"] == u["value"]), row))
        time.sleep(args.sleep)
    if args.delete_extras and vp["extras"]:
        # 批量删除目标独有值：body 是目标环境行对象数组（整行回传，含乐观锁）——见 references/api.md
        w("删除目标独有值 %d 个" % len(vp["extras"]), "DELETE", p + "/lov-values",
          list(vp["extras"]))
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
    if after is not None:
        idx = M.enrich_headers(cfg, {code: after}, [code], org, site,
                               insecure=args.insecure)
        after = idx.get(code, after)
    after_values = []
    if after is not None:
        after_values = M.pull_lov_values(cfg, org, site, after.get("lovId"), code,
                                         insecure=args.insecure)
    with open(os.path.join(snap_dir, "after.json"), "w", encoding="utf-8") as f:
        json.dump({"header": after, "values": after_values}, f,
                  ensure_ascii=False, indent=1, default=str)
    try:
        hp2 = plan_header(spec, after)
        vp2 = plan_values(spec["values"], after_values)
    except SpecError as e:
        print("回读异常：%s" % e, file=sys.stderr)
        return 1
    residual = residual_count(hp2, vp2, delete_extras=args.delete_extras)
    write_report(os.path.join(snap_dir, "report.md"), spec, args.env, hp2, vp2,
                 executed=True, residual=residual, delete_extras=args.delete_extras)
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        print("残差报告   %s" % os.path.join(snap_dir, "report.md"))
        return 1
    print("")
    print("完成：%s 已符合规格，残差 0。快照留档于 %s" % (code, snap_dir))
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    spec_ok = {"lovCode": "HFINS.T1", "lovName": "测试", "lovTypeCode": "IDP",
               "description": None, "parentLovCode": None,
               "values": [{"value": "A", "meaning": "甲", "orderSeq": 10},
                          {"value": "B", "meaning": "乙", "orderSeq": 20,
                           "description": "乙的描述", "enabledFlag": 1}]}
    # 校验
    s = validate_spec(spec_ok)
    assert s["header"]["lovCode"] == "HFINS.T1" and len(s["values"]) == 2
    low = dict(spec_ok, lovCode="hfins.t2")
    assert validate_spec(low)["header"]["lovCode"] == "HFINS.T2"   # 大写归一化
    sv = validate_spec({"lovCode": "HFINS.T3", "lovName": "x", "lovTypeCode": "IDP",
                        "values": [{"value": "A", "meaning": "甲", "orderSeq": 1}]})
    assert sv["values"][0]["enabledFlag"] == 1                     # 缺省默认启用
    for bad, msg in [
        (dict(spec_ok, values=None), None),                      # values=None 允许（空）
    ]:
        validate_spec(bad)
    assert validate_spec(dict(spec_ok, values=[]))["values"] == []
    for bad in ({"lovName": "x"},                                   # 缺 lovCode
                dict(spec_ok, lovTypeCode="SQL"),                   # v1 仅 IDP
                dict(spec_ok, extra=1),                             # 未知头字段
                dict(spec_ok, values=[{"value": "A", "meaning": "甲",
                                      "orderSeq": "x"}]),          # orderSeq 非数字
                dict(spec_ok, values=[{"value": "A", "meaning": "甲", "orderSeq": 1},
                                      {"value": "A", "meaning": "甲2", "orderSeq": 2}]),  # 重复
                dict(spec_ok, values=[{"value": "A", "meaning": "甲", "orderSeq": 1,
                                       "bad": 1}])):                # 未知明细字段
        try:
            validate_spec(bad)
            raise AssertionError("应当拒绝：%r" % bad)
        except SpecError:
            pass

    # 头计划
    assert plan_header(s, None)["action"] == "create"
    same_row = {"lovCode": "HFINS.T1", "lovTypeCode": "IDP", "lovName": "测试",
                "description": None, "parentLovCode": None}
    assert plan_header(s, same_row)["action"] == "same"
    diff_row = dict(same_row, lovName="旧名")
    hp = plan_header(s, diff_row)
    assert hp["action"] == "update" and set(hp["changes"]) == {"lovName"}
    try:
        plan_header(s, dict(same_row, lovTypeCode="SQL"))
        raise AssertionError("类型冲突应当拒绝")
    except SpecError:
        pass

    # 明细计划
    vp = plan_values(s["values"], [])
    assert [c["value"] for c in vp["create"]] == ["A", "B"] and vp["extras"] == []
    tgt = [{"value": "A", "meaning": "甲", "orderSeq": 10, "enabledFlag": 1},
           {"value": "C", "meaning": "丙", "orderSeq": 30, "enabledFlag": 1}]
    vp = plan_values(s["values"], tgt)
    assert [c["value"] for c in vp["create"]] == ["B"]
    assert [u["value"] for u in vp["update"]] == [] and vp["same"] == 1
    assert [r["value"] for r in vp["extras"]] == ["C"]
    vp = plan_values(s["values"], [{"value": " A ", "meaning": "甲", "orderSeq": 10,
                                    "enabledFlag": 1}])
    assert vp["same"] == 1                                          # 键两侧都 trim
    vp = plan_values(s["values"], [{"value": "A", "meaning": "甲一改", "orderSeq": 10,
                                    "enabledFlag": 1}])
    assert [u["value"] for u in vp["update"]] == ["A"]
    assert set(vp["update"][0]["changes"]) == {"meaning"}

    # 请求体
    b = build_header_create_body(s, "0")
    assert b["tenantId"] == 0 and b["mustPageFlag"] == 1 and b["lovCode"] == "HFINS.T1"
    b = build_header_create_body(validate_spec(dict(spec_ok, parentLovCode="HFINS.P")), "0")
    assert b["parentTenantId"] == 0
    row = {"lovValueId": 77, "objectVersionNumber": 3, "value": "A",
           "meaning": "旧", "orderSeq": 10, "lovId": 5, "lovCode": "X", "tenantId": 0}
    b = build_value_update_body({"value": "A", "meaning": "甲", "orderSeq": 11}, row)
    assert b["lovValueId"] == 77 and b["objectVersionNumber"] == 3   # 平台字段保留
    assert b["meaning"] == "甲" and b["orderSeq"] == 11 and b["value"] == "A"
    b = build_value_create_body({"value": "B", "meaning": "乙", "orderSeq": 20}, 5, "X", "0")
    assert b["lovId"] == 5 and b["lovCode"] == "X" and b["tenantId"] == 0
    assert b["enabledFlag"] == 1                                    # 缺省启用

    # 残差：执行成功后的状态再计划应为 0
    after = {"header": same_row, "values": [
        {"value": "A", "meaning": "甲", "orderSeq": 10, "enabledFlag": 1},
        {"value": "B", "meaning": "乙", "orderSeq": 20, "description": "乙的描述",
         "enabledFlag": 1}]}
    hp2 = plan_header(s, after["header"])
    vp2 = plan_values(s["values"], after["values"])
    assert residual_count(hp2, vp2) == 0
    assert residual_count({"action": "create", "changes": None},
                          {"create": ["x"], "update": [], "same": 0, "extras": []}) == 2

    # 替换模式：目标独有值计入残差，执行后应清零
    vp_del = plan_values(s["values"], [{"value": "A", "meaning": "甲", "orderSeq": 10,
                                        "enabledFlag": 1},
                                       {"value": "Z", "meaning": "多余", "orderSeq": 99,
                                        "enabledFlag": 1}])
    assert [r["value"] for r in vp_del["extras"]] == ["Z"]
    assert residual_count(hp2, vp_del, delete_extras=False) == 1      # 非替换模式：只差 B 的创建
    assert residual_count(hp2, vp_del, delete_extras=True) == 2       # 替换模式：B 创建 + Z 删除
    vp_done = plan_values(s["values"], after["values"])               # A/B 都在、Z 已删
    assert residual_count(hp2, vp_done, delete_extras=True) == 0      # 全部完成 → 0

    print("自检通过：规格校验/头明细计划/请求体构造/残差/替换模式 共 23 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
