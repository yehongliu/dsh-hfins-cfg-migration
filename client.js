/**
 * HFINS 配置迁移插件 —— 浏览器半：侧边栏「HFINS 环境」面板。
 *
 * 入口与行为对齐 dsh-choerodon 的成熟模式：
 *   - `sidebar.panellist` 注册面板图标行；`main` 槽按 key 挂整页面板。
 *   - 面板通过同源 fetch 调 Host 路由（/hfins-cfg/*，auth:'required'），
 *     环境的登记/验证/删除最终都落到技能脚本 hfins_token.py，
 *     登录成功才写登记文件 —— UI 与工具链共用同一份语义。
 *   - 密码只进不出：列表只显示掩码账号，脚本输出本身已是掩码形态。
 */
window.__ModuleLoader__.load({
  id: '@local/dsh-hfins-cfg-migration',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useState, useEffect, useCallback, useRef } = React

    // ------------------------------------------------------------- 数据访问

    /**
     * 同源调用 Host 路由。404 且 body 是「未知接口」= Host 还没重启加载新代码，
     * 直接把这件事说清楚，别让人对着一句 HTTP 404 猜。
     */
    async function api(path, init) {
      const url = new URL(`/hfins-cfg${path}`, document.baseURI).href
      const method = (init?.method ?? (init?.body ? 'POST' : 'GET')).toUpperCase()
      const response = await fetch(url, {
        method,
        headers: init?.body ? { 'Content-Type': 'application/json' } : undefined,
        body: init?.body ? JSON.stringify(init.body) : undefined,
        credentials: 'same-origin',
      })
      const raw = await response.text()
      let data
      try {
        data = raw ? JSON.parse(raw) : {}
      } catch {
        throw new Error(`接口返回异常（HTTP ${response.status}）${raw.replace(/\s+/g, ' ').slice(0, 80)}`)
      }
      if (!response.ok) {
        if (data?.message === '未知接口') {
          throw new Error(
            '宿主没有这条接口：面板已更新，但运行中的 DSH 还在用旧插件代码。'
              + '重启一次 DSH（或把插件禁用再启用）就好。',
          )
        }
        throw new Error(`${data.message || '请求失败'}（HTTP ${response.status}）`)
      }
      return data
    }

    // ----------------------------------------------------------------- 样式

    const STYLE_TEXT = `
/* ---------- 主题变量：浅色默认，深色跟随 body[data-ds-dark-theme] ---------- */
.hfm-root {
  --hfm-text: #1f2329;
  --hfm-muted: #646a73;
  --hfm-faint: #8f97a3;
  --hfm-line: rgba(31, 35, 41, .13);
  --hfm-line-strong: rgba(31, 35, 41, .28);
  --hfm-surface: #ffffff;
  --hfm-surface-2: #f6f7f9;
  --hfm-hover: color-mix(in srgb, var(--hfm-text) 6%, transparent);
  --hfm-accent: #356bbd;
  --hfm-accent-soft: color-mix(in srgb, #356bbd 11%, transparent);
  --hfm-success: #2f8060;
  --hfm-danger: #d92d20;
  --hfm-warn: #d97917;
  --hfm-shadow: 0 1px 2px rgba(15, 23, 42, .06);
  color: var(--hfm-text);
  font-size: 13px;
  -webkit-font-smoothing: antialiased;
}
body[data-ds-dark-theme] .hfm-root {
  --hfm-text: #e8ebf0;
  --hfm-muted: #9aa3b2;
  --hfm-faint: #79828f;
  --hfm-line: rgba(255, 255, 255, .13);
  --hfm-line-strong: rgba(255, 255, 255, .30);
  --hfm-surface: #24272e;
  --hfm-surface-2: #1b1e24;
  --hfm-hover: color-mix(in srgb, var(--hfm-text) 8%, transparent);
  --hfm-accent: #5b9bff;
  --hfm-accent-soft: color-mix(in srgb, #5b9bff 15%, transparent);
  --hfm-success: #4ec98a;
  --hfm-danger: #ff7a70;
  --hfm-warn: #f0b45f;
  --hfm-shadow: 0 1px 2px rgba(0, 0, 0, .3);
}
.hfm-root, .hfm-root * { box-sizing: border-box; }

/* ---------- 布局骨架 ---------- */
.hfm-panel { font-family: inherit; }
.hfm-scroll { flex: 1; min-height: 0; overflow-y: auto; padding: 2px 2px 16px; }
.hfm-scroll::-webkit-scrollbar { width: 8px; }
.hfm-scroll::-webkit-scrollbar-thumb { background: color-mix(in srgb, var(--hfm-text) 18%, transparent); border-radius: 4px; }
.hfm-scroll::-webkit-scrollbar-track { background: transparent; }

/* ---------- 页签 ---------- */
.hfm-tabs { display: flex; gap: 2px; margin: 0 0 14px; border-bottom: 1px solid var(--hfm-line); }
.hfm-tab { padding: 7px 16px; cursor: pointer; font-size: 13px; font-family: inherit; border: none; background: transparent; color: var(--hfm-muted); border-bottom: 2px solid transparent; margin-bottom: -1px; transition: color 120ms ease, border-color 120ms ease; }
.hfm-tab:hover { color: var(--hfm-text); }
.hfm-tab--active { color: var(--hfm-accent); border-bottom-color: var(--hfm-accent); font-weight: 650; }

/* ---------- 文案 ---------- */
.hfm-title { margin: 0 0 4px; font-size: 16px; font-weight: 700; letter-spacing: .2px; }
.hfm-desc { margin: 0 0 16px; font-size: 12px; line-height: 1.7; color: var(--hfm-muted); }

/* ---------- 卡片 ---------- */
.hfm-card { border: 1px solid var(--hfm-line); border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; background: var(--hfm-surface); box-shadow: var(--hfm-shadow); }
.hfm-card--env { transition: border-color 130ms ease; }
.hfm-card--env:hover { border-color: var(--hfm-line-strong); }
.hfm-card-head { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.hfm-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--hfm-success); flex: 0 0 auto; }
.hfm-dot--warn { background: var(--hfm-warn); }
.hfm-env-name { font-weight: 650; font-size: 13.5px; }
.hfm-env-label { font-size: 11px; color: var(--hfm-faint); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.hfm-meta { font-size: 11.5px; color: var(--hfm-muted); line-height: 1.8; word-break: break-all; }
.hfm-card-actions { display: flex; gap: 8px; margin-top: 10px; align-items: center; flex-wrap: wrap; }

/* ---------- 徽标 ---------- */
.hfm-badge { flex: 0 0 auto; font-size: 10.5px; font-weight: 500; padding: 2px 9px; border-radius: 999px; background: var(--hfm-surface-2); color: var(--hfm-muted); }
.hfm-badge--ok { color: var(--hfm-success); background: color-mix(in srgb, var(--hfm-success) 12%, transparent); }
.hfm-badge--warn { color: var(--hfm-warn); background: color-mix(in srgb, var(--hfm-warn) 14%, transparent); }
.hfm-badge--err { color: var(--hfm-danger); background: color-mix(in srgb, var(--hfm-danger) 12%, transparent); }

/* ---------- 表单 ---------- */
.hfm-field { margin: 10px 0; }
.hfm-label { display: block; font-size: 12px; margin-bottom: 5px; color: var(--hfm-muted); }
.hfm-input, .hfm-select, .hfm-textarea { width: 100%; padding: 6px 10px; font-size: 13px; font-family: inherit; border-radius: 8px; border: 1px solid var(--hfm-line); background: var(--hfm-surface); color: var(--hfm-text); transition: border-color 120ms ease, box-shadow 120ms ease; }
.hfm-select { height: 30px; }
.hfm-textarea { min-height: 130px; resize: vertical; font-family: Consolas, 'JetBrains Mono', monospace; font-size: 12px; line-height: 1.6; }
.hfm-input::placeholder, .hfm-textarea::placeholder { color: var(--hfm-faint); }
.hfm-input:focus, .hfm-select:focus, .hfm-textarea:focus { outline: none; border-color: var(--hfm-accent); box-shadow: 0 0 0 3px var(--hfm-accent-soft); }
.hfm-form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 14px; }
.hfm-form-grid--3 { grid-template-columns: repeat(3, 1fr); }
.hfm-span2 { grid-column: span 2; }
.hfm-span3 { grid-column: span 3; }
.hfm-check { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--hfm-muted); margin: 8px 14px 4px 0; cursor: pointer; }
.hfm-check input { accent-color: var(--hfm-accent); }
.hfm-details { margin: 10px 0; font-size: 12px; color: var(--hfm-muted); }
.hfm-details summary { cursor: pointer; user-select: none; padding: 4px 0; }
.hfm-details summary:hover { color: var(--hfm-text); }

/* ---------- 按钮 ---------- */
.hfm-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; height: 30px; padding: 0 13px; font-size: 12.5px; font-family: inherit; cursor: pointer; border-radius: 8px; border: 1px solid var(--hfm-line); background: var(--hfm-surface); color: var(--hfm-text); white-space: nowrap; transition: background 120ms ease, border-color 120ms ease, color 120ms ease; }
.hfm-btn:hover:not(:disabled) { background: var(--hfm-hover); border-color: var(--hfm-line-strong); }
.hfm-btn:disabled { cursor: default; opacity: .5; }
.hfm-btn--primary { border-color: transparent; background: var(--hfm-accent); color: #fff; }
.hfm-btn--primary:hover:not(:disabled) { background: color-mix(in srgb, var(--hfm-accent) 86%, #000); border-color: transparent; }
.hfm-btn--danger { color: var(--hfm-danger); border-color: color-mix(in srgb, var(--hfm-danger) 45%, transparent); background: transparent; }
.hfm-btn--danger:hover:not(:disabled) { background: color-mix(in srgb, var(--hfm-danger) 10%, transparent); border-color: color-mix(in srgb, var(--hfm-danger) 65%, transparent); }
.hfm-btn--sm { height: 26px; padding: 0 10px; font-size: 11.5px; border-radius: 7px; }

/* ---------- 状态与提示 ---------- */
.hfm-status { font-size: 12px; line-height: 1.7; margin-top: 10px; padding: 9px 12px; border-radius: 8px; white-space: pre-wrap; word-break: break-all; border-left: 3px solid transparent; }
.hfm-status--ok { color: var(--hfm-success); background: color-mix(in srgb, var(--hfm-success) 8%, transparent); border-left-color: var(--hfm-success); }
.hfm-status--err { color: var(--hfm-danger); background: color-mix(in srgb, var(--hfm-danger) 8%, transparent); border-left-color: var(--hfm-danger); }
.hfm-warnbox { font-size: 12px; line-height: 1.7; margin: 10px 0 0; padding: 9px 12px; border-radius: 8px; color: var(--hfm-danger); background: color-mix(in srgb, var(--hfm-danger) 8%, transparent); border-left: 3px solid var(--hfm-danger); white-space: pre-wrap; word-break: break-all; }
.hfm-hint { font-size: 11.5px; color: var(--hfm-faint); line-height: 1.7; margin-top: 8px; }

/* ---------- 代码块 ---------- */
.hfm-pre { max-height: 260px; overflow: auto; font-family: Consolas, 'JetBrains Mono', monospace; font-size: 11.5px; line-height: 1.6; background: var(--hfm-surface-2); border: 1px solid var(--hfm-line); border-radius: 8px; padding: 10px 12px; white-space: pre; margin: 10px 0 0; color: var(--hfm-text); }

/* ---------- 空态与脚注 ---------- */
.hfm-loading { font-size: 12px; color: var(--hfm-faint); padding: 14px 0; }
.hfm-empty { text-align: center; font-size: 12px; color: var(--hfm-faint); padding: 26px 0; border: 1px dashed var(--hfm-line); border-radius: 10px; }
.hfm-footnote { font-size: 11px; line-height: 1.8; color: var(--hfm-faint); margin-top: 18px; padding-top: 12px; border-top: 1px solid var(--hfm-line); }

/* ---------- 列表头（计数 + 搜索 + 跳表单） ---------- */
.hfm-list-head { display: flex; gap: 8px; align-items: center; margin: 2px 0 10px; }
.hfm-list-title { font-weight: 650; font-size: 13.5px; flex: 0 0 auto; }
.hfm-list-count { font-size: 11px; color: var(--hfm-faint); flex: 0 0 auto; white-space: nowrap; }
.hfm-input--sm { height: 28px; font-size: 12px; padding: 4px 10px; }
.hfm-meta--oneline { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; word-break: normal; }

/* ---------- 环境组合选择器（明显下拉 + 可手输） ---------- */
.hfm-combo { position: relative; }
.hfm-combo .hfm-input { padding-right: 32px; }
.hfm-combo-arrow { position: absolute; right: 4px; top: 50%; transform: translateY(-50%); height: 24px; width: 24px; border: none; background: transparent; color: var(--hfm-muted); cursor: pointer; font-size: 12px; border-radius: 6px; display: inline-flex; align-items: center; justify-content: center; transition: background 120ms ease, color 120ms ease; }
.hfm-combo-arrow:hover { background: var(--hfm-hover); color: var(--hfm-text); }
.hfm-combo-menu { position: absolute; top: calc(100% + 4px); left: 0; right: 0; max-height: 210px; overflow-y: auto; background: var(--hfm-surface); border: 1px solid var(--hfm-line); border-radius: 8px; box-shadow: 0 10px 28px rgba(15, 23, 42, .16); z-index: 30; }
.hfm-combo-item { padding: 7px 12px; font-size: 12.5px; cursor: pointer; }
.hfm-combo-item:hover { background: var(--hfm-hover); }
.hfm-combo-item--active { color: var(--hfm-accent); font-weight: 600; }
.hfm-combo-item--empty { color: var(--hfm-faint); cursor: default; }

/* ---------- 激活引导与内嵌手册 ---------- */
.hfm-activate { border: 1px solid var(--hfm-line); border-radius: 10px; padding: 12px 14px; background: var(--hfm-surface); box-shadow: var(--hfm-shadow); }
.hfm-activate-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 8px; flex-wrap: wrap; }
.hfm-activate-title { font-weight: 700; font-size: 14px; }
.hfm-activate-sub { font-size: 11.5px; color: var(--hfm-faint); }
.hfm-manual { max-width: 860px; }
.hfm-md-title { font-size: 16px; font-weight: 700; margin: 6px 0 10px; }
.hfm-md-h2 { font-size: 14px; font-weight: 700; margin: 18px 0 8px; padding-bottom: 4px; border-bottom: 1px solid var(--hfm-line); }
.hfm-md-h3 { font-size: 13px; font-weight: 650; margin: 12px 0 6px; }
.hfm-md-p { font-size: 12.5px; line-height: 1.8; margin: 6px 0; }
.hfm-md-list { font-size: 12.5px; line-height: 1.8; margin: 6px 0 6px 20px; padding: 0; }
.hfm-md-table { border-collapse: collapse; font-size: 12px; margin: 8px 0; width: 100%; }
.hfm-md-table th, .hfm-md-table td { border: 1px solid var(--hfm-line); padding: 6px 10px; text-align: left; vertical-align: top; line-height: 1.6; }
.hfm-md-table th { background: var(--hfm-surface-2); font-weight: 650; }
.hfm-md-code { font-family: Consolas, 'JetBrains Mono', monospace; font-size: 11.5px; background: var(--hfm-surface-2); border: 1px solid var(--hfm-line); border-radius: 4px; padding: 1px 5px; }
.hfm-md-quote { border-left: 3px solid var(--hfm-accent); background: var(--hfm-accent-soft); margin: 8px 0; padding: 8px 12px; font-size: 12.5px; line-height: 1.8; border-radius: 0 8px 8px 0; }
.hfm-md-hr { border: none; border-top: 1px solid var(--hfm-line); margin: 16px 0; }
`

    /** 把手写规则塞进 document.head；插件卸载时一起收回。 */
    function installStyles() {
      if (typeof document === 'undefined') return () => {}
      const element = document.createElement('style')
      element.setAttribute('data-plugin', 'dsh-hfins-cfg-migration')
      element.textContent = STYLE_TEXT
      document.head.appendChild(element)
      return () => element.remove()
    }

    // ----------------------------------------------------------------- 图标

    /** 侧栏图标：左上源方块 → 右下目标方块，带回读校验勾。 */
    function Mark({ size = 20, active = false }) {
      return h('svg', {
        viewBox: '0 0 24 24', width: size, height: size, 'aria-hidden': true,
        style: { display: 'block', opacity: active ? 1 : 0.78 },
      },
        h('rect', { x: 3.2, y: 3.6, width: 8.2, height: 3, rx: 1.4, fill: 'currentColor', opacity: 0.45 }),
        h('rect', { x: 3.2, y: 8, width: 8.2, height: 6.4, rx: 1.8, fill: active ? 'var(--dsw-alias-accent, #356bbd)' : 'currentColor' }),
        h('rect', { x: 13.6, y: 13.4, width: 7.2, height: 5.6, rx: 1.8, fill: active ? '#2f8060' : 'currentColor', opacity: active ? 1 : 0.72 }),
        h('rect', { x: 13.6, y: 20.2, width: 7.2, height: 1.8, rx: 0.9, fill: 'currentColor', opacity: 0.4 }),
        h('path', { d: 'M11.6 13.2 L15.2 16.8', stroke: 'currentColor', strokeWidth: 1.6, strokeLinecap: 'round', opacity: 0.75, fill: 'none' }),
        h('path', { d: 'M5.4 17.6 L7.4 19.6 L10.6 15.8', stroke: '#2f8060', strokeWidth: 1.8, fill: 'none', strokeLinecap: 'round', strokeLinejoin: 'round' }),
      )
    }

    // ----------------------------------------------------------------- 组件

    function Field({ label, value, onChange, type = 'text', placeholder, span = 1 }) {
      const spanClass = span === 3 ? ' hfm-span3' : span === 2 ? ' hfm-span2' : ''
      return h('div', { className: `hfm-field${spanClass}` },
        h('label', { className: 'hfm-label' }, label),
        h('input', {
          className: 'hfm-input', type, placeholder, value,
          autoComplete: type === 'password' ? 'new-password' : undefined,
          onChange: (event) => onChange(event.target.value),
        }),
      )
    }

    /**
     * 环境组合选择器：明显的 ▾ 箭头 + 点击展开全部候选，输入即过滤；
     * 原生 datalist 在 Electron 里箭头弱、展开行为不稳，所以自制。
     * 仍允许手输任意名字（项目级 .hfins 登记的环境不在候选里时用得上）。
     */
    function EnvPicker({ value, onChange, options, placeholder }) {
      const [open, setOpen] = useState(false)
      const wrapRef = useRef(null)
      const query = (value || '').trim().toLowerCase()
      const filtered = (options || []).filter((option) => !query || option.toLowerCase().includes(query))

      useEffect(() => {
        if (!open) return undefined
        const onDocMouseDown = (event) => {
          if (wrapRef.current && !wrapRef.current.contains(event.target)) setOpen(false)
        }
        document.addEventListener('mousedown', onDocMouseDown)
        return () => document.removeEventListener('mousedown', onDocMouseDown)
      }, [open])

      return h('div', { className: 'hfm-combo', ref: wrapRef },
        h('input', {
          className: 'hfm-input',
          value: value || '',
          placeholder,
          onFocus: () => setOpen(true),
          onChange: (event) => { onChange(event.target.value); setOpen(true) },
          onKeyDown: (event) => { if (event.key === 'Escape') setOpen(false) },
        }),
        h('button', {
          className: 'hfm-combo-arrow',
          type: 'button',
          tabIndex: -1,
          'aria-label': '展开环境列表',
          title: '展开环境列表',
          onClick: () => setOpen((prev) => !prev),
        }, '▾'),
        open ? h('div', { className: 'hfm-combo-menu' },
          filtered.length
            ? filtered.map((option) => h('div', {
              key: option,
              className: `hfm-combo-item${option === value ? ' hfm-combo-item--active' : ''}`,
              onMouseDown: (event) => { event.preventDefault(); onChange(option); setOpen(false) },
            }, option))
            : h('div', { className: 'hfm-combo-item hfm-combo-item--empty' }, '没有匹配的环境——可直接输入名字'),
        ) : null,
      )
    }

    const BLANK_FORM = { env: '', apiBase: '', host: '', username: '', password: '', method: 'auto' }

    function EnvsPanel() {
      const [envs, setEnvs] = useState(null) // null = 加载中
      const [loadError, setLoadError] = useState('')
      const [busy, setBusy] = useState(false)
      const [status, setStatus] = useState(null) // { kind: 'ok'|'err', text }
      const [form, setForm] = useState(BLANK_FORM)
      // 环境多起来之后：搜索过滤，别让人长距离滚动找卡片。
      const [filterText, setFilterText] = useState('')
      const filterQuery = filterText.trim().toLowerCase()
      const shown = (envs ?? []).filter((env) => !filterQuery
        || [env.env, env.label, env.apiBase, env.host].join(' ').toLowerCase().includes(filterQuery))

      const refresh = useCallback(async () => {
        try {
          const data = await api('/envs')
          setEnvs(Array.isArray(data.environments) ? data.environments : [])
          setLoadError('')
        } catch (failure) {
          setLoadError(failure.message)
          setEnvs([])
        }
      }, [])

      useEffect(() => { void refresh() }, [refresh])

      const setField = (key) => (value) => setForm((prev) => ({ ...prev, [key]: value }))

      const submit = async () => {
        const name = form.env.trim()
        if (!name) return setStatus({ kind: 'err', text: '环境名必填（如 uat / dev / prod，或自定义新名字）。' })
        if (!form.apiBase.trim() || !form.username.trim() || !form.password) {
          return setStatus({ kind: 'err', text: 'API Base、账号、密码都必须填，不能猜。' })
        }
        setBusy(true)
        setStatus(null)
        try {
          const body = {
            env: name,
            apiBase: form.apiBase.trim(),
            host: form.host.trim(),
            username: form.username.trim(),
            password: form.password,
            method: form.method,
          }
          const data = await api('/envs', { body })
          if (data.ok) {
            setStatus({ kind: 'ok', text: `已登记并验证通过：${name}\n${data.output || ''}`.trim() })
            setForm(BLANK_FORM)
            await refresh()
          } else {
            setStatus({
              kind: 'err',
              text: `登记失败（登录未通过，本地配置未写入）：\n${data.output || '未知原因'}`,
            })
          }
        } catch (failure) {
          setStatus({ kind: 'err', text: failure.message })
        } finally {
          setBusy(false)
        }
      }

      const check = async (env) => {
        setBusy(true)
        setStatus(null)
        try {
          const data = await api('/envs/check', { body: { env } })
          setStatus({ kind: data.ok ? 'ok' : 'err', text: `[${env}] ${data.output || (data.ok ? '验证通过' : '验证失败')}`.trim() })
        } catch (failure) {
          setStatus({ kind: 'err', text: failure.message })
        } finally {
          setBusy(false)
        }
      }

      const remove = async (env) => {
        if (!window.confirm(`确定从本地登记删除环境「${env}」？（只删登记记录与 token 缓存引用，不动 HFINS 环境本身）`)) return
        setBusy(true)
        setStatus(null)
        try {
          const data = await api(`/envs?env=${encodeURIComponent(env)}`, { method: 'DELETE' })
          setStatus({ kind: 'ok', text: data.message || `已删除 ${env}` })
          await refresh()
        } catch (failure) {
          setStatus({ kind: 'err', text: failure.message })
        } finally {
          setBusy(false)
        }
      }

      // 重命名走行内编辑：Electron 不支持 window.prompt（调用即抛异常），别用它。
      const [renaming, setRenaming] = useState(null)
      const [renameTo, setRenameTo] = useState('')

      const startRename = (env) => {
        setRenaming(env.env)
        setRenameTo(env.env)
      }

      const submitRename = async () => {
        const from = renaming
        const to = renameTo.trim()
        setRenaming(null)
        if (!from || !to || to === from) return
        setBusy(true)
        setStatus(null)
        try {
          const data = await api('/envs/rename', { body: { from, to } })
          setStatus({ kind: 'ok', text: data.message })
          await refresh()
        } catch (failure) {
          setStatus({ kind: 'err', text: failure.message })
        } finally {
          setBusy(false)
        }
      }

      const startEdit = (env) => {
        setForm({ ...BLANK_FORM, env, method: env.method || 'auto' })
        setStatus({ kind: 'ok', text: `正在更新「${env}」：填好账号密码后点保存（账号密码留原值也必须重填，脚本只认本次输入）。` })
      }

      return h('div', { className: 'hfm-panel' },
        h('h3', { className: 'hfm-title' }, 'HFINS 环境管理'),
        h('p', { className: 'hfm-desc' },
          '在这里登记 HFINS 环境的地址与账号密码，会话里的 hfins_env / hfins_migrate 工具就能直接用。'
            + '保存即登录验证：登录成功才写入本机登记文件，密码只进不出，界面只显示掩码。'),
        h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-env-name', style: { marginBottom: 4 } }, '登记 / 更新环境'),
          h('div', { className: 'hfm-form-grid hfm-form-grid--3' },
            h(Field, { label: '环境名（建议带项目前缀，如 项目A-dev）', value: form.env, onChange: setField('env'), placeholder: '项目A-dev' }),
            h(Field, { label: '账号', value: form.username, onChange: setField('username'), placeholder: '账号' }),
            h(Field, { label: '密码', type: 'password', value: form.password, onChange: setField('password'), placeholder: '密码' }),
            h(Field, { label: 'API Base（含网关前缀）', span: 3, value: form.apiBase, onChange: setField('apiBase'), placeholder: 'http://<服务器地址>/gtw' }),
            h(Field, { label: '前台地址（可选，默认同 API Base）', span: 2, value: form.host, onChange: setField('host'), placeholder: 'http://<服务器地址>' }),
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '登录方式'),
              h('select', { className: 'hfm-select', value: form.method, onChange: (e) => setField('method')(e.target.value) },
                h('option', { value: 'auto' }, 'auto（OAuth → 表单自动回退）'),
                h('option', { value: 'oauth' }, 'oauth（密码授权）'),
                h('option', { value: 'form' }, 'form（表单登录）'),
              ),
            ),
          ),
          h('div', { style: { display: 'flex', gap: 8, marginTop: 10 } },
            h('button', { className: 'hfm-btn hfm-btn--primary', disabled: busy, onClick: () => void submit() }, busy ? '验证中…' : '保存并验证'),
            h('button', { className: 'hfm-btn', disabled: busy, onClick: () => { setForm(BLANK_FORM); setStatus(null) } }, '重填'),
          ),
        ),

        status ? h('div', { className: `hfm-status hfm-status--${status.kind}`, role: 'status' }, status.text) : null,

        envs === null
          ? h('div', { className: 'hfm-loading' }, '正在读取环境登记…')
          : (envs.length
            ? h('div', null,
              h('div', { className: 'hfm-list-head' },
                h('span', { className: 'hfm-list-title' }, '环境'),
                h('span', { className: 'hfm-list-count' },
                  filterQuery ? `${shown.length}/${envs.length}` : `${envs.length} 个`),
                h('input', {
                  className: 'hfm-input hfm-input--sm',
                  style: { flex: 1 },
                  placeholder: '搜索：环境名 / 备注名 / 地址',
                  value: filterText,
                  onChange: (e) => setFilterText(e.target.value),
                }),
              ),
              shown.length
                ? shown.map((env) => {
                    // 重命名态：卡片整体换成行内编辑（Enter 保存 / Esc 取消）。
                    if (renaming === env.env) {
                      return h('div', { className: 'hfm-card hfm-card--env', key: env.env },
                        h('div', { className: 'hfm-field', style: { margin: 0 } },
                          h('label', { className: 'hfm-label' }, `重命名「${env.env}」——建议带项目前缀，如：项目A-dev / 项目A-uat`),
                          h('div', { style: { display: 'flex', gap: 8, alignItems: 'center' } },
                            h('input', {
                              className: 'hfm-input',
                              value: renameTo,
                              autoFocus: true,
                              onChange: (e) => setRenameTo(e.target.value),
                              onKeyDown: (e) => {
                                if (e.key === 'Enter') { e.preventDefault(); void submitRename() }
                                if (e.key === 'Escape') setRenaming(null)
                              },
                            }),
                            h('button', { className: 'hfm-btn hfm-btn--primary', disabled: busy, onClick: () => void submitRename() }, '保存'),
                            h('button', { className: 'hfm-btn', disabled: busy, onClick: () => setRenaming(null) }, '取消'),
                          ),
                        ),
                      )
                    }
                    const metaText = `API Base  ${env.apiBase || '—'}　·　账号  ${env.username || '—'}　·　${env.method || 'auto'}${env.host && env.host !== env.apiBase ? `　·　前台  ${env.host}` : ''}`
                    return h('div', { className: 'hfm-card hfm-card--env', key: env.env },
                      h('div', { className: 'hfm-card-head' },
                        h('span', { className: `hfm-dot${env.configured ? '' : ' hfm-dot--warn'}`, title: env.configured ? '凭据齐全' : '缺凭据' }),
                        h('span', { className: 'hfm-env-name' }, env.env),
                        env.configured
                          ? h('span', { className: 'hfm-badge hfm-badge--ok' }, '已登记')
                          : h('span', { className: 'hfm-badge hfm-badge--warn' }, '缺凭据'),
                        env.label && env.label !== env.env ? h('span', { className: 'hfm-env-label' }, env.label) : null,
                      ),
                      h('div', { className: 'hfm-meta hfm-meta--oneline', title: metaText }, metaText),
                      h('div', { className: 'hfm-card-actions' },
                        h('button', { className: 'hfm-btn hfm-btn--sm', disabled: busy, onClick: () => void check(env.env) }, '测连接'),
                        h('button', { className: 'hfm-btn hfm-btn--sm', disabled: busy, onClick: () => startEdit(env) }, '更新凭据'),
                        h('button', { className: 'hfm-btn hfm-btn--sm', disabled: busy, onClick: () => startRename(env) }, '重命名'),
                        h('button', { className: 'hfm-btn hfm-btn--sm hfm-btn--danger', disabled: busy, onClick: () => void remove(env.env) }, '删除'),
                      ),
                    )
                  })
                : h('div', { className: 'hfm-empty' }, `没有匹配「${filterText}」的环境`)
            )
            : (loadError
              ? h('div', { className: 'hfm-status hfm-status--err' }, loadError)
              : h('div', { className: 'hfm-empty' }, '还没有登记任何环境——用上面的表单登记第一个。'))),

        h('div', { className: 'hfm-footnote' },
          '· 登记文件：本机用户目录（与 hsae-suite 技能共用），不进插件、不进仓库；项目级 .hfins/envs.local.json 请在项目里用工具登记。',
          h('br'),
          '· 迁移操作本身在会话里做：让模型先查看差异 → 确认后执行；这里的面板只管环境。',
          h('br'),
          '· 带严格 WAF / 集团 CAS 统一登录的公网环境，机器登录可能被拦：那种环境用 cd 脚本（cdp_login.py）真浏览器取 token，见 hfins_guide。'),
      )
    }

    // ------------------------------------------------- 迁移面板（tab 2）

    function Check({ label, checked, onChange }) {
      return h('label', { className: 'hfm-check' },
        h('input', { type: 'checkbox', checked, onChange: (event) => onChange(event.target.checked) }),
        label)
    }

    const BLANK_MIGRATE = {
      kind: 'lov', from: '', to: '', codes: '', prefix: '', all: false,
      mode: 'dry', withViews: false, pauseAfter: false, setValue: '',
      specText: '', deleteExtras: false, org: '', site: false, insecure: false,
    }

    function MigratePanel() {
      const [meta, setMeta] = useState(null)
      const [metaError, setMetaError] = useState('')
      const [form, setForm] = useState(BLANK_MIGRATE)
      const [running, setRunning] = useState(null) // 'dry' | 'apply' | 'view'
      const [result, setResult] = useState(null)
      const [runError, setRunError] = useState('')
      const [lastDryKey, setLastDryKey] = useState('')
      const [snaps, setSnaps] = useState([])
      const [viewing, setViewing] = useState(null)

      const refreshMeta = useCallback(async () => {
        try {
          setMeta(await api('/migrate/meta'))
          setMetaError('')
        } catch (failure) {
          setMetaError(failure.message)
        }
      }, [])

      const refreshSnaps = useCallback(async () => {
        try {
          const data = await api('/migrate/snapshots?limit=10')
          setSnaps(Array.isArray(data.snapshots) ? data.snapshots : [])
        } catch {
          setSnaps([])
        }
      }, [])

      useEffect(() => { void refreshMeta(); void refreshSnaps() }, [refreshMeta, refreshSnaps])

      const kindMeta = meta?.kinds?.find((k) => k.key === form.kind) ?? null
      const setField = (key) => (value) => setForm((prev) => ({ ...prev, [key]: value }))
      const changeKind = (key) => setForm({ ...BLANK_MIGRATE, kind: key })
      const scopeKey = JSON.stringify(form)

      const needsSpec = kindMeta?.needsSpec === true
      const needsRows = kindMeta?.needsRows === true
      const supportsDelete = kindMeta?.supportsDelete === true
      const isParamSet = form.kind === 'param' && form.setValue.trim().length > 0
      const showScope = !needsSpec && !isParamSet && !needsRows

      const validate = () => {
        if (!kindMeta) return '迁移对象清单还没加载好'
        if (needsRows) {
          if (!form.to.trim()) return '目标环境必填'
          if (!form.lov.trim()) return '目标值集编码必填（值集需已存在）'
          if (!form.specText.trim()) return '追加内容必填：直接粘贴表格文本（值|含义|描述|排序），或整段 JSON'
        } else if (needsSpec) {
          if (!form.to.trim()) return '目标环境必填'
          if (!form.specText.trim()) return '规格必填：直接粘贴表格文本（值|含义|描述|排序），或整段 JSON'
        } else if (isParamSet) {
          if (!form.to.trim()) return '设值环境必填'
        } else {
          if (!form.from.trim() || !form.to.trim()) return '源环境与目标环境都要填'
          const hasScope = form.codes.trim() || form.prefix.trim() || (form.all && kindMeta.supportsAll)
          if (!hasScope) return `必须圈范围：填编码或前缀${kindMeta.supportsAll ? '，或勾选全量' : ''}`
        }
        return ''
      }

      const run = async (apply) => {
        const invalid = validate()
        if (invalid) return setRunError(invalid)
        if (apply && !window.confirm(
          `确认执行写入目标环境「${form.to}」？\n\n执行前请确认已看过差异报告；`
            + (form.deleteExtras
              ? '已勾选替换模式：不在新列表中的既有值将被删除！'
              : 'align 模式还会删除目标多余的下级行。'))) return
        setRunning(apply ? 'apply' : 'dry')
        setRunError('')
        try {
          const data = await api('/migrate/run', { body: { ...form, confirm: apply } })
          setResult(data)
          if (!apply) setLastDryKey(scopeKey)
          void refreshSnaps()
        } catch (failure) {
          setRunError(failure.message)
        } finally {
          setRunning(null)
        }
      }

      const openSnapshot = async (snap, file) => {
        setRunning('view')
        setRunError('')
        try {
          const data = await api(`/migrate/report?dir=${encodeURIComponent(snap.dir)}&file=${encodeURIComponent(file || 'report.md')}`)
          setViewing({ title: `${snap.kind} · ${snap.snapshot} · ${data.file}`, ...data })
        } catch (failure) {
          setRunError(failure.message)
        } finally {
          setRunning(null)
        }
      }

      // 执行按钮只在"看过当前参数的差异报告"后解锁；任何参数变动都会重新锁定。
      const applyReady = lastDryKey === scopeKey && running === null

      const badgeFor = (r) => {
        if (r.exitCode === 0) return [r.wrote ? 'hfm-badge--ok' : 'hfm-badge--ok', r.wrote ? '执行完成' : '对比完成 · 无差异']
        if (r.exitCode === 3) return ['hfm-badge--warn', '发现差异 → 看报告后执行']
        if (r.exitCode === 2) return ['hfm-badge--warn', '环境未登记或缺凭据']
        return ['hfm-badge--err', '失败']
      }

      const envOptions = meta?.environments?.map((e) => e.env) ?? []

      return h('div', { className: 'hfm-panel' },
        h('h3', { className: 'hfm-title' }, '配置迁移'),
        h('p', { className: 'hfm-desc' },
          '先查看差异清单，看过报告后才执行写入；执行完自动回读，残差为 0 才算完成。快照与报告全程留档，可在下方历史里回看。'),

        metaError ? h('div', { className: 'hfm-status hfm-status--err', role: 'status' }, metaError) : null,
        !meta && !metaError ? h('div', { className: 'hfm-loading' }, '正在加载迁移对象与环境…') : null,

        meta ? h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-field' },
            h('label', { className: 'hfm-label' }, '迁移对象'),
            h('select', { className: 'hfm-select', value: form.kind, onChange: (e) => changeKind(e.target.value) },
              meta.kinds.map((k) => h('option', { key: k.key, value: k.key }, k.label))),
          ),
          needsRows ? h('div', null,
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '目标环境'),
              h(EnvPicker, { value: form.to, onChange: setField('to'), options: envOptions, placeholder: '如 uat / prod' })),
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '目标值集编码（lovCode，需已存在）'),
              h('input', { className: 'hfm-input', value: form.lov, onChange: (e) => setField('lov')(e.target.value), placeholder: 'HFINS.XXX' })),
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '追加值（表格文本或 JSON）'),
              h('textarea', {
                className: 'hfm-textarea',
                value: form.specText,
                onChange: (e) => setField('specText')(e.target.value),
                placeholder: '值 | 含义 | 描述 | 排序\nNEW_1 | 新值一 | 新值一 |\nNEW_2 | 新值二 | 新值二 |',
              })),
            h('div', { className: 'hfm-hint' },
              '只追加，不改动：目标已有同值 → 跳过；未填排序自动接在现有最大排序之后（+10 递增）；'
                + '值集头与既有值的含义/描述/排序一律不动。格式自适应：竖线/Tab/逗号均可，表头行可省。'),
          ) : needsSpec ? h('div', null,
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '目标环境'),
              h(EnvPicker, { value: form.to, onChange: setField('to'), options: envOptions, placeholder: '如 uat / prod' })),
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' },
                '规格（表格文本或 JSON，可一次贴多组值集）'),
              h('textarea', {
                className: 'hfm-textarea',
                value: form.specText,
                onChange: (e) => setField('specText')(e.target.value),
                placeholder: '1. HFINS.CSH_MATCH_SOURCE_TYPE（组来源）\n值 | 含义 | 描述 | 排序\nAI | AI 推荐 | AI 推荐 | 10\nSYSTEM | 系统匹配 | 系统匹配 | 20\n\n2. HFINS.CSH_MATCH_GROUP_STATUS（组状态）\n值 | 含义 | 描述 | 排序\nPENDING | 待处理 | 待处理 | 10\n…',
              })),
            h('div', { className: 'hfm-hint' },
              '怎么贴都行：Excel 直接复制（Tab 分隔）、竖线 |、逗号、分号、连续空格都可以；表头行可省、列序随意；'
                + '一次可贴多组值集（每组以「编码（名称）」开头）；整段 JSON 也认。解析不了的行会在结果里逐行提示。'),
            supportsDelete ? h(Check, {
              key: 'deleteExtras',
              label: '替换模式：删除列表中不存在的既有值（危险操作，差异报告会列出删除清单）',
              checked: form.deleteExtras,
              onChange: setField('deleteExtras'),
            }) : null,
          ) : h('div', { className: 'hfm-form-grid' },
            !isParamSet ? h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, '源环境'),
              h(EnvPicker, { value: form.from, onChange: setField('from'), options: envOptions, placeholder: '如 uat' }),
            ) : null,
            h('div', { className: 'hfm-field' },
              h('label', { className: 'hfm-label' }, isParamSet ? '设值环境' : '目标环境'),
              h(EnvPicker, { value: form.to, onChange: setField('to'), options: envOptions, placeholder: '如 prod' }),
            ),
            showScope ? h('div', { className: 'hfm-span2' },
              h('div', { className: 'hfm-form-grid' },
                h('div', { className: 'hfm-field' },
                  h('label', { className: 'hfm-label' }, '编码（逗号分隔）'),
                  h('input', { className: 'hfm-input', value: form.codes, onChange: (e) => setField('codes')(e.target.value), placeholder: `${kindMeta?.keyName ?? 'CODE'}1,${kindMeta?.keyName ?? 'CODE'}2` }),
                ),
                h('div', { className: 'hfm-field' },
                  h('label', { className: 'hfm-label' }, '或按前缀'),
                  h('input', { className: 'hfm-input', value: form.prefix, onChange: (e) => setField('prefix')(e.target.value), placeholder: '如 RA.' }),
                ),
              ),
            ) : null,
          ),

          showScope && kindMeta?.supportsAll
            ? h(Check, { key: 'all', label: '全量迁移源环境（谨慎，先看差异报告）', checked: form.all, onChange: setField('all') })
            : null,

          showScope && kindMeta?.modes
            ? h('div', { className: 'hfm-field', key: 'mode' },
              h('label', { className: 'hfm-label' }, '冲突处理'),
              h('select', { className: 'hfm-select', value: form.mode, onChange: (e) => setField('mode')(e.target.value) },
                h('option', { value: 'dry' }, '仅查看差异（不写入任何数据）'),
                h('option', { value: 'upsert' }, '只增改（新增与更新，不删除）'),
                h('option', { value: 'align' }, '完全对齐（会删除目标多余内容）'),
              ),
            )
            : null,

          form.kind === 'lov' ? h(Check, { key: 'views', label: '连值集视图一起迁', checked: form.withViews, onChange: setField('withViews') }) : null,
          form.kind === 'job' ? h(Check, { key: 'pause', label: '迁完自动停用带 cron 的任务（上线窗口再启用）', checked: form.pauseAfter, onChange: setField('pauseAfter') }) : null,
          form.kind === 'param' ? h('div', { className: 'hfm-field', key: 'setvalue' },
            h('label', { className: 'hfm-label' }, '显式设值（可选；参数值从不随定义迁移，只有人拍板的值才写）'),
            h('input', { className: 'hfm-input', value: form.setValue, onChange: (e) => setField('setValue')(e.target.value), placeholder: 'CODE=VALUE 或 CODE@LEVEL[:levelValue]=VALUE' }),
          ) : null,

          h('details', { className: 'hfm-details' },
            h('summary', null, '高级选项'),
            h('div', { className: 'hfm-form-grid', style: { marginTop: 6 } },
              h('div', { className: 'hfm-field' },
                h('label', { className: 'hfm-label' }, 'organizationId（默认 0）'),
                h('input', { className: 'hfm-input', value: form.org, onChange: (e) => setField('org')(e.target.value), placeholder: '0' })),
              h('div', { className: 'hfm-field', style: { paddingTop: 18 } },
                h(Check, { label: '站点级部署（URL 无组织段）', checked: form.site, onChange: setField('site') })),
            ),
            h(Check, { label: '跳过 TLS 校验（内网自签证书才用）', checked: form.insecure, onChange: setField('insecure') }),
          ),

          h('div', { style: { display: 'flex', gap: 8, marginTop: 12, alignItems: 'center', flexWrap: 'wrap' } },
            h('button', { className: 'hfm-btn hfm-btn--primary', disabled: running !== null, onClick: () => void run(false) },
              running === 'dry' ? '正在对比…' : '① 查看差异清单'),
            h('button', { className: 'hfm-btn hfm-btn--danger', disabled: !applyReady, onClick: () => void run(true) },
              running === 'apply' ? '执行中（可能几分钟）…' : '② 确认执行迁移'),
          ),
          h('div', { className: 'hfm-hint' },
            applyReady
              ? '已看过当前参数的差异报告，可以执行。改动任何参数后需要重新查看差异。'
              : '执行按钮在查看差异清单前是锁定的：先点 ①，看下方差异报告，确认无误后 ② 才会解锁。'),
        ) : null,

        runError ? h('div', { className: 'hfm-status hfm-status--err', role: 'status' }, runError) : null,

        result?.multi ? h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-card-head' },
            h('span', { className: `hfm-badge ${result.allOk ? 'hfm-badge--ok' : 'hfm-badge--warn'}` },
              `${result.wrote ? '已执行' : '已对比'} ${result.parsed} 个值集`),
            h('span', { className: 'hfm-env-label' }, result.allOk ? '全部通过' : '部分失败'),
          ),
          h('div', { className: 'hfm-meta' }, result.note),
          result.warnings?.length ? h('div', { className: 'hfm-hint' }, `解析提示：${result.warnings.join('；')}`) : null,
          result.results.map((r) => h('div', {
            key: r.lovCode,
            style: { marginTop: 10, borderTop: '1px solid var(--hfm-line)', paddingTop: 8 },
          },
            h('div', { className: 'hfm-card-head' },
              h('span', { className: 'hfm-env-name' }, r.lovCode),
              h('span', {
                className: `hfm-badge ${r.exitCode === 0 ? 'hfm-badge--ok' : r.exitCode === 3 ? 'hfm-badge--warn' : 'hfm-badge--err'}`,
              },
                r.exitCode === 0 ? (r.wrote ? '完成 · 残差 0' : '对比无差异') : r.exitCode === 3 ? '有差异' : '失败'),
            ),
            r.snapshot?.report?.excerpt ? h('pre', { className: 'hfm-pre' }, r.snapshot.report.excerpt) : null,
            r.snapshot?.residual ? h('div', { className: 'hfm-warnbox' }, `回读有残差（不算完成）：\n${r.snapshot.residual.excerpt}`) : null,
            r.snapshot?.dir ? h('div', { className: 'hfm-meta', style: { marginTop: 4 } }, `快照：${r.snapshot.dir}`) : null,
          )),
        ) : result ? h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-card-head' },
            h('span', { className: `hfm-badge ${badgeFor(result)[0]}` }, badgeFor(result)[1]),
            h('span', { className: 'hfm-env-label' }, `${result.wrote ? '已写入' : '未写入'} · ${result.object}`),
          ),
          h('div', { className: 'hfm-meta' }, result.note),
          result.output ? h('pre', { className: 'hfm-pre' }, result.output) : null,
          result.snapshot?.report?.excerpt
            ? h('div', null,
              h('div', { className: 'hfm-label', style: { marginTop: 10 } }, '差异报告（节选）'),
              h('pre', { className: 'hfm-pre' }, result.snapshot.report.excerpt))
            : null,
          result.snapshot?.residual
            ? h('div', { className: 'hfm-warnbox' }, `回读有残差（不算完成）：\n${result.snapshot.residual.excerpt}`)
            : null,
          result.snapshot?.executeLog?.failedSample?.length
            ? h('div', { className: 'hfm-warnbox' }, `执行日志有失败项：\n${result.snapshot.executeLog.failedSample.join('\n')}`)
            : null,
          result.snapshot?.dir ? h('div', { className: 'hfm-meta', style: { marginTop: 8 } }, `快照：${result.snapshot.dir}`) : null,
        ) : null,

        viewing ? h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-card-head' },
            h('span', { className: 'hfm-env-name' }, viewing.title),
            h('span', { className: 'hfm-badge' }, `${viewing.totalLines} 行`),
            h('button', { className: 'hfm-btn hfm-btn--sm', onClick: () => setViewing(null) }, '关闭'),
          ),
          viewing.truncated ? h('div', { className: 'hfm-meta' }, `仅前 400 行（共 ${viewing.totalLines} 行）：${viewing.path}`) : null,
          h('pre', { className: 'hfm-pre' }, viewing.content),
        ) : null,

        snaps.length ? h('div', { className: 'hfm-card' },
          h('div', { className: 'hfm-env-name', style: { marginBottom: 6 } }, '最近迁移记录'),
          snaps.map((snap) => h('div', { key: snap.dir, className: 'hfm-card-actions', style: { marginTop: 4 } },
            h('span', { className: 'hfm-badge' }, snap.kind),
            h('span', { className: 'hfm-env-label', style: { flex: 1 } }, snap.snapshot),
            snap.hasResidual ? h('span', { className: 'hfm-badge hfm-badge--err' }, '有残差') : null,
            snap.hasReport ? h('button', { className: 'hfm-btn hfm-btn--sm', disabled: running !== null, onClick: () => void openSnapshot(snap, 'report.md') }, '报告') : null,
            snap.hasResidual ? h('button', { className: 'hfm-btn hfm-btn--sm', disabled: running !== null, onClick: () => void openSnapshot(snap, 'residual_report.md') }, '残差') : null,
            snap.hasLog ? h('button', { className: 'hfm-btn hfm-btn--sm', disabled: running !== null, onClick: () => void openSnapshot(snap, 'execute.log') }, '日志') : null,
          )),
          meta?.snapshotRoot ? h('div', { className: 'hfm-hint' }, `快照根目录：${meta.snapshotRoot}`) : null,
        ) : null,

        h('div', { className: 'hfm-footnote' },
          '· 门禁与会话里的 hfins_migrate 工具完全一致：平台 ID 不认、只按业务编码对齐；HTTP 200 ≠ 成功，以回读残差为准。',
          h('br'),
          '· 面板触发的运行快照落在部署工作目录；会话里工具触发的落在会话工作目录，两边互不影响。',
          h('br'),
          '· 环境还没登记？先去「HFINS 环境」页签登记。'),
      )
    }

    // ------------------------------------------------- 安装引导与内嵌手册

    /**
     * 极简 Markdown 渲染：只覆盖手册用到的语法
     * （标题 / 表格 / 有序无序列表 / 代码块 / 引用 / 分隔线 / 粗体 / 行内码）。
     * 手册内容是我们自己写的文档，语法可控，不需要完整 Markdown 库。
     */
    function renderManualMarkdown(md) {
      const lines = String(md || '').split(/\r?\n/)
      const out = []
      let seq = 0
      const k = () => `md-${seq++}`
      const inline = (text) => {
        const parts = []
        const re = /(\*\*[^*]+\*\*|`[^`]+`)/g
        let last = 0
        let match
        while ((match = re.exec(text))) {
          if (match.index > last) parts.push(text.slice(last, match.index))
          if (match[0].startsWith('**')) {
            parts.push(h('strong', { key: `b${parts.length}` }, match[0].slice(2, -2)))
          } else {
            parts.push(h('code', { key: `c${parts.length}`, className: 'hfm-md-code' }, match[0].slice(1, -1)))
          }
          last = match.index + match[0].length
        }
        if (last < text.length) parts.push(text.slice(last))
        return parts
      }
      const splitRow = (line) => line.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map((c) => c.trim())
      const isSeparator = (cells) => cells.length > 0 && cells.every((c) => /^:?-{2,}:?$/.test(c))

      let index = 0
      while (index < lines.length) {
        const line = lines[index]
        if (/^\s*```/.test(line)) {
          index += 1
          const buf = []
          while (index < lines.length && !/^\s*```/.test(lines[index])) { buf.push(lines[index]); index += 1 }
          index += 1
          out.push(h('pre', { key: k(), className: 'hfm-pre' }, buf.join('\n')))
          continue
        }
        if (/^\s*\|.*\|\s*$/.test(line)) {
          const rows = []
          while (index < lines.length && /^\s*\|.*\|\s*$/.test(lines[index])) { rows.push(splitRow(lines[index])); index += 1 }
          const [head, ...rest] = rows
          const bodyRows = rest.filter((cells) => !isSeparator(cells))
          out.push(h('table', { key: k(), className: 'hfm-md-table' },
            h('thead', null, h('tr', null, head.map((cell, ci) => h('th', { key: `th${ci}` }, inline(cell))))),
            h('tbody', null, bodyRows.map((cells, ri) => h('tr', { key: `tr${ri}` },
              cells.map((cell, ci) => h('td', { key: `td${ci}` }, inline(cell)))))),
          ))
          continue
        }
        const heading = line.match(/^(#{1,4})\s+(.*)$/)
        if (heading) {
          const level = heading[1].length
          const cls = level === 1 ? 'hfm-md-title' : level === 2 ? 'hfm-md-h2' : 'hfm-md-h3'
          out.push(h(level <= 2 ? 'h3' : 'h4', { key: k(), className: cls }, inline(heading[2])))
          index += 1
          continue
        }
        if (/^\s*---+\s*$/.test(line)) {
          out.push(h('hr', { key: k(), className: 'hfm-md-hr' }))
          index += 1
          continue
        }
        if (/^\s*>\s?/.test(line)) {
          const buf = []
          while (index < lines.length && /^\s*>\s?/.test(lines[index])) { buf.push(lines[index].replace(/^\s*>\s?/, '')); index += 1 }
          out.push(h('blockquote', { key: k(), className: 'hfm-md-quote' }, inline(buf.join(' '))))
          continue
        }
        if (/^\s*[-*]\s+/.test(line)) {
          const items = []
          while (index < lines.length && /^\s*[-*]\s+/.test(lines[index])) { items.push(lines[index].replace(/^\s*[-*]\s+/, '')); index += 1 }
          out.push(h('ul', { key: k(), className: 'hfm-md-list' },
            items.map((item, idx) => h('li', { key: `li${idx}` }, inline(item)))))
          continue
        }
        if (/^\s*\d+[.、]\s+/.test(line)) {
          const items = []
          while (index < lines.length && /^\s*\d+[.、]\s+/.test(lines[index])) { items.push(lines[index].replace(/^\s*\d+[.、]\s+/, '')); index += 1 }
          out.push(h('ol', { key: k(), className: 'hfm-md-list' },
            items.map((item, idx) => h('li', { key: `li${idx}` }, inline(item)))))
          continue
        }
        if (line.trim() === '') { index += 1; continue }
        out.push(h('p', { key: k(), className: 'hfm-md-p' }, inline(line)))
        index += 1
      }
      return out
    }

    /** 启用后的引导卡：出现在插件页描述与配置行之间，让人先读五步再动手。 */
    function ActivationCard() {
      return h('div', { className: 'hfm-root hfm-activate' },
        h('div', { className: 'hfm-activate-head' },
          h('span', { className: 'hfm-activate-title' }, '已启用 HFINS 配置迁移'),
          h('span', { className: 'hfm-activate-sub' }, '开始前先读这五步——完整手册在本页下方「使用手册」区块'),
        ),
        h('ol', { className: 'hfm-md-list' },
          [
            '左侧栏点「HFINS配置迁移」打开面板',
            '「HFINS 环境」页签登记环境：环境名 + API Base + 账号密码 → 保存并验证（登录成功才落盘）',
            '「迁移」页签选对象与源/目标环境，圈范围（编码或前缀）',
            '点「① 查看差异清单」，看完报告再执行——执行按钮在查看差异前是锁定的',
            '执行后回读残差必须为 0；快照与报告全程留档',
          ].map((step, idx) => h('li', { key: `s${idx}` }, step))),
        h('div', { className: 'hfm-hint' },
          '凭据只写进本机登记文件（~/.dsh/hfins-login/），不进插件、不进仓库；界面里密码只显示掩码。'),
      )
    }

    /** 详情页内嵌完整手册：从宿主路由取 docs/使用手册.md 渲染。 */
    function ManualSection() {
      const [markdown, setMarkdown] = useState(null)
      const [error, setError] = useState('')
      useEffect(() => {
        let cancelled = false
        api('/manual')
          .then((data) => { if (!cancelled) setMarkdown(data.markdown || '') })
          .catch((failure) => { if (!cancelled) setError(failure.message) })
        return () => { cancelled = true }
      }, [])
      if (error) return h('div', { className: 'hfm-root hfm-status hfm-status--err' }, error)
      if (markdown === null) return h('div', { className: 'hfm-loading' }, '正在加载使用手册…')
      return h('div', { className: 'hfm-root hfm-manual' }, renderManualMarkdown(markdown))
    }

    // ----------------------------------------------------------------- 装配

    /** tab 包装：环境管理 + 迁移操作 + 使用手册。根容器吃满高度，tab 固定、内容内部滚动。 */
    function Panel() {
      const [tab, setTab] = useState('envs')
      return h('div', {
        className: 'hfm-root',
        style: { height: '100%', display: 'flex', flexDirection: 'column', padding: '14px 18px 0', minHeight: 0 },
      },
        h('div', { className: 'hfm-tabs' },
          h('button', { className: `hfm-tab${tab === 'envs' ? ' hfm-tab--active' : ''}`, onClick: () => setTab('envs') }, 'HFINS 环境'),
          h('button', { className: `hfm-tab${tab === 'migrate' ? ' hfm-tab--active' : ''}`, onClick: () => setTab('migrate') }, '迁移'),
          h('button', { className: `hfm-tab${tab === 'manual' ? ' hfm-tab--active' : ''}`, onClick: () => setTab('manual') }, '使用手册'),
        ),
        h('div', { className: 'hfm-scroll' },
          tab === 'envs' ? h(EnvsPanel) : tab === 'migrate' ? h(MigratePanel) : h(ManualSection),
        ),
      )
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.effect(() => installStyles())
        // 侧栏面板行：与猪齿鱼面板并排。
        ctx.slots.inject('sidebar.panellist', () =>
          ctx.slots.register({ name: 'sidebar.panellist', id: 'hfins-cfg-migration', order: 46, label: 'HFINS配置迁移' }, Mark))
        // 面板主体：key 与 panellist 的 id 对应。
        ctx.slots.inject('main', () =>
          ctx.slots.register({ name: 'main', key: 'hfins-cfg-migration' }, Panel))
        // 安装/启用引导：插件页在描述与配置行之间显示快速上手卡。
        ctx.effect(() => ctx.slots.inject('plugins.bundle.activation', () => ctx.slots.register({
          name: 'plugins.bundle.activation',
          key: '@local/dsh-hfins-cfg-migration',
        }, ActivationCard)), 'hfins: activation guide')
        // 详情页内嵌完整使用手册（从宿主路由取 docs/使用手册.md 渲染）。
        ctx.effect(() => ctx.slots.inject('plugins.detail.section', () => ctx.slots.register({
          name: 'plugins.detail.section',
          id: 'hfins-manual',
          order: 10,
          label: '使用手册',
        }, ManualSection)), 'hfins: manual section')
      },
    }
  },
})
