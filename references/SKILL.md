---
name: hfins-config-migration
description: HFINS 平台配置对象跨环境迁移：从源环境（如 UAT）把配置数据直迁目标环境（如 PROD/DEV），一律默认 dry-run 出差异清单、--yes 才写目标环境、执行后回读验证残差为 0、全程快照留档可回滚。覆盖对象：值集（LOV，hpfm 平台接口，值集头+独立值集明细+可选值集视图，按 lovCode/value 业务编码对齐）；另支持从本地规格文件（spec JSON：值|含义|描述|排序）在目标环境直接新建/更新独立值集（lov_create.py，无源环境可拉时用）；调度任务（hzero-scheduler，job_migrate.py）：按 jobCode 对齐、执行器按 executorCode 跨环境解析、永不删任务、--pause-after 迁完先停用；系统参数（hfins-base /hfbs，param_migrate.py）：按 parameterCode 对齐 upsert，参数值只报告差异、从不自动迁移，--set-value 可显式设置人拍板的参数值（CODE[@LEVEL[:levelValue]]=VALUE）；导入模板（hzero-import himp，imp_migrate.py）：模板头+Sheet页+列三级按 templateCode/sheetIndex/columnIndex 对齐，页随头级联、列独立写，永不删；事件规则（hpfm 平台事件，evt_migrate.py）：事件头+规则行两级按 eventCode/orderSeq 对齐，规则行三种调用类型（M 方法/A API/W WebHook），align 可删目标多余规则行、事件头永不删；编码规则（hpfm 平台【编码规则】，code_migrate.py）：规则头+层级+规则段三级按 ruleCode/(levelCode,levelValue)/orderSeq 对齐，运行态字段（序列当前值等）永不迁移，align 可删目标多余层级/段、规则头永不删；公网 WAF/CAS 统一登录环境（机器登录被静默丢包、HZERO 登录页 500）用 cdp_login.py 真浏览器取 token 写缓存。触发词：值集迁移、值集对齐、值集差异报告、新建值集、落值集、按规格建值集、调度任务迁移、任务迁移、定时任务迁移、迁完先停用、任务停用、参数迁移、系统参数迁移、参数定义迁移、参数设值、设值、改参数值、导入模板、导入模板迁移、导入模板对齐、模板迁移、模板对齐、数据导入模板、事件规则、事件规则迁移、事件迁移、平台事件、事件配置、编码规则、编码规则迁移、编码规则对齐、规则迁移、单据编码、流水号规则、配置迁移、token 取不到、CAS 登录、统一登录、取 token。复用 hfins 登录体系（与 hsae-suite 共用环境登记），技能内不含任何地址与账号密码。
---

# HFINS 平台配置对象跨环境迁移（值集/调度任务/系统参数/导入模板/事件规则/编码规则）

一条命令把源环境（如 UAT）的配置对象迁到目标环境（如 PROD）：
**拉取源/目标 → 按业务编码对比 → dry-run 出差异清单 → 确认后执行 → 回读验证 → 快照留档**。

没有源环境、只有一份值集定义（表格/规格 JSON）时，用 `scripts/lov_create.py` 直接落地到目标环境：**规格校验 → 查重 → dry 出计划 → `--yes` 执行 → 回读验证**。

调度任务（hzero-scheduler）用 `scripts/job_migrate.py`：**按 jobCode 对齐，执行器跨环境按 executorCode 解析，带 cron 的任务迁前强提醒（迁过去到点就跑）**。

系统参数（hfins-base）用 `scripts/param_migrate.py`：**定义按 parameterCode upsert；参数值只报告差异、从不迁移（值是各环境的业务决定）；人拍板的值用 `--set-value` 显式设置**。

导入模板（hzero-import himp）用 `scripts/imp_migrate.py`：**模板头+Sheet页+列三级对齐（templateCode/sheetIndex/columnIndex），页随头级联、列独立写，永不删**。

事件规则（hpfm 平台事件，表 hpfm_event/hpfm_event_rule）用 `scripts/evt_migrate.py`：**事件头+规则行两级对齐（eventCode/orderSeq），规则行 M 方法/A API/W WebHook 三种调用类型，align 可删目标多余规则行，事件头永不删**。

编码规则（hpfm 平台【编码规则】页，表 hpfm_code_rule/_dist/_detail）用 `scripts/code_migrate.py`：**规则头+层级+规则段三级对齐（ruleCode/levelCode+levelValue/orderSeq），运行态字段（序列当前值）永不迁移，align 可删目标多余层级/段，规则头永不删**。

