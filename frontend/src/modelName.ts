// Presentation only. Filtering, API requests and persisted choices keep the original ID.
export function modelName(value: string | null | undefined) {
  if (!value) return ''
  return value
    .replace(/^minimax\/(?=minimax[-.])/i, '')
    .replace(/\bgpt(?=[-\s\d]|$)/gi, 'GPT')
    .replace(/\b(astra|sol|luna|terra|codex|flash|pro|mini|nano)(?=[-\s./]|$)/gi,
      word => word[0].toUpperCase() + word.slice(1).toLowerCase())
    .replace(/\bminimax(?=[-.\s]|$)/gi, 'MiniMax')
    .replace(/\bdeepseek(?=[-.\s]|$)/gi, 'DeepSeek')
    .replace(/^Codex-auto-review$/i, 'Codex Auto Review')
}
