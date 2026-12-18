/**
 * HFINS 配置迁移插件 —— Host 半。
 *
 * 把 `hfins-config-migration` 技能做成 DSH 的原生工具：模型不再手敲
 * `python lov_migrate.py --from uat --to prod ...`，而是调用下面这些工具，
 * 由插件负责参数校验、快照目录归属、超时、凭据脱敏与输出裁剪。
 *
 * 工具面（4 个）：
 *   hfins_env      环境登记 / token 自检 / 离线自检 / 直调平台接口
 *   hfins_migrate  七类配置对象的 dry-run 与执行（默认 dry，写必须 confirm）
 *   hfins_report   读迁移快照：报告、残差、执行日志
 *   hfins_guide    按需加载技能的剧本、接口清单、排错表
 *
 * 三条硬纪律在代码里兜住，不依赖模型自觉：
 *   1. 不带 confirm 的写操作一律拒绝（先 dry-run 看过报告再执行）；
 *   2. 所有 python 调用强制 --no-input 且 stdin 关闭，绝不让脚本在管道里等键盘输入；
 *   3. 快照目录由插件指定并回传，报告路径永远可定位。
 */
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, writeFileSync } from 'node:fs'
import { dirname, isAbsolute, join, resolve as resolvePath, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = '@local/dsh-hfins-cfg-migration'
export const inject = ['tools', 'subprocess', 'webServer']

/** 插件包根目录：脚本与参考资料都在包内，便于随插件一起搬走。 */
const PACKAGE_DIR = dirname(fileURLToPath(import.meta.url))
const SCRIPTS_DIR = join(PACKAGE_DIR, 'scripts')
const REFERENCES_DIR = join(PACKAGE_DIR, 'references')

/** 输出上限：模型只需要结论与报告摘要，全文走 hfins_report / hfins_guide。 */
const STREAM_MAX_BYTES = 256 * 1024
const EXCERPT_CHARS = 4000
const REPORT_CHARS = 3000

/**
 * 配置对象 → 脚本、快照子目录、可用的模式。
 * needsMode: 脚本自带 --mode（dry/upsert/align 语义）。
 * needsSpec: 从规格文件落地，不需要源环境。
 * headerOnly: 只要求目标环境（param 的 --set-value）。
 */
const OBJECTS = {
  lov: {
    label: '值集（hpfm 平台值集头 + 独立值集明细，可选值集视图）',
    script: 'lov_migrate.py',
    snapRoot: 'lov-migration',
    needsMode: true,
    modes: ['dry', 'upsert', 'align'],
    keyName: 'lovCode',
    supportsAll: true,
  },
  'lov-spec': {
    label: '按列表配置独立值集（新建或更新，可勾选替换）',
    script: 'lov_create.py',
    snapRoot: 'lov-create',
    needsMode: false,
    keyName: 'lovCode',
    needsSpec: true,
    supportsDelete: true,
  },
  'lov-append': {
    label: '为已有值集追加值（目标值集需已存在）',
    script: 'lov_append.py',
    snapRoot: 'lov-append',
    needsMode: false,
    keyName: 'lov',
    needsRows: true,
  },
  job: {
    label: '调度任务（hzero-scheduler，按 jobCode）',
    script: 'job_migrate.py',
    snapRoot: 'job-migration',
    needsMode: false,
    keyName: 'jobCode',
  },
  param: {
    label: '参数定义（hfins-base /hfbs，按 parameterCode）',
    script: 'param_migrate.py',
    snapRoot: 'param-migration',
    needsMode: false,
    keyName: 'parameterCode',
  },
  imp: {
    label: '导入模板（hzero-import himp，模板头 + Sheet 页 + 列）',
    script: 'imp_migrate.py',
    snapRoot: 'imp-template-migration',
    needsMode: true,
    modes: ['upsert', 'align'],
    keyName: 'templateCode',
  },
  evt: {
    label: '事件规则（hpfm 平台事件，事件头 + 规则行）',
    script: 'evt_migrate.py',
    snapRoot: 'evt-migration',
    needsMode: true,
    modes: ['upsert', 'align'],
    keyName: 'eventCode',
  },
  code: {
    label: '编码规则（hpfm 平台编码规则，规则头 + 层级 + 规则段）',
    script: 'code_migrate.py',
    snapRoot: 'code-rule-migration',
    needsMode: true,
    modes: ['upsert', 'align'],
    keyName: 'ruleCode',
  },
}

/** 技能自检清单：每个脚本都能离线自检，不联网。 */
const SELFTEST_SCRIPTS = [
  'hfins_token.py',
  'lov_migrate.py',
  'lov_create.py',
  'lov_append.py',
  'job_migrate.py',
  'param_migrate.py',
  'imp_migrate.py',
  'evt_migrate.py',
  'code_migrate.py',
  'cdp_login.py',
]

const GUIDE_FILES = {
  overview: { file: join(REFERENCES_DIR, 'SKILL.md'), label: '技能总览：何时用、五步门禁、铁律、各类对象最短路径' },
  playbook: { file: join(REFERENCES_DIR, 'playbook.md'), label: '五步实操剧本：每步门禁与返工点' },
  api: { file: join(REFERENCES_DIR, 'api.md'), label: 'hpfm 值集接口权威清单：路径、字段表、报文示例' },
  troubleshooting: { file: join(REFERENCES_DIR, 'troubleshooting.md'), label: '症状 → 根因 → 处置（登录侧/接口侧/数据侧）' },
}

/**
 * 值集规格解析：把"人随手写的值集清单"解析成 lov_create 的规格 JSON。
 *
 * 设计目标：**以用户实际贴上来的内容为准**，不预设格式——
 *   · 分隔符自适应：Tab（Excel 直接复制）、竖线 |、全角｜、分号 ；;、逗号 ，,、连续空格
 *   · 表头可选且列序任意：值/键/编码/code、含义/名称/label/name、描述/说明/备注、排序/顺序/序号/sort
 *   · 表头整行没有时，按行的列数与末列是否为数字推断列含义
 *   · 值集头写法宽松：`1. CODE（名称）`、`CODE - 名称`、`值集：CODE 名称`、裸 CODE、markdown 标题
 *   · 兼容：markdown 表格（含 |---| 分隔行、### 标题）、单元格带引号、尾部空列、列内含分隔符的多余单元格
 *   · 纯 JSON（对象或数组）原样透传
 *
 * 解析不了的地方绝不静默：逐行给出「第 N 行：…」的提示，随结果返回。
 *
 * @returns {{ specs: object[], errors: string[] }}
 */
const SPEC_COLUMN_KEYWORDS = [
  { col: 'value', keys: ['值', '键', '编码', '值代码', '代码', 'code', 'val'] },
  { col: 'meaning', keys: ['含义', '名称', '标签', '显示', '文本', 'meaning', 'name', 'label', 'text'] },
  { col: 'description', keys: ['描述', '说明', '备注', '注释', 'desc', 'description', 'remark', 'note', 'comment'] },
  { col: 'orderSeq', keys: ['排序', '顺序', '序号', '排列', 'sort', 'order', 'seq', '#'] },
]

function mapSpecColumn(cellText) {
  const c = String(cellText || '').trim().toLowerCase()
  if (!c) return null
  for (const { col, keys } of SPEC_COLUMN_KEYWORDS) {
    if (keys.some((key) => c.includes(key))) return col
  }
  return null
}

/** 按优先级尝试各种分隔符，返回第一种能切出 ≥2 个非空单元格的切法。 */
function splitSpecRow(line) {
  for (const delimiter of ['\t', '|', '；', ';', '，', ',', /\s{2,}/]) {
    const cells = line.split(delimiter).map((c) => c.trim().replace(/^["']+|["']+$/g, ''))
    if (cells.filter((c) => c !== '').length >= 2) return cells
  }
  return null
}

/** 表头整行缺失时，按列数与末列形态推断各列含义。 */
function inferSpecColumns(cells) {
  const filled = cells.filter((c) => c !== '')
  const numericLast = /^-?\d+(\.\d+)?$/.test(filled[filled.length - 1] ?? '')
  if (filled.length === 2) return ['value', 'meaning']
  if (filled.length === 3) return numericLast ? ['value', 'meaning', 'orderSeq'] : ['value', 'meaning', 'description']
  return ['value', 'meaning', 'description', 'orderSeq']
}

/** 值集头行：从一句话里抠出 lovCode 与可选的中文名。 */
function parseGroupHeader(rawLine) {
  let rest = rawLine.trim().replace(/^[>\s#*•·—－-]+/, '')
  rest = rest.replace(/^[（(]?\d+[.、)）]\s*/, '')
  rest = rest.replace(/^(新增|新建)?值集[:：\s]*/, '')
  const parenName = rest.match(/[（(]([^（）()]*)[）)]/)
  const remainder = rest.replace(/[（(][^（）()]*[）)]/g, ' ')
  const tokens = [...remainder.matchAll(/[A-Za-z][A-Za-z0-9_.\-]*[A-Za-z0-9]|[A-Za-z]{3,}/g)]
    .map((m) => m[0])
    .filter((t) => t.length >= 3)
  if (tokens.length === 0) return null
  const dotted = tokens.filter((t) => /[._\-\d]/.test(t))
  const code = (dotted.length ? dotted : tokens)
    .slice()
    .sort((a, b) => b.length - a.length)[0]
    .toUpperCase()
  // 整行就是一个孤立 token（没有括号名、没有其它文字）时，要求它"像"编码：
  // 含 . _ - 或数字，或足够长——防止把 hello / world 这类普通单词误认成值集。
  const bareTokenLine = !parenName && remainder.replace(/[^\w.\-]/g, '').trim().toUpperCase() === code
    && tokens.length === 1
  if (bareTokenLine && !/[._\-\d]/.test(code) && code.length < 6) return null
  let name = (parenName ? parenName[1] : remainder.replace(code, ' '))
    .replace(/[（）()【】\[\]:：\-—~=，,、]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
  if (!name || name.toUpperCase() === code) name = code
  return { code, name }
}

function parseSpecTable(text) {
  const errors = []
  const trimmed = typeof text === 'string' ? text.trim() : ''
  if (!trimmed) return { specs: [], errors: ['规格文本为空'] }

  // 纯 JSON：单规格对象或规格数组都收。
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      const parsed = JSON.parse(trimmed)
      return { specs: Array.isArray(parsed) ? parsed : [parsed], errors }
    } catch (error) {
      return { specs: [], errors: [`不是合法 JSON，也不像表格文本：${error instanceof Error ? error.message : String(error)}`] }
    }
  }

  const blocks = []
  let current = null
  const lines = trimmed.split(/\r?\n/)

  /** 统一的数据行落库：表头路径、无表头推断路径、手打空格路径共用。 */
  const pushRow = (block, cells, lineNo, line) => {
    const columns = block.columns ?? inferSpecColumns(cells)
    if (!columns.includes('value')) {
      errors.push(`第 ${lineNo} 行：列含义无法识别（已跳过）——${line}`)
      return
    }
    const row = {}
    columns.forEach((col, i) => {
      if (col && cells[i] !== undefined && cells[i] !== '') row[col] = cells[i]
    })
    // 超出表头列数的格子（通常是描述里含分隔符）：并入描述或含义。
    const leftovers = cells.slice(columns.length).filter((c) => c !== '')
    if (leftovers.length) {
      const target = row.description !== undefined ? 'description' : 'meaning'
      row[target] = [row[target], ...leftovers].filter(Boolean).join(' ')
    }
    if (!row.value) {
      errors.push(`第 ${lineNo} 行：缺「值」列（已跳过）——${line}`)
      return
    }
    if (block.values.some((v) => v.value === row.value)) {
      errors.push(`第 ${lineNo} 行：值「${row.value}」在 ${block.lovCode} 里重复出现（仍会写入，注意核对）`)
    }
    if (!row.meaning) row.meaning = row.value
    if (row.orderSeq === undefined || !Number.isFinite(Number(row.orderSeq))) {
      block.seq += 10
      row.orderSeq = block.seq
    }
    block.values.push({
      value: row.value,
      meaning: row.meaning,
      description: row.description || row.meaning,
      orderSeq: Number(row.orderSeq),
    })
  }

  lines.forEach((rawLine, index) => {
    const lineNo = index + 1
    const line = rawLine.replace(/｜/g, '|').trim()
    if (!line) return
    if (/^[-=—－_~*\s.#|]+$/.test(line)) return // 纯分隔/装饰行

    const cells = splitSpecRow(line)

    // 无分隔符的行：① 值集头 → ② 手打的"值 含义 [排序]"两三个词 → ③ 报错并给分隔符指引。
    if (!cells) {
      const header = parseGroupHeader(line)
      if (header) {
        current = { lovCode: header.code, lovName: header.name, values: [], columns: null, seq: 0 }
        blocks.push(current)
        return
      }
      if (current) {
        const tokens = line.split(/\s+/).filter(Boolean)
        if (tokens.length === 2
          || (tokens.length >= 3 && /^-?\d+(\.\d+)?$/.test(tokens[tokens.length - 1]))) {
          pushRow(current, tokens, lineNo, line)
          return
        }
      }
      errors.push(`第 ${lineNo} 行：无法识别（已跳过）——${line}。`
        + (current
          ? '多列请用 Tab、竖线 |、逗号、分号或连续两个以上空格分隔'
          : '值集头写成如「1. HFINS.XXX（名称）」或「HFINS.XXX 名称」'))
      return
    }

    // 有分隔符但还没出现值集头：报错并告诉人怎么补头。
    if (!current) {
      errors.push(`第 ${lineNo} 行：出现在第一个值集头之前（已跳过）——${line}。先写一行值集编码，如「1. HFINS.XXX（名称）」`)
      return
    }

    // 表头行：命中 ≥2 个列名且含「值」与「含义」类关键词才认；空格子（markdown 边框）不告警。
    if (!current.columns && cells.length >= 2) {
      const mapped = cells.map(mapSpecColumn)
      const useful = mapped.filter(Boolean)
      if (useful.includes('value') && useful.includes('meaning')) {
        const unknown = cells.filter((c, i) => mapped[i] === null && c !== '')
        if (unknown.length) errors.push(`第 ${lineNo} 行：表头列「${unknown.join(' / ')}」不认识（该列忽略）`)
        current.columns = mapped
        return
      }
    }

    pushRow(current, cells, lineNo, line)
  })

  const specs = blocks
    .filter((block) => block.values.length > 0)
    .map((block) => ({
      lovCode: block.lovCode,
      lovName: block.lovName,
      lovTypeCode: 'IDP',
      description: block.lovName,
      values: block.values,
    }))
  for (const block of blocks) {
    if (block.values.length === 0) errors.push(`值集 ${block.lovCode} 没有解析到任何值行（已整组跳过）`)
  }
  return { specs, errors }
}

/**
 * 追加值行解析：值集头行可选（出现则可自动认领 lovCode），表头行可选，
 * 分隔符/列名宽松度与 parseSpecTable 相同；输出行供 lov_append.py 使用。
 * @returns {{ rows: object[], errors: string[], lovCode: string|null }}
 */
function parseValueRows(text) {
  const errors = []
  const trimmed = typeof text === 'string' ? text.trim() : ''
  if (!trimmed) return { rows: [], errors: ['追加内容为空'], lovCode: null }

  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      const parsed = JSON.parse(trimmed)
      return { rows: Array.isArray(parsed) ? parsed : [parsed], errors, lovCode: null }
    } catch (error) {
      return { rows: [], errors: [`不是合法 JSON，也不像表格文本：${error instanceof Error ? error.message : String(error)}`], lovCode: null }
    }
  }

  let columns = null
  let lovCode = null
  const rows = []
  for (const rawLine of trimmed.split(/\r?\n/)) {
    const line = rawLine.replace(/｜/g, '|').trim()
    if (!line || /^[-=—－_~*\s.#|]+$/.test(line)) continue

    const cells = splitSpecRow(line)
    if (!cells) {
      const header = parseGroupHeader(line)
      if (header) {
        if (!lovCode) lovCode = header.code
        continue
      }
      errors.push(`无法识别的行（已跳过）：${line}`)
      continue
    }
    if (!columns && cells.length >= 2) {
      const mapped = cells.map(mapSpecColumn)
      const useful = mapped.filter(Boolean)
      if (useful.includes('value') && useful.includes('meaning')) {
        columns = mapped
        continue
      }
    }
    const cols = columns ?? inferSpecColumns(cells)
    const row = {}
    cols.forEach((col, i) => {
      if (col && cells[i] !== undefined && cells[i] !== '') row[col] = cells[i]
    })
    const leftovers = cells.slice(cols.length).filter((c) => c !== '')
    if (leftovers.length) {
      const target = row.description !== undefined ? 'description' : 'meaning'
      row[target] = [row[target], ...leftovers].filter(Boolean).join(' ')
    }
    if (!row.value) {
      errors.push(`缺「值」列（已跳过）：${line}`)
      continue
    }
    if (!row.meaning) row.meaning = row.value
    rows.push(row)
  }
  return { rows, errors, lovCode }
}

/** 退出码语义由技能脚本约定，这里翻译成模型看得懂的结论。 */
function classifyExit(code, { needsSetup = true } = {}) {
  switch (code) {
    case 0: return { status: 'ok', note: '成功（对比无差异，或执行后回读残差为 0）' }
    case 1: return { status: 'failed', note: '失败：看 stderr 与快照里的 report / execute.log' }
    case 2:
      return needsSetup
        ? { status: 'needs-setup', note: '环境未登记或缺凭据：用 hfins_env register 补齐 4 项，不能猜' }
        : { status: 'failed', note: '参数或调用失败：看 stderr' }
    case 3: return { status: 'diff', note: '发现差异（不是错误）：看过报告后再执行' }
    default: return { status: 'failed', note: `未知退出码 ${code}` }
  }
}

function textBlock(value) {
  return [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value, null, 2) }]
}

function clip(text, limit) {
  if (typeof text !== 'string') return ''
  if (text.length <= limit) return text
  return `${text.slice(0, limit)}\n…（已截断，共 ${text.length} 字符）`
}

function tail(text, limit) {
  if (typeof text !== 'string') return ''
  if (text.length <= limit) return text
  return `…（前段已截断，共 ${text.length} 字符）\n${text.slice(-limit)}`
}

let snapshotSeq = 0
/** 快照目录名：时间戳 + 进程内序号，保证同秒两次运行不落进同一个目录。 */
function snapshotStamp(now = new Date()) {
  const p = (n, w = 2) => String(n).padStart(w, '0')
  snapshotSeq += 1
  return `${now.getFullYear()}${p(now.getMonth() + 1)}${p(now.getDate())}-`
    + `${p(now.getHours())}${p(now.getMinutes())}${p(now.getSeconds())}-${p(snapshotSeq, 3)}`
}

export function apply(ctx, config) {
  // Loader 在没有 config 行时传 null（不是 undefined），默认参数兜不住，这里显式归一。
  const cfg = config && typeof config === 'object' ? config : {}
  const pythonPath = typeof cfg.pythonPath === 'string' && cfg.pythonPath.trim()
    ? cfg.pythonPath.trim()
    : (process.env.HFINS_PYTHON || 'python')
  const envFile = typeof cfg.envFile === 'string' && cfg.envFile.trim() ? cfg.envFile.trim() : ''
  const defaultTimeoutSec = Number.isFinite(cfg.timeoutSec) && cfg.timeoutSec > 0 ? cfg.timeoutSec : 180
  const sectionEnabled = cfg.sectionEnabled !== false
  /**
   * token 缓存目录：默认落在用户私有目录，绝不写进插件包或仓库。
   * 会话工作目录里跑脚本时，脚本原本会把缓存放进 cwd/scripts/。
   */
  const tokenDir = typeof cfg.tokenDir === 'string' && cfg.tokenDir.trim()
    ? cfg.tokenDir.trim()
    : join(process.env.DSH_HOME || join(process.env.USERPROFILE || process.env.HOME || '.', '.dsh'), 'hfins-login', 'tokens')
  try {
    mkdirSync(tokenDir, { recursive: true })
  } catch {
    // 建不出目录就让脚本自己按默认路径处理并报错，不在这里吞掉。
  }

  /** python 可执行绝对路径只解析一次；失败时退回配置名，让 spawn 把真实错误报出来。 */
  let pythonExe
  async function resolvePython(signal) {
    if (pythonExe) return pythonExe
    try {
      pythonExe = await ctx.subprocess.resolveExecutable(pythonPath, undefined, signal)
    } catch {
      pythonExe = pythonPath
    }
    return pythonExe
  }

  /**
   * 本次调用的工作目录。脚本把快照写在 `cwd/.tmp/...`，模型随后要靠这个路径
   * 读报告，所以必须与会话目录一致，而不是插件包目录。
   */
  async function sessionCwd(exec) {
    const workingDirectory = ctx.get('workingDirectory')
    if (workingDirectory && exec.agent) {
      try {
        return await workingDirectory.ensure(exec.agent, exec.signal)
      } catch {
        // 目录已失效时退回部署默认目录；脚本自己会报错，不在这里静默改语义。
      }
    }
    const configured = typeof cfg.workdir === 'string' && cfg.workdir.trim() ? cfg.workdir.trim() : ''
    return configured || process.cwd()
  }

  /** 跑一个技能脚本，返回结构化结果。stdin 永远关闭：绝不等待键盘输入。 */
  async function runScript(scriptName, args, { exec, timeoutSec }) {
    const scriptPath = join(SCRIPTS_DIR, scriptName)
    if (!existsSync(scriptPath)) throw new Error(`插件内缺少脚本 ${scriptName}，请重新安装 @local/dsh-hfins-cfg-migration`)
    const exe = await resolvePython(exec.signal)
    const cwd = await sessionCwd(exec)
    const argv = [exe, scriptPath, ...args]
    const budgetSec = Math.max(5, timeoutSec ?? defaultTimeoutSec)

    const controller = new AbortController()
    let timedOut = false
    const forwardAbort = () => controller.abort()
    exec.signal?.addEventListener('abort', forwardAbort, { once: true })
    const timer = setTimeout(() => {
      timedOut = true
      controller.abort()
    }, budgetSec * 1000)

    let handle
    try {
      handle = ctx.subprocess.spawn({
        argv,
        cwd,
        stdio: {
          stdin: 'ignore',
          stdout: { maxBytes: STREAM_MAX_BYTES },
          stderr: { maxBytes: STREAM_MAX_BYTES },
        },
        graceMs: 5000,
        signal: controller.signal,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1', HFINS_TOKEN_DIR: tokenDir },
      })
      const outcome = await handle.done
      const readStream = (reader) => {
        if (!reader) return ''
        try {
          return reader.readFrom(0).text ?? ''
        } catch {
          return ''
        }
      }
      return {
        exitCode: outcome?.exitCode ?? null,
        stdout: readStream(handle.collected?.stdout),
        stderr: readStream(handle.collected?.stderr),
        timedOut,
        cancelled: exec.signal?.aborted === true && !timedOut,
        budgetSec,
      }
    } finally {
      clearTimeout(timer)
      exec.signal?.removeEventListener('abort', forwardAbort)
    }
  }

  /** 读快照产物：路径 + 摘要一起回传，模型据此决定要不要读全文。 */
  function snapshotDigest(dir) {
    const digest = { dir, files: [] }
    if (!dir || !existsSync(dir)) return digest
    try {
      digest.files = readdirSync(dir).sort()
    } catch {
      return digest
    }
    const reportPath = join(dir, 'report.md')
    if (existsSync(reportPath)) {
      try {
        digest.report = { path: reportPath, excerpt: clip(readFileSync(reportPath, 'utf8'), REPORT_CHARS) }
      } catch {
        // 读不到就只留路径，不编造内容。
      }
    }
    const residualPath = join(dir, 'residual_report.md')
    if (existsSync(residualPath)) {
      digest.residual = { path: residualPath, excerpt: clip(readFileSync(residualPath, 'utf8'), REPORT_CHARS) }
    }
    const logPath = join(dir, 'execute.log')
    if (existsSync(logPath)) {
      try {
        const lines = readFileSync(logPath, 'utf8').split(/\r?\n/)
        const failed = lines.filter((line) => /"ok":\s*false|失败|ERROR|FAIL/.test(line))
        digest.executeLog = { path: logPath, lines: lines.length, failedSample: failed.slice(0, 5) }
      } catch {
        // 同上。
      }
    }
    return digest
  }

  /** 工具入参与面板路由入参归一成同一形状（字符串 trim、布尔显式）。 */
  const normalizeMigrateArgs = (raw) => ({
    kind: typeof raw?.kind === 'string' ? raw.kind.trim() : '',
    from: typeof raw?.from === 'string' ? raw.from.trim() : '',
    to: typeof raw?.to === 'string' ? raw.to.trim() : '',
    codes: typeof raw?.codes === 'string' ? raw.codes.trim() : '',
    prefix: typeof raw?.prefix === 'string' ? raw.prefix.trim() : '',
    all: raw?.all === true,
    mode: typeof raw?.mode === 'string' ? raw.mode.trim() : '',
    spec: typeof raw?.spec === 'string' ? raw.spec.trim() : '',
    specJson: typeof raw?.specJson === 'string' ? raw.specJson : '',
    specText: typeof raw?.specText === 'string' ? raw.specText : '',
    rowsText: typeof raw?.rowsText === 'string' ? raw.rowsText : '',
    deleteExtras: raw?.deleteExtras === true,
    lov: typeof raw?.lov === 'string' ? raw.lov.trim() : '',
    withViews: raw?.withViews === true,
    pauseAfter: raw?.pauseAfter === true,
    setValue: typeof raw?.setValue === 'string' ? raw.setValue.trim() : '',
    org: typeof raw?.org === 'string' ? raw.org.trim() : '',
    site: raw?.site === true,
    insecure: raw?.insecure === true,
  })

  /**
   * 构建一次迁移的完整命令。工具（hfins_migrate）与面板路由共用这里，
   * 保证"不猜范围 / 不带 confirm 不写 / 快照必留档"只有一份实现。
   * @returns {{ kind: string, spec: object, argv: string[], snapDir: string, scope: object }}
   */
  function buildMigrateRun(a, { apply, cwd }) {
    const kind = a.kind
    const spec = OBJECTS[kind]
    if (!spec) throw new Error(`kind 必须是 ${Object.keys(OBJECTS).join(' / ')}`)

    const isParamSetValue = kind === 'param' && a.setValue.length > 0
    const isLovAppend = kind === 'lov-append'
    if (spec.needsSpec) {
      if (!a.to) throw new Error('lov-spec: 需要 to（目标环境）')
      if (!a.spec && !a.specJson) throw new Error('lov-spec: 需要 spec（规格 JSON：面板粘贴内容，或工具给文件路径）')
    } else if (spec.needsRows) {
      if (!a.to) throw new Error('追加值: 需要 to（目标环境）')
      if (!a.rowsText && !a.specText) throw new Error('追加值: 需要追加内容（表格文本或 JSON）')
    } else if (isParamSetValue) {
      if (!a.to) throw new Error('param setValue: 需要 to（设值环境）')
    } else if (!a.from || !a.to) {
      throw new Error(`${kind}: 需要 from 与 to`)
    }

    const snapRoot = isParamSetValue ? 'param-set-value' : spec.snapRoot
    const snapDir = join(cwd, '.tmp', snapRoot, snapshotStamp())
    const argv = []
    let appendLov = a.lov
    let appendRowsCount = 0

    if (spec.needsSpec) {
      let specPath = ''
      if (a.specJson) {
        try {
          JSON.parse(a.specJson)
        } catch (error) {
          throw new Error(`lov-spec: 规格不是合法 JSON：${error instanceof Error ? error.message : String(error)}`)
        }
        specPath = join(cwd, '.tmp', 'hfins-spec', `${snapshotStamp()}.json`)
        mkdirSync(dirname(specPath), { recursive: true })
        writeFileSync(specPath, a.specJson, 'utf8')
      } else {
        specPath = isAbsolute(a.spec) ? a.spec : resolvePath(cwd, a.spec)
        if (!existsSync(specPath)) throw new Error(`lov-spec: 规格文件不存在：${specPath}`)
      }
      argv.push('--env', a.to, '--spec', specPath)
      if (a.deleteExtras) argv.push('--delete-extras')
      if (apply) argv.push('--yes')
      if (a.org) argv.push('--org', a.org)
      if (a.site) argv.push('--site')
    } else if (spec.needsRows) {
      const rowsSource = a.rowsText || a.specText
      if (!rowsSource) throw new Error('追加值: 需要追加内容（表格文本或 JSON）')
      const parsed = parseValueRows(rowsSource)
      const lov = a.lov || parsed.lovCode || ''
      if (!lov) throw new Error('追加值: 需要目标值集编码（lov）；粘贴内容带「编码（名称）」头行时可以自动识别')
      if (!parsed.rows.length) {
        throw new Error(`追加值: 没有解析到任何值行${parsed.errors.length ? '：' + parsed.errors.join('；') : ''}`)
      }
      const rowsPath = join(cwd, '.tmp', 'hfins-rows', `${snapshotStamp()}.json`)
      mkdirSync(dirname(rowsPath), { recursive: true })
      writeFileSync(rowsPath, JSON.stringify(parsed.rows, null, 1), 'utf8')
      appendLov = lov
      appendRowsCount = parsed.rows.length
      argv.push('--env', a.to, '--lov', lov, '--rows-file', rowsPath)
      if (apply) argv.push('--yes')
      if (a.org) argv.push('--org', a.org)
      if (a.site) argv.push('--site')
    } else if (isParamSetValue) {
      argv.push('--to', a.to, '--set-value', a.setValue)
      if (apply) argv.push('--yes')
      if (a.org) argv.push('--org', a.org)
    } else {
      argv.push('--from', a.from, '--to', a.to)
      if (a.all && !spec.supportsAll) throw new Error(`${kind}: 不支持全量迁移，用 codes 或 prefix 圈范围`)
      if (!a.codes && !a.prefix && !a.all) {
        throw new Error(`${kind}: 必须用 codes / prefix 圈范围（lov 也可以用 all），不提供默认全量`)
      }
      if (a.codes) argv.push('--codes', a.codes)
      if (a.prefix) argv.push('--prefix', a.prefix)
      if (a.all) argv.push('--all')

      if (spec.needsMode) {
        const mode = a.mode || (apply ? 'upsert' : 'dry')
        if (!spec.modes.includes(mode)) throw new Error(`${kind}: mode 只接受 ${spec.modes.join(' / ')}`)
        if (kind === 'lov') argv.push('--mode', mode)
        else if (mode === 'align') argv.push('--mode', 'align')
      }
      if (apply) argv.push('--yes')
      if (kind === 'lov' && a.withViews) argv.push('--with-views')
      if (kind === 'job' && a.pauseAfter) argv.push('--pause-after')
      if (a.org) argv.push('--org', a.org)
      if (a.site) argv.push('--site')
    }

    argv.push('--snap-dir', snapDir, '--no-input')
    if (a.insecure) argv.push('--insecure')
    if (envFile) argv.push('--config', envFile)

    const scope = spec.needsSpec
      ? { env: a.to, spec: a.spec || '(面板粘贴的规格 JSON)', deleteExtras: a.deleteExtras }
      : isLovAppend
        ? { env: a.to, lov: appendLov, rows: appendRowsCount }
        : isParamSetValue
          ? { env: a.to, setValue: a.setValue }
          : { from: a.from, to: a.to, codes: a.codes || null, prefix: a.prefix || null, all: a.all }

    return { kind, spec, argv, snapDir, scope }
  }

  const tools = ctx.get('tools')
  if (!tools) {
    ctx.logger?.warn?.('hfins-cfg-migration: ctx.tools 不可用，插件不注册任何工具')
    return
  }

  const register = (definition) => {
    ctx.effect(() => tools.register(definition))
  }

  // ---------------------------------------------------------------- hfins_env

  register({
    name: 'hfins_env',
    description:
      'HFINS 环境登记与连通性：列出已登记/待登记环境、登记新环境（地址 + 账号密码）、校验缓存 token、'
      + '跑离线自检、或直接调一个平台接口。凭据只写进本地登记文件，不进技能、不进仓库、不回显。'
      + 'used for 配好环境、看有哪些环境可用、token 还能不能用、探一个接口看真实路径。',
    parameters: {
      type: 'object',
      properties: {
        action: {
          type: 'string',
          enum: ['list', 'register', 'check', 'selftest', 'call'],
          description: 'list 看环境清单；register 登记（登录成功后写本地登记文件）；check 验缓存 token；'
            + 'selftest 跑离线自检（不联网）；call 直调平台接口。',
        },
        env: { type: 'string', description: '环境名，如 uat / dev / prod（自定义新名字也可以）。register 与 call 必填。' },
        apiBase: { type: 'string', description: 'register 必填：API Base，含网关前缀，如 http://<服务器地址>/gtw。' },
        host: { type: 'string', description: 'register 可选：前台地址（表单登录用），省略视为同 apiBase。' },
        username: { type: 'string', description: 'register 必填：账号。' },
        password: { type: 'string', description: 'register 必填：密码，只落本地登记文件。' },
        method: {
          type: 'string',
          enum: ['auto', 'oauth', 'form'],
          description: '登录方式；省略按环境形状自动回退（OAuth 密码授权 → 表单登录）。',
        },
        force: { type: 'boolean', description: '忽略缓存强制重登。' },
        httpMethod: {
          type: 'string',
          enum: ['GET', 'POST', 'PUT', 'DELETE', 'PATCH'],
          description: 'call 必填：HTTP 方法。',
        },
        path: {
          type: 'string',
          description: 'call 必填：接口路径，相对 API Base（如 /hpfm/v1/0/lov-headers?page=0&size=1），也可给绝对 URL。',
        },
        body: { type: 'string', description: 'call 可选：JSON 请求体（内联字符串），写操作时用。' },
        insecure: { type: 'boolean', description: '跳过 TLS 校验，仅内网自签证书环境才设。' },
      },
      additionalProperties: false,
    },
    output: { schema: { type: 'object' }, render: (_args, value) => textBlock(value) },
    async execute(args, exec) {
      const action = args?.action ?? 'list'
      const env = typeof args?.env === 'string' ? args.env.trim() : ''
      const withConfig = envFile ? ['--config', envFile] : []

      if (action === 'selftest') {
        const result = await runScript('hfins_token.py', ['--selftest'], { exec, timeoutSec: 120 })
        return {
          action,
          exitCode: result.exitCode,
          ...classifyExit(result.exitCode),
          stdout: clip(result.stdout, EXCERPT_CHARS),
          stderr: clip(result.stderr, EXCERPT_CHARS),
        }
      }

      if (action === 'list') {
        const result = await runScript('hfins_token.py', ['--list', ...withConfig], { exec })
        return {
          action,
          exitCode: result.exitCode,
          note: '“待登记”的环境还没有地址账密：用 action=register 补齐 4 项。',
          stdout: clip(result.stdout, EXCERPT_CHARS),
          stderr: clip(result.stderr, EXCERPT_CHARS),
        }
      }

      if (!env) throw new Error(`hfins_env ${action}: 需要 env`)

      if (action === 'register') {
        const missing = ['apiBase', 'username', 'password']
          .filter((key) => !(typeof args?.[key] === 'string' && args[key].trim()))
        if (missing.length) {
          throw new Error(`hfins_env register 缺参数：${missing.join('、')}（地址与账密必须由人给，不能猜）`)
        }
        const argv = [
          '--env', env,
          '--base', String(args.apiBase).trim(),
          '--user', String(args.username).trim(),
          '--pass', String(args.password),
          '--no-input', ...withConfig,
        ]
        if (typeof args.host === 'string' && args.host.trim()) argv.push('--host', args.host.trim())
        if (args.method) argv.push('--method', String(args.method))
        if (args.force) argv.push('--force')
        const result = await runScript('hfins_token.py', argv, { exec })
        // argv 里含密码：只回传脚本输出，永不回传命令行。
        return {
          action,
          env,
          exitCode: result.exitCode,
          ...classifyExit(result.exitCode),
          stdout: clip(result.stdout, EXCERPT_CHARS),
          stderr: clip(result.stderr, EXCERPT_CHARS),
        }
      }

      if (action === 'check') {
        const argv = ['--env', env, '--check', '--no-input', ...withConfig]
        if (args?.force) argv.push('--force')
        if (args?.insecure) argv.push('--insecure')
        const result = await runScript('hfins_token.py', argv, { exec })
        return {
          action,
          env,
          exitCode: result.exitCode,
          ...classifyExit(result.exitCode),
          stdout: clip(result.stdout, EXCERPT_CHARS),
          stderr: clip(result.stderr, EXCERPT_CHARS),
        }
      }

      // call：直调一个接口，用来看真实路径 / 字段 / 权限。
      const httpMethod = String(args?.httpMethod ?? 'GET').toUpperCase()
      const apiPath = typeof args?.path === 'string' ? args.path.trim() : ''
      if (!apiPath) throw new Error('hfins_env call: 需要 path')
      // hfins_call.py 没有 --no-input（它本身不交互，环境缺凭据直接退 2）。
      const argv = ['--env', env, httpMethod, apiPath, ...withConfig]

      let bodyFile = ''
      if (typeof args?.body === 'string' && args.body.trim()) {
        const cwd = await sessionCwd(exec)
        bodyFile = join(cwd, '.tmp', 'hfins-body', `${snapshotStamp()}.json`)
        mkdirSync(dirname(bodyFile), { recursive: true })
        writeFileSync(bodyFile, args.body, 'utf8')
        argv.push('--body-file', bodyFile)
      }
      if (args?.insecure) argv.push('--insecure')

      const result = await runScript('hfins_call.py', argv, { exec })
      return {
        action,
        env,
        request: `${httpMethod} ${apiPath}`,
        exitCode: result.exitCode,
        ...classifyExit(result.exitCode),
        ...bodyFile ? { bodyFile } : {},
        stdout: clip(result.stdout, EXCERPT_CHARS),
        stderr: clip(result.stderr, EXCERPT_CHARS),
      }
    },
  })

  // ------------------------------------------------------------ hfins_migrate

  register({
    name: 'hfins_migrate',
    description:
      'HFINS 配置对象跨环境迁移：拉源/目标 → 按业务编码对比 → dry-run 差异清单 → 确认后执行 → 回读验证残差 → 快照留档。'
      + 'kind：lov 值集、lov-spec 按列表配置独立值集（新建或更新，可勾选替换）、lov-append 为已有值集追加新值（只加不改）、job 调度任务、'
      + 'param 系统参数定义、imp 导入模板、evt 事件规则、code 编码规则。'
      + '不带 confirm 只做 dry-run，不写目标环境。走完 dry-run 看过报告再 apply，残差为 0 才算完成。'
      + 'used for 把一个环境配好的配置搬到另一个环境、两环境配置漂移要对齐、只想要一份差异报告。',
    parameters: {
      type: 'object',
      properties: {
        action: {
          type: 'string',
          enum: ['dry-run', 'apply', 'selftest'],
          description: 'dry-run 只看差异（不写任何数据）；apply 执行写操作（必须同时给 confirm:true）；'
            + 'selftest 离线自检插件内全部脚本（不联网）。',
        },
        kind: { type: 'string', enum: Object.keys(OBJECTS), description: '配置对象类型；action=selftest 时忽略。' },
        from: { type: 'string', description: '源环境名（先用 hfins_env 登记）；lov-spec 不需要，param 的 setValue 也不需要。' },
        to: { type: 'string', description: '目标环境名；lov-spec 与 param 的 setValue 时即操作环境。' },
        codes: {
          type: 'string',
          description: '要迁的业务编码，逗号分隔（如 RA.PAY_TYPE,RA.SOURCE）。范围必须显式圈，不支持默认全量。',
        },
        prefix: { type: 'string', description: '按编码前缀圈范围，逗号分隔（如 RA.,HFINS.）。' },
        all: {
          type: 'boolean',
          description: '仅 kind=lov：迁源环境全部值集。谨慎使用，先看 dry 报告。',
        },
        mode: {
          type: 'string',
          enum: ['dry', 'upsert', 'align'],
          description: '冲突处理方式。upsert 只增改（默认）；align 还会删目标多余的下级行。'
            + 'imp / evt / code 只接受 upsert 与 align。删除行数必须先人工确认。',
        },
        spec: { type: 'string', description: 'kind=lov-spec 必填：规格 JSON 文件路径（绝对路径，或相对会话目录）。' },
        lov: { type: 'string', description: 'kind=lov-append 必填：目标值集编码 lovCode（值集需已存在）。' },
        deleteExtras: {
          type: 'boolean',
          description: 'kind=lov-spec 可选（替换模式）：删除目标环境中不在新列表里的既有值。'
            + '破坏性操作——dry 报告会列出删除清单，必须看过再执行。',
        },
        rowsText: {
          type: 'string',
          description: 'kind=lov-append 必填：追加值内容，表格文本（值|含义|描述|排序，格式自适应）或 JSON 数组。'
            + '只追加新值：已存在的跳过，头与既有值不动，排序省略时自动接续。',
        },
        confirm: {
          type: 'boolean',
          description: 'action=apply 必须为 true，表示已看过 dry-run 报告并同意写入目标环境。',
        },
        withViews: { type: 'boolean', description: 'kind=lov：是否连值集视图一起迁。' },
        pauseAfter: {
          type: 'boolean',
          description: 'kind=job：迁完自动停用带 cron 且在跑的任务（否则迁过去到点就跑），上线窗口再启用。',
        },
        setValue: {
          type: 'string',
          description: 'kind=param：显式设值，格式 CODE[@LEVEL[:levelValue]]=VALUE。'
            + '参数值从不随定义迁移，只有人拍板的值才这样写；此模式只需 to，不需要 from。',
        },
        org: { type: 'string', description: 'organizationId（租户级路径段），默认 0。' },
        site: { type: 'boolean', description: '站点级部署（URL 无组织段）。' },
        insecure: { type: 'boolean', description: '跳过 TLS 校验，仅内网自签证书环境才设。' },
      },
      additionalProperties: false,
    },
    output: { schema: { type: 'object' }, render: (_args, value) => textBlock(value) },
    async execute(args, exec) {
      const action = args?.action ?? 'dry-run'

      if (action === 'selftest') {
        const results = []
        for (const script of SELFTEST_SCRIPTS) {
          const result = await runScript(script, ['--selftest'], { exec, timeoutSec: 180 })
          results.push({
            script,
            exitCode: result.exitCode,
            ok: result.exitCode === 0,
            out: clip((result.stdout || result.stderr || '').trim(), 400),
          })
        }
        const failed = results.filter((r) => !r.ok)
        return {
          action,
          ok: failed.length === 0,
          passed: results.length - failed.length,
          total: results.length,
          failed,
        }
      }

      const apply = action === 'apply'
      if (apply && args?.confirm !== true) {
        throw new Error('hfins_migrate: 写操作需要 confirm:true。先 action=dry-run 看 report，确认后再 apply。')
      }

      const cwd = await sessionCwd(exec)
      const plan = buildMigrateRun(normalizeMigrateArgs(args), { apply, cwd })
      const timeoutSec = apply ? Math.max(defaultTimeoutSec, 900) : Math.max(defaultTimeoutSec, 600)
      const result = await runScript(plan.spec.script, plan.argv, { exec, timeoutSec })
      const digest = snapshotDigest(plan.snapDir)

      return {
        action,
        kind: plan.kind,
        object: plan.spec.label,
        scope: plan.scope,
        wrote: apply,
        exitCode: result.exitCode,
        ...classifyExit(result.exitCode),
        ...result.timedOut ? { timedOut: true, hint: `超过 ${timeoutSec}s 被终止：看快照里有没有半截产物，重跑是幂等的` } : {},
        ...result.cancelled ? { cancelled: true } : {},
        discipline: apply
          ? ['已写目标环境：残差必须为 0 才算完；非 0 就说明差在哪，不许写“基本成功”。']
          : ['dry-run 未写任何数据。看过 report 后再用 action=apply + confirm:true 执行。'],
        snapshot: digest,
        stdout: tail(result.stdout, EXCERPT_CHARS),
        stderr: clip(result.stderr, EXCERPT_CHARS),
      }
    },
  })

  // ------------------------------------------------------------- hfins_report

  register({
    name: 'hfins_report',
    description:
      '读 HFINS 迁移快照：列出某类对象的历次运行，或读某次运行的 report.md / residual_report.md / execute.log 原文（分页）。'
      + 'used for 看上次迁移到底改了什么、残差差在哪、哪个写操作失败了。',
    parameters: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: ['list', 'read'], description: 'list 列快照（新到旧）；read 读某个快照里的文件。' },
        kind: { type: 'string', enum: Object.keys(OBJECTS), description: '对象类型，决定快照子目录；省略则列全部。' },
        snapshot: { type: 'string', description: 'action=read 必填：快照目录（绝对路径，或直接用 list 返回的 dir）。' },
        file: {
          type: 'string',
          description: 'action=read 可选：report.md（默认）/ residual_report.md / execute.log / plan.json / target_after.json。',
        },
        offset: { type: 'number', description: 'action=read 起始行，从 1 开始，默认 1。' },
        limit: { type: 'number', description: 'action=read 读多少行，默认 120，上限 500。' },
      },
      additionalProperties: false,
    },
    output: { schema: { type: 'object' }, render: (_args, value) => textBlock(value) },
    async execute(args, exec) {
      const action = args?.action ?? 'list'
      const cwd = await sessionCwd(exec)

      if (action === 'list') {
        const rows = []
        for (const [key, spec] of Object.entries(OBJECTS)) {
          if (args?.kind && args.kind !== key) continue
          const roots = key === 'param' ? [spec.snapRoot, 'param-set-value'] : [spec.snapRoot]
          for (const root of roots) {
            const dir = join(cwd, '.tmp', root)
            if (!existsSync(dir)) continue
            let entries = []
            try {
              entries = readdirSync(dir).filter((entry) => {
                try {
                  return statSync(join(dir, entry)).isDirectory()
                } catch {
                  return false
                }
              })
            } catch {
              continue
            }
            for (const entry of entries.sort().reverse().slice(0, 20)) {
              const full = join(dir, entry)
              rows.push({
                kind: key,
                snapshot: entry,
                dir: full,
                hasReport: existsSync(join(full, 'report.md')),
                hasResidual: existsSync(join(full, 'residual_report.md')),
                hasLog: existsSync(join(full, 'execute.log')),
              })
            }
          }
        }
        return {
          action,
          cwd,
          note: `快照按 .tmp/<对象>-migration/<时间戳> 存放；每对象最多列最近 20 次，共 ${rows.length} 条。`,
          snapshots: rows,
        }
      }

      const snapshot = typeof args?.snapshot === 'string' ? args.snapshot.trim() : ''
      if (!snapshot) throw new Error('hfins_report read: 需要 snapshot（先用 action=list 取 dir）')
      const dir = isAbsolute(snapshot) ? snapshot : resolvePath(cwd, snapshot)
      if (!existsSync(dir)) throw new Error(`hfins_report read: 快照目录不存在：${dir}`)

      const file = typeof args?.file === 'string' && args.file.trim() ? args.file.trim() : 'report.md'
      const target = join(dir, file)
      if (!existsSync(target)) {
        throw new Error(`hfins_report read: 快照里没有 ${file}；现有文件：${readdirSync(dir).join(', ')}`)
      }

      const lines = readFileSync(target, 'utf8').split(/\r?\n/)
      const offset = Math.max(1, Math.min(Number(args?.offset) || 1, Math.max(1, lines.length)))
      const limit = Math.max(1, Math.min(Number(args?.limit) || 120, 500))
      const slice = lines.slice(offset - 1, offset - 1 + limit)
      return {
        action,
        path: target,
        file,
        totalLines: lines.length,
        offset,
        limit,
        truncated: offset - 1 + slice.length < lines.length,
        content: slice.map((line, index) => `${offset + index}\t${line}`).join('\n'),
      }
    },
  })

  // -------------------------------------------------------------- hfins_guide

  register({
    name: 'hfins_guide',
    description:
      '按需加载 HFINS 配置迁移技能的参考文档：overview 总览与铁律、playbook 五步剧本、api 接口权威清单、troubleshooting 排错表。'
      + '先给 query 按关键词查命中行，比整篇通读省上下文。'
      + 'used for 第一次迁移前对齐流程、接口对不上要查真实路径、卡住要按症状查根因。',
    parameters: {
      type: 'object',
      properties: {
        topic: {
          type: 'string',
          enum: Object.keys(GUIDE_FILES),
          description: 'overview 总览（默认）/ playbook 五步剧本 / api 接口清单 / troubleshooting 排错表。',
        },
        query: { type: 'string', description: '关键词：命中行连同上下文返回，替代整篇通读。' },
        offset: { type: 'number', description: '不传 query 时从第几行开始读，默认 1。' },
        limit: { type: 'number', description: '不传 query 时读多少行，默认 200，上限 600。' },
      },
      additionalProperties: false,
    },
    output: { schema: { type: 'object' }, render: (_args, value) => textBlock(value) },
    async execute(args) {
      const topic = String(args?.topic ?? 'overview')
      const entry = GUIDE_FILES[topic]
      if (!entry) throw new Error(`hfins_guide: topic 必须是 ${Object.keys(GUIDE_FILES).join(' / ')}`)
      const lines = readFileSync(entry.file, 'utf8').split(/\r?\n/)

      const query = typeof args?.query === 'string' ? args.query.trim() : ''
      if (query) {
        const needle = query.toLowerCase()
        const hits = []
        for (let index = 0; index < lines.length; index += 1) {
          if (lines[index].toLowerCase().includes(needle)) {
            hits.push(index)
            if (hits.length >= 20) break
          }
        }
        const matches = hits.map((index) => {
          const from = Math.max(0, index - 2)
          const to = Math.min(lines.length, index + 3)
          return lines.slice(from, to).map((line, offset) => `${from + offset + 1}\t${line}`).join('\n')
        })
        return {
          topic,
          path: entry.file,
          query,
          hitCount: hits.length,
          ...hits.length === 0 ? { note: '没有命中：换个关键词，或去掉 query 直接分页读。' } : {},
          matches,
        }
      }

      const offset = Math.max(1, Math.min(Number(args?.offset) || 1, Math.max(1, lines.length)))
      const limit = Math.max(1, Math.min(Number(args?.limit) || 200, 600))
      const slice = lines.slice(offset - 1, offset - 1 + limit)
      return {
        topic,
        path: entry.file,
        label: entry.label,
        totalLines: lines.length,
        offset,
        limit,
        truncated: offset - 1 + slice.length < lines.length,
        content: slice.map((line, index) => `${offset + index}\t${line}`).join('\n'),
      }
    },
  })

  // ------------------------------------------------------- 侧边栏环境面板路由
  //
  // 浏览器面板（client.js）通过这些同源路由登记/验证/删除环境。
  // 全部写操作都委托 hfins_token.py：登录成功才写登记文件，UI 与工具链同语义。
  // auth:'required' 由宿主 webserver 校验；0.2.2 旧宿主再用 legacyAdmission 兜底。

  const replyJson = (res, statusCode, payload) => {
    const body = JSON.stringify(payload)
    res.writeHead(statusCode, {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      'Content-Length': Buffer.byteLength(body),
    })
    res.end(body)
  }

  const readBody = async (req) => {
    const chunks = []
    let size = 0
    for await (const chunk of req) {
      size += chunk.length
      if (size > 64 * 1024) throw new Error('请求体超过 64KB 上限')
      chunks.push(chunk)
    }
    const raw = Buffer.concat(chunks).toString('utf8')
    if (!raw) return {}
    try {
      return JSON.parse(raw)
    } catch {
      throw new Error('请求体不是合法 JSON')
    }
  }

  /**
   * 旧宿主（DSH 0.2.2 及以前）没有 webserver/authorize，补一道 fail-closed 兜底。
   * 走 `ctx.reflect.get` 而不是 `ctx.get`：connection 未 inject 时 getter 会抛
   * "without inject"，绝不能让它把整条路由打成 HTTP 500。
   */
  const legacyAdmission = async (req) => {
    let connection
    try {
      connection = ctx.reflect?.get('connection', false)
    } catch {
      return undefined
    }
    if (!connection) return undefined
    try {
      const legacy = connection.requestRejection
      if (typeof legacy !== 'function') return undefined
      const rejection = await legacy.call(connection, req)
      return typeof rejection === 'number' ? rejection : undefined
    } catch {
      return undefined
    }
  }

  /** 面板使用的登记文件：envFile 配置 > $HFINS_ENVS_FILE > 用户目录（与工具链共用）。 */
  const userHome = process.env.USERPROFILE || process.env.HOME || '.'
  const panelConfigPath = () => envFile
    || (process.env.HFINS_ENVS_FILE ? process.env.HFINS_ENVS_FILE : join(userHome, '.dsh', 'hfins-login', 'envs.local.json'))

  const maskUser = (value) => {
    if (!value) return '—'
    return value.length > 4 ? `${value.slice(0, 3)}…` : value
  }

  const readEnvConfig = () => {
    const path = panelConfigPath()
    try {
      const text = readFileSync(path, 'utf8').replace(/^\uFEFF/, '')
      const data = JSON.parse(text)
      const entries = data && typeof data === 'object' && data.environments && typeof data.environments === 'object'
        ? data.environments
        : {}
      return { path, entries }
    } catch {
      // 文件不存在/损坏：按空配置处理（与脚本 load_config 语义一致）。
      return { path, entries: {} }
    }
  }

  const listEnvs = () => {
    const { path, entries } = readEnvConfig()
    const environments = Object.entries(entries).map(([env, entry]) => ({
      env,
      label: typeof entry.label === 'string' ? entry.label : '',
      apiBase: typeof entry.api_base === 'string' ? entry.api_base : '',
      host: typeof entry.host === 'string' ? entry.host : '',
      username: maskUser(typeof entry.username === 'string' ? entry.username : ''),
      method: typeof entry.method === 'string' && entry.method ? entry.method : 'auto',
      configured: Boolean(entry.api_base && entry.username && entry.password),
    }))
    environments.sort((a, b) => a.env.localeCompare(b.env))
    return { environments, configPath: path }
  }

  const routeRun = async (scriptName, argv) => {
    const result = await runScript(scriptName, argv, { exec: {}, timeoutSec: 120 })
    return {
      ok: result.exitCode === 0,
      exitCode: result.exitCode,
      output: clip((result.stdout || result.stderr || '').trim(), EXCERPT_CHARS),
    }
  }

  const registerEnvFromRoute = async (body) => {
    const env = typeof body?.env === 'string' ? body.env.trim() : ''
    const apiBase = typeof body?.apiBase === 'string' ? body.apiBase.trim() : ''
    const username = typeof body?.username === 'string' ? body.username.trim() : ''
    const password = typeof body?.password === 'string' ? body.password : ''
    if (!env || !apiBase || !username || !password) {
      throw new Error('登记需要 env / apiBase / username / password 四项，不能猜')
    }
    const argv = ['--env', env, '--base', apiBase, '--user', username, '--pass', password,
      '--no-input', '--config', panelConfigPath()]
    const host = typeof body?.host === 'string' ? body.host.trim() : ''
    if (host) argv.push('--host', host)
    if (typeof body?.method === 'string' && ['auto', 'oauth', 'form'].includes(body.method)) {
      argv.push('--method', body.method)
    }
    // argv 含密码：结果只回传脚本输出（脚本自身已把 token 打码）。
    return routeRun('hfins_token.py', argv)
  }

  const checkEnvFromRoute = async (body) => {
    const env = typeof body?.env === 'string' ? body.env.trim() : ''
    if (!env) throw new Error('check 需要 env')
    const argv = ['--env', env, '--check', '--no-input', '--config', panelConfigPath()]
    if (body?.force) argv.push('--force')
    return routeRun('hfins_token.py', argv)
  }

  const forgetEnvFromRoute = async (env) => {
    const name = typeof env === 'string' ? env.trim() : ''
    if (!name) throw new Error('delete 需要 env 查询参数')
    const result = await routeRun('hfins_token.py', ['--forget', name, '--config', panelConfigPath()])
    return { ok: true, message: result.output || `已处理 ${name}`, exitCode: result.exitCode }
  }

  /** 面板登记文件的完整读写：保留 _readme 等其它顶层字段，只在 environments 里动刀。 */
  const loadFullEnvConfig = () => {
    const path = panelConfigPath()
    let data = {}
    try {
      data = JSON.parse(readFileSync(path, 'utf8').replace(/^\uFEFF/, ''))
      if (!data || typeof data !== 'object') data = {}
    } catch {
      // 文件不存在/损坏：按空配置处理（与脚本 load_config 语义一致）。
      data = {}
    }
    if (!data.environments || typeof data.environments !== 'object') data.environments = {}
    return { path, data }
  }

  /** 重命名环境：改键名、label 跟随、token 缓存文件一并迁移（同后端，无需重新登录）。 */
  const renameEnvFromRoute = async (body) => {
    const from = typeof body?.from === 'string' ? body.from.trim() : ''
    const to = typeof body?.to === 'string' ? body.to.trim() : ''
    if (!from || !to) throw new Error('rename 需要 from 与 to')
    if (/[\\/:*?"<>|]/.test(to) || to.startsWith('-')) {
      throw new Error('新环境名含有不适合做文件名的字符（\\ / : * ? 等），换一个名字')
    }
    const { path, data } = loadFullEnvConfig()
    const entries = data.environments
    const keys = Object.keys(entries)
    if (!keys.includes(from)) throw new Error(`环境 ${from} 不存在`)
    if (keys.some((n) => n.toLowerCase() === to.toLowerCase())) {
      throw new Error(`环境名 ${to} 已被占用（忽略大小写）`)
    }
    const entry = entries[from]
    delete entries[from]
    entries[to] = entry
    if (!entry.label || entry.label === from) entry.label = to

    let tokenMoved = false
    if (typeof entry.token_file === 'string' && entry.token_file) {
      const newTokenFile = `${to}_token.json`
      if (newTokenFile !== entry.token_file) {
        const oldCache = join(tokenDir, entry.token_file)
        const newCache = join(tokenDir, newTokenFile)
        try {
          if (existsSync(oldCache) && !existsSync(newCache)) {
            renameSync(oldCache, newCache)
            tokenMoved = true
          }
        } catch {
          // 缓存迁移失败无所谓：下次使用按新名字重新登录即可。
        }
        entry.token_file = newTokenFile
      }
    }

    try {
      writeFileSync(path, JSON.stringify(data, null, 2), 'utf8')
    } catch (error) {
      throw new Error(`登记文件写入失败：${error instanceof Error ? error.message : String(error)}`)
    }
    return {
      ok: true,
      from,
      to,
      tokenMoved,
      message: `已把 ${from} 重命名为 ${to}${tokenMoved ? '（token 缓存一并迁移，无需重新登录）' : ''}`,
    }
  }

  // ---- 迁移路由（面板「迁移」tab 用）：与 hfins_migrate 工具共用 buildMigrateRun，门禁只有一份 ----

  /** 面板触发的运行没有会话目录，快照统一落在部署工作目录的 .tmp 下。 */
  const routeCwd = () => sessionCwd({})

  const MIGRATE_SNAPSHOT_FILES = new Set([
    'report.md', 'residual_report.md', 'execute.log', 'plan.json',
    'target_after.json', 'source.json', 'target_before.json',
  ])

  const migrateMeta = async () => {
    const cwd = await routeCwd()
    const { environments, configPath } = listEnvs()
    return {
      kinds: Object.entries(OBJECTS).map(([key, s]) => ({
        key,
        label: s.label,
        modes: s.needsMode ? s.modes : null,
        keyName: s.keyName,
        supportsAll: Boolean(s.supportsAll),
        needsSpec: Boolean(s.needsSpec),
        needsRows: Boolean(s.needsRows),
        supportsDelete: Boolean(s.supportsDelete),
      })),
      environments,
      configPath,
      snapshotRoot: join(cwd, '.tmp'),
    }
  }

  const runMigrateRoute = async (body) => {
    const apply = body?.confirm === true
    const cwd = await routeCwd()
    const a = normalizeMigrateArgs(body)

    // 值集规格落地：面板粘贴的表格文本（或 JSON）可能一次包含多个值集，
    // 拆成一次一脚本地跑，结果按 lovCode 聚合返回。单规格与旧行为完全一致。
    if (a.kind === 'lov-spec' && a.specText && !a.specJson) {
      const { specs, errors } = parseSpecTable(a.specText)
      if (specs.length === 0) {
        throw new Error(`没有从规格文本里解析出任何值集：${errors.join('；') || '文本格式不认识'}`)
      }
      const runs = []
      for (const spec of specs) {
        const plan = buildMigrateRun({ ...a, specText: '', specJson: JSON.stringify(spec) }, { apply, cwd })
        const timeoutSec = apply ? Math.max(defaultTimeoutSec, 900) : Math.max(defaultTimeoutSec, 600)
        const result = await runScript(plan.spec.script, plan.argv, { exec: {}, timeoutSec })
        runs.push({
          lovCode: spec.lovCode,
          wrote: apply,
          exitCode: result.exitCode,
          ...classifyExit(result.exitCode),
          ...result.timedOut ? { timedOut: true, hint: `超过 ${timeoutSec}s 被终止：重跑是幂等的` } : {},
          output: tail(result.stdout, EXCERPT_CHARS),
          stderr: clip(result.stderr, EXCERPT_CHARS),
          snapshot: snapshotDigest(plan.snapDir),
        })
      }
      const failed = runs.filter((r) => r.exitCode !== 0)
      return {
        wrote: apply,
        multi: true,
        total: runs.length,
        parsed: runs.length,
        warnings: errors.length ? errors : undefined,
        allOk: failed.length === 0,
        results: runs,
        note: apply
          ? `已执行 ${runs.length} 个值集：残差全部为 0 才算完成${failed.length ? `；${failed.length} 个失败` : ''}。`
          : `已对比 ${runs.length} 个值集：逐个看过差异后，再用相同内容执行${errors.length ? `（解析提示：${errors.join('；')}）` : ''}。`,
      }
    }

    const plan = buildMigrateRun(a, { apply, cwd })
    const timeoutSec = apply ? Math.max(defaultTimeoutSec, 900) : Math.max(defaultTimeoutSec, 600)
    const result = await runScript(plan.spec.script, plan.argv, { exec: {}, timeoutSec })
    const digest = snapshotDigest(plan.snapDir)
    return {
      wrote: apply,
      kind: plan.kind,
      object: plan.spec.label,
      scope: plan.scope,
      exitCode: result.exitCode,
      ...classifyExit(result.exitCode),
      ...result.timedOut ? { timedOut: true, hint: `超过 ${timeoutSec}s 被终止：重跑是幂等的` } : {},
      output: tail(result.stdout, EXCERPT_CHARS),
      stderr: clip(result.stderr, EXCERPT_CHARS),
      snapshot: digest,
    }
  }

  const listMigrateSnapshots = async (kind, limit = 10) => {
    const cwd = await routeCwd()
    const rows = []
    for (const [key, s] of Object.entries(OBJECTS)) {
      if (kind && kind !== key) continue
      const roots = key === 'param' ? [s.snapRoot, 'param-set-value'] : [s.snapRoot]
      for (const rootName of roots) {
        const dir = join(cwd, '.tmp', rootName)
        if (!existsSync(dir)) continue
        let entries = []
        try {
          entries = readdirSync(dir).filter((entry) => {
            try {
              return statSync(join(dir, entry)).isDirectory()
            } catch {
              return false
            }
          })
        } catch {
          continue
        }
        for (const entry of entries) {
          const full = join(dir, entry)
          let mtime = 0
          try {
            mtime = statSync(full).mtimeMs
          } catch {
            // 读不到 mtime 就排最后。
          }
          rows.push({
            kind: key,
            snapshot: entry,
            dir: full,
            mtime,
            hasReport: existsSync(join(full, 'report.md')),
            hasResidual: existsSync(join(full, 'residual_report.md')),
            hasLog: existsSync(join(full, 'execute.log')),
          })
        }
      }
    }
    rows.sort((x, y) => y.mtime - x.mtime)
    return { snapshots: rows.slice(0, Math.max(1, Math.min(limit, 30))) }
  }

  const readSnapshotFileRoute = async (dirParam, file) => {
    const cwd = await routeCwd()
    const root = resolvePath(join(cwd, '.tmp'))
    const fileName = typeof file === 'string' && MIGRATE_SNAPSHOT_FILES.has(file) ? file : 'report.md'
    if (typeof dirParam !== 'string' || !dirParam.trim()) throw new Error('report 需要 dir 参数')
    const dir = resolvePath(dirParam.trim())
    if (dir !== root && !dir.startsWith(root + sep)) {
      throw new Error('report 的 dir 必须在快照根目录内')
    }
    const target = join(dir, fileName)
    if (!existsSync(target)) {
      const available = existsSync(dir) ? readdirSync(dir).join(', ') : '(目录不存在)'
      throw new Error(`快照里没有 ${fileName}；现有文件：${available}`)
    }
    const lines = readFileSync(target, 'utf8').split(/\r?\n/)
    const capped = lines.slice(0, 400)
    return {
      path: target,
      file: fileName,
      totalLines: lines.length,
      truncated: lines.length > capped.length,
      content: capped.map((line, index) => `${index + 1}\t${line}`).join('\n'),
    }
  }

  const webServer = ctx.get('webServer')
  if (webServer?.register) {
    const handleRoute = async (req, res) => {
      const rejection = await legacyAdmission(req)
      if (rejection) {
        return replyJson(res, rejection, { message: '请求未通过宿主的连接准入校验' })
      }
      try {
        const url = new URL(req.url ?? '/', 'http://127.0.0.1')
        const path = url.pathname.replace(/^\/hfins-cfg/, '') || '/'
        const method = (req.method ?? 'GET').toUpperCase()
        if (method === 'GET' && path === '/envs') return replyJson(res, 200, listEnvs())
        if (method === 'POST' && path === '/envs') {
          return replyJson(res, 200, await registerEnvFromRoute(await readBody(req)))
        }
        if (method === 'POST' && path === '/envs/check') {
          return replyJson(res, 200, await checkEnvFromRoute(await readBody(req)))
        }
        if (method === 'DELETE' && path === '/envs') {
          return replyJson(res, 200, await forgetEnvFromRoute(url.searchParams.get('env')))
        }
        if (method === 'POST' && path === '/envs/rename') {
          return replyJson(res, 200, await renameEnvFromRoute(await readBody(req)))
        }
        if (method === 'GET' && path === '/migrate/meta') {
          return replyJson(res, 200, await migrateMeta())
        }
        if (method === 'POST' && path === '/migrate/run') {
          return replyJson(res, 200, await runMigrateRoute(await readBody(req)))
        }
        if (method === 'GET' && path === '/migrate/snapshots') {
          return replyJson(res, 200, await listMigrateSnapshots(
            url.searchParams.get('kind') || '',
            Number(url.searchParams.get('limit')) || 10,
          ))
        }
        if (method === 'GET' && path === '/migrate/report') {
          return replyJson(res, 200, await readSnapshotFileRoute(url.searchParams.get('dir'), url.searchParams.get('file') || 'report.md'))
        }
        if (method === 'GET' && path === '/manual') {
          const manualPath = join(PACKAGE_DIR, 'docs', '使用手册.md')
          const markdown = existsSync(manualPath) ? readFileSync(manualPath, 'utf8') : ''
          return replyJson(res, 200, { markdown, path: manualPath })
        }
        return replyJson(res, 404, { message: '未知接口' })
      } catch (error) {
        if (!res.headersSent) {
          return replyJson(res, 400, { message: error instanceof Error ? error.message : '插件内部错误' })
        }
        return res.destroy()
      }
    }
    ctx.effect(() => webServer.register({
      kind: 'prefix',
      path: '/hfins-cfg',
      auth: 'required',
      handler: (req, res) => {
        handleRoute(req, res).catch(() => {
          if (!res.headersSent) replyJson(res, 500, { message: '插件内部错误' })
          else res.destroy()
        })
      },
    }))
  } else {
    ctx.logger?.info?.('hfins-cfg-migration: webServer 不可用，侧边栏环境面板不可用（工具不受影响）')
  }

  // 装配时把这套迁移纪律写进系统提示，避免模型自己摸索五个工具的关系。
  if (sectionEnabled) {
    const systemPrompt = ctx.get('systemPrompt')
    if (systemPrompt?.section) {
      ctx.effect(() => systemPrompt.section({
        name: 'tool:hfins-cfg-migration',
        order: 2050,
        text: [
          '## HFINS 配置迁移（hfins_env / hfins_migrate / hfins_report / hfins_guide）',
          '',
          '跨环境搬配置按这四步走，不跳步：',
          '1. `hfins_env` 确认两环境可用（`action: "list"`；缺环境就在拿到人给的地址账密后用 `register` 登记，**不许猜**）。',
          '2. `hfins_migrate` 先 `action: "dry-run"` 圈小范围（`codes` 或 `prefix`），读返回的 `snapshot.report`。',
          '3. 报告看过后，同一范围用 `action: "apply"` + `confirm: true`；`mode` 选 `upsert`（只增改）或 `align`（同时删目标多余下级行）。',
          '4. 执行完必须读残差：**残差为 0 才算完**；非 0 用 `hfins_report` 读 `residual_report.md`，修完重跑（幂等）。',
          '',
          '不可越过的边界：',
          '- 用户没给明确范围就不迁；`from`/`to`/`codes` 缺一个都别自己补。',
          '- 平台 ID 一律不认，只按业务编码对齐（lovCode/value、jobCode、parameterCode、templateCode、eventCode、ruleCode）。',
          '- 系统参数的**值**从不随定义迁移；只有人明确拍板时才用 `setValue` 显式写。',
          '- 带 cron 的调度任务迁到目标环境会立刻按 cron 跑；不确定就用 `pauseAfter`。',
          '- HTTP 200 不等于成功，业务失败藏在 body 里——以回读残差为准，别拿“请求成功”当交付。',
          '- 凭据、密码、真实环境地址不进回复、不进提交、不进技能文件。',
        ].join('\n'),
      }))
    }
  }
}
