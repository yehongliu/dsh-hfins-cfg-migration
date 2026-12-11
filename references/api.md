# HZERO 值集/调度/参数/导入模板/事件规则/编码规则接口权威参考（hpfm / hsdr / hfbs / himp）

> 值集部分来源：`hzero-front-hpfm` 标准前端包 `lib/stores/valueListDS.js`、`lib/stores/lovDS.js`、
> `lib/services/valueListService.js`、`lib/services/lovService.js`（ra-hfins-front 项目
> `node_modules` 内实际部署版本），**不是凭记忆写的**。调度任务部分来源：目标环境
> `GET /iam/hzero/v1/0/permissions?serviceName=hzero-scheduler` 实查 + 本地
> `hzero-boot-scheduler` jar 内 `JobInfoDTO` 反编译 + 两环境 200 实测。接口若有版本差异，
> 以目标环境 `GET /iam/hzero/v1/{org}/permissions` 实查为准（见 troubleshooting）。

## 0. 路径前缀

| 场景 | 前缀 |
|---|---|
| 值集·租户级部署（HFINS 常见，默认） | `/hpfm/v1/{organizationId}`，organizationId 通常为 `0` |
| 值集·站点级部署 | `/hpfm/v1`（URL 中无组织段） |
| 调度任务（全部站点级） | `/hsdr/v1`（本部署自定义路由，非标准 hschd） |

下文值集部分统一写 `{p}` 代表上面的前缀。HFINS 各环境默认按 `--org 0`（租户级）调用。

## 1. 值集头（hpfm_lov）

| 操作 | 方法 + 路径 | 说明 |
|---|---|---|
| 分页查询 | `GET {p}/lov-headers?lovCode=&lovName=&lovTypeCode=&page=0&size=20` | 返回标准分页对象 `content/totalElements`；**编码过滤为模糊匹配**，精确筛选在客户端做 |
| 头详情 | `GET {p}/lov-headers/{lovId}` | 返回完整头字段（含 customSql 等） |
| 新建 | `POST {p}/lov-headers` | body 见下 |
| 修改 | `PUT {p}/lov-headers` | 必须带目标环境的 `lovId` + `objectVersionNumber`（乐观锁） |
| 删除 | `DELETE {p}/lov-headers/delete` | body 传头对象（含 lovId、objectVersionNumber） |
| 跨租户复制 | `POST {p}/lov/copy` | **同环境内**跨租户复制头+值；跨环境迁移用不上，仅备查 |

### 值集类型（lovTypeCode，lookupCode `HPFM.LOV.LOV_TYPE`）

| 值 | 含义 | 是否有明细值 |
|---|---|---|
| `IDP` | 独立值集 | 有（迁明细） |
| `SQL` | SQL 值集 | 无（只迁头，customSql 原样带走） |
| `URL` | URL 值集 | 无（只迁头，customUrl + requestMethod） |

### 头字段表（迁移关注的字段）

| 字段 | 类型 | 必输 | 说明 |
|---|---|---|---|
| `lovCode` | string | 是 | 业务编码，**跨环境对齐的唯一键**，全大写 |
| `lovName` | intl | 是 | 值集名称，多语言（迁移仅当前登录语言） |
| `lovTypeCode` | string | 是 | IDP / SQL / URL |
| `routeName` | string | 条件 | SQL/URL 类型必输（目标服务路由名） |
| `customUrl` | string | 条件 | URL 类型必输 |
| `requestMethod` | string | 条件 | URL 类型必输（lookupCode `HPFM.REQUEST_METHOD`） |
| `customSql` | string | 条件 | SQL 类型必输 |
| `translationSql` | string | 否 | 翻译 SQL |
| `parentLovCode` | string | 否 | 父级值集编码（**依赖：父先迁**） |
| `parentTenantId` | number | 否 | 父级值集租户 |
| `description` | intl | 否 | 描述 |
| `valueField` / `displayField` | string | 否 | 取值/显示字段名 |
| `mustPageFlag` | number | 是 | 是否分页，默认 1 |
| `publicFlag` | number | 否 | 是否公开，默认 1 |
| `enabledFlag` | number | 否 | 启用状态 |
| `encryptField` / `decryptField` | string | 否 | 加密/解密字段 |
| `tenantId` | number | — | 新建时随 body 传（= organizationId） |
| `lovId` / `objectVersionNumber` | — | — | 平台字段：跨环境 **ID 不通用**，以目标环境回读为准 |

