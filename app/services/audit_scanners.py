"""Security scanner integrations for the auditor.

Runs semgrep (SAST), gitleaks (secrets) and osv-scanner (dependencies)
inside the prism-audit container image on the docker host. Repo code
is only ever *read* by scanners — nothing is executed.

Isolation per scan container:
  --network none      (osv-scanner excepted: it must call api.osv.dev;
                       it executes no repo code, only reads manifests)
  --memory 2g --cpus 1.5 --pids-limit 256
  --cap-drop ALL --security-opt no-new-privileges
  repo mounted read-only at /src, results written to /out

Local backend falls back to a local `docker` CLI if present.
"""

import asyncio
import json
import logging
import shlex
from datetime import datetime, timezone

from ..config import get_settings
from ..db import get_db
from ..settings_store import get_app_setting
from . import audit_git, audit_store

log = logging.getLogger(__name__)

IMAGE = "prism-audit:latest"
OUT_ROOT_REMOTE = "/opt/prism-audit-out"
OUT_ROOT_LOCAL = None  # resolved lazily (data/audit-out)
SCAN_TIMEOUT = 300
MAX_RAW = 4_000_000  # bytes of scanner JSON we keep per scanner

SEV_MAP = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}


# ---------- docker plumbing ----------


def _out_root() -> str:
    global OUT_ROOT_LOCAL
    if audit_git.backend() == "docker":
        return OUT_ROOT_REMOTE
    if OUT_ROOT_LOCAL is None:
        OUT_ROOT_LOCAL = str(audit_git.LOCAL_ROOT.parent / "audit-out")
    return OUT_ROOT_LOCAL


async def _ssh(host: str, cmd: str, timeout: int = SCAN_TIMEOUT + 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new", host, cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def _local_docker(cmd: str, timeout: int = SCAN_TIMEOUT + 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *shlex.split(cmd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode("utf-8", "replace")


def _docker_argv(src: str, out: str, network: str, inner: str) -> list[str]:
    return [
        "docker", "run", "--rm", "--network", network,
        "--memory", "2g", "--memory-swap", "2g", "--cpus", "1.5",
        "--pids-limit", "256", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--user", "1000:1000", "--env", "HOME=/tmp",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m",
        "-v", f"{src}:/src:ro",
        "-v", f"{out}:/out",
        IMAGE, "-c", inner,  # image ENTRYPOINT is /bin/bash
    ]


def _docker_run(repo_id: int, job_id: int, network: str, inner: str) -> str:
    src = audit_git.repo_dir(repo_id)
    out = f"{_out_root()}/{job_id}"
    return (
        f"mkdir -p {shlex.quote(out)} && chmod 1777 {shlex.quote(out)} && "
        + shlex.join(_docker_argv(src, out, network, inner))
    )


async def _run_container(repo_id: int, job_id: int, network: str, inner: str) -> tuple[int, str]:
    if audit_git.backend() == "docker":
        return await _ssh(audit_git._host(), _docker_run(repo_id, job_id, network, inner))
    src = audit_git.repo_dir(repo_id)
    out = f"{_out_root()}/{job_id}"
    from pathlib import Path
    Path(out).mkdir(parents=True, exist_ok=True)
    try:
        Path(out).chmod(0o1777)
    except OSError:
        pass
    argv = _docker_argv(src, out, network, inner)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(), SCAN_TIMEOUT + 30)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:  # noqa: BLE001
            pass
        return 124, "scanner timed out"
    return proc.returncode or 0, out_b.decode("utf-8", "replace")


async def _read_out(job_id: int, name: str) -> str | None:
    path = f"{_out_root()}/{job_id}/{name}"
    try:
        if audit_git.backend() == "docker":
            code, out = await _ssh(audit_git._host(), f"head -c {MAX_RAW} {shlex.quote(path)} 2>/dev/null")
        else:
            from pathlib import Path
            p = Path(path)
            code, out = (0, p.read_text(errors="replace")[:MAX_RAW]) if p.exists() else (1, "")
        return out if code == 0 and out.strip() else None
    except Exception:  # noqa: BLE001
        return None


# ---------- scanner invocations ----------


async def _write_out(job_id: int, name: str, content: str) -> None:
    """Drop a file into the job's /out dir (host-side, before the container runs)."""
    import base64
    path = f"{_out_root()}/{job_id}/{name}"
    b64 = base64.b64encode(content.encode()).decode()
    if audit_git.backend() == "docker":
        await _ssh(audit_git._host(), f"mkdir -p {shlex.quote(path.rsplit('/', 1)[0])} && "
                   f"echo {b64} | base64 -d > {shlex.quote(path)} && chmod 644 {shlex.quote(path)}")
    else:
        from pathlib import Path
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        try:
            p.chmod(0o644)  # readable by the non-root scanner container
        except OSError:
            pass


