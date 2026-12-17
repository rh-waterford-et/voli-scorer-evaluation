"""Run parameters and stream_metrics.py command construction.

The dashboard always invokes scripts/stream_metrics.py once per selected
profile, using single-profile mode (--profile NAME). That mode accepts any
profile name -- including profiles discovered from the live EPP ConfigMap
that are not in the script's built-in PROFILE_SCORERS map -- and repeated
--run flags still produce a suite-shaped JSON document when there is more
than one load setting.
"""

import sys
from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, Field, StringConstraints, model_validator

from paths import SCRIPTS_DIR

sys.path.insert(0, str(SCRIPTS_DIR))

from request_headers import DEFAULT_PROFILE_HEADER, validate_headers

ENDPOINTS = ("/v1/chat/completions", "/v1/completions", "/v1/audio/speech", "/v1/audio/speech/batch", "/v1/embeddings", "/v1/images/generations", "/v1/images/edits", "/v1/audio/transcriptions", "/v1/audio/translations", "/v1/rerank")


TrimmedStr = Annotated[str, StringConstraints(strip_whitespace=True)]


class LoadSetting(BaseModel):
    """One load level: N total requests with at most C in flight."""

    iterations: int = Field(default=10, ge=1, le=100_000)
    concurrency: int = Field(default=1, ge=1, le=1_000)