新建 body 示例（来自标准前端 createFormDS submit）：

```json
{
  "lovCode": "RA.DEMO.LOV", "lovName": "示例值集", "lovTypeCode": "IDP",
  "tenantId": 0, "mustPageFlag": 1, "publicFlag": 1, "enabledFlag": 1,
  "parentLovCode": null, "description": null
}
```

## 2. 值集明细（hpfm_lov_value，仅 IDP 类型）

| 操作 | 方法 + 路径 | 说明 |
|---|---|---|
| 明细分页查询 | `GET {p}/lov-headers/{lovId}/values?value=&meaning=&tag=&page=0&size=20` | 返回分页对象；**必须用目标环境的 lovId** |
| 新建 | `POST {p}/lov-values` | 单条；body 见下 |
| 修改 | `PUT {p}/lov-values` | 必须带目标环境的 `lovValueId` + `objectVersionNumber` |
| 批量删除 | `DELETE {p}/lov-values` | body 是**目标环境行对象数组**（整行传回，含乐观锁版本号） |

### 明细字段表

| 字段 | 类型 | 必输 | 说明 |
|---|---|---|---|
| `value` | string | 是 | **值**（同一值集内唯一，跨环境对齐明细的键） |
| `meaning` | intl | 是 | 含义（多语言，迁移仅当前登录语言） |
| `orderSeq` | number | 是 | 排序号 |
| `tag` | string | 否 | 标记 |
| `description` | intl | 否 | 描述 |
| `parentValue` | string | 否 | 父级值集值（子值集场景，键引用父值集的 value） |
| `startDateActive` / `endDateActive` | datetime | 否 | 有效期，格式 `YYYY-MM-DD HH:mm:ss` |
| `enabledFlag` | number | 否 | 启用状态 |
| `lovId` / `lovCode` / `tenantId` | — | — | 归属：新建时随 body 传目标环境的值 |
| `lovValueId` / `objectVersionNumber` | — | — | 平台字段，以目标环境为准 |

新建 body 示例（来自标准前端 independentValueListDS submit）：

```json
{
  "value": "Y", "meaning": "是", "orderSeq": 1, "enabledFlag": 1,
  "startDateActive": "2020-01-01 00:00:00", "endDateActive": "9999-12-31 23:59:59",
  "lovId": 12345, "lovCode": "RA.DEMO.LOV", "tenantId": 0
}
```

## 3. 值集视图（hpfm_lov_view_header / hpfm_lov_view_line，可选范围）

| 操作 | 方法 + 路径 | 说明 |
|---|---|---|
| 分页查询 | `GET {p}/lov-view-headers?viewCode=&viewName=&lovCode=&page=0&size=20` | 键为 `viewCode` |
| 视图详情 | `GET {p}/lov-view-headers/{viewHeaderId}` | |
| 新建 | `POST {p}/lov-view-headers` | body：viewCode/viewName/valueField/displayField/lovId/tenantId/delayLoadFlag/enabledFlag/pageSize |
| 修改 | `PUT {p}/lov-view-headers` | 带目标环境 viewHeaderId + objectVersionNumber |
| 删除 | `DELETE {p}/lov-view-headers/delete` | body 传视图头对象 |
| 视图字段行查询 | `GET {p}/lov-view-headers/{viewHeaderId}/lines` | 返回行数组 |
| 行新建/修改 | `POST` / `PUT {p}/lov-view-lines` | 新建时 body 额外带 lovId/viewHeaderId/tenantId |
| 行删除 | `DELETE {p}/lov-view-lines` | body 传行对象数组 |

视图头/行关键点：

- 视图头通过 **`lovId` 引用值集** —— 跨环境 ID 不通用，迁移时必须按 `lovCode` 映射成目标环境的 lovId；目标环境没有对应值集 → 该视图跳过并报告。
- 行字段：`fieldName`、`display`（intl）、`tableFieldWidth`、`orderSeq`、`mobileOrderSeq`、`dataType`（空/`LOV_CODE`/`SELECT`）、`sourceCode`（SELECT=独立值集编码；LOV_CODE=值集视图编码）、`queryFieldFlag`、`tableFieldFlag`、`enabledFlag`。

