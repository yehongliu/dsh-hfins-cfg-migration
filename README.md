# @local/dsh-hfins-cfg-migration

把 `hfins-config-migration` 技能做成 DSH 原生插件：HFINS 平台的配置对象跨环境迁移，由模型直接调用工具完成，不再手敲 python 命令。

> **📖 用户上手请先读 [docs/使用手册.md](docs/使用手册.md)** —— 安装后从侧边栏「HFINS配置迁移」面板开始，环境登记、迁移执行、常见问题都在里面。

## 它做什么

从源环境（如 UAT）把配置数据搬到目标环境（如 PROD / DEV），一个对象一类工具入口：

| kind | 对象 | 对齐键 | 脚本 |
|---|---|---|---|
| `lov` | 值集（hpfm 值集头 + 独立明细 + 可选视图） | `lovCode` / `value` | `lov_migrate.py` |
| `lov-spec` | 按列表配置独立值集（新建或更新，可勾选替换删旧值；无源环境） | `lovCode` / `value` | `lov_create.py` |
| `job` | 调度任务（hzero-scheduler） | `jobCode` | `job_migrate.py` |
| `param` | 系统参数定义（hfins-base `/hfbs`） | `parameterCode` | `param_migrate.py` |
| `imp` | 导入模板（头 + Sheet 页 + 列） | `templateCode` / `sheetIndex` / `columnIndex` | `imp_migrate.py` |
| `evt` | 事件规则（事件头 + 规则行） | `eventCode` / `orderSeq` | `evt_migrate.py` |
| `code` | 编码规则（规则头 + 层级 + 规则段） | `ruleCode` / `levelCode` / `orderSeq` | `code_migrate.py` |

一条链路固定为：**拉源/目标 → 按业务编码对比 → dry-run 差异清单 → 确认后执行 → 回读验证残差 → 快照留档**。

## 四个工具

| 工具 | 用途 |
|---|---|
| `hfins_env` | 环境登记、token 自检、离线自检、直调平台接口 |
| `hfins_migrate` | 七类对象的 dry-run 与执行；`action: selftest` 离线自检全部脚本 |
| `hfins_report` | 读迁移快照：`report.md`、`residual_report.md`、`execute.log` |
| `hfins_guide` | 按需加载技能的剧本、接口清单、排错表 |

## 插件兜住的三条纪律

1. **写操作必须显式确认**：`action: "apply"` 不带 `confirm: true` 直接拒绝，强制先走 dry-run 看过差异。
2. **不猜范围**：`from` / `to` / `codes`（或 `prefix`）缺一个都报错；只有 `lov` 支持 `all`，其余必须点名。
3. **不让脚本等键盘**：所有 python 调用强制 `--no-input` 且 stdin 关闭，管道场景不会挂住。

此外：执行完把残差结论与快照路径一起回传；报告摘要在工具结果里，全文用 `hfins_report` 分页读。凭据只写本地登记文件，命令行的密码永不回传。

## 配置

`cordis.patch.yml` 里可选字段：

| 字段 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | `python`（或 `$HFINS_PYTHON`） | 本机 Python；插件会解析成绝对路径 |
| `envFile` | 脚本自身默认 | 环境登记文件；默认 `~/.dsh/hfins-login/envs.local.json`（与 hsae-suite 技能共用） |
| `timeoutSec` | `180` | 单次调用基线超时；dry-run 取 600s、apply 取 900s 起 |
| `workdir` | 会话工作目录 | 脚本写 `.tmp/` 快照的基准目录 |
| `sectionEnabled` | `true` | 是否把这套迁移纪律注入系统提示 |

## 环境登记

两种方式，写的是同一份登记文件：

**① 侧边栏面板（推荐）**：DSH 左侧栏 →「HFINS 环境」面板 → 填环境名 / API Base / 前台地址 / 账号 / 密码 → **保存并验证**。
保存动作即登录验证：登录成功才写入本机登记文件；失败时本地配置不落任何东西。面板上还能对每个环境「测连接」「更新凭据」「删除」。

**② 会话里让模型登记**：

```
hfins_env  action: "register"  env: "uat"
           apiBase: "http://<host>/gtw"  host: "http://<host>"
           username: "<账号>"  password: "<密码>"
```

登记文件在 `~/.dsh/hfins-login/envs.local.json`（明文，勿提交版本库，与 hsae-suite 技能共用），之后一条 `env` 名即可复用。
项目级 `.hfins/envs.local.json` 隔离是刻意的：需要在项目内用工具登记，面板只管用户级。

公网 WAF / CAS 统一登录环境（机器登录被静默丢包、登录页 500）面板与工具都绕不过 WAF：需改用 `scripts/cdp_login.py` 真浏览器取 token，见 `hfins_guide` 的 `troubleshooting`。

## 快照

每次运行在会话目录留下 `.tmp/<对象>-migration/<时间戳>/`：`source.json`、`target_before.json`、`plan.json`、`report.md`（以及执行后的 `execute.log`、`target_after.json`、有残差时的 `residual_report.md`）。**快照永不删**，这是回滚与审计的唯一依据。

## 依赖

插件自带全部脚本（纯 Python 标准库）。唯一第三方依赖是 `cdp_login.py` 用的 `websocket-client`，仅在公网 WAF / CAS 环境取 token 时需要：`pip install websocket-client`。

参考文档随包分发在 `references/`，`hfins_guide` 直接读它们，改技能只需要更新这一份。
