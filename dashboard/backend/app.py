"""FastAPI application for the VOLI scorer-evaluation dashboard.

Run from the repository root:

    dashboard/.venv/bin/uvicorn app:app --app-dir dashboard/backend --port 8765

Serves the built frontend (dashboard/frontend/dist) if present, plus the
JSON API under /api. All state lives under dashboard/data.
"""

import json
import queue
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

import bench
import builder
import caveats as caveats_module
import cluster
import report_html
import runner
from paths import FRONTEND_DIST
from routing_summary import summarize_routing
from store import RunStore, normalize_output, summarize_output

app = FastAPI(title="VOLI scorer-evaluation dashboard")
store = RunStore()
manager = runner.RunManager(store)
builder_manager = builder.BuilderManager()
store.mark_interrupted_on_startup()


class CreateRunRequest(BaseModel):
    name: Optional[str] = None
    # Journal metadata for grouping runs in History; not a benchmark parameter
    # and never part of the script invocation.
    series: Optional[str] = None
    params: bench.RunParams


class SeriesRequest(BaseModel):
    series: Optional[str] = None


class LocalProfileCheckRequest(BaseModel):
    endpoint: str
    profiles: dict[str, list[str]]
    # Chat-completions workload ("chat" or "ocr"); None means the default
    # plain chat workload.
    workload: Optional[str] = None


def _checked_workload(endpoint: str, workload: Optional[str]) -> Optional[str]:
    """Validate a workload filter; only chat completions has workloads."""
    if workload is None:
        return None
    if workload not in ("chat", "ocr", "audio"):
        raise HTTPException(status_code=400, detail="workload must be chat, ocr, or audio")
    if endpoint != "/v1/chat/completions":
        raise HTTPException(status_code=400, detail="workload applies only to /v1/chat/completions runs")
    return workload


# -- health --------------------------------------------------------------------


@app.get("/api/health")
def health():
    return {"status": "ok", "benchmark_command": manager.command}


# -- profiles ------------------------------------------------------------------


@app.get("/api/profiles")
def profiles():
    """Script profile map (local synced file if present, else tracked default)."""
    return {
        "source": "builtin",
        **cluster.map_source_info(),
        "profiles": cluster.builtin_profiles(),
    }


@app.get("/api/profiles/cluster")
def profiles_cluster(
    namespace: bench.TrimmedStr = "vllm-omni-validation",
    epp_deployment: bench.TrimmedStr = "endpoint-picker-epp",
    epp_container: bench.TrimmedStr = "epp",
    configmap: Optional[bench.TrimmedStr] = None,
    config_key: Optional[bench.TrimmedStr] = None,
):
    """Live EPP scheduling profiles. Read-only: `oc get deployment/configmap`."""
    return cluster.discover_profiles(namespace, epp_deployment, epp_container, configmap, config_key)


@app.get("/api/profiles/check")
def profiles_check(
    endpoint: str,
    namespace: bench.TrimmedStr = "vllm-omni-validation",
    epp_deployment: bench.TrimmedStr = "endpoint-picker-epp",
    epp_container: bench.TrimmedStr = "epp",
    workload: Optional[str] = None,
):
    """Scorer operability per profile: curated caveats (endpoint- and
    workload-conditional) plus live requirement checks against the EPP
    Deployment.

    Profiles are resolved from the script map and, when cluster access is
    available, the live ConfigMap (live takes precedence). Without cluster
    access, prerequisite checks are reported as warnings.
    """
    workload = _checked_workload(endpoint, workload)
    caveats = caveats_module.load_caveats()

    profile_types: dict[str, list[str]] = {}
    from stream_metrics import ENDPOINTS, load_profile_scorers

    for name, description in load_profile_scorers().items():
        profile_types[name] = caveats_module.scorer_types_from_description(description)

    deployment = None
    cluster_access = "ok"
    cluster_error = None
    try:
        fetched = cluster.fetch_config(namespace, epp_deployment, epp_container)
        deployment = fetched["deployment"]
        state = builder.build_state(fetched)
        type_of = {instance["name"]: instance["type"] for instance in state["instances"]}
        for profile in state["profiles"]:
            profile_types[profile["name"]] = [
                type_of.get(scorer["name"], scorer["name"])
                for scorer in profile.get("scorers") or []
            ]
    except HTTPException as error:
        cluster_access = "unavailable"
        cluster_error = str(error.detail)

    profiles = {
        name: caveats_module.evaluate_types(types, endpoint, caveats, deployment, workload)
        for name, types in profile_types.items()
    }

    # Type-keyed, cross-endpoint view for the Builder's composer.
    used_types = {scorer_type for types in profile_types.values() for scorer_type in types}
    scorer_entries = {}
    for scorer_type in sorted(used_types | set((caveats.get("scorers") or {}).keys())):
        entry = (caveats.get("scorers") or {}).get(scorer_type)
        if not isinstance(entry, dict):
            continue
        scorer_entries[scorer_type] = caveats_module.evaluate_scorer_across_endpoints(
            entry, list(ENDPOINTS), deployment
        )

    return {
        "verified_as_of": caveats.get("verified_as_of"),
        "cluster_access": cluster_access,
        "cluster_error": cluster_error,
        "endpoint": endpoint,
        "workload": workload,
        "profiles": profiles,
        "scorers": scorer_entries,
    }


