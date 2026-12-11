# -*- coding: utf-8 -*-
"""调度任务（hzero-scheduler，表 hsdr_job_info）跨环境迁移：源环境 → 目标环境。

与 lov_migrate.py 的关系：值集走 hpfm，本脚本走调度平台（网关路由 /hsdr，
服务名 hzero-scheduler）。复用 lov_migrate 的登录库、api()（HTTP 200 但
failed=True 也抛错）、分页封装与执行日志。

对齐规则（与值集迁移同款纪律）：
- 业务键 = jobCode（如 HFSECM.DOWNLOAD_TASK_JOB，平台内唯一），不认平台 jobId；
  jobId/executorId/objectVersionNumber/_token 是环境内数据，一律用目标环境回读值。
- executorCode 是执行器业务编码，跨环境用它对齐执行器；创建时解析目标环境
  的 executorId，更新时保留目标行自己的 executorId。
- 触发计划（jobCron/startDate/endDate）随任务定义一起写。消息触发型任务没有
  cron（由业务服务 triggerJob 精确触发），迁过去不会自动跑。
- 只增改（upsert）：目标独有的任务只报告不删；本脚本**永不删除**任务。
- 站点级：当前平台任务全部 tenantId=0；非 0 租户任务 v1 不支持（跳过并报错）。
- 列表行缺同步字段（jobParam/executorStrategy 等在明细里），必须"列表建索引 +
  只给范围内任务补明细"再 diff——全部 3300 个头逐个补详情的教训（见 troubleshooting）。

安全注意：迁移带 cron 的任务 = 目标环境到点就会自动执行！dry 报告会标注 ⚠，
确认前想清楚。不想立刻跑：加 `--pause-after`（迁完自动把范围内带 cron 的任务
pause 掉，回读验证 PAUSED），或迁完手工用 pause 接口/控制台停用。

典型用法::

    python job_migrate.py --selftest                                  # 离线自检（不联网）
    python job_migrate.py --from uat --to dev --codes HFSECM.DOWNLOAD_TASK_JOB
    python job_migrate.py --from uat --to dev --codes HFSECM.DOWNLOAD_TASK_JOB --yes
    python job_migrate.py --from uat --to prod --codes A,B --yes --pause-after  # 迁完先停用

退出码：0 成功（无差异或执行后残差 0 且无拒绝项；--pause-after 停用失败也计 1）；1 失败；2 环境未登记；3 dry 有差异。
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
import lov_migrate as M  # noqa: E402  复用 api/paged/ExecLog/norm

try:  # Windows 控制台统一 UTF-8 输出
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

# ------------------------------------------------------------------ 平台常量

JOB_PATH = "/hsdr/v1/job-info"          # 任务定义 CRUD（站点级路径，无 {organizationId} 段）
EXECUTOR_PATH = "/hsdr/v1/executors"    # 执行器列表
# 运行控制（2026-12-09 PROD 实测）：POST body {"jobId": 加密ID}，成功回 HTTP 204 无 body；
# 状态迁移 NORMAL → PAUSED；resume 同形式恢复
PAUSE_PATH = "/hsdr/v1/job-info/pause"

# 任务定义：迁移/对比关注字段（jobCode 是键，不在此列）
JOB_SYNC_FIELDS = [
    "executorCode", "jobCron", "description", "jobParam", "alarmEmail",
    "executorStrategy", "failStrategy", "strategyParam", "glueType",
    "jobHandler", "cycleFlag", "serial", "expandParam", "initFlag",
    "logStrategy", "contextStrategy", "startDate", "endDate", "tenantId",
]
JOB_INT_FIELDS = {"cycleFlag", "serial", "initFlag", "orderSeq"}
JOB_DATE_FIELDS = {"startDate", "endDate"}


# ------------------------------------------------------------------ 归一化

def norm_cmp_job(field, v):
    """对比用归一化：文本 trim、数值 int、日期截到天。"""
    v = M.norm(v)
    if v is None:
        return None
    if field in JOB_INT_FIELDS:
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    if field in JOB_DATE_FIELDS:
        s = str(v)
        return s[:10] if len(s) >= 10 else s
    return v


def norm_body_job(field, v):
    """写接口用归一化：trim、数值转 int，其余原样（含 None）。"""
    v = M.norm(v)
    if v is not None and field in JOB_INT_FIELDS:
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    return v


def pick_job(row, fields, body=False):
    """从任务行挑出关注字段并归一化。body=True 构造写请求体。"""
    fn = norm_body_job if body else norm_cmp_job
    return {f: fn(f, row.get(f)) for f in fields}


def index_by_code(rows):
    out = {}
    for r in rows or []:
        code = M.norm(r.get("jobCode"))
        if code:
            out.setdefault(code, r)
    return out


# ------------------------------------------------------------------ 拉取

def pull_jobs(cfg, insecure=False):
    """分页拉全量任务列表（列表行缺部分同步字段，diff 前须补明细）。"""
    return M.paged(cfg, JOB_PATH, size=1000, desc="调度任务列表", insecure=insecure)


def pull_executors(cfg, insecure=False):
    return M.paged(cfg, EXECUTOR_PATH, size=500, desc="执行器列表", insecure=insecure)


def fetch_detail(cfg, list_row, insecure=False, timeout=90):
    """按列表行的加密 jobId 拉任务明细（原样 URL 编码回传）。"""
    enc = M.norm(list_row.get("jobId"))
    if not enc:
        raise M.ApiError("任务 %s 无 jobId，无法拉明细" % list_row.get("jobCode"))
    path = JOB_PATH + "/" + urllib.parse.quote(enc, safe="")
    return M.api(cfg, "GET", path, desc="任务明细 %s" % list_row.get("jobCode"),
                 insecure=insecure, timeout=timeout)


def enrich_details(cfg, rows, insecure=False, timeout=90):
    """只给范围内的任务补明细并合并（列表行打底，明细覆盖/补充）。"""
    merged = {}
    for r in rows:
        code = M.norm(r.get("jobCode"))
        try:
            detail = fetch_detail(cfg, r, insecure=insecure, timeout=timeout)
            merged[code] = dict(r)
            if isinstance(detail, dict):
                merged[code].update(detail)
        except M.ApiError as e:
            print("[warn] %s 明细拉取失败，用列表行对比（差异可能不全）：%s" % (code, e),
                  file=sys.stderr)
            merged[code] = dict(r)
    return merged


# ------------------------------------------------------------------ 计划

def find_executor(executors, executor_code):
    code = M.norm(executor_code)
    for e in executors or []:
        if M.norm(e.get("executorCode")) == code:
            return e
    return None


def plan_jobs(src_map, tgt_map, scope_codes, tgt_executors):
    """对比范围内任务。返回 create/update/same/refused/tgt_only 五组。"""
    plan = {"create": [], "update": [], "same": [], "refused": [], "tgt_only": []}
    for code in scope_codes:
        src = src_map.get(code)
        if src is None:
            plan["refused"].append({"code": code, "reason": "源环境不存在该 jobCode"})
            continue
        tgt = tgt_map.get(code)
        src_f = pick_job(src, JOB_SYNC_FIELDS)
        if M.norm(src.get("tenantId")) not in (None, 0):
            plan["refused"].append({"code": code, "reason": "tenantId=%r 非 0，"
                                     "v1 仅支持站点级（平台）任务" % src.get("tenantId")})
            continue
        item = {"code": code, "src": src, "tgt": tgt,
                "has_cron": bool(M.norm(src.get("jobCron"))),
                "executor": None, "executor_missing": False}
        if tgt is None:
            item["executor"] = find_executor(tgt_executors, src_f["executorCode"])
            item["executor_missing"] = item["executor"] is None
            plan["create"].append(item)
            continue
        tgt_f = pick_job(tgt, JOB_SYNC_FIELDS)
        if M.norm(tgt.get("tenantId")) not in (None, 0):
            plan["refused"].append({"code": code, "reason": "目标环境 tenantId=%r "
                                     "非 0，v1 仅支持站点级" % tgt.get("tenantId")})
            continue
        if src_f["executorCode"] != tgt_f["executorCode"]:
            plan["refused"].append({"code": code, "reason": "执行器编码不一致 "
                                     "(%s → %s)，换执行器是结构性变化，不自动改"
                                     % (tgt_f["executorCode"], src_f["executorCode"])})
            continue
        changes = {f: {"src": src_f[f], "tgt": tgt_f[f]}
                   for f in JOB_SYNC_FIELDS if src_f[f] != tgt_f[f]}
        item["changes"] = changes
        (plan["update"] if changes else plan["same"]).append(item)
    return plan


def select_codes(all_codes, args):
    codes, wanted = [], [c for c in (args.codes or "").split(",") if M.norm(c)]
    wanted = [M.norm(c) for c in wanted]
    for c in all_codes:
        if c in wanted or (args.prefix and c.startswith(args.prefix)):
            codes.append(c)
    return codes, wanted


def tgt_only_rows(tgt_map, src_map, codes):
    """目标独有（范围内）：只报告不删。--codes 圈定单个时不适用；--prefix 时有意义。"""
    return [row for code, row in tgt_map.items()
            if code in codes and code not in src_map]


def plan_work_count(plan):
    return len(plan["create"]) + len(plan["update"]) + len(plan["refused"])


# ------------------------------------------------------------------ 请求体

def build_create_body(src, executor_row):
    body = {"jobCode": M.norm(src.get("jobCode")),
            "executorId": executor_row.get("executorId")}
    body.update(pick_job(src, JOB_SYNC_FIELDS, body=True))
    return body


def build_update_body(src, tgt_row):
    """整行回传：保留目标行平台字段（jobId/executorId/版本号/_token），覆盖同步字段。"""
    body = dict(tgt_row)
    body.update(pick_job(src, JOB_SYNC_FIELDS, body=True))
    body["jobCode"] = M.norm(src.get("jobCode"))
    return body


# ------------------------------------------------------------------ 报告

def write_report(path, args, plan, executed=False, residual=None):
    def v(x):
        return "—" if x is None else repr(x)
    lines = ["# 调度任务迁移报告（job_migrate）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 方向：`%s` → `%s`；范围：%s" % (
        args.frm, args.to, args.codes and "--codes %s" % args.codes or
        ("--prefix %s" % args.prefix if args.prefix else "（全部）")))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 动作 | 数量 |")
    lines.append("|---|---|")
    for k, label in (("create", "新建"), ("update", "更新"), ("same", "一致"),
                     ("refused", "拒绝（需人工）"), ("tgt_only", "目标独有（不动）")):
        lines.append("| %s | %d |" % (label, len(plan[k])))
    lines.append("")
    if plan["create"]:
        lines.append("## 新建（%d）" % len(plan["create"]))
        lines.append("")
        for it in plan["create"]:
            mark = " ⚠ 带 cron（%s），迁过去到点就跑" % it["src"].get("jobCron") \
                if it["has_cron"] else ""
            ex = it["tgt"] and "" or ("执行器 %s（已解析）" %
                                      M.norm(it["src"].get("executorCode")))
            if it["executor_missing"]:
                ex = "⚠ 目标环境缺执行器 %s，执行将被跳过" % M.norm(it["src"].get("executorCode"))
            lines.append("- **%s**%s，%s" % (it["code"], mark, ex))
        lines.append("")
    if plan["update"]:
        lines.append("## 更新（%d）" % len(plan["update"]))
        lines.append("")
        for it in plan["update"]:
            mark = " ⚠ 带 cron" if it["has_cron"] else ""
            lines.append("- **%s**%s" % (it["code"], mark))
            for f, d in it["changes"].items():
                lines.append("  - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        lines.append("")
    if plan["refused"]:
        lines.append("## 拒绝（工具不碰，需人工处理）")
        lines.append("")
        for r in plan["refused"]:
            lines.append("- **%s**：%s" % (r["code"], r["reason"]))
        lines.append("")
    if plan["tgt_only"]:
        lines.append("## 目标独有（本工具不删，只报告）")
        lines.append("")
        for r in plan["tgt_only"]:
            lines.append("- %s（%s）" % (r.get("jobCode"), r.get("description") or "—"))
        lines.append("")
    lines.append("> 任务状态（jobStatus）与执行器在线状态是运行态，不参与同步；"
                  "执行器必须已在目标环境注册（服务启动过一次即自动注册）。")
    lines.append("> 本工具永不删除任务；目标独有任务的去留由人工决定。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="调度任务（hzero-scheduler）跨环境迁移："
                                        "按 jobCode 对齐，先 dry 后 --yes")
    ap.add_argument("--from", dest="frm", help="源环境名（需先登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（需先登记）")
    ap.add_argument("--codes", help="要迁的 jobCode，逗号分隔（如 HFSECM.DOWNLOAD_TASK_JOB）")
    ap.add_argument("--prefix", help="按 jobCode 前缀圈范围（如 HFSECM.）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry，不写）")
    ap.add_argument("--pause-after", dest="pause_after", action="store_true",
                    help="迁完把范围内带 cron 且在跑（NORMAL）的任务停用（pause），"
                         "回读验证 PAUSED；上线窗口再页面「恢复」或 resume 接口启用")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/job-migration/<时间戳>）")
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


def main(argv=None):
    args = parse_args(argv)
    if args.selftest:
        return selftest()

    if not args.frm or not args.to:
        print("必须给 --from <源环境> --to <目标环境>。先 dry 看差异，确认后加 --yes。",
              file=sys.stderr)
        return 1
    if not args.codes and not args.prefix:
        print("必须用 --codes <jobCode,...> 或 --prefix <前缀> 圈范围；调度任务不提供 --all。",
              file=sys.stderr)
        return 1

    cfg_src = ready_env(args.frm, args)
    cfg_tgt = ready_env(args.to, args)
    if cfg_src is None or cfg_tgt is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "job-migration", datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    # ---- 拉取：列表建索引 → 圈范围 → 只给范围内补明细（别全量补，3300 头的教训）----
    print("拉取源环境 %s 任务列表 …" % args.frm)
    src_rows = pull_jobs(cfg_src, insecure=args.insecure)
    src_idx = index_by_code(src_rows)
    codes, wanted = select_codes(src_idx.keys(), args)
    missing_src = [c for c in wanted if c not in src_idx]
    print("范围      %d 个（源列表 %d 个）" % (len(codes), len(src_rows)))
    if missing_src:
        for c in missing_src:
            print("[warn] 源环境没有 jobCode：%s" % c, file=sys.stderr)

    print("补拉源明细（仅范围内）…")
    src_map = enrich_details(cfg_src, [src_idx[c] for c in codes],
                             insecure=args.insecure, timeout=args.timeout)
    print("拉取目标环境 %s 任务列表 …" % args.to)
    tgt_rows = pull_jobs(cfg_tgt, insecure=args.insecure)
    tgt_idx = index_by_code(tgt_rows)
    tgt_map = enrich_details(cfg_tgt, [tgt_idx[c] for c in codes if c in tgt_idx],
                             insecure=args.insecure, timeout=args.timeout)
    tgt_executors = pull_executors(cfg_tgt, insecure=args.insecure)
    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump({"list": src_rows, "details": src_map}, f,
                  ensure_ascii=False, indent=1, default=str)
    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump({"list": tgt_rows, "details": tgt_map, "executors": tgt_executors},
                  f, ensure_ascii=False, indent=1, default=str)

    # ---- 计划 ----
    plan = plan_jobs(src_map, tgt_map, codes, tgt_executors)
    plan["tgt_only"] = tgt_only_rows(tgt_map, src_map, codes)
    for r in missing_src:
        plan["refused"].append({"code": r, "reason": "源环境不存在该 jobCode"})
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan)

    print("")
    print("计划（%s）" % ("dry" if not args.yes else "执行"))
    print("  新建 %d | 更新 %d | 一致 %d | 拒绝 %d | 目标独有 %d（不动）"
          % (len(plan["create"]), len(plan["update"]), len(plan["same"]),
             len(plan["refused"]), len(plan["tgt_only"])))
    print("  报告     %s" % report_path)
    cron_jobs = [it["code"] for it in plan["create"] + plan["update"] if it["has_cron"]]
    if cron_jobs:
        print("  ⚠ 带定时计划（迁过去到点自动执行）：%s" % "、".join(cron_jobs))
    if args.pause_after:
        print("  --pause-after：执行后自动停用范围内带 cron 的任务（页面恢复/暂停）")

    if plan_work_count(plan) == 0:
        print("")
        print("无差异，目标环境已与源一致（范围内）。")
        if args.pause_after and args.yes:
            return 1 if run_pause_after(cfg_tgt, codes, tgt_map, args, snap_dir) else 0
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python job_migrate.py --from %s --to %s %s --yes"
              % (args.frm, args.to,
                 "--codes %s" % args.codes if args.codes else "--prefix %s" % args.prefix))
        return 3

    # ---- 执行 ----
    print("")
    print("开始写目标环境 %s …" % args.to)
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    errors = []

    tgt_idx_fresh = index_by_code(pull_jobs(cfg_tgt, insecure=args.insecure))
    executors_fresh = pull_executors(cfg_tgt, insecure=args.insecure)

    def do_write(action, method, body, note=""):
        try:
            M.api(cfg_tgt, method, JOB_PATH, body=body, desc=action,
                  insecure=args.insecure, timeout=args.timeout)
            xlog.add(action, method, JOB_PATH, body, True, note)
            return True
        except M.ApiError as e:
            xlog.add(action, method, JOB_PATH, body, False, e)
            errors.append("%s：%s" % (action, e))
            return False

    for it in plan["create"]:
        if it["executor_missing"]:
            errors.append("%s：目标环境缺执行器 %s，跳过（先启动对应服务注册执行器）"
                          % (it["code"], M.norm(it["src"].get("executorCode"))))
            continue
        executor = find_executor(executors_fresh, it["src"].get("executorCode"))
        if executor is None:
            errors.append("%s：目标执行器在执行时不见了，跳过" % it["code"])
            continue
        do_write("新建任务 %s" % it["code"], "POST", build_create_body(it["src"], executor))
        time.sleep(args.sleep)
    for it in plan["update"]:
        fresh = tgt_idx_fresh.get(it["code"])
        if fresh is None:
            errors.append("%s：目标环境找不到该任务（执行期间被人删了？），跳过" % it["code"])
            continue
        try:
            fresh_detail = fetch_detail(cfg_tgt, fresh, insecure=args.insecure,
                                        timeout=args.timeout)
            if isinstance(fresh_detail, dict):
                merged = dict(fresh)
                merged.update(fresh_detail)
            else:
                merged = dict(fresh)
        except M.ApiError as e:
            errors.append("%s：刷新明细失败（%s），用列表行更新" % (it["code"], e))
            merged = dict(fresh)
        do_write("更新任务 %s" % it["code"], "PUT", build_update_body(it["src"], merged))
        time.sleep(args.sleep)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败/跳过项：" % len(errors))
        for e in errors[:10]:
            print("  - %s" % e[:200])

    # ---- 回读验证 ----
    print("")
    print("回读目标环境验证 …")
    rows_after = pull_jobs(cfg_tgt, insecure=args.insecure)
    idx_after = index_by_code(rows_after)
    map_after = enrich_details(cfg_tgt, [idx_after[c] for c in codes if c in idx_after],
                               insecure=args.insecure, timeout=args.timeout)
    plan_after = plan_jobs(src_map, map_after, codes, executors_fresh)
    plan_after["tgt_only"] = []
    residual = plan_work_count(plan_after)
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump({"list": rows_after, "details": map_after}, f,
                  ensure_ascii=False, indent=1, default=str)
    write_report(report_path, args, plan_after, executed=True, residual=residual)
    print("回读残差   %d（应为 0）" % residual)
    if residual:
        print("残差报告   %s" % report_path)
        return 1
    if errors:
        print("有失败/跳过项，见 execute.log；残差为 0 的部分已成功。")
        return 1
    if args.pause_after:
        if run_pause_after(cfg_tgt, codes, map_after, args, snap_dir):
            return 1
    print("")
    print("完成：范围内任务已对齐，残差 0。快照留档于 %s" % snap_dir)
    return 0


# ------------------------------------------------------------------ 迁完停用（--pause-after）

def pausable_jobs(codes, details_map):
    """范围内带 cron 且在跑（jobStatus=NORMAL）的任务 → 需要停用的清单。

    已 PAUSED 的跳过（幂等）；无 cron 的消息触发型本来就不用停。"""
    out = []
    for c in codes:
        row = details_map.get(c)
        if not row or not M.norm(row.get("jobCron")):
            continue
        if M.norm(row.get("jobStatus")) != "NORMAL":
            continue
        out.append((c, row))
    return out


def run_pause_after(cfg_tgt, codes, details_map, args, snap_dir):
    """迁完停用：逐个 POST pause，再拉明细回读验证 PAUSED。返回失败数（0=全成）。"""
    targets = pausable_jobs(codes, details_map)
    print("")
    print("停用阶段（--pause-after）")
    if not targets:
        for c in codes:
            row = details_map.get(c)
            if row is None:
                continue
            if not M.norm(row.get("jobCron")):
                print("  %s：无 cron（消息触发型），无需停用" % c)
            elif M.norm(row.get("jobStatus")) != "NORMAL":
                print("  %s：已是 %s，跳过" % (c, row.get("jobStatus")))
        print("没有需要停用的任务。")
        return 0
    xlog = M.ExecLog(os.path.join(snap_dir, "execute.log"))
    fails = 0
    for code, row in targets:
        enc = M.norm(row.get("jobId"))
        if not enc:
            print("  [fail] %s：无 jobId，无法停用" % code, file=sys.stderr)
            fails += 1
            continue
        action, body = "停用任务 %s" % code, {"jobId": enc}
        try:
            M.api(cfg_tgt, "POST", PAUSE_PATH, body=body, desc=action,
                  insecure=args.insecure, timeout=args.timeout)
        except M.ApiError as e:
            xlog.add(action, "POST", PAUSE_PATH, body, False, e)
            print("  [fail] %s：%s" % (code, e), file=sys.stderr)
            fails += 1
            continue
        xlog.add(action, "POST", PAUSE_PATH, body, True, "")
        try:
            after = fetch_detail(cfg_tgt, row, insecure=args.insecure, timeout=args.timeout)
            status = M.norm(after.get("jobStatus")) if isinstance(after, dict) else None
        except M.ApiError:
            status = None
        if status == "PAUSED":
            print("  %s：已停用（PAUSED）" % code)
        else:
            print("  [fail] %s：pause 已提交但回读状态 %r，人工确认" % (code, status),
                  file=sys.stderr)
            fails += 1
        time.sleep(args.sleep)
    if fails:
        print("停用阶段有 %d 个失败，见 execute.log。" % fails)
    else:
        print("停用完成：共 %d 个已 PAUSED；上线窗口用页面「恢复」或 POST %s "
              "（body 同形式）启用。" % (len(targets), PAUSE_PATH.replace("pause", "resume")))
    return fails


# ------------------------------------------------------------------ 离线自检

def selftest():
    src_row = {"jobCode": "HFSECM.DOWNLOAD_TASK_JOB", "jobId": "=AAA===",
               "description": "档案批量下载主Job", "jobParam": "",
               "executorStrategy": "POLLING", "failStrategy": "IGNORE",
               "strategyParam": "{}", "glueType": "SIMPLE",
               "jobHandler": "downloadTaskJob", "cycleFlag": 1, "tenantId": 0,
               "serial": 1, "initFlag": 0, "logStrategy": "ALL",
               "executorCode": "HFSECM_EXECUTOR", "objectVersionNumber": 13,
               "_token": "T1"}

    # 归一化：cycleFlag 字符串数字对比时按 int
    assert norm_cmp_job("cycleFlag", "1") == 1 == norm_cmp_job("cycleFlag", 1)
    assert norm_cmp_job("jobCron", " 0 0 2 * * ? ") == "0 0 2 * * ?"
    assert norm_cmp_job("startDate", "2026-08-18 10:00:00") == "2026-08-18"
    assert norm_body_job("cycleFlag", "1") == 1 and norm_body_job("jobParam", " x ") == "x"
    assert norm_body_job("alarmEmail", None) is None               # 不瞎补默认值

    # 索引与选择
    idx = index_by_code([src_row, {"jobCode": " HFSECM.OTHER "}])
    assert set(idx) == {"HFSECM.DOWNLOAD_TASK_JOB", "HFSECM.OTHER"}
    a = parse_args(["--from", "u", "--to", "d", "--codes", "HFSECM.DOWNLOAD_TASK_JOB"])
    codes, wanted = select_codes(idx.keys(), a)
    assert codes == ["HFSECM.DOWNLOAD_TASK_JOB"]

    # 计划：新建（目标没有）
    plan = plan_jobs({"HFSECM.DOWNLOAD_TASK_JOB": src_row}, {}, ["HFSECM.DOWNLOAD_TASK_JOB"], [])
    assert len(plan["create"]) == 1 and plan["create"][0]["executor_missing"] is True
    ex_row = {"executorCode": "HFSECM_EXECUTOR", "executorId": "=EXE==="}
    plan = plan_jobs({"HFSECM.DOWNLOAD_TASK_JOB": src_row}, {}, ["HFSECM.DOWNLOAD_TASK_JOB"],
                     [ex_row])
    assert plan["create"][0]["executor"] is ex_row
    assert plan["create"][0]["has_cron"] is False                 # 消息触发型无 cron

    # 计划：一致
    plan = plan_jobs({"HFSECM.DOWNLOAD_TASK_JOB": src_row},
                     {"HFSECM.DOWNLOAD_TASK_JOB": dict(src_row, jobId="=BBB===")},
                     ["HFSECM.DOWNLOAD_TASK_JOB"], [])
    assert len(plan["same"]) == 1 and plan["same"][0]["changes"] == {}

    # 计划：更新（仅 description 变）
    plan = plan_jobs({"HFSECM.DOWNLOAD_TASK_JOB": dict(src_row, description="改了")},
                     {"HFSECM.DOWNLOAD_TASK_JOB": dict(src_row, jobId="=BBB===")},
                     ["HFSECM.DOWNLOAD_TASK_JOB"], [])
    assert len(plan["update"]) == 1 and set(plan["update"][0]["changes"]) == {"description"}

    # 计划：cron 任务 → has_cron 置位
    plan = plan_jobs({"J1": dict(src_row, jobCode="J1", jobCron="0 0 2 * * ?")},
                     {"J1": dict(src_row, jobCode="J1", jobCron="0 0 3 * * ?")}, ["J1"], [])
    assert plan["update"][0]["has_cron"] is True
    assert plan["update"][0]["changes"]["jobCron"] == {
        "src": "0 0 2 * * ?", "tgt": "0 0 3 * * ?"}

    # 计划：执行器编码不一致 → 拒绝（结构性）
    plan = plan_jobs({"J1": dict(src_row, jobCode="J1")},
                     {"J1": dict(src_row, jobCode="J1",
                                 executorCode="OTHER_EXECUTOR")}, ["J1"], [])
    assert len(plan["refused"]) == 1

    # 计划：非 0 租户 → 拒绝
    plan = plan_jobs({"J1": dict(src_row, jobCode="J1", tenantId=2)}, {}, ["J1"], [])
    assert len(plan["refused"]) == 1

    # 请求体：新建不带平台字段，executorId 用目标环境的
    body = build_create_body(src_row, ex_row)
    assert body["executorId"] == "=EXE===" and body["jobCode"] == "HFSECM.DOWNLOAD_TASK_JOB"
    assert body["cycleFlag"] == 1 and body["executorCode"] == "HFSECM_EXECUTOR"
    assert "jobId" not in body and "objectVersionNumber" not in body and "_token" not in body

    # 请求体：更新保留目标行平台字段（jobId/executorId/版本号/_token），覆盖同步字段
    tgt_row = dict(src_row, jobId="=BBB===", executorId="=EXE_TGT===",
                   objectVersionNumber=7, _token="T2", description="旧", serial=0)
    body = build_update_body(dict(src_row, description="新"), tgt_row)
    assert body["jobId"] == "=BBB===" and body["executorId"] == "=EXE_TGT==="
    assert body["objectVersionNumber"] == 7 and body["_token"] == "T2"
    assert body["description"] == "新" and body["serial"] == 1

    # 残差：迁移成功后的状态再计划 → 0
    after = dict(src_row, jobId="=CCC===")
    assert plan_work_count(plan_jobs({"J1": after}, {"J1": dict(after)}, ["J1"], [])) == 0

    # 停用清单：带 cron 且 NORMAL 才停；已 PAUSED 跳过；无 cron 不需要
    dm = {"J_RUN": {"jobCode": "J_RUN", "jobId": "=R===", "jobCron": "0 0 * * * ?",
                   "jobStatus": "NORMAL"},
          "J_PAUSED": {"jobCode": "J_PAUSED", "jobId": "=P===", "jobCron": "0 0 * * * ?",
                       "jobStatus": "PAUSED"},
          "J_MSG": {"jobCode": "J_MSG", "jobId": "=M===", "jobStatus": "NORMAL"}}
    got = pausable_jobs(["J_RUN", "J_PAUSED", "J_MSG", "J_MISSING"], dm)
    assert [c for c, _ in got] == ["J_RUN"]
    assert pausable_jobs(["J_PAUSED"], dm) == []
    assert pausable_jobs(["J_MSG"], dm) == []

    print("自检通过：归一化/索引选择/计划/请求体/残差/停用清单 共 23 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