## 4. 运行期查询接口（验收用，不用于迁移）

| 接口 | 用途 |
|---|---|
| `GET {p}/lovs/data?lovCode=XXX` | 按 code 查值集数据（页面运行期取数） |
| `POST {p}/lovs/sql/data` | SQL 值集带参查询 |
| `GET {p}/lovs/value` | 站点级按 code 查明细（customizeConfigService 在用） |

迁移完成后可用 `lovs/data` 抽查目标环境返回是否与源一致。

## 5. 响应语义（写操作必读）

1. **HTTP 200 ≠ 成功**。HZERO 业务失败也回 200，错误信息在 body 的 `failed` / `code` / `message` 字段里。每次写完必须检查 body。
2. 标准分页响应：`{"content": [...], "totalElements": N, "number": p, "size": s}`；个别接口直接返回数组，代码需两种都兼容。
3. 乐观锁：`objectVersionNumber` 不带或过期 → 更新被拒（通常回 4xx 或 body 里报错）。一律**先 GET 目标环境现值拿版本号，再 PUT**。
4. 加密主键：某些环境把 ID 做加密串返回（`=xxx===` 形态，sld 环境已知如此）。若 GET 返回的 lovId 不是纯数字，**原样回传**，不要转 int。

## 6. 调度任务（hzero-scheduler，`/hsdr`）

服务名 `hzero-scheduler`，本部署网关路由前缀 **`/hsdr`**（标准 hzero 是 `/hschd`，
这里不一样；探测 `/hschd|/scheduler|/hzero-scheduler` 全部 routeNotFound，最后实查
`/hsdr` 命中）。数据表 `hzero_scheduler.hsdr_job_info`（任务定义）；触发计划
`hsdr_task_info`（taskId）由服务端在建任务时自动创建，**无独立写接口**。
站点级路径没有 `{organizationId}` 段。

### 6.1 接口清单（全部经 200 实测）

| 接口 | 用途 |
|---|---|
| `GET /hsdr/v1/job-info?page&size` | 任务定义分页列表（1000/页封顶） |
| `GET /hsdr/v1/job-info/{encJobId}` | 任务明细；encJobId = 加密 jobId **URL 编码原样回传** |
| `POST /hsdr/v1/job-info` | 新建任务定义（body 见 6.2，executorId 用目标环境解析值） |
| `PUT /hsdr/v1/job-info` | 更新（整行回传，带目标行 jobId/objectVersionNumber/_token） |
| `POST /hsdr/v1/job-info/create-update` | 服务端 upsert（v1 未用：自建 diff 更可控） |
| `POST /hsdr/v1/job-info/pause|resume|stop|trigger` | 运行控制。**pause/resume 实测（2026-12-09 PROD）**：body `{"jobId": 加密ID}`，成功回 HTTP 204 无 body；pause 后状态 NORMAL→PAUSED（拉明细回读验证）；迁移工具 `--pause-after` 自动做这件事 |
| `GET /hsdr/v1/executors?page&size` | 执行器列表：按 executorCode 解析目标环境加密 executorId |

### 6.2 任务字段表（迁移关注，键 = jobCode）

| 字段 | 说明 |
|---|---|
| `jobCode` | 业务键，如 `HFSECM.DOWNLOAD_TASK_JOB`，跨环境用它对齐 |
| `executorCode` / `executorId` | 执行器业务编码 / 环境内加密 ID。**跨环境只认 executorCode**；创建前先在目标环境 executors 里按 code 解析 executorId。目标环境缺执行器 → 拒绝迁移（先把对应业务服务启动一次让它自动注册） |
| `jobCron` / `startDate` / `endDate` | 触发计划，随任务一起写。**消息触发型任务没有 cron**（业务服务 triggerJob 精确触发，如 HFSECM.DOWNLOAD_TASK_JOB），迁过去不会自动跑；**带 cron 的任务迁过去到点就跑**，dry 报告会标注 ⚠ |
| `glueType` / `jobHandler` | 任务类型（SIMPLE）+ handler bean 名（如 `downloadTaskJob`，定义在业务服务代码 `@JobHandler` 注解里，不在平台数据里） |
| `jobParam` / `strategyParam` / `expandParam` | 参数串，原样同步 |
| `executorStrategy` / `failStrategy` / `serial` / `initFlag` / `logStrategy` / `cycleFlag` / `alarmEmail` / `contextStrategy` | 执行策略，原样同步 |
| `description` | 描述 |
| `jobId` / `objectVersionNumber` / `_token` / `taskId` / `jobStatus` / `*Meaning` / `labels` / `sourceFlag` / `sourceKey` | 平台/运行态：ID、版本号、token 用目标环境回读值；taskId 创建时服务端自动建；jobStatus 与执行器在线状态是运行态，**不参与同步** |

