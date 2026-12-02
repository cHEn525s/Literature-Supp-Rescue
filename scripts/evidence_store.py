"""Content-addressed evidence/object storage & handoff-v1 probe builders."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from supp_common import utc_now

PARSER_VERSION = "lit-supp-rescue/0.1"
_SENSITIVE_Q = ("token", "key", "signature", "credential", "password", "auth", "policy", "ticket", "session")
_STRIP_TAG_RE = re.compile(r"<(style|noscript|svg)\b[^>]*>.*?</\1>", re.I | re.S)
_SCRIPT_RE = re.compile(r"<script\b([^>]*)>.*?</script>", re.I | re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def public_https_url(url: str) -> str:
    """Normalize and redact query secrets; guarantee https:// for handoff-v1 route."""
    parts = urlsplit(str(url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    clean_q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
               if not any(tok in k.lower() for tok in _SENSITIVE_Q)]
    scheme = "https"
    netloc = parts.hostname + (f":{parts.port}" if parts.port and parts.port not in (80, 443) else "")
    return urlunsplit((scheme, netloc, parts.path, urlencode(clean_q), ""))


_WEBVPN_PATH_RE = re.compile(r"^/(?:https?|http)(?:-\d+)?/[0-9a-f]{32,}(/.*)$", re.I)


def restore_public_url(url: str, *, webvpn_base: str = "", fallback_public_url: str = "") -> str:
    """Restore WebVPN/proxy URLs back to public https:// URL; return '' if unrecoverable."""
    raw = str(url or "").strip()
    if not raw:
        return public_https_url(fallback_public_url)
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    base_host = (urlsplit(webvpn_base).hostname or "").lower() if webvpn_base else ""
    is_vpn = bool((base_host and host == base_host) or _WEBVPN_PATH_RE.match(parts.path or ""))
    if not is_vpn:
        return public_https_url(raw)
    m = _WEBVPN_PATH_RE.match(parts.path or "")
    fb = public_https_url(fallback_public_url)
    if m and fb:
        fb_parts = urlsplit(fb)
        restored = urlunsplit(("https", fb_parts.netloc, m.group(1), parts.query, ""))
        return public_https_url(restored)
    return fb


def sanitize_html_evidence(html_text: str) -> bytes:
    """Keep <title>, <meta>, JSON-LD, and article/attachment DOM; strip non-LD scripts & styles."""
    if not html_text:
        return b""
    cleaned = _COMMENT_RE.sub("", html_text)
    cleaned = _STRIP_TAG_RE.sub("", cleaned)

    def _keep_ld(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        return match.group(0) if "application/ld+json" in attrs.lower() else ""

    cleaned = _SCRIPT_RE.sub(_keep_ld, cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.encode("utf-8", errors="replace")


def store_artifact(directory: Path, content: bytes, media_type: str) -> dict[str, Any]:
    """Write content-addressed artifact `<directory>/<sha256>` and return handoff-v1 artifact dict."""
    if not content:
        raise ValueError("Cannot store empty artifact")
    digest = sha256_bytes(content)
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / digest
    if not dest.exists():
        tmp = directory / f".{digest}.tmp"
        tmp.write_bytes(content)
        tmp.replace(dest)
    return {"sha256": digest, "bytes": len(content), "media_type": media_type}


def store_json_evidence(evidence_dir: Path, payload: dict[str, Any]) -> dict[str, Any]:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    return store_artifact(evidence_dir, raw, "application/json")


def inspect_zip_members(content: bytes) -> list[dict[str, Any]]:
    """Return member names and member SHA-256s for an intact ZIP (kept raw for LS receive)."""
    members: list[dict[str, Any]] = []
    with zipfile.ZipFile(BytesIO(content)) as zf:
        if zf.testzip() is not None:
            raise zipfile.BadZipFile("ZIP CRC checksum mismatch")
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            data = zf.read(info)
            members.append({"member": name, "basename": Path(name).name, "member_sha256": sha256_bytes(data), "bytes": len(data)})
    return members


def make_probe(
    *,
    probe_id: str,
    channel: str,
    method: str,
    outcome: str,
    facts: dict[str, Any],
    request_url: str = "",
    final_url: str = "",
    http_status: int | None = None,
    evidence: list[dict[str, Any]] | None = None,
    detail: str = "",
    parser_version: str = PARSER_VERSION,
) -> dict[str, Any]:
    """Build a handoff-v1 schema-aligned probe record."""
    probe: dict[str, Any] = {
        "id": probe_id,
        "channel": channel,
        "method": method,
        "checked_at": utc_now(),
        "parser_version": parser_version,
        "outcome": outcome,
        "facts": facts,
    }
    req_u = public_https_url(request_url)
    fin_u = public_https_url(final_url) if final_url else req_u
    if req_u:
        route: dict[str, Any] = {"request_url": req_u}
        if fin_u:
            route["final_url"] = fin_u
        if http_status is not None:
            route["http_status"] = int(http_status)
        probe["route"] = route
    if evidence:
        probe["evidence"] = evidence
    if detail:
        probe["detail"] = detail
    elif outcome == "unknown":
        probe["detail"] = "探测未完成或页面受限"
    return probe
