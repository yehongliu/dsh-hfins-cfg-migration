# 排错速查（症状 → 根因 → 处置）

## 登录/环境侧（与 hsae-suite 同体系）

| 现象 | 根因 | 处置 |
|---|---|---|
| 退出码 2 / `未登记` | 非交互场景（管道/Agent）下该环境没地址账密 | 交互终端里重跑 `lov_migrate.py` 会直接提示输入；或问人要 4 项（API Base、前台地址、账号、密码），`--base/--host/--user/--pass` 带参登记一次 |
| `401 passwordError` / `invalid_grant` | 账密错/账号被锁 | 找管理员；**别换方式硬试**（会锁号） |
| oauth 返回 HTML / `Expecting value` | 该环境未开放密码授权 | `--method form`（`host` 用前台根；sld 形态） |
| 调接口 401 | token 过期 | `--force` 重登；脚本已自动重登一次，仍 401 → 手工 `--force` |
| 404 `permission.mismatch` | 路径/服务前缀/网关前缀错，或**账号无该接口权限** | 见下节「接口对不上」；权限找管理员 |
| 自检接口打 `/hpfm/v1/0/...` 404 | 该环境值集服务不在 0 租户（或站点级部署） | `--org <真实组织ID>` 或 `--site` 重跑 |
| 登录 POST 被静默丢包（WinError 10060），GET 同端点却秒回 401 | 公网环境前置 WAF 按客户端指纹拦"非浏览器"的带账密请求（域名/IP 直连、加浏览器头都拦） | 用 `cdp_login.py` 真浏览器取 token；机器换 URL/换头都无效，别再试 |
| 导航前台后 302 跳集团 CAS 登录页；HZERO /oauth/login 一律 500 空体 | 环境走 CAS 统一登录，本地 HZERO 登录页/表单流程不适用 | `cdp_login.py` 自适应填 CAS 表单（账密仍从环境登记读）；token 藏在前端混淆键的 localStorage，脚本逐个验真 |
| 公网环境缓存 token 401 accessTokenExpired | CAS 会话过期；urllib 重登会被 WAF 拦 | 重跑 `cdp_login.py --env <名>`（浏览器会话仍活则秒级） |

## 接口对不上（响应非分页对象 / 莫名 404）

本技能的接口清单（api.md）核对自 hzero-front-hpfm 标准包，但目标环境版本可能有差异。**不要猜，实查**：

```powershell
# 1) 查当前账号可用的接口清单，肉眼搜 lov
& $py <suite>/scripts/hfins_call.py --env <env> GET "/iam/hzero/v1/0/permissions?page=0&size=500" --save .tmp/perms.json
# 2) 找「值集管理」页面路由（确认功能存在）
#    注：部分环境 menus/tree 404（2026-12-10 UAT 实测），那就跳过此步直接实查接口
& $py <suite>/scripts/hfins_call.py --env <env> GET /iam/hzero/v1/menus/tree --save .tmp/menus.json
# 3) 拿真实路径直接试
& $py <suite>/scripts/hfins_call.py --env <env> GET "/hpfm/v1/0/lov-headers?page=0&size=2"
```

判据：permissions 里有 `hpfm` + `lov-headers` → 服务在，看前缀（网关环境 api_base 要带前缀）；
permissions 里根本没有 → 该环境版本没有此接口或没授权，找管理员；返回加密 ID（`=xxx===` 形态）→ 原样回传不要转 int。

## 数据侧

