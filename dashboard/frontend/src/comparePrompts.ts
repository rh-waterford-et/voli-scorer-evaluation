import type { RunDetail } from './types'

export function isTranscription(detail: RunDetail): boolean {
  return detail.params?.endpoint === '/v1/audio/transcriptions' ||
    (detail.results?.endpoint ?? '').includes('/v1/audio/transcriptions')
}

export function transcriptionModeState(details: RunDetail[]): { mismatch: boolean; unknown: boolean } {
  const modes = details.filter(isTranscription).map((detail) =>
    detail.results?.transcription_stream ?? detail.params?.transcription_stream ?? null,
  )
  return {
    mismatch: modes.includes(true) && modes.includes(false),
    unknown: modes.includes(null),
  }
}

// Comparison key for a prompt sequence. A single prompt is its own key; a
// sequence is serialized as a JSON array so prompt boundaries and order are
// preserved — one multiline prompt and two cycled prompts never compare equal.
function promptKey(prompts: string[]): string {
  if (prompts.length === 1) return prompts[0].trim() || '(script default)'
  return JSON.stringify(prompts)
}

// Rerank runs: the ordered document list is the cost-dominating workload
// input. Serialized as a JSON array so boundaries and order are preserved;
// null means the run is a rerank run whose document metadata is missing.
export function documentsOf(detail: RunDetail): string | null | undefined {
  const isRerank =
    detail.params?.endpoint === '/v1/rerank' ||
    (detail.results?.endpoint ?? '').endsWith('/v1/rerank')
  if (!isRerank) return undefined
  const documents = detail.results?.rerank_documents
  if (Array.isArray(documents) && documents.length) return JSON.stringify(documents)
  return null
}

export function promptOf(detail: RunDetail): string | null {
  // The effective prompt sequence recorded in the results takes precedence
  // over run parameters: it is what was actually sent, and a dashboard run
  // and a CLI report that sent the same prompts compare equal. Parameters
  // are the fallback when no effective sequence was recorded.
  const recorded = detail.results?.prompts
  if (Array.isArray(recorded) && recorded.length) return promptKey(recorded)
  if (detail.params) {
    const text = (detail.params.prompts_text ?? '').trim()
    if (text) return promptKey(text.split('\n').map((line) => line.trim()).filter(Boolean))
    const single = (detail.params.prompt ?? '').trim()
    if (single) return single
    return isTranscription(detail) ? '(no hint)' : '(script default)'
  }
  if (isTranscription(detail) && Array.isArray(detail.results?.transcription_hints)) {
    return detail.results.transcription_hints.join('\n').trim() || '(no hint)'
  }
  return null
}