### 6.3 列表行不全（踩过的坑）

`GET /v1/job-info` 列表行缺 `jobParam / executorStrategy / failStrategy / strategyParam`
（这些在**明细**里），cron 型任务的 `jobCron` 反而只在列表行。所以 diff 必须
"列表建索引 + 只给范围内任务 GET 明细"再合并对比——与值集头列表缺字段的坑同源。

### 6.4 响应语义

同第 5 节：200 但 `failed=true` 当失败；加密 jobId（`=xxx===`）URL 编码原样回传；
更新前先 GET 目标现值拿 `objectVersionNumber` 与 `_token`。

## 7. 系统参数（hfins-base，`/hfbs`）

服务 hfins-base（业务平台基座），网关路由 **`/hfbs`**（前端 `commonConfig.HFBS_API='/hfbs'` 实证）。
**hpfm 平台不暴露参数接口**（两环境 404 验证过），参数只有 hfbs 一条路，没有旁路。
对象两层：参数定义（键 = parameterCode，如 `CUX_ADD_FILE_TIMEOUT`）+ 参数值（按
levelCode 层级取值，运行期 by-code 可读）。跨环境迁移工具：
`scripts/param_migrate.py`（定义按 parameterCode upsert；**值只报告不迁移**）。

### 7.1 接口清单（UAT 实测 200；目标环境账号需有 hfins-base 参数管理角色）

| 接口 | 用途 |
|---|---|
| `GET /hfbs/v1/{org}/parameters?parameterCode=&page&size` | 定义列表，全字段（加密 parameterId、objectVersionNumber、_token、defaultValueCode 等） |
| `POST /hfbs/v1/{org}/parameters` | 创建或更新定义（singleSave） |
| `POST /hfbs/v1/{org}/parameters/batch` | 批量创建或更新 |
| `DELETE /hfbs/v1/{org}/parameters`（含 `/batch`） | 删除（迁移纪律：永不删） |
| `GET /hfbs/v1/{org}/parameter-value/by-code?parameterCode=` | 运行期读值（登录级即可），返回 `[{tenantId, parameterCode, levelCode, levelValue, valueCode}]`；**有缓存**（见 7.3 坑 6） |
| `GET/POST/DELETE /hfbs/v1/{org}/parameter-value` | 值管理（参数定义页面值 tab 用）。**GET 必须带 parameterCode+levelCode+levelValue 三参数**（缺一即服务端报错，见 7.3 坑 2）；**POST 只收 JSON 数组** List<ParameterValueDTO>（见坑 5） |

### 7.2 定义字段（UAT 实例，2026-11-20）

`parameterCode`（键）、`parameterName`、`parameterType`（如 BASIC_MANAGEMENT）、
`paramValueSource`（NUMERIC / LOV CODE）、`description`、`defaultValueCode`（如 "48"）、
`userChangeableFlag`、`userVisibleFlag`、`parameterLevel`、`startDateActive`、
`encryptValueFlag`、`tenantId`、`parameterId`（加密）、`objectVersionNumber`、`_token`。

### 7.3 坑（2026-11-20 实测）

1. **DEV 的 9999 没有参数管理权限**：`GET /hfbs/v1/0/parameters` 403
   PERMISSION_NOT_PASS，连 `GET /iam/hzero/v1/0/permissions` 都 403（UAT 同号可读）——
   两环境角色配置不同。迁移参数前先给目标环境账号授 hfins-base 参数管理角色，
   没有其他路径。