| 现象 | 根因 | 处置 |
|---|---|---|
| 新建值集头报"已存在/duplicate" | 目标有同编码值集但列表没返回（如停用行、租户隔离） | 脚本已自动转更新；若更新也失败 → 手工查该编码现值：`hfins_call.py GET "/hpfm/v1/0/lov-headers?lovCode=XXX"` |
| 更新报乐观锁 / objectVersionNumber 冲突 | 执行期间有人在页面改了同一行 | 重跑 dry（重新拉现值与新版本号）再 `--yes` |
| 明细 value 重复报错 | 源环境同值集内 value 不唯一（脏数据） | 先在源环境修数据；本工具按 value 对齐，重复键会静默丢行并反映在残差里 |
| 视图迁移报"目标环境找不到值集" | 视图引用的值集不在迁移范围且目标也没有 | 把该值集加进 `--codes`/`--prefix` 一起迁，或先手工在目标建好 |
| 残差 > 0，报告里有成对的增/删 | 源/目标 value 大小写或首尾空格不一致 | 干净环境的 value 是唯一键；修源数据后重跑 |
| 残差 > 0，只有零星更新行 | 写失败（看 execute.log 的 note 字段） | 按错误信息修（多为权限/字段超长），重跑同命令 |
| `customSql` 迁过去后页面查询报错 | SQL 引用了目标库没有的表/字段 | 值集 SQL 依赖数据库结构，跨环境结构不同要人工改写 |
| 多语言只迁了一种语言 | intl 字段按登录语言写值 | 确保两端账号同语言；其他语言需在目标页面补录（本工具 v1 范围外） |
| 查/写值行报"程序出现错误" | 值行接口必须带 parameterCode+levelCode+levelValue 三参数，缺一即服务端报错（parameterId 过滤同样死） | 补全三参数；`param_migrate.py --set-value` 已内置三参数直查 |
| 设值报 duplicateKey | 值行已存在——定义创建时按 defaultValueCode 自动生成了一行 SYSTEM 值（api.md §7.3 坑 4） | 带该行 parameterValueId+objectVersionNumber+_token 整行回传做更新；`--set-value` 自动处理 |
| POST 值行回 JSON parse error（ArrayList） | 服务端只收 JSON 数组 List<ParameterValueDTO>，发单对象会报 Cannot deserialize | 包成 `[{...}]`；`--set-value` 已内置 |
| 写完值 by-code 仍回旧值 | by-code 是运行期缓存读值，有 TTL（api.md §7.3 坑 6） | 以三参数直查为准（`--set-value` 回读用的就是它）；等缓存过期即一致 |
| 新建导入模板/列报 `xxx must not be null`（sheetIndex/tenantId/columnIndex） | himp 的对齐键同时是服务端必填字段（api.md §8.3 坑 1） | 用 `imp_migrate.py`（已内置）；手工调接口时把对齐键与 tenantId 一起放 body |
| 导入模板列删不掉/想两端完全一致 | upsert（默认）只增改不删 | `imp_migrate.py … --yes --mode align`（目标多余列删除，E2E 已验）；页/头永不删 |
| 想删目标环境多余的 Sheet 页 | 产品无删页能力：头 PUT 合并语义、无 DELETE 路由、页面无按钮（api.md §8.3 坑 5） | 页级差异人工决策；真要去掉整页只能整模板 DELETE 重建（丢权限分配，慎用） |
| 找不到事件规则接口，`/hevt/v1/event` 503 instanceNotRunning | 【事件规则】是 hpfm 平台事件（`/hpfm/v1/0/events`），`/hevt` 是另一套 hzero-event 服务（【事件管理】），很多环境根本没起 | 用 `evt_migrate.py`；探接口别去 `/hevt`（api.md §9 归属辨析） |
| 规则行 DELETE 回 JSON parse error（ArrayList） | 删规则行接口只收数组 body `[{整行},…]`，发单对象回 200+failed（api.md §9.3 坑 1）；PowerShell `@($x) \| ConvertTo-Json` 会把单元素数组拆成裸对象 | 用 `evt_migrate.py`（align 模式已内置）；手工调用包数组且用 `ConvertTo-Json -InputObject @($x)` |
| 事件规则 dry 报「orderSeq 重复」拒绝 | 规则行无强唯一业务键，源端同事件 orderSeq 撞键无法可靠对齐 | 页面手工修源端重复行（改 orderSeq/删多余行）后重跑 dry |
| 事件规则迁过去业务触发报错 | enabledFlag=1 的规则在目标环境业务动作发生时执行，目标服务缺对应 bean/API | 迁移前确认目标服务已部署含该 bean 的版本；缺 bean 时先把规则 enabledFlag=0 迁入 |
| `GET /code-rule/by-code` 回 Illegal base64 character 5f | 本部署把含 `_` 的 ruleCode 当加密 id 解密（api.md §10.3 坑 3） | 用 `code_migrate.py`（一律列表 ruleId + `GET /code-rule/{加密id}`）；手工别用 by-code |
| 新建编码规则层级报 `error.data_exists` | 新建规则头时服务端自动建了默认 GLOBAL 层级且 enabledFlag=0（api.md §10.3 坑 2） | 用 `code_migrate.py`（自动回读已有层级补对齐，单跑收敛）；手工建时记得把自动建的层级启用并补段 |
| 编码规则层级列表被截断（>20） | 头详情的 codeRuleDistDTOList 是分页对象 size=20（api.md §10.3 坑 4） | 脚本检测到会报错拒绝；手工核对层级数与页面一致后分批处理 |
| 编码规则迁完目标序列从 1 开始 | 设计如此：运行态字段（currentValue/resetData）永不迁移，序列计数是目标环境业务数据 | 不用处理；确需同步计数时页面手工改当前值（慎用——会造成编码重复风险） |