async def _scan_semgrep(repo_id: int, job_id: int) -> tuple[str | None, str | None]:
    configs = ["/opt/prism-audit/rules.yml"]
    # per-repo rules + optional global rule pack, written into /out pre-run
    repo = audit_store.get_repo(repo_id) or {}
    rule_sources = [
        ("repo_rules.yml", repo.get("semgrep_rules")),
        ("global_rules.yml", get_app_setting("audit_semgrep_rules")),
    ]
    for fname, rules in rule_sources:
        if rules and rules.strip():
            await _write_out(job_id, fname, rules)
            configs.append(f"/out/{fname}")
    cfg_args = " ".join(f"--config {c}" for c in configs)
    inner = (
        f"semgrep scan {cfg_args} --json --quiet "
        "/src > /out/semgrep.json 2>/out/semgrep.err; "
        "echo $? > /out/semgrep.code"
    )
    code, _ = await _run_container(repo_id, job_id, "none", inner)
    raw = await _read_out(job_id, "semgrep.json")
    err = await _read_out(job_id, "semgrep.err")
    return raw, (err or "")[:2000] or None


async def _scan_gitleaks(repo_id: int, job_id: int) -> tuple[str | None, str | None]:
    inner = (
        "gitleaks dir /src --report-format json --report-path /out/gitleaks.json "
        ">/out/gitleaks.log 2>&1; echo $? > /out/gitleaks.code"
    )
    await _run_container(repo_id, job_id, "none", inner)
    raw = await _read_out(job_id, "gitleaks.json")
    logtxt = await _read_out(job_id, "gitleaks.log")
    return raw, (logtxt or "")[:2000] or None


async def _scan_osv(repo_id: int, job_id: int) -> tuple[str | None, str | None]:
    # bridge network: osv-scanner must reach api.osv.dev. It executes no
    # repository code — it only parses lockfiles/manifests.
    inner = (
        "osv-scanner scan source --recursive /src --format json "
        "> /out/osv.json 2>/out/osv.err; echo $? > /out/osv.code"
    )
    await _run_container(repo_id, job_id, "bridge", inner)
    raw = await _read_out(job_id, "osv.json")
    err = await _read_out(job_id, "osv.err")
    return raw, (err or "")[:2000] or None


# ---------- output parsers ----------


def _fp(*parts: str) -> str:
    import hashlib
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _parse_semgrep(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for r in data.get("results", []):
        extra = r.get("extra") or {}
        meta = extra.get("metadata") or {}
        start = r.get("start") or {}
        end = r.get("end") or {}
        title = extra.get("message") or r.get("check_id", "semgrep finding")
        out.append({
            "source": "semgrep",
            "title": str(title)[:300],
            "severity": SEV_MAP.get(str(extra.get("severity", "")).upper(), "medium"),
            "confidence": 60,
            "cwe": _first_cwe(meta),
            "file_path": _strip_mount(r.get("path")),
            "start_line": start.get("line"),
            "end_line": end.get("line"),
            "code_evidence": r.get("extra", {}).get("lines", "") or None,
            "explanation": None,
            "remediation": None,
            "fingerprint": _fp("semgrep", _strip_mount(r.get("path")) or "", str(title)[:80]),
        })
    return out


def _strip_mount(path: str | None) -> str | None:
    """Remove the /src container mount prefix so paths are repo-relative."""
    if not path:
        return path
    p = str(path)
    if p.startswith("/src/"):
        return p[5:]
    return p.lstrip("/") or None


def _first_cwe(meta: dict) -> str | None:
    for key in ("cwe", "CWE"):
        v = meta.get(key)
        if isinstance(v, list) and v:
            return f"CWE-{v[0]}" if str(v[0]).isdigit() else str(v[0])
        if isinstance(v, str) and v:
            digits = "".join(c for c in v if c.isdigit())
            return f"CWE-{digits}" if digits else v
    return None


def _redact(s: str | None) -> str | None:
    if not s:
        return None
    s = str(s)
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}…{s[-2:]} (len {len(s)})"


