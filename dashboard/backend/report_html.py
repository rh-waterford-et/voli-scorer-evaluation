"""Offline HTML export of a stored run: one self-contained file per run.

Renders the same story the RunView page tells -- summary table, comparison
charts, routing breakdown, per-profile details with per-request rows --
plus the run's provenance (model, endpoint, workload, input metadata) and
the curated scorer caveats that apply to the recorded route, so a shared
file is self-interpreting without the dashboard. Charts are server-side
SVG and collapsibles are native <details>, so the file needs no assets
and works offline; one small script adds an expand/collapse-all toggle
for print-to-PDF.

Security posture: the export renders an explicit allowlist of fields.
Stored run data can carry secrets (API keys in params, raw session tokens
in per-request records) and none of that is copied into the file, its
attributes, or its HTML source. Session replay is summarized through
derived booleans only ("replayed token", never the token itself).
"""

import html
import re
import sys
from datetime import datetime
from typing import Optional

from paths import SCRIPTS_DIR
from routing_summary import summarize_routing

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from stream_metrics import ENDPOINTS  # noqa: E402

import caveats as caveats_module  # noqa: E402

# Mirrors METRIC_LABELS / METRIC_ORDER in the frontend's format.ts.
METRIC_LABELS = {
    "ttft_ms": "TTFT (first text)",
    "ttfo_ms": "TTFO (first visible text)",
    "ttfa_ms": "TTFA (first audio)",
    "tpot_estimate_ms": "TPOT estimate",
    "text_gap_ms": "Text chunk gap",
    "audio_gap_ms": "Audio chunk gap",
    "e2e_ms": "End-to-end",
}
METRIC_ORDER = [
    "ttft_ms",
    "ttfo_ms",
    "ttfa_ms",
    "tpot_estimate_ms",
    "text_gap_ms",
    "audio_gap_ms",
    "e2e_ms",
]

PARTIAL_STATUSES = {"failed", "cancelled", "interrupted", "skipped"}

# Scorer descriptions the benchmark writes when it could not resolve a
# profile's configuration. They are not known-good configurations, so the
# export must not present them as a passing caveat check.
UNAVAILABLE_SCORER_DESCRIPTIONS = {"unknown", "default (not verified)"}


# -- small ports of the frontend formatters (format.ts) ------------------


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def fmt_ms(value) -> str:
    number = _num(value)
    if number is None:
        return "—"
    return f"{number:.0f}" if abs(number) >= 100 else f"{number:.1f}"


def fmt_num(value, digits: int = 2) -> str:
    number = _num(value)
    if number is None:
        return "—"
    return f"{number:.{digits}f}"


def fmt_int(value) -> str:
    number = _num(value)
    return "—" if number is None else str(round(number))


def fmt_percent(part, total) -> str:
    part, total = _num(part) or 0, _num(total) or 0
    return f"{(part / total) * 100:.1f}%" if total else "—"


def fmt_duration(seconds) -> str:
    number = _num(seconds)
    if number is None:
        return "—"
    if number < 90:
        return f"{number:.1f} s"
    return f"{int(number // 60)}m {round(number % 60)}s"


def fmt_when(value) -> str:
    if not value:
        return "—"
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    return moment.astimezone().strftime("%b %d, %Y %H:%M:%S")


def load_label(run: dict) -> str:
    return f"{fmt_int(run.get('iterations'))}×{fmt_int(run.get('concurrency'))}"


def short_pod(pod) -> str:
    if not pod:
        return "unknown"
    name = str(pod).split("/")[-1]
    return f"{name[:16]}…{name[-14:]}" if len(name) > 34 else name


def metric_label(key: str, transcription: bool) -> str:
    if transcription and key == "ttft_ms":
        return "First transcript text"
    return METRIC_LABELS.get(key, key)


# -- route / workload resolution -------------------------------------------


def resolve_route(params: dict, results: dict) -> Optional[str]:
    """Resolve the benchmarked route for exact caveat matching.

    Dashboard params carry the route directly; imported reports only have
    results.endpoint, which stream_metrics writes as a full gateway URL.
    """
    endpoint = (params or {}).get("endpoint")
    if endpoint in ENDPOINTS:
        return endpoint
    raw = str((results or {}).get("endpoint") or "").rstrip("/")
    for route in ENDPOINTS:
        if raw == route:
            return route
    for route in ENDPOINTS:
        if raw.endswith(route):
            return route
    return None


def resolve_workload(params: dict, results: dict, route: Optional[str]) -> Optional[str]:
    workload = (results or {}).get("workload") or (params or {}).get("workload")
    return workload if route == "/v1/chat/completions" and workload in ("ocr", "audio") else None


def _endpoint_flags(route: Optional[str]) -> dict:
    return {
        "transcription": route in ("/v1/audio/transcriptions", "/v1/audio/translations"),
        "completions": route == "/v1/completions",
        "rerank": route == "/v1/rerank",
        "speech": route == "/v1/audio/speech",
        "speech_batch": route == "/v1/audio/speech/batch",
    }


# -- latency eligibility (port of stream_metrics.is_latency_eligible) -----