公网/加固环境取 token 用 `scripts/cdp_login.py`：**前置 WAF 按客户端指纹拦机器登录（oauth/表单被静默丢包）、或环境走 CAS 统一登录（HZERO 登录页 500）时，用真浏览器（CDP）走完全程，从前端收获 access_token 写入缓存**。

- 登录/环境 → `scripts/hfins_envs.py`（与 hsae-suite 同源，**共用** `.hfins/envs.local.json`，登记一次两边可用）
- 值集接口权威清单 → `references/api.md`
- 迁移剧本（五步与门禁）→ `references/playbook.md`
- 排错 → `references/troubleshooting.md`

命令里的 `$py` 指本机 Python；`<suite>` = 本技能目录。

## 何时使用

- 在 UAT 配好了值集（头 + 独立值集明细，必要时含值集视图），要发布到 PROD
- 两环境值集内容漂移，需要对齐（全量对齐或只增改不删）
- 迁移前审计：只想要一份两环境值集差异报告，不动数据
- 只有值集定义（表格/规格：值、含义、描述、排序），要在某环境**直接新建或更新**独立值集——没有源环境可拉时用 `lov_create.py`
- 调度任务（hzero-scheduler）要跨环境迁移或对齐——用 `job_migrate.py` 按 jobCode 圈范围；**带 cron 的任务迁过去到点就跑**，dry 报告会标 ⚠
- 系统参数（hfins-base）定义要跨环境迁移或对齐——用 `param_migrate.py` 按 parameterCode 圈范围；**参数值只报告差异、从不自动迁移**，值要不要改由人拍板；拍板后要写值——`param_migrate.py --to <环境> --set-value CODE=值`（先 dry 后 --yes）
- 导入模板（【导入模板管理】页的数据）要跨环境迁移或对齐——用 `imp_migrate.py` 按 templateCode 圈范围（头+Sheet页+列整套）
- 事件规则（【事件规则】页的数据，如 HFINS.ACRU_AMORTIZE_POST_AUDIT 摊销单审核通过）要跨环境迁移或对齐——用 `evt_migrate.py` 按 eventCode 圈范围（事件头+规则行整套）
- 编码规则（【编码规则】页的数据，如 SHUI_CUSTOMER_DB 单据编码/流水号规则）要跨环境迁移或对齐——用 `code_migrate.py` 按 ruleCode 圈范围（规则头+层级+规则段整套）
- 公网环境登录被掐（oauth/表单机器请求 10060 静默超时、表单 302 弹回、HZERO 登录页 500）或环境跳集团 CAS 统一登录——`cdp_login.py` 真浏览器取 token，token 过期重跑同命令即可

**不适用**：非 hpfm 值集的对象（编码规则、弹性域、Profile 用各自页面/接口）；平台标准值集（HPFM.\*）的**结构**修改（那是平台升级管的事，本技能只搬数据）。

## 只有两类事必须人给，不许猜

| 类别 | 内容 | 拿不到时 |
|---|---|---|
| **环境凭据** | 源/目标环境的 API Base、前台地址、账号、密码 | 首次使用逐项提示输入并登记（技能里 0 凭据）；非交互退出码 2，**去问人** |
| **范围与模式** | 迁哪些编码（`--codes/--prefix/--all`）；冲突怎么处理（upsert/align） | 停下来问；写 PROD 猜错方向不是报错，是**静默错数据** |

接口路径、字段、响应形态都要**查**（`references/api.md` 是从 hzero-front-hpfm 标准包逐行核过的，接口对不上时用 `GET /iam/hzero/v1/{org}/permissions` 实查），不要凭记忆。

## 五步走（每步有门禁）

| 步 | 目标 | 关键动作 | 门禁（不过不许进下一步） |
|---|---|---|---|
| 1 | 环境就绪 | **首次运行 `lov_migrate.py` 遇到未登记环境会逐项提示输入**（API Base/前台地址/账号/密码），登录成功自动登记；已登记环境直接用；也可提前用 `hfins_token.py` 登记 | 两环境 token 就绪（已缓存或自检 200） |
| 2 | 圈范围 | 先小范围 dry-run（`--codes` 或 `--prefix`），看 `report.md` 差异清单 | 清单里没有"不该出现的编码"；`tgt_only`（目标独有）逐个人工过目 |
| 3 | 定模式 | upsert（只增改）/ align（对齐，目标多余的明细删除） | align 删除行数人工确认；**本技能永不删值集头/视图头** |
| 4 | 执行 | `--mode <m> --yes`；脚本按拓扑序写（父值集先于子） | 每次写检查 body `failed`；失败项列明不静默 |
| 5 | 回读验证 | 脚本自动重拉目标环境再 diff | **残差 = 0** 才算完；有残差看 `residual_report.md` 修完重跑 |

