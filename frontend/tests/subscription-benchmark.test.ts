import assert from 'node:assert/strict'
import test from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import type { Connection } from '../src/types.ts'

test('subscription channels offer check and benchmark with a fixed model', async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    appType: 'custom', optimizeDeps: { noDiscovery: true, include: [] },
  })
  try {
    const { SettingsPanel } = await server.ssrLoadModule('/src/panels.tsx')
    const { ModelPicker } = await server.ssrLoadModule('/src/ModelPicker.tsx')
    const api: Connection = { id: 'api', name: 'API', protocol: 'chat_completions', base_url: 'http://localhost/v1', model: 'test-model' }
    const subscriptions: Connection[] = (['codex', 'qoder'] as const).map(source => ({
      ...api, id: 'subscription-' + source, name: source, model: source + '-default', source_kind: `${source}_cli`,
    }))
    const connections = [...subscriptions, api]
    const html = renderToStaticMarkup(createElement(SettingsPanel, { connections, locked: false }))
    for (const channel of connections) {
      assert.ok(html.includes(`aria-label="检查连接 ${channel.name}"`))
      assert.ok(html.includes(`aria-label="测速 ${channel.name}"`))
      const editable = channel === api
      assert.equal(html.includes(`aria-label="编辑渠道 ${channel.name}"`), editable)
      const picker = renderToStaticMarkup(createElement(ModelPicker, { connections: [channel], selections: {} }))
      assert.equal(picker.includes('搜索或输入模型 ID'), editable)
      assert.equal(picker.includes('本机订阅使用客户端的默认模型'), !editable)
      assert.ok(picker.includes(`title="${channel.model}"`))
    }
  } finally {
    await server.close()
  }
})
