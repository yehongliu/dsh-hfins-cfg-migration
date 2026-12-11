# 值集迁移实操剧本（五步）

命令里 `<suite>` = 技能目录，`<uat>`/`<prod>` = 已登记环境名，`$py` = 本机 Python。
每步末的门禁不过，不许进下一步。

---

## 第 1 步 · 环境就绪

**目的**：两环境都能连、token 都有效。

**最省事：什么都不用做，直接进第 2 步。** 首次运行 `lov_migrate.py` 遇到未登记的环境，会当场逐项提示输入（API Base、前台地址、账号、密码），登录成功才自动登记，之后不再问。

要提前登记、换密码、交接时才用：

```powershell
& $py <suite>/scripts/lov_migrate.py --list-envs           # 看登记状态
& $py <suite>/scripts/hfins_token.py --env <uat>            # 交互登记；也可 --base/--host/--user/--pass 带参非交互登记
& $py <suite>/scripts/hfins_token.py --env <uat> --check    # 验 token 是否有效
& $py <suite>/scripts/hfins_token.py --forget <uat>         # 删除登记（换密码/交接）
```

> Agent/管道等非交互场景读不到输入：`lov_migrate.py` 退码 2 并打印登记指引——先问人拿 4 项，
> 用 `hfins_token.py --env <name> --base … --host … --user … --pass …` 带参登记一次即可。

| 项 | 判据 |
|---|---|
| 两环境 token | 自检 200（本技能 verify 走 `/hpfm/v1/0/lov-headers`） |
| 写权限 | 目标环境账号有「值集管理」维护权限（dry 之后再验，见第 4 步） |
| 登录语言 | 两端账号语言一致（多语言字段只迁当前语言，默认 zh_CN） |
| organizationId | 双方部署形态一致（租户级 `--org 0` / 站点级 `--site`） |

**门禁**：自检双双 200。**常见返工**：拿页面端口拼接口（404）；网关前缀漏了（404 `permission.mismatch`）；token 过期（`--force` 重登）。

---

## 第 2 步 · 圈范围 + dry-run

**目的**：先看清单，绝不直接写。

```powershell
# 按前缀（最常用：项目自定义编码一般有统一前缀）
& $py <suite>/scripts/lov_migrate.py --from <uat> --to <prod> --prefix RA.

# 按编码清单
& $py <suite>/scripts/lov_migrate.py --from <uat> --to <prod> --codes RA.PAY_TYPE,RA.SOURCE

# 全量（慎用；可剔除平台标准前缀）
& $py <suite>/scripts/lov_migrate.py --from <uat> --to <prod> --all --exclude-prefix HPFM.,HMDM.,SYS.
```

看什么（`.tmp/lov-migration/<时间戳>/report.md`）：

| 看点 | 怎么算过 |
|---|---|
| 范围编码 | 每个 `### <LOV_CODE>` 都该在预期内；混进奇怪编码 → 收窄范围重跑 |
| 头差异字段 | `lovTypeCode` 变化要警惕（IDP↔SQL 是结构性变化）；`customSql` 差异要人工比对 |
| 明细增/改/删 | 删除只在 align 模式出现；upsert 报告里删除恒为 0 |
| 目标独有（tgt_only） | 目标有、源没有的编码**只列出不动**；逐个决定保留还是人工清理 |
| 父子关系 | 有 `parentLovCode` 的值集，父必须也在范围内（否则目标端引用悬空） |

**门禁**：清单与预期一致；退出码 0（无差异，收工）或 3（有差异，进第 3 步）。

---

## 第 3 步 · 定模式

| 模式 | 行为 | 什么时候用 |
|---|---|---|
| `dry`（默认） | 只出清单 | 永远从这里开始 |
| `upsert` | 新建缺失、更新差异；**目标多余明细保留** | 常规发布（保守） |
| `align` | 同 upsert，另**删除目标多余明细** | 两环境要严格一致（先确认多余值确实不要了） |

**铁则**：两种模式都**不会删值集头和视图头**——目标多余的整集只能人工处理。

**门禁**：align 模式的删除行逐条人工过目；说不清某个值为什么删 → 回 upsert。

---

## 第 4 步 · 执行

```powershell
& $py <suite>/scripts/lov_migrate.py --from <uat> --to <prod> --prefix RA. --mode upsert --yes
# 或 align
& $py <suite>/scripts/lov_migrate.py --from <uat> --to <prod> --prefix RA. --mode align --yes
```

脚本内部顺序（不用管，知道即可）：

1. 值集头按 `parentLovCode` 拓扑序写入（父先子后）；新建冲突自动转更新。
2. 明细逐行写：新增 POST / 更新 PUT（带目标端 `objectVersionNumber`）/ 删除 DELETE（批量，整行回传）。
3. 视图（`--with-views` 时）：头先（`lovId` 按编码映射成目标端的），行后。
4. 每次写检查 body `failed`；全部写完自动进入第 5 步。

**门禁**：执行日志 0 失败（`.tmp/<ts>/execute.log` 里 `ok: true` 全绿）。有失败项不慌——工具幂等，修复（权限/冲突）后**重跑同一条命令**即可，已写成的部分下次 diff 为 0。

**常见返工**：目标账号无维护权限（401/403 `permission.mismatch`）→ 找管理员开权限；乐观锁冲突（执行期间有人在页面改数据）→ 重跑 dry 再执行。

---

## 第 5 步 · 回读验证

脚本自动执行，无需手工触发：

- 重新拉目标环境范围内全部值集 → 与源再 diff → **残差必须为 0**（否则退出码 1 并产出 `residual_report.md`）。
- 人工抽查（可选但推荐）：

```powershell
# 页面运行期接口抽查：目标环境返回与源一致
& $py <suite>/scripts/hfins_call.py --env <prod> GET "/hpfm/v1/0/lovs/data?lovCode=RA.PAY_TYPE"
& $py <suite>/scripts/hfins_call.py --env <uat>  GET "/hpfm/v1/0/lovs/data?lovCode=RA.PAY_TYPE"
# 再到 PROD 前台打开「值集管理」页面肉眼核对 1-2 个
```

**门禁**：残差 0 + 抽查一致。

---

## 收尾清单

1. 残差 0（脚本退出码 0）
2. execute.log 无 `ok: false`
3. 快照目录六件套齐：source.json / target_before.json / plan.json / report.md / execute.log / target_after.json
4. 目标独有编码的去留已有人拍板（或明确记录"待定"）
5. 交付时附：差异报告路径、执行结果摘要、快照目录路径

## 回滚

- **值集头误建**：用 target_before.json 里的行对象调 `DELETE {p}/lov-headers/delete`（body 带误建头的 `lovId`+`objectVersionNumber`；`objectVersionNumber` 以回读现值为准）。
- **明细误改/误删**：target_before.json 保存了写前全量行；误删的按行 POST 回去，误改的 PUT 回旧值（带现版本号）。
- **视图**：同理，before 快照 + `references/api.md` 第 3 节的接口足够逆向。
- 回滚后**必须重跑一次 dry-run** 确认回到预期状态。

## 交付物模板

```
一、范围：uat → prod，编码前缀/清单（N 个值集、M 个视图），模式 upsert/align
二、结果：头 新建X 更新Y；明细 新增A 更新B 删除C；残差 0
三、验证：回读 diff 0；lovs/data 抽查 N 个一致
四、目标独有：列出编码 + 去留结论（保留/待定）
五、快照：.tmp/lov-migration/<ts>/（含执行日志）
六、欠账：未验项 + 原因
```
