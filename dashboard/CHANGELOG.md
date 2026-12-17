# Changelog

Manual log of released dashboard versions. To cut a release: bump `version`
in `dashboard/frontend/package.json`, add a section here in the same commit,
and tag that commit (e.g. `git tag -a v0.1.14 -m "Dashboard v0.1.14"`).
Fixes accumulate under **Unreleased** until the next version is cut.

The version label in the dashboard's top bar identifies the built frontend;
when reporting issues, include it.

## Unreleased


## ## 0.1.18 — 2026-12-17

- Trim surrounding whitespace from gateway and cluster settings before lookups and benchmark runs.
- Add audio-in chat with streamed tool-call validation and comparisons across matching inputs and tool definitions.
- Store dashboard benchmark paths relative to the repository in run metadata and logs.
- Keep New Run's detected profiles and selection header when switching views. Changing the EPP target clears discovery.
- Name HTML exports using the lowercase run name, with the stored run ID as a fallback.
- Hide and omit the default weight for a lone scorer in Builder. Preserve custom weights and keep weights explicit for profiles with multiple scorers.
- Let Builder create and edit picker-only profiles for baselines. EPP score collection treats zero totals as complete when the profile has no scorers.
- Show serving-pod attribution and EPP picker selections separately in RunView and HTML exports, with coverage from saved results.
- Read weighted EPP candidate totals from llm-d-router v1.1’s endpoint-ID map as well as the older list format. Missing or malformed totals still produce partial score records.
- Detect the EPP profile selection header when loading profiles from a cluster. Named runs can also use a manual override or `--profile-header`; the cluster-default run stays header-free. Record the header used by named profiles in JSON and HTML exports.

## 0.1.17 — 2026-12-03

- Record and compare single-speech voice and format: the values were pinned in every request but never recorded, so differing voices or formats could compete for a winner. Now recorded like batch speech, shown in the HTML export, and confirmed differences block winner highlighting (unknowns only warn).
- Write model, endpoint, modalities and the effective prompt sequence on every CLI export (single and suite): single-run chat and embeddings exports carried none, hiding workload differences and sending imported embeddings reports to the chat caveat fallback. Empty prompts export as `[""]` for JSON endpoints, `[]` for multipart ones; legacy `transcription_hints` reports compare equal to new ones.
- Fix Compare highlighting a winner on thin data: highlighting now requires at least two profiles with a value at the selected metric/statistic/load, every latency cell shows valid/submitted requests plus the metric's sample count, incomplete coverage is an advisory, and the highlight is described as the lowest observed latency.
- Fix builder reverts targeting the wrong cluster object: revert now restores the exact saved ConfigMap, key and container instead of re-discovering them (old backups fall back to the `epp` container), and an unresolvable target fails before any patch.
- Fix backend attribution discarding healthy Gateways' records when one `oc logs` read fails: failed reads now continue, keeping routing data from healthy replicas; each persistently failing pod is reported once.
- Fix a run-storage collision: distinct profile names can sanitize to the same result file (`queue` and `queue-` both became `profiles/queue.json`), letting one attempt overwrite another's results. Result files now carry the attempt index; existing runs keep resolving through their recorded paths.
- Support `/v1/audio/speech/batch` runs: one JSON request carries the whole item list (the prompt sequence is the batch, at most 32), voice and format pinned and recorded, exactly one validated result per submitted index. Partial batches stay in routing counts with a Partial column but are excluded from latency; end-to-end is the only metric; Compare blocks differing item lists, voices or formats. On router `main` the path rides the passthrough fallback — token-load is diagnostic (rerank pattern).
- Support `/v1/audio/translations` runs: the speech-to-text machinery on the translation route, as a separate endpoint (same request shape, validation, metrics and Compare confounders as transcriptions; streaming emits `translation.chunk` events). No `language` field is sent — a tool choice for the Whisper-to-English workload; the prompt stays an optional hint.
- Add a non-streaming delivery mode to `/v1/audio/speech` (`--no-speech-stream`; streaming stays the default): one complete audio body, end-to-end latency only. Validation requires a nonempty audio body (Content-Type or signature; zero-frame WAVs rejected); usage is read from `x-vllm-omni-*-tokens` headers when present. The mode is recorded and Compare blocks cross-mode comparisons.
- Add an offline HTML export per run ("Export HTML" in RunView; works for imported reports too): a self-contained file with the summary table, stored charts and eligibility-filtered histograms, pod routing breakdown, per-request details, provenance and the curated scorer caveats for the recorded route. Only an explicit field allowlist is rendered — API keys, prompts and error bodies never enter the file.
- Add an OCR workload to `/v1/chat/completions` (Chat / OCR in the run form; `--workload ocr`): one inline image plus an extraction prompt per request, with TTFT/TTFO/TPOT/end-to-end metrics and a recorded `max_tokens` cap (default 64). Input image, workload, prompts and cap are recorded and compared; scorer caveats gained workload-conditional OCR advisories.
- Support `/v1/rerank` runs: non-streaming end-to-end latency over shape-verified responses (one result per document, finite scores; ranking quality is not judged). Minimal request contract; the effective query and document list are recorded and compared. Documents default to three short texts, overridable with `--documents-file` or the Documents textarea.
- Add a diagnostic severity to scorer caveats: `token-load-scorer` on rerank is diagnostic (the passthrough path supplies no request tokens, so its ranking cannot be attributed to it), and Compare's banner states the highlight marks observed latency, not that scorer's effect. Diagnostics never suppress winner highlighting.
- Support streaming `/v1/completions` runs: TTFT, text chunk gaps, an estimated TPOT (server-reported tokens first, optional local tokenizer as fallback) and end-to-end. Every request carries a recorded `max_tokens` cap (default 64); Compare blocks differing caps, and the effective prompt sequence is written to CLI output.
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
