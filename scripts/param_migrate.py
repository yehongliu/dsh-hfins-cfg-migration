# -*- coding: utf-8 -*-
"""系统参数（hfins-base，/hfbs）参数定义跨环境迁移：源环境 → 目标环境。

与 lov_migrate.py 的关系：值集走 hpfm，参数走 hfins-base（网关路由 /hfbs，
hpfm 平台不暴露参数，无旁路）。复用 lov_migrate 的登录库、api()（HTTP 200 但
failed=True 也抛错）、分页封装与执行日志。

对齐规则（同款纪律）：
- 业务键 = parameterCode（如 CUX_ADD_FILE_TIMEOUT），不认平台 parameterId；
  parameterId/objectVersionNumber/_token 是环境内数据，更新时用目标环境回读值。
- **参数定义迁移（upsert）**；**参数值不迁移、只报告差异**——参数值是各环境
  自己的业务决定（UAT 的超时 48h 和 DEV 的 72h 可能都对），工具替人猜值
  = 静默错数据。值对比用运行期 by-code 接口（登录级可读）。
- **显式设值（--set-value）**：值由人拍板后允许写。语法
  CODE[@LEVEL[:levelValue]]=VALUE，缺省 SYSTEM 级、levelValue="1"（本部署
  SYSTEM 值行的 levelValue 固定为 "1"，2026-12-09 PROD/UAT 实测）。写前
  三参数直查值行，更新带 ID/乐观锁/_token、插入不带平台字段，写后直查
  验证值 == 目标。迁移对比流程仍然永远不写值。
- 永不删除：目标独有的参数只报告；本脚本不做 DELETE。
- 值行列表 GET 必须带 parameterCode+levelCode+levelValue 三参数，缺一个
  服务端就回"程序出现错误"（api.md §7.3 坑 2 的真相）；定义创建会按
  defaultValueCode 自动生成一行 SYSTEM 值（PROD 实测）——迁完定义后目标
  多半"有行"而非"无值"；by-code 运行期读值有缓存，写值后短时可能回旧值，
  验证以三参数直查为准。
- 9999 级别账号可能没有 hfins-base 参数管理权限（DEV 实测 403）——工具遇到
  403 明确报"去授权"，不绕。

典型用法::

    python param_migrate.py --selftest                                    # 离线自检
    python param_migrate.py --from uat --to dev --codes CUX_XXX            # dry
    python param_migrate.py --from uat --to dev --codes CUX_XXX --yes     # 执行
    python param_migrate.py --from uat --to uat --codes CUX_XXX           # 自检：期望全一致退出 0
    python param_migrate.py --to prod --set-value CUX_ADD_FILE_TIMEOUT=72        # dry 看设值计划
    python param_migrate.py --to prod --set-value CUX_ADD_FILE_TIMEOUT=72 --yes  # 执行设值

退出码：0 成功（无差异或执行后残差 0）；1 失败；2 环境未登记；3 dry 有差异。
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
import lov_migrate as M  # noqa: E402  复用 api/paged/ExecLog/norm

try:  # Windows 控制台统一 UTF-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ------------------------------------------------------------------ 平台常量

# hfbs 的参数路径始终带 {organizationId} 段（租户级部署形态）
PARAM_PATH = "/hfbs/v1/%s/parameters"
VALUE_BY_CODE_PATH = "/hfbs/v1/%s/parameter-value/by-code"
VALUE_ROW_PATH = "/hfbs/v1/%s/parameter-value"

# 参数定义：迁移/对比关注字段（parameterCode 是键，不在此列）
PARAM_SYNC_FIELDS = [
    "parameterName", "parameterType", "paramValueSource", "description",
    "defaultValueCode", "userChangeableFlag", "userVisibleFlag",
    "parameterLevel", "startDateActive", "encryptValueFlag",
]


# ------------------------------------------------------------------ 归一化

def norm_cmp_param(field, v):
    """对比用归一化：文本 trim、布尔统一 1/0、日期截到天。"""
    v = M.norm(v)
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if field == "startDateActive":
        s = str(v)
        return s[:10] if len(s) >= 10 else s
    return v


def pick_param(row, fields, body=False):
    """从参数行挑出关注字段。body=True 构造写请求体（布尔/日期保持原样）。"""
    out = {}
    for f in fields:
        v = M.norm(row.get(f))
        out[f] = v
    return out


def index_by_code(rows):
    out = {}
    for r in rows or []:
        code = M.norm(r.get("parameterCode"))
        if code:
            out.setdefault(code, r)
    return out


# ------------------------------------------------------------------ 拉取

def pull_params(cfg, org, insecure=False):
    """分页拉全量参数定义列表。"""
    return M.paged(cfg, PARAM_PATH % org, size=1000, desc="参数定义列表",
                   insecure=insecure)


def pull_value(cfg, org, parameter_code, insecure=False, timeout=90):
    """运行期 by-code 读参数值（登录级）；返回层级值数组。"""
    path = "%s?parameterCode=%s" % (VALUE_BY_CODE_PATH % org,
                                    parameter_code)
    try:
        obj = M.api(cfg, "GET", path, desc="参数值 %s" % parameter_code,
                    insecure=insecure, timeout=timeout)
        return obj if isinstance(obj, list) else []
    except M.ApiError as e:
        print("[warn] 参数 %s 值读取失败（%s）" % (parameter_code, e), file=sys.stderr)
        return None


def value_diff(src_vals, tgt_vals):
    """对比两环境参数值（键 = levelCode+levelValue）。只报告，不迁移。"""
    def key(r):
        return (M.norm(r.get("levelCode")), M.norm(r.get("levelValue")))

    src_map = {key(r): r for r in (src_vals or [])}
    tgt_map = {key(r): r for r in (tgt_vals or [])}
    out = {"diff": [], "src_only": [], "tgt_only": [], "same": 0, "unreadable": False}
    if src_vals is None or tgt_vals is None:
        out["unreadable"] = True
        return out
    for k, s in src_map.items():
        t = tgt_map.get(k)
        if t is None:
            out["src_only"].append({"level": k, "src": s.get("valueCode")})
        elif M.norm(s.get("valueCode")) != M.norm(t.get("valueCode")):
            out["diff"].append({"level": k, "src": s.get("valueCode"),
                                "tgt": t.get("valueCode")})
        else:
            out["same"] += 1
    for k, t in tgt_map.items():
        if k not in src_map:
            out["tgt_only"].append({"level": k, "tgt": t.get("valueCode")})
    return out


# ------------------------------------------------------------------ 计划

def plan_params(src_map, tgt_map, scope_codes):
    """对比范围内参数定义。返回 create/update/same/refused 四组。"""
    plan = {"create": [], "update": [], "same": [], "refused": []}
    for code in scope_codes:
        src = src_map.get(code)
        if src is None:
            plan["refused"].append({"code": code, "reason": "源环境不存在该 parameterCode"})
            continue
        tgt = tgt_map.get(code)
        src_f = pick_param(src, PARAM_SYNC_FIELDS)
        item = {"code": code, "src": src, "tgt": tgt}
        if tgt is None:
            plan["create"].append(item)
            continue
        tgt_f = pick_param(tgt, PARAM_SYNC_FIELDS)
        cmp_src = {f: norm_cmp_param(f, v) for f, v in src_f.items()}
        cmp_tgt = {f: norm_cmp_param(f, v) for f, v in tgt_f.items()}
        changes = {f: {"src": cmp_src[f], "tgt": cmp_tgt[f]}
                   for f in PARAM_SYNC_FIELDS if cmp_src[f] != cmp_tgt[f]}
        item["changes"] = changes
        (plan["update"] if changes else plan["same"]).append(item)
    return plan


def select_codes(all_codes, args):
    wanted = [M.norm(c) for c in (args.codes or "").split(",") if M.norm(c)]
    codes = [c for c in all_codes
             if c in wanted or (args.prefix and c.startswith(args.prefix))]
    return codes, wanted


def plan_work_count(plan):
    return len(plan["create"]) + len(plan["update"]) + len(plan["refused"])


# ------------------------------------------------------------------ 请求体

def build_save_body(src, tgt_row, org):
    """singleSave 报文（POST 创建或更新）。
    tgt_row=None → 新建（不带 parameterId）；否则整行回传目标行 + 覆盖同步字段。"""
    body = {"parameterCode": M.norm(src.get("parameterCode")), "tenantId": int(org or 0)}
    body.update(pick_param(src, PARAM_SYNC_FIELDS, body=True))
    if tgt_row is not None:
        full = dict(tgt_row)
        full.update(body)
        body = full
    return body


# ------------------------------------------------------------------ 报告

def write_report(path, args, plan, value_diffs, executed=False, residual=None):
    def v(x):
        return "—" if x is None else repr(x)
    lines = ["# 参数定义迁移报告（param_migrate）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 方向：`%s` → `%s`（org=%s）；范围：%s" % (
        args.frm, args.to, args.org,
        args.codes and "--codes %s" % args.codes or
        ("--prefix %s" % args.prefix if args.prefix else "（全部）")))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 动作 | 数量 |")
    lines.append("|---|---|")
    for k, label in (("create", "新建定义"), ("update", "更新定义"), ("same", "一致"),
                     ("refused", "拒绝（需人工）")):
        lines.append("| %s | %d |" % (label, len(plan[k])))
    lines.append("| 值差异（只报告不迁移） | %d |" % (
        sum(1 for d in value_diffs if d["diff"] or d["src_only"] or d["tgt_only"])))
    lines.append("")
    if plan["create"]:
        lines.append("## 新建定义（%d）" % len(plan["create"]))
        lines.append("")
        for it in plan["create"]:
            lines.append("- **%s**（%s）" % (it["code"], it["src"].get("parameterName") or "—"))
        lines.append("")
    if plan["update"]:
        lines.append("## 更新定义（%d）" % len(plan["update"]))
        lines.append("")
        for it in plan["update"]:
            lines.append("- **%s**" % it["code"])
            for f, d in it["changes"].items():
                lines.append("  - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        lines.append("")
    if plan["refused"]:
        lines.append("## 拒绝（工具不碰，需人工处理）")
        lines.append("")
        for r in plan["refused"]:
            lines.append("- **%s**：%s" % (r["code"], r["reason"]))
        lines.append("")
    lines.append("## 参数值（只报告不迁移——值是各环境的业务决定）")
    lines.append("")
    any_diff = False
    for d in value_diffs:
        if d.get("unreadable"):
            lines.append("- %s：值不可读（接口失败）" % d["code"])
            continue
        if not (d["diff"] or d["src_only"] or d["tgt_only"]):
            continue
        any_diff = True
        lines.append("- **%s**：" % d["code"])
        for x in d["diff"]:
            lines.append("  - %s：%s → %s（源值，仅供确认）" % (x["level"], v(x["tgt"]), v(x["src"])))
        for x in d["src_only"]:
            lines.append("  - %s：源独有 = %s（目标无值）" % (x["level"], v(x["src"])))
        for x in d["tgt_only"]:
            lines.append("  - %s：目标独有 = %s（源无值）" % (x["level"], v(x["tgt"])))
    if not any_diff:
        lines.append("- 范围内参数值两环境一致。")
    lines.append("")
    lines.append("> 目标独有的参数定义只报告不删（本工具永不删除）；"
                  "目标环境账号需有 hfins-base 参数管理权限（实测有的环境 9999 没有，见 api.md §7.3）。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 显式设值（--set-value）

# 本部署 SYSTEM 级值行的 levelValue 固定为 "1"（2026-12-09 PROD/UAT by-code 实测一致）
DEFAULT_LEVEL_VALUE = "1"


class ValueSpecError(RuntimeError):
    """--set-value 语法不合法：改写法，别改代码。"""


def parse_value_spec(spec):
    """解析 CODE[@LEVEL[:levelValue]]=VALUE，缺省 SYSTEM 级、levelValue="1"。

    按第一个 = 切（代码段不含 =，VALUE 允许含 =）。返回 {code, level, levelValue, value}。"""
    if "=" not in spec:
        raise ValueSpecError("缺少 =（语法 CODE[@LEVEL[:levelValue]]=VALUE）：%r" % spec)
    left, value = spec.split("=", 1)
    code = M.norm(left)
    if not code:
        raise ValueSpecError("缺少 parameterCode：%r" % spec)
    level, level_value = "SYSTEM", DEFAULT_LEVEL_VALUE
    if "@" in code:
        code, rest = code.split("@", 1)
        code, rest = M.norm(code), M.norm(rest)
        if not code or not rest:
            raise ValueSpecError("@ 两侧都不能为空：%r" % spec)
        if ":" in rest:
            level, level_value = rest.split(":", 1)
        else:
            level = rest
    value = M.norm(value)
    if value is None:
        raise ValueSpecError("值不能为空：%r" % spec)
    return {"code": code, "level": level, "levelValue": level_value, "value": value}


def value_row_query(org, spec):
    """三参数直查值行的完整 URL（缺参数服务端回"程序出现错误"，见 api.md §7.3）。"""
    return ("%s?parameterCode=%s&levelCode=%s&levelValue=%s&page=0&size=10"
            % (VALUE_ROW_PATH % org, spec["code"], spec["level"], spec["levelValue"]))


def fetch_value_row(cfg, org, spec, args):
    """三参数直查值行。返回 (row|None, error|None)；row=None 且 error=None 表示无行。"""
    try:
        data = M.api(cfg, "GET", value_row_query(org, spec),
                     desc="查值行 %s" % spec["code"],
                     insecure=args.insecure, timeout=args.timeout)
    except M.ApiError as e:
        return None, "值行查询失败（三参数直查）：%s" % e
    rows = data.get("content") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None, "值行响应形态异常：%r" % (data,)
    if not rows:
        return None, None
    if len(rows) > 1:
        return None, ("同一 (code, level, levelValue) 命中 %d 行，键不唯一，人工核查："
                      "%r" % (len(rows), [r.get("parameterValueId") for r in rows]))
    return rows[0], None


def build_value_bodies(def_row, row, spec, org):
    """设值请求体（List[ParameterValueDTO]，服务端只收数组）：
    插入不带平台字段（带定义来源字段）；更新整行回传带 ID/版本/_token。"""
    base = {"parameterCode": spec["code"], "levelCode": spec["level"],
            "levelValue": spec["levelValue"], "valueCode": spec["value"],
            "valueName": spec["value"], "tenantId": int(org)}
    if row is None:
        body = dict(base)
        for k in ("parameterType", "paramValueSource", "lovCode"):
            v = M.norm(def_row.get(k))
            if v is not None:
                body[k] = v
        return [body]
    body = dict(row)
    body.update(base)
    return [body]


def run_set_value(args):
    """--set-value 主流程：查定义 → 三参数查行 → dry 计划 / --yes 写入 → 直查验证。"""
    try:
        spec = parse_value_spec(args.set_value)
    except ValueSpecError as e:
        print(str(e), file=sys.stderr)
        return 1
    try:
        int(args.org)
    except (TypeError, ValueError):
        print("--org 必须是数字（organizationId），当前值：%r" % args.org, file=sys.stderr)
        return 1
    cfg = ready_env(args.to, args)
    if cfg is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "param-set-value", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    print("查目标环境 %s 参数定义 …" % args.to)
    try:
        rows = pull_params(cfg, args.org, insecure=args.insecure)
    except M.ApiError as e:
        print("环境 %s 参数定义列表拉取失败：%s" % (args.to, e), file=sys.stderr)
        if "PERMISSION_NOT_PASS" in str(e) or "HTTP 403" in str(e):
            print("账号没有 hfins-base 参数管理权限（403）：先授权再设值（参数只在 /hfbs，无旁路）。",
                  file=sys.stderr)
        return 1
    def_row = index_by_code(rows).get(spec["code"])
    if def_row is None:
        print("环境 %s 没有 parameterCode %s：先迁定义（--from/--codes）或页面建定义，再设值。"
              % (args.to, spec["code"]), file=sys.stderr)
        return 1

    row, err = fetch_value_row(cfg, args.org, spec, args)
    if err:
        print(err, file=sys.stderr)
        return 1
    cur = M.norm(row.get("valueCode")) if row else None
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump({"spec": spec, "row_before": row}, f, ensure_ascii=False, indent=1, default=str)

    print("")
    print("设值计划（%s）" % ("dry" if not args.yes else "执行"))
    print("  参数     %s @ %s（levelValue=%s）" % (spec["code"], spec["level"], spec["levelValue"]))
    if row is None:
        print("  现状     无值行（定义 defaultValueCode=%s 只是运行期兜底显示）"
              % M.norm(def_row.get("defaultValueCode")))
        print("  动作     插入值行 → %s" % spec["value"])
    elif cur == spec["value"]:
        print("  现状     值行已是 %s（版本 %s）——无需写入"
              % (cur, row.get("objectVersionNumber")))
        print("  快照     %s" % snap_dir)
        return 0
    else:
        print("  现状     值行 = %s（版本 %s）" % (cur, row.get("objectVersionNumber")))
        print("  动作     更新值行 %s → %s" % (cur, spec["value"]))
    if not args.yes:
        print("  快照     %s" % snap_dir)
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python param_migrate.py --to %s --set-value %s --yes" % (args.to, args.set_value))
        return 3

    body = build_value_bodies(def_row, row, spec, args.org)
    action = "设值 %s" % spec["code"]
    print("")
    print("开始写目标环境 %s …" % args.to)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    try:
        M.api(cfg, "POST", VALUE_ROW_PATH % args.org, body=body, desc=action,
              insecure=args.insecure, timeout=args.timeout)
        xlog.add(action, "POST", VALUE_ROW_PATH % args.org, body, True, "")
    except M.ApiError as e:
        xlog.add(action, "POST", VALUE_ROW_PATH % args.org, body, False, e)
        print("写入失败：%s" % e, file=sys.stderr)
        return 1

    row_after, err = fetch_value_row(cfg, args.org, spec, args)
    if err:
        print(err, file=sys.stderr)
        return 1
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump({"row": row_after}, f, ensure_ascii=False, indent=1, default=str)
    got = M.norm(row_after.get("valueCode")) if row_after else None
    if got != spec["value"]:
        print("回读残差   值 = %r（应为 %r）" % (got, spec["value"]), file=sys.stderr)
        return 1
    print("回读验证   值行 = %s（版本 %s），残差 0" % (got, row_after.get("objectVersionNumber")))
    print("完成：%s @ %s 已设为 %s。快照留档于 %s"
          % (spec["code"], args.to, spec["value"], snap_dir))
    print("（by-code 是运行期缓存读值，短时可能仍回旧值；以值行三参数直查为准。）")
    return 0


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="系统参数（hfins-base /hfbs）参数定义跨环境迁移："
                                        "按 parameterCode 对齐，先 dry 后 --yes；迁移对比永不写值，"
                                        "--set-value 显式设值（人拍板的值才写）")
    ap.add_argument("--from", dest="frm", help="源环境名（需先登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（需先登记；--set-value 时的设值环境）")
    ap.add_argument("--codes", help="要迁的 parameterCode，逗号分隔")
    ap.add_argument("--prefix", help="按 parameterCode 前缀圈范围（如 CUX_）")
    ap.add_argument("--set-value", dest="set_value",
                    help="显式设值（需配 --to）：CODE[@LEVEL[:levelValue]]=VALUE，"
                         "缺省 SYSTEM 级、levelValue=1。先 dry 看计划，--yes 执行；"
                         "值由人拍板才写，迁移对比永远不写值")
    ap.add_argument("--org", default="0", help="organizationId，默认 0")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry，不写）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/param-migration/<时间戳>）")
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


def pull_side(cfg, name, codes, args, tag):
    """拉一侧：定义列表 + 范围内逐码 by-code 值。失败返回 (None, None, None)。

    403 是高频坑（有的环境 9999 没授 hfins-base 参数管理角色）：给明确指引，
    不让脚本裸抛 traceback。"""
    print("拉取%s %s 参数定义列表 …" % (tag, name))
    try:
        rows = pull_params(cfg, args.org, insecure=args.insecure)
    except M.ApiError as e:
        print("", file=sys.stderr)
        if "PERMISSION_NOT_PASS" in str(e) or "HTTP 403" in str(e):
            print("环境 %s 的账号没有 hfins-base 参数管理权限（403）：%s" % (name, e),
                  file=sys.stderr)
            print("参数接口只在 /hfbs（hpfm 不暴露，无旁路）。给账号授 hfins-base"
                  "参数管理角色，或换个有权限的账号登记后重跑。", file=sys.stderr)
        else:
            print("环境 %s 参数定义列表拉取失败：%s" % (name, e), file=sys.stderr)
        return None, None, None
    idx = index_by_code(rows)
    vals = {}
    for c in codes:
        vals[c] = pull_value(cfg, args.org, c, insecure=args.insecure,
                             timeout=args.timeout)
    return rows, idx, vals


def main(argv=None):
    args = parse_args(argv)
    if args.selftest:
        return selftest()

    if args.set_value:
        if not args.to:
            print("--set-value 需配 --to <环境名>（在哪个环境设值）。", file=sys.stderr)
            return 1
        return run_set_value(args)

    if not args.frm or not args.to:
        print("必须给 --from <源环境> --to <目标环境>。先 dry 看差异，确认后加 --yes。",
              file=sys.stderr)
        return 1
    if not args.codes and not args.prefix:
        print("必须用 --codes <parameterCode,...> 或 --prefix <前缀> 圈范围；不提供 --all。",
              file=sys.stderr)
        return 1
    try:
        int(args.org)
    except (TypeError, ValueError):
        print("--org 必须是数字（organizationId），当前值：%r" % args.org, file=sys.stderr)
        return 1

    cfg_src = ready_env(args.frm, args)
    cfg_tgt = ready_env(args.to, args)
    if cfg_src is None or cfg_tgt is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "param-migration", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    # ---- 源侧：列表建索引 → 圈范围 ----
    src_rows, src_idx, src_vals = pull_side(cfg_src, args.frm, [], args, "源环境")
    if src_rows is None:
        return 1
    codes, wanted = select_codes(src_idx.keys(), args)
    missing_src = [c for c in wanted if c not in src_idx]
    print("范围      %d 个（源列表 %d 个）" % (len(codes), len(src_rows)))
    for c in missing_src:
        print("[warn] 源环境没有 parameterCode：%s" % c, file=sys.stderr)
    for c in codes:
        src_vals[c] = pull_value(cfg_src, args.org, c, insecure=args.insecure,
                                 timeout=args.timeout)

    # ---- 目标侧 ----
    tgt_rows, tgt_idx, tgt_vals = pull_side(cfg_tgt, args.to, codes, args, "目标环境")
    if tgt_rows is None:
        return 1

    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump({"list": src_rows, "values": src_vals}, f,
                  ensure_ascii=False, indent=1, default=str)
    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump({"list": tgt_rows, "values": tgt_vals}, f,
                  ensure_ascii=False, indent=1, default=str)

    # ---- 计划 + 值差异（只报告）----
    plan = plan_params(src_idx, tgt_idx, codes)
    for c in missing_src:
        plan["refused"].append({"code": c, "reason": "源环境不存在该 parameterCode"})
    value_diffs = []
    for c in codes:
        value_diffs.append(dict(value_diff(src_vals.get(c), tgt_vals.get(c)), code=c))
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump({"plan": plan, "values": value_diffs}, f,
                  ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan, value_diffs)

    print("")
    print("计划（%s）" % ("dry" if not args.yes else "执行"))
    print("  定义  新建 %d | 更新 %d | 一致 %d | 拒绝 %d"
          % (len(plan["create"]), len(plan["update"]), len(plan["same"]),
             len(plan["refused"])))
    n_val = sum(1 for d in value_diffs
                if d.get("diff") or d.get("src_only") or d.get("tgt_only"))
    print("  值差异 %d 个（只报告不迁移）" % n_val)
    print("  报告     %s" % report_path)

    if plan_work_count(plan) == 0:
        print("")
        print("定义无差异%s。" % ("，值有差异见报告" if n_val else "，值也一致"))
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python param_migrate.py --from %s --to %s %s --yes"
              % (args.frm, args.to,
                 "--codes %s" % args.codes if args.codes else "--prefix %s" % args.prefix))
        return 3

    # ---- 执行（定义 singleSave：POST 创建或更新；值不写）----
    print("")
    print("开始写目标环境 %s …" % args.to)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    errors = []

    _, tgt_idx_fresh, _ = pull_side(cfg_tgt, args.to, [], args, "（刷新目标）")
    if tgt_idx_fresh is None:
        print("目标环境刷新失败，中止（未写任何数据）。", file=sys.stderr)
        return 1

    for it in plan["create"]:
        tgt = tgt_idx_fresh.get(it["code"])
        action = "%s %s" % ("更新参数" if tgt else "新建参数", it["code"])
        try:
            M.api(cfg_tgt, "POST", PARAM_PATH % args.org,
                  body=build_save_body(it["src"], tgt, args.org),
                  desc=action, insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, "POST", PARAM_PATH % args.org,
                     build_save_body(it["src"], tgt, args.org), True, "")
        except M.ApiError as e:
            xlog.add(action, "POST", PARAM_PATH % args.org, {}, False, e)
            errors.append("%s：%s" % (action, e))
        time.sleep(args.sleep)
    for it in plan["update"]:
        tgt = tgt_idx_fresh.get(it["code"])
        if tgt is None:
            errors.append("%s：目标环境找不到该参数（执行期间被人删了？），跳过" % it["code"])
            continue
        action = "更新参数 %s" % it["code"]
        body = build_save_body(it["src"], tgt, args.org)
        try:
            M.api(cfg_tgt, "POST", PARAM_PATH % args.org, body=body, desc=action,
                  insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, "POST", PARAM_PATH % args.org, body, True, "")
        except M.ApiError as e:
            xlog.add(action, "POST", PARAM_PATH % args.org, body, False, e)
            errors.append("%s：%s" % (action, e))
        time.sleep(args.sleep)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败/跳过项：" % len(errors))
        for e in errors[:10]:
            print("  - %s" % e[:200])

    # ---- 回读验证 ----
    print("")
    print("回读目标环境验证 …")
    _, tgt_idx_after, _ = pull_side(cfg_tgt, args.to, [], args, "（回读）")
    if tgt_idx_after is None:
        return 1
    plan_after = plan_params(src_idx, tgt_idx_after, codes)
    residual = plan_work_count(plan_after)
    tgt_vals_after = {c: pull_value(cfg_tgt, args.org, c, insecure=args.insecure,
                                    timeout=args.timeout) for c in codes}
    value_diffs_after = [dict(value_diff(src_vals.get(c), tgt_vals_after.get(c)), code=c)
                          for c in codes]
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump({"list_index": list(tgt_idx_after.values()), "values": tgt_vals_after},
                  f, ensure_ascii=False, indent=1, default=str)
    write_report(report_path, args, plan_after, value_diffs_after,
                 executed=True, residual=residual)
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        print("残差报告   %s" % report_path)
        return 1
    if errors:
        print("有失败/跳过项，见 execute.log；残差为 0 的部分已成功。")
        return 1
    print("")
    print("完成：范围内参数定义已对齐，残差 0。快照留档于 %s" % snap_dir)
    print("（参数值从不迁移——值有差异见报告，人工决定。）")
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    src_row = {"parameterCode": "CUX_ADD_FILE_TIMEOUT", "parameterId": "=Q0===",
               "parameterName": "附件补录超时退回时间", "parameterType": "BASIC_MANAGEMENT",
               "paramValueSource": "NUMERIC", "description": "附件补录超时退回时间",
               "defaultValueCode": "48", "userChangeableFlag": False,
               "userVisibleFlag": False, "parameterLevel": "",
               "startDateActive": "2026-04-01 00:00:00", "encryptValueFlag": False,
               "tenantId": 0, "objectVersionNumber": 5, "_token": "T1"}

    # 归一化：布尔统一、日期截天、文本 trim
    assert norm_cmp_param("userChangeableFlag", False) == 0
    assert norm_cmp_param("userChangeableFlag", True) == 1 == norm_cmp_param("userChangeableFlag", 1)
    assert norm_cmp_param("startDateActive", "2026-04-01 00:00:00") == "2026-04-01"
    assert norm_cmp_param("defaultValueCode", " 48 ") == "48"
    assert pick_param(src_row, ["defaultValueCode"])["defaultValueCode"] == "48"

    # 索引与选择
    idx = index_by_code([src_row, {"parameterCode": " CUX_ OTHER "}])
    assert set(idx) == {"CUX_ADD_FILE_TIMEOUT", "CUX_ OTHER"}
    a = parse_args(["--from", "u", "--to", "d", "--codes", "CUX_ADD_FILE_TIMEOUT"])
    codes, wanted = select_codes(idx.keys(), a)
    assert codes == ["CUX_ADD_FILE_TIMEOUT"]

    # 计划：新建（目标没有）
    plan = plan_params({"CUX_ADD_FILE_TIMEOUT": src_row}, {}, ["CUX_ADD_FILE_TIMEOUT"])
    assert len(plan["create"]) == 1

    # 计划：一致（布尔 False 与 0 等价，两边表示不同也能判同）
    plan = plan_params({"C": dict(src_row, parameterCode="C")},
                       {"C": dict(src_row, parameterCode="C", parameterId="=X===",
                                  userChangeableFlag=0, startDateActive="2026-04-01")},
                       ["C"])
    assert len(plan["same"]) == 1 and plan["same"][0]["changes"] == {}

    # 计划：更新（仅 defaultValueCode 变）
    plan = plan_params({"C": dict(src_row, parameterCode="C", defaultValueCode="72")},
                       {"C": dict(src_row, parameterCode="C", parameterId="=X===")},
                       ["C"])
    assert len(plan["update"]) == 1
    assert set(plan["update"][0]["changes"]) == {"defaultValueCode"}

    # 计划：源缺 → 拒绝
    plan = plan_params({}, {}, ["CUX_MISSING"])
    assert len(plan["refused"]) == 1

    # 值对比：差异/源独有/目标独有/一致
    s = [{"levelCode": "SYSTEM", "levelValue": "1", "valueCode": "48"},
         {"levelCode": "TENANT", "levelValue": "0", "valueCode": "9"}]
    t = [{"levelCode": "SYSTEM", "levelValue": "1", "valueCode": "72"},
         {"levelCode": "ORG", "levelValue": "77", "valueCode": "5"}]
    d = value_diff(s, t)
    assert d["diff"] == [{"level": ("SYSTEM", "1"), "src": "48", "tgt": "72"}]
    assert d["src_only"] == [{"level": ("TENANT", "0"), "src": "9"}]
    assert d["tgt_only"] == [{"level": ("ORG", "77"), "tgt": "5"}]
    assert value_diff(s, [dict(r) for r in s])["same"] == 2
    assert value_diff(None, t)["unreadable"] is True

    # 请求体：新建不带平台字段
    body = build_save_body(src_row, None, "0")
    assert body["parameterCode"] == "CUX_ADD_FILE_TIMEOUT" and body["tenantId"] == 0
    assert body["defaultValueCode"] == "48" and body["userChangeableFlag"] is False
    assert "parameterId" not in body and "objectVersionNumber" not in body and "_token" not in body

    # 请求体：更新整行回传，保留目标平台字段
    tgt = dict(src_row, parameterId="=X===", objectVersionNumber=7, _token="T2",
               defaultValueCode="72")
    body = build_save_body(dict(src_row, defaultValueCode="48"), tgt, "0")
    assert body["parameterId"] == "=X===" and body["objectVersionNumber"] == 7
    assert body["_token"] == "T2" and body["defaultValueCode"] == "48"

    # 残差：迁移成功后再计划 → 0
    after = dict(src_row)
    assert plan_work_count(plan_params({"C": after}, {"C": dict(after)}, ["C"])) == 0

    # 设值语法：缺省 SYSTEM/1；@LEVEL；:levelValue；值含 =；空值/缺码拒绝
    s = parse_value_spec("CUX_ADD_FILE_TIMEOUT=72")
    assert s == {"code": "CUX_ADD_FILE_TIMEOUT", "level": "SYSTEM",
                 "levelValue": "1", "value": "72"}
    s = parse_value_spec(" CUX_X@TENANT:77=abc=def ")
    assert s["code"] == "CUX_X" and s["level"] == "TENANT" \
        and s["levelValue"] == "77" and s["value"] == "abc=def"
    s = parse_value_spec("CUX_X@ORG=x")
    assert s["level"] == "ORG" and s["levelValue"] == "1"
    for bad in ("CUX_X", "=72", "CUX_X=", "CUX_X@=72"):
        try:
            parse_value_spec(bad)
            raise SystemExit("应当抛 ValueSpecError：%r" % bad)
        except ValueSpecError:
            pass

    # 三参数直查 URL
    assert value_row_query("0", {"code": "C", "level": "SYSTEM", "levelValue": "1"}) == \
        "/hfbs/v1/0/parameter-value?parameterCode=C&levelCode=SYSTEM&levelValue=1&page=0&size=10"

    # 设值请求体：数组（服务端 List<DTO>），插入不带平台字段，带定义来源字段
    spec = {"code": "CUX_ADD_FILE_TIMEOUT", "level": "SYSTEM",
            "levelValue": "1", "value": "72"}
    bl = build_value_bodies(src_row, None, spec, "0")
    assert isinstance(bl, list) and len(bl) == 1
    b = bl[0]
    assert b["valueCode"] == "72" and b["valueName"] == "72" and b["tenantId"] == 0
    assert b["parameterType"] == "BASIC_MANAGEMENT" and b["paramValueSource"] == "NUMERIC"
    assert "parameterValueId" not in b and "objectVersionNumber" not in b and "_token" not in b

    # 设值请求体：更新整行回传（数组），保留 ID/版本/_token，值替换、levelValue 缺省补 1
    vrow = {"parameterValueId": "=X===", "objectVersionNumber": 2, "_token": "T2",
            "parameterCode": "CUX_ADD_FILE_TIMEOUT", "levelCode": "SYSTEM",
            "levelValue": "1", "valueCode": "48", "valueName": "48", "tenantId": 0,
            "parameterType": "BASIC_MANAGEMENT", "paramValueSource": "NUMERIC"}
    b = build_value_bodies(src_row, vrow, spec, "0")[0]
    assert b["parameterValueId"] == "=X===" and b["objectVersionNumber"] == 2 and b["_token"] == "T2"
    assert b["valueCode"] == "72" and b["valueName"] == "72" and b["levelValue"] == "1"

    print("自检通过：归一化/选择/计划/值对比/请求体/残差/设值语法与请求体 共 24 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