@app.post("/api/profiles/check-local")
def profiles_check_local(request: LocalProfileCheckRequest):
    """Immediately check the displayed profiles without querying the cluster."""
    workload = _checked_workload(request.endpoint, request.workload)
    caveats = caveats_module.load_caveats()
    profiles = {}
    for name, descriptions in request.profiles.items():
        types = []
        for description in descriptions:
            types.extend(caveats_module.scorer_types_from_description(description))
        profiles[name] = caveats_module.evaluate_types(types, request.endpoint, caveats, None, workload)
    return {
        "verified_as_of": caveats.get("verified_as_of"),
        "cluster_access": "not_checked",
        "cluster_error": None,
        "endpoint": request.endpoint,
        "workload": workload,
        "profiles": profiles,
        "scorers": {},
    }


# -- profile builder --------------------------------------------------------------


@app.get("/api/builder/state")
def builder_state(
    namespace: bench.TrimmedStr = "vllm-omni-validation",
    epp_deployment: bench.TrimmedStr = "endpoint-picker-epp",
    epp_container: bench.TrimmedStr = "epp",
    configmap: Optional[bench.TrimmedStr] = None,
    config_key: Optional[bench.TrimmedStr] = None,
):
    """Live config for the builder: instances, profiles, picker, warnings. Read-only."""
    fetched = cluster.fetch_config(namespace, epp_deployment, epp_container, configmap, config_key)
    state = builder.build_state(fetched)
    state["namespace"] = namespace
    state["epp_deployment"] = epp_deployment
    return state


@app.post("/api/builder/preview")
def builder_preview(request: builder.BuilderRequest):
    """Validate an operation and return the diff. No cluster change."""
    return builder.preview_operation(request)


@app.post("/api/builder/apply")
def builder_apply(request: builder.BuilderRequest):
    """Apply an operation: backup -> patch ConfigMap -> restart EPP -> verify."""
    preview = builder.preview_operation(request)
    if not preview["ok"]:
        raise HTTPException(status_code=400, detail="; ".join(preview["errors"]))
    job_id = builder_manager.start_apply(request)
    return {"job_id": job_id}


@app.get("/api/builder/jobs")
def builder_jobs():
    return builder_manager.list_jobs()


@app.get("/api/builder/jobs/{job_id}")
def builder_job(job_id: str):
    view = builder_manager.get_job(job_id)
    if view is None:
        raise HTTPException(status_code=404, detail="job not found")
    return view


@app.get("/api/builder/backups")
def builder_backups():
    return builder.list_backups()


@app.post("/api/builder/revert")
def builder_revert(request: builder.RevertRequest):
    """Restore a saved backup (itself going through the full apply chain)."""
    job_id = builder_manager.start_revert(request.backup_id)
    return {"job_id": job_id}


