import ScorerWarning from '../components/ScorerWarning'
import { startWarningChecks } from '../warningChecks'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import HelpHint from '../components/HelpHint'
import { loadDraft, saveDraft } from '../persist'
import { clusterProfileOptions, profileHeaderFor } from '../profileSelection'
import type {
  ClusterProfiles,
  ProfileCheck,
  ProfileInfo,
  ProfileListResponse,
  ProfilesCheckResponse,
} from '../types'

interface Load {
  iterations: number
  concurrency: number
}

const MODEL_PLACEHOLDERS = {
  '/v1/audio/speech': 'e.g. qwen3-tts',
  '/v1/audio/speech/batch': 'e.g. qwen3-tts',
  '/v1/chat/completions': 'e.g. qwen3-omni',
  '/v1/completions': 'e.g. Qwen/Qwen3-8B',
  '/v1/embeddings': 'e.g. qwen3-embedding',
  '/v1/images/generations': 'e.g. flux-2',
  '/v1/images/edits': 'e.g. flux-2',
  '/v1/audio/transcriptions': 'e.g. nemotron-transcribe',
  '/v1/audio/translations': 'e.g. openai/whisper-large-v3',
  '/v1/rerank': 'e.g. Qwen/Qwen3-Reranker-0.6B',
}

const PLACEHOLDERS = {
  url: 'e.g. http://10.6.62.51:31670',
  namespace: 'e.g. vllm-omni-validation',
  eppDeployment: 'e.g. endpoint-picker-epp',
  eppContainer: 'e.g. epp',
}

function profileSubText(profile: ProfileInfo, defaultProfile?: string | null): string {
  const scorerText = profile.scorers
    .map((s) => `${s.type}${s.weight != null ? ` (${s.weight})` : ''}`)
    .join(' + ')
  if (profile.name === 'default') {
    return `No selection header · cluster default${defaultProfile ? ` (${defaultProfile})` : ''}${
      scorerText ? ` (${scorerText})` : ''
    }`
  }
  return scorerText || 'no scorers'
}

function caveatBadge(check?: ProfileCheck) {
  if (!check || check.severity === 'ok') return null
  return <ScorerWarning reasons={check.reasons} details={check.details} />
}

// Keep the last discovery across view switches, scoped to this dashboard page load.
let discoveredProfiles: { target: string; profiles: ClusterProfiles } | null = null

