import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { MetricBarChart, chartColors } from '../components/Charts'
import HelpHint from '../components/HelpHint'
import ScorerWarning from '../components/ScorerWarning'
import { startWarningChecks } from '../warningChecks'
import { api } from '../api'
import { useTheme } from '../theme'
import type { ProfilesCheckResponse, RunDetail, ScriptRun } from '../types'
import { comparisonState, runCoverageOf, coverageLabel, coverageAdvisory, countProfilesWithValue, type CoverageEntry } from '../comparisonPolicy'
import { METRIC_LABELS, METRIC_ORDER, fmtMs, loadLabel } from '../format'
import { isTranscription, promptOf, transcriptionModeState, speechModeState, speechSettingsState, speechBatchSettingsState, comparisonRouteOf, documentsOf, isOcrChat, isAudioChat, chatWorkload, audioChatInputOf, audioChatToolsOf, chatWorkloadState, ocrImageHashOf } from '../comparePrompts'

type Stat = 'mean' | 'p50' | 'p99'

interface SelectedItem {
  runId: string
  profile: string
}

// Items are `${runId}@${profile}` — the comparison unit is one scheduling
// profile within one run, so profiles from suite runs and standalone runs
// can be mixed freely.
function parseItems(raw: string | null): SelectedItem[] {
  return (raw ?? '')
    .split(',')
    .filter(Boolean)
    .map((entry) => decodeURIComponent(entry))
    .map((entry) => {
      const separator = entry.indexOf('@')
      if (separator < 0) return null
      return { runId: entry.slice(0, separator), profile: entry.slice(separator + 1) }
    })
    .filter((item): item is SelectedItem => item != null && !!item.runId && !!item.profile)
}

function shortLabel(detail: RunDetail, index: number): string {
  const base = (detail.name || detail.id).replace(/\s+/g, ' ').slice(0, 18)
  return `${index + 1}: ${base}`
}

