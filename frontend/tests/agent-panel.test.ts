import assert from 'node:assert/strict'
import test from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { localAgents, localAgentNames } from '../src/localAgentMetrics.ts'
import type { AgentState, ConversationSummary } from '../src/types.ts'

// These tests load server-rendered components only. Avoid starting Vite's
// browser dependency scan just before each short-lived server is closed.
const createPanelServer = () => createServer({
  server: { middlewareMode: true, hmr: false, watch: null },
  appType: 'custom',
  optimizeDeps: { noDiscovery: true, include: [] },
})

test('dashboard separates startup, unavailable service and saved history', async () => {
  const server = await createPanelServer()
  const original = Object.getOwnPropertyDescriptor(globalThis, 'window')
  try {
    const { AgentsPanel } = await server.ssrLoadModule('/src/panels.tsx')
    function panel(agent: string, state: Partial<AgentState>, connected = true, issue = '') {
      Object.defineProperty(globalThis, 'window', { configurable: true, value: { location: { search: '?agent=' + agent, port: '8766' } } })
      return renderToStaticMarkup(createElement(AgentsPanel, {
        state: { observing: true, sessions: [], ...state }, connected, issue, connections: [], onRefresh: async () => {}, notify: () => {},
      }))
    }
    for (const id of localAgents) {
      const html = panel(id, { loading_history: true })
      assert.ok(html.includes('<h1>' + localAgentNames[id] + '</h1>'))
      assert.match(html, /正在加载会话历史/)
      assert.doesNotMatch(html, /已断开|读取本机历史/)
    }
    assert.match(panel('codex', {}, false, '无法连接本地服务'), /start.sh --port 8766/)
    const closed = { status: 'stopped' as const, message: '', capabilities: [], installed: true, supported: true, running: false }
    for (const id of ['workbuddy', 'qoder', 'deepseek']) {
      const html = panel(id, { [id]: closed })
      assert.equal(html.match(/读取本机历史/g)?.length, 1)
      assert.doesNotMatch(html, /<h2>最近对话|>检查本机</)
      assert.match(html, /更多操作/)
    }
    assert.doesNotMatch(panel('trae', {}), /TRAE CN|Kimi Code|Grok Bot|Kilo Code|Gemini CLI|Command Code/)
    assert.match(panel('kimicode', {}), /<h1>ChatGPT<\/h1>/)
    const boundaryOnly = panel('kimi', { kimi: { ...closed, running: true, listening: true, status: 'watching', usage_available: false } })
    assert.match(boundaryOnly, /Kimi，待用量/)
    assert.match(boundaryOnly, /0 \/ 12 监听中/)
    const cursor = panel('cursor', {
      cursor: closed,
      sessions: [{
        agent: 'cursor', source: 'cursor_local', id: 'saved-cursor', request_count: 0, turn_count: 1,
        started_at: '2026-10-15T01:00:00Z', last_seen: '2026-10-15T01:00:00Z',
        capabilities: [], calls: [], tools: [], turns: [],
      }],
    })
    assert.doesNotMatch(cursor, /有历史/)
    assert.match(cursor, /Grok Build，未运行/)
    assert.match(cursor, /<h1>Grok Build<\/h1>/)
    assert.match(cursor, /读取本机历史/)
    assert.doesNotMatch(panel('cursor', { observing: false, cursor: closed }), /读取本机历史/)

    const idle: Partial<AgentState> = {
      sessions: [{
        agent: 'codex', source: 'codex_local', id: 'saved-session', request_count: 1, turn_count: 1,
        started_at: '2026-10-14T01:00:00Z', last_seen: '2026-10-14T01:01:00Z', model: 'gpt-6.3-astra',
        capabilities: [], calls: [], tools: [], turns: [],
      }],
      codex_today: {
        date: '2026-10-15', turn_count: 0, response_count: 0, missing_totals: 0, models: [],
        total_tokens: null, input_tokens: null, output_tokens: null, cache_read_tokens: null,
      },
    }
    const saved = panel('codex', idle)
    assert.match(saved, /最近对话/)
    assert.match(saved, /选择 ChatGPT 会话/)
    assert.match(saved, /按 ChatGPT 客户端档位筛选速度/)
    assert.doesNotMatch(saved, /range-control|速度统计范围|100M|>最近一轮<\/button>/)
    assert.match(saved, /ID · saved-se/)
    assert.doesNotMatch(saved, /\bCodex\b|Claude Code|有历史/)
    assert.doesNotMatch(saved, /usage-overview|0 次响应/)
    const chats = panel('codex', { ...idle, chatgpt_today: {
      count: 1, sessions: [{ id: 'cloud', updated_at: '2026-10-15T01:01:00Z', work: true }],
    } })
    assert.match(chats, /1 个会话更新/)
    assert.doesNotMatch(chats, /usage-breakdown|0 次响应/)
  } finally {
    if (original) Object.defineProperty(globalThis, 'window', original)
    else Reflect.deleteProperty(globalThis, 'window')
    await server.close()
  }
})

