"""Shared security helpers: redaction, URL/SSRF validation, path safety.

Keep these pure/synchronous so they are easy to unit test and reuse from
both sync routes and async services (wrap with asyncio.to_thread if needed).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import posixpath
import re
import socket
import urllib.parse
from pathlib import Path

from .config import get_settings

# Cloud metadata endpoints are always blocked, even on servers otherwise
# allowed to reach private networks (a local metadata service is never a
# legitimate MCP endpoint).
_METADATA_HOSTNAMES = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "metadata.azure.com",
}
_METADATA_IPS = {
    "169.254.169.254",  # AWS/GCP/Azure/Oracle
    "169.254.170.2",    # AWS ECS task metadata
    "100.100.100.200",  # Alibaba Cloud
    "192.0.0.192",      # Oracle Cloud
    "fd00:ec2::254",    # AWS IMDSv6
    "fd00:ec2::254/128",
}

_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9_.@:\[\]-]{1,253}$")
_SAFE_WORKSPACE_RE = re.compile(r"^[A-Za-z0-9._/-]{1,512}$")


def utc_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Secret redaction / log hygiene
# ---------------------------------------------------------------------------

_REDACT_PATTERNS = [
    # query-string tokens / secrets
    (re.compile(r"(?i)([?&](?:token|api_token|access_token|refresh_token|id_token|code|state|key|secret)=)[^&\s\"']+"), r"\1[REDACTED]"),
    # token-gated Android noVNC proxy URLs
    (re.compile(r"(/mcp/agent-view/android/)[^/\s?#\"']+"), r"\1[REDACTED]"),
    # Authorization headers (in case an exception embeds request headers)
    (re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1[REDACTED]"),
    # common key=value pairs
    (re.compile(r"(?i)\b(api[_-]?key|password|passwd|secret|token)\b(\s*[:=]\s*)[^\s,;\"']+"), r"\1\2[REDACTED]"),
    (re.compile(r"\bnvapi-[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
]


def redact_text(text: str, secrets: list[str] | tuple[str, ...] | set[str] | None = None) -> str:
    """Redact known secret values plus common credential patterns."""
    if text is None:
        return ""
    out = str(text)
    for secret in secrets or ():
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), "[REDACTED]")
    for rx, repl in _REDACT_PATTERNS:
        out = rx.sub(repl, out)
    return out


def redact_exception(exc: BaseException, secrets: list[str] | tuple[str, ...] | set[str] | None = None,
                     fallback: str = "Request failed") -> str:
    """Return a short, redacted error string safe for logs/responses."""
    detail = str(exc) or exc.__class__.__name__
    detail = redact_text(detail, secrets)
    detail = detail[:300].strip()
    return detail or fallback


def _configured_secret_values() -> list[str]:
    try:
        s = get_settings()
    except Exception:  # noqa: BLE001
        return []
    values = [s.api_token, s.nim_api_key, s.telegram_bot_token]
    for name in ("api_token", "nim_api_key", "github_token", "github_webhook_secret",
                 "tracking_api_key", "browser_mcp_token"):
        env_val = os.environ.get(name.upper(), "")
        if env_val:
            values.append(env_val)
    return [v for v in values if v and len(v) >= 4]


class _RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        clean = redact_text(msg, _configured_secret_values())
        if clean != msg:
            record.msg = clean
            record.args = ()
        return True


def install_log_redaction() -> None:
    """Attach the redaction filter to existing handlers/loggers.

    Uvicorn configures its handlers before importing the app; attaching to
    handlers catches propagated records from all child loggers as well.
    """
    filt = _RedactionFilter()
    loggers: list[logging.Logger] = [logging.getLogger(), logging.getLogger("uvicorn"),
                                     logging.getLogger("uvicorn.access"),
                                     logging.getLogger("uvicorn.error"),
                                     logging.getLogger("prism-browser")]
    for obj in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(obj, logging.Logger):
            loggers.append(obj)
    handlers: list[logging.Handler] = []
    for lg in loggers:
        if filt not in lg.filters:
            lg.addFilter(filt)
        handlers.extend(lg.handlers)
    for h in handlers:
        if filt not in h.filters:
            h.addFilter(filt)


# ---------------------------------------------------------------------------
# Path / command safety
# ---------------------------------------------------------------------------

def safe_join(base: Path | str, rel: str) -> Path:
    """Join a relative user path beneath base, rejecting traversal/symlinks."""
    base_path = Path(base).resolve()
    rel = str(rel or "").replace("\\", "/")
    if "\x00" in rel:
        raise ValueError("invalid path")
    candidate = (base_path / rel).resolve()
    try:
        candidate.relative_to(base_path)
    except ValueError as exc:
        raise ValueError("path escapes base directory") from exc
    return candidate


def safe_relative_workspace_path(rel: str, allow_empty: bool = True) -> str:
    """Normalize a workspace-relative path; reject absolute paths and traversal."""
    rel = str(rel or "").strip().replace("\\", "/")
    if "\x00" in rel or "\n" in rel or "\r" in rel:
        raise ValueError("invalid path")
    if rel.startswith("/"):
        rel = rel.lstrip("/")
    if not rel and not allow_empty:
        raise ValueError("path required")
    if ".." in rel.split("/"):
        raise ValueError("invalid path")
    norm = posixpath.normpath(rel) if rel else "."
    if norm == ".." or norm.startswith("../") or norm.startswith("/"):
        raise ValueError("invalid path")
    if not _SAFE_WORKSPACE_RE.fullmatch(norm):
        raise ValueError("invalid path")
    return "" if norm == "." else norm


def validate_image_ref(image: str) -> str:
    image = (image or "").strip()
    if not _IMAGE_RE.fullmatch(image) or ".." in image:
        raise ValueError("Invalid container image reference")
    return image


def validate_ssh_host(host: str) -> str:
    host = (host or "").strip()
    if not host:
        return ""
    if host.startswith("-") or not _HOST_RE.fullmatch(host):
        raise ValueError("Invalid SSH host")
    return host


def validate_workspace_root(path: str) -> str:
    path = (path or "").strip()
    if not path:
        raise ValueError("Workspace root required")
    if not path.startswith("/") or "\x00" in path or not _SAFE_WORKSPACE_RE.fullmatch(path):
        raise ValueError("Workspace root must be an absolute safe path")
    norm = posixpath.normpath(path)
    if norm != path.rstrip("/") or norm == "/":
        raise ValueError("Invalid workspace root")
    return norm


# ---------------------------------------------------------------------------
# SSRF / outbound URL validation
# ---------------------------------------------------------------------------

def _is_metadata_ip(ip: ipaddress._BaseAddress) -> bool:
    candidates = {str(ip)}
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        candidates.add(str(ip.ipv4_mapped))
    return bool(candidates & _METADATA_IPS)


def _is_disallowed_ip(ip: ipaddress._BaseAddress, allow_private: bool) -> bool:
    if _is_metadata_ip(ip):
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if allow_private:
        return False
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def validate_outbound_url(url: str, allow_private: bool = False,
                          resolve: bool = True) -> str:
    """Validate an admin-configurable MCP/OAuth URL against SSRF.

    Rejects non-http(s) schemes, embedded credentials, cloud metadata
    addresses (always), and private/loopback/link-local/reserved address
    literals or DNS answers unless ``allow_private`` is true.
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        raise ValueError("Invalid URL")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("URL must use http or https")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname")
    if parsed.username or parsed.password:
        raise ValueError("URL must not embed credentials")
    if parsed.fragment:
        raise ValueError("URL must not include a fragment")
    host = parsed.hostname.lower().rstrip(".")
    if host in _METADATA_HOSTNAMES or host.endswith(".metadata.google.internal"):
        raise ValueError("Metadata host is not allowed")

    # Literal IP address check first (covers IPv6 bracket form and IPv4).
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_disallowed_ip(ip, allow_private):
            raise ValueError("URL resolves to a disallowed address")
        return raw

    if host in ("localhost",) or host.endswith(".localhost"):
        if not allow_private:
            raise ValueError("Localhost URLs are not allowed without explicit admin opt-in")
        return raw

    if resolve:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                       type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError("URL hostname could not be resolved") from exc
        if not infos:
            raise ValueError("URL hostname could not be resolved")
        for info in infos:
            addr = info[4][0]
            try:
                resolved = ipaddress.ip_address(addr.split("%", 1)[0])
            except ValueError:
                raise ValueError("URL resolved to an invalid address") from None
            if _is_disallowed_ip(resolved, allow_private):
                raise ValueError("URL resolves to a disallowed address")
    return raw


def safe_html_escape(value: str) -> str:
    import html
    return html.escape(str(value), quote=True)
