import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams } from 'react-router-dom'
import SortTable, { type Column } from '../components/SortTable'
import { EppScoreView, Histogram, MetricBarChart } from '../components/Charts'
import HelpHint from '../components/HelpHint'
import { api, openRunEvents } from '../api'
import ScorerWarning from '../components/ScorerWarning'
import { startWarningChecks } from '../warningChecks'
import type { ProfileCheck, RequestResult, RunDetail, ScriptRun } from '../types'
import {
  METRIC_LABELS,
  METRIC_ORDER,
  fmtDuration,
  fmtInt,
  fmtMs,
  fmtPercent,
  fmtWhen,
  isActive,
  loadLabel,
  shortPod,
  statusClass,
} from '../format'

function metricOf(run: ScriptRun, metric: string, stat: 'mean' | 'p50' | 'p99') {
  return run.metrics?.[metric]?.[stat] ?? null
}

function RoutingTable({ counts, total, label }: { counts: Record<string, number>; total: number; label: string }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  if (!entries.length) return null
  return (
    <table className="data">
      <thead>
        <tr>
          <th>{label}</th>
          <th className="num">Count</th>
          <th className="num">Share</th>
          <th style={{ width: 200 }} />
        </tr>
      </thead>
      <tbody>
        {entries.map(([pod, count]) => (
          <tr key={pod}>
            <td className="mono" title={pod}>{pod}</td>
            <td className="num">{count}</td>
            <td className="num">{fmtPercent(count, total)}</td>
            <td>
              <div className="bar-track">
                <div className="bar" style={{ width: `${total ? (count / total) * 100 : 0}%` }} />
              </div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function FullMetricsTable({ run, isTranscription, isCompletions }: { run: ScriptRun; isTranscription: boolean; isCompletions: boolean }) {
  // Completions: TTFO equals TTFT (no reasoning split), so it is not shown.
  const keys = METRIC_ORDER.filter(
    (key) => !(isCompletions && key === 'ttfo_ms') && (run.metrics?.[key]?.n ?? 0) > 0,
  )
  if (!keys.length) return <div className="muted">No latency samples.</div>
  return (
    <table className="data">
      <thead>
        <tr>
          <th>Metric</th>
          <th className="num">N</th>
          <th className="num">Mean</th>
          <th className="num">P50</th>
          <th className="num">P99</th>
        </tr>
      </thead>
      <tbody>
        {keys.map((key) => (
          <tr key={key}>
            <td>{isTranscription && key === 'ttft_ms' ? 'First transcript text' : (METRIC_LABELS[key] ?? key)}</td>
            <td className="num">{run.metrics[key].n}</td>
            <td className="num">{fmtMs(run.metrics[key].mean)}</td>
            <td className="num">{fmtMs(run.metrics[key].p50)}</td>
            <td className="num">{fmtMs(run.metrics[key].p99)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function SessionSummary({ run }: { run: ScriptRun }) {
  const replay = run.session_replay
  if (!replay) return null
  return (
    <div>
      <h3>Session replay</h3>
      <p className="muted">
        {replay.sessions} sessions (up to {replay.concurrent_sessions} concurrent, length{' '}
        {replay.session_length}) · header <code>{replay.header}</code> ·{' '}
        {replay.replayed_requests}/{replay.followup_requests} follow-ups replayed a token ·
        routing on replay: {replay.same_pod} same pod, {replay.changed_pod} changed,{' '}
        {replay.unresolved_pod} unresolved
      </p>
      {Object.entries(replay.latency).map(([group, metrics]) => (
        <p key={group} className="muted">
          {group} E2E: mean {fmtMs(metrics.e2e_ms?.mean)} ms · p50 {fmtMs(metrics.e2e_ms?.p50)} ms ·
          p99 {fmtMs(metrics.e2e_ms?.p99)} ms (N={metrics.e2e_ms?.n ?? 0})
        </p>
      ))}
    </div>
  )
}

function RequestsTable({ run, isTranscription }: { run: ScriptRun; isTranscription: boolean }) {
  const requests = run.results ?? []
  if (!requests.length) return <div className="muted">No per-request details stored.</div>
  const columns: Column<RequestResult>[] = [
    { key: 'iteration', label: '#', sort: (r) => r.iteration, render: (r) => r.iteration },
    {
      key: 'status',
      label: 'Status',
      title: 'ok = completed with all requested output',
      sort: (r) => r.status,
      render: (r) =>
        r.status === 'ok' && r.image_content && r.image_content !== 'b64-validated' ? (
          <span className="badge warn">unverified</span>
        ) : r.status === 'ok' && r.transcript_empty ? (
          <span className="badge warn" title="Valid response with an empty transcript — excluded from latency samples">empty</span>
        ) : r.status === 'ok' ? (
          <span className="badge ok">ok</span>
        ) : (
          <span className="badge bad" title={r.error ?? undefined}>
            {r.error ? 'failed' : r.status}
          </span>
        ),
    },
    { key: 'pod', label: 'Pod', title: 'Backend pod that served the request, resolved from Gateway logs or a response header', sort: (r) => r.pod ?? '', render: (r) => <span className="mono">{shortPod(r.pod)}</span> },
    { key: 'e2e', label: 'E2E ms', title: 'End-to-end request duration, ms', align: 'right', sort: (r) => r.e2e_ms ?? null, render: (r) => fmtMs(r.e2e_ms) },
    {
      key: 'epp',
      label: 'EPP scores',
      render: (r) => (r.epp_scores ? <span className="chip">{r.epp_scores.status}</span> : '—'),
    },
  ]
  if (requests.some((r) => r.ttfa_ms != null)) {
    columns.splice(3, 0, { key: 'ttfa', label: 'TTFA ms', title: 'Time to first audio event, ms — client-observed', align: 'right', sort: (r) => r.ttfa_ms ?? null, render: (r) => fmtMs(r.ttfa_ms) })
  }
  if (requests.some((r) => r.ttft_ms != null)) {
    columns.splice(3, 0, { key: 'ttft', label: isTranscription ? 'First text ms' : 'TTFT ms', title: 'Time to first text, ms — client-observed', align: 'right', sort: (r) => r.ttft_ms ?? null, render: (r) => fmtMs(r.ttft_ms) })
  }
  if (requests.some((r) => r.embedding_dimensions != null)) {
    columns.splice(3, 0, { key: 'dimensions', label: 'Dimensions', align: 'right', sort: (r) => r.embedding_dimensions ?? null, render: (r) => fmtInt(r.embedding_dimensions) })
  }
  if (requests.some((r) => r.rerank_results != null)) {
    columns.splice(3, 0, {
      key: 'rerank',
      label: 'Results',
      title: 'Ranked results returned: one per submitted document, unique in-range indices, finite scores. Ranking quality is not judged.',
      align: 'right',
      sort: (r) => r.rerank_results ?? null,
      render: (r) => fmtInt(r.rerank_results),
    })
  }
  if (requests.some((r) => r.image_content != null)) {
    columns.splice(3, 0, {
      key: 'image',
      label: 'Image',
      title: 'Generated image: format, size in bytes, and header dimensions when parsed. b64-validated = PNG signature and header checked; unverified = url-only or non-PNG content, excluded from latency samples.',
      align: 'right',
      sort: (r) => r.image_bytes ?? null,
      render: (r) => {
        if (!r.image_content) return '—'
        const dims = r.image_dimensions?.length ? `, ${r.image_dimensions[0]}x${r.image_dimensions[1]}` : ''
        return (
          <span>
            <span className="mono">{r.image_format ?? '?'}</span>
            {r.image_bytes != null ? ` · ${fmtInt(r.image_bytes)} B${dims}` : ''}
            {r.image_content !== 'b64-validated' && (
              <span className="chip" title="Content not verified: url-only or non-PNG base64 response" style={{ marginLeft: 6 }}>
                unverified
              </span>
            )}
          </span>
        )
      },
    })
  }
  if (requests.some((r) => r.transcript_chars != null)) {
    columns.splice(3, 0, {
      key: 'transcript',
      label: 'Transcript',
      title: 'Transcribed text: character count and response format. Empty transcripts are valid responses (e.g. silence) but excluded from latency samples.',
      align: 'right',
      sort: (r) => r.transcript_chars ?? null,
      render: (r) => {
        if (r.transcript_chars == null) return '—'
        return (
          <span>
            {fmtInt(r.transcript_chars)} chars
            {r.transcript_empty ? (
              <span className="chip" title="Empty transcript — excluded from latency samples" style={{ marginLeft: 6 }}>
                empty
              </span>
            ) : (
              <span className="muted" style={{ marginLeft: 6 }}>{r.transcript_format}</span>
            )}
          </span>
        )
      },
    })
  }
  return (
    <SortTable
      columns={columns}
      rows={requests}
      rowKey={(r) => `${r.iteration}`}
      initialSortKey="iteration"
      expand={(r) => (
        <div>
          {r.error && <div className="error-text">Error: {r.error}</div>}
          {r.transcript_chars != null && !r.transcript_empty && r.text && (
            <div className="muted">Transcript: {r.text}</div>
          )}
          {r.tool_call_count != null && (
            <div>
              Tool calls: {r.tool_call_count} · Finish: {r.finish_reason ?? '—'}
              {r.tool_calls?.map((call, index) => (
                <div key={index}>{call.name || 'Unnamed tool'} · {call.arguments_valid ? 'JSON object' : 'Invalid arguments'}{call.known_tool ? '' : ' · Unknown tool'}</div>
              ))}
            </div>
          )}
          {r.missing_modalities?.length ? (
            <div className="warn-text">Missing modalities: {r.missing_modalities.join(', ')}</div>
          ) : null}
          {r.session_id && (
            <div className="muted">
              {r.session_id} · turn {r.session_turn} ·{' '}
              {r.session_token_sent ? 'replayed token' : 'no token'}
            </div>
          )}
          {r.epp_scores && <EppScoreView record={r.epp_scores} />}
        </div>
      )}
    />
  )
}

function RunDetailPanel({ run, isTranscription, isCompletions }: { run: ScriptRun; isTranscription: boolean; isCompletions: boolean }) {
  return (
    <div className="run-detail">
      <h3>Latency metrics</h3>
      <FullMetricsTable run={run} isTranscription={isTranscription} isCompletions={isCompletions} />
      {run.routing_summary && (
        <>
          <h3>Serving-pod attribution</h3>
          <p className="muted">{run.routing_summary.serving_note}</p>
          <RoutingTable counts={run.routing_summary.serving} total={run.routing_summary.total} label="Pod" />
          <h3>EPP selections</h3>
          <p className="muted">{run.routing_summary.selection_note}</p>
          <RoutingTable counts={run.routing_summary.selections} total={run.routing_summary.total} label="Pod or endpoint ID" />
        </>
      )}
      {run.epp_scores && (
        <>
          <h3>EPP score collection</h3>
          <p className="muted">
            Coverage: {Object.entries(run.epp_scores.coverage).map(([k, v]) => `${v} ${k}`).join(', ') || 'none'}
            {run.epp_scores.warnings?.length ? (
              <span className="warn-text"> · warnings: {run.epp_scores.warnings.join('; ')}</span>
            ) : null}
          </p>
        </>
      )}
      <SessionSummary run={run} />
      <h3>Requests</h3>
      <RequestsTable run={run} isTranscription={isTranscription} />
    </div>
  )
}

export default function RunView() {
  const { id = '' } = useParams()
  const [detail, setDetail] = useState<RunDetail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [logLines, setLogLines] = useState<string[]>([])
  const [progress, setProgress] = useState<{ profile: string; scorer: string; iterations: number; concurrency: number } | null>(null)
  const [chartMetric, setChartMetric] = useState('e2e_ms')
  const [histoMetric, setHistoMetric] = useState('e2e_ms')
  const [histoRunId, setHistoRunId] = useState('')
  const [caveatNotes, setCaveatNotes] = useState<{ profile: string; check: ProfileCheck }[]>([])
  const [scorerWarningError, setScorerWarningError] = useState(false)
  const logRef = useRef<HTMLPreElement | null>(null)
  const sourceRef = useRef<EventSource | null>(null)

  const load = useCallback(async () => {
    try {
      const result = await api.run(id)
      setDetail(result)
      setError(null)
    } catch (cause) {
      setError(String(cause))
    }
  }, [id])

  useEffect(() => {
    load()
  }, [load])

  // Scorer caveats for the profiles in this run's results.
  useEffect(() => {
    if (!detail || isActive(detail.status) || !detail.results?.runs?.length) return
    const params = detail.params
    const endpoint =
      params?.endpoint ??
      (detail.results.endpoint?.includes('/v1/audio/transcriptions')
        ? '/v1/audio/transcriptions'
        : detail.results.endpoint?.endsWith('/v1/audio/translations')
        ? '/v1/audio/translations'
        : detail.results.endpoint?.endsWith('/v1/audio/speech/batch')
        ? '/v1/audio/speech/batch'
        : detail.results.endpoint?.includes('/v1/images/edits')
        ? '/v1/images/edits'
        : detail.results.endpoint?.includes('/v1/images/generations')
        ? '/v1/images/generations'
        : detail.results.endpoint?.includes('/v1/embeddings')
        ? '/v1/embeddings'
        : detail.results.endpoint?.includes('/v1/audio/speech')
        ? '/v1/audio/speech'
        : detail.results.endpoint?.endsWith('/v1/completions')
        ? '/v1/completions'
        : detail.results.endpoint?.endsWith('/v1/rerank')
        ? '/v1/rerank'
        : '/v1/chat/completions')
    // Chat runs carry workload-conditional caveats: an OCR run must be
    // checked as OCR, not as the default plain-chat workload.
    const recordedWorkload = detail.results?.workload ?? params?.workload
    const workload = endpoint === '/v1/chat/completions' &&
      (recordedWorkload === 'ocr' || recordedWorkload === 'audio')
      ? recordedWorkload
      : undefined
    setCaveatNotes([])
    setScorerWarningError(false)
    return startWarningChecks({
      local: () => api.builtinProfiles().then((result) => api.localProfileCheck(endpoint, result.profiles, workload)),
      live: () => api.profileCheck(endpoint, {
        namespace: params?.namespace ?? 'vllm-omni-validation',
        epp_deployment: params?.epp_deployment ?? 'endpoint-picker-epp',
        epp_container: params?.epp_container ?? 'epp',
      }, workload),
      onResult: (check) => {
        setScorerWarningError(false)
        const seen = new Set<string>()
        const notes: { profile: string; check: ProfileCheck }[] = []
        for (const run of detail.results?.runs ?? []) {
          if (seen.has(run.profile)) continue
          seen.add(run.profile)
          const entry = check.profiles[run.profile]
          if (entry && entry.severity !== 'ok') notes.push({ profile: run.profile, check: entry })
        }
        setCaveatNotes(notes)
      },
      onLocalError: () => setScorerWarningError(true),
      onLocalDone: () => {},
      onLiveStatus: () => {},
    })
  }, [detail])

  const status = detail?.status
  useEffect(() => {
    if (!detail || !isActive(status)) return
    sourceRef.current?.close()
    const source = openRunEvents(
      id,
      {
        snapshot: (data: any) => {
          if (data?.meta) setDetail(data.meta)
          setLogLines(data?.log_tail ?? [])
        },
        log: (data: any) => {
          if (data?.line != null) setLogLines((previous) => [...previous.slice(-500), data.line])
        },
        progress: (data: any) => setProgress(data),
        profile: () => load(),
      },
      () => load(),
    )
    sourceRef.current = source
    return () => {
      source.close()
      sourceRef.current = null
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, status])

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight
  }, [logLines])

  const runs = detail?.results?.runs ?? []
  const endpointString = detail?.results?.endpoint ?? detail?.params?.endpoint ?? ''
  const isTranscription = endpointString.includes('/v1/audio/transcriptions') ||
    endpointString.endsWith('/v1/audio/translations')
  // Completions have no reasoning split, so TTFO always equals TTFT; hide the
  // duplicate column rather than showing it twice.
  const isCompletions = (detail?.results?.endpoint ?? detail?.params?.endpoint ?? '').endsWith('/v1/completions')
  const isRerank = (detail?.results?.endpoint ?? detail?.params?.endpoint ?? '').endsWith('/v1/rerank')
  // Speech delivery mode: exact route match (never the batch endpoint).
  const isSpeech = (detail?.results?.endpoint ?? detail?.params?.endpoint ?? '').endsWith('/v1/audio/speech')
  const isSpeechBatch = (detail?.results?.endpoint ?? detail?.params?.endpoint ?? '').endsWith('/v1/audio/speech/batch')
  // A chat run's workload: "ocr" when recorded, otherwise plain chat.
  const isOcr = (detail?.results?.endpoint ?? detail?.params?.endpoint ?? '').endsWith('/v1/chat/completions') &&
    (detail?.results?.workload ?? detail?.params?.workload) === 'ocr'
  const metricKeys = useMemo(
    () => METRIC_ORDER.filter(
      (key) => !(isCompletions && key === 'ttfo_ms') && runs.some((run) => (run.metrics?.[key]?.n ?? 0) > 0),
    ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [runs, isCompletions],
  )
  const hasAudio = runs.some((run) => (run.metrics?.ttfa_ms?.n ?? 0) > 0)
  const hasText = runs.some((run) => (run.metrics?.ttft_ms?.n ?? 0) > 0)
  const metricLabel = (key: string) => isTranscription && key === 'ttft_ms' ? 'First transcript text' : (METRIC_LABELS[key] ?? key)

  useEffect(() => {
    if (!metricKeys.length) return
    if (!metricKeys.includes(chartMetric)) {
      setChartMetric(metricKeys.includes('e2e_ms') ? 'e2e_ms' : metricKeys[metricKeys.length - 1])
    }
    if (!metricKeys.includes(histoMetric)) setHistoMetric(chartMetric)
    if (!runs.some((run) => run.run_id === histoRunId)) {
      setHistoRunId(runs.length ? runs[0].run_id : '')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [metricKeys])

  const columns: Column<ScriptRun>[] = [
    {
      key: 'profile',
      label: 'Profile',
      sort: (r) => r.profile,
      render: (r) => <strong className="mono">{r.profile}</strong>,
    },
    { key: 'scorer', label: 'Scorer', sort: (r) => r.scorer, render: (r) => <span className="muted">{r.scorer}</span> },
    { key: 'load', label: 'Load', title: 'iterations × max concurrency', sort: (r) => r.concurrency, render: (r) => loadLabel(r) },
    {
      key: 'valid',
      label: 'Valid',
      title: 'Responses that succeeded with all requested output',
      align: 'right',
      sort: (r) => r.validated_responses ?? r.valid_responses,
      render: (r) => (
        <span>
          <span style={{ color: 'var(--ok)' }}>{r.validated_responses ?? r.valid_responses}</span>
          <span className="muted">/{r.iterations}</span>
        </span>
      ),
    },
    {
      key: 'failed',
      label: 'Failed',
      title: 'Requests that errored, timed out, or streamed nothing',
      align: 'right',
      sort: (r) => r.failed_responses,
      render: (r) => (
        <span style={{ color: r.failed_responses ? 'var(--bad)' : 'inherit' }}>{r.failed_responses}</span>
      ),
    },
    { key: 'duration', label: 'Duration', title: 'Wall-clock duration of the run', align: 'right', sort: (r) => r.duration_seconds, render: (r) => fmtDuration(r.duration_seconds) },
  ]
  if (runs.some((run) => run.unverified_responses != null)) {
    columns.push({
      key: 'unverified', label: 'Unverified', align: 'right',
      title: 'Successful responses whose image content could not be verified',
      sort: (r) => r.unverified_responses ?? 0,
      render: (r) => r.unverified_responses ?? 0,
    })
  }
  if (runs.some((run) => run.empty_transcripts != null)) {
    columns.push({
      key: 'empty', label: 'Empty', align: 'right',
      title: 'Successful responses with empty transcripts, excluded from latency',
      sort: (r) => r.empty_transcripts ?? 0,
      render: (r) => r.empty_transcripts ?? 0,
    })
  }
  if (runs.some((run) => run.partial_batches != null)) {
    columns.push({
      key: 'partial', label: 'Partial', align: 'right',
      title: 'Valid batches excluded from latency: some items failed or were not validated',
      sort: (r) => r.partial_batches ?? 0,
      render: (r) => r.partial_batches ?? 0,
    })
  }
  if (hasAudio) {
    columns.push(
      { key: 'ttfa_p50', label: 'TTFA p50', title: 'Time to first audio event, ms — client-observed (median)', align: 'right', sort: (r) => metricOf(r, 'ttfa_ms', 'p50'), render: (r) => fmtMs(metricOf(r, 'ttfa_ms', 'p50')) },
      { key: 'ttfa_p99', label: 'TTFA p99', title: 'Time to first audio event, ms — client-observed (tail)', align: 'right', sort: (r) => metricOf(r, 'ttfa_ms', 'p99'), render: (r) => fmtMs(metricOf(r, 'ttfa_ms', 'p99')) },
    )
  }
  if (hasText) {
    columns.push(
      { key: 'ttft_p50', label: isTranscription ? 'First text p50' : 'TTFT p50', title: 'Time to first text, ms — client-observed', align: 'right', sort: (r) => metricOf(r, 'ttft_ms', 'p50'), render: (r) => fmtMs(metricOf(r, 'ttft_ms', 'p50')) },
      { key: 'ttft_p99', label: isTranscription ? 'First text p99' : 'TTFT p99', title: 'Time to first text, ms — client-observed', align: 'right', sort: (r) => metricOf(r, 'ttft_ms', 'p99'), render: (r) => fmtMs(metricOf(r, 'ttft_ms', 'p99')) },
    )
    if (!isTranscription) columns.push({ key: 'tpot', label: 'TPOT~ mean', title: 'Estimated time per output token, ms', align: 'right', sort: (r) => metricOf(r, 'tpot_estimate_ms', 'mean'), render: (r) => fmtMs(metricOf(r, 'tpot_estimate_ms', 'mean')) })
  }
  columns.push(
    { key: 'e2e_mean', label: 'E2E mean', title: 'End-to-end request duration, ms', align: 'right', sort: (r) => metricOf(r, 'e2e_ms', 'mean'), render: (r) => fmtMs(metricOf(r, 'e2e_ms', 'mean')) },
    { key: 'e2e_p50', label: 'E2E p50', title: 'End-to-end request duration, ms (median)', align: 'right', sort: (r) => metricOf(r, 'e2e_ms', 'p50'), render: (r) => fmtMs(metricOf(r, 'e2e_ms', 'p50')) },
    { key: 'e2e_p99', label: 'E2E p99', title: 'End-to-end request duration, ms (tail)', align: 'right', sort: (r) => metricOf(r, 'e2e_ms', 'p99'), render: (r) => fmtMs(metricOf(r, 'e2e_ms', 'p99')) },
  )

  const chartData = runs.map((run) => ({
    label: `${run.profile} ${loadLabel(run)}`,
    p50: metricOf(run, chartMetric, 'p50'),
    p99: metricOf(run, chartMetric, 'p99'),
  }))

  const histoRun = runs.find((run) => run.run_id === histoRunId)
  const histoValues =
    histoRun?.results
      ?.filter((request) =>
        request.status === 'ok' && !request.missing_modalities?.length &&
        (!('image_content' in request) || request.image_content === 'b64-validated') &&
        (!('transcript_chars' in request) || !request.transcript_empty) &&
        (!('batch_failed' in request) || !request.batch_failed),
      )
      .flatMap((request) => {
        const value = (request as any)[histoMetric]
        return Array.isArray(value) ? value : [value]
      })
      .filter((value): value is number => typeof value === 'number' && Number.isFinite(value)) ?? []

  const cancel = async () => {
    try {
      await api.cancel(id)
      load()
    } catch (cause) {
      setError(String(cause))
    }
  }

  if (error && !detail) {
    return (
      <div>
        <h1>Run</h1>
        <div className="error-text panel">{error}</div>
      </div>
    )
  }
  if (!detail) return <div className="muted">Loading…</div>

  const params = detail.params

  return (
    <div>
      <div className="page-head">
        <h1>
          {detail.name || detail.id}{' '}
          <span className={statusClass(detail.status)}>{detail.status}</span>
        </h1>
        <div className="actions">
          {isActive(detail.status) && (
            <button className="danger" onClick={cancel}>Cancel run</button>
          )}
          {!isActive(detail.status) && runs.length > 0 && (
            <>
              <a className="button-link" href={`/api/runs/${encodeURIComponent(id)}/export`} download>
                Export HTML
              </a>{' '}
              <HelpHint text="Downloads a self-contained HTML snapshot of this run: summary, charts, routing, per-request details, and the scorer caveats for the recorded endpoint. Viewable offline and printable to PDF." details={[
                'The file is a fixed snapshot of the stored results; re-exporting later picks up updated caveats.',
                'Collapsed sections travel with the file and can contain transcript text, error details, and internal routing information.',
                'Failed or cancelled runs export with a partial-results label.',
              ]} />
            </>
          )}
        </div>
      </div>

      <div className="panel">
        <p className="muted">
          {detail.source === 'report' ? (
            <>Repository report <code>reports/{detail.name}.json</code></>
          ) : (
            <>Started {fmtWhen(detail.created_at)}{detail.finished_at ? ` · finished ${fmtWhen(detail.finished_at)}` : ''}</>
          )}
          {detail.series && (
            <>
              {' '}· series <code>{detail.series}</code>
            </>
          )}
          {detail.results && (
            <>
              {' '}· model <code>{detail.results.model ?? '—'}</code>
              {' '}· endpoint <code>{detail.results.endpoint ?? params?.endpoint ?? '—'}</code>
              {' '}· modalities <code>{(detail.results.modalities ?? []).join(',') || '—'}</code>
              {isOcr && <> · workload <code>OCR</code></>}
              {(isCompletions || isOcr) && detail.results.max_tokens != null && (
                <> · max tokens <code>{detail.results.max_tokens}</code></>
              )}
              {isRerank && detail.results.rerank_documents != null && (
                <> · documents <code>{detail.results.rerank_documents.length}</code></>
              )}
              {isSpeechBatch && detail.results.prompts != null && (
                <> · batch items <code>{detail.results.prompts.length}</code></>
              )}
              {isTranscription && <> · {endpointString.endsWith('/v1/audio/translations') ? 'translation' : 'transcription'} <code>{(detail.results.transcription_stream ?? params?.transcription_stream) == null ? 'unknown' : (detail.results.transcription_stream ?? params?.transcription_stream) ? 'streaming' : 'batch'}</code></>}
              {isSpeech && <> · speech <code>{(detail.results.speech_stream ?? params?.speech_stream) === false ? 'non-streaming' : 'streaming'}</code></>}
            </>
          )}
          {params && (
            <>
              {' '}· gateway <code>{params.url}</code>
              {' '}· namespace <code>{params.namespace}</code>
            </>
          )}
          {detail.results?.edit_image && (
            <>
              {' '}· input image <code>{detail.results.edit_image.name ?? '—'}</code>
              {' '}({detail.results.edit_image.bytes ?? '—'} B, sha256{' '}
              <code>{(detail.results.edit_image.sha256 ?? '').slice(0, 12) || '—'}</code>)
            </>
          )}
          {detail.results?.workload === 'audio' && (
            <div className="muted">
              Audio-in chat · {detail.results.chat_audio?.name} · {detail.results.chat_audio?.duration_seconds} s ·
              sha256 <code>{detail.results.chat_audio?.sha256}</code> ·
              Tools: {detail.results.chat_tools?.map((tool) => tool.function.name).join(', ')}
            </div>
          )}
          {detail.results?.ocr_image && (
            <>
              {' '}· input image <code>{detail.results.ocr_image.name ?? '—'}</code>
              {' '}({detail.results.ocr_image.bytes ?? '—'} B
              {detail.results.ocr_image.dimensions
                ? `, ${detail.results.ocr_image.dimensions[0]}x${detail.results.ocr_image.dimensions[1]} px`
                : ''}
              , sha256 <code>{(detail.results.ocr_image.sha256 ?? '').slice(0, 12) || '—'}</code>)
            </>
          )}
          {detail.results?.transcribe_audio && (
            <>
              {' '}· input audio <code>{detail.results.transcribe_audio.name ?? '—'}</code>
              {' '}({detail.results.transcribe_audio.bytes ?? '—'} B
              {detail.results.transcribe_audio.duration_seconds != null
                ? `, ${detail.results.transcribe_audio.duration_seconds} s`
                : ''}
              , sha256 <code>{(detail.results.transcribe_audio.sha256 ?? '').slice(0, 12) || '—'}</code>)
            </>
          )}
          {detail.results?.language && (
            <>
              {' '}· language <code>{detail.results.language}</code>
            </>
          )}
        </p>
        {detail.error && <div className="warn-text">{detail.error}</div>}
      </div>

      {isActive(detail.status) && (
        <div className="panel">
          <h2>Live progress</h2>
          {detail.profiles && (
            <p className="muted">
              {detail.profiles.map((attempt, index) => (
                <span key={attempt.name} style={{ marginRight: 12 }}>
                  {index + 1}. <span className="mono">{attempt.name}</span>{' '}
                  <span className={statusClass(attempt.status)}>{attempt.status}</span>
                </span>
              ))}
            </p>
          )}
          {progress && (
            <p>
              <span className="mono">{progress.profile}</span> ({progress.scorer}):{' '}
              {progress.iterations} requests, concurrency {progress.concurrency}…
            </p>
          )}
          <pre className="log" ref={logRef}>{logLines.slice(-300).join('\n') || 'waiting for output…'}</pre>
        </div>
      )}

      {detail.source === 'dashboard' && !isActive(detail.status) && logLines.length === 0 && detail.status !== 'completed' && (
        <div className="panel muted">This run has no captured log (it may have failed before starting).</div>
      )}

      {scorerWarningError && <div className="panel warn-text">Scorer warnings could not be loaded.</div>}
      {caveatNotes.length > 0 && (
        <div className="warn-text panel">
          <strong>Scorer warnings for this run:</strong>
          <ul style={{ margin: '6px 0 0', paddingLeft: 20 }}>
            {caveatNotes.map((note) => (
              <li key={note.profile}>
                <span className="mono">{note.profile}</span> — {note.check.reasons.join(' ')} <ScorerWarning reasons={note.check.reasons} details={note.check.details} detailsOnly />
              </li>
            ))}
          </ul>
          Measurements are still valid as client-observed behavior, but routing decisions for
          these profiles may not reflect the scorers' intended signals. Warnings use the current profile configuration.
        </div>
      )}

      {runs.length > 0 && (
        <>
          <div className="panel">
            <h2>Results by profile and load</h2>
            <p className="muted">
              Click a column header to sort (click again to reverse); expand a row for full
              metrics, routing, scores, and per-request details.
            </p>
            <SortTable
              columns={columns}
              rows={runs}
              rowKey={(run) => run.run_id}
              initialSortKey="e2e_p50"
              expand={(run) => <RunDetailPanel run={run} isTranscription={isTranscription} isCompletions={isCompletions} />}
            />
          </div>

          <div className="panel">
            <h2>Comparison chart</h2>
            <div className="actions">
              <label>
                Metric
                <HelpHint text="Which latency metric to chart. Bars show p50 and p99 per profile and load." />
                <select value={chartMetric} onChange={(e) => setChartMetric(e.target.value)}>
                  {metricKeys.map((key) => (
                    <option key={key} value={key}>{metricLabel(key)}</option>
                  ))}
                </select>
              </label>
            </div>
            <MetricBarChart data={chartData} />
          </div>

          <div className="panel">
            <h2>Latency distribution</h2>
            <div className="actions">
              <label>
                Run
                <HelpHint text="Which profile × load run to show." />
                <select value={histoRunId} onChange={(e) => setHistoRunId(e.target.value)}>
                  {runs.map((run) => (
                    <option key={run.run_id} value={run.run_id}>
                      {run.profile} {loadLabel(run)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                Metric
                <HelpHint text="Which per-request latency to bucket. Counts how many requests fell into each latency range." />
                <select value={histoMetric} onChange={(e) => setHistoMetric(e.target.value)}>
                  {metricKeys.map((key) => (
                    <option key={key} value={key}>{metricLabel(key)}</option>
                  ))}
                </select>
              </label>
            </div>
            <Histogram values={histoValues} />
          </div>
        </>
      )}

      {!isActive(detail.status) && runs.length === 0 && (
        <div className="panel muted">No results stored for this run.</div>
      )}
    </div>
  )
}
