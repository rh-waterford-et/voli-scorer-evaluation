# VOLI Scorer Dashboard

A local web UI for running `scripts/stream_metrics.py` benchmark suites and
exploring the results: pick profiles and flags, watch live progress, sort and
compare profiles by latency metrics, and inspect per-request EPP scoring
decisions. Includes a profile builder for composing, editing, and deleting
EPP scheduling profiles on the cluster.

It is a thin layer over the existing scripts. The backend imports/reuses them
and runs the benchmark as a subprocess.

## What it does

| Area | Details |
|---|---|
| New run | Select profiles (built-in map or live cluster ConfigMap), load settings (`--run NxC`), prompts, and common flags. "Show command" previews the command lines; uploads use a placeholder for the file. Nothing is pre-selected; `default` (no profile selection header → cluster's default profile) is an explicit opt-in listed last. |
| Live progress | Per-profile status, the script's progress lines, and the full stdout/stderr log stream (SSE). Cancel mid-run. |
| Results | Sortable table per profile × load (TTFA/TTFT/TPOT/E2E, mean/p50/p99), expandable to full metrics, serving-pod attribution, EPP picker selections, and per-request details including raw EPP scores, weighted contributions, and picker selection. |
| Charts | p50/p99 comparison bars across profile-runs; latency histograms per run. |
| Compare | Select **profiles** in History — standalone runs directly, suite runs via in-place expansion — and compare any mix in a side-by-side matrix for a chosen metric/statistic/load. Best value highlighted (per-profile across runs, or overall when no profile repeats). Confirmed workload mismatches suppress winner highlighting; scorer warnings remain visible without blocking it; profiles measured within suite runs get an execution-order note. |
| History | Dashboard runs stored under `dashboard/data/runs/`. Selection is per scheduling profile: standalone runs select directly, suite runs (marked `suite`) expand in place to their individual profiles. Entries can be deleted individually or in bulk (deletion is always whole runs). |
| Export | One self-contained HTML file per run ("Export HTML" in RunView, also for imported reports): summary table, p50/p99 comparison charts and eligibility-filtered latency histograms as inline SVG, pod routing, and per-request details in collapsible `<details>` sections — viewable offline, printable to PDF via the expand-all toggle. Carries the run's provenance and the curated scorer caveats for the recorded route, labeled with the catalog's verified-as-of date (re-exporting picks up updates); unresolved scorer descriptions (`unknown`, `default (not verified)`, blank) read as "Scorer configuration unavailable." Active runs are rejected; failed/cancelled runs export with a partial-results label. Only an explicit field allowlist is rendered as numbers or escaped text — API keys, prompts, raw session tokens, and upstream error bodies (numeric status or fixed labels only; full detail stays in RunView) never enter the file. |
| Profile builder | Compose profiles with a picker and optional weighted scorers from the live ConfigMap, edit or delete existing profiles, preview the exact YAML diff, then apply: backup → patch one ConfigMap key → restart EPP → wait for Ready → verify → **sync the script's profile map**. Failed rollouts offer an explicit revert from the saved backup. "Copy live YAML" helps sync Helm values from the live config. |
| Scorer caveats | Per-profile warnings from `scripts/profile_caveats.json` (curated, endpoint-conditional, keyed by scorer type) plus live prerequisite checks against the EPP Deployment (e.g. the latency predictor sidecars). Badges in New Run, banners on run results, composer hints in the Builder, and interpretation notes in Compare. |

The builder is the only part that modifies the cluster, and only through the
explicit preview → confirm → apply chain described below.

**Script profile map sync:** the map `stream_metrics.py` uses for validation
and labels lives in `scripts/profile_scorers.json` (tracked default). Every
successful apply, Builder's "Refresh", and New Run's "Load from cluster"
mirror the live scheduling profiles into `scripts/profile_scorers_local.json` (gitignored,
takes precedence). This keeps New Run's profile list, `--list-profiles`,
`--profiles`/`--suite` validation, and result scorer labels aligned with the
cluster, with no repository churn and no `unknown` labels.

**Scorer warnings:** `scripts/profile_caveats.json` contains concise,
endpoint-specific warnings by scorer type and longer details. The dashboard
also checks for known predictor containers. Missing containers produce a
warning because the services may run separately; their presence does not prove
readiness or training. The dashboard does not verify router versions, token
signals or actual cache hits. No warning means no applicable issue was found,
not that operability was verified. Warnings identify the affected scorer in
mixed profiles and do not suppress Compare winner highlighting. Confirmed
workload mismatches and invalid results retain their existing safeguards.
Checks use current configuration, not a historical run snapshot. The source
review date remains `verified_as_of` in the JSON.

New Run checks the displayed profiles against the local caveats immediately,
even with no cluster settings. When cluster details are available, a separate
live check refines the warnings; a slow or unavailable cluster does not delay
the local warnings. Refreshing profiles rechecks the displayed list. Results
and Compare also show local warnings while their live check is pending.

**Profile selection header.** In New Run, **Load from cluster** reads the
header and profiles from the same EPP ConfigMap. Discovery survives view
switches until you change the EPP target or reload the dashboard. Use
**Load from cluster** to refresh it after a cluster-side change. The optional
override takes priority. Offline runs use `EPP-Profile` unless you override it. A discovered
header handler with no name uses `x-llm-d-epp-profile` (llm-d-router v1.0/v1.1).
The `default` choice sends no selection header and shows the cluster fallback
when known. The tool reserves that choice even when the cluster has a separate
profile named `default`. With one effective profile, the dashboard offers
only the cluster default. JSON and HTML exports record the header sent by
named runs.

A picker-only profile can serve as a round-robin baseline. Remove all scorer
rows and select an existing `max-score-picker` that returns one endpoint.
With a stable candidate set, the picker rotates among the equal scores.

Builder hides the weight field and omits `weight: 1` from YAML for a lone
default-weight scorer. A custom weight stays editable and explicit, and
profiles with multiple scorers show and write each weight.

## Safety / access model

- The backend binds to localhost and has no authentication — run it on your
  workstation only.
- Starting a run sends benchmark requests to the configured Gateway URL, and
  (unless disabled) runs read-only `oc` queries: `oc get pods`, `oc logs` on
  Gateway pods, and with `--epp-scores` also `oc get deployment/configmap` and
  `oc logs` on EPP pods.
- "Load from cluster" in the profile picker and "Refresh" in Builder run
  `oc get deployment` + `oc get configmap` to list live profiles and update
  the local script map from the same snapshot. The cluster reads are read-only;
  the list includes combined profiles and weights absent from the tracked map.
- **The profile builder mutates the cluster** and is the only feature that
  does. Every apply:
  1. re-fetches the ConfigMap and refuses if it changed since your preview
     (resourceVersion guard);
  2. saves the previous content as a backup under `dashboard/data/configmap-backups/`;
  3. patches exactly one data key of one ConfigMap (`oc patch --type merge`);
  4. restarts the EPP deployment (`oc rollout restart`) and waits for Ready
     (`oc rollout status`);
  5. verifies the requested change is present in the live config.
  Failed rollouts are never auto-reverted — the UI shows the error and offers
  an explicit revert from the saved backup. A revert restores the exact
  ConfigMap, data key and container the backup was taken from (not what
  discovery would resolve now); if that target no longer exists, the job
  fails before patching anything. Restores themselves create a new
  backup first, so they can be undone too. Your oc login needs patch rights on
  the ConfigMap and rollout rights on the Deployment.
- The live ConfigMap is the builder's only source of truth (it is
  Helm-managed and diverges from the repo template; a Helm upgrade may
  overwrite builder changes — the UI warns about this).
