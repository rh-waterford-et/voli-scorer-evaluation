#!/usr/bin/env python3
"""Measure client-observed inference latency through a gateway or local server.

SSE messages may contain several tokens, so text and audio chunk gaps are
proxies, not token-level ITL. Text TPOT is an estimate from the first and last
text messages and a token count. Gateway access logs can identify the pod that
actually served each request without changing the cluster.
"""

import argparse
import base64
import binascii
from collections import Counter
import hashlib
import io
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
from pathlib import Path
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import wave
import zlib

from epp_scores import EppScoreCollector, print_request_scores, print_score_summary
from request_headers import DEFAULT_PROFILE_HEADER, validate_headers


# The profile -> scorer map lives in JSON files next to this script:
#   profile_scorers.json        tracked default; safe to hand-edit upstream
#   profile_scorers_local.json  gitignored; written by the dashboard to mirror
#                               the live EPP ConfigMap (takes precedence)
# This keeps --list-profiles, suite validation, and result scorer labels in
# step with the live configuration without churning the repository.
def load_profile_scorers():
    for filename in ("profile_scorers_local.json", "profile_scorers.json"):
        path = Path(__file__).resolve().parent / filename
        if not path.is_file():
            continue
        try:
            document = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(document, dict):
            profiles = document.get("profiles", document)
            if isinstance(profiles, dict) and profiles:
                return {str(name): str(scorer) for name, scorer in profiles.items()}
    raise SystemExit(
        "cannot load the profile map: scripts/profile_scorers.json is missing or invalid"
    )


PROFILE_SCORERS = load_profile_scorers()


ENDPOINTS = ("/v1/chat/completions", "/v1/completions", "/v1/audio/speech", "/v1/audio/speech/batch", "/v1/embeddings", "/v1/images/generations", "/v1/images/edits", "/v1/audio/transcriptions", "/v1/audio/translations", "/v1/rerank")

# The speech-to-text endpoints: same multipart request shape (except that
# translations take no language field), same response handling, same
# metrics. One machinery, two routes — EPP's OpenAI parser also serves both
# paths through one multipart parser.
TRANSCRIPTION_ENDPOINTS = ("/v1/audio/transcriptions", "/v1/audio/translations")


def stt_noun(endpoint):
    """Display noun for a speech-to-text endpoint (labels and reports)."""
    return "Translation" if endpoint == "/v1/audio/translations" else "Transcription"

# Output token cap pinned on every /v1/completions request when --max-tokens
# is omitted. Explicit and recorded, never a silent server default: the cap
# dominates request cost and the router can read it for output-load accounting.
COMPLETIONS_MAX_TOKENS = 64

# Default request prompt per endpoint, applied when --prompt is omitted.
# This map is the single source of truth: the dashboard serves it to the
# run form (GET /api/defaults) so the prefilled value always matches what
# the CLI would send. The speech-to-text endpoints are deliberately absent
# — their prompt is an optional recognition/translation hint and is never
# defaulted.
PROMPT_DEFAULTS = {
    "/v1/chat/completions": "Say hello and introduce yourself in one sentence.",
    "/v1/completions": "Say hello and introduce yourself in one sentence.",
    "/v1/audio/speech": "Say hello and introduce yourself in one sentence.",
    "/v1/audio/speech/batch": "Say hello and introduce yourself in one sentence.",
    "/v1/embeddings": "Say hello and introduce yourself in one sentence.",
    "/v1/images/generations": "A small red sailboat on calm water at dusk.",
    "/v1/images/edits": "Make the lighting slightly warmer.",
    # The rerank prompt is the query.
    "/v1/rerank": "What is the capital of France?",
}

# OCR chat workload: output token cap pinned on every request when
# --max-tokens is omitted. A named constant separate from the completions
# default so the two can evolve independently; like that cap it is explicit
# and recorded, never a silent server default.
OCR_MAX_TOKENS = 64

# Default extraction prompt for the OCR chat workload, applied when
# --prompt is omitted and served to the dashboard (GET /api/defaults), so
# the prefilled form value always matches what the CLI would send.
OCR_PROMPT_DEFAULT = "Extract all text from this image."
AUDIO_CHAT_PROMPT_DEFAULT = "Follow the request in the audio. Use a tool when appropriate."
AUDIO_CHAT_MAX_TOKENS = 256
AUDIO_CHAT_TOOLS = [
    {"type": "function", "function": {
        "name": "get_weather",
        "description": "Look up the weather in a location.",
        "parameters": {"type": "object", "properties": {"location": {"type": "string"}},
                       "required": ["location"]},
    }},
    {"type": "function", "function": {
        "name": "book_table",
        "description": "Request a table at a restaurant.",
        "parameters": {"type": "object", "properties": {
            "restaurant": {"type": "string"}, "time": {"type": "string"},
        }, "required": ["restaurant", "time"]},
    }},
]

# Default rerank documents, applied when --documents-file is omitted and
# served to the dashboard (GET /api/defaults). Three short texts keep smoke
# tests cheap; use --documents-file with a larger fixed corpus for live
# scorer comparisons so requests overlap long enough to observe load
# differences.
RERANK_DOCUMENTS_DEFAULT = (
    "The capital of Brazil is Brasilia.",
    "The capital of France is Paris.",
    "Horses and cows are both animals.",
)

# Image endpoints share the response shape (b64_json/url data) and the
# tiered content-verification policy.
IMAGE_ENDPOINTS = ("/v1/images/generations", "/v1/images/edits")

# Content-Type for the file part of an image-edit multipart request.
IMAGE_CONTENT_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}

# Content-Type for the file part of a transcription multipart request.
# Unrecognized formats are sent as application/octet-stream; the server
# decides whether it can decode them.
AUDIO_CONTENT_TYPES = {
    "wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac",
    "ogg": "audio/ogg", "webm": "audio/webm",
}


def endpoint_url(url, endpoint="/v1/chat/completions"):
    """Join a gateway base URL (or an existing API URL) to the chosen endpoint."""
    url = url.rstrip("/")
    for known_endpoint in ENDPOINTS:
        if url.endswith(known_endpoint):
            if known_endpoint == endpoint:
                return url
            url = url[:-len(known_endpoint)]
            break
    if url.endswith("/v1"):
        return url + endpoint[len("/v1"):]
    return url + endpoint


def iter_sse_events(response):
    """Yield complete SSE data messages and their client arrival times."""
    data_lines = []
    for raw_line in response:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                yield "\n".join(data_lines), time.perf_counter()
                data_lines = []
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        yield "\n".join(data_lines), time.perf_counter()


def iter_transcription_events(response):
    """Yield complete SSE events, including their optional event name."""
    data_lines = []
    event_name = None
    for raw_line in response:
        line = raw_line.decode("utf-8", errors="strict").rstrip("\r\n")
        if not line:
            if data_lines:
                yield event_name, "\n".join(data_lines), time.perf_counter()
            data_lines, event_name = [], None
        elif line.startswith(":"):
            continue
        else:
            field, sep, value = line.partition(":")
            if sep and value.startswith(" "):
                value = value[1:]
            if field == "data":
                data_lines.append(value)
            elif field == "event":
                event_name = value
    # An incomplete last event is not dispatched; a missing terminal event
    # causes the request to fail rather than counting truncated output.


def extract_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(extract_text(part) for part in value)
    if isinstance(value, dict) and value.get("type") == "text":
        return extract_text(value.get("text"))
    return ""


