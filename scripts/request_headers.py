"""Header names shared by the benchmark CLI and dashboard."""

import re

DEFAULT_PROFILE_HEADER = "EPP-Profile"

# Include the headers urllib owns for connection setup and body framing.
REQUEST_HEADERS = {
    "accept", "authorization", "connection", "content-length", "content-type",
    "host", "transfer-encoding", "user-agent", "x-request-id",
}


def validate_headers(profile_header: str, session_header: str, replay: bool) -> None:
    for option, name in (("profile", profile_header), ("session", session_header)):
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ValueError(f"{option} header must be a valid HTTP header name")
        if name.lower() in REQUEST_HEADERS:
            raise ValueError(f"{option} header conflicts with a benchmark request header")
    if session_header.lower() == DEFAULT_PROFILE_HEADER.lower() or (
        replay and session_header.lower() == profile_header.lower()
    ):
        raise ValueError("session header conflicts with a profile selection header")