## 六条铁律

1. **先 dry-run 后执行**。`--yes` 永远只在看过 `report.md` 之后给；dry-run 不写任何数据。
2. **按业务编码对齐，不认平台 ID**。值集头键 = `lovCode`，明细键 = `value`，视图键 = `viewCode`；`lovId/lovValueId/objectVersionNumber` 一律用目标环境回读的值，更新必带乐观锁版本号。
3. **HTTP 200 ≠ 成功**。HZERO 业务失败也回 200，错误在 body 的 `failed/message`；每次写完必须检查，执行完必须回读。
4. **父子有序**。`parentLovCode` 依赖先迁父后迁子（脚本自动拓扑排序）；视图引用的值集必须已存在于目标环境，否则该视图跳过并报错。
5. **多语言只迁当前登录语言**（`lovName/meaning/description` 是 intl 字段）。两端登录账号语言要一致（默认 zh_CN）；需要全语言迁移时先提出来，不要默认以为已经覆盖。
6. **快照永不删**。每次运行在 `.tmp/lov-migration/<时间戳>/` 留 source/target_before/plan/report/execute.log/target_after 六件套——这是回滚与审计的唯一依据。

## 两道脚本门禁

```powershell
# 环境门禁（登记 + token 自检，与 hsae-suite 完全互通）
& $py <suite>/scripts/hfins_token.py --selftest
& $py <suite>/scripts/hfins_token.py --env <uat> --check
& $py <suite>/scripts/hfins_token.py --env <prod> --check

# 工具门禁（diff/拓扑/汇总逻辑离线自检，不联网）
& $py <suite>/scripts/lov_migrate.py --selftest
& $py <suite>/scripts/lov_create.py --selftest   # 规格落地脚本同样有离线自检
& $py <suite>/scripts/job_migrate.py --selftest  # 调度任务迁移脚本同样有离线自检
& $py <suite>/scripts/param_migrate.py --selftest # 参数迁移脚本同样有离线自检
& $py <suite>/scripts/imp_migrate.py --selftest   # 导入模板迁移脚本同样有离线自检
& $py <suite>/scripts/evt_migrate.py --selftest   # 事件规则迁移脚本同样有离线自检
& $py <suite>/scripts/code_migrate.py --selftest  # 编码规则迁移脚本同样有离线自检
& $py <suite>/scripts/cdp_login.py --selftest # CDP 取 token 脚本同样有离线自检
```

## 最短路径

```powershell
# 0) 首次运行会逐项提示输入（API Base / 前台地址 / 账号 / 密码），登录成功自动登记，
#    与 hsae-suite 共用同一份登记；已登记的环境直接用，跳过本步
& $py <suite>/scripts/hfins_token.py --env uat     # 可选：提前登记（与首次提示输入等价）
& $py <suite>/scripts/hfins_token.py --env prod

# 1) dry-run 看差异（默认模式，不写数据；退出码 3 = 有差异）
& $py <suite>/scripts/lov_migrate.py --from uat --to prod --prefix RA.
# → 打开 .tmp/lov-migration/<ts>/report.md 逐项确认

# 2) 确认后执行（upsert=只增改；align=目标多余明细也删掉）
& $py <suite>/scripts/lov_migrate.py --from uat --to prod --prefix RA. --mode upsert --yes
# 脚本自动回读验证，残差 0 才退出 0
```

## 规格落地最短路径（spec → 环境）

```powershell
# 1) 规格文件：JSON 一个文件一个值集。头：lovCode/lovName/lovTypeCode(IDP)/description/
#    parentLovCode；values：value/meaning/orderSeq 必填，description/tag/parentValue/
#    startDateActive/endDateActive/enabledFlag 可选。完整格式与示例见 lov_create.py 模块头。
# 2) dry 看计划（默认，不写；退出码 3 = 有差异，退出码 0 = 已符合规格）
& $py <suite>/scripts/lov_create.py --env dev --spec spec.json
# 3) 确认后执行（upsert：只增改不删；目标多余明细只报告）
& $py <suite>/scripts/lov_create.py --env dev --spec spec.json --yes
```

