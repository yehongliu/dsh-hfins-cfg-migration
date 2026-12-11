# -*- coding: utf-8 -*-
"""编码规则（hpfm 平台【编码规则】页，表 hpfm_code_rule/_dist/_detail）跨环境迁移：源 → 目标。

与 lov_migrate.py 的关系：同走 hpfm 网关路由，复用登录库、api()（HTTP 200 但
failed=True 也抛错）、分页封装与执行日志。对象三级：

    规则头 hpfm_code_rule（键 = ruleCode，如 SHUI_CUSTOMER_DB）
      └── 层级分配 hpfm_code_rule_dist（键 = levelCode+levelValue，随头详情返回
          codeRuleDistDTOList【注意是分页对象 size=20】）
            └── 规则段 hpfm_code_rule_detail（键 = orderSeq，
                按 dist 加密 id 拉段列表 codeRuleDetailDTOList）

对齐规则（与其他迁移同款纪律）：
- 业务键 = ruleCode / (levelCode, levelValue) / orderSeq；ruleId/ruleDistId/
  ruleDetailId/objectVersionNumber/_token 是环境内数据，更新时用目标回读值整行回传。
- 三级写路径全部 POST singleSave（带平台 id=更新，不带=新建）——与参数定义同款。
- **运行态字段永不迁**：currentValue（序列当前值）、usedFlag（使用过）、resetData
  （上次重置日期）、resetFlag（重置操作标志）——序列计数是目标环境的业务数据，
  用源值覆盖会造成编码重复。新建序列段时服务端按 startValue 自行初始化。
- startValue 是定义字段（迁移）；ruleLevel 是部署属性（不迁不比，两端不一致=拒绝）。
- 规则段对齐键 orderSeq 无强唯一约束：源端同层级 orderSeq 重复 → 拒绝该规则。
- 模式 upsert（默认）/ align：目标多余 dist/detail 删除（DELETE /code-rule-dist、
  /code-rule-detail，body 数组，接口真实存在）；**规则头永不删**。
- by-code 接口坑（本部署实测）：`GET /code-rule/by-code?ruleCode=SHUI_CUSTOMER_DB`
  回 200 + failed=Illegal base64——服务端把含 `_` 的 ruleCode 当加密串解密。
  脚本拉详情一律用列表 ruleId + `GET /code-rule/{加密id}`。
- 多语言：ruleName 是 intl 字段，只迁当前登录语言（两端账号同语言）。

典型用法::

    python code_migrate.py --selftest                                   # 离线自检
    python code_migrate.py --from uat --to dev --codes SHUI_CUSTOMER_DB
    python code_migrate.py --from uat --to dev --codes A,B --yes        # 确认后执行
    python code_migrate.py --from uat --to dev --codes A --yes --mode align
    # align：目标多余的层级/规则段也删掉（头永不删）

退出码：0 成功（无差异或执行后残差 0）；1 失败；2 环境未登记；3 dry 有差异。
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

# ------------------------------------------------------------------ 常量

RULE_PATH = "/hpfm/v1/0/code-rule"          # 头（租户 0，本部署实证）
DIST_PATH = "/hpfm/v1/0/code-rule-dist"     # 层级分配行
DETAIL_PATH = "/hpfm/v1/0/code-rule-detail" # 规则段行

# 头：同步/对比字段（ruleCode 是键；ruleLevel 部署属性只校验不迁移）
HEAD_SYNC_FIELDS = ["ruleName", "description"]
# dist：levelCode+levelValue 是键
DIST_SYNC_FIELDS = ["enabledFlag", "description"]
# detail：orderSeq 是键；currentValue/usedFlag/resetData/resetFlag 是运行态不迁
DETAIL_SYNC_FIELDS = ["fieldType", "fieldValue", "dateMask", "resetFrequency",
                      "seqLength", "startValue", "encryptedFlag"]
INT_FIELDS = {"enabledFlag", "orderSeq", "seqLength", "startValue", "encryptedFlag"}


# ------------------------------------------------------------------ 归一化/键

def norm_cr(v):
    """对比/写共用归一化：trim、空串归 None、数值转 int。"""
    v = M.norm(v)
    if v is not None:
        try:
            return int(v)
        except (TypeError, ValueError):
            pass
    return v


def pick_cr(row, fields):
    return {f: norm_cr(row.get(f)) for f in fields}


def idx_rules(rows):
    out = {}
    for r in rows or []:
        code = M.norm(r.get("ruleCode"))
        if code:
            out.setdefault(code, r)
    return out


def dist_key(row):
    return (M.norm(row.get("levelCode")), M.norm(row.get("levelValue")))


def idx_dist(rows):
    out = {}
    for r in rows or []:
        k = dist_key(r)
        if k[0] is not None and k[1] is not None:
            out.setdefault(k, r)
    return out


def idx_detail(rows):
    out = {}
    for r in rows or []:
        k = norm_cr(r.get("orderSeq"))
        if k is not None:
            out.setdefault(k, r)
    return out


def enc_path(path, enc_id):
    return path + "/" + urllib.parse.quote(enc_id, safe="")


def jsonable(o):
    """快照序列化助手：联合键 tuple (levelCode, levelValue) 转 "levelCode|levelValue"
    字符串（JSON 不支持 tuple 键），其余原样深拷贝。"""
    if isinstance(o, dict):
        return {("%s|%s" % k) if isinstance(k, tuple) else str(k): jsonable(v)
                for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    return o


# ------------------------------------------------------------------ 拉取

def pull_rules(cfg, insecure=False):
    return M.paged(cfg, RULE_PATH, size=500, desc="编码规则列表", insecure=insecure)


def unwrap_dist_page(detail_resp):
    """头详情里 codeRuleDistDTOList 是【分页对象】（content/totalElements/size=20），
    超过 size 会截断——展开并校验完整性。"""
    d = detail_resp.get("codeRuleDistDTOList") or []
    if isinstance(d, dict):
        rows = d.get("content") or []
        total = d.get("totalElements")
        if total is not None and int(total) > len(rows):
            raise M.ApiError("层级行被分页截断（total=%s 实得 %d），需人工处理：加 "
                             "page/size 参数或页面核对" % (total, len(rows)), None)
        return rows
    return d if isinstance(d, list) else []


def fetch_rule_detail(cfg, code, enc_rule_id, insecure=False, timeout=90):
    """头详情（含 dist 分页对象）。"""
    return M.api(cfg, "GET", enc_path(RULE_PATH, enc_rule_id),
                 desc="编码规则详情 %s" % code,
                 insecure=insecure, timeout=timeout)


def fetch_details(cfg, code, enc_dist_id, insecure=False, timeout=90):
    """某层级全部规则段：GET /code-rule-detail/{加密distId}，响应是 dist 行对象
    （含 codeRuleDetailDTOList 数组）。"""
    resp = M.api(cfg, "GET", enc_path(DETAIL_PATH, enc_dist_id),
                 desc="规则段 %s" % code, insecure=insecure, timeout=timeout)
    rows = resp.get("codeRuleDetailDTOList") or [] if isinstance(resp, dict) else []
    return rows


def enrich_rules(cfg, list_rows, insecure=False, timeout=90):
    """范围内每条规则：头详情 + 各 dist 的规则段。返回 {code: {...}}。"""
    out = {}
    for row in list_rows:
        code = M.norm(row.get("ruleCode"))
        enc = M.norm(row.get("ruleId"))
        if not code or not enc:
            print("[warn] 编码规则行缺 ruleCode/ruleId，跳过：%r" % (row.get("ruleName"),),
                  file=sys.stderr)
            continue
        try:
            detail = fetch_rule_detail(cfg, code, enc, insecure=insecure, timeout=timeout)
        except M.ApiError as e:
            print("[warn] %s 详情拉取失败（层级/段差异将不可见）：%s" % (code, e),
                  file=sys.stderr)
            detail = {}
        header = dict(row)
        if isinstance(detail, dict):
            header.update(detail)
        dists = unwrap_dist_page(header) if isinstance(detail, dict) else []
        dist_map = {}
        for drow in dists:
            enc_dist = M.norm(drow.get("ruleDistId"))
            if not enc_dist:
                continue
            drow = dict(drow)
            drow["details"] = fetch_details(cfg, "%s/%s" % (code, drow.get("levelCode")),
                                            enc_dist, insecure=insecure, timeout=timeout)
            dist_map[dist_key(drow)] = drow
        out[code] = {"header": header, "dists": dist_map}
    return out


# ------------------------------------------------------------------ diff

def diff_rule(src, tgt):
    """单规则三级 diff。"""
    src_h, tgt_h = src["header"], (tgt or {}).get("header", {})
    if M.norm(src_h.get("tenantId")) not in (None, 0):
        return {"action": "refused", "reason": "源规则 tenantId=%r 非 0，v1 仅支持租户 0"
                % src_h.get("tenantId"), "head_changes": {}, "dist_plans": {}}
    tgt_level = M.norm(tgt_h.get("ruleLevel")) if tgt else None
    src_level = M.norm(src_h.get("ruleLevel"))
    if tgt and tgt_level and src_level and tgt_level != src_level:
        return {"action": "refused", "reason": "两端 ruleLevel 不一致（源 %s / 目标 %s），"
                "结构性差异人工处理" % (src_level, tgt_level),
                "head_changes": {}, "dist_plans": {}}
    sf, tf = pick_cr(src_h, HEAD_SYNC_FIELDS), pick_cr(tgt_h, HEAD_SYNC_FIELDS)
    head_changes = {f: {"src": sf[f], "tgt": tf.get(f)}
                    for f in HEAD_SYNC_FIELDS if sf[f] != tf.get(f)}
    src_dists, tgt_dists = src["dists"], (tgt or {}).get("dists", {}) or {}
    if sum(1 for k in src_dists if k in src_dists) != len(src_dists):
        pass  # dict 本身已去重——键 (levelCode,levelValue) 重复不可能，dict 建索引时已保首个
    dist_plans = {}
    for k, sd in src_dists.items():
        td = tgt_dists.get(k)
        dc = pick_cr(sd, DIST_SYNC_FIELDS)
        tc = pick_cr(td, DIST_SYNC_FIELDS) if td else {}
        d_changes = {f: {"src": dc[f], "tgt": tc.get(f)}
                    for f in DIST_SYNC_FIELDS if dc[f] != tc.get(f)}
        if td:
            sdet, tdet = sd.get("details") or [], td.get("details") or []
            s_idx = idx_detail(sdet)
            if len(s_idx) != len(sdet):
                dist_plans[k] = {"action": "refused",
                                 "reason": "源规则段 orderSeq 重复（无强唯一键，人工处理）",
                                 "changes": d_changes, "src": sd, "tgt": td, "detail_plans": {}}
                continue
            t_idx = idx_detail(tdet)
            detail_plans = {}
            for o, srow in s_idx.items():
                trow = t_idx.get(o)
                slf, tlf = pick_cr(srow, DETAIL_SYNC_FIELDS), pick_cr(trow, DETAIL_SYNC_FIELDS) if trow else {}
                r_changes = {f: {"src": slf[f], "tgt": tlf.get(f)}
                             for f in DETAIL_SYNC_FIELDS if slf[f] != tlf.get(f)}
                detail_plans[o] = {"action": "update" if (trow and r_changes) else
                                   ("same" if trow else "create"),
                                   "changes": r_changes, "src": srow, "tgt": trow}
            tgt_only_details = [t_idx[o] for o in sorted(t_idx) if o not in s_idx]
            dist_plans[k] = {"action": "update" if (d_changes or any(
                p["action"] != "same" for p in detail_plans.values())) else "same",
                             "changes": d_changes, "src": sd, "tgt": td,
                             "detail_plans": detail_plans,
                             "tgt_only_details": tgt_only_details}
        else:
            s_idx = idx_detail(sd.get("details") or [])
            if len(s_idx) != len(sd.get("details") or []):
                dist_plans[k] = {"action": "refused",
                                 "reason": "源规则段 orderSeq 重复（无强唯一键，人工处理）",
                                 "changes": d_changes, "src": sd, "tgt": td, "detail_plans": {}}
                continue
            detail_plans = {o: {"action": "create", "changes": {}, "src": srow, "tgt": None}
                            for o, srow in s_idx.items()}
            dist_plans[k] = {"action": "create", "changes": d_changes, "src": sd, "tgt": None,
                             "detail_plans": detail_plans, "tgt_only_details": []}
    tgt_only_dists = [td for k, td in tgt_dists.items() if k not in src_dists]
    action = "create" if not tgt else ("update" if (head_changes or any(
        p["action"] in ("create", "update", "refused") for p in dist_plans.values())) else "same")
    return {"action": action, "head_changes": head_changes,
            "dist_plans": dist_plans, "tgt_only_dists": tgt_only_dists}


def plan_rules(src_map, tgt_map, codes):
    plan = {}
    for code in codes:
        src = src_map.get(code)
        if src is None:
            plan[code] = {"action": "refused", "reason": "源环境不存在该 ruleCode"}
            continue
        plan[code] = diff_rule(src, tgt_map.get(code))
    return plan


def plan_work_count(plan, mode="upsert"):
    n = 0
    for p in plan.values():
        if p["action"] in ("create", "update", "refused"):
            n += 1
        if p["action"] == "refused":
            continue
        for dp in p.get("dist_plans", {}).values():
            if dp["action"] in ("create", "update"):
                n += 1
            n += sum(1 for q in dp.get("detail_plans", {}).values()
                     if q["action"] in ("create", "update"))
            if mode == "align":
                n += len(dp.get("tgt_only_details") or [])
        if mode == "align":
            n += len(p.get("tgt_only_dists") or [])
    return n


# ------------------------------------------------------------------ 请求体

def build_head_body(src, tgt_header=None):
    """头新建/更新（singleSave）。更新=目标行整行回传+同步字段覆盖；
    新建不带平台字段。ruleLevel 部署属性不写。"""
    if tgt_header:
        body = dict(tgt_header)
        body.pop("codeRuleDistDTOList", None)
    else:
        body = {"ruleCode": M.norm(src["header"].get("ruleCode")),
                "tenantId": norm_cr(src["header"].get("tenantId")) or 0}
    body.update(pick_cr(src["header"], HEAD_SYNC_FIELDS))
    body.pop("meaning", None)
    body.pop("tenantName", None)
    return body


def build_dist_body(src_dist, enc_rule_id, tgt_dist=None):
    """dist 新建带 ruleId（目标环境）+ levelCodeName=levelCode（照抄前端 create）；
    更新=目标行整行回传+同步字段覆盖。运行态 usedFlag 不写（新建不带；
    更新时回传目标原值即不变）。"""
    if tgt_dist:
        body = dict(tgt_dist)
        body.pop("details", None)
    else:
        body = {"ruleId": enc_rule_id,
                "levelCode": M.norm(src_dist.get("levelCode")),
                "levelValue": M.norm(src_dist.get("levelValue")) or "",
                "levelCodeName": M.norm(src_dist.get("levelCode")),
                "tenantId": norm_cr(src_dist.get("tenantId")) or 0}
    body.update(pick_cr(src_dist, DIST_SYNC_FIELDS))
    body.pop("usedFlag", None) if tgt_dist is None else None
    for f in ("levelCodeDescription", "levelValueDescription", "meaning"):
        body.pop(f, None)
    return body


def build_detail_body(src_row, enc_dist_id, tgt_row=None):
    """段新建带 ruleDistId（目标环境）+ 同步字段 + startValue；
    更新=目标行整行回传+同步字段覆盖。运行态 currentValue/resetData 不写
    （新建不带；更新回传目标原值）。resetFlag 重置操作标志永不写。"""
    if tgt_row:
        body = dict(tgt_row)
    else:
        body = {"ruleDistId": enc_dist_id,
                "orderSeq": norm_cr(src_row.get("orderSeq")),
                "tenantId": norm_cr(src_row.get("tenantId")) or 0}
    body.update(pick_cr(src_row, DETAIL_SYNC_FIELDS))
    for f in ("currentValue", "resetData", "resetFlag", "fieldTypeDescription",
              "resetFrequencyDescription"):
        if tgt_row is None:
            body.pop(f, None)  # 新建绝不带运行态；更新时整行回传保留目标原值
    return body


# ------------------------------------------------------------------ 报告

def write_report(path, args, plan, executed=False, residual=None):
    def v(x):
        return "—" if x is None else repr(x)
    lines = ["# 编码规则迁移报告（code_migrate）", ""]
    lines.append("- 运行时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 方向：`%s` → `%s`；范围：%s" % (
        args.frm, args.to, args.codes and "--codes %s" % args.codes or
        ("--prefix %s" % args.prefix if args.prefix else "（全部）")))
    lines.append("- 阶段：%s" % ("执行后回读" if executed else "dry-run（未写）"))
    lines.append("- 模式：%s" % (args.mode == "align" and
                                 "align（目标多余层级/规则段会删；规则头永不删）" or
                                 "upsert（只增改，目标多余行只报告）"))
    if residual is not None:
        lines.append("- 回读残差：%d（应为 0）" % residual)
    lines.append("")
    lines.append("> 运行态字段（currentValue/usedFlag/resetData/resetFlag）永不迁移：")
    lines.append("> 序列计数是目标环境自己的业务数据，用源值覆盖会造成编码重复。")
    lines.append("> 新建序列段由服务端按 startValue 自行初始化。")
    lines.append("")
    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    lines.append("| 动作 | 数量 |")
    lines.append("|---|---|")
    for k, label in (("create", "新建"), ("update", "更新"), ("same", "一致"),
                     ("refused", "拒绝（需人工）")):
        lines.append("| %s | %d |" % (label, counts[k]))
    lines.append("")
    for code, p in plan.items():
        if p["action"] == "same" and not p.get("tgt_only_dists"):
            continue
        if p["action"] == "refused":
            lines.append("- **%s** 拒绝：%s" % (code, p["reason"]))
            continue
        lines.append("- **%s**（%s）" % (code, "新建" if p["action"] == "create" else "更新"))
        for f, d in p.get("head_changes", {}).items():
            lines.append("  - 头 %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
        for k, dp in p.get("dist_plans", {}).items():
            if dp["action"] == "refused":
                lines.append("  - 层级 %s/%s 拒绝：%s" % (k[0], k[1], dp["reason"]))
                continue
            if dp["action"] != "same" or dp.get("tgt_only_details"):
                lines.append("  - 层级 %s/%s（%s）" % (
                    k[0], k[1], "新建" if dp["action"] == "create" else "更新"))
            for f, d in dp.get("changes", {}).items():
                lines.append("    - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
            for o, q in sorted(dp.get("detail_plans", {}).items()):
                if q["action"] == "same":
                    continue
                srow = q["src"]
                lines.append("    - 段 #%s（%s）%s%s%s%s" % (
                    o, "新建" if q["action"] == "create" else "更新",
                    "类型=%s" % srow.get("fieldType") if srow.get("fieldType") else "",
                    " 值=%s" % srow.get("fieldValue") if srow.get("fieldValue") else "",
                    " 日期掩码=%s" % srow.get("dateMask") if srow.get("dateMask") else "",
                    " 位数=%s" % srow.get("seqLength") if srow.get("seqLength") is not None else ""))
                for f, d in q.get("changes", {}).items():
                    lines.append("      - %s：%s → %s" % (f, v(d["tgt"]), v(d["src"])))
            for trow in dp.get("tgt_only_details", []):
                lines.append("    - 目标独有段 #%s %s" % (
                    trow.get("orderSeq"),
                    "（**align 将删除**）" if args.mode == "align" else "（不删，人工决定）"))
        for trow in p.get("tgt_only_dists", []):
            lines.append("  - 目标独有层级 %s/%s %s" % (
                trow.get("levelCode"), trow.get("levelValue"),
                "（**align 将删除**）" if args.mode == "align" else "（不删，人工决定）"))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ------------------------------------------------------------------ 主流程

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="编码规则（hpfm 平台）跨环境迁移："
                                        "按 ruleCode 对齐，三级（头/层级/规则段），先 dry 后 --yes")
    ap.add_argument("--from", dest="frm", help="源环境名（需先登记）")
    ap.add_argument("--to", dest="to", help="目标环境名（需先登记）")
    ap.add_argument("--codes", help="要迁的 ruleCode，逗号分隔（如 SHUI_CUSTOMER_DB）")
    ap.add_argument("--prefix", help="按 ruleCode 前缀圈范围（如 SHUI.）")
    ap.add_argument("--mode", choices=("upsert", "align"), default="upsert",
                    help="upsert=只增改（默认，目标多余层级/段只报告）；align=对齐，"
                         "目标多余的层级/规则段也删掉（规则头永不删）")
    ap.add_argument("--yes", action="store_true", help="确认执行写操作（缺省 dry，不写）")
    ap.add_argument("--config", help="本地登录配置路径（默认 .hfins/envs.local.json）")
    ap.add_argument("--insecure", action="store_true", help="跳过 TLS 校验（内网自签证书才用）")
    ap.add_argument("--timeout", type=int, default=90, help="单请求超时秒数，默认 90")
    ap.add_argument("--sleep", type=float, default=0.05, help="写操作间隔秒数，默认 0.05")
    ap.add_argument("--snap-dir", dest="snap_dir",
                    help="快照目录（默认 .tmp/code-rule-migration/<时间戳>）")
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
    wanted = [M.norm(c) for c in (args.codes or "").split(",") if M.norm(c)]
    codes = [c for c in all_codes
             if c in wanted or (args.prefix and c.startswith(args.prefix))]
    return codes, wanted


def pull_side(cfg, args, side):
    rows = pull_rules(cfg, insecure=args.insecure)
    idx = idx_rules(rows)
    codes, _ = select_codes(idx.keys(), args)
    print("范围      %d 个（%s列表 %d 个）" % (len(codes), side, len(rows)))
    enriched = enrich_rules(cfg, [idx[c] for c in codes if c in idx],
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
        print("必须用 --codes <ruleCode,...> 或 --prefix <前缀> 圈范围；编码规则不提供 --all。",
              file=sys.stderr)
        return 1

    cfg_src = ready_env(args.frm, args)
    cfg_tgt = ready_env(args.to, args)
    if cfg_src is None or cfg_tgt is None:
        return 2

    snap_dir = args.snap_dir or os.path.join(
        ".tmp", "code-rule-migration",
        datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(snap_dir, exist_ok=True)

    print("拉取源环境 %s 编码规则列表 …" % args.frm)
    src_rows, src_map = pull_side(cfg_src, args, "源")
    print("拉取目标环境 %s 编码规则列表 …" % args.to)
    tgt_rows, tgt_map = pull_side(cfg_tgt, args, "目标")
    with open(os.path.join(snap_dir, "source.json"), "w", encoding="utf-8") as f:
        json.dump(jsonable({"list": src_rows, "enriched": src_map}), f,
                  ensure_ascii=False, indent=1, default=str)
    with open(os.path.join(snap_dir, "target_before.json"), "w", encoding="utf-8") as f:
        json.dump(jsonable({"list": tgt_rows, "enriched": tgt_map}), f,
                  ensure_ascii=False, indent=1, default=str)

    codes, wanted = select_codes(idx_rules(src_rows).keys(), args)
    plan = plan_rules(src_map, tgt_map, codes)
    for c in wanted:
        if c not in src_map:
            plan.setdefault(c, {"action": "refused", "reason": "源环境不存在该 ruleCode"})
    with open(os.path.join(snap_dir, "plan.json"), "w", encoding="utf-8") as f:
        json.dump(jsonable(plan), f, ensure_ascii=False, indent=1, default=str)
    report_path = os.path.join(snap_dir, "report.md")
    write_report(report_path, args, plan)

    counts = {k: sum(1 for p in plan.values() if p["action"] == k)
              for k in ("create", "update", "same", "refused")}
    print("")
    print("计划（%s，mode=%s）" % ("dry" if not args.yes else "执行", args.mode))
    print("  新建 %d | 更新 %d | 一致 %d | 拒绝 %d" % (
        counts["create"], counts["update"], counts["same"], counts["refused"]))
    print("  报告     %s" % report_path)

    if plan_work_count(plan, args.mode) == 0:
        print("")
        print("无差异，目标环境已与源一致（范围内）。")
        return 0
    if not args.yes:
        print("")
        print("dry 结束（未写任何数据）。确认计划后执行：")
        print("  python code_migrate.py --from %s --to %s %s --yes%s"
              % (args.frm, args.to,
                 "--codes %s" % args.codes if args.codes else "--prefix %s" % args.prefix,
                 " --mode align" if args.mode == "align" else ""))
        return 3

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
        # 执行前刷新目标环境该规则（拿最新平台字段；新建则从列表找 ruleId）
        rows_f = idx_rules(pull_rules(cfg_tgt, insecure=args.insecure))
        row_f = rows_f.get(code)
        enc_rule = M.norm(row_f.get("ruleId")) if row_f else None
        if p["action"] == "create":
            resp = w("新建规则头 %s" % code, "POST", RULE_PATH,
                     build_head_body(src))
            # 回读拿目标 ruleId（POST 响应可能直接带回，双保险）
            enc_rule = M.norm(resp.get("ruleId")) if isinstance(resp, dict) else None
            rows2 = idx_rules(pull_rules(cfg_tgt, insecure=args.insecure))
            row2 = rows2.get(code)
            if row2:
                enc_rule = M.norm(row2.get("ruleId")) or enc_rule
            if not enc_rule:
                errors.append("%s：新建后回读不到 ruleId，层级/段未写" % code)
                continue
        else:
            if not enc_rule:
                errors.append("%s：目标环境找不到该规则（执行期间被删？），跳过" % code)
                continue
            detail_f = fetch_rule_detail(cfg_tgt, code, enc_rule,
                                        insecure=args.insecure, timeout=args.timeout)
            header_f = dict(row_f)
            if isinstance(detail_f, dict):
                header_f.update(detail_f)
            w("更新规则头 %s" % code, "POST", RULE_PATH,
              build_head_body(src, header_f))
        # 写层级与段
        dists_fresh = {}
        if p["action"] == "update":
            detail_f2 = fetch_rule_detail(cfg_tgt, code, enc_rule,
                                          insecure=args.insecure, timeout=args.timeout)
            if isinstance(detail_f2, dict):
                for drow in unwrap_dist_page(detail_f2):
                    dists_fresh[dist_key(drow)] = drow
        for k, dp in p.get("dist_plans", {}).items():
            if dp["action"] not in ("create", "update"):
                continue
            sd, td_fresh = dp["src"], dists_fresh.get(k)
            if dp["action"] == "create":
                resp = w("新建层级 %s/%s" % (k[0], k[1]), "POST", DIST_PATH,
                         build_dist_body(sd, enc_rule))
                enc_dist = M.norm(resp.get("ruleDistId")) if isinstance(resp, dict) else None
                existed_dist = None
                if not enc_dist:
                    # 本部署实测：新建头时服务端会自动建一个默认层级（GLOBAL/GLOBAL，
                    # enabledFlag=0）——新建层级报 data_exists 时回读拿已有行，
                    # 并当场补一次对齐（enabledFlag 等同步字段），单次执行即收敛。
                    detail_f3 = fetch_rule_detail(cfg_tgt, code, enc_rule,
                                                  insecure=args.insecure, timeout=args.timeout)
                    if isinstance(detail_f3, dict):
                        for drow in unwrap_dist_page(detail_f3):
                            if dist_key(drow) == k:
                                existed_dist = drow
                                enc_dist = M.norm(drow.get("ruleDistId"))
                if not enc_dist:
                    errors.append("%s：层级 %s/%s 新建后回读不到 ruleDistId，段未写"
                                  % (code, k[0], k[1]))
                    continue
                if existed_dist:
                    w("补齐自动建层级 %s/%s" % (k[0], k[1]), "POST", DIST_PATH,
                      build_dist_body(sd, enc_rule, existed_dist))
            else:
                enc_dist = M.norm(td_fresh.get("ruleDistId")) if td_fresh else None
                if not enc_dist:
                    errors.append("%s：目标层级 %s/%s 找不到，跳过" % (code, k[0], k[1]))
                    continue
                d_resp = fetch_details(cfg_tgt, "%s/%s" % (code, k[0]), enc_dist,
                                      insecure=args.insecure, timeout=args.timeout)
                td_fresh = dict(td_fresh or {})
                td_fresh["details"] = d_resp
                w("更新层级 %s/%s" % (k[0], k[1]), "POST", DIST_PATH,
                  build_dist_body(sd, enc_rule, td_fresh))
            # 段：新建/更新（键 orderSeq）
            t_det_idx = idx_detail(td_fresh.get("details") or []) if td_fresh else {}
            for o, q in sorted(dp.get("detail_plans", {}).items()):
                if q["action"] == "same":
                    continue
                trow = t_det_idx.get(o)
                w("段 %s %s/#%s（%s）" % (code, k[0], o, "更新" if trow else "新建"),
                  "POST", DETAIL_PATH,
                  build_detail_body(q["src"], enc_dist, trow))
                time.sleep(args.sleep)

    # ---- align：删目标多余段/层级（规则头永不删）----
    if args.mode == "align":
        print("")
        print("对齐阶段（--mode align）：删除目标多余段/层级 …")
        for code, p in plan.items():
            if p["action"] == "refused":
                continue
            rows_f = idx_rules(pull_rules(cfg_tgt, insecure=args.insecure))
            row_f = rows_f.get(code)
            if not row_f:
                continue
            enc_rule = M.norm(row_f.get("ruleId"))
            detail_f = fetch_rule_detail(cfg_tgt, code, enc_rule,
                                        insecure=args.insecure, timeout=args.timeout)
            if not isinstance(detail_f, dict):
                continue
            src_dists = src_map[code]["dists"]
            for drow in unwrap_dist_page(detail_f):
                key = dist_key(drow)
                enc_dist = M.norm(drow.get("ruleDistId"))
                if not enc_dist:
                    continue
                if key not in src_dists:
                    w("删除目标独有层级 %s %s/%s" % (code, key[0], key[1]),
                      "DELETE", DIST_PATH, [drow])
                    continue
                t_details = idx_detail(fetch_details(cfg_tgt, code, enc_dist,
                                                     insecure=args.insecure,
                                                     timeout=args.timeout))
                src_orders = set(idx_detail(src_dists[key].get("details") or []))
                doomed = [t for o, t in t_details.items() if o not in src_orders]
                if doomed:
                    w("删除目标独有段 %s %s/%s（%d 条）" % (code, key[0], key[1], len(doomed)),
                      "DELETE", DETAIL_PATH, doomed)
                time.sleep(args.sleep)
    if errors:
        print("")
        print("执行完成，但有 %d 个失败/跳过项：" % len(errors))
        for e in errors[:10]:
            print("  - %s" % e[:200])

    # ---- 回读验证 ----
    print("")
    print("回读目标环境验证 …")
    _, tgt_map_after = pull_side(cfg_tgt, args, "目标")
    plan_after = plan_rules(src_map, tgt_map_after, codes)
    with open(os.path.join(snap_dir, "target_after.json"), "w", encoding="utf-8") as f:
        json.dump(jsonable({"enriched": tgt_map_after}), f, ensure_ascii=False, indent=1, default=str)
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
    print("完成：范围内编码规则已对齐（%s），残差 0。快照留档于 %s" % (args.mode, snap_dir))
    print("（运行态字段 currentValue/usedFlag 未迁移，属目标环境业务数据。）")
    return 0


# ------------------------------------------------------------------ 离线自检

def selftest():
    src_h = {"ruleId": "=RH1===", "ruleCode": "SHUI_CUSTOMER_DB",
             "ruleName": "代付关系编码", "ruleLevel": "T", "tenantId": 0,
             "description": None, "objectVersionNumber": 1, "_token": "T1",
             "meaning": "租户级", "tenantName": "HZERO平台"}
    src_d1 = {"ruleDistId": "=RD1===", "ruleId": "=RH1===", "levelCode": "GLOBAL",
              "levelValue": "GLOBAL", "enabledFlag": 1, "usedFlag": 1,
              "description": None, "objectVersionNumber": 3, "_token": "D1",
              "levelCodeDescription": "默认", "levelValueDescription": "GLOBAL"}
    s_seg1 = {"ruleDetailId": "=X1===", "ruleDistId": "=RD1===", "orderSeq": 1,
              "fieldType": "CONSTANT", "fieldValue": "BILL", "encryptedFlag": 0}
    s_seg2 = {"ruleDetailId": "=X2===", "ruleDistId": "=RD1===", "orderSeq": 2,
              "fieldType": "DATE", "dateMask": "yyyyMM", "encryptedFlag": 0}
    s_seg3 = {"ruleDetailId": "=X3===", "ruleDistId": "=RD1===", "orderSeq": 3,
              "fieldType": "SEQUENCE", "seqLength": 6, "startValue": 1,
              "currentValue": 1, "resetFrequency": "MONTH", "encryptedFlag": 0,
              "resetData": "2026-11-01", "resetFlag": 0}
    src_d1 = dict(src_d1, details=[s_seg1, s_seg2, s_seg3])
    src = {"header": src_h, "dists": {("GLOBAL", "GLOBAL"): src_d1}}

    # 归一化与键
    assert norm_cr("1") == 1 and norm_cr(None) is None and norm_cr(" ") is None
    assert dist_key(src_d1) == ("GLOBAL", "GLOBAL")
    assert set(idx_detail(src_d1["details"])) == {1, 2, 3}

    # 分页对象展开（>20 截断检测）
    assert unwrap_dist_page({"codeRuleDistDTOList": {"content": [src_d1],
                                                     "totalElements": 1}}) == [src_d1]
    assert unwrap_dist_page({"codeRuleDistDTOList": [src_d1]}) == [src_d1]
    try:
        unwrap_dist_page({"codeRuleDistDTOList": {"content": [src_d1], "totalElements": 3}})
        assert False, "截断未检测"
    except M.ApiError:
        pass

    # 计划：目标没有 → create；段全 create；工作计数
    p = diff_rule(src, None)
    assert p["action"] == "create"
    assert set(p["dist_plans"]) == {("GLOBAL", "GLOBAL")}
    dp = p["dist_plans"][("GLOBAL", "GLOBAL")]
    assert dp["action"] == "create"
    assert {o: q["action"] for o, q in dp["detail_plans"].items()} == {1: "create", 2: "create", 3: "create"}
    assert plan_work_count({"A": p}, "upsert") == 1 + 1 + 3

    # 计划：完全一致 → same（运行态 currentValue/resetData/resetFlag 不参与对比）
    tgt_h = dict(src_h, ruleId="=RH2===", _token="T2")
    tgt_d1 = dict(src_d1, ruleDistId="=RD2===", ruleId="=RH2===", _token="D2",
                  details=[dict(s_seg1, ruleDetailId="=Y1===", ruleDistId="=RD2==="),
                           dict(s_seg2, ruleDetailId="=Y2===", ruleDistId="=RD2==="),
                           dict(s_seg3, ruleDetailId="=Y3===", ruleDistId="=RD2===",
                                currentValue=500, resetData="2025-01-01")])
    tgt = {"header": tgt_h, "dists": {("GLOBAL", "GLOBAL"): tgt_d1}}
    p = diff_rule(src, tgt)
    assert p["action"] == "same", p
    assert plan_work_count({"A": p}) == 0

    # 计划：头+层级+段定义漂移 → update，变更字段精确
    tgt_d2 = dict(tgt_d1, enabledFlag=0,
                  details=[dict(s_seg1, ruleDetailId="=Y1===", ruleDistId="=RD2==="),
                           dict(s_seg2, ruleDetailId="=Y2===", ruleDistId="=RD2===",
                                dateMask="yyyyMMdd"),
                           dict(s_seg3, ruleDetailId="=Y3===", ruleDistId="=RD2===",
                                seqLength=8, currentValue=500)])
    tgt2 = {"header": dict(tgt_h, ruleName="改过的名称"),
            "dists": {("GLOBAL", "GLOBAL"): tgt_d2}}
    p = diff_rule(src, tgt2)
    assert p["action"] == "update"
    assert set(p["head_changes"]) == {"ruleName"}
    dp = p["dist_plans"][("GLOBAL", "GLOBAL")]
    assert set(dp["changes"]) == {"enabledFlag"}
    assert dp["detail_plans"][2]["action"] == "update"
    assert set(dp["detail_plans"][2]["changes"]) == {"dateMask"}
    assert dp["detail_plans"][3]["action"] == "update"
    assert set(dp["detail_plans"][3]["changes"]) == {"seqLength"}
    assert dp["detail_plans"][1]["action"] == "same"
    # currentValue 不同不算差异（500 vs 1）
    assert "currentValue" not in dp["detail_plans"][3]["changes"]

    # 计划：目标独有层级/段 → align 工作计数
    tgt_d3 = dict(tgt_d1, details=[dict(s_seg1, ruleDetailId="=Y1===", ruleDistId="=RD2==="),
                                   dict(s_seg2, ruleDetailId="=Y2===", ruleDistId="=RD2==="),
                                   dict(s_seg3, ruleDetailId="=Y3===", ruleDistId="=RD2==="),
                                   dict(s_seg1, ruleDetailId="=Y4===", ruleDistId="=RD2===",
                                        orderSeq=9, fieldValue="EXTRA")])
    extra_dist = dict(tgt_d1, ruleDistId="=RD9===", levelCode="COM", levelValue="C1",
                      details=[dict(s_seg1, ruleDetailId="=Z1===", ruleDistId="=RD9===")])
    tgt3 = {"header": tgt_h, "dists": {("GLOBAL", "GLOBAL"): tgt_d3, ("COM", "C1"): extra_dist}}
    p = diff_rule(src, tgt3)
    assert p["action"] == "same"
    assert [k for k in p["tgt_only_dists"]] == [extra_dist]
    assert [t.get("orderSeq") for t in
            p["dist_plans"][("GLOBAL", "GLOBAL")]["tgt_only_details"]] == [9]
    assert plan_work_count({"A": p}, "upsert") == 0
    assert plan_work_count({"A": p}, "align") == 2  # 1 段 + 1 层级

    # 拒绝：ruleLevel 不一致 / 非 0 租户 / 段 orderSeq 重复
    assert diff_rule(src, {"header": dict(tgt_h, ruleLevel="S"),
                          "dists": {}})["action"] == "refused"
    assert diff_rule({"header": dict(src_h, tenantId=9), "dists": {}},
                     None)["action"] == "refused"
    dup = {"header": src_h, "dists": {("GLOBAL", "GLOBAL"): dict(
        src_d1, details=[s_seg1, dict(s_seg2, orderSeq=1)])}}
    assert diff_rule(dup, None)["dist_plans"][("GLOBAL", "GLOBAL")]["action"] == "refused"

    # 请求体：头新建不带平台字段、不带 ruleLevel
    body = build_head_body(src)
    assert body["ruleCode"] == "SHUI_CUSTOMER_DB" and body["ruleName"] == "代付关系编码"
    assert body["tenantId"] == 0
    assert "ruleId" not in body and "_token" not in body and "ruleLevel" not in body
    assert "meaning" not in body and "tenantName" not in body

    # 请求体：头更新保留目标平台字段+覆盖同步字段；ruleLevel 是部署属性，
    # 更新时随目标行整行回传原值（不变），新建时不传（服务端按部署定）
    tgt_row = dict(tgt_h, ruleName="旧名", objectVersionNumber=7, _token="T7",
                   codeRuleDistDTOList={"content": []})
    body = build_head_body({"header": dict(src_h, ruleName="新名")}, tgt_row)
    assert body["ruleId"] == "=RH2===" and body["objectVersionNumber"] == 7
    assert body["_token"] == "T7" and body["ruleName"] == "新名"
    assert body["ruleLevel"] == "T"  # 目标原值原样回传
    assert "codeRuleDistDTOList" not in body

    # 请求体：dist 新建带目标 ruleId/levelCodeName，不带 usedFlag/平台字段
    body = build_dist_body(src_d1, "=RH2NEW===")
    assert body["ruleId"] == "=RH2NEW===" and body["levelCodeName"] == "GLOBAL"
    assert body["levelValue"] == "GLOBAL" and body["enabledFlag"] == 1
    assert "ruleDistId" not in body and "usedFlag" not in body and "_token" not in body
    assert "levelCodeDescription" not in body

    # 请求体：dist 更新保留目标平台字段+覆盖 enabledFlag
    tgt_drow = dict(src_d1, ruleDistId="=RD2===", objectVersionNumber=5, _token="D5",
                    enabledFlag=0, usedFlag=1, details=[])
    body = build_dist_body(dict(src_d1, enabledFlag=1), "=RH2===", tgt_drow)
    assert body["ruleDistId"] == "=RD2===" and body["objectVersionNumber"] == 5
    assert body["enabledFlag"] == 1 and body["usedFlag"] == 1
    assert "details" not in body
    # 本部署实测（2026-12-10 DEV）：新建头后服务端自动建默认 GLOBAL 层级且
    # enabledFlag=0——脚本 data_exists 回读后用该场景的 body 补对齐：
    # 保留自动建行的平台字段 + enabledFlag 覆盖成源值 1
    auto_dist = dict(src_d1, ruleDistId="=RDAUTO===", objectVersionNumber=1,
                     _token="DA", enabledFlag=0, usedFlag=0, details=[])
    body = build_dist_body(src_d1, "=RH2===", auto_dist)
    assert body["ruleDistId"] == "=RDAUTO===" and body["enabledFlag"] == 1
    assert body["objectVersionNumber"] == 1 and body["_token"] == "DA"

    # 请求体：段新建不带运行态（currentValue/resetData/resetFlag）
    body = build_detail_body(s_seg3, "=RD2NEW===")
    assert body["ruleDistId"] == "=RD2NEW===" and body["orderSeq"] == 3
    assert body["fieldType"] == "SEQUENCE" and body["seqLength"] == 6
    assert body["startValue"] == 1 and body["resetFrequency"] == "MONTH"
    assert "currentValue" not in body and "resetData" not in body and "resetFlag" not in body
    assert "ruleDetailId" not in body and "_token" not in body

    # 请求体：段更新保留目标运行态值+覆盖定义字段
    tgt_seg = dict(s_seg3, ruleDetailId="=Y3===", objectVersionNumber=4, _token="S4",
                   seqLength=8, currentValue=500, resetData="2025-01-01")
    body = build_detail_body(dict(s_seg3, seqLength=6), "=RD2===", tgt_seg)
    assert body["ruleDetailId"] == "=Y3===" and body["objectVersionNumber"] == 4
    assert body["seqLength"] == 6 and body["currentValue"] == 500
    assert body["resetData"] == "2025-01-01"

    # 范围选择
    idx = idx_rules([src_h, {"ruleCode": "SHUI.OTHER"}, {"ruleCode": " HFINS.X "}])
    a = parse_args(["--from", "u", "--to", "d", "--prefix", "SHUI."])
    codes, _ = select_codes(idx.keys(), a)
    assert set(codes) == {"SHUI.OTHER"}  # SHUI_CUSTOMER_DB 是下划线，不匹配前缀 SHUI.
    a2 = parse_args(["--from", "u", "--to", "d", "--codes", "SHUI_CUSTOMER_DB"])
    codes2, wanted2 = select_codes(idx.keys(), a2)
    assert codes2 == ["SHUI_CUSTOMER_DB"] and wanted2 == ["SHUI_CUSTOMER_DB"]

    print("自检通过：归一化/三级计划/运行态隔离/align 语义/请求体/自动建层级补齐/残差 共 22 组断言全过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