## 执行侧

| 现象 | 根因 | 处置 |
|---|---|---|
| `--mode upsert` 不带 `--yes` 直接退出 | 设计如此 | 看 dry 清单，确认后加 `--yes` |
| 退出码 3 | dry-run 发现差异 | 不是错误；处理清单后 `--mode … --yes` |
| 中途中断（断网/超时） | 部分已写 | 工具幂等：重跑同一条命令，已写部分 diff 为 0 自动跳过 |
| `翻页超过 400 页` | 环境值集异常多或 size 被服务端压小 | 加 `--size` 试探服务端上限；确属海量数据分批 `--prefix` 迁 |
| dry/执行跑十几分钟（“详情补齐 N/3300+”刷屏） | 环境的值集头**列表 DTO 缺同步字段**，必须逐个 GET 详情补齐；旧版不圈范围、全量补，一遍 8~10 分钟 | 2026-11-19 起改为“列表→定范围→只补范围内详情”（`pull_lov_index` + `enrich_headers`）：`--codes` 秒级、`--prefix` 只补前缀内、`--all` 仍全量（范围即全部，属必要成本） |
| 想撤销刚才的写入 | — | 按 playbook「回滚」节，用 target_before.json 逆向操作，完事重跑 dry 验证 |

## 已知的坑（来自 hsae-suite 的经验，同样适用）

- 网关型环境（如 sld）：`api_base` 必须带网关前缀（`/gtw`），oauth 不返回 JSON 时走表单登录。
- 公网 WAF/CAS 形态（PROD 实测 2026-11-23）：机器登录全被拦、HZERO 登录页 500，但 POST 业务网关接口不拦（bogus 路径回 404=有响应）——所以拿到 token 后迁移照常走 urllib；token 获取走 `cdp_login.py`（真 Chrome CDP → workplace → CAS → localStorage 混淆键验真）。CDP websocket 必须不设 socket 超时 + 常驻读取线程，否则命令全部僵尸超时。
- 数字 ID 当加密串传会报 `abnormal_cipher`；反之，加密 ID 也不能转数字。
- 页面 80 / API 8080 的环境，别拿页面端口拼接口。
- `DELETE` 类接口当前账号常无权限（404 `permission.mismatch`）：值集头的删本来就不该用（本工具不删头）；明细删除是批量整行回传，权限问题找管理员。