export default function NewRun() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()

  // Durable form state is restored from a browser-local draft; a fresh
  // browser starts with empty fields and placeholders only.
  const draft = loadDraft('newrun') ?? {}
  const [name, setName] = useState('')
  const [series, setSeries] = useState(draft.series ?? '')
  const [seriesOptions, setSeriesOptions] = useState<string[]>([])
  type RunEndpoint =
    | '/v1/audio/speech'
    | '/v1/audio/speech/batch'
    | '/v1/chat/completions'
    | '/v1/completions'
    | '/v1/embeddings'
    | '/v1/images/generations'
    | '/v1/images/edits'
    | '/v1/audio/transcriptions'
    | '/v1/audio/translations'
    | '/v1/rerank'
  const [endpoint, setEndpoint] = useState<RunEndpoint>(draft.endpoint ?? '/v1/chat/completions')
  const [model, setModel] = useState(draft.model ?? '')
  const [url, setUrl] = useState(draft.url ?? '')
  const [namespace, setNamespace] = useState(draft.namespace ?? '')
  const [eppDeployment, setEppDeployment] = useState(draft.eppDeployment ?? '')
  const [eppContainer, setEppContainer] = useState(draft.eppContainer ?? '')

  const [profileHeaderOverride, setProfileHeaderOverride] = useState(draft.profileHeaderOverride ?? '')
  const [localProfileInfos, setLocalProfileInfos] = useState<ProfileInfo[]>([])
  const profileLoadRevision = useRef(0)
  const [mapInfo, setMapInfo] = useState<{
    map_source: 'local' | 'default'
    map_synced_at: string | null
    map_sync_source: string | null
    map_profiles: number | null
  } | null>(null)
  const [checks, setChecks] = useState<ProfilesCheckResponse | null>(null)
  const [checkingWarnings, setCheckingWarnings] = useState(false)
  const [warningError, setWarningError] = useState<string | null>(null)
  const [liveCheck, setLiveCheck] = useState<'not_checked' | 'checking' | 'ok' | 'unavailable'>('not_checked')
  const [profileError, setProfileError] = useState<string | null>(null)
  const profileTarget = JSON.stringify([namespace.trim(), eppDeployment.trim(), eppContainer.trim()])
  const [clusterInfo, setClusterInfo] = useState<ClusterProfiles | null>(() =>
    discoveredProfiles?.target === profileTarget ? discoveredProfiles.profiles : null,
  )
  const [loadingProfiles, setLoadingProfiles] = useState(false)
  const profileInfos = useMemo(
    () => clusterInfo ? clusterProfileOptions(clusterInfo) : localProfileInfos,
    [clusterInfo, localProfileInfos],
  )
  const effectiveProfileHeader = profileHeaderFor(profileHeaderOverride, clusterInfo?.profile_header)
  const [profileSearch, setProfileSearch] = useState('')
  const [selectedProfiles, setSelectedProfiles] = useState<Set<string>>(
    new Set(Array.isArray(draft.selectedProfiles) ? (draft.selectedProfiles as string[]) : []),
  )

  const [loads, setLoads] = useState<Load[]>(
    Array.isArray(draft.loads) && draft.loads.length ? (draft.loads as Load[]) : [{ iterations: 10, concurrency: 1 }],
  )

  const [promptMode, setPromptMode] = useState<'single' | 'multi'>(
    draft.promptMode === 'multi' ? 'multi' : 'single',
  )
  // Each endpoint owns its prompt slot (single and multi): a custom prompt
  // on one endpoint never leaks into another, and defaults prefill per
  // endpoint on first visit. The derived bindings below keep the rest of
  // the component reading `prompt` / `promptsText` for the current endpoint.
  // The OCR chat workload owns its own slot on the same endpoint, so its
  // extraction prompt never leaks into (or from) the plain chat workload or
  // any other endpoint.
  const OCR_SLOT = '/v1/chat/completions:ocr'
  const AUDIO_CHAT_SLOT = '/v1/chat/completions:audio'
  const [prompts, setPrompts] = useState<Record<string, string>>(draft.prompts ?? {})
  const [promptsMulti, setPromptsMulti] = useState<Record<string, string>>(draft.promptsMulti ?? {})
  const [promptDefaults, setPromptDefaults] = useState<Record<string, string>>({})
  const [documentDefaults, setDocumentDefaults] = useState<string[] | null>(null)
  const [ocrPromptDefault, setOcrPromptDefault] = useState<string | null>(null)
  const [ocrMaxTokensDefault, setOcrMaxTokensDefault] = useState<number | null>(null)
  // Rerank documents, one per nonempty line. Prefilled with the script's
  // default set once it loads; empty falls back to that default.
  const [documentsText, setDocumentsText] = useState(draft.documentsText ?? '')
  const [documentsPrefilled, setDocumentsPrefilled] = useState(false)
  const [chatWorkload, setChatWorkload] = useState<'chat' | 'ocr' | 'audio'>(
    draft.chatWorkload === 'ocr' || draft.chatWorkload === 'audio' ? draft.chatWorkload : 'chat',
  )
  const isAudioChat = endpoint === '/v1/chat/completions' && chatWorkload === 'audio'
  const promptSlot = isAudioChat ? AUDIO_CHAT_SLOT
    : endpoint === '/v1/chat/completions' && chatWorkload === 'ocr' ? OCR_SLOT : endpoint
  const [audioChatPromptDefault, setAudioChatPromptDefault] = useState<string | null>(null)
  const [audioChatCapDefault, setAudioChatCapDefault] = useState<number | null>(null)
  const [audioChatFile, setAudioChatFile] = useState<File | null>(null)
  const prompt = prompts[promptSlot] ?? ''
  const promptsText = promptsMulti[promptSlot] ?? ''
  const setPrompt = (value: string) =>
    setPrompts((previous) => ({ ...previous, [promptSlot]: value }))
  const setPromptsText = (value: string) =>
    setPromptsMulti((previous) => ({ ...previous, [promptSlot]: value }))

  const [modalities, setModalities] = useState(draft.modalities ?? 'text,audio')
  const [tokenizer, setTokenizer] = useState(draft.tokenizer ?? '')
  // /v1/completions output cap; the script applies the same default (64)
  // when the field is left at its initial value.
  const [maxTokens, setMaxTokens] = useState(
    typeof draft.maxTokens === 'number' ? draft.maxTokens : 64,
  )
  // OCR chat output cap; a separate state so it never silently changes the
  // completions cap (and vice versa) when switching endpoints or workloads.
  const [ocrMaxTokens, setOcrMaxTokens] = useState(
    typeof draft.ocrMaxTokens === 'number' ? draft.ocrMaxTokens : 64,
  )
  const [ocrImageFile, setOcrImageFile] = useState<File | null>(null)
  const [voice, setVoice] = useState(draft.voice ?? '')
  const [audioFormat, setAudioFormat] = useState(draft.audioFormat ?? '')
  const [imageSize, setImageSize] = useState(draft.imageSize ?? '')
  const [imageFile, setImageFile] = useState<File | null>(null)
  const [audioFile, setAudioFile] = useState<File | null>(null)
  const [language, setLanguage] = useState(draft.language ?? '')
  const [transcriptionStream, setTranscriptionStream] = useState(draft.transcriptionStream === true)
  const [speechStream, setSpeechStream] = useState(draft.speechStream !== false)

  const [sessionLength, setSessionLength] = useState(
    typeof draft.sessionLength === 'number' ? draft.sessionLength : 0,
  )
  const [sessionHeader, setSessionHeader] = useState(draft.sessionHeader ?? 'x-session-token')

  const [eppScores, setEppScores] = useState(draft.eppScores === true)
  const [noBackendLookup, setNoBackendLookup] = useState(draft.noBackendLookup === true)
  const [gatewayWait, setGatewayWait] = useState(
    typeof draft.gatewayWait === 'number' ? draft.gatewayWait : 10,
  )
  const [eppWait, setEppWait] = useState(typeof draft.eppWait === 'number' ? draft.eppWait : 5)
  const [timeoutSeconds, setTimeoutSeconds] = useState(
    typeof draft.timeoutSeconds === 'number' ? draft.timeoutSeconds : 600,
  )
  const [apiKey, setApiKey] = useState('')

  const [preview, setPreview] = useState<string[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api
      .builtinProfiles()
      .then((result) => {
        setLocalProfileInfos(result.profiles)
        if (profileLoadRevision.current === 0) setMapInfo(result)
      })
      .catch((cause) => { if (profileLoadRevision.current === 0) setProfileError(String(cause)) })
  }, [])

  // Existing series names for the Series field's autocomplete.
  useEffect(() => {
    api
      .seriesList()
      .then((result) => setSeriesOptions(result.series))
      .catch(() => setSeriesOptions([]))
  }, [])

  // Per-endpoint default prompts, served from the benchmark script (single
  // source of truth): the prefilled field always matches what the CLI would
  // send with --prompt omitted. The OCR workload's default prompt and token
  // cap come from the same source.
  useEffect(() => {
    api
      .defaults()
      .then((result) => {
        setPromptDefaults(result.prompt_defaults)
        setDocumentDefaults(result.rerank_documents_default ?? [])
        setOcrPromptDefault(result.ocr_prompt_default ?? null)
        setAudioChatPromptDefault(result.audio_chat_prompt_default ?? null)
        setAudioChatCapDefault(result.audio_chat_max_tokens_default ?? null)
        setOcrMaxTokensDefault(
          typeof result.ocr_max_tokens_default === 'number' ? result.ocr_max_tokens_default : null,
        )
      })
      .catch(() => setPromptDefaults({}))
  }, [])

  // Prefill the rerank documents with the script's default set (single source
  // of truth) the first time it loads, unless a draft already carries a value.
  useEffect(() => {
    if (!documentsPrefilled && documentDefaults?.length && !documentsText.trim()) {
      setDocumentsText(documentDefaults.join('\n'))
      setDocumentsPrefilled(true)
    }
  }, [documentDefaults, documentsText, documentsPrefilled])

  // Prefill the endpoint's default prompt the first time that endpoint is
  // visited (after the defaults map loads). Each endpoint keeps its own
  // value afterwards — default or custom — and transcription stays empty
  // (optional hint, never defaulted). The OCR workload slot prefills from
  // the OCR default instead, and keeps its own value afterwards.
  useEffect(() => {
    const fallback = promptSlot === AUDIO_CHAT_SLOT ? audioChatPromptDefault
      : promptSlot === OCR_SLOT ? ocrPromptDefault : (promptDefaults[endpoint] ?? '')
    if (fallback === null || (!isAudioChat && promptSlot !== OCR_SLOT && !Object.keys(promptDefaults).length)) return
    setPrompts((previous) =>
      previous[promptSlot] === undefined
        ? { ...previous, [promptSlot]: fallback }
        : previous,
    )
  }, [promptSlot, endpoint, promptDefaults, ocrPromptDefault, audioChatPromptDefault, isAudioChat])

  // Adopt the script's OCR token cap once it loads, unless a draft already
  // carries a value (single source of truth, like the document prefill).
  useEffect(() => {
    if (ocrMaxTokensDefault != null && typeof draft.ocrMaxTokens !== 'number') {
      setOcrMaxTokens(ocrMaxTokensDefault)
    }
  }, [ocrMaxTokensDefault])

  // Deep link from the Builder: /new?profile=<name> preselects that profile.
  useEffect(() => {
    const preset = searchParams.get('profile')
    if (preset) setSelectedProfiles(new Set([preset]))
  }, [searchParams])

  // Show curated warnings for the displayed profiles immediately; refine
  // them with a live check when cluster details are available.
  useEffect(() => {
    setChecks(null)
    setWarningError(null)
    setLiveCheck('not_checked')
    if (!profileInfos.length) {
      setCheckingWarnings(false)
      return
    }
    setCheckingWarnings(true)
    const canCheckLive = !!(namespace.trim() && eppDeployment.trim() && eppContainer.trim())
    const workload = endpoint === '/v1/chat/completions' ? chatWorkload : undefined
    return startWarningChecks({
      local: () => api.localProfileCheck(endpoint, profileInfos, workload),
      live: canCheckLive
        ? () => api.profileCheck(endpoint, {
          namespace,
          epp_deployment: eppDeployment,
          epp_container: eppContainer,
        }, workload)
        : undefined,
      onResult: (result) => { setChecks(result); setWarningError(null) },
      onLocalError: () => setWarningError('Could not load scorer warnings. Retry by reloading the dashboard.'),
      onLocalDone: () => setCheckingWarnings(false),
      onLiveStatus: setLiveCheck,
    })
  }, [endpoint, chatWorkload, namespace, eppDeployment, eppContainer, profileInfos])

  useEffect(() => {
    if (clusterInfo) discoveredProfiles = { target: profileTarget, profiles: clusterInfo }
  }, [clusterInfo, profileTarget])

  // Persist the durable form state so switching views (or reloading) keeps
  // the setup. The run name, uploaded files and API key stay ephemeral.
  useEffect(() => {
    saveDraft('newrun', {
      endpoint,
      model,
      url,
      namespace,
      eppDeployment,
      eppContainer,
      profileHeaderOverride,
      series,
      selectedProfiles: Array.from(selectedProfiles),
      loads,
      promptMode,
      prompts,
      promptsMulti,
      modalities,
      tokenizer,
      maxTokens,
      ocrMaxTokens,
      chatWorkload,
      documentsText,
      voice,
      audioFormat,
      imageSize,
      language,
      transcriptionStream,
      speechStream,
      sessionLength,
      sessionHeader,
      eppScores,
      noBackendLookup,
      gatewayWait,
      eppWait,
      timeoutSeconds,
    })
  }, [
    endpoint, model, url, namespace, eppDeployment, eppContainer, profileHeaderOverride, series,
    selectedProfiles, loads, promptMode, prompts, promptsMulti, modalities,
    tokenizer, maxTokens, ocrMaxTokens, chatWorkload, documentsText, voice, audioFormat, imageSize, language, transcriptionStream, speechStream,
    sessionLength, sessionHeader, eppScores, noBackendLookup, gatewayWait,
    eppWait, timeoutSeconds,
  ])

  const changeProfileTarget = (current: string, setValue: (value: string) => void, value: string) => {
    setValue(value)
    if (current.trim() === value.trim()) return
    // A response for the old target may still arrive after an edit.
    profileLoadRevision.current += 1
    if (clusterInfo || loadingProfiles) setSelectedProfiles(new Set())
    discoveredProfiles = null
    setClusterInfo(null)
    setProfileError(null)
    setPreview(null)
  }

  const loadFromCluster = async () => {
    if (loadingProfiles) return
    if (!namespace.trim() || !eppDeployment.trim() || !eppContainer.trim()) {
      setProfileError('Fill in the namespace and EPP deployment/container before loading cluster profiles.')
      return
    }
    const revision = ++profileLoadRevision.current
    setLoadingProfiles(true)
    setProfileError(null)
    try {
      const result = await api.refreshProfiles({
        namespace,
        epp_deployment: eppDeployment,
        epp_container: eppContainer,
      })
      if (revision !== profileLoadRevision.current) return
      const names = new Set(clusterProfileOptions(result.profiles).map((profile) => profile.name))
      setClusterInfo(result.profiles)
      setSelectedProfiles((selected) => new Set([...selected].filter((name) => names.has(name))))
      setPreview(null)
      if (result.sync.ok) {
        setMapInfo({ map_source: 'local', map_synced_at: result.sync.synced_at,
          map_sync_source: result.sync.source, map_profiles: result.sync.count })
      } else {
        setProfileError(`Profiles loaded, but the script map could not be saved: ${result.sync.error}. Result labels may be stale.`)
      }
    } catch (cause) {
      if (revision === profileLoadRevision.current) setProfileError(String(cause))
    } finally {
      setLoadingProfiles(false)
    }
  }

  const visibleProfiles = useMemo(() => {
    const needle = profileSearch.trim().toLowerCase()
    const filtered = needle
      ? profileInfos.filter(
          (profile) =>
            profile.name.toLowerCase().includes(needle) ||
            profile.scorers.some((scorer) => scorer.type.toLowerCase().includes(needle)),
        )
      : profileInfos
    // Keep the source order, but list the no-header "default" entry last.
    return [...filtered].sort(
      (a, b) => (a.name === 'default' ? 1 : 0) - (b.name === 'default' ? 1 : 0),
    )
  }, [profileInfos, profileSearch])

  const toggleProfile = (profileName: string) => {
    setSelectedProfiles((previous) => {
      const next = new Set(previous)
      if (next.has(profileName)) next.delete(profileName)
      else next.add(profileName)
      return next
    })
  }

  const updateLoad = (index: number, patch: Partial<Load>) => {
    setLoads((previous) =>
      previous.map((load, i) => (i === index ? { ...load, ...patch } : load)),
    )
  }

  const buildParams = () => {
    const params: Record<string, unknown> = {
      endpoint,
      model: model.trim(),
      url,
      namespace,
      epp_deployment: eppDeployment,
      epp_container: eppContainer,
      profiles: Array.from(selectedProfiles),
      profile_header: effectiveProfileHeader,
      runs: loads.filter((load) => load.iterations >= 1 && load.concurrency >= 1),
      epp_scores: eppScores,
      no_backend_lookup: noBackendLookup,
      gateway_wait: gatewayWait,
      epp_wait: eppWait,
      timeout: timeoutSeconds,
    }
    const isOcr = endpoint === '/v1/chat/completions' && chatWorkload === 'ocr'
    if (endpoint === '/v1/chat/completions') {
      if (tokenizer.trim()) params.tokenizer = tokenizer
      params.workload = chatWorkload
      if (isOcr) {
        // Text output only; the cap is always explicit and recorded.
        params.max_tokens = ocrMaxTokens
      } else if (!isAudioChat) {
        params.modalities = modalities
      }
    }
    if (endpoint === '/v1/completions') {
      // Optional tokenizer (TPOT fallback) and the pinned output cap.
      if (tokenizer.trim()) params.tokenizer = tokenizer.trim()
      params.max_tokens = maxTokens
    }
    if (endpoint === '/v1/rerank' && documentsText.trim()) {
      params.documents_text = documentsText
    }
    if ((endpoint === '/v1/images/generations' || endpoint === '/v1/images/edits') && imageSize.trim()) {
      params.image_size = imageSize.trim()
    }
    if (endpoint === '/v1/audio/transcriptions' && language.trim()) {
      params.language = language.trim()
    }
    if (endpoint === '/v1/audio/transcriptions' || endpoint === '/v1/audio/translations') params.transcription_stream = transcriptionStream
    if (endpoint === '/v1/audio/speech') params.speech_stream = speechStream
    if ((endpoint === '/v1/audio/speech' || endpoint === '/v1/audio/speech/batch') && voice.trim()) params.voice = voice.trim()
    if ((endpoint === '/v1/audio/speech' || endpoint === '/v1/audio/speech/batch') && audioFormat.trim()) params.audio_format = audioFormat.trim()
    if (endpoint === '/v1/chat/completions' && !isOcr && !isAudioChat && voice.trim()) params.voice = voice.trim()
    if (endpoint === '/v1/chat/completions' && !isOcr && !isAudioChat && audioFormat.trim()) params.audio_format = audioFormat.trim()
    if (sessionLength >= 2) {
      params.session_length = sessionLength
      params.session_header = sessionHeader
    }
    if (apiKey.trim()) params.api_key = apiKey.trim()
    if (promptMode === 'multi' && promptsText.trim()) params.prompts_text = promptsText
    else if (prompt.trim()) params.prompt = prompt
    return params
  }

  const validate = (): string | null => {
    if (!model.trim()) return 'Enter a model name served by the Gateway.'
    if (!url.trim()) return 'Enter the gateway URL.'
    if (!namespace.trim()) return 'Enter the cluster namespace.'
    if (!eppDeployment.trim() || !eppContainer.trim()) {
      return 'Enter the EPP deployment and container for cluster lookups.'
    }
    if (loadingProfiles) return 'Wait for cluster profiles to load.'
    if (!selectedProfiles.size) return 'Select at least one profile.'
    if (clusterInfo && [...selectedProfiles].some((name) => !profileInfos.some((profile) => profile.name === name))) {
      return 'Select profiles from the current cluster profile list.'
    }
    if (!loads.length || loads.some((load) => load.iterations < 1 || load.concurrency < 1)) {
      return 'Every load setting needs iterations and concurrency of at least 1.'
    }
    if (endpoint === '/v1/chat/completions' && !isAudioChat && !tokenizer.trim()) {
      return 'A tokenizer is required for /v1/chat/completions runs.'
    }
    if (endpoint === '/v1/completions' && (!Number.isInteger(maxTokens) || maxTokens < 1)) {
      return 'Max tokens must be a positive whole number for /v1/completions runs.'
    }
    if (endpoint === '/v1/chat/completions' && chatWorkload === 'ocr') {
      if (!ocrImageFile) return 'An input image is required for OCR runs.'
      if (!Number.isInteger(ocrMaxTokens) || ocrMaxTokens < 1) {
        return 'Max tokens must be a positive whole number for OCR runs.'
      }
    }
    if (isAudioChat && !audioChatFile) return 'A PCM WAV file is required for audio-in chat.'
    if (endpoint === '/v1/images/edits' && !imageFile) {
      return 'An input image is required for /v1/images/edits runs.'
    }
    if ((endpoint === '/v1/audio/transcriptions' || endpoint === '/v1/audio/translations') && !audioFile) {
      return `An audio file is required for ${endpoint} runs.`
    }
    if (sessionLength === 1) return 'Session length must be 0 (off) or at least 2.'
    return null
  }

  const doPreview = async () => {
    const problem = validate()
    if (problem) {
      setError(problem)
      return
    }
    setBusy(true)
    setError(null)
    try {
      const result = await api.previewRun({ name: name || null, params: buildParams() })
      setPreview(result.profiles.map((p) => p.argv.join(' \\\n    ')))
    } catch (cause) {
      setError(String(cause))
    } finally {
      setBusy(false)
    }
  }

  const start = async () => {
    const problem = validate()
    if (problem) {
      setError(problem)
      return
    }
    setBusy(true)
    setError(null)
    try {
      const result = await api.createRun(
        { name: name || null, series: series.trim() || null, params: buildParams() },
        endpoint === '/v1/images/edits' ? imageFile
          : endpoint === '/v1/audio/transcriptions' || endpoint === '/v1/audio/translations' ? audioFile
          : isAudioChat ? audioChatFile
          : (endpoint === '/v1/chat/completions' && chatWorkload === 'ocr') ? ocrImageFile
          : null,
      )
      navigate(`/runs/${result.id}`)
    } catch (cause) {
      setError(String(cause))
      setBusy(false)
    }
  }

  const isChat = endpoint === '/v1/chat/completions'
  const isCompletions = endpoint === '/v1/completions'
  const isRerank = endpoint === '/v1/rerank'
  const isOcr = isChat && chatWorkload === 'ocr'

  return (
    <div>
      <div className="page-head">
        <h1>New benchmark run</h1>
      </div>
      {error && <div className="error-text panel">{error}</div>}

      <div className="panel">
        <h2>Basics</h2>
        <div className="form-grid">
          <div>
            <label>
              Run name (optional)
              <HelpHint text="A label for this run in History. If left empty: a single selected profile names the run after itself, and multiple selected profiles produce a standard name like 'queueProfile + 2 more'." />
            </label>
            <input type="text" value={name} onChange={(e) => setName(e.target.value)}
              placeholder="e.g. tts load combos repeat 1" />
          </div>
          <div>
            <label>
              Series (optional)
              <HelpHint text="Groups related runs into a collapsible section in History. Typing a new name creates a series; the autocomplete lists existing ones. Left empty, the run lands in Ungrouped." />
            </label>
            <input type="text" value={series} onChange={(e) => setSeries(e.target.value)}
              list="series-options" placeholder="e.g. praxis gateway comparison" />
            <datalist id="series-options">
              {seriesOptions.map((option) => (
                <option key={option} value={option} />
              ))}
            </datalist>
          </div>
          <div>
            <label>
              Endpoint
              <HelpHint text="Choose chat, text completions, TTS, text embeddings, rerank, image generation, image editing, or audio transcription. Chat supports plain text prompts, inline images for OCR, and inline WAV with tool calls. Image edits and speech-to-text workloads also need an uploaded file." />
            </label>
            <select value={endpoint} onChange={(e) => {
              const next = e.target.value as typeof endpoint
              setEndpoint(next)
              if (next !== '/v1/images/edits') setImageFile(null)
              if (next !== '/v1/audio/transcriptions' && next !== '/v1/audio/translations') setAudioFile(null)
              if (next !== '/v1/chat/completions') setOcrImageFile(null)
              setPreview(null)
            }}>
              <option value="/v1/chat/completions">/v1/chat/completions (chat, OCR, audio-in)</option>
              <option value="/v1/completions">/v1/completions (text completion)</option>
              <option value="/v1/embeddings">/v1/embeddings (text embeddings)</option>
              <option value="/v1/rerank">/v1/rerank (rerank)</option>
              <option value="/v1/audio/speech">/v1/audio/speech (TTS)</option>
              <option value="/v1/audio/speech/batch">/v1/audio/speech/batch (multi-item TTS)</option>
              <option value="/v1/audio/transcriptions">/v1/audio/transcriptions (speech to text)</option>
              <option value="/v1/audio/translations">/v1/audio/translations (speech translation)</option>
              <option value="/v1/images/generations">/v1/images/generations (image generation)</option>
              <option value="/v1/images/edits">/v1/images/edits (image editing)</option>
            </select>
            {(endpoint === '/v1/images/generations' || endpoint === '/v1/images/edits') && (
              <p className="muted" style={{ margin: '6px 0 0' }}>
                Image runs can take several minutes, especially while the model warms up.
              </p>
            )}
          </div>
          <div>
            <label>
              Model (required)
              <HelpHint text="Model name sent in each API request. Enter the exact name served by the Gateway; the placeholder is only an example." />
            </label>
            <input type="text" value={model} onChange={(e) => setModel(e.target.value)}
              placeholder={isOcr ? 'e.g. google/gemma-4-E2B-it' : MODEL_PLACEHOLDERS[endpoint]} />
          </div>
          <div>
            <label>
              Gateway URL
              <HelpHint text="Address of the inference Gateway. Requests go straight to it — no cluster login is needed for the latency measurements. The placeholder is an example; entries are remembered in this browser." />
            </label>
            <input type="text" value={url} onChange={(e) => setUrl(e.target.value)} placeholder={PLACEHOLDERS.url} />
          </div>
          <div>
            <label>
              Namespace
              <HelpHint text="Cluster namespace for the read-only oc lookups: pod names, Gateway logs, EPP config. Needs a valid oc login; without it, latency still works but routing shows 'unknown'. The placeholder is an example." />
            </label>
            <input type="text" value={namespace} onChange={(e) => changeProfileTarget(namespace, setNamespace, e.target.value)} placeholder={PLACEHOLDERS.namespace} />
          </div>
        </div>
      </div>

      <div className="panel">
        <h2>Profiles</h2>
        <p className="muted">
          This list starts from the script's local profile map. "Load from cluster" refreshes
          it from the live ConfigMap and updates the map used for result labels and CLI suites.
          The <Link to="/builder">Builder</Link> can also refresh the map.
        </p>
        {mapInfo && (
          <p className="muted" style={{ marginTop: -6 }}>
            {mapInfo.map_source === 'local' ? (
              <>
                Script map: <span className="chip">synced</span>{' '}
                {mapInfo.map_synced_at ? new Date(mapInfo.map_synced_at).toLocaleString() : ''}{' '}
                from {mapInfo.map_sync_source} ({mapInfo.map_profiles} profiles)
              </>
            ) : (
              <>
                Script map: <span className="chip">tracked default</span> not synced with the
                cluster yet — sync it from the Builder to mirror the live profiles.
              </>
            )}
          </p>
        )}
        <div className="form-grid">
          <div>
            <label>Filter</label>
            <input type="text" value={profileSearch} placeholder="name or scorer type…"
              onChange={(e) => setProfileSearch(e.target.value)} />
          </div>
          <div>
            <label>
              EPP deployment / container (cluster lookup)
              <HelpHint text="Where to read the live EPP plugin ConfigMap from when using 'Load from cluster'. The placeholders are examples." />
            </label>
            <div style={{ display: 'flex', gap: 8 }}>
              <input type="text" value={eppDeployment} onChange={(e) => changeProfileTarget(eppDeployment, setEppDeployment, e.target.value)} placeholder={PLACEHOLDERS.eppDeployment} />
              <input type="text" value={eppContainer} onChange={(e) => changeProfileTarget(eppContainer, setEppContainer, e.target.value)} placeholder={PLACEHOLDERS.eppContainer} />
            </div>
          </div>
          <div style={{ alignSelf: 'end' }}>
            <button onClick={loadFromCluster} disabled={loadingProfiles}
              title="Load live profiles and update the local script map; the cluster is not changed.">
              {loadingProfiles ? 'Loading…' : 'Load from cluster'}
            </button>
          </div>
        </div>
        <label>
          Profile selection header override
          <HelpHint text="Named profiles use this request header. Leave it blank to use the header from Load from cluster or the tool's EPP-Profile default." />
          <input type="text" value={profileHeaderOverride}
            onChange={(e) => { setProfileHeaderOverride(e.target.value); setPreview(null) }}
            placeholder={clusterInfo?.profile_header ?? 'EPP-Profile'} />
        </label>
        {clusterInfo?.named_profiles_supported !== false && (
          <p className="muted">
            Named profiles use <code>{effectiveProfileHeader}</code>{' '}
            ({profileHeaderOverride.trim() ? 'manual override' : clusterInfo?.profile_header ? 'from cluster' : 'tool default'}).
          </p>
        )}
        {clusterInfo?.named_profiles_supported === false && (
          <p className="muted">This scheduler has one effective profile. Use the cluster default.</p>
        )}
        {clusterInfo?.named_profiles_supported === true && clusterInfo.default_profile !== 'default' &&
          clusterInfo.profiles.some((profile) => profile.name === 'default') && (
            <p className="warn-text">
              The tool reserves <code>default</code> for a request without a selection header.
              This cluster uses <code>{clusterInfo.default_profile}</code> for that request.
            </p>
          )}
        {clusterInfo && (
          <p className="muted">
            Cluster source: ConfigMap <code>{clusterInfo.configmap}</code> key{' '}
            <code>{clusterInfo.config_key}</code>
            {clusterInfo.api_version ? <> · apiVersion <code>{clusterInfo.api_version}</code></> : null}
            {clusterInfo.api_version?.includes('v1alpha1') && (
              <span className="warn-text"> (v1alpha1 is deprecated upstream)</span>
            )}
          </p>
        )}
        {profileError && <div className="error-text">{profileError}</div>}
        {checkingWarnings && !checks && <p className="muted">Loading scorer warnings…</p>}
        {warningError && <p className="warn-text">{warningError}</p>}
        {checks && (
          <p className="muted" style={{ marginTop: -6 }}>
            Scorer warnings are based on a source review ({checks.verified_as_of ?? 'date unknown'})
            {liveCheck === 'ok' ? ' and a limited EPP container check.'
              : liveCheck === 'checking' ? '; checking the cluster…'
              : liveCheck === 'unavailable' ? '; cluster check unavailable.'
              : '; cluster not checked.'} No warning does not confirm a scorer is working.
            {(() => {
              const affected = Array.from(selectedProfiles).filter(
                (name) => checks.profiles[name]?.severity !== undefined && checks.profiles[name].severity !== 'ok',
              )
              return affected.length ? (
                <span className="warn-text">
                  {' '}
                  {affected.length} of the selected profile
                  {affected.length > 1 ? 's' : ''} ha
                  {affected.length > 1 ? 've' : 's'} warnings for this endpoint.
                </span>
              ) : null
            })()}
          </p>
        )}
        <div className="profile-list">
          {visibleProfiles.map((profile) => (
            <label key={profile.name} className="profile-item">
              <input
                type="checkbox"
                checked={selectedProfiles.has(profile.name)}
                onChange={() => toggleProfile(profile.name)}
              />
              <span className={`mono${profile.name === 'default' ? ' muted' : ''}`}>
                {profile.name}
              </span>
              {caveatBadge(checks?.profiles[profile.name === 'default' ? clusterInfo?.default_profile ?? 'default' : profile.name])}
              <span className="muted profile-scorers">{profileSubText(profile, clusterInfo?.default_profile)}</span>
            </label>
          ))}
          {!visibleProfiles.length && <div className="muted">No profiles match.</div>}
        </div>
        <p className="muted">Selected: {Array.from(selectedProfiles).join(', ') || '—'}</p>
      </div>

      <div className="panel">
        <h2>Load settings</h2>
        <p className="muted">
          Each selected profile runs once per load setting (like repeating{' '}
          <code>--run NxC</code>). Profiles run sequentially; requests within a run use the
          stated concurrency.
        </p>
        {loads.map((load, index) => (
          <div key={index} className="load-row">
            <label>
              Requests
              <HelpHint text="Total requests sent in the run (the N in --run NxC)." />
            </label>
            <input type="number" min={1} value={load.iterations}
              onChange={(e) => updateLoad(index, { iterations: Number(e.target.value) })} />
            <label>
              Concurrency
              <HelpHint text="Maximum requests kept in flight at the same time (the C in --run NxC)." />
            </label>
            <input type="number" min={1} value={load.concurrency}
              onChange={(e) => updateLoad(index, { concurrency: Number(e.target.value) })} />
            <button disabled={loads.length === 1} onClick={() => setLoads(loads.filter((_, i) => i !== index))}>
              remove
            </button>
          </div>
        ))}
        <button onClick={() => setLoads([...loads, { iterations: 50, concurrency: 10 }])}>
          add load setting
        </button>
      </div>

      <div className="panel">
        <h2>Input</h2>
        <div className="form-grid">
          <div>
            <label>
              Prompt mode
              <HelpHint text="Single prompt: the same input is sent for every request. Multiple prompts: one prompt per nonempty line, cycled through per request." />
            </label>
            <select value={promptMode} onChange={(e) => setPromptMode(e.target.value as 'single' | 'multi')}>
              <option value="single">Single prompt</option>
              <option value="multi">Multiple prompts (one per line)</option>
            </select>
          </div>
          {isChat && (
            <fieldset style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
              <legend style={{ fontSize: 12, fontWeight: 600, color: 'var(--muted)', marginBottom: 4 }}>
                Chat workload
                <HelpHint text="Audio-in chat sends the same PCM WAV with every request. It accepts streamed text and structured tool calls." />
              </legend>
              <div style={{ display: 'flex', gap: 20 }}>
                <label className="check">
                  <input type="radio" name="chat-workload" checked={chatWorkload === 'chat'} onChange={() => setChatWorkload('chat')} />
                  Chat
                </label>
                <label className="check">
                  <input type="radio" name="chat-workload" checked={chatWorkload === 'ocr'} onChange={() => setChatWorkload('ocr')} />
                  OCR
                </label>
                <label className="check">
                  <input type="radio" name="chat-workload" checked={chatWorkload === 'audio'} onChange={() => setChatWorkload('audio')} />
                  Audio-in chat
                </label>
              </div>
            </fieldset>
          )}
          {isChat && !isOcr && !isAudioChat && (
              <div>
                <label>
                  Modalities
                  <HelpHint text="Output types requested from chat completions: text, audio, or both." />
                </label>
                <select value={modalities} onChange={(e) => setModalities(e.target.value)}>
                  <option value="text,audio">text,audio</option>
                  <option value="text">text</option>
                  <option value="audio">audio</option>
                </select>
              </div>
          )}
          {(isChat || isCompletions) && (
              <div>
                <label>
                  Tokenizer {isChat && !isAudioChat ? '(required)' : '(optional)'}
                  <HelpHint text={isChat
                    ? "Tokenizer used to count generated tokens for the TPOT estimate. Use the model's own tokenizer, e.g. Qwen/Qwen3-Omni-30B-A3B-Instruct."
                    : "Optional tokenizer for the TPOT estimate. TPOT prefers the server-reported token count from stream usage; the tokenizer is only a fallback, and TPOT is unavailable when neither source provides a count."} />
                </label>
                <input type="text" value={tokenizer} onChange={(e) => setTokenizer(e.target.value)}
                  placeholder="e.g. Qwen/Qwen3-8B" />
              </div>
          )}
          {isCompletions && (
              <div>
                <label>
                  Max tokens
                  <HelpHint text="Output token cap sent with every completions request (default 64). The cap dominates request cost and the router can read it for output-load accounting, so it is always explicit, recorded with the run, and compared across runs." />
                </label>
                <input type="number" min={1} step={1} value={maxTokens}
                  onChange={(e) => setMaxTokens(Number(e.target.value))} />
              </div>
          )}
          {isOcr && (
              <div>
                <label>
                  Max tokens
                  <HelpHint text="Output token cap sent with every OCR request (default 64, the script's own OCR default). The cap dominates request cost and the router can read it for output-load accounting, so it is always explicit, recorded with the run, and compared across runs. A thinking model can consume the cap with reasoning alone, which fails the run — raise it if that happens." />
                </label>
                <input type="number" min={1} step={1} value={ocrMaxTokens}
                  onChange={(e) => setOcrMaxTokens(Number(e.target.value))} />
              </div>
          )}
          {isAudioChat && (
            <label>
              Input PCM WAV (required)
              <input type="file" accept=".wav,audio/wav,audio/x-wav"
                onChange={(e) => setAudioChatFile(e.target.files?.[0] ?? null)} />
              {audioChatFile && <span className="muted">Selected: {audioChatFile.name}</span>}
              <span className="muted"> Tools: get_weather, book_table. {audioChatCapDefault && `Output cap: ${audioChatCapDefault} tokens.`}</span>
            </label>
          )}
          {isOcr && (
          <div>
            <label>
              Input image (required)
              <HelpHint text="The image to extract text from, embedded inline in every request. Stored with the run; its hash and dimensions are recorded so comparisons detect different inputs. Checked by header only — completeness is not verified. Reusing one image across requests may create warm-cache effects on the server." />
            </label>
            <input type="file" accept="image/png,image/jpeg,image/webp,image/gif"
              onChange={(e) => setOcrImageFile(e.target.files?.[0] ?? null)} />
            {/* The picker remounts when the workload toggles; the retained
                file is still what the run would submit, so show it. */}
            {ocrImageFile && (
              <p className="muted" style={{ margin: '6px 0 0' }}>
                Selected: {ocrImageFile.name} ({ocrImageFile.size} B) — kept while this workload is selected.
              </p>
            )}
          </div>
          )}
          {(endpoint === '/v1/audio/speech' || endpoint === '/v1/audio/speech/batch' || (isChat && !isOcr && !isAudioChat)) && <>
          <div>
            <label>
              Voice (optional)
              <HelpHint text="Voice for generated audio, e.g. vivian." />
            </label>
            <input type="text" value={voice} onChange={(e) => setVoice(e.target.value)} placeholder="vivian" />
          </div>
          <div>
            <label>
              Audio format (optional)
              <HelpHint text="Format of the generated audio, e.g. pcm." />
            </label>
            <input type="text" value={audioFormat} onChange={(e) => setAudioFormat(e.target.value)} placeholder="pcm" />
          </div>
          </>}
          {endpoint === '/v1/audio/speech' && (
          <fieldset style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
            <legend style={{ fontSize: 12, fontWeight: 600, color: 'var(--muted)', marginBottom: 4 }}>
              Speech output
              <HelpHint text="Delivery mode for the generated audio: streaming SSE events (TTFA and chunk gaps are measured) or a complete audio body in one response (end-to-end only). A 200 response that is not audio fails rather than entering latency samples; audio content itself is never judged." />
            </legend>
            <div style={{ display: 'flex', gap: 20 }}>
              <label className="check">
                <input type="radio" name="speech-output" checked={speechStream} onChange={() => setSpeechStream(true)} />
                Streaming
              </label>
              <label className="check">
                <input type="radio" name="speech-output" checked={!speechStream} onChange={() => setSpeechStream(false)} />
                Non-streaming
              </label>
            </div>
          </fieldset>
          )}
          {(endpoint === '/v1/images/generations' || endpoint === '/v1/images/edits') && (
          <div>
            <label>
              Size (optional)
              <HelpHint text="Requested output image size, e.g. 1024x1024. Left empty, the server default applies — it may vary between servers, so comparisons across runs with unknown sizes are flagged." />
            </label>
            <input type="text" value={imageSize} onChange={(e) => setImageSize(e.target.value)} placeholder="1024x1024" />
          </div>
          )}
          {endpoint === '/v1/images/edits' && (
          <div>
            <label>
              Input image (required)
              <HelpHint text="The image to edit, uploaded with every request (multipart). Stored with the run; its hash is recorded so comparisons can detect different inputs. Checked by header only — completeness is not verified. Reusing one image across requests may create warm-cache effects on the server." />
            </label>
            <input type="file" accept="image/png,image/jpeg,image/webp,image/gif"
              onChange={(e) => setImageFile(e.target.files?.[0] ?? null)} />
          </div>
          )}
          {(endpoint === '/v1/audio/transcriptions' || endpoint === '/v1/audio/translations') && (
          <div>
            <label>
              Audio file (required)
              <HelpHint text={`The audio to ${endpoint === '/v1/audio/translations' ? 'translate' : 'transcribe'}, uploaded with every request (multipart). Stored with the run; its hash is recorded so comparisons can detect different inputs. Duration dominates cost — WAV duration is read from the header when possible. Reusing one file may create warm-cache effects on the server.`} />
            </label>
            <input type="file" accept="audio/*"
              onChange={(e) => setAudioFile(e.target.files?.[0] ?? null)} />
          </div>
          )}
          {(endpoint === '/v1/audio/transcriptions' || endpoint === '/v1/audio/translations') && (
          <fieldset style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
            <legend style={{ fontSize: 12, fontWeight: 600, color: 'var(--muted)', marginBottom: 4 }}>
              {endpoint === '/v1/audio/translations' ? 'Translation output' : 'Transcription output'}
              <HelpHint text="Upload a complete audio file and measure time to first output text and chunk gaps. This is not live microphone input. First-text timing includes upload." />
            </legend>
            <div style={{ display: 'flex', gap: 20 }}>
              <label className="check">
                <input type="radio" name="transcription-output" checked={!transcriptionStream} onChange={() => setTranscriptionStream(false)} />
                Batch
              </label>
              <label className="check">
                <input type="radio" name="transcription-output" checked={transcriptionStream} onChange={() => setTranscriptionStream(true)} />
                Streaming
              </label>
            </div>
          </fieldset>
          )}
          {endpoint === '/v1/audio/transcriptions' && (
          <div>
            <label>
              Language (optional)
              <HelpHint text="Language hint for recognition, e.g. en. Left empty, the model default applies (often auto-detection); some models require it. Recorded with the run and compared." />
            </label>
            <input type="text" value={language} onChange={(e) => setLanguage(e.target.value)} placeholder="en" />
          </div>
          )}
        </div>
        {promptMode === 'single' ? (
          <div style={{ marginTop: 12 }}>
            <label>
              Prompt
              {endpoint === '/v1/audio/speech/batch' ? (
                <HelpHint text="One batch item. Every request sends the same complete item list: this single prompt is a one-item batch, and the multi-prompt list (one item per nonempty line, at most 32 — the upstream default cap) is the batch. Voice and format are pinned and recorded with the run." />
              ) : endpoint === '/v1/audio/translations' ? (
                <HelpHint text="Optional translation hint. Sent only when filled; left empty, no hint is sent. For other endpoints this is the request input." />
              ) : endpoint === '/v1/audio/transcriptions' ? (
                <HelpHint text="Optional recognition hint for transcription. Sent only when filled; left empty, no hint is sent. For other endpoints this is the request input." />
              ) : (
                <HelpHint text="Sent as the input of every request. Each endpoint remembers its own prompt: prefilled with this endpoint's default (the same one the CLI sends when --prompt is omitted), and a custom prompt never carries over to other endpoints. Cleared, the default applies again." />
              )}
            </label>
            <input type="text" style={{ width: '100%' }} value={prompt} onChange={(e) => setPrompt(e.target.value)}
              placeholder={
                promptSlot === AUDIO_CHAT_SLOT ? (audioChatPromptDefault ?? '')
                  : promptSlot === OCR_SLOT
                  ? (ocrPromptDefault ?? 'Extract all text from this image.')
                  : promptDefaults[endpoint] ??
                (endpoint === '/v1/audio/translations'
                  ? 'optional translation hint'
                  : endpoint === '/v1/audio/transcriptions'
                  ? 'optional recognition hint'
                  : 'Say hello and introduce yourself in one sentence.')
              } />
          </div>
        ) : (
          <div style={{ marginTop: 12 }}>
            <label>
              Prompts
              <HelpHint text="One prompt per nonempty line; requests cycle through them in order. Mixing short and long inputs helps exercise load-based scorers." />
            </label>
            <textarea rows={6} value={promptsText} onChange={(e) => setPromptsText(e.target.value)}
              placeholder={'e.g.\nHello. Your report is ready.\nGood morning, welcome to the briefing.\n(empty uses the single prompt above)'} />
          </div>
        )}
        {isRerank && (
          <div style={{ marginTop: 12 }}>
            <label>
              Documents
              <HelpHint text="Rerank documents, one per nonempty line, sent with every request; the effective list is recorded with the run and compared. Prefilled with the script's default (three short documents) for smoke tests. Use a larger fixed corpus for live scorer comparisons so requests overlap long enough to observe load differences. Document count and length dominate request cost." />
            </label>
            <textarea rows={4} value={documentsText} onChange={(e) => setDocumentsText(e.target.value)}
              placeholder={'one document per line; empty uses the script default'} />
          </div>
        )}
      </div>

      <div className="panel">
        <h2>Options</h2>
        <div className="form-grid">
          <div>
            <label>
              Session length (0 = off)
              <HelpHint text="Groups requests into conversations of up to this many sequential requests and replays each conversation's token. 0 = independent requests. Needed to exercise session affinity." />
            </label>
            <input type="number" min={0} value={sessionLength}
              onChange={(e) => setSessionLength(Number(e.target.value))} />
          </div>
          <div>
            <label>
              Session header
              <HelpHint text="HTTP header used to send and receive the session token (default: x-session-token)." />
            </label>
            <input type="text" value={sessionHeader} disabled={sessionLength < 2}
              onChange={(e) => setSessionHeader(e.target.value)} />
          </div>
          <div>
            <label>
              Gateway log wait (s)
              <HelpHint text="Seconds to wait for Gateway access logs when matching requests to backend pods. Increase it if routing often shows 'unknown'." />
            </label>
            <input type="number" min={0} value={gatewayWait}
              onChange={(e) => setGatewayWait(Number(e.target.value))} />
          </div>
          <div>
            <label>
              EPP score wait (s)
              <HelpHint text="Extra seconds to wait for missing EPP score records after the requests finish." />
            </label>
            <input type="number" min={0} value={eppWait}
              onChange={(e) => setEppWait(Number(e.target.value))} />
          </div>
          <div>
            <label>
              Request timeout (s)
              <HelpHint text="Per-request socket timeout. Requests that exceed it are recorded as failed." />
            </label>
            <input type="number" min={1} value={timeoutSeconds}
              onChange={(e) => setTimeoutSeconds(Number(e.target.value))} />
          </div>
          <div>
            <label>
              API key (optional)
              <HelpHint text="Bearer token sent to the Gateway if it requires authentication." />
            </label>
            <input type="password" value={apiKey} onChange={(e) => setApiKey(e.target.value)} />
          </div>
        </div>
        <div className="check-grid">
          <label className="check">
            <input type="checkbox" checked={eppScores} onChange={(e) => setEppScores(e.target.checked)} />
            Collect EPP scores
            <HelpHint text="Record per-request raw scorer scores, weighted contributions, and the picker's choice. Requires EPP running with --v=4 and JSON logging (--zap-encoder json)." />
          </label>
          <label className="check">
            <input type="checkbox" checked={noBackendLookup} onChange={(e) => setNoBackendLookup(e.target.checked)} />
            Skip pod/Gateway backend lookup
            <HelpHint text="Skip the oc queries that resolve which pod served each request. Latency metrics still work; routing will show 'unknown'." />
          </label>
        </div>
      </div>

      <div className="panel">
        <div className="actions">
          <button onClick={doPreview} disabled={busy}>Show command</button>
          <button className="primary" onClick={start} disabled={busy}>Start run</button>
        </div>
        {preview && (
          <div>
            <h2>Command preview</h2>
            {(endpoint === '/v1/images/edits' || isOcr) && (
              <p>YOUR_IMAGE_PATH is a placeholder. The uploaded image is stored when the run starts.</p>
            )}
            {preview.map((argv, index) => (
              <pre key={index} className="log">{argv}</pre>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