2. **值行列表 GET 必须带三参数**（2026-12-09 PROD 复核修正）：只带 parameterCode
   （或 parameterId）服务端回"程序出现错误"；必须 `?parameterCode=X&levelCode=SYSTEM&levelValue=1`
   三参数齐带才返回分页行（前端 ParameterValueDS 实证，页面值 tab 就是这么查的）。
   param_migrate v1 当时用 by-code 做值对比绕开了；--set-value 的直查/回读已用三参数正查。
3. 参数值按层级覆盖（levelCode 如 SYSTEM → 租户级），迁移只对齐明确层级，不猜默认层级。
4. **定义创建会按 defaultValueCode 自动生成一行 SYSTEM 值**（PROD 实测 2026-12-09）：
   迁完定义后目标环境"有值行（=默认值）"而非"无值"，by-code 立即可读；
   想改有效值就 `--set-value`（更新该行，不是插入——直接插入会 duplicateKey）。
5. **POST 值行只收 JSON 数组**：`[{...}]`（List<ParameterValueDTO>），发单对象回
   `JSON parse error: Cannot deserialize ... ArrayList`。更新必须整行回传并带
   `parameterValueId`（加密串）+ `objectVersionNumber` + `_token`；插入不带平台字段，
   带 parameterCode/levelCode/levelValue/valueCode/valueName/tenantId +
   定义来源字段（parameterType/paramValueSource[/lovCode]）。
   本部署 SYSTEM 级值行的 levelValue 固定为 `"1"`（PROD/UAT by-code 一致）。
6. **by-code 是运行期缓存读值**：写完值行后短时内仍可能回旧值（PROD 实测），
   验证以三参数直查为准。

## 8. 导入模板（hzero-import himp，`/himp`）

服务 hzero-import，网关路由 **`/himp`**（站点级路径 `/himp/v1/...`，无 `{org}` 段；
前端 `HZERO_IMP` 实证）。对象三级：模板头 himp_template_header（键 = `templateCode`，
如 `RA.CUX_PAY_INFO_DETAIL`）→ Sheet 页 himp_template_target（键 = `sheetIndex`，
随头 body 的 `templateTargetList` 级联保存）→ 列 himp_template_line（键 =
`columnIndex`，独立接口，外键 targetId）。迁移工具：`scripts/imp_migrate.py`
（UAT→DEV 真实 E2E 全过，2026-12-10）。

### 8.1 接口清单（2026-12-10 UAT/DEV 实测 200）

| 接口 | 用途 |
|---|---|
| `GET /himp/v1/template-headers?templateCode=&page&size` | 头列表（分页，全字段：加密 id、tenantId、templateType、parseMode…） |
| `GET /himp/v1/template-headers/{加密id}` | 头详情，含 `templateTargetList`（页数组，每项含加密 id/headerId）；加密 id 进路径要 URL 编码（`=`→`%3D`） |
| `POST /himp/v1/template-headers` | 新建头（body：头字段 + templateTargetList 页数组） |
| `PUT /himp/v1/template-headers` | 更新头（整行回传 + templateTargetList 合并：旧页带平台字段，新页不带） |
| `GET /himp/v1/template-lines?targetId={加密id}&page&size` | 某页全部列（targetId 是页的加密 id，query 里 URL 编码） |
| `POST /himp/v1/template-lines` | 新建列（单对象：targetId + columnIndex + 列字段 + tenantId） |
| `PUT /himp/v1/template-lines` | 更新列（单对象整行回传：保 id/_token/objectVersionNumber） |
| `DELETE /himp/v1/template-lines` | **删除列**（单对象整行回传，2026-12-10 DEV 实测：HTTP 204 无 body；imp_migrate align 模式用） |
| `DELETE /himp/v1/template-headers` | **删除整个模板**（单对象整行回传，连 Sheet 页与列全清；实测 204。迁移纪律：imp_migrate 永不用） |
| `GET /himp/v1/template-permissions/{tenant\|user\|role}/{id}` | 权限分配查询（迁移不碰，页面自行分配） |

### 8.2 字段表（迁移关注）