@app.get("/api/builder/live-yaml")
def builder_live_yaml(
    namespace: bench.TrimmedStr = "vllm-omni-validation",
    epp_deployment: bench.TrimmedStr = "endpoint-picker-epp",
    epp_container: bench.TrimmedStr = "epp",
    configmap: Optional[bench.TrimmedStr] = None,
    config_key: Optional[bench.TrimmedStr] = None,
):
    """Raw live plugin YAML (read-only), e.g. for syncing Helm values."""
    fetched = cluster.fetch_config(namespace, epp_deployment, epp_container, configmap, config_key)
    return {
        "text": fetched["text"],
        "configmap": fetched["configmap_name"],
        "config_key": fetched["config_key"],
        "resource_version": fetched["resource_version"],
    }


@app.post("/api/builder/sync-map")
def builder_sync_map(request: builder.SyncMapRequest):
    """Mirror the live scheduling profiles into the script's local profile map."""
    fetched = cluster.fetch_config(
        request.namespace, request.epp_deployment, request.epp_container,
        request.configmap, request.config_key,
    )
    state = builder.build_state(fetched)
    document = builder.sync_profile_map(state, request.namespace)
    return {
        "synced": len(document["profiles"]),
        "synced_at": document["synced_at"],
        "source": document["source"],
        "file": builder.SCRIPT_MAP_LOCAL.name,
    }


@app.post("/api/profiles/refresh")
def refresh_profiles(request: builder.SyncMapRequest):
    """Load and sync profiles from one live ConfigMap snapshot."""
    fetched = cluster.fetch_config(
        request.namespace, request.epp_deployment, request.epp_container,
        request.configmap, request.config_key,
    )
    profiles = cluster.profiles_from_fetched(fetched, request.namespace, request.epp_deployment)
    state = builder.build_state(fetched)
    state["namespace"] = request.namespace
    state["epp_deployment"] = request.epp_deployment
    try:
        document = builder.sync_profile_map(state, request.namespace)
        sync = {"ok": True, "synced_at": document["synced_at"],
                "source": document["source"], "count": len(document["profiles"]), "error": None}
    except OSError as error:
        sync = {"ok": False, "synced_at": None, "source": None, "count": None, "error": str(error)}
    return {"profiles": profiles, "builder": state, "sync": sync}


# -- runs ----------------------------------------------------------------------


@app.post("/api/runs/preview")
def preview_run(request: CreateRunRequest):
    """Show the exact command lines a run would execute, without running them."""
    return manager.preview(request.params)


@app.post("/api/runs")
async def create_run(request: Request):
    """Create a run.

    Accepts the usual JSON body, or multipart/form-data with a "params"
    field (the same JSON as a string) plus a "file" upload for
    /v1/images/edits (image), /v1/audio/transcriptions and
    /v1/audio/translations (audio), and OCR
    chat-completions (image) runs. The uploaded file is stored inside the
    run directory, so deleting the run removes it; its hash and metadata
    are kept in the run params and results for comparison checks.
    """
    upload_data = None
    upload_name = None
    if request.headers.get("content-type", "").startswith("multipart/"):
        async with request.form() as form:
            if "params" not in form:
                raise HTTPException(status_code=400, detail="multipart requests need a 'params' field")
            try:
                payload = json.loads(str(form["params"]))
            except ValueError:
                raise HTTPException(status_code=400, detail="the 'params' field must contain JSON")
            file = form.get("file")
            if file is not None and hasattr(file, "read"):
                upload_data = await file.read()
                upload_name = getattr(file, "filename", None)
    else:
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise HTTPException(status_code=422, detail="request body must contain valid JSON") from error
    try:
        body = CreateRunRequest.model_validate(payload)
    except ValidationError as error:
        raise RequestValidationError(error.errors()) from error
    params = body.params
    run_id, _ = manager.plan(params)
    if params.endpoint == "/v1/images/edits":
        if upload_data is None:
            raise HTTPException(status_code=400, detail="/v1/images/edits runs require an uploaded image")
        from stream_metrics import inspect_edit_image

        try:
            inspect_edit_image(upload_data, upload_name or "input-image")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        path, info = store.save_run_input(run_id, upload_data, upload_name or "input-image")
        params.input_file = str(path)
        params.input_info = info
    elif params.endpoint in ("/v1/audio/transcriptions", "/v1/audio/translations"):
        if upload_data is None:
            raise HTTPException(status_code=400, detail=f"{params.endpoint} runs require an uploaded audio file")
        # Audio inputs are accepted as-is: the format label is informational
        # and unrecognized formats are not rejected (the server decides).
        path, info = store.save_run_input(run_id, upload_data, upload_name or "input-audio")
        params.input_file = str(path)
        params.input_info = info
    elif params.endpoint == "/v1/chat/completions" and params.workload == "ocr":
        if upload_data is None:
            raise HTTPException(status_code=400, detail="OCR chat runs require an uploaded image")
        from stream_metrics import inspect_edit_image

        try:
            inspect_edit_image(upload_data, upload_name or "input-image")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        path, info = store.save_run_input(run_id, upload_data, upload_name or "input-image")
        params.input_file = str(path)
        params.input_info = info
    elif params.endpoint == "/v1/chat/completions" and params.workload == "audio":
        if upload_data is None:
            raise HTTPException(status_code=400, detail="audio-in chat requires an uploaded WAV file")
        from stream_metrics import inspect_chat_audio

        try:
            info = inspect_chat_audio(upload_data, upload_name or "input.wav")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        path, stored = store.save_run_input(run_id, upload_data, upload_name or "input.wav")
        params.input_file = str(path)
        params.input_info = {**info, **stored}
    elif upload_data is not None:
        raise HTTPException(status_code=400, detail="file upload is only valid for image-edit, inline chat, and speech-to-text runs")
    run = manager.create(body.name, params, run_id=run_id, series=body.series)
    return {"id": run.run_id}