- Profile map sync writes only the gitignored
  `scripts/profile_scorers_local.json`; tracked files (including
  `stream_metrics.py` and `profile_scorers.json`) are never modified by the
  dashboard.
- All state lives under `dashboard/data/` (gitignored). Deleting a dashboard
  run in the UI deletes only its folder there. Repository reports can also be
  deleted from History — that removes the committed file from the working
  tree, and committing the deletion makes it permanent.

## Setup

Requirements: Python 3.12+, Node 18+, and [uv](https://docs.astral.sh/uv/).
Run the following commands from the repository root.

Install uv if needed:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```bash
# backend venv (inside the repo)
uv venv --python 3.12 dashboard/.venv
uv pip install --python dashboard/.venv/bin/python -r dashboard/backend/requirements.txt

# frontend
(cd dashboard/frontend && npm install && npm run build)
```

For `/v1/chat/completions` runs, the benchmark needs a tokenizer, so install
`transformers` into the same venv (TTS, embeddings, rerank, image and
transcription runs need nothing extra; `/v1/completions` runs accept a
tokenizer optionally as the TPOT fallback):

```bash
uv pip install --python dashboard/.venv/bin/python transformers
```

## Run

```bash
# from the repository root
dashboard/.venv/bin/uvicorn app:app --app-dir dashboard/backend --port 8765
```

Then open <http://localhost:8765>.

Each endpoint has a default request prompt, prefilled in the run form and
served from the benchmark script (`GET /api/defaults`), so the form always
shows what the CLI sends with `--prompt` omitted. Transcription prompts are
optional recognition hints and are never defaulted. Rerank runs additionally
prefill the script's default documents (three short texts); the prompt is the
query. The OCR chat workload has its own default extraction prompt and token
cap, served the same way, and each workload keeps its own form slot — a
custom prompt or cap never leaks between the chat and OCR workloads or into
other endpoints.

### Endpoint behavior

- `/v1/chat/completions` and `/v1/audio/speech` report streaming latency
  metrics where applicable, as well as end-to-end latency.
- The OCR **workload** of `/v1/chat/completions` (Chat / OCR in the run form;
  `--workload ocr` on the CLI) sends one inline base64 image plus an
  extraction prompt with every request — inline bytes are the only form the
  router can read dimensions from, and the image part precedes the text part
  per the model's documented modality ordering. Every request carries an
  explicit, recorded `max_tokens` cap (default 64, the script's own OCR
  default) and reports TTFT, TTFO (first visible answer text), text chunk
  gaps, an estimated TPOT and end-to-end latency. A response with reasoning
  but no visible answer text fails — a thinking model can consume the cap
  with reasoning alone, so raise it if that happens. The input image (hash
  and dimensions) and the workload are recorded and compared: Compare blocks
  rankings for differing images, caps, or a chat-vs-OCR workload mix. The
  image-token contribution reaching token-load depends on the deployed token
  producer (static per-image budget for Gemma 4, dimension-based for Qwen-VL,
  the model processor's exact tokens under the vLLM render backend) — see
  the OCR advisory in the scorer caveats and verify the deployed producer on
  the cluster before attributing a token-load ranking. Validation candidate
  model: `google/gemma-4-E2B-it` (editable; confirm with a streamed request
  on the intended serving image).
- **Audio-in chat** on `/v1/chat/completions` sends the same PCM WAV inline
  with every request, along with a prompt and function tools. The default tools
  are `get_weather` and `book_table`. On the CLI, use
  `--workload audio --audio clip.wav`. You can override the tools with
  `--tools-file tools.json` (an OpenAI-style array of function definitions)
  and set `--max-tokens` (default 256). TTFT starts at the first visible text
  or tool-call delta. TPOT for tool calls uses server completion-token counts.
  Valid calls name a declared tool and provide a JSON object as arguments.
  Request details show tool names, argument validation, and finish reasons.
  Compare checks the clip hash and duration, tool definitions, and output cap.
  For a deployment smoke test, use a clip that asks for a declared tool and
  confirm that the server returns a valid call. Verify audio token accounting
  on the deployed EPP before interpreting scorer comparisons.
- `/v1/completions` sends a streaming text-completion request with an
  explicit, recorded `max_tokens` cap (default 64) and reports TTFT, text
  chunk gaps, an estimated TPOT (server usage when present, else the optional
  tokenizer) and end-to-end latency. The cap dominates request cost and the
  router can read it for output-load accounting, so Compare blocks rankings
  for differing caps. Support is model and task dependent — verify the
  deployed server serves the path before running.
- `/v1/embeddings` reports the returned vector's dimension and end-to-end
  latency. Embeddings do not stream.
- `/v1/rerank` sends the minimal rerank contract (`model`, `query`,
  `documents`) and reports end-to-end latency. Validation is shape-level —
  one result per submitted document, unique in-range indices, finite scores;
  ranking quality is not judged, and document echoes are optional. The
  effective query and ordered document list are recorded and compared;
  documents default to three short texts (served from the script) and can be
  overridden per run. On current router builds the request is forwarded
  unparsed (default parser list), so token-load is labeled diagnostic — a
  rerank token-load ranking cannot be attributed to that scorer on this
  path. The label is advisory like all caveats; evaluate replica selection
  with active-request or queue metrics instead.
- `/v1/audio/speech` generates speech from a prompt. The default streaming
  mode reports TTFA, audio chunk gaps and end-to-end latency; the form's
  Speech output setting (or `--no-speech-stream` on the CLI) selects
  non-streaming delivery — the request omits the streaming fields and the
  response is one complete audio body, so only end-to-end latency is
  reported. A non-streaming response must be a nonempty audio body, by
  `audio/*` Content-Type or a recognized signature (raw PCM has no
  signature and relies on the Content-Type), so a 200 HTML page or an
  unexpected SSE stream fails rather than entering latency samples. The
  declared Content-Type names the format — signature sniffing only backs a
  missing or generic type, so valid PCM starting with mp3-like sync bytes
  is never mislabeled — and a WAV with zero audio frames fails like an
  empty body; audio content itself is never judged. Token usage is read
  from the non-streaming response headers when the server sends them. The
  delivery mode is recorded with every run, and Compare blocks winner
  highlighting across streaming and non-streaming speech runs.
- `/v1/images/generations` and `/v1/images/edits` request one image and
  report end-to-end latency. Only base64 PNG responses with a valid header
  count towards latency; other recognized formats and URL-only responses are
  reported as unverified and excluded. The header check does not verify the
  whole image.
- Image edits use one uploaded input image, stored with the run and deleted
  with it. Reusing the same input can warm server caches; edit latency includes
  the upload and response processing. Compare blocks rankings for different
  requested image sizes or edit inputs and warns when these are unknown.
- `/v1/audio/speech/batch` sends one JSON request carrying the whole item
  list: the prompt sequence is the batch (a single prompt is a one-item
  batch; the multi-prompt list is one item per nonempty line, at most 32 —
  the upstream default cap), and every request sends the same ordered
  batch. Voice and format are pinned and recorded like single speech. The
  response is one JSON document with per-item base64 audio, per-item usage
  and success/error status; validation requires exactly one result per
  submitted index (identity, not just count) and validates each item's
  audio with the non-streaming speech rules. Partial batches (some items
  failed or unvalidated) stay in routing counts but are excluded from
  latency, rankings, live histograms and HTML export histograms — the
  excluded count is visible as a Partial column in the run view and the
  HTML export and beside valid/failed in the CLI reports; a batch with
  zero validated items fails with its 0/N counts recorded. End-to-end is the only metric — one
  number for the whole batch, with the items generated concurrently
  server-side. Compare blocks winner highlighting for differing item
  lists (prompts), voices or formats. On current router `main` the path is
  forwarded unparsed through the passthrough fallback, so token-load is
  diagnostic for it — see the scorer caveats.
- `/v1/audio/transcriptions` uploads one complete audio file. Batch reports
  end-to-end latency; streaming output also reports time to first transcript
  text and text chunk gaps. Timings include the upload, not multipart
  construction; this is not live microphone input. Empty transcripts are
  excluded from latency statistics. Compare checks input, language, prompt and
  streaming mode. Streaming supports transcript-text events and vLLM's
  chat-shaped transcription events; validate the target server and gateway.
  A single returned text event does not establish incremental delivery.
- `/v1/audio/translations` is the same speech-to-text machinery on the
  translation route (mainline vLLM serves it for any transcription-capable
  model; EPP's OpenAI parser dispatches both paths through one multipart
  parser). Same request shape, metrics, validation and comparison rules —
  except that no `language` field is sent, a tool choice for the
  Whisper-to-English workload: vLLM's translations API accepts `language`
  and `to_language` extensions (some models require them), but the tool
  omits both, and the CLI and the form reject `--language` for
  translations. The prompt is an optional translation hint. Streaming mode emits
  `translation.chunk` events with `choices[].delta.content`, handled by the
  existing chat-shaped parser. Example model: `openai/whisper-large-v3`
  (editable); a non-English clip is the honest smoke test. Translations runs
  compare only with translations runs (distinct route), and the scorer
  caveats mirror the transcription entries.

  CLI example (add `--epp-scores` when EPP decision logging is configured):

  ```bash
  python scripts/stream_metrics.py --endpoint /v1/audio/translations \
    --url http://gateway:8000 --model openai/whisper-large-v3 \
    --audio clip-french.wav --profile PROFILE --run 20x2 \
    --output-json result.json
  ```

  Transcription example (streaming output):

  ```bash
  python scripts/stream_metrics.py --endpoint /v1/audio/transcriptions \
    --url http://gateway:8000 --model MODEL --audio clip.wav \
    --transcription-stream --profile PROFILE --run 20x2 --output-json result.json
  ```

  OCR example (same endpoint, OCR workload — the tokenizer is required like
  any chat run):

  ```bash
  python scripts/stream_metrics.py --endpoint /v1/chat/completions \
    --url http://gateway:8000 --model google/gemma-4-E2B-it \
    --tokenizer google/gemma-4-E2B-it --workload ocr --image scan.png \
    --profile PROFILE --run 20x2 --output-json result.json
  ```

### Frontend dev mode

For UI development with hot reload (backend must be running on 8765):

```bash
cd dashboard/frontend
npm run dev       # http://localhost:5173, proxies /api to :8765
```

### Environment overrides

| Variable | Purpose |
|---|---|
| `VOLI_BENCH_PYTHON` | Interpreter used to run the benchmark (default: the backend venv's python). |
| `VOLI_BENCH_CMD` | Replace `scripts/stream_metrics.py` with another script — used with `dashboard/dev/stub_benchmark.py` for testing without a cluster. |
| `VOLI_OC_CMD` | Replace the `oc` binary with a script (used with `dashboard/dev/fake_oc.py` to test the builder without a cluster). |

## Architecture

```
dashboard/
  backend/          FastAPI app (app.py) + modules
    bench.py        RunParams model -> stream_metrics.py argv construction
    runner.py       RunManager/ManagedRun: subprocess per profile, SSE events
    store.py        Run history under data/runs/<id>/, report ingestion
    cluster.py      Read-only profile discovery + live ConfigMap fetching
    oc.py           oc command wrapper (VOLI_OC_CMD override for offline tests)
    builder.py      Profile builder: validation, YAML compose (ruamel), apply
                    jobs (backup -> patch -> rollout -> verify), backups
  frontend/         React + Vite + Recharts (served by the backend from dist/)
  dev/
    stub_benchmark.py  Offline stand-in for stream_metrics.py (dev/testing)
    fake_oc.py         Offline stand-in for oc, for builder apply testing
  data/runs/        Runtime state (gitignored)
  data/configmap-backups/  Pre-apply ConfigMap snapshots (gitignored)
  data/builder-jobs/       Apply job records (gitignored)
```

A run executes the benchmark **once per selected profile** in single-profile
mode (`--profile NAME`), with one `--run NxC` per load setting. That mode
accepts any profile name — including cluster-discovered combined profiles that
are not in the script's `PROFILE_SCORERS` map — and the per-profile JSON
outputs are merged into one document for the UI.

The builder round-trips the live ConfigMap's plugin YAML with `ruamel.yaml`
so comments, ordering, and quoting are preserved; only the requested change
is written. It composes profiles from plugin instances already instantiated
in the live config (e.g. `queue`, `activeRequest`, `maxScore`); instantiating
brand-new plugin types with parameters is out of scope for now.

Each stored run keeps `meta.json`, the full `log.txt`, and the per-profile
result JSON, so history survives backend restarts. New runs record benchmark
and input paths relative to the repository in metadata and logs. If the
backend restarts while a run is active, the run is marked `interrupted` (the orphaned
subprocess is not tracked); avoid restarting the backend mid-run.

## API summary

| Endpoint | Purpose |
|---|---|
| `GET /api/profiles` | Script profile map (local synced file if present, else tracked default). |
| `GET /api/profiles/check?endpoint=…` | Per-profile scorer operability: curated caveats + live prerequisite checks (read-only). |
| `POST /api/profiles/check-local` | Check the supplied profile scorer types against curated caveats without a cluster lookup. |
| `GET /api/profiles/cluster?namespace=…` | Live EPP profiles from the ConfigMap (read-only). |
| `POST /api/profiles/refresh` | Load live profiles and update the local script map from one snapshot. |
| `POST /api/runs` | Start a run with JSON `{name?, params}`. Image edits and transcriptions use multipart form data with that JSON in `params` and the upload in `file`. |
| `POST /api/runs/preview` | Show the command lines without running. |
| `GET /api/runs` | History (dashboard runs + `reports/*.json`). |
| `GET /api/runs/{id}` | Run detail with merged results. |
| `GET /api/runs/{id}/events` | SSE progress stream. |
| `GET /api/runs/{id}/log?tail=N` | Captured benchmark log. |
| `POST /api/runs/{id}/cancel` / `DELETE /api/runs/{id}` | Cancel / delete. |
| `GET /api/builder/state` | Live config for the builder (read-only). |
| `POST /api/builder/preview` | Validate an operation and return the YAML diff (no change). |
| `POST /api/builder/apply` | Start an apply job (backup → patch → rollout → verify). |
| `GET /api/builder/jobs[/{id}]` | Apply job status / history. |
| `GET /api/builder/backups` · `POST /api/builder/revert` | List backups / restore one. |
| `POST /api/builder/sync-map` | Mirror live profiles into the script's local map. |
| `GET /api/builder/live-yaml` | Raw live plugin YAML (read-only). |

## Testing without a cluster

```bash
VOLI_BENCH_CMD=dashboard/dev/stub_benchmark.py \
  dashboard/.venv/bin/uvicorn app:app --app-dir dashboard/backend --port 8765
```

The stub writes plausible result JSON without contacting any gateway; it also
exercises SSE progress, logs, failure handling (set `STUB_FAIL=1`), and
cancellation. The committed `reports/*.json` files appear in History for
testing the result views with real data.

The builder's apply chain can be tested the same way against a fake oc backed
by the repo template:

```bash
VOLI_OC_CMD=dashboard/dev/fake_oc.py \
  dashboard/.venv/bin/uvicorn app:app --app-dir dashboard/backend --port 8765
```

The fake cluster state lives in `dashboard/data/fake-oc-state.json` (delete it
to re-seed). `FAKE_OC_MODE=patch|restart|rollout` forces a failure at that
step to exercise the failure and revert paths.

## Local vLLM-Omni development setup

For a local backend, this example uses an NVIDIA GPU on Linux x86_64 with a
CUDA 13-compatible driver. See the [vLLM-Omni GPU installation guide](https://docs.vllm.ai/projects/vllm-omni/en/latest/getting_started/installation/gpu/)
for hardware requirements and other platforms. Create a separate temporary
environment so its dependencies do not affect the dashboard environment:

```bash
uv venv --python 3.12 --seed /tmp/voli-vllm-omni
source /tmp/voli-vllm-omni/bin/activate

uv pip install vllm==0.32.0 --torch-backend=cu130
uv pip install vllm-omni==0.32.0

# Serve a text-embedding model
vllm serve Qwen/Qwen3-Embedding-0.6B --port 8091
```

This uses vLLM's regular embedding server; vLLM-Omni is not required for that
specific model. In the dashboard, select `/v1/embeddings`, set the URL to
`http://localhost:8091` and the model to the served model name, select the
`default` profile, and enable **Skip pod/Gateway backend lookup**. Leave EPP
score collection off. The dashboard's separate EPP caveat check may report
cluster access as unavailable; it is not needed for this local request.