- **规格即全量定义**：没写的可选字段按"空"处理——现环境头上已有的 description 会被清空；只想改部分字段时，先把现值抄进规格再改。
- `enabledFlag` 缺省视为 1（启用）；要停用某行必须在规格里显式写 0。
- 现有值集与规格 `lovTypeCode` 不一致 → 拒绝执行（IDP↔SQL 是结构性变化，页面处理）。
- 快照在 `.tmp/lov-create/<时间戳>/`（before/plan/report，执行后另加 execute.log/after），同样永不删。

## 调度任务迁移最短路径（job_migrate.py）

```powershell
# 1) dry 看差异（默认，不写；退出码 3 = 有差异）
& $py <suite>/scripts/job_migrate.py --from uat --to dev --codes HFSECM.DOWNLOAD_TASK_JOB
#    前缀圈范围：--prefix HFSECM.；不提供 --all，任务必须显式点名
# 2) 确认后执行（只增改；目标独有任务只报告，**永不删**）
& $py <suite>/scripts/job_migrate.py --from uat --to dev --codes HFSECM.DOWNLOAD_TASK_JOB --yes
# 3) 迁完先停用（带 cron 任务到点就跑，不想立刻跑就加；上线窗口再启用）
& $py <suite>/scripts/job_migrate.py --from uat --to prod --codes A,B --yes --pause-after
```

- 对齐键 = `jobCode`；执行器跨环境按 `executorCode` 解析（目标缺执行器 → 拒绝该任务，先启动对应业务服务让它自动注册）。
- **带 cron 的任务迁过去到点就跑**（dry 报告标 ⚠）；不想立刻跑：加 `--pause-after`——迁完自动停用范围内带 cron 且在跑（NORMAL）的任务，逐个回读明细验证 PAUSED，已 PAUSED 的跳过（幂等）。恢复 = 控制台「恢复」或 `POST /hsdr/v1/job-info/resume`（body `{"jobId":加密ID}`，同 pause 形式）。
- 换执行器（executorCode 两端不一致）是结构性变化，工具拒绝，人工处理。
- 平台任务全是站点级（tenantId=0）；非 0 租户任务 v1 不支持，报错跳过。
- 快照在 `.tmp/job-migration/<时间戳>/`（source/target_before/plan/report，执行后另加 execute.log/target_after），同样永不删。

## 参数迁移最短路径（param_migrate.py）

```powershell
# 1) dry 看差异（默认，不写；退出码 3 = 定义有差异；值差异只报告不影响退码）
& $py <suite>/scripts/param_migrate.py --from uat --to dev --codes CUX_XXX
#    前缀圈范围：--prefix CUX_；自检用法：--from uat --to uat（期望全一致退出 0）
# 2) 确认后执行（只写定义；**值永不迁移**）
& $py <suite>/scripts/param_migrate.py --from uat --to dev --codes CUX_XXX --yes
```

- 对齐键 = `parameterCode`；定义 singleSave upsert（新建/更新都走 POST）。
- **参数值只按 by-code 报告差异、从不迁移**——值是各环境的业务决定（同一超时参数 UAT 配 48h、DEV 配 72h 可能都对），工具替人猜值 = 静默错数据。
- **显式设值（人拍板的值才写）**：`--set-value CODE[@LEVEL[:levelValue]]=VALUE`，缺省 SYSTEM 级、levelValue=1。流程：查定义（必须已存在）→ 三参数直查值行 → dry 出计划（插入/更新/已一致）→ `--yes` 写入 → 直查验证残差 0。PROD 实测（2026-12-09）：更新分支真实回路全通。
- 值的三个坑：① 定义创建会按 defaultValueCode **自动生成一行 SYSTEM 值**——迁完定义目标多半"有行"而非"无值"；② 值行列表 GET 必须带 parameterCode+levelCode+levelValue **三参数**，缺一个服务端回"程序出现错误"；③ POST 值行**只收 JSON 数组**（List<DTO>），发单对象回 parse error。by-code 是运行期缓存读值，写后短时可能回旧值，以三参数直查为准。
- 目标环境账号需有 hfins-base 参数管理权限（实测有的环境 9999 没有 → 403，脚本明确提示去授权，不绕）；参数接口只在 `/hfbs`，hpfm 不暴露、无旁路。
- 快照在 `.tmp/param-migration/<时间戳>/`（source/target_before/plan/report，执行后另加 execute.log/target_after），设值快照在 `.tmp/param-set-value/<时间戳>/`，同样永不删。