def is_latency_eligible(result: dict) -> bool:
    """Include successful responses only when required output is verifiable."""
    return (
        result.get("status") == "ok"
        and not result.get("missing_modalities")
        and ("image_content" not in result or result.get("image_content") == "b64-validated")
        and ("transcript_empty" not in result or result.get("transcript_empty") is False)
        and ("batch_failed" not in result or result.get("batch_failed") == 0)
    )


def _metric_stat(run: dict, key: str, stat: str) -> Optional[float]:
    summary = ((run.get("metrics") or {}).get(key)) or {}
    return _num(summary.get(stat))


def _samples(run: dict, key: str) -> int:
    summary = ((run.get("metrics") or {}).get(key)) or {}
    number = _num(summary.get("n"))
    return int(number) if number else 0


def _metric_keys(runs: list, flags: dict) -> list:
    keys = []
    for key in METRIC_ORDER:
        if flags["completions"] and key == "ttfo_ms":
            continue
        if any(_samples(run, key) > 0 for run in runs):
            keys.append(key)
    return keys


# -- server-side SVG charts ------------------------------------------------


def bar_chart_svg(rows, width: int = 920, height: int = 330) -> str:
    """Grouped p50/p99 bars (ms), one pair per row. Values print on the bars."""
    clean = [(label, _num(p50), _num(p99)) for label, p50, p99 in rows]
    values = [v for _, p50, p99 in clean for v in (p50, p99) if v is not None]
    if not values:
        return '<p class="muted">No samples.</p>'
    top = max(values) or 1.0
    left, right, top_pad, bottom = 76, 24, 30, 84
    plot_w = width - left - right
    plot_h = height - top_pad - bottom
    parts = [f'<svg viewBox="0 0 {width} {height}" class="chart" role="img">']
    for fraction in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = top_pad + plot_h * (1 - fraction)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" class="grid"/>')
        parts.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="axis" text-anchor="end">{fmt_ms(top * fraction)}</text>')
    group = plot_w / len(clean)
    bar_w = min(40.0, group * 0.30)
    for index, (label, p50, p99) in enumerate(clean):
        center = left + group * index + group / 2
        for base, value, color in (
            (center - bar_w - 2, p50, "#3d7dc8"),
            (center + 2, p99, "#c25b4e"),
        ):
            if value is None:
                parts.append(
                    f'<text x="{base + bar_w / 2:.1f}" y="{top_pad + plot_h - 6:.1f}" '
                    f'class="value" text-anchor="middle">—</text>'
                )
                continue
            bar_h = max(1.0, value / top * plot_h)
            y = top_pad + plot_h - bar_h
            parts.append(f'<rect x="{base:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" fill="{color}"/>')
            parts.append(
                f'<text x="{base + bar_w / 2:.1f}" y="{y - 4:.1f}" class="value" text-anchor="middle">{fmt_ms(value)}</text>'
            )
        label_y = height - bottom + 16
        parts.append(
            f'<text x="{center:.1f}" y="{label_y}" class="axis" text-anchor="end" '
            f'transform="rotate(-30 {center:.1f} {label_y})">{esc(label)}</text>'
        )
    parts.append(f'<rect x="{left}" y="6" width="10" height="10" fill="#3d7dc8"/><text x="{left + 14}" y="15" class="axis">p50</text>')
    parts.append(f'<rect x="{left + 50}" y="6" width="10" height="10" fill="#c25b4e"/><text x="{left + 64}" y="15" class="axis">p99</text>')
    parts.append("</svg>")
    return "".join(parts)