- 头：templateCode（键）、templateName、templateType（C 客户端 / S 服务端）、
  prefixPatch、parseMode（INDEX/NAME）、fileFormat（**逗号串**，页面多选 join）、
  enabledFlag、fragmentFlag、batchCheckFlag、description、templateUrl、tenantId
- 页：sheetIndex（键）、sheetName、startLine、enabledFlag、datasourceCode、
  tableName、ruleScriptCode（C 类客户端模板通常无后三者）
- 列：columnIndex（键）、columnCode、columnName、columnType（String/Decimal/…）、
  formatMask、length、maxValue、minValue、validateSet、regularExpression、
  nullableFlag、validateFlag、changeDataFlag、enabledFlag、sampleData、description、
  bucket/directory（File 列专用）

### 8.3 坑（2026-12-10 DEV 实测）

1. **对齐键同时是服务端必填**：页不带 `sheetIndex`、头/页/列不带 `tenantId`、
   列不带 `columnIndex`，POST 回 200 + `xxx must not be null`——对齐键也要进请求体。
2. fileFormat 头详情里是逗号串（如 `CSV,EXCEL`），前端展示才 split 成数组；写回
   直接透传逗号串即可。
3. 列外键 `targetId` 是页的加密 id；加密 id 进路径/query 都要整体 URL 编码。
4. 头 POST 的 templateTargetList 会级联建页；新页加密 id 以**回读头详情**为准
   （POST 响应不作为页 id 依据）。
5. **Sheet 页没有删除能力**（三重实证）：头 PUT 的 templateTargetList 是**合并语义**
   （body 不带某页，该页保留不删）；无 `template-target(s)` DELETE 路由（路径/body
   三种形态全 404 PERMISSION_MISMATCH）；前端页面无删页按钮。真要去掉整页唯一途径
   是 `DELETE /template-headers` 整模板删除重建（会连带丢权限分配，慎用）。
6. 列删除 `DELETE /template-lines` 收**单对象整行回传**（带 id/_token/
   objectVersionNumber），成功 204 无 body——与批量接口不同，不接受数组。
7. 模板权限分配（template-permissions）接口独立，迁移不碰。

## 9. 事件规则（hpfm 平台事件，`/hpfm/v1/0/events`）

hpfm 平台的【事件规则】页数据，表 `hpfm_event`（事件头）/ `hpfm_event_rule`（规则行）。
前端 `hzero-front-hpfm\lib\services\eventService.js` 逐行核过 + 2026-12-10 UAT/DEV
两环境实测 200（列表/详情/头 PUT/规则 POST/PUT/DELETE 全回路，E2E 残差 0）。
迁移工具：`scripts/evt_migrate.py`。事件挂租户 0（路径 `/hpfm/v1/0/events`），
本部署两端事件总数均 68。

**归属辨析**：这是 hpfm 平台事件（后端 `org.hzero.boot.platform.event.EventScheduler.scheduler("HFINS.XXX",…)` 触发），
与 hzero-event 服务（路由 `/hevt`，【事件管理】页）**不是一套**——hevt 未运行时
`GET /hevt/v1/event` 503 instanceNotRunning 属正常，别在那里找数据。

### 9.1 接口清单（2026-12-10 UAT/DEV 实测 200）

| 接口 | 用途 |
|---|---|
| `GET /hpfm/v1/0/events?eventCode=&page&size` | 事件头分页列表（默认 eventCode 排序；列表行不含 ruleList） |
| `GET /hpfm/v1/0/events/{加密eventId}` | **头详情，自带 `ruleList` 规则行数组**——一次拉全两级；加密 id 进路径要 URL 编码（`=`→`%3D`） |
| `POST /hpfm/v1/0/events` | 新建头（body 单对象：eventCode/eventDescription/enabledFlag/tenantId；**不随头建规则**） |
| `PUT /hpfm/v1/0/events` | 更新头（body 单对象整行回传：保目标 eventId/_token/objectVersionNumber，乐观锁） |
| `DELETE /hpfm/v1/0/events` | 批量删头（body 数组；迁移纪律：evt_migrate 永不用） |
| `POST /hpfm/v1/0/events/{加密eventId}/rules` | 新建规则行（body 单对象，**必带 eventId** + 同步字段 + orderSeq） |
| `PUT /hpfm/v1/0/events/{加密eventId}/rules` | 更新规则行（body 单对象整行回传：保目标 eventRuleId/_token/objectVersionNumber；前端逻辑：有 eventRuleId 走 PUT，无走 POST） |
| `DELETE /hpfm/v1/0/events/{加密eventId}/rules` | **批量删规则行（body 是数组 `[{整行},…]`）**，成功回 HTTP 204；evt_migrate align 模式用 |

