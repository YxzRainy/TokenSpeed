import { modelName } from './modelName'
import { useEffect, useState } from 'react'
import { LoaderCircle, Plus, RefreshCw } from 'lucide-react'
import { api, isCliBridge } from './api'
import { ModalFrame } from './ModalFrame'
import { useContentMotion } from './useContentMotion'
import type { Connection, ModelCatalog } from './types'

export type ModelSelection = Record<string, string[]>

export function ModelPicker({ connections, selections, onSave, onClose }: { connections: Connection[]; selections: ModelSelection; onSave: (selections: ModelSelection) => void; onClose: () => void }) {
  const [draft, setDraft] = useState<ModelSelection>(() => Object.fromEntries(connections.map(c => [c.id, selections[c.id] ?? [c.model]])))
  const [activeId, setActiveId] = useState(connections[0]?.id || '')
  const [catalog, setCatalog] = useState<ModelCatalog | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [search, setSearch] = useState('')
  const [reload, setReload] = useState(0)
  const [listHeight, setListHeight] = useState<number>()
  const list = useContentMotion(search ? null : loading, 'translateY(-3px)', undefined, true)
  const connection = connections.find(c => c.id === activeId)
  const fixed = !!connection && isCliBridge(connection)
  const count = connections.reduce((sum, c) => sum + (draft[c.id]?.length || 0), 0)

  useEffect(() => {
    // Keep the search field and footer in place during a refresh or filter.
    // Once the new catalog arrives, size the dialog to its actual contents.
    setListHeight(list.current?.offsetHeight)
    setSearch(''); setCatalog(null); setError('')
    if (!connection || fixed) { setLoading(false); return }
    const controller = new AbortController()
    setLoading(true)
    void api<ModelCatalog>('/api/models/discover', { method: 'POST', signal: controller.signal, body: JSON.stringify({ connection_id: connection.id, base_url: connection.base_url, protocol: connection.protocol }) }).then(value => {
      if (!controller.signal.aborted) setCatalog(value)
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '模型列表不可用，可手动添加。')
    }).finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [connection, fixed, reload, list])

  const toggle = (model: string) => {
    if (!connection) return
    setDraft(current => {
      const chosen = current[connection.id] || []
      if (!chosen.includes(model) && count >= 20) return current
      return { ...current, [connection.id]: chosen.includes(model) ? chosen.filter(id => id !== model) : [...chosen, model] }
    })
  }
  const addManual = () => {
    const model = search.trim()
    if (!connection || !model || model.length > 200 || count >= 20) return
    setDraft(current => ({ ...current, [connection.id]: [...new Set([...(current[connection.id] || []), model])] }))
    setSearch('')
  }
  const models = !connection ? [] : fixed ? [connection.model] :
    [...new Set([connection.model, ...(draft[connection.id] || []), ...(catalog?.models.map(m => m.id) || [])])]
      .filter(model => model.toLowerCase().includes(search.trim().toLowerCase()))

  const addable = !fixed && !!search.trim() && !models.includes(search.trim()) && count < 20
  return <ModalFrame title="选择模型" className="model-picker" onClose={onClose}>
    <div className="modal-content">
      {connections.length > 1 && <label className="model-channel"><span>渠道</span><select value={activeId} onChange={event => setActiveId(event.target.value)}>{connections.map(c => <option key={c.id} value={c.id}>{c.name} · {draft[c.id]?.length || 0} 个模型</option>)}</select></label>}
      {connections.length === 1 && <p className="model-channel-name">{connection?.name}</p>}
      {fixed ? <p className="field-hint">本机订阅使用客户端的默认模型。</p> : <div className="model-search">
        <input aria-label="搜索模型" placeholder="搜索或输入模型 ID" type="search" value={search} maxLength={200}
          onChange={event => {
            if (!search) setListHeight(list.current?.offsetHeight)
            setSearch(event.target.value)
          }}
          onKeyDown={event => {
            if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
            event.preventDefault()
            if (addable) addManual()
            else if (models.includes(search.trim())) toggle(search.trim())
          }} />
        <button className="icon-button" aria-label="重新获取模型" title="重新获取模型" disabled={loading} onClick={() => setReload(value => value + 1)}>
          {loading ? <LoaderCircle size={18} className="spin" /> : <RefreshCw size={18} />}
        </button>
      </div>}
      {error && <p className="field-hint" role="status">{error}</p>}
      {catalog?.truncated && <p className="field-hint">仅显示部分模型，也可手动添加。</p>}
      <div className="model-catalog" role="group" aria-label="可选模型" aria-busy={loading}
        ref={list} style={{ height: loading || search ? listHeight : undefined }}>
        {addable && <button className="text-button add-model" onClick={addManual}><Plus size={15} />添加 {search.trim()}</button>}
        {models.map(model => <label key={model} className={`model-choice ${draft[activeId]?.includes(model) ? 'chosen' : ''}`}><input type="checkbox" aria-label={`选择模型 ${modelName(model)}`} checked={draft[activeId]?.includes(model) || false} disabled={count >= 20 && !draft[activeId]?.includes(model)} onChange={() => toggle(model)} /><span title={model}>{modelName(model)}</span></label>)}{!models.length && !addable && !loading && <p className="field-hint">没有匹配的模型</p>}</div>
    </div>
    <div className="modal-footer model-picker-footer"><span className="muted">已选 {count} / 20</span><button className="button" onClick={() => setDraft(Object.fromEntries(connections.map(c => [c.id, [c.model]])))}>恢复默认</button><button className="button primary" disabled={!count || count > 20} onClick={() => onSave(draft)}>完成</button></div>
  </ModalFrame>
}
