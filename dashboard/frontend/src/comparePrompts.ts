import type { RunDetail } from './types'

// Speech-to-text runs — transcription or translation. Same machinery and
// confounders (input audio, hints, output mode); the routes stay distinct,
// so a transcriptions run never compares equal to a translations run.
export function isTranscription(detail: RunDetail): boolean {
  return detail.params?.endpoint === '/v1/audio/transcriptions' ||
    detail.params?.endpoint === '/v1/audio/translations' ||
    (detail.results?.endpoint ?? '').includes('/v1/audio/transcriptions') ||
    (detail.results?.endpoint ?? '').endsWith('/v1/audio/translations')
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

// Speech runs. Exact route match on both shapes (params endpoint and the
// full results URL): endsWith('/v1/audio/speech') never matches the batch
// endpoint, so a future /v1/audio/speech/batch run cannot inherit this
// single-request mode.
export function isSpeechRun(detail: RunDetail): boolean {
  return detail.params?.endpoint === '/v1/audio/speech' ||
    (detail.results?.endpoint ?? '').endsWith('/v1/audio/speech')
}

// A speech run's delivery mode: "non-streaming" when recorded, otherwise
// streaming. Every speech run made by this tool before the mode field
// existed was streaming, so a missing field means streaming rather than
// unknown.
export function speechModeOf(detail: RunDetail): boolean {
  return detail.results?.speech_stream ?? detail.params?.speech_stream ?? true
}

export function speechModeState(details: RunDetail[]): { mismatch: boolean } {
  const modes = details.filter(isSpeechRun).map(speechModeOf)
  return { mismatch: modes.includes(true) && modes.includes(false) }
}

// Batch speech runs: the recorded batch-level settings are part of the
// workload. Voice changes conditioning and format changes encoding and
// transfer time included in client-observed E2E, so differing values make
// the comparison not equivalent. Scoped to batch speech only.
export function isSpeechBatchRun(detail: RunDetail): boolean {
  return detail.params?.endpoint === '/v1/audio/speech/batch' ||
    (detail.results?.endpoint ?? '').endsWith('/v1/audio/speech/batch')
}

export function speechBatchSettingsState(details: RunDetail[]): { voiceMismatch: boolean; formatMismatch: boolean } {
  const batchRuns = details.filter(isSpeechBatchRun)
  const voiceOf = (detail: RunDetail) => detail.results?.voice ?? detail.params?.voice ?? null
  const formatOf = (detail: RunDetail) =>
    detail.results?.response_format ?? detail.params?.audio_format ?? null
  const voices = new Set(batchRuns.map((detail) => voiceOf(detail)))
  const formats = new Set(batchRuns.map((detail) => formatOf(detail)))
  return {
    voiceMismatch: voices.size > 1,
    formatMismatch: formats.size > 1,
  }
}

// Single speech runs: voice and format are recorded for new runs; older
// runs (and dashboard runs whose form fields were left blank) carry no
// value, which is unknown, not a confirmed difference. A null next to a
// known value must therefore not count as a mismatch — the same policy as
// image sizes. Recorded values win over explicit form values. An empty
// string is a missing value too: the backend omits empty voice and format
// flags, so a legacy run storing "" recorded nothing.
export function speechSettingsState(details: RunDetail[]): {
  voiceMismatch: boolean
  formatMismatch: boolean
  voiceUnknown: number
  formatUnknown: number
} {
  const nonEmpty = (value: string | null | undefined): string | null =>
    value != null && value !== '' ? value : null
  const speechRuns = details.filter(isSpeechRun)
  const voiceOf = (detail: RunDetail) =>
    nonEmpty(detail.results?.voice) ?? nonEmpty(detail.params?.voice)
  const formatOf = (detail: RunDetail) =>
    nonEmpty(detail.results?.response_format) ?? nonEmpty(detail.params?.audio_format)
  const voices = speechRuns.map(voiceOf)
  const formats = speechRuns.map(formatOf)
  const knownVoices = Array.from(new Set(voices.filter((value): value is string => value != null)))
  const knownFormats = Array.from(new Set(formats.filter((value): value is string => value != null)))
  return {
    voiceMismatch: knownVoices.length > 1,
    formatMismatch: knownFormats.length > 1,
    voiceUnknown: voices.filter((value) => value == null).length,
    formatUnknown: formats.filter((value) => value == null).length,
  }
}

// Comparison key for a prompt sequence. A single prompt is its own key; a
// sequence is serialized as a JSON array so prompt boundaries and order are
// preserved — one multiline prompt and two cycled prompts never compare equal.
function promptKey(prompts: string[]): string {
  if (prompts.length === 1) return prompts[0].trim() || '(script default)'
  return JSON.stringify(prompts)
}

// Chat-completions runs. The endpoint appears both as the run parameter and
// as the recorded results endpoint (a full URL for imported reports).
export function isChatRun(detail: RunDetail): boolean {
  return detail.params?.endpoint === '/v1/chat/completions' ||
    (detail.results?.endpoint ?? '').endsWith('/v1/chat/completions')
}

export function chatWorkload(detail: RunDetail): 'chat' | 'ocr' | 'audio' {
  const workload = detail.results?.workload ?? detail.params?.workload
  return workload === 'ocr' || workload === 'audio' ? workload : 'chat'
}

export function isAudioChat(detail: RunDetail): boolean {
  return isChatRun(detail) && chatWorkload(detail) === 'audio'
}

export function audioChatInputOf(detail: RunDetail): string | null | undefined {
  if (!isAudioChat(detail)) return undefined
  const audio = detail.results?.chat_audio ?? detail.params?.input_info
  return audio?.sha256 ? JSON.stringify([audio.sha256, audio.duration_seconds ?? null]) : null
}

export function audioChatToolsOf(detail: RunDetail): string | null | undefined {
  if (!isAudioChat(detail)) return undefined
  return detail.results?.chat_tools ? JSON.stringify(detail.results.chat_tools) : null
}

export function isOcrChat(detail: RunDetail): boolean {
  return isChatRun(detail) && chatWorkload(detail) === 'ocr'
}

// Chat runs mix the plain and OCR workloads: different benchmark inputs
// (text prompt vs inline image plus extraction prompt), so the comparison
// is not equivalent.
export function chatWorkloadState(details: RunDetail[]): { mismatch: boolean } {
  const workloads = details.filter(isChatRun).map(chatWorkload)
  return { mismatch: new Set(workloads).size > 1 }
}

// OCR runs: the inline input image dominates request cost. Hash comes from
// the saved results (works for imported reports) or the run params; null =
// missing metadata, undefined = not an OCR run.
export function ocrImageHashOf(detail: RunDetail): string | null | undefined {
  if (!isOcrChat(detail)) return undefined
  return (
    detail.results?.ocr_image?.sha256 ??
    detail.params?.input_info?.sha256 ??
    null
  )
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
  //
  // Batch speech always serializes the full ordered item array, including
  // one-item batches: a single prompt whose text happens to equal a JSON
  // array serialization must never collide with a multi-item list.
  const batch = isSpeechBatchRun(detail)
  const key = (prompts: string[]) => (batch ? JSON.stringify(prompts) : promptKey(prompts))
  const recorded = detail.results?.prompts
  if (Array.isArray(recorded) && recorded.length) return key(recorded)
  if (detail.params) {
    const text = (detail.params.prompts_text ?? '').trim()
    if (text) return key(text.split('\n').map((line) => line.trim()).filter(Boolean))
    const single = (detail.params.prompt ?? '').trim()
    if (single) return batch ? JSON.stringify([single]) : single
    return isTranscription(detail) ? '(no hint)' : '(script default)'
  }
  if (isTranscription(detail) && Array.isArray(detail.results?.transcription_hints)) {
    // Legacy reports predate the recorded prompt sequence. Every nonempty
    // hint list goes through the same key helper as recorded prompts, so
    // the same hints compare equal in an old and a new report — including
    // a whitespace-only hint, which the helper maps to its empty label.
    // An empty list is no hint.
    const hints = detail.results.transcription_hints
    return hints.length ? promptKey(hints) : '(no hint)'
  }
  return null
}

// Route for scorer-caveat selection: dashboard params first, otherwise
// derived from the imported report's full endpoint URL. The batch speech
// route is matched explicitly before single speech — an includes() match
// would resolve imported batch reports to the single-request caveats and
// lose the token-load diagnostic.
export function comparisonRouteOf(detail: RunDetail): string {
  return detail.params?.endpoint ??
    (detail.results?.endpoint?.includes('/v1/audio/transcriptions')
      ? '/v1/audio/transcriptions'
      : detail.results?.endpoint?.endsWith('/v1/audio/translations')
      ? '/v1/audio/translations'
      : detail.results?.endpoint?.endsWith('/v1/audio/speech/batch')
      ? '/v1/audio/speech/batch'
      : detail.results?.endpoint?.includes('/v1/images/edits')
      ? '/v1/images/edits'
      : detail.results?.endpoint?.includes('/v1/images/generations')
      ? '/v1/images/generations'
      : detail.results?.endpoint?.includes('/v1/embeddings')
      ? '/v1/embeddings'
      : detail.results?.endpoint?.includes('/v1/audio/speech')
      ? '/v1/audio/speech'
      : detail.results?.endpoint?.endsWith('/v1/completions')
      ? '/v1/completions'
      : detail.results?.endpoint?.endsWith('/v1/rerank')
      ? '/v1/rerank'
      : '/v1/chat/completions')
}
