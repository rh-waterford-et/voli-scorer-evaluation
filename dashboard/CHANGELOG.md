# Changelog

Manual log of released dashboard versions. To cut a release: bump `version`
in `dashboard/frontend/package.json`, add a section here in the same commit,
and tag that commit (e.g. `git tag -a v0.1.14 -m "Dashboard v0.1.14"`).
Fixes accumulate under **Unreleased** until the next version is cut.

The version label in the dashboard's top bar identifies the built frontend;
when reporting issues, include it.

## Unreleased

- Record and compare single-speech voice and format: `/v1/audio/speech` pinned `vivian`/`pcm` (or explicit `--voice`/`--audio-format`) in every request but recorded neither, and Compare checked voice/format only for batch speech — so different voices (generation work) or formats (encoding and transfer time) could compete for a winner. The export now records the effective values for new runs (matching batch), the HTML export renders the voice/format provenance lines for single speech too (previously batch-only), and Compare blocks winner highlighting for confirmed voice or format differences while runs without a recorded or form value only warn (older runs record nothing, and an empty legacy value counts as missing since the backend omits empty flags; an unknown next to a known value is not a confirmed difference). Recorded values win over explicit form values.
- Write workload metadata once for every CLI export: single-run exports for plain chat and embeddings carried no model, endpoint, modalities or effective prompt sequence (only endpoints with a dedicated update block got them), which could hide workload differences and send an imported embeddings report to the chat caveat fallback in Compare. Model, endpoint, modalities and the effective prompt sequence are now written unconditionally for single and suite exports, in the fields the store and Compare already read; the per-endpoint blocks keep only their endpoint-specific fields. An explicitly empty prompt is preserved for JSON endpoints (`--prompt ""` is sent as-is, so it exports as `[""]`); multipart endpoints (image edits, speech-to-text) omit the prompt field entirely when it is empty, so it exports as no prompt (`[]`). Legacy speech-to-text reports now compare equal to new ones: the `transcription_hints` fallback passes every nonempty hint list through the same key helper as recorded prompts (a newline join made the same two hints look different across report generations, and a whitespace-only hint disagreed on the label).
- Fix Compare highlighting a winner on thin data: a profile with one valid response out of a hundred could win on p50, and a single profile with a value at the selected load was highlighted against nothing. Winner highlighting now requires at least two distinct profiles with a value for the selected metric, statistic and load (repeats of one profile count once; the view states "Only one profile has a value" / "No profiles have a value" otherwise), and the highlight is described as the *lowest observed latency*. Every latency cell shows its measurement basis — valid requests out of submitted, plus the selected metric's own sample count (`metrics[metric].n`, kept distinct from request coverage since a chunk-gap metric can have several samples per request) — including cells whose run recorded no value for the metric. Selected runs with incomplete coverage (failed or unvalidated requests, a metric with no samples at this load, or missing request counts in older reports, reported as "coverage unavailable") are listed in an advisory; values stay visible and nothing is suppressed. No percentage thresholds.
- Fix builder reverts targeting the wrong cluster object: `start_revert` ignored the backup's saved ConfigMap and key (re-discovering them from the deployment) and hardcoded the container name, so a revert after an apply that used overrides could patch a different ConfigMap than the one the backup came from. Revert now restores the exact saved ConfigMap, key and container; backups record the container the apply targeted (old backups fall back to the legacy `epp` default), and a backup whose target no longer exists fails the check step before any patch or restart.
- Fix backend attribution discarding healthy Gateways' records: one Gateway whose `oc logs` read failed made the lookup return early, dropping the access-log records already collected from healthy replicas, so every request in the run lost its pod attribution. A failed read now keeps the collected records, retries until the wait deadline, and each persistently failing Gateway pod is reported once after the lookup ends (a pod that recovers on a later poll is not reported). Full record coverage still ends the lookup before the deadline.
- Fix a run-storage collision: distinct profile names can sanitize to the same result file name (leading/trailing separators are stripped and names truncate to 80 characters, so `queue` and `queue-` both became `profiles/queue.json`), letting one attempt's results overwrite another's and loading one attempt's data twice. Result files now carry the attempt index (`profiles/01-queue.json`); existing runs keep resolving through their recorded result paths.
- Support `/v1/audio/speech/batch` runs: one JSON request carries the whole item list — the prompt sequence is the batch (a single prompt is a one-item batch; multi-prompt is one item per nonempty line, at most 32, the tool's cap and the upstream default), and every request sends the same ordered batch across both execution paths (plain and session runs). Voice and format are pinned and recorded (`vivian`/`pcm` defaults, matching single speech). The response must account for every submitted item — exactly one result per index, identity-checked — and each success item's base64 audio is validated with the non-streaming speech rules (declared `media_type` names the format, zero-frame WAVs rejected). Partial batches (some items failed or unvalidated) stay "ok" and in routing counts, with succeeded/failed item counts shown beside the latency results (and a Partial column in the run view and HTML export), but are excluded from CLI summaries, live histograms and export histograms; zero validated items fails the request with its 0/N counts recorded. Per-item usage counters are summed when present (missing counters never appear as zero). End-to-end is the only metric — one number for the whole batch, items generated concurrently server-side. Compare blocks winner highlighting for differing item lists, voices or formats (scoped to batch speech; recorded values win over form params). Scorer caveats: on router `main` at `cee398ffe8a1d64ca8d05ca2ef2ba984b221931c` the OpenAI parser does not claim the path, so with the default passthrough fallback the batch body is forwarded uninterpreted — token-load is diagnostic (rerank pattern); an explicit parser list without the fallback can reject the route, and gateway body-based routing is a deployment question.
- Support `/v1/audio/translations` runs: the existing speech-to-text machinery on the translation route, as a separate endpoint (EPP's OpenAI parser claims both `audio/transcriptions` and `audio/translations` and dispatches them through one multipart parser, verified against llm-d-router `main`). Same multipart request shape, response validation (JSON `text`, plain text, or streaming `translation.chunk` events with `choices[].delta.content`), empty-output exclusion, metrics (batch: end-to-end; streaming: first-text and chunk gaps) and Compare confounders (input audio hash, hints, output mode) as transcriptions — with one deliberate difference: no `language` field is sent — a tool choice for the Whisper-to-English workload (vLLM's translations API accepts `language` and `to_language` extensions, and some models require them); the CLI and the form reject `--language` for translations. The prompt stays an optional, never-defaulted translation hint. Example model: `openai/whisper-large-v3` (editable). Translations runs compare only with translations runs (the routes stay distinct); RunView and the HTML export show a translation mode line; the transcription scorer caveats are mirrored to the route (same passthrough/#3964 story, `verified_as_of` 2026-12-03). Reviewer additions wired in: `--audio YOUR_AUDIO_PATH` in run previews, the store's uploaded-audio metadata fallback, and the imported-report route lookup (previously falling back to chat caveats for unrecognized routes).
- Add a non-streaming delivery mode to `/v1/audio/speech` runs (Speech output: Streaming | Non-streaming in the run form; `--no-speech-stream` on the CLI, streaming stays the default). The request omits `stream`/`stream_format` (the server's documented default) and the response is one complete audio body, so the mode reports end-to-end latency only — TTFA and audio chunk gaps do not apply. Validation requires a nonempty body that is audio by `audio/*` Content-Type or a recognized signature (raw PCM relies on the Content-Type): a 200 HTML gateway page or an unexpected SSE stream fails rather than entering latency samples, a WAV with zero audio frames fails like an empty body, and the declared Content-Type names the format (signature sniffing only backs a missing or generic type, so valid PCM starting with mp3-like sync bytes is never mislabeled); audio content itself is never judged. Token usage is read from the non-streaming response headers (`x-vllm-omni-*-tokens`) when the server sends them. The mode is recorded in CLI output and dashboard results with an explicit-false-safe merge (recorded result first, then params; missing means streaming, since every earlier speech run was), shown as a chip in RunView and a line in the HTML export, and matched by exact route so a future `/v1/audio/speech/batch` run cannot inherit it. Compare blocks winner highlighting across streaming and non-streaming speech runs — delivery mode changes what client-observed end-to-end includes.
- Add an offline HTML export per run ("Export HTML" in RunView; `GET /api/runs/{id}/export`, works for imported reports too): one self-contained file with the summary table, stored p50/p99 comparison charts and eligibility-filtered latency histograms as server-rendered SVG, pod routing breakdown, and collapsible per-request details, plus the run's provenance and the curated scorer caveats for the recorded route (labeled with the catalog's verified-as-of date; re-exporting later picks up updated caveats). The route is resolved from the dashboard params when present, otherwise from the path of the recorded full endpoint URL, so caveats match exactly; stored scorer descriptions drive the per-profile warnings — blank, `unknown`, and `default (not verified)` descriptions read as "Scorer configuration unavailable." while `no scorers` evaluates as a known configuration. Active runs are rejected, failed or cancelled runs export with a partial-results label, and only an explicit field allowlist is rendered as numbers or escaped text — API keys, prompts, command arguments, raw session tokens, input/image metadata beyond formatted numbers, and upstream error bodies (the export shows the numeric HTTP status or fixed labels such as "Connection error" / "Request failed"; the full text stays in RunView) never enter the file or its HTML source.
- Add an OCR workload to `/v1/chat/completions` runs (Chat / OCR in the run form; `--workload ocr` on the CLI): one inline base64 image plus an extraction prompt per request, with TTFT, TTFO (first visible answer text), text chunk gaps, estimated TPOT and end-to-end latency. Every request carries an explicit, recorded `max_tokens` cap (the script's own OCR default, 64); a response with reasoning but no visible answer fails. The input image (hash, dimensions), workload, prompt sequence and cap are recorded and compared — Compare blocks rankings for differing images, caps, or a chat-vs-OCR workload mix. Validation candidate model: `google/gemma-4-E2B-it` (editable). Scorer caveats gained workload-conditional entries: OCR advisories for token-load (the image-token contribution depends on the configured token producer — static Gemma 4 budget, dynamic Qwen-VL dimensions, or the model processor's exact tokens under the vLLM render backend), prefix-cache affinity, and the mm-embeddings cache; EPP token-producer verification stays a deployment-validation item, not a dashboard check.
- Support `/v1/rerank` reranking runs: non-streaming end-to-end latency over shape-verified responses (one result per submitted document, unique in-range indices, finite relevance scores; ranking quality is not judged). The request is the minimal contract (`model`, `query`, `documents`) so older servers without `return_documents` work; replies with or without a document echo are accepted. The effective query sequence and ordered document list are recorded in CLI output and dashboard results; Compare blocks rankings for differing document sets. Rerank documents default to three short texts (served from the script via `GET /api/defaults`, prefilled in the form) and can be overridden with `--documents-file` or the Documents textarea — use a larger fixed corpus for live scorer comparisons.
- Add a diagnostic severity to scorer caveats as a strong advisory label: `token-load-scorer` on rerank is diagnostic (the passthrough path supplies no request tokens, so a rerank token-load ranking cannot be attributed to it), and Compare's banner states plainly that the highlight marks observed latency and a latency difference does not demonstrate that scorer's effect on this path. Other request-derived scorers on rerank carry warnings (fallback or spreading effects remain real routing behavior). Diagnostics never suppress winner highlighting — workload mismatches and invalid results remain the only blocks, consistent with every other endpoint.
- Support streaming `/v1/completions` text-completion runs: TTFT, text chunk gaps, an estimated TPOT (server-reported tokens first, optional local tokenizer as fallback) and end-to-end latency. Every request carries an explicit, recorded `max_tokens` cap (default 64) that dominates request cost and feeds router output-load accounting; Compare blocks rankings for differing caps and warns when the cap is missing from imported reports. The effective prompt sequence and cap are written into CLI output for imported-report comparisons, and the missing-modality check counts completion text as visible text.
- Prefill per-endpoint default prompts in New Run, served from the benchmark script (single source of truth, `GET /api/defaults`); each endpoint remembers its own prompt, and transcription keeps its optional-hint placeholder, never defaulted.

## 0.1.16 — 2026-11-23

- Group runs into named series: a Series field in New Run and a per-run / bulk "Move to series" action in History render as collapsible sections; ungrouped runs stay on top.
- Show scorer warnings immediately from displayed profiles while cluster checks run; ignore stale responses after changes.
- Revalidate the built frontend page on reload so clients can pick up updated dashboard assets.
- Keep scorer warnings visible outside the scrolling profile list, including expanded details.
- Simplify scorer caveats to one Warning badge with short explanations and expandable details; warnings no longer suppress Compare winner highlighting.
- Sync the script map when loading or refreshing cluster profiles.
- Add button hover hints for profile refresh and copying live YAML.

## 0.1.15 — 2026-11-16

- Update scorer caveats and improve predictor prerequisite checks.
- Persist New Run and Builder form entries as browser-local drafts; fresh browsers start with placeholder-only fields instead of hardcoded defaults.
- Re-attach to a running Builder apply job after view switches or reloads; finished job panels can be dismissed.
- Require a model name and show endpoint-specific examples when creating a run.

## 0.1.14 — 2026-11-09

- Support text embeddings with non-streaming response validation and end-to-end latency.
- Support image generation with response validation and size checks in Compare.
- Support image editing with an uploaded input image and comparison checks.
- Support batch transcription with an audio upload, optional language and prompt, and comparison checks.
- Support streaming transcription with an audio upload, first-text latency and comparison checks.
- Add endpoint-specific scorer caveats for image and transcription workloads.
- File input alignment fix.

## 0.1.13 — 2026-10-23

- Improve profile comparison logic to correctly differentiate selected profiles across runs

## 0.1.12 — 2026-10-23

- Fix comparison view bug when selecting profiles from multiple runs; apply minor UI polish

## 0.1.11 — 2026-10-23

- Enable individual profile selection and comparison for compound runs

## 0.1.10 — 2026-10-22

- Add comparison view constraint on runs with multiple profiles; remove source column and note

## 0.1.9 — 2026-10-22

- Fix winner highlighting in compare view

## 0.1.8 — 2026-10-22

- Implement scorer operability checks and caveats in the dashboard

## 0.1.7 — 2026-10-21

- Flag incomparable runs in Compare view

## 0.1.6 — 2026-10-21

- Fix missing model names in dashboard history view

## 0.1.5 — 2026-10-21

- Add dark/light theme toggle

## 0.1.4 — 2026-10-20

- Add profile builder to the dashboard

## 0.1.3 — 2026-10-20

- Add popover hints to dashboard

## 0.1.2 — 2026-10-20

- Remove pre-selected default profile from dashboard, offered as opt-in; profile selection now required

## 0.1.1 — 2026-10-20

- Implement scorer benchmarking dashboard for profile comparisons