### 9.2 字段表（迁移关注）

- 头：`eventCode`（键，如 `HFINS.ACRU_AMORTIZE_POST_AUDIT`）、`eventDescription`
  （事件描述，如「摊销单审核通过」）、`enabledFlag`、`tenantId`（=0）、
  `eventId`/`objectVersionNumber`/`_token`（平台字段，用目标环境回读值）
- 规则行：`orderSeq`（对齐键，**无强唯一约束**）、`syncFlag`（同步/异步）、
  `callType` 三分支——**M** 方法（`beanName`+`methodName`，如 archiveEvent.handle）、
  **A** API（`apiUrl`+`apiMethod`）、**W** WebHook（`serverCode`+`messageCode`）、
  `matchingRule`（匹配表达式，如 `1==1`）、`resultFlag`、`enabledFlag`、
  `ruleDescription`、`eventRuleId`/`objectVersionNumber`/`_token`（平台字段）

### 9.3 坑（2026-12-10 DEV 实测）

1. **规则行 DELETE 只收数组**（ArrayList）：发单对象回 200 +
   `JSON parse error: Cannot deserialize value of type ArrayList`——PowerShell
   `@($x) | ConvertTo-Json` 会把单元素数组拆成裸对象，要用
   `ConvertTo-Json -InputObject @($x)`；脚本已内置数组形态。
2. **规则行对齐键 orderSeq 无强唯一约束**：源端同事件 orderSeq 重复时工具拒绝
   该事件（人工处理，不猜）；新建规则行必带 `eventId`（路径里的加密 eventId
   也要 URL 编码进路径）+ `orderSeq`。
3. 头 PUT/规则 POST/PUT 是**单对象**接口（与删规则行的数组 body 不同形），
   更新必带目标环境 `_token`/`objectVersionNumber`（乐观锁纪律同 §5）。
4. 迁移本身不触发事件；但 **enabledFlag=1 的规则迁过去后，目标环境业务动作
   发生时就会执行**（bean 必须已存在于目标服务，否则触发时运行报错）——
   dry/执行报告都有这条提醒。

## 10. 编码规则（hpfm 平台【编码规则】，`/hpfm/v1/0/code-rule`）

hpfm 平台【编码规则】页数据，表 `hpfm_code_rule`（规则头）→ `hpfm_code_rule_dist`
（层级分配）→ `hpfm_code_rule_detail`（规则段）。前端 `hzero-front-hpfm\lib\stores\codeRuleDS.js`
逐行核过 + 2026-12-10 UAT/DEV 实测（SHUI_CUSTOMER_DB 真实迁移 E2E，新建头 3 段 +
层级 enabledFlag 补齐 + 幂等重跑，残差 0）。迁移工具：`scripts/code_migrate.py`。
租户 0（路径 `/hpfm/v1/0/...`），ruleLevel T=租户级/S=站点级是**部署属性**不迁移。

### 10.1 接口清单（2026-12-10 UAT/DEV 实测）