export default function Compare() {
  const [searchParams] = useSearchParams()
  const items = useMemo(() => parseItems(searchParams.get('items')), [searchParams])
  const runIds = useMemo(() => Array.from(new Set(items.map((item) => item.runId))), [items])

  const [runsById, setRunsById] = useState<Record<string, RunDetail>>({})
  const [error, setError] = useState<string | null>(null)
  const [metric, setMetric] = useState('e2e_ms')
  const [stat, setStat] = useState<Stat>('p50')
  const [load, setLoad] = useState('')
  const [scorerCheck, setScorerCheck] = useState<ProfilesCheckResponse | null>(null)
  const [scorerWarningError, setScorerWarningError] = useState(false)

  useEffect(() => {
    if (!runIds.length) return
    setRunsById({})
    Promise.all(runIds.map((id) => api.run(id)))
      .then((results) => {
        const map: Record<string, RunDetail> = {}
        for (const detail of results) map[detail.id] = detail
        setRunsById(map)
        setError(null)
      })
      .catch((cause) => setError(String(cause)))
  }, [runIds])

  const details = useMemo(
    () =>
      runIds
        .map((id) => runsById[id])
        .filter((detail): detail is RunDetail => detail != null && !!detail.results?.runs?.length),
    [runIds, runsById],
  )

  // Scorer operability for the compared profiles (first run's endpoint; a
  // real endpoint mismatch is flagged separately by the confounder check).
  const comparisonEndpoint = useMemo(() => {
    if (!details.length) return null
    return comparisonRouteOf(details[0])
  }, [details])

  useEffect(() => {
    if (!details.length || !comparisonEndpoint) return
    const endpoint = comparisonEndpoint
    // Chat completions has workload-conditional caveats; the first run's
    // workload selects them (a chat-vs-OCR mix is flagged by the confounder
    // check below).
    const workload = comparisonEndpoint === '/v1/chat/completions'
      ? chatWorkload(details[0])
      : undefined
    setScorerCheck(null)
    setScorerWarningError(false)
    return startWarningChecks({
      local: () => api.builtinProfiles().then((result) => api.localProfileCheck(endpoint, result.profiles, workload)),
      live: () => api.profileCheck(endpoint, {
        namespace: details[0].params?.namespace ?? 'vllm-omni-validation',
        epp_deployment: details[0].params?.epp_deployment ?? 'endpoint-picker-epp',
        epp_container: details[0].params?.epp_container ?? 'epp',
      }, workload),
      onResult: (result) => { setScorerCheck(result); setScorerWarningError(false) },
      onLocalError: () => setScorerWarningError(true),
      onLocalDone: () => {},
      onLiveStatus: () => {},
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [details, comparisonEndpoint])

  const isItemSelected = (runId: string, profile: string) =>
    items.some((item) => item.runId === runId && item.profile === profile)

  const selectedRunsOf = (detail: RunDetail): ScriptRun[] =>
    (detail.results?.runs ?? []).filter((run) => isItemSelected(detail.id, run.profile))

  const allRuns = useMemo(
    () => details.flatMap((detail) => selectedRunsOf(detail)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [details, items],
  )
  const isCompletionsRun = (detail: RunDetail): boolean =>
    detail.params?.endpoint === '/v1/completions' ||
    (detail.results?.endpoint ?? '').endsWith('/v1/completions')
  // Completions: TTFO equals TTFT (no reasoning split), so it is hidden when
  // every selected run is a completions run.
  const allCompletions = details.length > 0 && details.every(isCompletionsRun)
  const metricKeys = useMemo(
    () => METRIC_ORDER.filter(
      (key) => !(allCompletions && key === 'ttfo_ms') && allRuns.some((run) => (run.metrics?.[key]?.n ?? 0) > 0),
    ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allRuns, allCompletions],
  )
  const loads = useMemo(
    () => Array.from(new Set(allRuns.map((run) => loadLabel(run)))).sort(),
    [allRuns],
  )
  const profiles = useMemo(
    () => Array.from(new Set(allRuns.map((run) => run.profile))).sort(),
    [allRuns],
  )

  useEffect(() => {
    if (!metricKeys.includes(metric) && metricKeys.length) {
      setMetric(metricKeys.includes('e2e_ms') ? 'e2e_ms' : metricKeys[metricKeys.length - 1])
    }
    if (!loads.includes(load) && loads.length) setLoad(loads[0])
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [metricKeys, loads])

  const findRun = (detail: RunDetail, profile: string): ScriptRun | undefined =>
    selectedRunsOf(detail).find((run) => run.profile === profile && loadLabel(run) === load)

  const cellValue = (detail: RunDetail, profile: string): number | null => {
    const run = findRun(detail, profile)
    return run ? run.metrics?.[metric]?.[stat] ?? null : null
  }

  // Confounders that can dominate latency differences between runs. Runs
  // without stored settings count as unknown and only confirmed differences
  // (two or more distinct known values) warn.
  const promptPreview = (value: string) => {
    const flat = value.replace(/\s+/g, ' ').trim()
    return flat.length > 64 ? `${flat.slice(0, 61)}…` : flat
  }
  const sessionOf = (detail: RunDetail): number | null =>
    detail.params ? detail.params.session_length ?? 0 : null
  // Requested size; null = server default or missing report metadata,
  // undefined = not an image run.
  const isImageRun = (detail: RunDetail): boolean =>
    detail.params?.endpoint === '/v1/images/edits' ||
    detail.params?.endpoint === '/v1/images/generations' ||
    (detail.results?.endpoint ?? '').includes('/v1/images/edits') ||
    (detail.results?.endpoint ?? '').includes('/v1/images/generations')
  const imageSizeOf = (detail: RunDetail): string | null | undefined => {
    if (!isImageRun(detail)) return undefined
    return (detail.params?.image_size ?? detail.results?.image_size ?? '').trim() || null
  }
  const imageSizes = details.map(imageSizeOf)
  // Edit runs: the input image dominates request cost. Hash comes from the
  // saved results (works for imported reports) or the run params; null =
  // missing metadata, undefined = not an edit run.
  const editImageHashOf = (detail: RunDetail): string | null | undefined => {
    const isEdit =
      detail.params?.endpoint === '/v1/images/edits' ||
      (detail.results?.endpoint ?? '').includes('/v1/images/edits')
    if (!isEdit) return undefined
    return (
      detail.results?.edit_image?.sha256 ??
      detail.params?.input_info?.sha256 ??
      null
    )
  }
  const editImageHashes = details.map(editImageHashOf)
  // Transcription runs: the input audio dominates request cost the same way.
  const audioHashOf = (detail: RunDetail): string | null | undefined => {
    const isStt =
      detail.params?.endpoint === '/v1/audio/transcriptions' ||
      detail.params?.endpoint === '/v1/audio/translations' ||
      (detail.results?.endpoint ?? '').includes('/v1/audio/transcriptions') ||
      (detail.results?.endpoint ?? '').endsWith('/v1/audio/translations')
    if (!isStt) return undefined
    return (
      detail.results?.transcribe_audio?.sha256 ??
      detail.params?.input_info?.sha256 ??
      null
    )
  }
  const audioHashes = details.map(audioHashOf)
  // Language hint: differing known languages block; one-set-one-unset warns
  // (a pinned language and the model's auto-detection may behave alike).
  const languageOf = (detail: RunDetail): string | null | undefined => {
    const isTranscription =
      detail.params?.endpoint === '/v1/audio/transcriptions' ||
      (detail.results?.endpoint ?? '').includes('/v1/audio/transcriptions')
    if (!isTranscription) return undefined
    return (detail.params?.language ?? detail.results?.language ?? '').trim() || null
  }
  const languages = details.map(languageOf)
  const modalitiesOf = (detail: RunDetail): string =>
    (detail.results?.modalities ?? []).join(',') ||
    (detail.params?.endpoint === '/v1/images/edits' ||
      detail.params?.endpoint === '/v1/images/generations'
      ? 'image'
      : detail.params?.endpoint === '/v1/audio/transcriptions' ||
        detail.params?.endpoint === '/v1/audio/translations'
      ? 'transcription'
      : detail.params?.endpoint === '/v1/embeddings'
      ? 'embedding'
      : detail.params?.modalities) ||
    '—'

  const models = Array.from(new Set(details.map((d) => d.results?.model ?? d.params?.model ?? '—')))
  const endpoints = Array.from(
    new Set(details.map((d) => d.results?.endpoint ?? d.params?.endpoint ?? '—')),
  )
  const prompts = Array.from(
    new Set(details.map(promptOf).filter((value): value is string => value != null)),
  )
  const sessions = Array.from(
    new Set(details.map(sessionOf).filter((value): value is number => value != null)),
  )
  const modalities = Array.from(new Set(details.map(modalitiesOf)))

  const mismatched: string[] = []
  if (models.length > 1) mismatched.push('models')
  if (endpoints.length > 1) mismatched.push('endpoints')
  if (prompts.length > 1) mismatched.push('prompts')
  if (modalities.length > 1) mismatched.push('output modalities')
  if (sessions.length > 1) mismatched.push(`session settings (lengths ${sessions.join(' vs ')})`)

  // Image runs: differing requested sizes dominate generation cost, so they
  // block rankings; unknown sizes (server default) only warn, because a
  // stable server default may still be comparable.
  const anyImageRun = imageSizes.some((value) => value !== undefined)
  const knownImageSizes = Array.from(new Set(imageSizes.filter((value): value is string => value != null)))
  const unknownImageSizes = imageSizes.filter((value) => value === null).length
  if (anyImageRun && knownImageSizes.length > 1) {
    mismatched.push(`image sizes (${knownImageSizes.join(' vs ')})`)
  }
  const comparisonWarnings: string[] = []
  const transcriptionModes = transcriptionModeState(details)
  const speechModes = speechModeState(details)
  const comparisonMetricLabel = (key: string) => details.length > 0 && details.every(isTranscription) && key === 'ttft_ms'
    ? 'First transcript text' : (METRIC_LABELS[key] ?? key)
  if (transcriptionModes.mismatch) {
    mismatched.push('transcription mode (streaming vs batch)')
  }
  if (speechModes.mismatch) {
    // Delivery mode changes what client-observed end-to-end includes
    // (incremental drain vs complete generation before the body), so the
    // comparison is not equivalent.
    mismatched.push('speech mode (streaming vs non-streaming)')
  }
  const batchSettings = speechBatchSettingsState(details)
  if (batchSettings.voiceMismatch) {
    mismatched.push('batch voice')
  }
  if (batchSettings.formatMismatch) {
    mismatched.push('batch audio format')
  }
  // Single speech: voice and format are recorded for new runs; older runs
  // without a recorded or form value are unknown and only warn.
  const speechSettings = speechSettingsState(details)
  if (speechSettings.voiceMismatch) {
    mismatched.push('speech voice')
  }
  if (speechSettings.formatMismatch) {
    mismatched.push('speech audio format')
  }
  if (speechSettings.voiceUnknown > 0) {
    comparisonWarnings.push(
      `${speechSettings.voiceUnknown} of the selected speech run${speechSettings.voiceUnknown === 1 ? '' : 's'} ` +
        'have no recorded voice; voices may differ between runs.',
    )
  }
  if (speechSettings.formatUnknown > 0) {
    comparisonWarnings.push(
      `${speechSettings.formatUnknown} of the selected speech run${speechSettings.formatUnknown === 1 ? '' : 's'} ` +
        'have no recorded audio format; formats may differ between runs.',
    )
  }
  if (transcriptionModes.unknown) {
    comparisonWarnings.push('Some transcription runs have unknown streaming mode; comparison may not be equivalent.')
    if (details.filter(isTranscription).length > 1) mismatched.push('unknown transcription mode')
  }
  if (anyImageRun && knownImageSizes.length <= 1 && unknownImageSizes > 0) {
    comparisonWarnings.push(
      `${unknownImageSizes} of the selected image run${unknownImageSizes === 1 ? '' : 's'} ` +
        'have an unknown image size (server default or missing metadata); sizes may differ between runs.',
    )
  }

  // Edit runs: differing input images dominate request cost and block
  // rankings; missing hashes only warn (imports or stripped metadata).
  const anyEditRun = editImageHashes.some((value) => value !== undefined)
  const knownEditHashes = Array.from(new Set(editImageHashes.filter((value): value is string => value != null)))
  const missingEditHashes = editImageHashes.filter((value) => value === null).length
  if (anyEditRun && knownEditHashes.length > 1) {
    mismatched.push('input images (different edit inputs)')
  }
  if (anyEditRun && knownEditHashes.length <= 1 && missingEditHashes > 0) {
    comparisonWarnings.push(
      `${missingEditHashes} of the selected image-edit run${missingEditHashes === 1 ? '' : 's'} ` +
        'have no recorded input-image hash; the inputs may differ between runs.',
    )
  }

  // Transcription runs: same policy for the input audio, plus the language
  // hint (differing known languages block; one-set-one-unset warns).
  const anyTranscriptionRun = audioHashes.some((value) => value !== undefined)
  const unknownTranscriptionHints = details.filter((detail) => isTranscription(detail) && promptOf(detail) === null).length
  if (unknownTranscriptionHints > 0) {
    comparisonWarnings.push(
      `${unknownTranscriptionHints} transcription run${unknownTranscriptionHints === 1 ? '' : 's'} ` +
        `${unknownTranscriptionHints === 1 ? 'has' : 'have'} no recorded prompt information; recognition hints may differ.`,
    )
  }
  const knownAudioHashes = Array.from(new Set(audioHashes.filter((value): value is string => value != null)))
  const missingAudioHashes = audioHashes.filter((value) => value === null).length
  if (anyTranscriptionRun && knownAudioHashes.length > 1) {
    mismatched.push('input audio (different transcription inputs)')
  }
  if (anyTranscriptionRun && knownAudioHashes.length <= 1 && missingAudioHashes > 0) {
    comparisonWarnings.push(
      `${missingAudioHashes} of the selected transcription run${missingAudioHashes === 1 ? '' : 's'} ` +
        'have no recorded input-audio hash; the inputs may differ between runs.',
    )
  }
  const knownLanguages = Array.from(new Set(languages.filter((value): value is string => value != null)))
  const unsetLanguages = languages.filter((value) => value === null).length
  if (anyTranscriptionRun && knownLanguages.length > 1) {
    mismatched.push(`languages (${knownLanguages.join(' vs ')})`)
  }
  if (anyTranscriptionRun && knownLanguages.length === 1 && unsetLanguages > 0) {
    comparisonWarnings.push(
      `${unsetLanguages} of the selected transcription run${unsetLanguages === 1 ? '' : 's'} ` +
        `use the model-default language while other${unsetLanguages === 1 ? '' : 's'} set ${knownLanguages[0]}; ` +
        'recognition behavior may differ.',
    )
  }

  // Completions and OCR runs: the max_tokens cap dominates request cost, so
  // differing known caps block rankings. Missing metadata only warns — the
  // script always pins a cap, so null means stripped metadata rather than a
  // server default.
  const maxTokensOf = (detail: RunDetail): number | null | undefined => {
    if (!isCompletionsRun(detail) && !isOcrChat(detail) && !isAudioChat(detail)) return undefined
    return detail.results?.max_tokens ?? detail.params?.max_tokens ?? null
  }
  const maxTokensValues = details.map(maxTokensOf)
  const anyCappedRun = maxTokensValues.some((value) => value !== undefined)
  const knownMaxTokens = Array.from(new Set(maxTokensValues.filter((value): value is number => value != null)))
  const missingMaxTokens = maxTokensValues.filter((value) => value === null).length
  if (anyCappedRun && knownMaxTokens.length > 1) {
    mismatched.push(`max_tokens caps (${knownMaxTokens.join(' vs ')})`)
  }
  if (anyCappedRun && knownMaxTokens.length <= 1 && missingMaxTokens > 0) {
    comparisonWarnings.push(
      `${missingMaxTokens} of the selected capped run${missingMaxTokens === 1 ? '' : 's'} ` +
        'have no recorded max_tokens cap; the caps may differ between runs.',
    )
  }

  // Chat runs: mixing the plain and OCR workloads compares different
  // benchmark inputs (a text prompt versus an inline image plus an
  // extraction prompt), so the comparison is not equivalent.
  const workloadState = chatWorkloadState(details)
  if (workloadState.mismatch) {
    mismatched.push('chat workloads')
  }

  // OCR runs: the inline input image dominates request cost; differing
  // recorded images block rankings, missing hashes only warn (the script
  // always records the image, so null means stripped metadata).
  const ocrHashes = details.map(ocrImageHashOf)
  const anyOcrRun = ocrHashes.some((value) => value !== undefined)
  const knownOcrHashes = Array.from(new Set(ocrHashes.filter((value): value is string => value != null)))
  const missingOcrHashes = ocrHashes.filter((value) => value === null).length
  if (anyOcrRun && knownOcrHashes.length > 1) {
    mismatched.push('input images (different OCR inputs)')
  }
  if (anyOcrRun && knownOcrHashes.length <= 1 && missingOcrHashes > 0) {
    comparisonWarnings.push(
      `${missingOcrHashes} of the selected OCR run${missingOcrHashes === 1 ? '' : 's'} ` +
        'have no recorded input-image hash; the inputs may differ between runs.',
    )
  }

  for (const [label, values] of [
    ['audio-in chat inputs', details.map(audioChatInputOf)],
    ['audio-in chat tool definitions', details.map(audioChatToolsOf)],
  ] as const) {
    if (new Set(values.filter((value) => value != null)).size > 1) mismatched.push(label)
    if (values.includes(null)) comparisonWarnings.push(`Some runs have no recorded ${label}.`)
  }

  // Rerank runs: the document list dominates request cost (one result is
  // expected per document), so differing recorded lists block rankings;
  // missing metadata only warns (the script always records the effective
  // list, so null means stripped metadata).
  const documentsValues = details.map(documentsOf)
  const anyRerankRun = documentsValues.some((value) => value !== undefined)
  const knownDocuments = Array.from(new Set(documentsValues.filter((value): value is string => value != null)))
  const missingDocuments = documentsValues.filter((value) => value === null).length
  if (anyRerankRun && knownDocuments.length > 1) {
    mismatched.push('rerank documents (different document sets)')
  }
  if (anyRerankRun && knownDocuments.length <= 1 && missingDocuments > 0) {
    comparisonWarnings.push(
      `${missingDocuments} of the selected rerank run${missingDocuments === 1 ? '' : 's'} ` +
        'have no recorded document list; the workloads may differ between runs.',
    )
  }

  const { comparable, warnings: caveatedProfiles, diagnostics: diagnosticProfiles } = comparisonState(
    mismatched, allRuns.map((run) => run.profile), scorerCheck?.profiles,
  )

  // Profiles selected from suite runs: measured alongside other profiles, so
  // sequential-execution effects (warm caches, varying load) may apply.
  const suiteRunLabels = details
    .map((detail, index) => ({ detail, index }))
    .filter(
      ({ detail }) =>
        new Set((detail.results?.runs ?? []).map((run) => run.profile)).size > 1,
    )
    .map(({ detail, index }) => shortLabel(detail, index))

  // The profile is the comparison unit; runs are measurement occasions
  // within a profile. A profile measured in several runs is represented by
  // the MEAN of its values (the minimum would cherry-pick the luckiest
  // repetition); its spread is shown in the table. Winner highlighting is
  // suppressed while the runs differ in a confounder.
  const valuesOf = (profile: string): number[] =>
    details
      .map((detail) => cellValue(detail, profile))
      .filter((value): value is number => value != null)

  const representativeOf = (profile: string): number | null => {
    const values = valuesOf(profile)
    if (!values.length) return null
    if (values.length === 1) return values[0]
    return values.reduce((total, value) => total + value, 0) / values.length
  }

  const repeatedProfiles = profiles.filter((profile) => valuesOf(profile).length > 1)

  // Coverage: request counts and the selected metric's sample count beside
  // every value. Incomplete coverage is advisory, never a block.
  const coverageEntries: CoverageEntry[] = details.flatMap((detail, index) =>
    profiles.flatMap((profile) => {
      const run = findRun(detail, profile)
      if (!run) return []
      return [{ profile, label: shortLabel(detail, index), ...runCoverageOf(run, metric) }]
    }),
  )
  const advisory = coverageAdvisory(coverageEntries, comparisonMetricLabel(metric))
  if (advisory) comparisonWarnings.push(advisory)

  // Winner highlighting needs competition: at least two distinct profiles
  // with a value for the selected metric, statistic and load (a profile
  // measured in several runs counts once; its repeats are averaged).
  const profilesWithValue = countProfilesWithValue(
    profiles.map((profile) => representativeOf(profile)),
  )

  const isLowerBetter = !metric.startsWith('unknown')
  const winningProfiles = new Set<string>()
  if (isLowerBetter && comparable && profilesWithValue >= 2) {
    let best: number | null = null
    for (const profile of profiles) {
      const value = representativeOf(profile)
      if (value != null && (best == null || value < best)) best = value
    }
    if (best != null) {
      for (const profile of profiles) {
        const value = representativeOf(profile)
        if (value != null && Math.abs(value - best) < 1e-9) winningProfiles.add(profile)
      }
    }
  }

  const palette = [
    '#3d7dc8', '#c25b4e', '#5a8a5c', '#8a6bb5', '#b58a3d',
    '#4fa3a5', '#c778a6', '#7a8a3d', '#a5506e', '#5c6bc4',
  ]
  // Chart data: one row per profile; slot0..slotN hold that profile's values
  // across runs at the selected load (color = profile, later runs rendered
  // at reduced opacity), with the run label kept for the tooltip.
  const maxSlots = Math.max(0, ...profiles.map((profile) => valuesOf(profile).length))
  const chartRows = profiles.map((profile) => {
    const row: Record<string, string | number | null> = { profile }
    let slot = 0
    details.forEach((detail, index) => {
      const value = cellValue(detail, profile)
      if (value != null) {
        row[`slot${slot}`] = value
        row[`run${slot}`] = shortLabel(detail, index)
        slot += 1
      }
    })
    return row
  })

  // Scorer composition for a profile row (from any selected run that has it).
  const scorerOf = (profile: string): string | null => {
    for (const detail of details) {
      const run = selectedRunsOf(detail).find((entry) => entry.profile === profile)
      if (run) return run.scorer
    }
    return null
  }

  if (!items.length) {
    return (
      <div>
        <h1>Compare runs</h1>
        <div className="panel muted">
          Select profiles in the History view (expand suite runs to pick individual profiles),
          then click "Compare selected".
        </div>
      </div>
    )
  }

  if (error) {
    return (
      <div>
        <h1>Compare runs</h1>
        <div className="error-text panel">{error}</div>
      </div>
    )
  }

  if (!details.length) {
    return (
      <div>
        <h1>Compare runs</h1>
        <div className="panel muted">Loading…</div>
      </div>
    )
  }

  return (
    <div>
      <div className="page-head">
        <h1>Compare runs</h1>
      </div>

      {!comparable && (
        <div className="warn-text panel">
          <strong>Not directly comparable:</strong> the selected runs differ in{' '}
          {mismatched.join(', ')} — winner highlighting is disabled.
          {' '}Latency depends heavily on input length, output modalities, and session
          behavior, so differences may reflect those settings rather than the routing profiles.
          {prompts.length > 1 && (
            <ul style={{ margin: '6px 0 0', paddingLeft: 20 }}>
              {prompts.map((prompt) => {
                const labels = details
                  .map((detail, index) => (promptOf(detail) === prompt ? shortLabel(detail, index) : null))
                  .filter((value): value is string => value != null)
                  .join(', ')
                return (
                  <li key={prompt} className="muted">
                    {labels}: “{promptPreview(prompt)}”
                  </li>
                )
              })}
            </ul>
          )}

        </div>
      )}

      {comparisonWarnings.length > 0 && (
        <div className="panel warn-text">
          <strong>Comparison caveat:</strong> {comparisonWarnings.join(' ')}
        </div>
      )}

      {scorerWarningError && <div className="panel warn-text">Scorer warnings could not be loaded.</div>}
      {caveatedProfiles.size > 0 && (
        <div className="panel warn-text">
          <strong>Scorer warnings</strong> — check these signals before interpreting results.
          A faster profile does not prove every scorer influenced routing. Warnings use the current profile configuration.
          <ul style={{ margin: '6px 0 0', paddingLeft: 20 }}>
            {Array.from(caveatedProfiles.entries()).map(([profile, check]) => (
              <li key={profile} className="muted">
                <span className="mono">{profile}</span>: {check.reasons.join(' ')}{' '}
                <ScorerWarning reasons={check.reasons} details={check.details} detailsOnly />
              </li>
            ))}
          </ul>
        </div>
      )}
      {diagnosticProfiles.size > 0 && (
        <div className="panel warn-text">
          <strong>Diagnostic caveat:</strong> {diagnosticProfiles.size} of the compared
          profile{diagnosticProfiles.size === 1 ? '' : 's'} use{' '}
          scorer{diagnosticProfiles.size === 1 ? '' : 's'} whose input signal provably cannot
          exist for this endpoint on current router builds (the request is forwarded unparsed).
          Any highlight marks the lowest observed latency — it does not demonstrate that
          those scorers influenced routing, and a latency difference cannot be attributed to
          them on this path. Treat the ranking as diagnostic, and evaluate replica selection
          with a verified signal such as active request count.
          <ul style={{ margin: '6px 0 0', paddingLeft: 20 }}>
            {Array.from(diagnosticProfiles.entries()).map(([profile, check]) => (
              <li key={profile} className="muted">
                <span className="mono">{profile}</span>: {check.reasons.join(' ')}{' '}
                <ScorerWarning reasons={check.reasons} details={check.details} detailsOnly />
              </li>
            ))}
          </ul>
        </div>
      )}

      {suiteRunLabels.length > 0 && (
        <div className="panel warn-text">
          <strong>Measured within suite runs:</strong> {suiteRunLabels.join(', ')} benchmark
          multiple profiles sequentially, so these values may carry execution-order effects
          (warm caches, varying cluster load). They remain comparable — just treat small
          differences with care, and prefer repeated runs when a verdict matters.
        </div>
      )}

      <div className="panel">
        <p className="muted" style={{ marginTop: 0 }}>
          Comparing {profiles.length} profile{profiles.length === 1 ? '' : 's'} from{' '}
          {details.length} run{details.length === 1 ? '' : 's'}
          {repeatedProfiles.length > 0
            ? `, of which ${repeatedProfiles.length} ${
                repeatedProfiles.length === 1 ? 'is' : 'are'
              } measured in more than one run`
            : ''}
          .
        </p>
        <div className="actions">
          <label>
            Metric
            <HelpHint text="Which latency metric to compare across the selected profiles." />
            <select value={metric} onChange={(e) => setMetric(e.target.value)}>
              {metricKeys.map((key) => (
                <option key={key} value={key}>{comparisonMetricLabel(key)}</option>
              ))}
            </select>
          </label>
          <label>
            Statistic
            <HelpHint text="Which summary statistic to compare: mean (average), p50 (median), or p99 (tail)." />
            <select value={stat} onChange={(e) => setStat(e.target.value as Stat)}>
              <option value="mean">mean</option>
              <option value="p50">p50</option>
              <option value="p99">p99</option>
            </select>
          </label>
          <label>
            Load
            <HelpHint text="Only profile runs at this load setting (requests × concurrency) are compared." />
            <select value={load} onChange={(e) => setLoad(e.target.value)}>
              {loads.map((value) => (
                <option key={value} value={value}>{value}</option>
              ))}
            </select>
          </label>
        </div>

        <div className="table-wrap">
          <table className="data">
            <thead>
              <tr>
                <th>Profile</th>
                {details.map((detail, index) => (
                  <th key={detail.id} className="num" title={detail.id}>
                    {shortLabel(detail, index)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {profiles.map((profile) => {
                const scorer = scorerOf(profile)
                const values = valuesOf(profile)
                const repeated = values.length > 1
                const mean = repeated
                  ? values.reduce((total, value) => total + value, 0) / values.length
                  : null
                const spread = repeated ? Math.max(...values) - Math.min(...values) : null
                return (
                  <tr key={profile}>
                    <td className={`mono${winningProfiles.has(profile) ? ' best' : ''}`}>
                      {profile}
                      {scorer && <div className="cell-sub muted">{scorer}</div>}
                      {repeated && mean != null && spread != null && (
                        <div className="cell-sub muted">
                          mean {fmtMs(mean)} · spread {fmtMs(spread)} across {values.length} runs
                        </div>
                      )}
                    </td>
                    {details.map((detail) => {
                      const value = cellValue(detail, profile)
                      const run = findRun(detail, profile)
                      const isBest = value != null && !repeated && winningProfiles.has(profile)
                      return (
                        <td key={detail.id} className={`num${isBest ? ' best' : ''}`}>
                          {fmtMs(value)}
                          {run && (
                            <div className="cell-sub muted" title="Request coverage (valid out of submitted) and the selected metric's sample count — distinct signals: a metric can have several samples per request, or none while every request succeeded.">
                              {coverageLabel(runCoverageOf(run, metric))}
                            </div>
                          )}
                        </td>
                      )
                    })}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        <p className="muted">
          {comparable ? (
            profilesWithValue >= 2 ? (
              <>
                The profile with the lowest observed latency is highlighted in the Profile column
                {repeatedProfiles.length > 0
                  ? '; profiles measured in more than one run are ranked by their mean (shown under the profile name)'
                  : ''}
                . The highlight marks observed latency only; it does not establish which scorer
                drove the result.
              </>
            ) : profilesWithValue === 1 ? (
              <>
                Only one profile has a value for {comparisonMetricLabel(metric)} · {stat} at
                load {load || '—'} — no winner is highlighted.
              </>
            ) : (
              <>
                No profiles have a value for {comparisonMetricLabel(metric)} · {stat} at
                load {load || '—'}.
              </>
            )
          ) : (
            <>
              Winner highlighting is disabled because the runs differ in {mismatched.join(', ')}.
            </>
          )}{' '}
          Empty cells are not part of the selection or have no data at the chosen load; a cell
          showing coverage without a value means no value was recorded for this metric.
        </p>
      </div>

      <div className="panel">
        <h2>
          {comparisonMetricLabel(metric)} · {stat} · load {load || '—'}
        </h2>
        <MetricBarChartWrapper
          chartRows={chartRows}
          maxSlots={maxSlots}
          palette={palette}
          metricLabel={comparisonMetricLabel(metric)}
          stat={stat}
        />
      </div>
    </div>
  )
}

// Custom tooltip: profile name on top; a single measurement shows just the
// metric value, repeated measurements list one line per run.
function CompareTooltip({
  active,
  payload,
  label,
  colors,
  metricLabel,
}: {
  active?: boolean
  payload?: any[]
  label?: string | number
  colors: ReturnType<typeof chartColors>
  metricLabel: string
}) {
  if (!active || !payload?.length) return null
  const row = payload[0]?.payload
  if (!row) return null
  const slots: { value: number; run: string }[] = []
  let index = 0
  while (row[`slot${index}`] != null) {
    slots.push({ value: Number(row[`slot${index}`]), run: String(row[`run${index}`]) })
    index += 1
  }
  if (!slots.length) return null
  return (
    <div style={{ ...colors.tooltip, padding: '8px 10px' }}>
      <div style={colors.tooltipLabel}>{label}</div>
      {slots.length === 1 ? (
        <div>{`${metricLabel}: ${slots[0].value.toFixed(0)} ms`}</div>
      ) : (
        slots.map((slot) => <div key={slot.run}>{`${slot.run}: ${slot.value.toFixed(0)} ms`}</div>)
      )}
    </div>
  )
}

function MetricBarChartWrapper({
  chartRows,
  maxSlots,
  palette,
  metricLabel,
  stat,
}: {
  chartRows: Record<string, string | number | null>[]
  maxSlots: number
  palette: string[]
  metricLabel: string
  stat: Stat
}) {
  const { theme } = useTheme()
  const colors = chartColors(theme)
  const seriesName = `${metricLabel} ${stat}`
  if (!chartRows.length || maxSlots < 1) return <div className="muted">No data.</div>
  return (
    <ResponsiveContainer width="100%" height={340}>
      <BarChart data={chartRows} margin={{ top: 8, right: 16, left: 8, bottom: 56 }}>
        <CartesianGrid strokeDasharray="3 3" stroke={colors.grid} />
        <XAxis dataKey="profile" angle={-30} textAnchor="end" height={80} interval={0} stroke={colors.axis} tick={{ fontSize: 11, fill: colors.text }} />
        <YAxis stroke={colors.axis} tick={{ fontSize: 11, fill: colors.text }} />
        <Tooltip
          cursor={false}
          content={<CompareTooltip colors={colors} metricLabel={seriesName} />}
        />
        <Legend
          payload={chartRows.map((row, index) => ({
            value: String(row.profile),
            type: 'rect',
            color: palette[index % palette.length],
            id: String(row.profile),
          }))}
        />
        {Array.from({ length: maxSlots }, (_, slot) => (
          <Bar
            key={slot}
            dataKey={`slot${slot}`}
            name={seriesName}
            activeBar={{ stroke: colors.activeBar, strokeWidth: 2 }}
          >
            {chartRows.map((row, rowIndex) => (
              <Cell
                key={String(row.profile)}
                fill={palette[rowIndex % palette.length]}
                fillOpacity={slot === 0 ? 1 : Math.max(0.4, 1 - slot * 0.35)}
              />
            ))}
          </Bar>
        ))}
      </BarChart>
    </ResponsiveContainer>
  )
}