## 导入模板迁移最短路径（imp_migrate.py）

```powershell
# 1) dry 看差异（默认，不写；退出码 3 = 有差异）
& $py <suite>/scripts/imp_migrate.py --from uat --to dev --codes RA.CUX_PAY_INFO_DETAIL
#    前缀圈范围：--prefix RA.；不提供 --all，模板必须显式点名
# 2) 确认后执行（upsert=只增改，默认；目标独有列只报告）
& $py <suite>/scripts/imp_migrate.py --from uat --to dev --codes RA.CUX_PAY_INFO_DETAIL --yes
# 3) 对齐模式（UAT 删了的列，DEV 也删掉，保持两端一致）
& $py <suite>/scripts/imp_migrate.py --from uat --to dev --codes RA.CUX_PAY_INFO_DETAIL --yes --mode align
```

- 三级对象：模板头（键 `templateCode`）→ Sheet 页（键 `sheetIndex`，随头 body 的 templateTargetList 一起提交/级联保存）→ 列（键 `columnIndex`，独立接口，外键 targetId）。
- 写序：先头（含页级联）→ **回读头详情**拿新页加密 id → 逐列写；更新走整行回传（保目标 id/_token/objectVersionNumber，乐观锁纪律）。
- **对齐键也是服务端必填**（DEV 实测 2026-12-10）：页必带 `sheetIndex`、头/页/列必带 `tenantId`、列必带 `columnIndex`，缺了回 200 + `xxx must not be null`。
- **align 语义（2026-12-10 DEV 实测 E2E）**：目标多余**列**删除（`DELETE /himp/v1/template-lines` 单对象整行回传，204 无 body）；**Sheet 页与模板头永不删**——头 PUT 的 templateTargetList 是合并语义（不带某页不删页）、产品无删页接口（页面无按钮、三种 DELETE 形态全 404），页级差异只报告（真要去掉整页：页面无路，唯一途径是整模板删除重建，`DELETE /himp/v1/template-headers` 单对象 204）。
- templateType 两端不一致（客户端 C ↔ 服务端 S）是结构性变化，拒绝；非 0 租户模板拒绝（v1 仅站点级）。
- 模板**权限分配（租户/用户/角色）不迁移**，需要时在目标环境页面自行分配；多语言同值集纪律（只迁当前登录语言）。
- 快照在 `.tmp/imp-template-migration/<时间戳>/`（source/target_before/plan/report，执行后另加 execute.log/target_after），同样永不删。

## 事件规则迁移最短路径（evt_migrate.py）

```powershell
# 1) dry 看差异（默认，不写；退出码 3 = 有差异）
& $py <suite>/scripts/evt_migrate.py --from uat --to dev --codes HFINS.ACRU_AMORTIZE_POST_AUDIT
#    前缀圈范围：--prefix HFINS.ACRU；不提供 --all，事件必须显式点名
# 2) 确认后执行（upsert=只增改，默认；目标独有规则行只报告）
& $py <suite>/scripts/evt_migrate.py --from uat --to dev --codes HFINS.ACRU_AMORTIZE_POST_AUDIT --yes
# 3) 对齐模式（UAT 删了的规则行，目标也删掉；事件头永不删）
& $py <suite>/scripts/evt_migrate.py --from uat --to dev --codes HFINS.ACRU_AMORTIZE_POST_AUDIT --yes --mode align
```

- 两级对象：事件头（键 `eventCode`）→ 规则行（键 `orderSeq`，`POST/PUT /hpfm/v1/0/events/{加密eventId}/rules`，路径加密 id 需 URL 编码）；详情接口自带 ruleList，一次拉全。
- 规则三种调用类型（callType）：**M** 方法（beanName/methodName）、**A** API（apiUrl/apiMethod）、**W** WebHook（serverCode/messageCode），公共字段 matchingRule/orderSeq/syncFlag/resultFlag/enabledFlag/ruleDescription 全量同步。
- **对齐键 orderSeq 无强唯一约束**：源端同事件 orderSeq 重复 → 拒绝该事件（人工处理，不猜）。
- **align 可删规则行**（与导入模板不同，这里有真实 DELETE 接口：`DELETE /events/{id}/rules`，body 是**数组**）；**事件头永不删**。
- 迁移不触发事件本身，但 **enabledFlag=1 的规则在目标环境业务动作发生时会执行**（如摊销单审核通过回调 archiveEvent）——目标环境 bean 必须存在，否则触发时报错。
- 事件全是站点级（tenantId=0，路径 `/hpfm/v1/0/events`）；非 0 租户事件 v1 拒绝。
- 归属说明：这是 hpfm 平台事件（【事件规则】页），与 hzero-event（hevt 服务，【事件管理】）不是一套；hevt 未运行时 `/hevt/v1/event` 503 属正常，别在那里找。
- 快照在 `.tmp/evt-migration/<时间戳>/`（source/target_before/plan/report，执行后另加 execute.log/target_after），同样永不删。