| 接口 | 用途 |
|---|---|
| `GET /hpfm/v1/0/code-rule?page&size` | 规则头分页列表（UAT 65 / DEV 58 条；列表行含加密 ruleId/_token/ruleCode/ruleName/ruleLevel/tenantId） |
| `GET /hpfm/v1/0/code-rule/{加密ruleId}` | 头详情，**自带 `codeRuleDistDTOList`——注意是分页对象**（content/totalElements，size=20）不是裸数组 |
| `GET /hpfm/v1/0/code-rule/by-code?ruleCode=X` | **本部署不可用**：含 `_` 的 ruleCode 被当加密串解密，回 200 + `failed: Illegal base64 character 5f` |
| `POST /hpfm/v1/0/code-rule` | 新建/更新头（singleSave：新建不带 ruleId，更新带平台字段整行回传）。**新建时服务端自动建默认 GLOBAL 层级（enabledFlag=0）** |
| `DELETE /hpfm/v1/0/code-rule` | 批量删头（body 数组）；迁移纪律：code_migrate 永不用 |
| `POST /hpfm/v1/0/code-rule/copy` | 复制（跨环境用不上，备查） |
| `POST /hpfm/v1/0/code-rule-dist` | 新建/更新层级行（singleSave）。新建 body 带目标环境 ruleId + levelCode/levelValue + levelCodeName=levelCode（照抄前端 create） |
| `DELETE /hpfm/v1/0/code-rule-dist` | 批量删层级行（body 数组）；align 模式用 |
| `GET /hpfm/v1/0/code-rule-detail/{加密ruleDistId}` | 某层级全部规则段——响应是 **dist 行对象**（含 `codeRuleDetailDTOList` 数组） |
| `POST /hpfm/v1/0/code-rule-detail` | 新建/更新规则段（singleSave）。新建 body 带目标环境 ruleDistId + orderSeq + 段字段 |
| `DELETE /hpfm/v1/0/code-rule-detail` | 批量删规则段（body 数组）；align 模式用 |

### 10.2 字段表（迁移关注）

- 头：`ruleCode`（键，全大写，≤30，如 `SHUI_CUSTOMER_DB`）、`ruleName`（intl）、
  `description`、`ruleLevel`（T/S，部署属性）、`tenantId`（=0）、
  `ruleId`/`objectVersionNumber`/`_token`（平台字段）
- 层级 dist：`levelCode`+`levelValue`（联合键，如 GLOBAL/GLOBAL、COM/公司编码）、
  `enabledFlag`、`description`、`usedFlag`（**运行态**：使用过标志）、
  `ruleDistId`/`objectVersionNumber`/`_token`
- 规则段 detail：`orderSeq`（键，无强唯一约束）、`fieldType`（段类型：
  CONSTANT 常量 / DATE 日期 / SEQUENCE 序列 / VARIABLE 变量 / UUID）、
  `fieldValue`（CONSTANT/VARIABLE 的段值）、`dateMask`（DATE，如 yyyyMM）、
  `seqLength`+`startValue`+`resetFrequency`+`encryptedFlag`（SEQUENCE）、
  `currentValue`（**运行态**：序列当前值）、`resetData`（**运行态**：上次重置日期）、
  `resetFlag`（**重置操作标志**，永不写）、`ruleDetailId`/平台字段

### 10.3 坑（2026-12-10 DEV 实测）

1. **运行态字段永不迁移**：currentValue/resetData/usedFlag/resetFlag 是目标环境
   运行数据——用源值覆盖序列计数会造成**编码重复**。新建序列段不带这些字段，
   服务端按 startValue 自行初始化；更新段时整行回传目标原值（不变）。
2. **新建头自动建默认层级**：POST /code-rule 成功后服务端自动建一条
   GLOBAL/GLOBAL 层级行且 **enabledFlag=0**——迁移脚本新建层级报
   `error.data_exists` 时回读已有行补对齐（enabledFlag 等同步字段），单跑收敛。
3. **by-code 接口不可用**（本部署）：`GET /code-rule/by-code?ruleCode=SHUI_CUSTOMER_DB`
   回 200 + `Illegal base64 character 5f`（5f=`_`）——服务端把 ruleCode 当加密 id
   解密。拉详情一律用列表 ruleId + `GET /code-rule/{加密id}`。
4. 头详情的 `codeRuleDistDTOList` 是**分页对象**（content/totalElements，size=20）：
   层级超过 20 会被截断——脚本检测到 totalElements > 实得行数会报错拒绝，人工处理。
5. 三级写路径全部 POST singleSave（带平台 id=更新，不带=新建）——更新必须先回读
   目标现值拿 `objectVersionNumber`/`_token`（乐观锁纪律同 §5）。
6. 段 orderSeq 无强唯一约束：源端同层级 orderSeq 重复 → 脚本拒绝该规则（人工处理）。
   加密 id 进路径/query 整体 URL 编码（`=`→`%3D`）。