def _parse_gitleaks(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for r in data:
        desc = r.get("Description") or r.get("RuleID") or "secret detected"
        out.append({
            "source": "gitleaks",
            "title": f"Possible secret: {desc}"[:300],
            "severity": "high",
            "confidence": 85,
            "cwe": "CWE-798",
            "file_path": _strip_mount(r.get("File")),
            "start_line": r.get("StartLine"),
            "end_line": r.get("EndLine"),
            # Secret and Match are deliberately redacted — never stored raw
            "code_evidence": f"Rule: {r.get('RuleID')} — match: {_redact(r.get('Match'))}",
            "explanation": None,
            "remediation": "Remove the secret from the repository, rotate it immediately, and add the file/pattern to .gitignore or a secrets-scanning rule.",
            "fingerprint": _fp("gitleaks", _strip_mount(r.get("File")) or "", str(r.get("RuleID") or "")),
        })
    return out


def _parse_osv(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out = []
    for res in (data.get("results") or []):
        src_path = _strip_mount((res.get("source") or {}).get("path") or "")
        for pkg in res.get("packages") or []:
            pinfo = pkg.get("package") or {}
            name = pinfo.get("name") or "unknown"
            eco = pinfo.get("ecosystem") or ""
            ver = pinfo.get("version") or ""
            vulns = pkg.get("vulnerabilities") or []
            for v in vulns:
                vid = v.get("id") or ""
                cve = next((a for a in (v.get("aliases") or []) if str(a).startswith("CVE-")), None)
                sev = ((v.get("database_specific") or {}).get("severity")
                       or (v.get("severity") or [{}])[0].get("score", "") if isinstance(v.get("severity"), list) else "")
                summary = v.get("summary") or ""
                out.append({
                    "source": "osv-scanner",
                    "title": f"{name}@{ver}: {vid} — {summary}"[:300] if summary else f"{name}@{ver}: {vid}",
                    "severity": _osv_severity(v),
                    "confidence": 95,
                    "cwe": None,
                    "cve": cve or (vid if str(vid).startswith("CVE-") else None),
                    "file_path": src_path or None,
                    "start_line": None,
                    "end_line": None,
                    "code_evidence": f"Package: {eco}/{name} {ver}\nVulnerability: {vid}\n{(v.get('details') or '')[:800]}",
                    "explanation": (v.get("details") or "")[:1000] or None,
                    "remediation": _osv_remediation(v),
                    "fingerprint": _fp("osv", eco, name, ver, vid),
                })
    return out


def _osv_severity(v: dict) -> str:
    sev = ((v.get("severity") or [{}])[0].get("score") if isinstance(v.get("severity"), list) else None) or ""
    s = str(sev).lower()
    db = str(((v.get("database_specific") or {}).get("severity") or "")).lower()
    text = f"{s} {db}"
    if "critical" in text:
        return "critical"
    if "high" in text:
        return "high"
    if "medium" in text or "moderate" in text:
        return "medium"
    if "low" in text:
        return "low"
    return "medium"


def _osv_remediation(v: dict) -> str | None:
    for key in ("fixed", "remediation"):
        val = v.get(key)
        if val:
            return str(val)[:800]
    affected = v.get("affected") or []
    for a in affected:
        for r in (a.get("ranges") or []):
            evs = r.get("events") or []
            fixed = [e.get("fixed") for e in evs if e.get("fixed")]
            if fixed:
                return f"Upgrade to {fixed[-1]} or later."
    return "Check the advisory for fixed versions and upgrade the dependency."


# ---------- orchestration ----------


async def run_all(repo: dict, job_id: int) -> dict:
    """Run all scanners; returns {scanner: [findings]} plus per-scanner
    status recorded in audit_scans."""
    results: dict[str, list[dict]] = {}
    scan_status: dict[str, tuple[str, int, str | None]] = {}
    runners = {
        "semgrep": _scan_semgrep,
        "gitleaks": _scan_gitleaks,
        "osv-scanner": _scan_osv,
    }
    parsers = {
        "semgrep": _parse_semgrep,
        "gitleaks": _parse_gitleaks,
        "osv-scanner": _parse_osv,
    }

    async def one(name: str, fn):
        started = datetime.now(timezone.utc).isoformat()
        scan_id = _insert_scan(job_id, name, started)
        try:
            raw, err = await fn(repo["id"], job_id)
        except Exception as exc:  # noqa: BLE001
            _finish_scan(scan_id, "failed", 0, repr(exc)[:500])
            scan_status[name] = ("failed", 0, repr(exc)[:300])
            return
        if raw is None:
            _finish_scan(scan_id, "failed", 0, (err or "no output")[:500])
            scan_status[name] = ("failed", 0, (err or "no output")[:300])
            return
        findings = parsers[name](raw)
        _finish_scan(scan_id, "done", len(findings), None)
        scan_status[name] = ("done", len(findings), None)
        results[name] = findings

    await asyncio.gather(*(one(n, f) for n, f in runners.items()))
    return {"findings": results, "status": scan_status}


def _insert_scan(job_id: int, scanner: str, started: str) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO audit_scans (job_id, scanner, status, started_at) VALUES (?, ?, 'running', ?)",
            (job_id, scanner, started),
        )
        return cur.lastrowid


def _finish_scan(scan_id: int, status: str, count: int, error: str | None) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE audit_scans SET status=?, findings_count=?, error=?, finished_at=datetime('now') WHERE id=?",
            (status, count, error, scan_id),
        )