def sniff_image_format(data):
    """Best-effort format name from signature bytes, or None if unrecognized."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def png_dimensions(data):
    """[width, height] from a PNG IHDR chunk, or None if it cannot be parsed.

    This reads the declared header only; it does not prove the image data is
    complete or decodable.
    """
    if (len(data) < 33 or data[8:12] != b"\x00\x00\x00\x0d"
            or data[12:16] != b"IHDR"):
        return None
    if zlib.crc32(data[12:29]) != int.from_bytes(data[29:33], "big"):
        return None
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    if width <= 0 or height <= 0:
        return None
    return [width, height]


def inspect_edit_image(data, name):
    """Check and describe an edit image without decoding its contents.

    The check is a format sniff plus, for PNG, the IHDR header parse — it does
    not prove the image is complete or decodable. The returned dict carries
    the raw bytes under "data" for request construction; serialization to
    result files must drop that key (public_edit_image does).
    """
    image_format = sniff_image_format(data)
    if image_format is None:
        raise ValueError("image is not a recognized image (PNG, JPEG, WebP, GIF)")
    dimensions = png_dimensions(data) if image_format == "png" else None
    if image_format == "png" and dimensions is None:
        raise ValueError("image has an invalid PNG header")
    return {
        "name": name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "format": image_format,
        "dimensions": dimensions,
        "data": data,
    }


def load_edit_image(path):
    """Read and check an edit image before sending benchmark requests."""
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise SystemExit(f"cannot read --image: {error}")
    try:
        return inspect_edit_image(data, Path(path).name)
    except ValueError as error:
        raise SystemExit(f"invalid --image: {error}") from error


def public_edit_image(edit_image):
    """Serializable subset of the edit-image description (no raw bytes)."""
    if not edit_image:
        return None
    return {key: value for key, value in edit_image.items() if key != "data"}


def sniff_audio_format(data):
    """Best-effort audio format name, or None if unrecognized.

    Recognition is informational only: unrecognized files are still sent
    (the server decides whether it can decode them).
    """
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:4] == b"OggS":
        return "ogg"
    if data[:3] == b"ID3":
        return "mp3"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "mp3"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    return None


def wav_frame_count(data):
    """Frame count of a PCM WAV, or None for unsupported/invalid input.

    Used where the count itself matters: wav_duration rounds to
    milliseconds, so a valid one-frame WAV would read as zero-length.
    """
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            return audio.getnframes()
    except (wave.Error, EOFError):
        return None


def wav_duration(data):
    """Duration of a complete PCM WAV, or None for unsupported/invalid input."""
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            frames = audio.getnframes()
            expected_bytes = frames * audio.getnchannels() * audio.getsampwidth()
            if len(audio.readframes(frames)) != expected_bytes:
                return None
            return round(frames / audio.getframerate(), 3)
    except (wave.Error, EOFError):
        return None


def inspect_transcribe_audio(data, name):
    """Describe a transcription input audio without decoding it.

    Best-effort and lenient: the hash and byte size are always recorded;
    the format label and WAV duration are informational (header checks
    only) and may be None. Unrecognized formats are NOT rejected — the
    server decides whether it can decode the file.
    """
    audio_format = sniff_audio_format(data)
    return {
        "name": name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "format": audio_format,
        "duration_seconds": wav_duration(data) if audio_format == "wav" else None,
    }


def load_transcribe_audio(path):
    """Read the /v1/audio/transcriptions input audio and describe it."""
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise SystemExit(f"cannot read --audio: {error}")
    audio = inspect_transcribe_audio(data, Path(path).name)
    audio["data"] = data
    return audio


def inspect_chat_audio(data, name):
    audio = inspect_transcribe_audio(data, name)
    if not audio["duration_seconds"]:
        raise ValueError("audio-in chat requires a complete, nonempty PCM WAV file")
    return audio


def load_chat_tools(path):
    if path is None:
        return AUDIO_CHAT_TOOLS
    tools = json.loads(path.read_text())
    if not isinstance(tools, list) or not tools:
        raise ValueError("tools must be a nonempty JSON array of function definitions")
    names = set()
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(function, dict) or tool.get("type") != "function" or not isinstance(name, str) or not name.strip():
            raise ValueError("each tool must declare a function with a name")
        if name in names:
            raise ValueError(f"duplicate tool name: {name}")
        names.add(name)
    return tools


def append_tool_deltas(calls, deltas):
    """Assemble OpenAI streaming calls by index within a choice."""
    for delta in deltas:
        index = delta["index"]
        if type(index) is not int or index < 0:
            raise ValueError("invalid tool-call index")
        call = calls.setdefault(index, {"name": "", "arguments": ""})
        for key in call:
            fragment = (delta.get("function") or {}).get(key)
            if fragment is not None:
                call[key] += fragment


def tool_call_outcomes(choices, tools):
    names = {tool["function"]["name"] for tool in tools}
    outcomes = []
    for calls in choices.values():
        for call in calls.values():
            try:
                # Function arguments must be a JSON object. Reject Python's
                # nonstandard NaN/Infinity literals, including nested ones.
                arguments = json.loads(call["arguments"])
                json.dumps(arguments, allow_nan=False)
                parsed = isinstance(arguments, dict)
            except (ValueError, RecursionError):
                parsed = False
            outcomes.append({"name": call["name"], "arguments_valid": parsed,
                             "known_tool": call["name"] in names})
    return outcomes


def percentile(values, quantile):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def print_section(title):
    print(f"\n{title}")
    print("-" * len(title))


def print_latency_table(rows):
    print(f"  {'Metric':<34} {'N':>5} {'Mean':>10} {'P50':>10} {'P99':>10}  Unit")
    print("  " + "-" * 79)
    for name, values, unit in rows:
        if values:
            mean = f"{sum(values) / len(values):.2f}"
            p50 = f"{percentile(values, 0.50):.2f}"
            p99 = f"{percentile(values, 0.99):.2f}"
        else:
            mean = p50 = p99 = "n/a"
        print(f"  {name:<34} {len(values):>5} {mean:>10} {p50:>10} {p99:>10}  {unit}")


def payload_for(args, prompt, modalities):
    if args.endpoint == "/v1/completions":
        # The token cap is explicit on every request: it dominates request
        # cost, the router can read it for output-load accounting, and a
        # silent server default would be an unrecorded workload variable.
        payload = {
            "model": args.model,
            "prompt": prompt,
            "max_tokens": args.max_tokens,
            "stream": True,
        }
        if not args.no_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload
    if args.endpoint == "/v1/rerank":
        # Minimal contract: {model, query, documents}. return_documents is
        # deliberately omitted — older servers lack the field and echo the
        # documents; replies with or without the document field are accepted.
        # top_n is omitted too: the server ranks every document, and its
        # default (len(documents)) only truncates the response, not the work.
        return {
            "model": args.model,
            "query": prompt,
            "documents": args.rerank_documents,
        }
    if args.endpoint == "/v1/embeddings":
        return {"model": args.model, "input": prompt, "encoding_format": "float"}
    if args.endpoint == "/v1/images/generations":
        payload = {"model": args.model, "prompt": prompt, "n": 1, "response_format": "b64_json"}
        if args.size:
            payload["size"] = args.size
        return payload
    if args.endpoint == "/v1/audio/speech/batch":
        # Every request sends the same ordered batch: the prompt sequence
        # is the item list, fixed across all execution paths. Voice and
        # format are pinned and recorded, never a silent server default.
        return {
            "model": args.model,
            "items": [{"input": item} for item in prompt],
            "voice": args.voice or "vivian",
            "response_format": args.audio_format or "pcm",
        }
    if args.endpoint == "/v1/audio/speech":
        payload = {
            "model": args.model,
            "input": prompt,
            "voice": args.voice or "vivian",
            "response_format": args.audio_format or "pcm",
        }
        if getattr(args, "speech_stream", True):
            # Streaming SSE is the tool's default. Omitting both fields
            # selects the server's non-streaming mode: a complete audio
            # body in the response.
            payload["stream"] = True
            payload["stream_format"] = "sse"
        return payload

    if getattr(args, "workload", None) == "audio":
        encoded = base64.b64encode(args.chat_audio["data"]).decode("ascii")
        payload = {
            "model": args.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "input_audio", "input_audio": {"data": encoded, "format": "wav"}},
            ]}],
            "tools": args.chat_tools,
            "tool_choice": "auto",
            "modalities": ["text"],
            "max_tokens": args.max_tokens,
            "stream": True,
        }
        if not args.no_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload

    if args.endpoint == "/v1/chat/completions" and getattr(args, "workload", None) == "ocr":
        # One inline image per request. Inline bytes are the only form the
        # router can read dimensions from (remote URLs are not fetched and
        # fall back to its configured default resolution). The image part
        # precedes the text part, matching the model's documented modality
        # ordering, and the cap is explicit on every request like completions.
        mime = IMAGE_CONTENT_TYPES.get(args.ocr_image["format"], "application/octet-stream")
        encoded = base64.b64encode(args.ocr_image["data"]).decode("ascii")
        payload = {
            "model": args.model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                    {"type": "text", "text": prompt},
                ],
            }],
            "max_tokens": args.max_tokens,
            "stream": True,
        }
        if not args.no_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload

    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": prompt}],
        "modalities": modalities,
        "stream": True,
    }
    if not args.no_usage:
        payload["stream_options"] = {"include_usage": True}
    if "audio" in modalities and (args.voice or args.audio_format):
        payload["audio"] = {}
        if args.voice:
            payload["audio"]["voice"] = args.voice
        if args.audio_format:
            payload["audio"]["format"] = args.audio_format
    return payload


def multipart_body(args, prompt, modalities):
    """Build a multipart/form-data body for file-input endpoints.

    Image edits send one "image" part; transcriptions send one "file" part
    (the OpenAI field name). Field names match the vLLM-Omni / OpenAI API
    examples. The boundary is unique per request.
    """
    boundary = uuid.uuid4().hex
    if args.endpoint == "/v1/images/edits":
        media = args.edit_image
        part_name = "image"
        content_type = IMAGE_CONTENT_TYPES.get(media["format"], "application/octet-stream")
        fields = {"model": args.model, "n": "1", "response_format": "b64_json"}
        if prompt:
            fields["prompt"] = prompt
        if args.size:
            fields["size"] = args.size
    else:
        media = args.transcribe_audio
        part_name = "file"
        content_type = AUDIO_CONTENT_TYPES.get(media["format"], "application/octet-stream")
        fields = {"model": args.model, "response_format": "json"}
        if getattr(args, "transcription_stream", False):
            fields["stream"] = "true"
        # The prompt is an optional recognition hint: sent only when
        # explicitly supplied, never the script default.
        if prompt:
            fields["prompt"] = prompt
        if args.language:
            fields["language"] = args.language
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    filename = media["name"].replace('"', "_").replace("\r", "_").replace("\n", "_")
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{part_name}"; filename="{filename}"\r\n'
            f'Content-Type: {content_type}\r\n\r\n'
        ).encode("utf-8")
        + media["data"]
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def request_body(args, prompt, modalities):
    """Serialized request body and its Content-Type.

    Called before the request timer starts: E2E covers the HTTP request and
    response validation, not local body construction.
    """
    if args.endpoint in ("/v1/images/edits",) + TRANSCRIPTION_ENDPOINTS:
        return multipart_body(args, prompt, modalities)
    return json.dumps(payload_for(args, prompt, modalities)).encode("utf-8"), "application/json"


def read_image_response(response, content_type, result, label):
    """Parse and validate an image API response; fills the result image fields.

    Tiers: decoded PNG with a parseable IHDR header is b64-validated; other
    recognized formats are b64-unverified; url-only responses are
    url-unverified (URLs are never downloaded). Unverified responses stay
    "ok" but are excluded from latency samples by the caller. Returns the
    parsed document (for usage).
    """
    if "application/json" not in content_type.lower():
        snippet = response.read(1000).decode("utf-8", errors="replace")
        raise RuntimeError(f"expected JSON, got {content_type!r}: {snippet}")
    try:
        document = json.loads(response.read())
    except (ValueError, UnicodeDecodeError) as error:
        raise RuntimeError(f"invalid {label} JSON") from error
    if not isinstance(document, dict):
        raise RuntimeError(f"invalid {label} response: expected an object")
    if document.get("error"):
        raise RuntimeError(f"server error: {str(document['error'])[:500]}")
    data = document.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise RuntimeError(f"invalid {label} response: expected one generated image")
    encoded = data[0].get("b64_json")
    if isinstance(encoded, str) and encoded:
        try:
            image = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as error:
            raise RuntimeError(f"invalid {label} response: image data is not valid base64") from error
        result["image_bytes"] = len(image)
        result["image_format"] = sniff_image_format(image)
        if result["image_format"] is None:
            raise RuntimeError(f"invalid {label} response: unrecognized image format")
        if result["image_format"] == "png":
            # Signature and IHDR header parsed; completeness and
            # decodability are not verified.
            result["image_dimensions"] = png_dimensions(image)
            if result["image_dimensions"] is None:
                raise RuntimeError(f"invalid {label} response: invalid PNG IHDR header")
            result["image_content"] = "b64-validated"
        else:
            result["image_content"] = "b64-unverified"
    elif isinstance(data[0].get("url"), str) and data[0]["url"]:
        result["image_content"] = "url-unverified"
    else:
        raise RuntimeError(f"invalid {label} response: expected b64_json or url")
    return document


def speech_audio_format(body, declared_type):
    """Format label for a complete audio body, or raise.

    The declared audio/* type names the format (signature sniffing only
    backs a missing or generic type, so valid PCM starting with mp3-like
    sync bytes is never mislabeled); a WAV with zero audio frames is
    rejected like an empty body — a pod that produced no audio must not
    enter latency samples as the fast one. Audio content itself is never
    judged.
    """
    if not body:
        raise RuntimeError("speech audio body is empty")
    media_type = (declared_type or "").split(";", 1)[0].strip().lower()
    if media_type.startswith("audio/"):
        audio_format = media_type.split("/", 1)[1]
    else:
        # Missing or generic type: the signature must carry it.
        audio_format = sniff_audio_format(body)
        if audio_format is None:
            snippet = body[:160].decode("utf-8", errors="replace")
            raise RuntimeError(f"expected audio data, got {media_type!r}: {snippet!r}")
    if audio_format == "wav" and wav_frame_count(body) == 0:
        raise RuntimeError("speech audio WAV contained no audio frames")
    return audio_format


def read_speech_batch_response(response, content_type, result, items):
    """Validate a /v1/audio/speech/batch response.

    One JSON document must account for every submitted item: exactly one
    result per submitted index (identity, not just length). Each success
    entry's base64 audio is validated with the complete-body speech rules;
    a failed or unvalidatable item counts as failed. Partial batches stay
    "ok" (the response accounts for the requested work and the pod pick is
    real routing) but are excluded from latency samples by the caller; a
    batch with zero validated items fails. Per-item usage counters are
    summed when present — missing counters never appear as zero.
    """
    if "application/json" not in content_type.lower():
        snippet = response.read(1000).decode("utf-8", errors="replace")
        raise RuntimeError(f"expected JSON, got {content_type!r}: {snippet}")
    try:
        document = json.loads(response.read())
    except (ValueError, UnicodeDecodeError) as error:
        raise RuntimeError("invalid speech batch JSON") from error
    if not isinstance(document, dict):
        raise RuntimeError("invalid speech batch response: expected an object")
    if document.get("error"):
        raise RuntimeError(f"server error: {str(document['error'])[:500]}")
    entries = document.get("results")
    expected = len(items)
    if not isinstance(entries, list):
        raise RuntimeError(f"invalid speech batch response: expected one result per item ({expected})")
    by_index = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise RuntimeError("invalid speech batch result: expected an object")
        index = entry.get("index")
        if type(index) is not int or not 0 <= index < expected:
            raise RuntimeError("invalid speech batch result: expected in-range item indices")
        if index in by_index:
            raise RuntimeError("invalid speech batch result: expected unique item indices")
        by_index[index] = entry
    if len(by_index) != expected:
        raise RuntimeError(
            f"invalid speech batch response: expected one result per item ({expected})"
        )
    validated = 0
    audio_bytes = 0
    usage_totals = {}
    for index in sorted(by_index):
        entry = by_index[index]
        if entry.get("status") != "success":
            continue
        encoded = entry.get("audio_data")
        if not isinstance(encoded, str) or not encoded:
            continue
        media_type = entry.get("media_type")
        if media_type is not None and not isinstance(media_type, str):
            # A malformed field is an item failure, not a request failure:
            # one bad entry must not discard a valid sibling.
            continue
        try:
            audio = base64.b64decode(encoded, validate=True)
            speech_audio_format(audio, media_type)
        except (ValueError, binascii.Error, RuntimeError):
            continue
        validated += 1
        audio_bytes += len(audio)
        item_usage = entry.get("usage")
        if isinstance(item_usage, dict):
            for key in ("input_tokens", "output_tokens", "total_tokens"):
                value = item_usage.get(key)
                if isinstance(value, int) and value >= 0:
                    usage_totals[key] = usage_totals.get(key, 0) + value
    # Counts are recorded before the zero-success failure so a failed
    # request still reports 0/N validated.
    result["batch_items"] = expected
    result["batch_succeeded"] = validated
    result["batch_failed"] = expected - validated
    result["batch_audio_bytes"] = audio_bytes
    if usage_totals:
        result["usage"] = usage_totals
    if validated == 0:
        raise RuntimeError("speech batch contained no validated audio items")


def read_speech_audio_response(response, content_type, result):
    """Validate a complete-body (non-streaming) speech response.

    Success requires a nonempty body that is audio either by Content-Type
    or by signature: a 200 HTML gateway page or an unexpected SSE stream
    must fail rather than enter latency samples. The declared audio/*
    type names the format (signature sniffing only backs a missing or
    generic type, so valid PCM is never mislabeled), and a WAV with zero
    audio frames is rejected like an empty body. Audio content itself is
    never judged. Fills the speech_audio_* result fields and usage from
    the non-streaming token headers when the server sends them
    (best-effort: a gateway may strip them).
    """
    body = response.read()
    if not body:
        raise RuntimeError("speech response contained no audio data")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "application/json" or media_type.endswith("+json"):
        # A JSON body on this path is an error document (or a wrong-mode
        # response); surface its message when parseable.
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            document = None
        if isinstance(document, dict) and document.get("error"):
            raise RuntimeError(f"server error: {str(document['error'])[:500]}")
        raise RuntimeError(f"expected audio data, got {content_type!r}")
    audio_format = speech_audio_format(body, content_type)
    result["speech_audio_bytes"] = len(body)
    result["speech_audio_format"] = audio_format
    result["speech_audio_content_type"] = media_type or None
    # Non-streaming responses have no JSON carrier; non-diffusion speech
    # servers report usage through these headers instead.
    usage = {}
    for header, key in (
        ("x-vllm-omni-input-tokens", "input_tokens"),
        ("x-vllm-omni-output-tokens", "output_tokens"),
        ("x-vllm-omni-total-tokens", "total_tokens"),
    ):
        value = response.headers.get(header)
        if value is not None and value.strip().isdigit():
            usage[key] = int(value.strip())
    if usage:
        result["usage"] = usage


def run_request(index, args, prompt, modalities, run_id, session_token=None):
    sent_id = str(uuid.uuid4())
    marker = f"voli-stream-metrics/{run_id}/{index}"
    result = {
        "iteration": index,
        "request_id_sent": sent_id,
        "request_id_response": None,
        "request_id_gateway": None,
        "user_agent": marker,
        "pod": None,
        "upstream": None,
        "backend_source": None,
        "status": "failed",
        "error": None,
        "http_status": None,
        "usage": None,
        "text": "",
        "visible_text": "",
        "text_times": [],
        "visible_times": [],
        "audio_times": [],
        "e2e_ms": None,
        "response_pod_header": None,
    }
    audio_chat = getattr(args, "workload", None) == "audio"
    tool_fragments = {}
    if audio_chat:
        result.update(tool_calls=[], tool_call_count=0, finish_reason=None)
    if args.endpoint == "/v1/embeddings":
        result["embedding_dimensions"] = None
    if args.endpoint in IMAGE_ENDPOINTS:
        result["image_content"] = None  # b64-validated | b64-unverified | url-unverified
        result["image_format"] = None
        result["image_bytes"] = None
        result["image_dimensions"] = None
    if args.endpoint in TRANSCRIPTION_ENDPOINTS:
        result["transcript_chars"] = None
        result["transcript_empty"] = None  # True when a valid response had no text
        result["transcript_format"] = None  # json | text
    if args.endpoint == "/v1/rerank":
        result["rerank_results"] = None  # ranked results; one per submitted document
    if args.endpoint == "/v1/audio/speech":
        # Complete-body (non-streaming) responses; None in streaming mode.
        result["speech_audio_bytes"] = None
        result["speech_audio_format"] = None
        result["speech_audio_content_type"] = None
    if args.endpoint == "/v1/audio/speech/batch":
        # Per-request batch accounting; partial batches stay "ok" but are
        # excluded from latency samples by is_latency_eligible.
        result["batch_items"] = None
        result["batch_succeeded"] = None
        result["batch_failed"] = None
        result["batch_audio_bytes"] = None
    json_endpoints = ("/v1/embeddings", "/v1/rerank") + IMAGE_ENDPOINTS + TRANSCRIPTION_ENDPOINTS + ("/v1/audio/speech/batch",)
    body, body_content_type = request_body(args, prompt, modalities)
    if args.endpoint == "/v1/audio/speech" and not getattr(args, "speech_stream", True):
        accept = "audio/*"
    elif getattr(args, "transcription_stream", False):
        accept = "text/event-stream"
    elif args.endpoint in json_endpoints:
        accept = "application/json"
    else:
        accept = "text/event-stream"
    headers = {
        "Content-Type": body_content_type,
        "Accept": accept,
        "User-Agent": marker,
        "X-Request-Id": sent_id,
    }
    if args.api_key:
        headers["Authorization"] = f"Bearer {args.api_key}"
    if args.profile:
        headers[getattr(args, "profile_header", DEFAULT_PROFILE_HEADER)] = args.profile
    if args.session_length:
        result["session_token_sent"] = session_token
        result["session_token_received"] = None
        if session_token:
            headers[args.session_header] = session_token
    request = urllib.request.Request(
        endpoint_url(args.url, args.endpoint),
        data=body,
        headers=headers,
        method="POST",
    )
    start = time.perf_counter()
    result["request_start"] = start
    saw_done = False
    saw_finish = False
    text_parts = []
    visible_parts = []
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            result["http_status"] = response.status
            result["request_id_response"] = response.headers.get("X-Request-Id")
            result["response_pod_header"] = response.headers.get("X-Inference-Pod")
            if args.session_length:
                result["session_token_received"] = response.headers.get(args.session_header)
            content_type = response.headers.get("Content-Type", "")
            if args.endpoint in IMAGE_ENDPOINTS:
                label = "image-edit" if args.endpoint == "/v1/images/edits" else "image-generation"
                document = read_image_response(response, content_type, result, label)
                if isinstance(document.get("usage"), dict):
                    result["usage"] = document["usage"]
                result["status"] = "ok"
                return result
            if args.endpoint in TRANSCRIPTION_ENDPOINTS:
                noun = stt_noun(args.endpoint)
                media_type = content_type.split(";", 1)[0].strip().lower()
                if getattr(args, "transcription_stream", False):
                    if media_type != "text/event-stream":
                        raise RuntimeError(f"expected {noun.lower()} SSE, got {content_type!r}")
                    result["transcript_format"] = "sse"
                    saw_transcription = False
                    for event_name, data, event_time in iter_transcription_events(response):
                        if data == "[DONE]":
                            saw_done = True
                            continue
                        try:
                            event = json.loads(data)
                        except json.JSONDecodeError as error:
                            raise RuntimeError(f"invalid {noun.lower()} SSE JSON: {data[:160]!r}") from error
                        if not isinstance(event, dict):
                            raise RuntimeError(f"invalid {noun.lower()} SSE event")
                        event_type = event.get("type") or event_name
                        if event.get("error") or event_type == "error":
                            raise RuntimeError(f"server error: {str(event.get('error') or event.get('message') or event)[:500]}")
                        if isinstance(event.get("usage"), dict):
                            result["usage"] = event["usage"]
                        piece = ""
                        if event_type == "transcript.text.delta":
                            saw_transcription = True
                            piece = event.get("delta")
                            if not isinstance(piece, str):
                                raise RuntimeError(f"invalid {noun.lower()} delta")
                        elif event_type == "transcript.text.done":
                            saw_transcription = True
                            final = event.get("text")
                            if not isinstance(final, str):
                                raise RuntimeError(f"invalid {noun.lower()} final text")
                            if final and not text_parts:
                                result["text_times"].append(event_time)
                            text_parts[:] = [final]
                            saw_done = True
                        elif isinstance(event.get("choices"), list):
                            saw_transcription = True
                            for choice in event["choices"]:
                                if not isinstance(choice, dict) or not isinstance(choice.get("delta"), dict):
                                    raise RuntimeError(f"invalid {noun.lower()} choice")
                                value = choice["delta"].get("content")
                                if value is not None and not isinstance(value, str):
                                    raise RuntimeError(f"invalid {noun.lower()} choice text")
                                piece += value or ""
                            # A vLLM finish_reason may occur per audio segment;
                            # only [DONE] closes the complete stream.
                        if piece:
                            result["text_times"].append(event_time)
                            text_parts.append(piece)
                    if not saw_done:
                        raise RuntimeError(f"{noun.lower()} stream closed without a completion event")
                    if not saw_transcription:
                        raise RuntimeError(f"{noun.lower()} stream contained no recognized {noun.lower()} events")
                    transcript = "".join(text_parts)
                    result["transcript_chars"] = len(transcript)
                    result["transcript_empty"] = not transcript.strip()
                    result["status"] = "ok"
                    return result
                if media_type == "application/json":
                    try:
                        document = json.loads(response.read())
                    except (ValueError, UnicodeDecodeError) as error:
                        raise RuntimeError(f"invalid {noun.lower()} JSON") from error
                    if not isinstance(document, dict):
                        raise RuntimeError(f"invalid {noun.lower()} response: expected an object")
                    if document.get("error"):
                        raise RuntimeError(f"server error: {str(document['error'])[:500]}")
                    transcript = document.get("text")
                    if not isinstance(transcript, str):
                        raise RuntimeError(f"invalid {noun.lower()} response: expected a text field")
                    if isinstance(document.get("usage"), dict):
                        result["usage"] = document["usage"]
                    result["transcript_format"] = "json"
                elif media_type == "text/plain":
                    # Some servers ignore response_format and answer with the
                    # plain transcript; accept it rather than failing the run.
                    try:
                        transcript = response.read().decode("utf-8")
                    except UnicodeDecodeError as error:
                        raise RuntimeError(f"invalid {noun.lower()} text encoding") from error
                    result["transcript_format"] = "text"
                else:
                    snippet = response.read(1000).decode("utf-8", errors="replace")
                    raise RuntimeError(f"expected JSON or text, got {content_type!r}: {snippet}")
                # An empty transcript is a valid response (e.g. silence) but
                # is excluded from latency samples and rankings.
                result["transcript_chars"] = len(transcript)
                result["transcript_empty"] = not transcript.strip()
                text_parts.append(transcript)
                visible_parts.append(transcript)
                result["status"] = "ok"
                return result
            if args.endpoint == "/v1/rerank":
                if "application/json" not in content_type.lower():
                    snippet = response.read(1000).decode("utf-8", errors="replace")
                    raise RuntimeError(f"expected JSON, got {content_type!r}: {snippet}")
                try:
                    document = json.loads(response.read())
                except (ValueError, UnicodeDecodeError) as error:
                    raise RuntimeError("invalid rerank JSON") from error
                if not isinstance(document, dict):
                    raise RuntimeError("invalid rerank response: expected an object")
                if document.get("error"):
                    raise RuntimeError(f"server error: {str(document['error'])[:500]}")
                results = document.get("results")
                expected = len(args.rerank_documents)
                if not isinstance(results, list) or len(results) != expected:
                    raise RuntimeError(
                        f"invalid rerank response: expected one result per document ({expected})"
                    )
                # Shape-level verification that the response accounts for the
                # requested work: unique in-range indices and finite scores.
                # The document field is accepted with or without an echo, and
                # ranking quality is deliberately not judged.
                indices = []
                for entry in results:
                    if not isinstance(entry, dict):
                        raise RuntimeError("invalid rerank result: expected an object")
                    index = entry.get("index")
                    score = entry.get("relevance_score")
                    if type(index) is not int or not 0 <= index < expected:
                        raise RuntimeError("invalid rerank result: expected in-range document indices")
                    if type(score) not in (int, float) or not math.isfinite(score):
                        raise RuntimeError("invalid rerank result: expected finite relevance scores")
                    indices.append(index)
                if len(set(indices)) != expected:
                    raise RuntimeError("invalid rerank result: expected unique document indices")
                result["rerank_results"] = len(results)
                if isinstance(document.get("usage"), dict):
                    result["usage"] = document["usage"]
                result["status"] = "ok"
                return result
            if args.endpoint == "/v1/embeddings":
                if "application/json" not in content_type.lower():
                    snippet = response.read(1000).decode("utf-8", errors="replace")
                    raise RuntimeError(f"expected JSON, got {content_type!r}: {snippet}")
                try:
                    document = json.loads(response.read())
                except (ValueError, UnicodeDecodeError) as error:
                    raise RuntimeError("invalid embeddings JSON") from error
                if not isinstance(document, dict):
                    raise RuntimeError("invalid embeddings response: expected an object")
                if document.get("error"):
                    raise RuntimeError(f"server error: {str(document['error'])[:500]}")
                data = document.get("data")
                if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
                    raise RuntimeError("invalid embeddings response: expected one embedding")
                vector = data[0].get("embedding")
                if not isinstance(vector, list) or not vector or any(
                    type(value) not in (int, float) or not math.isfinite(value) for value in vector
                ):
                    raise RuntimeError("invalid embeddings response: expected a nonempty finite numeric vector")
                result["embedding_dimensions"] = len(vector)
                if isinstance(document.get("usage"), dict):
                    result["usage"] = document["usage"]
                result["status"] = "ok"
                return result
            if args.endpoint == "/v1/audio/speech/batch":
                read_speech_batch_response(response, content_type, result, prompt)
                result["status"] = "ok"
                return result
            if args.endpoint == "/v1/audio/speech" and not getattr(args, "speech_stream", True):
                read_speech_audio_response(response, content_type, result)
                result["status"] = "ok"
                return result
            if "text/event-stream" not in content_type.lower():
                snippet = response.read(1000).decode("utf-8", errors="replace")
                raise RuntimeError(f"expected SSE, got {content_type!r}: {snippet}")
            for data, event_time in iter_sse_events(response):
                if data == "[DONE]":
                    saw_done = True
                    continue
                try:
                    event = json.loads(data)
                except json.JSONDecodeError as error:
                    raise RuntimeError(f"invalid SSE JSON: {data[:160]!r}") from error
                if not isinstance(event, dict):
                    raise RuntimeError(f"unexpected SSE event: {data[:160]!r}")
                if event.get("error"):
                    raise RuntimeError(f"server error: {str(event['error'])[:500]}")
                if isinstance(event.get("usage"), dict):
                    result["usage"] = event["usage"]
                if args.endpoint == "/v1/audio/speech":
                    event_type = event.get("type")
                    if event_type == "speech.audio.delta" and event.get("audio"):
                        result["audio_times"].append(event_time)
                    elif event_type == "speech.audio.done":
                        saw_done = True
                    continue
                if args.endpoint == "/v1/completions":
                    # Completions chunks carry the delta directly in
                    # choices[].text. All completion text is visible text, so
                    # it feeds both accumulators: the missing-modality check
                    # reads visible times, and TTFO equals TTFT (not shown for
                    # this endpoint).
                    text_piece = ""
                    for choice in event.get("choices") or []:
                        if not isinstance(choice, dict):
                            raise RuntimeError("invalid completions choice")
                        if choice.get("finish_reason") is not None:
                            saw_finish = True
                        value = choice.get("text")
                        if value is not None and not isinstance(value, str):
                            raise RuntimeError("invalid completions text")
                        text_piece += value or ""
                    if text_piece:
                        result["text_times"].append(event_time)
                        result["visible_times"].append(event_time)
                        text_parts.append(text_piece)
                        visible_parts.append(text_piece)
                    continue
                modality = event.get("modality")
                text_piece = ""
                visible_piece = ""
                has_audio = False
                has_tools = False
                for choice in event.get("choices") or []:
                    if choice.get("finish_reason") is not None:
                        saw_finish = True
                    delta = choice.get("delta") or {}
                    if audio_chat:
                        if choice.get("finish_reason") is not None:
                            result["finish_reason"] = choice["finish_reason"]
                        if delta.get("tool_calls"):
                            append_tool_deltas(tool_fragments.setdefault(choice.get("index", 0), {}),
                                               delta["tool_calls"])
                            has_tools = True
                    if modality == "audio":
                        has_audio = bool(delta.get("audio") or delta.get("content")) or has_audio
                        continue
                    if modality not in (None, "text"):
                        continue
                    reasoning = extract_text(
                        delta.get("reasoning_content") or delta.get("reasoning")
                    )
                    content = extract_text(delta.get("content"))
                    text_piece += reasoning + content
                    visible_piece += content
                    if modality is None and delta.get("audio"):
                        has_audio = True
                output_arrived = bool(visible_piece or has_tools) if audio_chat else bool(text_piece)
                if output_arrived:
                    result["text_times"].append(event_time)
                if text_piece:
                    text_parts.append(text_piece)
                if visible_piece or has_tools:
                    result["visible_times"].append(event_time)
                if visible_piece:
                    visible_parts.append(visible_piece)
                if has_audio:
                    result["audio_times"].append(event_time)
        if not saw_done and ("audio" in modalities or not saw_finish):
            raise RuntimeError("stream closed without a complete stream marker ([DONE])")
        if audio_chat:
            calls = tool_call_outcomes(tool_fragments, args.chat_tools)
            result.update(tool_calls=calls, tool_call_count=len(calls))
            if any(not (call["arguments_valid"] and call["known_tool"]) for call in calls):
                raise RuntimeError("stream returned a tool call with invalid arguments or an unknown tool")
            if not calls and not "".join(visible_parts).strip():
                raise RuntimeError("stream completed without visible text or tool calls")
        if not (result["text_times"] or result["audio_times"]):
            raise RuntimeError("stream completed without text or audio data")
        if getattr(args, "workload", None) == "ocr" and not "".join(visible_parts).strip():
            # An OCR answer is visible text. Reasoning alone — e.g. a
            # thinking model whose max_tokens cap is consumed by reasoning —
            # is not a usable response and must not become a latency sample.
            raise RuntimeError(
                "stream completed without visible answer text (reasoning only; "
                "the max_tokens cap may be consumed by reasoning)"
            )
        result["status"] = "ok"
    except urllib.error.HTTPError as error:
        with error:
            if args.session_length and error.headers is not None:
                result["session_token_received"] = error.headers.get(args.session_header)
            body = error.read(1000).decode("utf-8", errors="replace")
        result["http_status"] = error.code
        result["error"] = f"HTTP {error.code}: {body}"
    except urllib.error.URLError as error:
        result["error"] = f"connection error: {error.reason}"
    except Exception as error:
        result["error"] = str(error)
    finally:
        result["e2e_ms"] = (time.perf_counter() - start) * 1000
        result["text"] = "".join(text_parts)
        result["visible_text"] = "".join(visible_parts)
    return result


def prompt_for_request(args, prompts, index):
    """The prompt argument for one request.

    Batch speech sends the same ordered item list with every request;
    every other endpoint cycles through the prompts one at a time.
    """
    if args.endpoint == "/v1/audio/speech/batch":
        return prompts
    return prompts[(index - 1) % len(prompts)]


def run_session(start, stop, args, prompts, modalities, run_id):
    """Run one conversation sequentially, keeping its endpoint token private."""
    token = None
    results = []
    for turn, index in enumerate(range(start, stop), 1):
        result = run_request(
            index, args, prompt_for_request(args, prompts, index), modalities, run_id, token
        )
        result["session_id"] = f"session-{(start - 1) // args.session_length + 1}"
        result["session_turn"] = turn
        # Some responses omit the header. Keep the last token until replaced,
        # including when the response body fails after its headers arrived.
        token = result["session_token_received"] or token
        results.append(result)
    return results


def add_metrics(result, tokenizer, modalities):
    request_start = result.pop("request_start")
    text_times = result.pop("text_times")
    visible_times = result.pop("visible_times")
    audio_times = result.pop("audio_times")
    result["ttft_ms"] = (text_times[0] - request_start) * 1000 if text_times else None
    result["ttfo_ms"] = (visible_times[0] - request_start) * 1000 if visible_times else None
    result["ttfa_ms"] = (audio_times[0] - request_start) * 1000 if audio_times else None
    result["text_chunks"] = len(text_times)
    result["audio_chunks"] = len(audio_times)
    result["text_gap_ms"] = [
        (b - a) * 1000 for a, b in zip(text_times, text_times[1:])
    ]
    result["audio_gap_ms"] = [
        (b - a) * 1000 for a, b in zip(audio_times, audio_times[1:])
    ]
    result["client_text_tokens"] = (
        len(tokenizer.encode(result["text"], add_special_tokens=False))
        if result["text"] and tokenizer else 0
    )
    usage = result["usage"] or {}
    server_tokens = usage.get("completion_tokens")
    if server_tokens is None:
        server_tokens = usage.get("output_tokens")
    result["server_completion_tokens"] = (
        server_tokens if isinstance(server_tokens, int) and server_tokens >= 0 else None
    )
    count = result["client_text_tokens"]
    basis = "client text tokens"
    if modalities == ["text"] and result["server_completion_tokens"] is not None:
        count = result["server_completion_tokens"]
        basis = "server completion tokens"
    elif result.get("tool_call_count"):
        # The client text count omits structured tool output.
        count = 0
        basis = None
    result["tpot_basis"] = basis
    result["tpot_estimate_ms"] = (
        (text_times[-1] - text_times[0]) * 1000 / (count - 1)
        if len(text_times) >= 2 and count >= 2 else None
    )
    # A complete-body speech response establishes audio presence without
    # streamed events; its audio_times list stays empty by design.
    audio_present = (
        bool(audio_times) or result.get("speech_audio_bytes") is not None
        or bool(result.get("batch_succeeded"))
    )
    result["missing_modalities"] = [
        modality for modality, present in (("text", bool(visible_times)), ("audio", audio_present))
        if modality in modalities and not present
    ] if result["status"] == "ok" else []


def oc_output(command):
    completed = subprocess.run(
        command, capture_output=True, text=True, timeout=25, check=False
    )
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or f"oc exited {completed.returncode}")
    return completed.stdout


def discover_pods(namespace, gateway_name):
    data = json.loads(oc_output(["oc", "get", "pods", "-n", namespace, "-o", "json"]))
    ip_to_pod = {}
    gateway_pods = []
    for item in data.get("items", []):
        metadata = item.get("metadata") or {}
        status = item.get("status") or {}
        name = metadata.get("name")
        ip = status.get("podIP")
        if name and ip:
            ip_to_pod[ip] = name
        labels = metadata.get("labels") or {}
        if labels.get("gateway.networking.k8s.io/gateway-name") == gateway_name:
            gateway_pods.append(name)
    return ip_to_pod, gateway_pods


def gateway_records(log_text, run_id, request_path):
    """Read Istio's default access log: user agent, request ID, host, upstream."""
    records = {}
    prefix = f"voli-stream-metrics/{run_id}/"
    for line in log_text.splitlines():
        if prefix not in line or f"POST {request_path}" not in line:
            continue
        try:
            fields = shlex.split(line)
        except ValueError:
            continue
        for position, value in enumerate(fields):
            if not value.startswith(prefix) or len(fields) <= position + 3:
                continue
            try:
                index = int(value[len(prefix):])
            except ValueError:
                continue
            record = (fields[position + 1], fields[position + 3])
            records.setdefault(index, set()).add(record)
    return records


def ip_from_upstream(upstream):
    if not upstream or upstream == "-" or "," in upstream:
        return None
    if upstream.startswith("[") and "]:" in upstream:
        host = upstream[1:upstream.index("]:")]
    else:
        host = upstream.rsplit(":", 1)[0]
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


def resolve_backends(args, results, run_id, since_time, ip_to_pod, gateway_pods):
    if args.gateway_pod:
        gateway_pods = args.gateway_pod
    if not gateway_pods:
        print("Backend lookup: no Gateway pod found; pod names remain unknown.", file=sys.stderr)
        return
    records = {}
    # A Gateway whose logs cannot be read must not discard the records
    # already collected from healthy replicas: the failure is remembered,
    # the loop continues, and each persistently failing pod is reported
    # once after it ends.
    failed = {}
    deadline = time.monotonic() + args.gateway_wait
    while True:
        for gateway_pod in gateway_pods:
            try:
                output = oc_output([
                    "oc", "logs", "-n", args.namespace, gateway_pod,
                    "-c", args.gateway_container, f"--since-time={since_time}",
                ])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                failed[gateway_pod] = error
                continue
            failed.pop(gateway_pod, None)
            for index, entries in gateway_records(output, run_id, args.endpoint).items():
                records.setdefault(index, set()).update(entries)
        # Record coverage: every iteration has a log record. The record's
        # upstream can still be unknown; that is handled below.
        if all(result["iteration"] in records for result in results):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    for gateway_pod, error in failed.items():
        # Factual and minimal: the logs were unreadable, nothing more. The
        # backend can still be identified by other means (e.g. the response
        # header), so the message must not claim the requests lost
        # attribution.
        print(
            f"Backend lookup: could not read logs of Gateway pod {gateway_pod}: {error}",
            file=sys.stderr,
        )
    for result in results:
        matches = records.get(result["iteration"], set())
        if len(matches) != 1:
            if len(matches) > 1:
                result["backend_source"] = "ambiguous Gateway logs"
            continue
        gateway_id, upstream = next(iter(matches))
        result["request_id_gateway"] = gateway_id
        result["upstream"] = upstream
        pod_ip = ip_from_upstream(upstream)
        if pod_ip:
            result["pod"] = ip_to_pod.get(pod_ip)
            result["backend_source"] = "Gateway access log"


def format_ms(value):
    return "n/a" if value is None else f"{value:.1f}"


def print_debug_results(results, total, endpoint=None):
    stt_label = "Translation" if endpoint == "/v1/audio/translations" else "Transcript"
    print_section("Per-request details (ms)")
    for result in results:
        pod = result["pod"] or (
            f"unknown ({result['upstream']})" if result["upstream"] else "unknown"
        )
        state = result["status"]
        if result["missing_modalities"]:
            state = "missing " + ",".join(result["missing_modalities"])
        print(f"  Request {result['iteration']}/{total}  |  {state}  |  {pod}")
        if "embedding_dimensions" in result:
            if result["embedding_dimensions"] is not None:
                print(f"    Embedding dimensions: {result['embedding_dimensions']}")
            print(f"    E2E {format_ms(result['e2e_ms'])} ms")
        elif "rerank_results" in result:
            if result["rerank_results"] is not None:
                print(f"    Results: {result['rerank_results']} ranked documents")
            print(f"    E2E {format_ms(result['e2e_ms'])} ms")
        elif "image_content" in result:
            if result["image_content"] is not None:
                detail = f"{result['image_format']}, {result['image_bytes']} bytes"
                if result["image_dimensions"]:
                    detail += f", {result['image_dimensions'][0]}x{result['image_dimensions'][1]} px"
                print(f"    Image: {detail} ({result['image_content']})")
            print(f"    E2E {format_ms(result['e2e_ms'])} ms")
        elif "batch_items" in result:
            if result["batch_items"] is not None:
                print(
                    f"    Batch: {result['batch_succeeded']}/{result['batch_items']} items validated, "
                    f"{result['batch_audio_bytes']} audio bytes"
                )
            print(f"    E2E {format_ms(result['e2e_ms'])} ms")
        elif "transcript_chars" in result:
            if result["transcript_chars"] is not None:
                empty = f" (empty {stt_label.lower()})" if result["transcript_empty"] else ""
                print(f"    {stt_label}: {result['transcript_chars']} chars, {result['transcript_format']}{empty}")
                if not result["transcript_empty"]:
                    preview = (result["text"] or "").replace("\n", " ")[:60]
                    print(f"    Text: {preview!r}")
            print(f"    E2E {format_ms(result['e2e_ms'])} ms")
        else:
            print(
                f"    TTFT {format_ms(result['ttft_ms']):>8}   "
                f"TTFO {format_ms(result['ttfo_ms']):>8}   "
                f"TTFA {format_ms(result['ttfa_ms']):>8}   "
                f"TPOT~ {format_ms(result['tpot_estimate_ms']):>8}   "
                f"E2E {format_ms(result['e2e_ms']):>8}"
            )
            print(
                f"    Chunks: text {result['text_chunks']}, audio {result['audio_chunks']}  |  "
                f"Tokens: server {result['server_completion_tokens']}, "
                f"client text {result['client_text_tokens']}"
            )
        if result["request_id_gateway"]:
            id_label, request_id = "Gateway ID", result["request_id_gateway"]
        elif result["request_id_response"]:
            id_label, request_id = "Response ID", result["request_id_response"]
        else:
            id_label, request_id = "Sent ID", result["request_id_sent"]
        print(f"    Route: {result['backend_source'] or 'unavailable'}  |  {id_label}: {request_id}")
        if "session_id" in result:
            continuity = {True: "same pod", False: "changed pod", None: "unresolved"}
            replay = "replayed token" if result["session_token_sent"] else "no token"
            received = "received" if result["session_token_received"] else "missing"
            route = "initial request" if result["session_turn"] == 1 else continuity[result["session_same_pod"]]
            print(
                f"    Session: {result['session_id']}, turn {result['session_turn']}  |  "
                f"{replay}, response token {received}  |  {route}"
            )
        if result["tpot_estimate_ms"] is not None:
            print(f"    TPOT denominator: {result['tpot_basis']}")
        if result["error"]:
            print(f"    Error: {result['error']}")
        if "epp_scores" in result:
            print_request_scores(result["epp_scores"])
        print()


def run_setting(text, parser):
    parts = text.lower().split("x")
    if len(parts) != 2 or not all(part.isdecimal() for part in parts):
        parser.error(f"invalid --run {text!r}; expected ITERATIONSxCONCURRENCY, e.g. 50x10")
    iterations, concurrency = map(int, parts)
    if iterations < 1 or concurrency < 1:
        parser.error("run iterations and concurrency must be positive")
    return iterations, concurrency


def suite_plan(args, parser):
    if args.suite_file:
        if args.suite or args.profiles or args.profile or args.run:
            parser.error("--suite-file cannot be combined with --suite, --profiles, --profile, or --run")
        try:
            document = json.loads(args.suite_file.read_text())
        except (OSError, json.JSONDecodeError) as error:
            parser.error(f"cannot read --suite-file: {error}")
        profiles = document.get("profiles") if isinstance(document, dict) else None
        if not isinstance(profiles, dict) or not profiles:
            parser.error("--suite-file needs a nonempty 'profiles' object")
        plan = []
        for profile, settings in profiles.items():
            if profile not in PROFILE_SCORERS:
                parser.error(f"unknown suite profile {profile!r}; use --list-profiles")
            if not isinstance(settings, list) or not settings:
                parser.error(f"{profile}: expected a nonempty list of run settings")
            runs = []
            for setting in settings:
                if not isinstance(setting, dict):
                    parser.error(f"{profile}: each run must be an object")
                iterations = setting.get("iterations")
                concurrency = setting.get("concurrency")
                if (type(iterations) is not int or type(concurrency) is not int
                        or iterations < 1 or concurrency < 1):
                    parser.error(f"{profile}: iterations and concurrency must be positive integers")
                runs.append((iterations, concurrency))
            plan.append((profile, PROFILE_SCORERS[profile], runs))
        return plan, True

    if args.profile and (args.suite or args.profiles):
        parser.error("--profile selects one profile; use --profiles for a suite subset")
    if args.suite and args.profiles:
        parser.error("use --suite or --profiles, not both")
    runs = [run_setting(value, parser) for value in args.run]
    if not runs:
        runs = [(args.iterations, args.concurrency)]
    if args.suite:
        selected = list(PROFILE_SCORERS)
    elif args.profiles:
        selected = [name.strip() for name in args.profiles.split(",")]
        if any(name not in PROFILE_SCORERS for name in selected):
            parser.error("--profiles contains an unknown name; use --list-profiles")
        if len(selected) != len(set(selected)):
            parser.error("--profiles contains duplicate names")
    else:
        profile = args.profile or "default"
        scorer = "default (not verified)" if profile == "default" else PROFILE_SCORERS.get(profile, "unknown")
        return [(profile, scorer, runs)], len(runs) > 1
    return [(profile, PROFILE_SCORERS[profile], runs) for profile in selected], True


def metric_samples(valid):
    return {
        "ttft_ms": [r["ttft_ms"] for r in valid if r["ttft_ms"] is not None],
        "ttfo_ms": [r["ttfo_ms"] for r in valid if r["ttfo_ms"] is not None],
        "ttfa_ms": [r["ttfa_ms"] for r in valid if r["ttfa_ms"] is not None],
        "tpot_estimate_ms": [r["tpot_estimate_ms"] for r in valid if r["tpot_estimate_ms"] is not None],
        "text_gap_ms": [value for r in valid for value in r["text_gap_ms"]],
        "audio_gap_ms": [value for r in valid for value in r["audio_gap_ms"]],
        "e2e_ms": [r["e2e_ms"] for r in valid],
    }


def metric_summary(values):
    return {
        "n": len(values),
        "mean": sum(values) / len(values) if values else None,
        "p50": percentile(values, 0.50),
        "p99": percentile(values, 0.99),
    }


def is_latency_eligible(result):
    """Include successful responses only when required output is verifiable."""
    return (
        result["status"] == "ok"
        and not result["missing_modalities"]
        and ("image_content" not in result or result["image_content"] == "b64-validated")
        and ("transcript_empty" not in result or result["transcript_empty"] is False)
        and ("batch_failed" not in result or result["batch_failed"] == 0)
    )


def summarize_sessions(args, results, concurrency):
    """Measure token coverage and observed routing, without decoding tokens."""
    previous = {}
    followups = []
    for result in results:
        before = previous.get(result["session_id"])
        previous_pod = before["pod"] if before else None
        result["session_previous_pod"] = previous_pod
        result["session_same_pod"] = (
            previous_pod == result["pod"] if previous_pod and result["pod"] else None
        )
        if result["session_turn"] > 1:
            followups.append(result)
        previous[result["session_id"]] = result
    replayed = [r for r in followups if r["session_token_sent"]]
    known = [r for r in replayed if r["session_same_pod"] is not None]
    valid = [r for r in results if is_latency_eligible(r)]
    latency = {}
    for group, selected in (
        ("initial", [r for r in valid if r["session_turn"] == 1]),
        ("replayed", [r for r in valid if r["session_token_sent"]]),
    ):
        latency[group] = {
            metric: metric_summary([r[metric] for r in selected if r[metric] is not None])
            for metric in ("ttft_ms", "ttfa_ms", "e2e_ms")
        }
    return {
        "header": args.session_header,
        "session_length": args.session_length,
        "sessions": len(previous),
        "concurrent_sessions": min(concurrency, len(previous)),
        "followup_requests": len(followups),
        "replayed_requests": len(replayed),
        "followups_without_token": len(followups) - len(replayed),
        "responses_with_token": sum(bool(r["session_token_received"]) for r in results),
        "same_pod": sum(r["session_same_pod"] for r in known),
        "changed_pod": sum(not r["session_same_pod"] for r in known),
        "unresolved_pod": len(replayed) - len(known),
        "latency": latency,
    }


def print_session_summary(summary):
    print(
        f"  Sessions: {summary['sessions']}, up to {summary['concurrent_sessions']} concurrent, "
        f"up to {summary['session_length']} requests each"
    )
    print(
        f"  Token replay: {summary['replayed_requests']}/{summary['followup_requests']} follow-ups  |  "
        f"Response tokens: {summary['responses_with_token']}  |  Header: {summary['header']}"
    )
    print(
        f"  Replayed routing: {summary['same_pod']} same pod, "
        f"{summary['changed_pod']} changed pod, {summary['unresolved_pod']} unresolved"
    )
    for group in ("initial", "replayed"):
        values = summary["latency"][group]["e2e_ms"]
        print(
            f"  {group.capitalize()} E2E (valid N={values['n']}): "
            f"mean/p50/p99 {format_ms(values['mean'])}/"
            f"{format_ms(values['p50'])}/{format_ms(values['p99'])} ms"
        )
    if summary["followups_without_token"]:
        print(
            f"  Warning: {summary['followups_without_token']} follow-ups had no token; "
            "session affinity could not be exercised on those requests."
        )
    if not summary["followup_requests"]:
        print("  Warning: no follow-up requests; session affinity was not exercised.")


def collect_run(args, tokenizer, modalities, prompts, profile, scorer, iterations, concurrency):
    run_args = argparse.Namespace(**vars(args))
    run_args.profile = None if profile == "default" else profile
    run_args.iterations = iterations
    run_args.concurrency = concurrency
    run_id = uuid.uuid4().hex
    ip_to_pod = {}
    gateway_pods = []
    if not args.no_backend_lookup:
        try:
            ip_to_pod, gateway_pods = discover_pods(args.namespace, args.gateway_name)
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError) as error:
            print(f"Backend lookup unavailable: {error}", file=sys.stderr)
    since_time = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    collector = EppScoreCollector(args, profile, since_time, oc_output) if args.epp_scores else None
    if collector:
        collector.start()
        if collector.config:
            scorer = " + ".join(f"{s['type']} (weight {s['weight']:g})" for s in collector.scorers.values()) or "no scorers"
    print(f"  {profile} ({scorer}): {iterations} requests, concurrency {concurrency}...", flush=True)
    benchmark_start = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            if args.session_length:
                futures = [
                    executor.submit(
                        run_session, start, min(start + args.session_length, iterations + 1),
                        run_args, prompts, modalities, run_id,
                    )
                    for start in range(1, iterations + 1, args.session_length)
                ]
            else:
                futures = [
                    executor.submit(run_request, i, run_args, prompt_for_request(run_args, prompts, i), modalities, run_id)
                    for i in range(1, iterations + 1)
                ]
            results = [None] * iterations
            for future in as_completed(futures):
                batch = future.result() if args.session_length else [future.result()]
                for result in batch:
                    results[result["iteration"] - 1] = result
    except BaseException:
        if collector:
            collector.close()
        raise
    benchmark_seconds = time.perf_counter() - benchmark_start
    try:
        for result in results:
            add_metrics(result, tokenizer, modalities)
        if not args.no_backend_lookup and (gateway_pods or args.gateway_pod):
            try:
                latest_ip_to_pod, _ = discover_pods(args.namespace, args.gateway_name)
                ip_to_pod.update(latest_ip_to_pod)
            except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError):
                pass
            resolve_backends(run_args, results, run_id, since_time, ip_to_pod, gateway_pods)
        score_summary = collector.finish(results) if collector else None
    finally:
        if collector:
            collector.close()
    for result in results:
        if result["pod"] is None and result["response_pod_header"]:
            result["pod"] = result["response_pod_header"]
            result["backend_source"] = "X-Inference-Pod response header"
        result["profile"] = profile
        result["scorer"] = scorer

    valid = [r for r in results if r["status"] == "ok" and not r["missing_modalities"]]
    failures = [r for r in results if r["status"] == "failed"]
    missing = [r for r in results if r["missing_modalities"]]
    counts = Counter(r["pod"] or "unknown" for r in results)
    # Image runs: only responses whose content was verified (PNG signature and
    # header) feed latency samples and rankings; url-only and non-PNG base64
    # responses stay "ok" but unverified, and are reported separately.
    # Transcription runs: empty transcripts (valid responses, e.g. silence)
    # are excluded the same way, so a failed recognition cannot look fast.
    latency_valid = [r for r in valid if is_latency_eligible(r)]
    samples = metric_samples(latency_valid)
    run = {
        "run_id": run_id,
        "profile": profile,
        "scorer": scorer,
        "iterations": iterations,
        "concurrency": concurrency,
        "duration_seconds": benchmark_seconds,
        "valid_responses": len(latency_valid),
        "failed_responses": len(failures),
        "missing_output_responses": len(missing),
        "routing": dict(counts),
        "metrics": {name: metric_summary(values) for name, values in samples.items()},
        "results": results,
        "_samples": samples,
        "_valid": latency_valid,
        "_failures": failures,
        "_missing": missing,
    }
    if args.endpoint in IMAGE_ENDPOINTS:
        run["validated_responses"] = len(latency_valid)
        run["unverified_responses"] = len(valid) - len(latency_valid)
    if args.endpoint in TRANSCRIPTION_ENDPOINTS:
        run["empty_transcripts"] = len(valid) - len(latency_valid)
    if args.endpoint == "/v1/audio/speech/batch":
        run["partial_batches"] = len(valid) - len(latency_valid)
    if score_summary is not None:
        run["epp_scores"] = score_summary
    if args.session_length:
        run["session_replay"] = summarize_sessions(args, results, concurrency)
    return run


def print_run_report(run, args, modalities):
    results = run["results"]
    valid = run["_valid"]
    failures = run["_failures"]
    missing = run["_missing"]
    counts = run["routing"]
    samples = run["_samples"]
    iterations = run["iterations"]
    title = (
        "Embedding results" if args.endpoint == "/v1/embeddings"
        else "Image edit results" if args.endpoint == "/v1/images/edits"
        else "Image generation results" if args.endpoint == "/v1/images/generations"
        else f"{stt_noun(args.endpoint)} results" if args.endpoint in TRANSCRIPTION_ENDPOINTS
        else "Batch speech results" if args.endpoint == "/v1/audio/speech/batch"
        else "Rerank results" if args.endpoint == "/v1/rerank"
        else "Text completion results" if args.endpoint == "/v1/completions"
        else "OCR results" if args.endpoint == "/v1/chat/completions" and args.workload == "ocr"
        else "Streaming results"
    )
    print(f"\n{title}")
    print("=" * len(title))
    print(f"  Model:        {args.model}")
    print(f"  Endpoint:     {endpoint_url(args.url, args.endpoint)}")
    print(f"  EPP profile:  {run['profile']}")
    print(f"  Scorer:       {run['scorer']}")
    print(f"  Output:       {', '.join(modalities)}")
    if args.workload == "audio":
        print("  Workload:     Audio-in chat (inline WAV and tools)")
        print(f"  Input audio:  {args.chat_audio['name']} ({args.chat_audio['duration_seconds']} s)")
        print(f"  Max tokens:   {args.max_tokens}")
    if args.endpoint == "/v1/chat/completions" and args.workload == "ocr":
        ocr_image = public_edit_image(args.ocr_image) or {}
        dimensions = ocr_image.get("dimensions")
        describe = f"{ocr_image.get('format')}, {ocr_image.get('bytes')} bytes"
        if dimensions:
            describe += f", {dimensions[0]}x{dimensions[1]} px"
        print("  Workload:     OCR (inline image + extraction prompt)")
        print(f"  Input image:  {ocr_image.get('name')} ({describe}, sha256 {ocr_image.get('sha256', '')[:12]}…)")
        print(f"  Max tokens:   {args.max_tokens}")
    if args.endpoint == "/v1/images/edits":
        edit_image = public_edit_image(args.edit_image) or {}
        dimensions = edit_image.get("dimensions")
        describe = f"{edit_image.get('format')}, {edit_image.get('bytes')} bytes"
        if dimensions:
            describe += f", {dimensions[0]}x{dimensions[1]} px"
        print(f"  Input image:  {edit_image.get('name')} ({describe}, sha256 {edit_image.get('sha256', '')[:12]}…)")
    if args.endpoint in TRANSCRIPTION_ENDPOINTS:
        audio = {key: value for key, value in (args.transcribe_audio or {}).items() if key != "data"}
        describe = f"{audio.get('format') or 'unknown format'}, {audio.get('bytes')} bytes"
        if audio.get("duration_seconds") is not None:
            describe += f", {audio['duration_seconds']} s"
        language = f", language {args.language}" if args.language else ""
        print(f"  Input audio:  {audio.get('name')} ({describe}, sha256 {audio.get('sha256', '')[:12]}…{language})")
    print(f"  Requests:     {iterations} total, up to {run['concurrency']} concurrent")
    if args.endpoint in IMAGE_ENDPOINTS:
        print(
            f"  Responses:    {run['validated_responses']} content-verified, "
            f"{run['unverified_responses']} unverified, "
            f"{len(failures)} failed, {len(missing)} missing requested output"
        )
    elif args.endpoint in TRANSCRIPTION_ENDPOINTS:
        noun = stt_noun(args.endpoint).lower()
        print(
            f"  Responses:    {len(valid)} with {noun} text, "
            f"{run['empty_transcripts']} empty {noun}, "
            f"{len(failures)} failed, {len(missing)} missing requested output"
        )
    elif args.endpoint == "/v1/audio/speech/batch":
        print(
            f"  Responses:    {len(valid)} valid batches, "
            f"{run.get('partial_batches', 0)} partial, "
            f"{len(failures)} failed, {len(missing)} missing requested output"
        )
    else:
        print(f"  Responses:    {len(valid)} valid, {len(failures)} failed, {len(missing)} missing requested output")
    print(f"  Duration:     {run['duration_seconds']:.2f} s  ({iterations / run['duration_seconds']:.2f} requests/s)")

    latency_title = (
        "Latency (content-verified responses)" if args.endpoint in IMAGE_ENDPOINTS
        else f"Latency (nonempty {stt_noun(args.endpoint).lower()}s)" if args.endpoint in TRANSCRIPTION_ENDPOINTS
        else "Latency (valid responses)"
    )
    print_section(latency_title)
    if args.endpoint in TRANSCRIPTION_ENDPOINTS and args.transcription_stream:
        noun = stt_noun(args.endpoint)
        print_latency_table([
            (f"First {noun.lower()} text", samples["ttft_ms"], "ms"),
            (f"{noun} chunk gap", samples["text_gap_ms"], "ms"),
            ("End-to-end", samples["e2e_ms"], "ms"),
        ])
        if run["empty_transcripts"]:
            print(f"  {run['empty_transcripts']} empty {noun.lower()}(s) excluded from latency.")
    elif args.endpoint in ("/v1/embeddings", "/v1/rerank") + IMAGE_ENDPOINTS + TRANSCRIPTION_ENDPOINTS + ("/v1/audio/speech/batch",):
        print_latency_table([("End-to-end", samples["e2e_ms"], "ms")])
        if args.endpoint == "/v1/audio/speech/batch" and run.get("partial_batches"):
            print(
                f"  {run['partial_batches']} partial batch(es) are excluded from latency "
                "and rankings; the items were not all generated and validated, so "
                "the batch did less work and must not look fast."
            )
        if args.endpoint in IMAGE_ENDPOINTS and run["unverified_responses"]:
            print(
                f"  {run['unverified_responses']} response(s) with unverified content "
                "(url or non-PNG base64) are excluded from latency and rankings."
            )
        if args.endpoint in TRANSCRIPTION_ENDPOINTS and run["empty_transcripts"]:
            noun = stt_noun(args.endpoint).lower()
            print(
                f"  {run['empty_transcripts']} empty {noun}(s) are excluded from latency "
                "and rankings; empty can be legitimate for silence, but a failed "
                f"{noun} should not look fast."
            )
    elif args.endpoint == "/v1/audio/speech":
        if args.speech_stream:
            print_latency_table([
                ("TTFA (first audio event)", samples["ttfa_ms"], "ms"),
                ("Audio chunk gap", samples["audio_gap_ms"], "ms"),
                ("End-to-end", samples["e2e_ms"], "ms"),
            ])
        else:
            print_latency_table([
                ("End-to-end", samples["e2e_ms"], "ms"),
            ])
    elif args.endpoint == "/v1/completions":
        # TTFO equals TTFT for completions (no reasoning split) and is not
        # displayed; TTFA and audio gaps do not apply to this endpoint.
        print_latency_table([
            ("TTFT (first text)", samples["ttft_ms"], "ms"),
            ("Text TPOT estimate", samples["tpot_estimate_ms"], "ms/token"),
            ("Text chunk gap (ITL proxy)", samples["text_gap_ms"], "ms"),
            ("End-to-end", samples["e2e_ms"], "ms"),
        ])
    else:
        print_latency_table([
            ("TTFT (first text/reasoning)", samples["ttft_ms"], "ms"),
            ("TTFO (first visible text)", samples["ttfo_ms"], "ms"),
            ("TTFA (first audio data)", samples["ttfa_ms"], "ms"),
            ("Text TPOT estimate", samples["tpot_estimate_ms"], "ms/token"),
            ("Text chunk gap (ITL proxy)", samples["text_gap_ms"], "ms"),
            ("Audio chunk gap", samples["audio_gap_ms"], "ms"),
            ("End-to-end", samples["e2e_ms"], "ms"),
        ])

    print_section("Routing (all requests)")
    print(f"  {'Pod':<59} {'Count':>6} {'Share':>7}")
    print("  " + "-" * 74)
    for pod, count in sorted(counts.items()):
        print(f"  {pod:<59} {count:>6} {count / iterations:>6.1%}")

    if "epp_scores" in run:
        print_section("EPP scoring")
        print_score_summary(run["epp_scores"])

    if "session_replay" in run:
        print_section("Session replay")
        print_session_summary(run["session_replay"])

    if len(counts) > 1:
        pod_title = (
            "Latency by pod (content-verified responses)" if args.endpoint in IMAGE_ENDPOINTS
            else f"Latency by pod (nonempty {stt_noun(args.endpoint).lower()}s)" if args.endpoint in TRANSCRIPTION_ENDPOINTS
            else "Latency by pod (valid responses)"
        )
        print_section(pod_title)
        for pod in sorted(counts):
            pod_results = [r for r in valid if (r["pod"] or "unknown") == pod]
            if not pod_results:
                continue
            print(f"  {pod}")
            if args.endpoint in TRANSCRIPTION_ENDPOINTS and args.transcription_stream:
                print_latency_table([
                    (f"First {stt_noun(args.endpoint).lower()} text", [r["ttft_ms"] for r in pod_results if r["ttft_ms"] is not None], "ms"),
                    ("End-to-end", [r["e2e_ms"] for r in pod_results], "ms"),
                ])
            elif args.endpoint in ("/v1/embeddings", "/v1/rerank") + IMAGE_ENDPOINTS + TRANSCRIPTION_ENDPOINTS + ("/v1/audio/speech/batch",):
                print_latency_table([("End-to-end", [r["e2e_ms"] for r in pod_results], "ms")])
            elif args.endpoint == "/v1/audio/speech":
                if args.speech_stream:
                    print_latency_table([
                        ("TTFA", [r["ttfa_ms"] for r in pod_results if r["ttfa_ms"] is not None], "ms"),
                        ("End-to-end", [r["e2e_ms"] for r in pod_results], "ms"),
                    ])
                else:
                    print_latency_table([("End-to-end", [r["e2e_ms"] for r in pod_results], "ms")])
            else:
                print_latency_table([
                    ("TTFT", [r["ttft_ms"] for r in pod_results if r["ttft_ms"] is not None], "ms"),
                    ("End-to-end", [r["e2e_ms"] for r in pod_results], "ms"),
                ])
            print()

    print_issues(run)
    print_section("Notes")
    if args.endpoint == "/v1/embeddings":
        print("  Embeddings are non-streaming; latency covers the complete response.")
    elif args.endpoint == "/v1/rerank":
        print("  Rerank is non-streaming; latency covers the complete response.")
        print("  Validation is shape-level: one result per submitted document, unique")
        print("  in-range indices, finite relevance scores. Ranking quality is not")
        print("  judged. top_n is omitted, so the server ranks every document; the")
        print("  effective query and document lists are recorded with the run.")
        print("  All requests reuse the same query and documents; server-side caching")
        print("  may warm up across requests. Use a larger fixed corpus for live")
        print("  scorer comparisons so requests overlap long enough to observe load")
        print("  differences.")
    elif args.endpoint == "/v1/audio/speech/batch":
        print("  Batch speech is one JSON request carrying the whole item list; every")
        print("  request sends the same ordered batch (the prompt sequence is the item")
        print("  list, at most 32 items — the upstream default cap). End-to-end covers")
        print("  receiving and validating the complete response: one number for the")
        print("  whole batch, with the items generated concurrently server-side.")
        print("  Partial batches (some items failed or unvalidated) stay in routing")
        print("  counts but are excluded from latency and rankings; audio content")
        print("  itself is never judged.")
    elif args.endpoint in TRANSCRIPTION_ENDPOINTS:
        noun = stt_noun(args.endpoint)
        print(f"  {noun} output is " + ("streaming" if args.transcription_stream else "non-streaming") + "; latency covers the HTTP request")
        print("  (including the multipart upload) and response validation, but not local")
        print("  multipart construction.")
        if args.transcription_stream:
            print("  First text and chunk gaps are client-observed; input is a complete file, not live audio.")
        print("  The prompt is an optional hint and is sent only when explicitly")
        print("  provided. The input audio is described by a header check only (format label")
        print("  and WAV duration when parseable); unrecognized formats are sent as-is.")
        print("  All requests reuse the same input audio; server-side caching of that input")
        print("  may warm up across requests.")
        if args.endpoint == "/v1/audio/translations":
            print("  Translations take no language field (target is English); a non-English")
            print("  clip is the honest smoke test for the deployed model.")
    elif args.endpoint == "/v1/images/edits":
        print("  Image edits are non-streaming; end-to-end latency covers the HTTP request")
        print("  (including the multipart upload) and response validation, but not local")
        print("  multipart construction.")
        print("  Content verification checks the PNG signature and parses the IHDR header;")
        print("  it does not prove an image is complete or decodable. The input image is")
        print("  checked the same way (header check only).")
        print("  All edit requests reuse the same input image; server-side caching of that")
        print("  input may warm up across requests.")
    elif args.endpoint == "/v1/images/generations":
        print("  Image generation is non-streaming; end-to-end latency covers the complete")
        print("  response including base64 decoding and the signature/header check.")
        print("  Content verification checks the PNG signature and parses the IHDR header;")
        print("  it does not prove the image is complete or decodable.")
    elif args.endpoint == "/v1/audio/speech":
        print("  Speech output is " + ("streaming" if args.speech_stream else "non-streaming") + "; latency covers the HTTP request and response validation.")
        if args.speech_stream:
            print("  TTFA and audio chunk gaps are client-observed from streamed SSE events.")
            print("  Audio chunk gaps are a streaming proxy, not token-level ITL.")
        else:
            print("  The response is a complete audio body; TTFA and audio chunk gaps do not")
            print("  apply (no incremental delivery). A nonempty audio body by Content-Type")
            print("  or signature is required; audio content itself is never judged.")
    elif args.endpoint == "/v1/completions":
        print("  Text completions are streaming; TTFT and text chunk gaps are client-observed.")
        print("  Text chunk gaps approximate ITL; TPOT is an estimate because streamed chunks")
        print("  may contain multiple tokens (server usage when present, else the optional")
        print("  --tokenizer, else unavailable). The max_tokens cap is sent with every request")
        print("  and recorded with the run.")
    elif args.endpoint == "/v1/chat/completions" and args.workload == "ocr":
        print("  OCR is a chat-completions workload: one inline image plus an extraction")
        print("  prompt per request. TTFT and TTFO are client-observed; TTFO marks the first")
        print("  visible answer text, and a response with reasoning but no visible answer")
        print("  fails. TPOT is an estimate (server usage when present, else the optional")
        print("  --tokenizer). The max_tokens cap is sent with every request and recorded.")
        print("  All requests reuse the same input image; server-side caching of that input")
        print("  may warm up across requests.")
    else:
        print("  TTFT, TTFO and TTFA are client-observed. Text chunk gaps approximate ITL.")
        print("  Text TPOT is an estimate because streamed chunks may contain multiple tokens.")
    if len(valid) < 100:
        print("  P99 with fewer than 100 valid requests is a rough tail indicator.")
    if args.debug:
        print_debug_results(results, iterations, args.endpoint)


def print_issues(run):
    failures = run["_failures"]
    missing = run["_missing"]
    if not failures and not missing:
        return
    print_section("Issues")
    reasons = Counter((r["error"] or "unknown error").replace("\n", " ")[:120] for r in failures)
    for reason, count in reasons.most_common(5):
        print(f"  {count} failed: {reason}")
    if len(reasons) > 5:
        print(f"  {len(reasons) - 5} more failure types; use --debug or --output-json for details")
    missing_counts = Counter(", ".join(r["missing_modalities"]) for r in missing)
    for modalities_missing, count in missing_counts.most_common():
        print(f"  {count} missing: {modalities_missing}")


def suite_value(run, metric, statistic):
    value = run["metrics"][metric][statistic]
    return "n/a" if value is None else f"{value:.1f}"


def print_suite_report(runs, args, modalities):
    print("\nProfile suite results")
    print("=====================")
    print(f"  Model:     {args.model}")
    print(f"  Endpoint:  {endpoint_url(args.url, args.endpoint)}")
    print(f"  Output:    {', '.join(modalities)}")
    if args.endpoint == "/v1/chat/completions" and args.workload == "ocr":
        print("  Workload:  OCR (inline image + extraction prompt)")
    print(f"  Runs:      {len(runs)} across {len(set(r['profile'] for r in runs))} profiles")
    for number, run in enumerate(runs, 1):
        print(f"\n  {number}. {run['profile']}  [{run['scorer']}]")
        valid_note = (
            f"valid {run['valid_responses']}/{run['iterations']}"
            + (f" ({run['unverified_responses']} unverified)" if "unverified_responses" in run else "")
            + (f" ({run['empty_transcripts']} empty)" if "empty_transcripts" in run else "")
            + (f" ({run['partial_batches']} partial)" if "partial_batches" in run else "")
        )
        print(
            f"     Load {run['iterations']} requests x {run['concurrency']} concurrent  |  "
            f"{valid_note}  |  "
            f"failed {run['failed_responses']}  |  {run['duration_seconds']:.1f} s"
        )
        if args.endpoint in ("/v1/embeddings", "/v1/rerank") + IMAGE_ENDPOINTS + TRANSCRIPTION_ENDPOINTS + ("/v1/audio/speech/batch",):
            if args.endpoint in TRANSCRIPTION_ENDPOINTS and args.transcription_stream:
                print(f"     First {stt_noun(args.endpoint).lower()} p50/p99 {suite_value(run, 'ttft_ms', 'p50')}/{suite_value(run, 'ttft_ms', 'p99')} ms")
            print(f"     E2E p50/p99 {suite_value(run, 'e2e_ms', 'p50')}/{suite_value(run, 'e2e_ms', 'p99')} ms")
        elif args.endpoint == "/v1/audio/speech":
            if args.speech_stream:
                print(
                    f"     TTFA p50/p99 {suite_value(run, 'ttfa_ms', 'p50')}/{suite_value(run, 'ttfa_ms', 'p99')} ms  |  "
                    f"audio gap p50/p99 {suite_value(run, 'audio_gap_ms', 'p50')}/{suite_value(run, 'audio_gap_ms', 'p99')} ms"
                )
            print(
                f"     E2E p50/p99 {suite_value(run, 'e2e_ms', 'p50')}/{suite_value(run, 'e2e_ms', 'p99')} ms"
            )
        elif args.endpoint == "/v1/completions":
            print(
                f"     TTFT p50/p99 {suite_value(run, 'ttft_ms', 'p50')}/{suite_value(run, 'ttft_ms', 'p99')} ms  |  "
                f"TPOT~ mean {suite_value(run, 'tpot_estimate_ms', 'mean')} ms/token"
            )
            print(
                f"     Text gap p50/p99 {suite_value(run, 'text_gap_ms', 'p50')}/{suite_value(run, 'text_gap_ms', 'p99')} ms  |  "
                f"E2E p50/p99 {suite_value(run, 'e2e_ms', 'p50')}/{suite_value(run, 'e2e_ms', 'p99')} ms"
            )
        else:
            print(
                f"     TTFT p50/p99 {suite_value(run, 'ttft_ms', 'p50')}/{suite_value(run, 'ttft_ms', 'p99')} ms  |  "
                f"TTFA p50/p99 {suite_value(run, 'ttfa_ms', 'p50')}/{suite_value(run, 'ttfa_ms', 'p99')} ms"
            )
            print(
                f"     TPOT~ mean {suite_value(run, 'tpot_estimate_ms', 'mean')} ms/token  |  "
                f"text gap p50/p99 {suite_value(run, 'text_gap_ms', 'p50')}/{suite_value(run, 'text_gap_ms', 'p99')} ms  |  "
                f"E2E p50/p99 {suite_value(run, 'e2e_ms', 'p50')}/{suite_value(run, 'e2e_ms', 'p99')} ms"
            )
        route = ", ".join(f"{pod}: {count}" for pod, count in sorted(run["routing"].items()))
        print(f"     Pods: {route}")
        if "epp_scores" in run:
            print_score_summary(run["epp_scores"])
        if "session_replay" in run:
            print_session_summary(run["session_replay"])
        if run["_failures"] or run["_missing"]:
            print(f"     Issues: use --debug or --output-json for request details")
    print_section("Notes")
    print("  Profiles run sequentially; requests within each run use the stated concurrency.")
    if args.endpoint == "/v1/embeddings":
        print("  Embeddings are non-streaming; latency covers the complete response.")
    elif args.endpoint == "/v1/rerank":
        print("  Rerank is non-streaming; latency covers the complete response. Validation")
        print("  is shape-level (one result per document, finite scores); ranking quality")
        print("  is not judged. The effective query and document lists are recorded.")
    elif args.endpoint == "/v1/audio/speech/batch":
        print("  Batch speech sends the same ordered item list with every request;")
        print("  end-to-end measures the complete response (all items generated")
        print("  concurrently server-side and validated). Partial batches are")
        print("  excluded from latency and rankings.")
    elif args.endpoint in TRANSCRIPTION_ENDPOINTS:
        noun = stt_noun(args.endpoint).lower()
        print(f"  {noun.capitalize()} output is " + ("streaming" if args.transcription_stream else "non-streaming") + f"; latency is reported only for responses with a")
        print(f"  nonempty {noun} (see the single-run report for details). All requests reuse")
        print("  the same input audio; server-side caching may warm up.")
        if args.transcription_stream:
            print(f"  First {noun} latency includes file upload; this is not live audio input.")
    elif args.endpoint == "/v1/images/edits":
        print("  Image edits are non-streaming; latency is reported only for responses with")
        print("  content-verified PNG output (see the single-run report for details). All edit")
        print("  requests reuse the same input image; server-side caching may warm up.")
    elif args.endpoint == "/v1/images/generations":
        print("  Image generation is non-streaming; latency is reported only for responses")
        print("  with content-verified PNG output (see the single-run report for details).")
    elif args.endpoint == "/v1/audio/speech":
        print("  Speech output is " + ("streaming" if args.speech_stream else "non-streaming") + "; latency covers the HTTP request and response validation.")
        if args.speech_stream:
            print("  TTFA and audio chunk gaps are client-observed from streamed SSE events.")
            print("  Audio chunk gaps are a streaming proxy, not token-level ITL.")
        else:
            print("  The response is a complete audio body; TTFA and audio chunk gaps do not")
            print("  apply (no incremental delivery). A nonempty audio body by Content-Type")
            print("  or signature is required; audio content itself is never judged.")
    elif args.endpoint == "/v1/completions":
        print("  Text completions are streaming; TTFT and text chunk gaps are client-observed,")
        print("  and TPOT is an estimate (server usage when present, else the optional")
        print("  --tokenizer). The max_tokens cap is pinned per run and recorded.")
    elif args.endpoint == "/v1/chat/completions" and args.workload == "ocr":
        print("  OCR is a chat-completions workload: one inline image plus an extraction")
        print("  prompt per request; a response with reasoning but no visible answer fails.")
        print("  The max_tokens cap is pinned per run and recorded. All requests reuse the")
        print("  same input image; server-side caching may warm up across requests.")
    else:
        print("  TTFT and TTFA are client-observed; text gaps approximate ITL; TPOT is an estimate.")
    print("  P99 from fewer than 100 valid requests is a rough tail indicator.")
    if args.debug:
        for run in runs:
            print(f"\n{run['profile']} ({run['iterations']}x{run['concurrency']})")
            print_debug_results(run["results"], run["iterations"], args.endpoint)


def serializable_run(run):
    return {key: value for key, value in run.items() if not key.startswith("_")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://10.6.62.51:31670")
    parser.add_argument(
        "--endpoint",
        choices=ENDPOINTS,
        default="/v1/chat/completions",
        help="OpenAI-compatible API endpoint (default: /v1/chat/completions).",
    )
    parser.add_argument("--model", default="qwen3-omni")
    parser.add_argument("--prompt", help="Request prompt; a sensible default per endpoint is applied when omitted. For /v1/audio/transcriptions the prompt is an optional recognition hint and is never defaulted.")
    parser.add_argument("--prompts-file", type=Path, help="One prompt per nonempty line; cycles through them.")
    parser.add_argument("--documents-file", type=Path, help="Rerank documents, one per nonempty line (default: three short built-in documents). Sent with every request; the effective list is recorded with the run. Use a larger fixed corpus for live scorer comparisons.")
    parser.add_argument("--workload", choices=("chat", "ocr", "audio"), default="chat", help="Chat-completions workload: plain chat, inline OCR, or inline WAV with function tools.")
    parser.add_argument("--modalities", default=None, help="Chat-completions output: text, audio, or text,audio (default). Applies to the plain chat workload only; OCR requests text output.")
    parser.add_argument("--voice", help="Optional audio voice passed to the API.")
    parser.add_argument("--audio-format", help="Optional audio format passed to the API.")
    parser.add_argument("--size", help="Optional image size for image endpoints (e.g. 1024x1024). Omitted means the server default, which may vary between servers.")
    parser.add_argument("--image", type=Path, help="Path to the input image for /v1/images/edits and OCR chat runs (required for both). The same image is sent with every request.")
    parser.add_argument("--audio", type=Path, help="Path to the input audio file for /v1/audio/transcriptions and /v1/audio/translations (required for both). The same audio is sent with every request.")
    parser.add_argument("--language", help="Optional language for /v1/audio/transcriptions (e.g. en); omitted means the model default, often auto-detection. Supported by this tool only for transcriptions: vLLM's translations API accepts language extensions, but the tool omits them for its Whisper-to-English workload.")
    parser.add_argument("--transcription-stream", action="store_true", help="Request streaming output for a complete uploaded speech-to-text file (/v1/audio/transcriptions or /v1/audio/translations).")
    parser.add_argument("--speech-stream", dest="speech_stream", action=argparse.BooleanOptionalAction, default=True,
                        help="Delivery mode for /v1/audio/speech: streaming SSE (default) or a complete audio response body with --no-speech-stream.")
    parser.add_argument("--no-usage", action="store_true", help="Omit stream_options.include_usage.")
    parser.add_argument("--max-tokens", type=int, metavar="N", help="Output token cap for /v1/completions and OCR chat requests (default: 64 for both). Sent with every request and recorded with the run; the router can read it for output-load accounting.")
    parser.add_argument("--iterations", "-n", type=int, default=10, help="Total requests for a single run or default suite run.")
    parser.add_argument("--concurrency", "-c", type=int, default=1, help="Maximum simultaneous requests per run.")
    parser.add_argument("--session-length", type=int, default=0, metavar="N", help="Group requests into sessions of up to N requests (N >= 2); replay each session's token. Requests within a session are sequential; --concurrency limits concurrent sessions. Default: independent requests.")
    parser.add_argument("--session-header", default="x-session-token", help="Request/response header used for token replay (default: x-session-token).")
    parser.add_argument("--run", action="append", default=[], metavar="NxC", help="Run setting, e.g. 10x1; repeat to benchmark each selected profile at several loads.")
    parser.add_argument("--suite", action="store_true", help="Run every profile in the built-in profile/scorer map.")
    parser.add_argument("--profiles", help="Comma-separated subset of built-in profiles to run.")
    parser.add_argument("--suite-file", type=Path, help="JSON plan assigning runs to individual profiles.")
    parser.add_argument("--list-profiles", action="store_true", help="Show built-in profile/scorer map and exit.")
    parser.add_argument("--timeout", type=float, default=600, help="Socket timeout in seconds.")
    parser.add_argument("--api-key")
    parser.add_argument("--profile", help="EPP scheduling profile for a single-profile run; 'default' sends no selection header.")
    parser.add_argument("--profile-header", default=DEFAULT_PROFILE_HEADER,
                        help="Request header used to select named EPP profiles (default: %(default)s).")
    parser.add_argument("--tools-file", type=Path, help="JSON array of function tools for audio-in chat.")
    parser.add_argument("--tokenizer", help="Tokenizer name or local model directory.")
    parser.add_argument("--namespace", default="vllm-omni-validation")
    parser.add_argument("--gateway-name", default="inference-gateway")
    parser.add_argument("--gateway-pod", action="append", help="Gateway pod name; repeat for multiple pods.")
    parser.add_argument("--gateway-container", default="istio-proxy")
    parser.add_argument("--gateway-wait", type=float, default=10, help="Seconds to wait for access logs.")
    parser.add_argument("--epp-scores", action="store_true", help="Collect EPP raw scores and weighted totals; EPP needs JSON logging and --v=4. Requires PyYAML for weights. Use --debug for per-request tables.")
    parser.add_argument("--epp-deployment", default="endpoint-picker-epp", help="Deployment whose EPP logs and configuration are read.")
    parser.add_argument("--epp-container", default="epp", help="EPP container name.")
    parser.add_argument("--epp-configmap", help="Override the plugin ConfigMap name (otherwise discovered from the EPP Deployment).")
    parser.add_argument("--epp-config-key", help="Override the plugin ConfigMap data key (otherwise discovered from --config-file).")
    parser.add_argument("--epp-wait", type=float, default=5, help="Seconds to wait for missing EPP score records after requests and Gateway lookup finish.")
    parser.add_argument("--no-backend-lookup", action="store_true", help="Skip pod/Gateway backend lookup. --epp-scores still reads EPP resources and logs.")
    parser.add_argument("--output-json", type=Path, help="Save per-request results and run summaries as JSON.")
    parser.add_argument("--debug", action="store_true", help="Show details for every request.")
    args = parser.parse_args()
    if args.list_profiles:
        print("Available EPP profiles (built-in map):")
        for profile, scorer in PROFILE_SCORERS.items():
            print(f"  {profile:<31} {scorer}")
        return
    if args.endpoint == "/v1/chat/completions" and args.workload != "audio" and not args.tokenizer:
        parser.error("--tokenizer is required for chat-completions runs")
    if args.iterations < 1 or args.concurrency < 1 or args.timeout <= 0 or args.gateway_wait < 0:
        parser.error("iterations and concurrency must be positive; timeout must be positive; gateway-wait cannot be negative")
    if not math.isfinite(args.epp_wait) or args.epp_wait < 0:
        parser.error("--epp-wait must be finite and nonnegative")
    if args.session_length < 0 or args.session_length == 1:
        parser.error("--session-length must be 0 (disabled) or at least 2")
    try:
        validate_headers(args.profile_header, args.session_header, bool(args.session_length))
    except ValueError as error:
        parser.error(str(error))
    if args.profile is not None and (not args.profile.strip() or "\r" in args.profile or "\n" in args.profile):
        parser.error("--profile must be a nonempty profile name without line breaks")
    plan, suite_mode = suite_plan(args, parser)
    if args.workload != "chat" and args.endpoint != "/v1/chat/completions":
        parser.error("--workload applies only to /v1/chat/completions runs")
    ocr_chat = args.workload == "ocr"
    audio_chat = args.workload == "audio"
    if args.size and args.endpoint not in IMAGE_ENDPOINTS:
        parser.error("--size applies only to image-generation and image-edit runs")
    if args.image and args.endpoint != "/v1/images/edits" and not ocr_chat:
        parser.error("--image applies only to /v1/images/edits and OCR chat runs")
    if args.endpoint == "/v1/images/edits" and not args.image:
        parser.error("--image is required for /v1/images/edits runs")
    if ocr_chat and not args.image:
        parser.error("--image is required for OCR chat runs")
    if args.tools_file and not audio_chat:
        parser.error("--tools-file applies only to audio-in chat")
    if audio_chat and not args.audio:
        parser.error("--audio is required for audio-in chat")
    if args.audio and args.endpoint not in TRANSCRIPTION_ENDPOINTS and not audio_chat:
        parser.error("--audio applies only to transcription, translation and audio-in chat runs")
    if args.endpoint in TRANSCRIPTION_ENDPOINTS and not args.audio:
        parser.error(f"--audio is required for {args.endpoint} runs")
    if args.language and args.endpoint != "/v1/audio/transcriptions":
        parser.error("--language is supported by this tool only for /v1/audio/transcriptions runs")
    if args.transcription_stream and args.endpoint not in TRANSCRIPTION_ENDPOINTS:
        parser.error("--transcription-stream applies only to /v1/audio/transcriptions and /v1/audio/translations runs")
    if not args.speech_stream and args.endpoint != "/v1/audio/speech":
        parser.error("--no-speech-stream applies only to /v1/audio/speech runs")
    if args.documents_file and args.endpoint != "/v1/rerank":
        parser.error("--documents-file applies only to /v1/rerank runs")
    if args.max_tokens is not None and args.endpoint != "/v1/completions" and not (ocr_chat or audio_chat):
        parser.error("--max-tokens applies only to /v1/completions, OCR and audio-in chat runs")
    if args.max_tokens is not None and args.max_tokens < 1:
        parser.error("--max-tokens must be a positive integer")
    if args.endpoint == "/v1/completions" and (args.voice or args.audio_format):
        parser.error("--voice and --audio-format do not apply to /v1/completions runs")
    if (ocr_chat or audio_chat) and (args.voice or args.audio_format or args.modalities is not None):
        parser.error("--voice, --audio-format and --modalities apply to the plain chat workload only")
    if args.endpoint == "/v1/completions" and args.max_tokens is None:
        args.max_tokens = COMPLETIONS_MAX_TOKENS
    if ocr_chat and args.max_tokens is None:
        args.max_tokens = OCR_MAX_TOKENS
    if audio_chat:
        try:
            data = args.audio.read_bytes()
            args.chat_audio = inspect_chat_audio(data, args.audio.name)
            args.chat_audio["data"] = data
            args.chat_tools = load_chat_tools(args.tools_file)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if args.max_tokens is None:
            args.max_tokens = AUDIO_CHAT_MAX_TOKENS
    args.edit_image = load_edit_image(args.image) if args.endpoint == "/v1/images/edits" else None
    args.ocr_image = load_edit_image(args.image) if ocr_chat else None
    args.transcribe_audio = (
        load_transcribe_audio(args.audio) if args.endpoint in TRANSCRIPTION_ENDPOINTS else None
    )
    # The endpoint's default prompt applies when none was given, except for
    # the speech-to-text endpoints, where a prompt is an optional
    # recognition/translation hint that is never defaulted. The OCR workload
    # has its own extraction default.
    if args.prompt is None:
        if audio_chat:
            args.prompt = AUDIO_CHAT_PROMPT_DEFAULT
        else:
            args.prompt = OCR_PROMPT_DEFAULT if ocr_chat else PROMPT_DEFAULTS.get(args.endpoint)
    if args.endpoint == "/v1/embeddings":
        modalities = ["embedding"]
    elif args.endpoint in IMAGE_ENDPOINTS:
        modalities = ["image"]
    elif args.endpoint in TRANSCRIPTION_ENDPOINTS:
        modalities = ["transcription"]
    elif args.endpoint == "/v1/audio/speech":
        modalities = ["audio"]
    elif args.endpoint == "/v1/audio/speech/batch":
        modalities = ["audio"]
    elif args.endpoint == "/v1/completions":
        modalities = ["text"]
    elif args.endpoint == "/v1/rerank":
        modalities = ["rerank"]
    elif ocr_chat or audio_chat:
        modalities = ["text"]
    else:
        modalities = [part.strip() for part in (args.modalities or "text,audio").split(",")]
        if not modalities or len(set(modalities)) != len(modalities) or any(
            part not in {"text", "audio"} for part in modalities
        ):
            parser.error("--modalities must be text, audio, or text,audio")
    prompts = [args.prompt]
    if args.prompts_file:
        try:
            prompts = [line.strip() for line in args.prompts_file.read_text().splitlines() if line.strip()]
        except OSError as error:
            parser.error(f"cannot read --prompts-file: {error}")
        if not prompts:
            parser.error("--prompts-file has no nonempty lines")

    # Batch speech: the prompt sequence is the item list. The tool caps it
    # at 32 items, the upstream default limit (tts_batch_max_items).
    if args.endpoint == "/v1/audio/speech/batch" and not 1 <= len(prompts) <= 32:
        parser.error(
            f"/v1/audio/speech/batch sends 1-32 items per request (the upstream "
            f"default cap); the prompt sequence has {len(prompts)}"
        )

    # Rerank documents: the effective list (file or built-in default) is
    # pinned per run and recorded, because document count and length dominate
    # request cost.
    args.rerank_documents = None
    if args.endpoint == "/v1/rerank":
        if args.documents_file:
            try:
                documents = [line.strip() for line in args.documents_file.read_text().splitlines() if line.strip()]
            except OSError as error:
                parser.error(f"cannot read --documents-file: {error}")
            if not documents:
                parser.error("--documents-file has no nonempty lines")
        else:
            documents = list(RERANK_DOCUMENTS_DEFAULT)
        args.rerank_documents = documents

    tokenizer = None
    # Chat runs require the tokenizer for the TPOT estimate; completions runs
    # accept it as an optional fallback when the server reports no usage.
    if args.tokenizer and args.endpoint in ("/v1/chat/completions", "/v1/completions"):
        try:
            from transformers import AutoTokenizer
        except ImportError as error:
            raise SystemExit("Install transformers in the venv first.") from error
        tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, trust_remote_code=True)

    runs = []
    for profile, scorer, settings in plan:
        for iterations, concurrency in settings:
            runs.append(collect_run(args, tokenizer, modalities, prompts,
                                    profile, scorer, iterations, concurrency))
    if suite_mode:
        print_suite_report(runs, args, modalities)
    else:
        print_run_report(runs[0], args, modalities)
    if args.output_json:
        if suite_mode:
            payload = {
                "image_size": args.size or None if args.endpoint in IMAGE_ENDPOINTS else None,
                "edit_image": public_edit_image(args.edit_image),
                "transcribe_audio": public_edit_image(args.transcribe_audio),
                "language": args.language if args.endpoint == "/v1/audio/transcriptions" else None,
                "runs": [serializable_run(run) for run in runs],
            }
        else:
            payload = serializable_run(runs[0])
        # Workload provenance, written once for every export (single run or
        # suite), in the fields the store and Compare already read: model,
        # endpoint, modalities and the effective prompt sequence. Without
        # these, an imported single-run chat or embeddings report carries no
        # route (Compare falls back to the chat caveats) and no prompt
        # provenance. An explicitly empty prompt is preserved for JSON
        # endpoints (--prompt "" is sent as-is); multipart endpoints omit
        # the prompt field entirely when it is empty, so it exports as no
        # prompt at all.
        if args.endpoint in TRANSCRIPTION_ENDPOINTS or args.endpoint == "/v1/images/edits":
            effective_prompts = [prompt for prompt in prompts if prompt]
        else:
            effective_prompts = [prompt for prompt in prompts if prompt is not None]
        payload.update({
            "model": args.model,
            "endpoint": endpoint_url(args.url, args.endpoint),
            "modalities": modalities,
            "prompts": effective_prompts,
            "profile_header": args.profile_header if any(r["profile"] != "default" for r in runs) else None,
        })
        if args.endpoint in IMAGE_ENDPOINTS:
            payload.update({
                "image_size": args.size or None,
                "edit_image": public_edit_image(args.edit_image),
            })
        if args.endpoint in TRANSCRIPTION_ENDPOINTS:
            payload.update({
                "transcribe_audio": public_edit_image(args.transcribe_audio),
                "language": args.language if args.endpoint == "/v1/audio/transcriptions" else None,
                "transcription_hints": effective_prompts,
                "transcription_stream": args.transcription_stream,
            })
        if args.endpoint == "/v1/audio/speech/batch":
            # Batch-level settings, so imported CLI reports carry the same
            # provenance as dashboard runs and Compare can check them.
            payload.update({
                "voice": args.voice or "vivian",
                "response_format": args.audio_format or "pcm",
            })
        if args.endpoint == "/v1/audio/speech":
            # Delivery mode, voice and format, so imported CLI reports carry
            # the same provenance as dashboard runs and Compare can check
            # them. Voice and format are pinned and recorded (matching batch
            # speech), never a silent server default.
            payload.update({
                "speech_stream": args.speech_stream,
                "voice": args.voice or "vivian",
                "response_format": args.audio_format or "pcm",
            })
        if args.endpoint == "/v1/completions":
            # Token cap, so imported CLI reports carry the same workload
            # provenance as dashboard runs and Compare can check them.
            payload.update({
                "max_tokens": args.max_tokens,
            })
        if args.endpoint == "/v1/rerank":
            # Ordered document list, so imported CLI reports carry the same
            # workload provenance as dashboard runs and Compare can check
            # them.
            payload.update({
                "rerank_documents": args.rerank_documents,
            })
        if ocr_chat:
            # OCR workload provenance: workload, input image and token cap.
            payload.update({
                "workload": "ocr",
                "ocr_image": public_edit_image(args.ocr_image),
                "max_tokens": args.max_tokens,
            })
        if audio_chat:
            payload.update({
                "workload": "audio",
                "chat_audio": {key: value for key, value in args.chat_audio.items() if key != "data"},
                "chat_tools": args.chat_tools,
                "max_tokens": args.max_tokens,
            })
        args.output_json.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"\nSaved detailed JSON: {args.output_json}")


if __name__ == "__main__":
    main()