## 编码规则迁移最短路径（code_migrate.py）

```powershell
# 1) dry 看差异（默认，不写；退出码 3 = 有差异）
& $py <suite>/scripts/code_migrate.py --from uat --to dev --codes SHUI_CUSTOMER_DB
#    前缀圈范围：--prefix HFINS.；不提供 --all，规则必须显式点名
# 2) 确认后执行（upsert=只增改，默认；目标多余层级/段只报告）
& $py <suite>/scripts/code_migrate.py --from uat --to dev --codes SHUI_CUSTOMER_DB --yes
# 3) 对齐模式（UAT 删了的层级/段，目标也删掉；规则头永不删）
& $py <suite>/scripts/code_migrate.py --from uat --to dev --codes SHUI_CUSTOMER_DB --yes --mode align
```

- 三级对象：规则头（键 `ruleCode`）→ 层级 hpfm_code_rule_dist（键 `levelCode`+`levelValue`，随头详情返回 `codeRuleDistDTOList`【分页对象 size=20】）→ 规则段 hpfm_code_rule_detail（键 `orderSeq`，按 dist 加密 id 拉段列表）。
- 三级写路径全部 **POST singleSave**（带平台 id=更新，不带=新建）；段类型：CONSTANT 常量 / DATE 日期掩码 / SEQUENCE 序列（位数+起始+重置频率）/ VARIABLE 变量 / UUID。
- **运行态字段永不迁移**：currentValue（序列当前值）、usedFlag、resetData、resetFlag——序列计数是目标环境业务数据，用源值覆盖会造成**编码重复**；新建序列段服务端按 startValue 自行初始化。startValue 是定义字段照迁。
- **新建头后服务端自动建默认层级（GLOBAL，enabledFlag=0）**：脚本遇 data_exists 自动回读已有层级补对齐（enabledFlag 等），单次执行即收敛。
- by-code 接口本部署不可用（ruleCode 含 `_` 时被当加密串解密，回 Illegal base64）——脚本一律用列表 ruleId + `GET /code-rule/{加密id}` 拉详情。
- ruleLevel（T/S）是部署属性不迁移；两端不一致 → 拒绝（结构性差异）。段 orderSeq 重复 → 拒绝（无强唯一键）。
- 多语言同值集纪律（ruleName 是 intl 字段，只迁当前登录语言）。
- 快照在 `.tmp/code-rule-migration/<时间戳>/`（source/target_before/plan/report，执行后另加 execute.log/target_after），同样永不删。

## 公网/CAS 环境取 token（cdp_login.py）

适用：目标环境是公网域名、前置 WAF——机器登录全被静默丢包（oauth POST/表单 10060 超时、表单 302 弹回），且真实登录走集团 CAS 统一登录（HZERO /oauth/login 页 500 不可用）。PROD 实测形态。

```powershell
# 账密从环境登记文件取，不经命令行
& $py <suite>/scripts/cdp_login.py --env prod
# 浏览器会话仍存活时秒级；--fresh 清空浏览器 profile 重新登录
```

- 流程：自启/复用带 CDP 的真浏览器（独立 profile 在 %TEMP%）→ 导航 `<host>/workplace` → 出 CAS 页自适应填表（React 补派 input 事件）→ 回跳后三路收 token：页面 XHR/fetch 钩子抓 Authorization → CDP 网络事件 → localStorage 混淆键逐个 GET verify 验真 → 写入技能 token 缓存。
- 首跑约 1–2 分钟（含 CAS 登录与 SPA 启动）；token 过期重跑同命令即可。
- 关键实现教训（改脚本必读）：CDP websocket 必须 `timeout=None` + 常驻读取线程（socket 一超时读取线程死掉、命令全部僵尸超时）；SPA 启动安静期零打扰等 40s；CAS 表单无固定 ID，自适应找"可见文本框+密码框"。
- 依赖：`pip install websocket-client`（本技能唯一第三方依赖，其余脚本纯标准库）。
- 浏览器未在跑时会自启 Chrome/Edge（GUI 程序）：沙箱/无桌面环境需先授权执行。