@app.get("/api/defaults")
def defaults():
    """Workload defaults shared with the frontend.

    Single source of truth: the values the benchmark script itself applies,
    served so the run form can prefill exactly what the CLI would send.
    """
    from stream_metrics import (
        AUDIO_CHAT_MAX_TOKENS, AUDIO_CHAT_PROMPT_DEFAULT,
        OCR_MAX_TOKENS, OCR_PROMPT_DEFAULT, PROMPT_DEFAULTS, RERANK_DOCUMENTS_DEFAULT,
    )

    return {
        "prompt_defaults": PROMPT_DEFAULTS,
        "rerank_documents_default": list(RERANK_DOCUMENTS_DEFAULT),
        "audio_chat_prompt_default": AUDIO_CHAT_PROMPT_DEFAULT,
        "audio_chat_max_tokens_default": AUDIO_CHAT_MAX_TOKENS,
        "ocr_prompt_default": OCR_PROMPT_DEFAULT,
        "ocr_max_tokens_default": OCR_MAX_TOKENS,
    }


@app.get("/api/series")
def series_list():
    """Distinct series labels used by stored runs (for autocomplete)."""
    return {"series": store.list_series()}


@app.post("/api/runs/{run_id}/series")
def set_run_series(run_id: str, request: SeriesRequest):
    """Assign a run to a series, or clear it (ungrouped) with null/empty."""
    try:
        meta = store.set_series(run_id, request.series)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if meta is None:
        raise HTTPException(status_code=404, detail="run not found")
    # Keep an in-flight run's meta in sync so its later status saves do not
    # overwrite the new series with the stale value.
    live = manager.get(run_id)
    if live is not None:
        live.meta["series"] = meta.get("series")
    return {"id": run_id, "series": meta.get("series")}


@app.get("/api/runs")
def list_runs(include_reports: bool = True):
    items = []
    for meta in store.list_metas():
        item = {
            "id": meta["id"],
            "name": meta.get("name"),
            "created_at": meta.get("created_at"),
            "status": meta.get("status"),
            "source": "dashboard",
            "series": meta.get("series"),
            "model": (meta.get("params") or {}).get("model"),
            "requested_profiles": (meta.get("params") or {}).get("profiles") or [],
        }
        summary = store.ensure_summary(meta)
        if summary:
            item["summary"] = summary
        items.append(item)
    if include_reports:
        items.extend(store.list_reports())
    items.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return items


def _report_detail(run_id: str) -> dict:
    stem = run_id[len("report:"):]
    normalized = store.load_report(stem)
    if normalized is None:
        raise HTTPException(status_code=404, detail="report not found")
    summary = summarize_output(normalized) or {}
    return {
        "id": run_id,
        "name": stem,
        "created_at": None,
        "status": "completed",
        "source": "report",
        "summary": summary,
        "model": normalized.get("model"),
        "endpoint": normalized.get("endpoint"),
        "results": normalized,
    }


