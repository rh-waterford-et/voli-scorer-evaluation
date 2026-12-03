# Scorer Caveats

The dashboard reads endpoint-specific, scorer-type keyed caveats from
[`scripts/profile_caveats.json`](../scripts/profile_caveats.json).
`verified_as_of` records a source review, not live cluster validation.

The November 23, 2026 review covers router v1.0.0 (latest published release
checked) and main at `8f372a856464be9cf6fb009b6b433d43af531ddb`. Main includes
TTS/image input estimation and the transcription parser/estimator (#3964,
merged November 16); these additions postdate v1.0.0. The estimate backend's
pseudo-tokens do not establish precise KV matches or actual backend cache hits.
The checked vLLM render backend does not handle the tool's dedicated TTS,
embeddings, image or transcription bodies.

Completions entries were added on December 1, 2026 from a review of main at
`3d81f830cbfce467add911fd0e5ab9345c0765bf`. The OpenAI parser has claimed
`/v1/completions` since early releases (it is the parser's legacy default
path), reading the prompt, model, the `max_tokens` output cap and stream mode;
the estimate backend tokenizes prompt text and the vLLM render backend also
renders completions prompts, including token-ID arrays. Plain completion text
can therefore feed a token-load signal, but the effective signal depends on
the deployed parser, token backend and load-accounting settings, exactly as
for chat completions.

Rerank entries were added the same day from the same review. The OpenAI
parser does not claim any rerank path, so the default parser list forwards
`/v1/rerank` through `passthrough-parser` without interpretation: no model
field, no query or document tokens. Only `token-load-scorer` carries a
**diagnostic** status for this endpoint — the workload's query and document
sizes provably cannot influence it, so a rerank token-load ranking cannot be
attributed to that scorer. The other request-derived scorers carry warnings:
their specific claims (predictions, cache affinity, fit) are unsupported on
the passthrough path, but they either fall back to a composite
(latency-scorer), degrade to spreading (no-hit LRU), or have no effect
(mm-embeddings cache) — a profile-level result can still be useful when
another scorer or fallback influenced the pick. Metric-based scorers (queue,
active-request, KV utilization) still work; KV metric relevance for reranker
deployments stays a warning. Two deployment notes: an explicit
`requestHandler.parsers` list without `passthrough-parser` rejects rerank
requests outright, and response `usage.total_tokens` arrives after the pick,
so it cannot establish a pre-routing signal. Parser support (PR #1361) is
closed unmerged; 3.7 reranker body-based routing is planned at the Praxis
gateway, not EPP.

`/v1/audio/translations` entries were added on December 3, 2026 from a
direct source check of llm-d-router `main`
(`pkg/epp/framework/plugins/requesthandling/parsers/openai/openai.go`, last
touching commit `cee398ffe8a1d64ca8d05ca2ef2ba984b221931c`, November 30): the
OpenAI parser claims both `audio/transcriptions` and `audio/translations`
and dispatches them through one multipart parser — the same `model`,
`prompt` and `stream` scalars, the `file` part captured as `UploadedMedia`
for input-cost estimation. Every transcription caveat therefore applies to
the translation route verbatim, and the entries simply list both endpoints.
The tool omits `language` and `to_language` for its Whisper-to-English
workload. Cluster validation of the deployed
router revision is still pending, like transcriptions.

`/v1/audio/speech/batch` entries were added the same day from the same
source check (`main` at `cee398ffe8a1d64ca8d05ca2ef2ba984b221931c`): the
OpenAI parser does **not** claim the batch path, so with the default parser
list's passthrough fallback the batch body is forwarded uninterpreted — the
rerank caveat pattern. No model field or item-text tokens reach
request-derived scorers, so `token-load-scorer` is **diagnostic** for this
endpoint (a batch token-load ranking cannot be attributed to it); the other
request-derived scorers carry warnings (fallback, spreading, or no effect —
all still real routing behavior). Two deployment qualifications: an explicit
`requestHandler.parsers` list without the passthrough fallback can reject
the route outright, and pod-level metric signals depend on the deployment's
metric mapping — active-request and queue remain the verified signals.
Gateway-layer body-based routing for batch speech is a deployment question,
not an EPP one.

OCR chat-workload entries were added on December 2, 2026 from the llm-d
multimodal token-estimation documentation and the Gemma 4 model card. OCR is
a **workload** of `/v1/chat/completions` (one inline image plus an
extraction prompt per request), not a separate endpoint, and its caveats are
workload-conditional: they appear only when the run form or comparison
selects the OCR workload. The image-bearing request's per-image token
contribution depends on the configured EPP token producer: a matched static
estimate charges a fixed configured amount per image (Gemma 4 budgets
70/140/280/560/1120, default 280) regardless of resolution; a dynamic
estimate derives it from decoded dimensions (shipped defaults calibrated for
Qwen-VL patch geometry); the vLLM render backend supplies the model
processor's exact tokens and placeholders rather than an estimate. Image
identity does not by itself change the token-load score, and resolution
changes it only under the dynamic estimate. Approximate prefix matching can
match different images whose placeholder token spans are identical —
including with render-supplied tokens — while precise prefix-cache routing
keys on media content hashes, so whether image identity affects cache
affinity depends on the deployed cache producer. These are advisories
pointing at deployment validation: the dashboard deliberately does not read
the token-producer configuration — a blanket warning would misfire for
supported models like Qwen-VL, and the current ConfigMap says nothing about
how a saved run was routed. Verify the deployed EPP token producer and its
image-token contribution on the cluster before attributing an OCR
token-load ranking.

Token-load accounting now carries a warning: output estimation defaults
off, input load can be released at first response, and prefix-match data can
discount input even without a prefix scorer in the selected profile. New main
builds optionally estimate TTS output frames (#4382); this remains a heuristic.
TTS fingerprints also depend on full input and conditioning (#4059).

The built-in Omni metric mapping (#4381) supplies pipeline waiting/running
counts but leaves KV usage unmapped. KV scoring needs verification until a meaningful
metric/stage mapping is verified. Successful scraping alone does not prove it.

Predictor servers may run as sidecars or services. Container presence does not
establish health, training or prediction coverage. Checked main skips predictions
for never-scraped endpoints, ranks endpoints without predictions behind predicted
candidates, and uses a KV/queue/prefix fallback when no predictions exist.

All scorer caveats appear as warnings with short explanations and expandable
details. They do not suppress Compare winner highlighting — a highlighted
profile has the best observed latency for the selected metric, which does not
attribute the result to any scorer. Diagnostic-status caveats are the same
kind of advisory label, worded more strongly: they mark a structural absence
of the scorer's signal for the endpoint (token-load on rerank's passthrough
path), and state that a latency difference cannot demonstrate that scorer's
effect there. A warning identifies the affected scorer in mixed profiles; no
warning does not establish operability.
Checks use the current configuration and cluster view, not a historical run snapshot.