## 报错速查（详见 references/troubleshooting.md）

| 现象 | 根因 | 处置 |
|---|---|---|
| 退出码 2 / `未登记` | 非交互场景（管道/Agent）下环境没地址账密 | 在交互终端重跑本命令按提示输入；或问人要 4 项，用 `hfins_token.py` 带 `--base/--host/--user/--pass` 登记一次 |
| 退出码 3 | dry-run 有差异 | 这不是错误：看 report.md，确认后 `--mode … --yes`（规格落地则 `--yes`） |
| `响应非分页对象` | 接口路径/前缀错或版本差异 | 按 troubleshooting 用 permissions 实查真实路径 |
| 更新报乐观锁/版本冲突 | 执行期间有人在页面改了同一行 | 重跑 dry（会拿到新版本号）再执行 |
| 新建报"已存在" | 目标有但列表没返回（如停用行） | 脚本已自动转更新；仍失败按 troubleshooting 排查 |
| 残差 > 0 | 部分写失败或权限拦截 | 看 `residual_report.md` 与 `execute.log`，修复后重跑（幂等） |
| oauth 返回 HTML | 该环境未开放密码授权 | `--method form` 登录（sld 形态）；细节见 hsae-suite login 文档 |
| `类型不符，拒绝执行`（lov_create） | 目标环境同编码值集 `lovTypeCode` 与规格不一致（如 IDP↔SQL） | 结构性变化工具不碰：改规格匹配现状，或页面手工处理 |
| 目标环境缺执行器（job_migrate） | 对应业务服务在目标环境没启动过，执行器未注册 | 启动一次该服务让它自动注册，或控制台手工建执行器，再重跑 |
| dry 报告出现 ⚠ 带 cron（job_migrate） | 该任务迁过去目标环境将按 cron 自动执行 | 确认前想清楚；不想立刻跑，迁完用 pause 接口/控制台停用 |
| 调度接口 routeNotFound | 网关路由前缀不对（本部署是 `/hsdr`，非标准 `/hschd`） | 用 permissions 按 `serviceName=hzero-scheduler` 实查路由，见 api.md §6 |
| 参数接口 403（param_migrate） | 目标环境账号没授 hfins-base 参数管理角色（两端角色配置可能不同） | 给账号授权或换有权限的账号登记后重跑；参数接口只在 `/hfbs`，无旁路 |
| 设值报 duplicateKey | 值行已存在（定义创建时按 defaultValueCode 自动生成） | 脚本自动带 ID/版本走更新；手工调接口时先三参数直查拿 ID |
| 设值/值行 GET 回"程序出现错误" | 值行接口必须带 parameterCode+levelCode+levelValue 三参数 | 用脚本（已内置）；手工调用补全三参数 |
| 新建模板/列报 `xxx must not be null`（imp_migrate） | 对齐键也是服务端必填：页缺 sheetIndex、头/页/列缺 tenantId、列缺 columnIndex | 用脚本（已内置）；手工调接口时补全这些字段 |
| 想让导入模板两端完全一致（含列删除）（imp_migrate） | upsert 默认只增改；删目标多余列要 `--mode align` | `imp_migrate.py … --yes --mode align`（页/头永不删，见章节说明） |
| 页级删除无接口/404（imp_migrate） | 产品就没有删 Sheet 页的能力：头 PUT 是合并语义、无 DELETE 路由、页面无按钮 | 页级差异用 align 报告人工决策；真要去掉整页只能整模板删除重建 |
| 规则行 orderSeq 重复被拒（evt_migrate） | 规则行无强唯一业务键，同 orderSeq 无法可靠对齐 | 页面手工处理重复行（改 orderSeq 或删多余行）后重跑 dry |
| 事件规则 DELETE 回 JSON parse error（evt_migrate） | 删规则行接口只收**数组**（ArrayList），发单对象回 200+failed | 用脚本（已内置）；手工调用时 body 必须是 `[整行,…]` |
| `/hevt/v1/event` 503 instanceNotRunning | 那是 hzero-event（hevt）服务，【事件管理】另一套，和【事件规则】无关 | 事件规则在 hpfm：`/hpfm/v1/0/events`，别再探 hevt |
| `GET /code-rule/by-code` 回 Illegal base64（code_migrate） | 本部署把含 `_` 的 ruleCode 当加密串解密 | 用脚本（一律列表 ruleId + `GET /code-rule/{加密id}`）；手工调用别用 by-code |
| 新建层级报 data_exists（code_migrate） | 新建规则头时服务端自动建了默认 GLOBAL 层级（enabledFlag=0） | 脚本已自动回读已有层级补对齐（单跑收敛）；手工处理时记得把该层级 enabledFlag 改 1 |
| 写完值 by-code 仍回旧值 | by-code 是运行期缓存读值，有 TTL | 以三参数直查为准（脚本回读用的就是它）；等缓存过期即一致 |
| 登录 POST 静默丢包 10060，GET 同端点却正常 | 公网环境前置 WAF 按客户端指纹拦"非浏览器"的带账密请求（域名/IP 直连都拦） | 用 `cdp_login.py` 真浏览器取 token；机器改 URL/加浏览器头都无效，别再试 |
| 导航后 302 跳集团 CAS；HZERO /oauth/login 一律 500 | 环境走 CAS 统一登录，本地登录页/表单流程不适用 | `cdp_login.py` 自适应填 CAS 表单，账密仍从环境登记读 |
| 公网环境缓存 token 401 accessTokenExpired | CAS 会话过期，urllib 重登会被 WAF 拦 | 重跑 `cdp_login.py --env <名>`（浏览器会话活则秒级） |