class RunParams(BaseModel):
    """Benchmark parameters; mirrors the stream_metrics.py flags we expose."""

    endpoint: Literal["/v1/chat/completions", "/v1/completions", "/v1/audio/speech", "/v1/audio/speech/batch", "/v1/embeddings", "/v1/images/generations", "/v1/images/edits", "/v1/audio/transcriptions", "/v1/audio/translations", "/v1/rerank"] = "/v1/audio/speech"
    model: TrimmedStr = Field(default="qwen3-tts", min_length=1)
    url: TrimmedStr = Field(default="http://10.6.62.51:31670", min_length=1)
    # Required: the caller picks profiles explicitly. "default" is a valid
    # choice (it sends no selection header), but it is never implied.
    profiles: list[str] = Field(min_length=1)
    profile_header: TrimmedStr = DEFAULT_PROFILE_HEADER
    runs: list[LoadSetting] = Field(default_factory=lambda: [LoadSetting()], min_length=1)

    prompt: Optional[str] = None
    prompts_text: Optional[str] = None  # multi-line; each nonempty line is one prompt
    # Rerank documents, multi-line; each nonempty line is one document. Empty
    # means the script's built-in default set.
    documents_text: Optional[str] = None
    # Chat workloads use either text alone, an inline OCR image, or an inline WAV with tools.
    workload: Optional[Literal["chat", "ocr", "audio"]] = None
    modalities: str = "text,audio"  # plain chat-completions output only
    voice: Optional[TrimmedStr] = None
    audio_format: Optional[TrimmedStr] = None
    image_size: Optional[TrimmedStr] = None  # image endpoints; None = server default
    language: Optional[TrimmedStr] = None  # /v1/audio/transcriptions only; translations take none
    transcription_stream: bool = False
    # /v1/audio/speech delivery mode: True = streaming SSE (the tool's
    # default), False = complete audio response body.
    speech_stream: bool = True
    # Output cap for completions and inline chat workloads; None = the script's
    # pinned default. Always sent and recorded, never a silent server default.
    max_tokens: Optional[int] = Field(default=None, ge=1)
    # Server-side path to the uploaded run input file (image edit, OCR chat
    # image, or transcription audio; set by the backend when a run is created
    # with an upload; not a user-facing form field).
    input_file: Optional[str] = None
    # Uploaded-input metadata kept with the run for Compare confounders:
    # {name, bytes, sha256, format?, dimensions?/duration_seconds?}
    input_info: Optional[dict] = None
    tokenizer: Optional[TrimmedStr] = None  # required for plain and OCR chat
    api_key: Optional[str] = None

    session_length: int = Field(default=0, ge=0)  # 0 disables; >= 2 groups sessions
    session_header: TrimmedStr = "x-session-token"

    epp_scores: bool = False
    no_backend_lookup: bool = False
    no_usage: bool = False

    namespace: TrimmedStr = "vllm-omni-validation"
    gateway_name: TrimmedStr = "inference-gateway"
    gateway_container: TrimmedStr = "istio-proxy"
    epp_deployment: TrimmedStr = "endpoint-picker-epp"
    epp_container: TrimmedStr = "epp"
    epp_configmap: Optional[TrimmedStr] = None
    epp_config_key: Optional[TrimmedStr] = None
    gateway_wait: float = Field(default=10, ge=0)
    epp_wait: float = Field(default=5, ge=0)
    timeout: float = Field(default=600, gt=0)

    @model_validator(mode="after")
    def _check(self):
        validate_headers(self.profile_header, self.session_header, bool(self.session_length))
        inline_chat = self.endpoint == "/v1/chat/completions" and self.workload in ("ocr", "audio")
        if self.workload is not None and self.endpoint != "/v1/chat/completions":
            raise ValueError("workload applies only to /v1/chat/completions runs")
        if self.transcription_stream and self.endpoint not in ("/v1/audio/transcriptions", "/v1/audio/translations"):
            raise ValueError("transcription_stream applies only to transcription and translation runs")
        if not self.speech_stream and self.endpoint != "/v1/audio/speech":
            raise ValueError("speech_stream applies only to /v1/audio/speech runs")
        if self.language and self.endpoint == "/v1/audio/translations":
            raise ValueError("language is supported by this tool only for transcription runs")
        if self.endpoint == "/v1/audio/speech/batch":
            items = [line for line in (self.prompts_text or "").splitlines() if line.strip()]
            if len(items) > 32:
                raise ValueError("/v1/audio/speech/batch sends at most 32 items (the upstream default cap); the prompts text has more nonempty lines")
        if self.max_tokens is not None and self.endpoint != "/v1/completions" and not inline_chat:
            raise ValueError("max_tokens applies only to /v1/completions, OCR and audio-in chat runs")
        if inline_chat and (self.voice or self.audio_format):
            raise ValueError("voice and audio_format apply to the plain chat workload only")
        if (self.documents_text or "").strip() and self.endpoint != "/v1/rerank":
            raise ValueError("documents_text applies only to /v1/rerank runs")
        if self.endpoint == "/v1/chat/completions" and self.workload != "audio" and not (self.tokenizer or "").strip():
            raise ValueError("tokenizer is required for /v1/chat/completions runs")
        if self.session_length == 1:
            raise ValueError("session_length must be 0 (disabled) or at least 2")
        parts = [part.strip() for part in self.modalities.split(",")]
        if self.endpoint == "/v1/chat/completions":
            if not parts or len(set(parts)) != len(parts) or any(
                part not in ("text", "audio") for part in parts
            ):
                raise ValueError("modalities must be text, audio, or text,audio")
        cleaned = [profile.strip() for profile in self.profiles]
        if not all(cleaned) or len(cleaned) != len(self.profiles):
            raise ValueError("profiles must be nonempty names")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("duplicate profiles are not allowed")
        return self

    @property
    def profile_names(self) -> list[str]:
        return [profile.strip() for profile in self.profiles]

    def prompt_args(self, prompts_path: Optional[Path]) -> list[str]:
        if (self.prompts_text or "").strip():
            return ["--prompts-file", str(prompts_path)]
        if self.prompt:
            return ["--prompt", self.prompt]
        return []

    def documents_args(self, documents_path: Optional[Path]) -> list[str]:
        if (self.documents_text or "").strip():
            return ["--documents-file", str(documents_path)]
        return []

    def common_argv(self, result_path: Path, prompts_path: Optional[Path],
                    documents_path: Optional[Path] = None) -> list[str]:
        argv = [
            "--url", self.url,
            "--endpoint", self.endpoint,
            "--model", self.model,
            "--namespace", self.namespace,
            "--gateway-name", self.gateway_name,
            "--gateway-container", self.gateway_container,
            "--epp-deployment", self.epp_deployment,
            "--epp-container", self.epp_container,
            "--gateway-wait", str(self.gateway_wait),
            "--epp-wait", str(self.epp_wait),
            "--timeout", str(self.timeout),
            "--output-json", str(result_path),
        ]
        argv += ["--profile-header", self.profile_header]
        argv += self.prompt_args(prompts_path)
        argv += self.documents_args(documents_path)
        for setting in self.runs:
            argv += ["--run", f"{setting.iterations}x{setting.concurrency}"]
        if self.endpoint == "/v1/chat/completions":
            if (self.tokenizer or "").strip():
                argv += ["--tokenizer", self.tokenizer.strip()]
            if self.workload in ("ocr", "audio"):
                argv += ["--workload", self.workload]
                if self.max_tokens is not None:
                    argv += ["--max-tokens", str(self.max_tokens)]
                if self.input_file:
                    flag = "--image" if self.workload == "ocr" else "--audio"
                    argv += [flag, self.input_file]
            else:
                argv += ["--modalities", self.modalities]
            if self.no_usage:
                argv.append("--no-usage")
        if self.endpoint == "/v1/completions":
            # Optional tokenizer (TPOT fallback) and the pinned token cap.
            if (self.tokenizer or "").strip():
                argv += ["--tokenizer", self.tokenizer.strip()]
            if self.max_tokens is not None:
                argv += ["--max-tokens", str(self.max_tokens)]
            if self.no_usage:
                argv.append("--no-usage")
        if self.image_size and self.endpoint in ("/v1/images/generations", "/v1/images/edits"):
            argv += ["--size", self.image_size.strip()]
        if self.input_file and self.endpoint == "/v1/images/edits":
            argv += ["--image", self.input_file]
        if self.input_file and self.endpoint in ("/v1/audio/transcriptions", "/v1/audio/translations"):
            argv += ["--audio", self.input_file]
        if self.language and self.endpoint == "/v1/audio/transcriptions":
            argv += ["--language", self.language.strip()]
        if self.transcription_stream:
            argv.append("--transcription-stream")
        # Streaming is the script's default; only the non-streaming choice
        # needs a flag.
        if self.endpoint == "/v1/audio/speech" and not self.speech_stream:
            argv.append("--no-speech-stream")
        if self.voice and self.endpoint in ("/v1/audio/speech", "/v1/audio/speech/batch", "/v1/chat/completions"):
            argv += ["--voice", self.voice]
        if self.audio_format and self.endpoint in ("/v1/audio/speech", "/v1/audio/speech/batch", "/v1/chat/completions"):
            argv += ["--audio-format", self.audio_format]
        if self.session_length >= 2:
            argv += ["--session-length", str(self.session_length)]
            argv += ["--session-header", self.session_header]
        if self.epp_scores:
            argv.append("--epp-scores")
        if self.no_backend_lookup:
            argv.append("--no-backend-lookup")
        if self.api_key:
            argv += ["--api-key", self.api_key]
        if self.epp_configmap:
            argv += ["--epp-configmap", self.epp_configmap]
        if self.epp_config_key:
            argv += ["--epp-config-key", self.epp_config_key]
        return argv

    def attempt_argv(self, profile: str, result_path: Path, prompts_path: Optional[Path],
                     documents_path: Optional[Path] = None) -> list[str]:
        return self.common_argv(result_path, prompts_path, documents_path) + ["--profile", profile]