def histogram_svg(values, buckets: int = 24, width: int = 920, height: int = 280) -> str:
    """Latency histogram with the same bucketing as the live Histogram."""
    clean = [v for v in values if _num(v) is not None]
    if not clean:
        return '<p class="muted">No samples.</p>'
    numbers = [float(v) for v in clean]
    lo, hi = min(numbers), max(numbers)
    bucket_width = (hi - lo) / buckets or 1.0
    counts = [0] * buckets
    for value in numbers:
        counts[min(buckets - 1, int((value - lo) / bucket_width))] += 1
    top = max(counts) or 1
    left, right, top_pad, bottom = 60, 24, 26, 54
    plot_w = width - left - right
    plot_h = height - top_pad - bottom
    step = plot_w / buckets
    parts = [f'<svg viewBox="0 0 {width} {height}" class="chart" role="img">']
    for fraction in (0.0, 0.5, 1.0):
        y = top_pad + plot_h * (1 - fraction)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" class="grid"/>')
        parts.append(f'<text x="{left - 6}" y="{y + 4:.1f}" class="axis" text-anchor="end">{round(top * fraction)}</text>')
    label_every = max(1, buckets // 12)
    for index, count in enumerate(counts):
        x = left + index * step
        bar_h = max(1.0 if count else 0.0, count / top * plot_h)
        y = top_pad + plot_h - bar_h
        if count:
            parts.append(f'<rect x="{x + 1:.1f}" y="{y:.1f}" width="{step - 2:.1f}" height="{bar_h:.1f}" fill="#5a8a5c"/>')
            parts.append(f'<text x="{x + step / 2:.1f}" y="{y - 4:.1f}" class="value" text-anchor="middle">{count}</text>')
        if index % label_every == 0:
            parts.append(
                f'<text x="{x + step / 2:.1f}" y="{height - bottom + 16}" class="axis" text-anchor="middle">'
                f"{round(lo + index * bucket_width)}+</text>"
            )
    parts.append("</svg>")
    return "".join(parts)


# -- section renderers ------------------------------------------------------


def error_summary(request: dict) -> str:
    """Safe error label for the shared export.

    The benchmark stores raw exception messages and up to 1,000 bytes of
    the upstream error body in this field, either of which can carry
    credentials; that text stays in RunView for debugging and never
    enters the export. The label comes only from safe sources: the stored
    numeric http_status, or fixed labels matched against the benchmark's
    own constructor prefixes — arbitrary exception text is never copied.
    """
    status = _num(request.get("http_status"))
    if status is not None:
        return f"HTTP {round(status)}"
    error = str(request.get("error") or "")
    if error.startswith("connection error"):
        return "Connection error"
    if error.startswith("HTTP "):
        code = error[len("HTTP "):].split(":", 1)[0].strip()
        return f"HTTP {code}" if code.isdigit() else "Request failed"
    return "Request failed"


def _status_badge(request: dict) -> str:
    if request.get("status") == "ok" and request.get("image_content") not in (None, "b64-validated"):
        return '<span class="badge warn" title="Content not verified: url-only or non-PNG base64 response">unverified</span>'
    if request.get("status") == "ok" and request.get("transcript_empty"):
        return '<span class="badge warn" title="Valid response with an empty transcript — excluded from latency samples">empty</span>'
    if request.get("status") == "ok":
        return '<span class="badge ok">ok</span>'
    summary = error_summary(request) if request.get("error") else ""
    title = f' title="{esc(summary)}"' if summary else ""
    return f'<span class="badge bad"{title}>{esc("failed" if request.get("error") else request.get("status"))}</span>'


def _epp_score_view(record: dict) -> str:
    decisions = record.get("decisions") or []
    if not decisions:
        return f'<p class="muted">No EPP score records for this request (status: {esc(record.get("status"))}).</p>'
    blocks = []
    for index, decision in enumerate(decisions):
        endpoints = decision.get("endpoints") or []
        scorer_names = sorted({name for entry in endpoints for name in (entry.get("scores") or {})})
        header = "".join(f'<th class="num" title="{esc(name)}">{esc(name)}</th>' for name in scorer_names)
        rows = []
        for entry in endpoints:
            cells = []
            for name in scorer_names:
                score = (entry.get("scores") or {}).get(name) or {}
                cells.append(f'<td class="num">{fmt_num(score.get("raw"), 3)} / {fmt_num(score.get("weighted"), 3)}</td>')
            selected = entry.get("selected")
            picked = "—" if selected is None else ("yes" if selected else "no")
            rows.append(
                f'<tr><td class="mono">{esc(entry.get("pod") or entry.get("endpoint_id"))}</td>'
                f'{"".join(cells)}<td class="num">{fmt_num(entry.get("weighted_total"), 3)}</td><td>{picked}</td></tr>'
            )
        label = ""
        if len(decisions) > 1:
            label = f'<p class="muted">Decision {index + 1} ({esc(decision.get("epp_pod"))})</p>'
        blocks.append(
            f'{label}<table class="data"><thead><tr><th>Endpoint</th>{header}'
            f'<th class="num">Total</th><th>Picked</th></tr></thead><tbody>{"".join(rows)}</tbody></table>'
        )
    return "".join(blocks)


def _request_details_cell(request: dict) -> str:
    """Nested collapsible for the extras the live view expands a row for.

    Raw session tokens are deliberately absent: replay is described by the
    derived booleans only (token sent / received), never the token values.
    """
    parts = []
    if request.get("error"):
        parts.append(
            f'<div class="error-text">Error: {esc(error_summary(request))} '
            "(full error detail remains in the dashboard's run view)</div>"
        )
    if request.get("transcript_chars") is not None and not request.get("transcript_empty") and request.get("text"):
        parts.append(f'<div class="muted">Transcript: {esc(request["text"])}</div>')
    if request.get("tool_call_count") is not None:
        parts.append(f'<div>Tool calls: {fmt_int(request["tool_call_count"])} · Finish: {esc(request.get("finish_reason") or "—")}</div>')
        for call in request.get("tool_calls") or []:
            arguments = "JSON object" if call.get("arguments_valid") else "invalid arguments"
            known = "" if call.get("known_tool") else " · unknown tool"
            parts.append(f'<div>{esc(call.get("name") or "Unnamed tool")} · {arguments}{known}</div>')
    if request.get("missing_modalities"):
        parts.append(f'<div class="warn-text">Missing modalities: {esc(", ".join(request["missing_modalities"]))}</div>')
    if request.get("session_id"):
        token = "replayed token" if request.get("session_token_sent") else "no token"
        received = "received" if request.get("session_token_received") else "missing"
        parts.append(
            f'<div class="muted">{esc(request["session_id"])} · turn {fmt_int(request.get("session_turn"))} '
            f"· {token} · response header {received}</div>"
        )
    if request.get("epp_scores"):
        parts.append(_epp_score_view(request["epp_scores"]))
    if not parts:
        return ""
    return f'<details class="request"><summary>details</summary>{"".join(parts)}</details>'


def _requests_table(run: dict, flags: dict) -> str:
    requests = [r for r in (run.get("results") or []) if isinstance(r, dict)]
    if not requests:
        return '<p class="muted">No per-request details stored.</p>'

    def any_has(key):
        return any(r.get(key) is not None for r in requests)

    heads = ["#", "Status", "Pod"]
    columns = []
    if any_has("transcript_chars"):
        heads.append("Transcript")
        columns.append((lambda r: (
            f'{fmt_int(r.get("transcript_chars"))} chars'
            + (' <span class="badge warn" title="Empty transcript — excluded from latency samples">empty</span>'
               if r.get("transcript_empty") else f' <span class="muted">{esc(r.get("transcript_format"))}</span>')
            if r.get("transcript_chars") is not None else "—"
        ), "num"))
    if any_has("image_content"):
        heads.append("Image")
        columns.append((lambda r: _image_cell(r), "num"))
    if any_has("rerank_results"):
        heads.append("Results")
        columns.append((lambda r: fmt_int(r.get("rerank_results")), "num"))
    if any_has("embedding_dimensions"):
        heads.append("Dimensions")
        columns.append((lambda r: fmt_int(r.get("embedding_dimensions")), "num"))
    if any_has("ttft_ms"):
        heads.append("First text ms" if flags["transcription"] else "TTFT ms")
        columns.append((lambda r: fmt_ms(r.get("ttft_ms")), "num"))
    if any_has("ttfa_ms"):
        heads.append("TTFA ms")
        columns.append((lambda r: fmt_ms(r.get("ttfa_ms")), "num"))
    heads.append("E2E ms")
    columns.append((lambda r: fmt_ms(r.get("e2e_ms")), "num"))
    heads.append("EPP scores")
    columns.append((lambda r: f'<span class="chip">{esc((r.get("epp_scores") or {}).get("status"))}</span>' if r.get("epp_scores") else "—", ""))
    heads.append("Details")
    columns.append((lambda r: _request_details_cell(r), ""))

    rows = []
    for request in requests:
        cells = [f'<td>{fmt_int(request.get("iteration"))}</td>', f'<td>{_status_badge(request)}</td>',
                 f'<td class="mono">{esc(short_pod(request.get("pod")))}</td>']
        cells.extend(f'<td class="{align}">{render(request)}</td>' for render, align in columns)
        rows.append(f'<tr>{"".join(cells)}</tr>')
    header = "".join(f"<th>{esc(head)}</th>" for head in heads)
    return (
        f'<table class="data"><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table>'
        f'<p class="muted">Per-request details stay collapsed but travel with the file; '
        f"expand a row's details for errors, transcripts, session info, and EPP scores.</p>"
    )


def _image_cell(request: dict) -> str:
    if not request.get("image_content"):
        return "—"
    dimensions = _dimensions_text(request.get("image_dimensions"))
    size = f" · {fmt_int(request.get('image_bytes'))} B" if request.get("image_bytes") is not None else ""
    if dimensions:
        size += f", {dimensions}"
    unverified = ""
    if request.get("image_content") != "b64-validated":
        unverified = ' <span class="badge warn" title="Content not verified: url-only or non-PNG base64 response">unverified</span>'
    return (
        f'<span class="mono">{esc(request.get("image_format") or "?")}</span>'
        f"{size}{unverified}"
    )


def _metrics_table(run: dict, flags: dict) -> str:
    keys = [
        key for key in METRIC_ORDER
        if not (flags["completions"] and key == "ttfo_ms") and _samples(run, key) > 0
    ]
    if not keys:
        return '<p class="muted">No latency samples.</p>'
    rows = []
    for key in keys:
        summary = (run.get("metrics") or {}).get(key) or {}
        rows.append(
            f'<tr><td>{esc(metric_label(key, flags["transcription"]))}</td>'
            f'<td class="num">{fmt_int(summary.get("n"))}</td>'
            f'<td class="num">{fmt_ms(summary.get("mean"))}</td>'
            f'<td class="num">{fmt_ms(summary.get("p50"))}</td>'
            f'<td class="num">{fmt_ms(summary.get("p99"))}</td></tr>'
        )
    return (
        '<table class="data"><thead><tr><th>Metric</th><th class="num">N</th>'
        '<th class="num">Mean</th><th class="num">P50</th><th class="num">P99</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _routing_table(counts: dict, total: int, label: str) -> str:
    if not counts:
        return ""
    entries = sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
    rows = []
    for pod, count in entries:
        rows.append(
            f'<tr><td class="mono" title="{esc(pod)}">{esc(pod)}</td><td class="num">{count}</td>'
            f'<td class="num">{fmt_percent(count, total)}</td>'
            f'<td><div class="bar-track"><div class="bar" style="width: {(count / total) * 100:.1f}%"></div></div></td></tr>'
        )
    return (
        f'<table class="data"><thead><tr><th>{esc(label)}</th><th class="num">Count</th>'
        '<th class="num">Share</th><th style="width: 200px"></th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _session_summary(run: dict) -> str:
    replay = run.get("session_replay")
    if not replay:
        return ""
    lines = [
        '<h3>Session replay</h3>',
        f'<p class="muted">{fmt_int(replay.get("sessions"))} sessions (up to '
        f'{fmt_int(replay.get("concurrent_sessions"))} concurrent, length {fmt_int(replay.get("session_length"))}) · '
        f'header <code>{esc(replay.get("header"))}</code> · '
        f'{fmt_int(replay.get("replayed_requests"))}/{fmt_int(replay.get("followup_requests"))} follow-ups replayed a token · '
        f'routing on replay: {fmt_int(replay.get("same_pod"))} same pod, {fmt_int(replay.get("changed_pod"))} changed, '
        f'{fmt_int(replay.get("unresolved_pod"))} unresolved</p>',
    ]
    for group, metrics in (replay.get("latency") or {}).items():
        summary = (metrics or {}).get("e2e_ms") or {}
        lines.append(
            f'<p class="muted">{esc(group)} E2E: mean {fmt_ms(summary.get("mean"))} ms · '
            f'p50 {fmt_ms(summary.get("p50"))} ms · p99 {fmt_ms(summary.get("p99"))} ms '
            f'(N={fmt_int(summary.get("n"))})</p>'
        )
    return "".join(lines)


def _profile_section(run: dict, flags: dict, params: dict) -> str:
    valid = run.get("validated_responses", run.get("valid_responses"))
    summary = (
        f"{esc(run.get('profile') or '?')} · {load_label(run)} · "
        f"valid {fmt_int(valid)}/{fmt_int(run.get('iterations'))}"
    )
    routing = summarize_routing(run, params)
    parts = [
        "<h3>Latency metrics</h3>", _metrics_table(run, flags),
        "<h3>Serving-pod attribution</h3>", f'<p class="muted">{esc(routing["serving_note"])}</p>',
        _routing_table(routing["serving"], routing["total"], "Pod"),
        "<h3>EPP selections</h3>", f'<p class="muted">{esc(routing["selection_note"])}</p>',
        _routing_table(routing["selections"], routing["total"], "Pod or endpoint ID"),
    ]
    record = run.get("epp_scores")
    if record:
        coverage = ", ".join(f"{fmt_int(value)} {esc(key)}" for key, value in (record.get("coverage") or {}).items())
        warnings = record.get("warnings") or []
        warning_text = f' <span class="warn-text">· warnings: {esc("; ".join(warnings))}</span>' if warnings else ""
        parts.append(
            "<h3>EPP score collection</h3>"
            f'<p class="muted">Coverage: {coverage or "none"}{warning_text}</p>'
        )
    parts.append(_session_summary(run))
    parts.append("<h3>Requests</h3>")
    parts.append(_requests_table(run, flags))
    return f'<details class="profile"><summary>{summary}</summary>{"".join(parts)}</details>'


def _summary_panel(runs: list, flags: dict) -> str:
    has_audio = any(_samples(run, "ttfa_ms") > 0 for run in runs)
    has_text = any(_samples(run, "ttft_ms") > 0 for run in runs)
    show_unverified = any(run.get("unverified_responses") is not None for run in runs)
    show_empty = any(run.get("empty_transcripts") is not None for run in runs)
    show_partial = any(run.get("partial_batches") is not None for run in runs)

    heads = ["Profile", "Scorer", "Load", "Valid", "Failed"]
    renders = [
        lambda run: f'<strong class="mono">{esc(run.get("profile"))}</strong>',
        lambda run: f'<span class="muted">{esc(run.get("scorer"))}</span>',
        lambda run: load_label(run),
        lambda run: (
            f'<span style="color:#2c6e30">{fmt_int(run.get("validated_responses", run.get("valid_responses")))}</span>'
            f'<span class="muted">/{fmt_int(run.get("iterations"))}</span>'
        ),
        lambda run: (
            f'<span style="color:#a03d31">{fmt_int(run.get("failed_responses"))}</span>'
            if run.get("failed_responses") else fmt_int(run.get("failed_responses"))
        ),
    ]
    if show_unverified:
        heads.append("Unverified")
        renders.append(lambda run: fmt_int(run.get("unverified_responses") or 0))
    if show_empty:
        heads.append("Empty")
        renders.append(lambda run: fmt_int(run.get("empty_transcripts") or 0))
    if show_partial:
        heads.append("Partial")
        renders.append(
            lambda run: fmt_int(run.get("partial_batches") or 0),
        )
    if has_audio:
        heads += ["TTFA p50", "TTFA p99"]
        renders += [
            lambda run: fmt_ms(_metric_stat(run, "ttfa_ms", "p50")),
            lambda run: fmt_ms(_metric_stat(run, "ttfa_ms", "p99")),
        ]
    if has_text:
        first = "First text p50" if flags["transcription"] else "TTFT p50"
        heads += [first, first.replace("p50", "p99")]
        renders += [
            lambda run: fmt_ms(_metric_stat(run, "ttft_ms", "p50")),
            lambda run: fmt_ms(_metric_stat(run, "ttft_ms", "p99")),
        ]
        if not flags["transcription"]:
            heads.append("TPOT~ mean")
            renders.append(lambda run: fmt_ms(_metric_stat(run, "tpot_estimate_ms", "mean")))
    heads += ["E2E mean", "E2E p50", "E2E p99"]
    renders += [
        lambda run: fmt_ms(_metric_stat(run, "e2e_ms", "mean")),
        lambda run: fmt_ms(_metric_stat(run, "e2e_ms", "p50")),
        lambda run: fmt_ms(_metric_stat(run, "e2e_ms", "p99")),
    ]

    rows = []
    for run in runs:
        cells = "".join(f'<td class="num">{render(run)}</td>' if index >= 3 else f"<td>{render(run)}</td>"
                        for index, render in enumerate(renders))
        rows.append(f"<tr>{cells}</tr>")
    header = "".join(f"<th>{esc(head)}</th>" if i < 3 else f'<th class="num">{esc(head)}</th>' for i, head in enumerate(heads))
    return (
        '<div class="panel"><h2>Results by profile and load</h2>'
        f'<table class="data"><thead><tr>{header}</tr></thead><tbody>{"".join(rows)}</tbody></table>'
        "<p class='muted'>Latency values are the stored summaries (mean/p50/p99 over eligible requests); "
        "runs without samples for a metric show —.</p></div>"
    )


def _comparison_panel(runs: list, flags: dict) -> str:
    keys = _metric_keys(runs, flags)
    if not keys:
        return ""
    ordered = [key for key in keys if key == "e2e_ms"] + [key for key in keys if key != "e2e_ms"]
    blocks = []
    for position, key in enumerate(ordered):
        chart = bar_chart_svg(
            [(f"{run.get('profile')} {load_label(run)}", _metric_stat(run, key, "p50"), _metric_stat(run, key, "p99")) for run in runs]
        )
        body = (
            f"<h2>Comparison — {esc(metric_label(key, flags['transcription']))}</h2>"
            "<p class='muted'>Bars show the stored p50/p99 summaries per profile and load. "
            "Runs without samples for this metric show no bars.</p>"
            f"{chart}"
        )
        if position == 0:
            blocks.append(f'<div class="panel">{body}</div>')
        else:
            blocks.append(f"<details class='panel'><summary>Comparison — {esc(metric_label(key, flags['transcription']))}</summary>{body}</details>")
    return "".join(blocks)


def _histogram_panel(runs: list) -> str:
    blocks = []
    for run in runs:
        requests = [r for r in (run.get("results") or []) if isinstance(r, dict)]
        eligible = [r for r in requests if is_latency_eligible(r)]
        values = [v for v in (_num(r.get("e2e_ms")) for r in eligible) if v is not None]
        blocks.append(
            f"<details><summary>{esc(run.get('profile') or '?')} {load_label(run)}</summary>"
            f"{histogram_svg(values)}"
            f'<p class="muted">End-to-end latency of eligible requests only — {len(values)} of '
            f"{len(requests)} recorded (failed requests, unverified images, and empty transcripts are excluded).</p></details>"
        )
    return (
        '<div class="panel"><h2>Latency distribution</h2>'
        '<p class="muted">End-to-end histogram per profile and load, using the same eligibility rules as the benchmark.</p>'
        f'{"".join(blocks)}</div>'
    )


def _dimensions_text(value, suffix: str = "") -> Optional[str]:
    """Format WxH dimensions as numbers; anything else degrades to dashes.

    Imported reports supply these fields as raw JSON, so they are never
    interpolated into the document as-is.
    """
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return f"{fmt_int(value[0])}x{fmt_int(value[1])}{suffix}"
    return None


def _input_info(results: dict) -> str:
    parts = []

    def file_note(key, label):
        info = results.get(key)
        if not info:
            return
        details = []
        dimensions = _dimensions_text(info.get("dimensions"), " px")
        if dimensions:
            details.append(dimensions)
        duration = _num(info.get("duration_seconds"))
        if duration is not None:
            details.append(f"{duration:.1f} s")
        digest = str(info.get("sha256") or "")
        note = f"input {label} <code>{esc(info.get('name') or '—')}</code> ({fmt_int(info.get('bytes'))} B"
        if details:
            note += ", " + ", ".join(details)
        note += f", sha256 <code>{esc(digest[:12] or '—')}</code>)"
        parts.append(note)

    file_note("edit_image", "image")
    file_note("ocr_image", "image")
    file_note("transcribe_audio", "audio")
    file_note("chat_audio", "audio")
    return (" · " + " · ".join(parts)) if parts else ""


def _header_panel(detail: dict, params: dict, results: dict, route: Optional[str], workload: Optional[str], flags: dict) -> str:
    status = detail.get("status")
    partial = status in PARTIAL_STATUSES
    badge = "ok" if status == "completed" else ("bad" if status == "failed" else "warn")
    lines = []
    if detail.get("source") == "report":
        lines.append(f'Repository report <code>reports/{esc(detail.get("name"))}.json</code>')
    else:
        lines.append(f"Started {esc(fmt_when(detail.get('created_at')))}")
        if detail.get("finished_at"):
            lines[-1] += f" · finished {esc(fmt_when(detail.get('finished_at')))}"
    if detail.get("series"):
        lines.append(f'series <code>{esc(detail["series"])}</code>')
    lines.append(f'model <code>{esc(results.get("model") or "—")}</code>')
    endpoint = route or results.get("endpoint") or params.get("endpoint")
    lines.append(f'endpoint <code>{esc(endpoint or "—")}</code>')
    lines.append(f'modalities <code>{esc(",".join(results.get("modalities") or []) or "—")}</code>')
    if workload == "ocr":
        lines.append("workload <code>OCR</code>")
    if workload == "audio":
        lines.append("workload <code>Audio-in chat</code>")
        names = [tool["function"]["name"] for tool in results.get("chat_tools") or []]
        lines.append(f'tools <code>{esc(", ".join(names) or "—")}</code>')
    if (flags["completions"] or workload in ("ocr", "audio")) and results.get("max_tokens") is not None:
        lines.append(f'max tokens <code>{fmt_int(results.get("max_tokens"))}</code>')
    if flags["rerank"] and results.get("rerank_documents") is not None:
        lines.append(f'documents <code>{len(results["rerank_documents"])}</code>')
    if flags["transcription"]:
        stream = results.get("transcription_stream", params.get("transcription_stream"))
        noun = "translation" if route == "/v1/audio/translations" else "transcription"
        lines.append(f'{noun} <code>{"streaming" if stream else ("batch" if stream is not None else "unknown")}</code>')
    if flags["speech"]:
        # Missing field means streaming: every pre-mode-field speech run was.
        stream = results.get("speech_stream", params.get("speech_stream"))
        lines.append(f'speech <code>{"streaming" if stream is not False else "non-streaming"}</code>')
    if flags["speech_batch"] and isinstance(results.get("prompts"), list):
        lines.append(f'batch items <code>{len(results["prompts"])}</code>')
    if flags["speech"] or flags["speech_batch"]:
        # Voice and format are pinned and recorded for both single and
        # batch speech; the item count above is batch-only.
        if results.get("voice") is not None:
            lines.append(f'voice <code>{esc(str(results["voice"]))}</code>')
        if results.get("response_format") is not None:
            lines.append(f'format <code>{esc(str(results["response_format"]))}</code>')
    profiles = {run.get("profile") for run in results.get("runs", [])}
    if results.get("profile_header"):
        lines.append(f'profile selection header <code>{esc(results["profile_header"])}</code> (named profiles)')
    if "default" in profiles:
        lines.append("cluster default (no selection header sent)")
    if params.get("url"):
        lines.append(f'gateway <code>{esc(params["url"])}</code>')
    if params.get("namespace"):
        lines.append(f'namespace <code>{esc(params["namespace"])}</code>')
    if results.get("language"):
        lines.append(f'language <code>{esc(results["language"])}</code>')
    body = " · ".join(lines) + _input_info(results)
    partial_note = (
        f'<p class="warn-text"><strong>Partial results</strong> — this run ended as '
        f"{esc(status)}; some profiles or load levels may be missing.</p>"
        if partial else ""
    )
    return (
        f'<div class="panel"><h1>{esc(detail.get("name") or detail.get("id"))} '
        f'<span class="badge {badge}">{esc(status)}</span></h1>'
        f"<p class='muted'>{body}</p>{partial_note}</div>"
    )


def _caveats_panel(runs: list, route: Optional[str], workload: Optional[str]) -> str:
    document = caveats_module.load_caveats()
    verified = document.get("verified_as_of") or "unknown"
    if route is None:
        return (
            '<div class="panel"><h2>Scorer caveats</h2>'
            "<p class='warn-text'>The benchmarked route could not be resolved from this run's data, "
            "so curated caveats could not be evaluated.</p></div>"
        )
    notes = []
    seen = set()
    for run in runs:
        profile = str(run.get("profile") or "?")
        if profile in seen:
            continue
        seen.add(profile)
        description = str(run.get("scorer") or "").strip()
        # "unknown" and "default (not verified)" mean the benchmark could
        # not resolve the configuration; a blank description means the same.
        # "no scorers" is a known configuration and evaluates normally.
        if not description or description.lower() in UNAVAILABLE_SCORER_DESCRIPTIONS:
            notes.append((profile, None))
            continue
        types = caveats_module.scorer_types_from_description(description)
        notes.append((profile, caveats_module.evaluate_types(types, route, document, None, workload)))
    items = []
    for profile, check in notes:
        if check is None:
            items.append(
                f'<li><span class="mono">{esc(profile)}</span> — Scorer configuration unavailable.</li>'
            )
        elif check.get("severity") != "ok":
            reasons = esc(" ".join(check.get("reasons") or []))
            details = esc(" ".join(check.get("details") or []))
            items.append(f'<li><span class="mono">{esc(profile)}</span> — {reasons}<br><span class="muted">{details}</span></li>')
        else:
            items.append(f'<li><span class="mono">{esc(profile)}</span> — no caveats apply for the recorded route and workload.</li>')
    return (
        '<div class="panel"><h2>Scorer caveats</h2>'
        f'<p class="muted">Curated caveats verified as of {esc(verified)}, matched against the recorded '
        "endpoint and workload. This file is a fixed snapshot; re-exporting the run later picks up "
        "updated caveats.</p>"
        f'<ul style="margin:6px 0 0;padding-left:20px">{"".join(items)}</ul>'
        "<p class='muted' style='margin-top:8px'>Measurements are still valid as client-observed behavior, "
        "but routing decisions for warned profiles may not reflect the scorers' intended signals. "
        "No warning does not prove that a scorer has a useful signal.</p></div>"
    )


def _footer() -> str:
    return (
        '<div class="panel muted"><h2>About this file</h2>'
        f"<p>Generated {esc(datetime.now().astimezone().strftime('%b %d, %Y %H:%M:%S'))} by the VOLI "
        "scorer-evaluation dashboard. Self-contained snapshot of one stored run — measurements are "
        "client-observed behavior at the gateway. Collapsed sections travel with the file and can "
        "contain transcript text, error details, and internal routing information; use the "
        "expand/collapse toggle above before printing to PDF.</p></div>"
    )


_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  color: #1b1f23; background: #f5f7f9; margin: 0; line-height: 1.45; }
.wrap { max-width: 1000px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 22px; margin: 0 0 8px; } h2 { font-size: 17px; margin: 0 0 8px; } h3 { font-size: 14px; margin: 14px 0 6px; }
.panel { background: #fff; border: 1px solid #d9dee3; border-radius: 8px; padding: 16px 20px; margin: 14px 0; }
details { border: 1px solid #e5e9ee; border-radius: 6px; padding: 6px 12px; margin: 8px 0; background: #fafbfc; }
summary { cursor: pointer; font-weight: 600; }
table.data { border-collapse: collapse; width: 100%; font-size: 13px; }
table.data th, table.data td { padding: 5px 8px; border-bottom: 1px solid #e5e9ee; text-align: left; vertical-align: top; }
table.data th { color: #5c6670; font-weight: 600; }
td.num, th.num { text-align: right; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.muted { color: #5c6670; } .warn-text { color: #8a6116; } .error-text { color: #a03d31; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px; font-size: 11px; }
.badge.ok { background: #e1efe2; color: #2c6e30; } .badge.bad { background: #f7e1de; color: #a03d31; }
.badge.warn { background: #f7ecd9; color: #8a6116; }
.chip { border: 1px solid #c3cbd3; border-radius: 10px; padding: 0 8px; font-size: 11px; }
.bar-track { background: #e5e9ee; border-radius: 3px; height: 10px; }
.bar { background: #3d7dc8; height: 10px; border-radius: 3px; }
svg.chart { width: 100%; height: auto; }
.axis { font-size: 11px; fill: #5c6670; } .grid { stroke: #e5e9ee; stroke-width: 1; }
.value { font-size: 9px; fill: #5c6670; }
code { background: #f0f2f5; border-radius: 3px; padding: 0 4px; font-size: 12px; }
.toggle { margin: 0 0 4px; padding: 6px 14px; border: 1px solid #c3cbd3; border-radius: 4px;
  background: #fff; cursor: pointer; font: inherit; }
@media print { body { background: #fff; } .panel { border: none; padding: 0; } .toggle { display: none; }
  h2, h3 { break-after: avoid; } svg.chart { break-inside: avoid; } }
"""

_SCRIPT = """
<script>
function toggleAll(button) {
  var sections = document.querySelectorAll('details');
  var anyClosed = Array.prototype.some.call(sections, function (d) { return !d.open; });
  Array.prototype.forEach.call(sections, function (d) { d.open = anyClosed; });
  button.textContent = anyClosed ? 'Collapse all' : 'Expand all';
}
</script>
"""


def export_filename(detail: dict) -> str:
    """Attachment filename from the display name or stored run ID."""

    def safe(value: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
        return cleaned[:80].lower()

    name = safe(str(detail.get("name") or ""))
    if detail.get("source") == "report":
        return f"report-{name or 'report'}.html"
    stem = name or safe(str(detail.get("id") or "")) or "run"
    return f"{stem}.html"


def render_run_html(detail: dict) -> str:
    """Render one stored run as a self-contained HTML document."""
    params = detail.get("params") or {}
    results = detail.get("results") or {}
    runs = [run for run in (results.get("runs") or []) if isinstance(run, dict)]
    route = resolve_route(params, results)
    workload = resolve_workload(params, results, route)
    flags = _endpoint_flags(route)
    title = f"{detail.get('name') or detail.get('id') or 'run'} — scorer evaluation export"
    body = [
        _header_panel(detail, params, results, route, workload, flags),
        _caveats_panel(runs, route, workload),
        _summary_panel(runs, flags),
        _comparison_panel(runs, flags),
        _histogram_panel(runs),
        '<div class="panel"><h2>Profile details</h2>'
        "<p class='muted'>Expand a profile for full metrics, routing, EPP score collection, "
        "and per-request details.</p>"
        f'{"".join(_profile_section(run, flags, params) for run in runs)}</div>',
        _footer(),
    ]
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{esc(title)}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n<div class=\"wrap\">\n"
        f'<button class="toggle" onclick="toggleAll(this)">Expand all</button>\n'
        + "\n".join(body)
        + f"\n</div>\n{_SCRIPT}</body>\n</html>\n"
    )