test('local app names and active-first order follow current listener state, independent of selection', async () => {
  const server = await createPanelServer()
  const original = Object.getOwnPropertyDescriptor(globalThis, 'window')
  try {
    const { AgentsPanel } = await server.ssrLoadModule('/src/panels.tsx')
    Object.defineProperty(globalThis, 'window', { configurable: true, value: { location: { search: '?agent=claude' } } })
    const live = { status: 'watching' as const, installed: true, supported: true, message: '', capabilities: [], running: true, listening: true }
    const closed = { ...live, status: 'stopped' as const, running: false, listening: false }
    const render = (overrides: Partial<AgentState> = {}) => {
      const html = renderToStaticMarkup(createElement(AgentsPanel, {
        state: { observing: true, sessions: [], diagnostics: { codex_conversations: live }, cursor: live,
          kimi: live, lmstudio: live, antigravity: live, claude: closed, workbuddy: closed, ...overrides },
        connected: true, issue: '', connections: [], onRefresh: async () => {}, notify: () => {},
      }))
      assert.match(html, /<h1>Claude<\/h1>/)
      assert.match(html, /aria-current="page" aria-label="Claude，/)
      const nav = html.match(/<nav class="client-list".*?<\/nav>/s)![0]
      const rows = [...nav.matchAll(/aria-label="([^"，]+)，([^"]+)"/g)]
      const active = rows.filter(row => row[2] === '监听中').length
      if (overrides.observing === false) {
        assert.equal(active, 0)
        assert.match(html, /<span>已暂停<\/span>/)
      } else assert.ok(html.includes(`${active} / 12 监听中`))
      const labels = [...nav.matchAll(/<button\b[^>]*>(.*?)<\/button>/gs)].map(([, body]) => body.replace(/<[^>]*>/g, ''))
      assert.deepEqual(labels, rows.map(row => row[1]))
      assert.equal(nav.match(/status-dot on/g)?.length || 0, active)
      assert.equal(rows.length, 12)
      assert.ok(rows.every((row, index) => (index < active) === (row[2] === '监听中')))
      return rows.map(row => row[1])
    }
    assert.deepEqual(render(), ['ChatGPT', 'Grok Build', 'Kimi', 'LM Studio', 'Antigravity',
      'WorkBuddy', 'Qoder CN', 'OpenCode 2', 'ZCode', 'MiniMax Code', 'Claude', 'DeepSeek Harness'])
    assert.deepEqual(render({ diagnostics: { codex_conversations: closed }, claude: live,
      kimi: { ...live, usage_available: false } }).slice(0, 5), ['Grok Build', 'Claude', 'LM Studio', 'Antigravity', 'ChatGPT'])
    assert.deepEqual(render({ observing: false }).slice(0, 3), ['ChatGPT', 'WorkBuddy', 'Qoder CN'])
  } finally {
    if (original) Object.defineProperty(globalThis, 'window', original)
    else Reflect.deleteProperty(globalThis, 'window')
    await server.close()
  }
})

test('speed panel shows the latest turn above its matching mean, without a range switch', async () => {
  const server = await createPanelServer()
  try {
    const { SpeedOverview } = await server.ssrLoadModule('/src/SpeedOverview.tsx')
    const turn: Partial<ConversationSummary> = {
      id: 'turn', session_id: 'session', agent: 'codex', source: 'codex_local', status: 'completed',
      models: ['test'], calls: [], call_count: 1, service_tier: 'priority', duration_scope: 'conversation',
      started_at: '2026-12-27T12:22:50Z', end_time: '2026-12-27T12:23:00Z', last_seen: '2026-12-27T12:23:00Z',
      duration_ms: 10000, output_tokens: 865, avg_tps: 86.5, usage_complete: true, boundary_complete: true,
    }
    const render = (speed_baseline?: ConversationSummary['speed_baseline']) => {
      const latest = { ...turn, speed_baseline }
      return renderToStaticMarkup(createElement(SpeedOverview, {
        model: 'test', version: 'ChatGPT', turns: [latest], latest, tier: 'all', empty: '暂无样本',
      }))
    }
    const up = render({ turn_count: 10, avg_tps: 72.3 })
    assert.match(up, /class="big-reading"[^>]*><strong>86\.5<\/strong>/)
    assert.match(up, /近 10 轮平均.*72\.3.*比均速快.*19\.6%/s)
    const down = render({ turn_count: 3, avg_tps: 100 })
    assert.match(down, /近 3 轮平均.*比均速慢.*13\.5%/s)
    assert.match(render({ turn_count: 4, avg_tps: 86.5 }), /持平/)
    assert.doesNotMatch(render({ turn_count: 2, avg_tps: 0 }), /Infinity|NaN|speed-change/)
    assert.match(render(null), /暂无同模型、同档位/)
    const missing = renderToStaticMarkup(createElement(SpeedOverview, {
      model: 'test', version: 'ChatGPT', turns: [], tier: 'standard', empty: '暂无样本',
    }))
    assert.match(missing, /暂无样本/)
    assert.doesNotMatch(missing, /big-reading|speed-baseline/)
  } finally {
    await server.close()
  }
})

test('all local clients share a speed comparison only with valid output and timing', async () => {
  const server = await createPanelServer()
  try {
    const { ConversationPanel } = await server.ssrLoadModule('/src/ConversationPanel.tsx')
    for (const agent of localAgents.filter(id => id !== 'codex')) {
      const observed = ['workbuddy', 'lmstudio', 'kimi'].includes(agent)
      const turn: Partial<ConversationSummary> = {
        id: 'a', agent, session_id: 'session', source: agent + '_local', calls: [], call_count: 1,
        models: ['example'], single_model: 'example', last_seen: '2026-12-25T08:12:00Z',
        duration_scope: observed ? 'observed_calls' : 'conversation', usage_complete: true,
        boundary_complete: !observed, status: observed ? 'incomplete' : 'completed',
        output_tokens: 100, duration_ms: 5000, avg_tps: 20,
        speed_baseline: { turn_count: 4, avg_tps: 16 },
      }
      const page = (conversations: Partial<ConversationSummary>[], recentSpeed?: Partial<ConversationSummary>) =>
        renderToStaticMarkup(createElement(ConversationPanel, { conversations, recentSpeed, empty: '暂无' }))
      const current = page([turn])
      assert.match(current, /class="big-reading"[^>]*><strong>20\.0<\/strong>/)
      assert.match(current, /近 4 轮平均.*16\.0.*比均速快.*25\.0%/s)
      assert.doesNotMatch(current, /档位未知|档位不确定|tier-control|range-control/)
      if (agent === 'lmstudio') assert.match(current, /生成耗时/)
      if (observed && agent !== 'lmstudio') assert.match(current, /按调用计时/)
      const missing = { ...turn, id: 'b', duration_ms: null, avg_tps: null }
      assert.doesNotMatch(page([missing]), /speed-baseline|speed-change|speed-sample/)
      assert.match(page([missing]), /已知输出/)
      const empty = { ...missing, id: 'empty', output_tokens: null, models: [] }
      const prior = page([empty, missing])
      assert.match(prior, /最近已知输出.*big-reading.*100/s)
      assert.doesNotMatch(prior, /speed-baseline|speed-change|speed-sample/)
      assert.match(page([missing, turn]), /最近有效速度.*近 4 轮平均/s)
      assert.match(page([missing], { ...turn, session_id: 'older' }), /最近有效速度.*近 4 轮平均/s)
      assert.match(page([{ ...turn, speed_baseline: null }]), /暂无同模型/)
    }
  } finally {
    await server.close()
  }
})

test('Codex lists show a compact Fast indicator and reserve per-row status for recent turns', async () => {
  const server = await createPanelServer()
  try {
    const { ConversationPanel } = await server.ssrLoadModule('/src/ConversationPanel.tsx')
    const turns: Partial<ConversationSummary>[] = Array.from({ length: 6 }, (_, i) => ({
      id: 'turn-' + i, agent: 'codex', source: 'codex_local', session_id: 'root-' + i,
      status: 'running', models: ['codex-auto-review', 'gpt-6.3-astra'], calls: [], call_count: 1,
      input_tokens: 900, cache_read_tokens: 800, uncached_input_tokens: 100,
      output_tokens: 100, reasoning_tokens: 20, total_tokens: 1000, usage_complete: true,
      primary_models: ['gpt-6.3-astra'], auto_review_call_count: 1,
      last_seen: '2026-12-26T11:00:00Z', reasoning_effort: 'high', request_effort: 'max',
      request_effort_at: '2026-12-26T10:59:59Z', service_tier: 'priority',
    }))
    for (const active of [true, false]) {
      const renderList = (rows: typeof turns) => renderToStaticMarkup(createElement(ConversationPanel, {
        conversations: rows, live: { active, turns: rows, select() {}, switchTo() {} },
      }))
      const settingsOnly = turns.map(t => ({ ...t, request_effort: null, request_effort_at: null, service_tier: null }))
      const html = renderList(turns)
      assert.equal(html.match(/class="turn-effort"><span[^>]*>Max<\/span>/g)?.length, 6)
      assert.equal(html.match(/lucide-zap/g)?.length, 6)
      assert.equal(html.match(/<\/svg>Fast<\/span>/g)?.length, 6)
      assert.doesNotMatch(html, /conversation-token-breakdown|缓存命中|未命中输入|推理占比/)
      assert.doesNotMatch(html, /已选|>主请求<|未记录|Codex Auto Review/)
      if (active) assert.doesNotMatch(html, /class="turn-state"|data-status="running"/)
      else assert.equal(html.match(/class="turn-state" data-status="running"/g)?.length, 6)
      const settings = renderList(settingsOnly)
      assert.match(settings, /仅设置/)
      assert.doesNotMatch(settings, /turn-mode|lucide-zap|>Max</)
      const mixed = renderList(['fast', 'default', 'unknown', 'ultrafast'].map((service_tier, i) => ({ ...turns[i], service_tier })))
      assert.equal(mixed.match(/class="turn-mode"/g)?.length, 1)
      assert.equal(mixed.match(/<\/svg>Fast<\/span>/g)?.length, 1)
      assert.doesNotMatch(mixed, /标准|Ultrafast|已选/)
      assert.doesNotMatch(renderList([{ ...turns[0], service_tier_mixed: true }]), /turn-mode|lucide-zap/)
    }
  } finally {
    await server.close()
  }
})

test('recent Codex turns share a heading only for a single unpinned session', async () => {
  const server = await createPanelServer()
  try {
    const { ConversationPanel } = await server.ssrLoadModule('/src/ConversationPanel.tsx')
    const render = (sessions: string[], pinned = false) => {
      const conversations: Partial<ConversationSummary>[] = sessions.map((session_id, i) => ({
        id: 'turn-' + i, agent: 'codex', source: 'codex_local', session_id,
        status: 'completed', models: ['gpt-6.3-astra'], calls: [], call_count: 1,
        output_tokens: 42, total_tokens: 180, last_seen: '2026-10-14T01:00:00Z',
      }))
      return renderToStaticMarkup(createElement(ConversationPanel, {
        conversations, live: { active: false, turns: [], pinned, titles: { a: '会话甲', b: '会话乙' }, select() {}, switchTo() {} },
      }))
    }
    const group = render(['a', 'a'])
    assert.equal(group.match(/>会话甲</g)?.length, 1)
    assert.equal(group.match(/>GPT-6\.3-Astra</g)?.length, 2)
    assert.doesNotMatch(render(['a', 'a'], true), />会话甲</)
    const mixed = render(['a', 'b'])
    assert.match(mixed, />会话甲</)
    assert.match(mixed, />会话乙</)
    assert.doesNotMatch(mixed, /class="turn-session"/)
  } finally {
    await server.close()
  }
})

test('activity rows only offer expansion when the source has additional information', async () => {
  const server = await createPanelServer()
  try {
    const { ConversationPanel } = await server.ssrLoadModule('/src/ConversationPanel.tsx')
    const render = (extra: Partial<ConversationSummary> = {}) => renderToStaticMarkup(createElement(ConversationPanel, {
      conversations: [{
        id: 'turn-ab302821', agent: 'deepseek', source: 'deepseek_local', session_id: 'session-a',
        models: ['deepseek-v4'], status: 'completed', last_seen: '2026-10-14T01:00:00Z',
        call_count: 0, calls: [], ...extra,
      }],
    }))
    const activity = render()
    assert.match(activity, /ab302821/)
    assert.match(activity, /已完成/)
    assert.doesNotMatch(activity, /<details|conversation-chevron/)
    assert.match(render({ input_tokens: 42 }), /<details class="conversation-row"/)
    assert.match(render({ duration_scope: 'conversation', boundary_complete: true, duration_ms: 4200 }), /<details class="conversation-row"/)
  } finally {
    await server.close()
  }
})

test('folded details expose their real state, defer expensive rows and keep form fields', async () => {
  const server = await createPanelServer()
  try {
    const { Disclosure } = await server.ssrLoadModule('/src/Disclosure.tsx')
    const render = (open: boolean, lazy = true) => renderToStaticMarkup(createElement(
      Disclosure, { className: 'disclosure', open, lazy },
      createElement('summary', { 'aria-label': '更多选项' }, '高级'),
      createElement('input', { name: 'timeout', defaultValue: 60 }),
    ))
    const closed = render(false)
    assert.match(closed, /<summary aria-label="更多选项" aria-expanded="false">高级<\/summary>/)
    assert.doesNotMatch(closed, / open=""|<input/)
    const expanded = render(true)
    assert.match(expanded, /<details [^>]* open=""/)
    assert.match(expanded, /aria-expanded="true"/)
    assert.match(expanded, /<input [^>]*name="timeout"/)
    assert.doesNotMatch(expanded, / inert=/)
    const form = render(false, false)
    assert.match(form, / inert=""/)
    assert.match(form, /<input [^>]*name="timeout"/)
  } finally {
    await server.close()
  }
})