## 参考文件（按需加载，不要一次全读）

| 文件 | 内容 | 何时读 |
|---|---|---|
| `references/api.md` | hpfm 值集接口权威清单（头/明细/视图，字段表+报文示例） | 接口对不上、要扩展对象、写回滚脚本时 |
| `references/playbook.md` | 五步实操剧本：每步命令、门禁、返工点 | 每次迁移按它走 |
| `references/troubleshooting.md` | 症状→根因→处置（登录侧/接口侧/数据侧） | 卡住先查这张表 |
| `scripts/lov_migrate.py` | 迁移主脚本（拉取/对比/执行/回读/自检） | 调参数、看执行细节 |
| `scripts/lov_create.py` | 规格落地脚本（校验/查重/计划/执行/回读/自检），格式示例在模块头 | 用 spec 直接建/改独立值集时 |
| `scripts/job_migrate.py` | 调度任务迁移脚本（列表+明细合并 diff/执行器解析/回读/自检），走 `/hsdr` 路由 | 迁移/对齐调度任务时 |
| `scripts/param_migrate.py` | 系统参数迁移脚本（定义 diff/值报告/--set-value 显式设值/回读/自检），走 `/hfbs` 路由 | 迁移/对齐参数定义、看两环境参数值差异、人拍板后写参数值时 |
| `scripts/imp_migrate.py` | 导入模板迁移脚本（头+页+列三级 diff/级联写列/回读/自检），走 `/himp` 路由 | 迁移/对齐导入模板（【导入模板管理】数据）时 |
| `scripts/evt_migrate.py` | 事件规则迁移脚本（事件头+规则行两级 diff/规则行 upsert+align/回读/自检），走 `/hpfm` 路由 | 迁移/对齐事件规则（【事件规则】数据）时 |
| `scripts/code_migrate.py` | 编码规则迁移脚本（规则头+层级+规则段三级 diff/singleSave 写/运行态隔离/回读/自检），走 `/hpfm` 路由 | 迁移/对齐编码规则（【编码规则】数据）时 |
| `scripts/cdp_login.py` | CDP 真浏览器取 token（CAS 自适应登录/钩子+事件+localStorage 三路收获/验真写缓存） | 公网 WAF/CAS 环境取不到 token、token 过期时 |
| `scripts/hfins_envs.py` 等 | 登录库与 CLI（同 hsae-suite，verify 改 hpfm） | 环境问题 |

## 输出纪律

- 迁移交付附四样：差异报告（report.md）、执行日志（execute.log）、回读残差结论、快照目录路径。
- 报告里区分「已迁 / 未迁（含原因）/ 目标独有（未动）」；目标独有的编码只能人工决定去留，工具不删。
- 登录/token 一律打码；密码、完整凭据、真实环境地址永不写进回复或技能文件。
- 残差非 0 就明说差在哪，不许写"基本成功"。