def _stored_run_detail(run_id: str):
    if run_id.startswith("report:"):
        return _report_detail(run_id)
    live = manager.get(run_id)
    meta = live.meta if live is not None else store.load_meta(run_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="run not found")
    detail = dict(meta)
    results = store.load_results(meta)
    if results is not None:
        detail["results"] = results
    return detail


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    detail = _stored_run_detail(run_id)
    params = detail.get("params") or {}
    for run in (detail.get("results") or {}).get("runs") or []:
        if isinstance(run, dict):
            run["routing_summary"] = summarize_routing(run, params)
    return detail


@app.get("/api/runs/{run_id}/export")
def export_run_html(run_id: str):
    """Offline HTML export: one self-contained file per run.

    Renders the stored results (summary, charts, routing, per-request
    details) plus the run's provenance and the curated caveats for the
    recorded route. Active runs are rejected (results are incomplete);
    failed or cancelled runs with saved results export and are labeled as
    partial. Works for dashboard runs and imported reports alike.
    """
    detail = _stored_run_detail(run_id)
    if detail.get("status") in ("queued", "running"):
        raise HTTPException(status_code=409, detail="run is still in progress")
    if not ((detail.get("results") or {}).get("runs") or []):
        raise HTTPException(status_code=400, detail="no results stored for this run")
    filename = report_html.export_filename(detail)
    return HTMLResponse(
        content=report_html.render_run_html(detail),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/runs/{run_id}/log")
def get_run_log(run_id: str, tail: int = Query(default=400, ge=1, le=5000)):
    if run_id.startswith("report:"):
        raise HTTPException(status_code=404, detail="reports have no run log")
    if store.load_meta(run_id) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return PlainTextResponse(store.read_log_tail(run_id, tail))


def _sse_event(kind: str, data) -> str:
    return f"event: {kind}\ndata: {json.dumps(data)}\n\n"


@app.get("/api/runs/{run_id}/events")
def run_events(run_id: str):
    live = manager.get(run_id)
    if live is None:
        meta = store.load_meta(run_id)
        if meta is None:
            raise HTTPException(status_code=404, detail="run not found")

        def finished():
            yield _sse_event("snapshot", {"meta": meta, "log_tail": []})
            yield _sse_event("done", {"status": meta.get("status")})

        return StreamingResponse(finished(), media_type="text/event-stream")

    def stream():
        subscriber, snapshot = live.subscribe()
        try:
            yield _sse_event("snapshot", snapshot)
            while True:
                try:
                    event = subscriber.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield _sse_event(event["kind"], event["data"])
                if event["kind"] == "done":
                    break
        finally:
            live.unsubscribe(subscriber)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    if run_id.startswith("report:"):
        raise HTTPException(status_code=400, detail="reports cannot be cancelled")
    live = manager.get(run_id)
    if live is None or not live.cancel():
        raise HTTPException(status_code=409, detail="run is not active")
    return {"status": "cancelling"}


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str):
    if run_id.startswith("report:"):
        # Deletes the committed file from the working tree; committing the
        # removal makes it permanent.
        if not store.delete_report(run_id[len("report:"):]):
            raise HTTPException(status_code=404, detail="report not found")
        return {"status": "deleted"}
    live = manager.get(run_id)
    if live is not None and live.status in runner.ACTIVE_STATUSES:
        raise HTTPException(status_code=409, detail="cancel the run before deleting it")
    if not store.delete(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    if live is not None:
        manager.runs.pop(run_id, None)
    return {"status": "deleted"}


# -- frontend (registered last; SPA fallback for client-side routes) ------------
# Always registered: serves dist files if they exist, so the frontend can be
# (re)built without restarting the backend.

FRONTEND_ROOT = FRONTEND_DIST.resolve()


@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str):
    candidate = (FRONTEND_DIST / full_path).resolve() if full_path else None
    if candidate is not None and candidate.is_file() and candidate.is_relative_to(FRONTEND_ROOT):
        headers = {"Cache-Control": "no-cache"} if candidate.name == "index.html" else None
        return FileResponse(candidate, headers=headers)
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return JSONResponse(
        status_code=503,
        content={
            "detail": "frontend is not built yet; run npm install && npm run build in dashboard/frontend"
        },
    )
