"""DB access for the security auditor."""

import json
import logging
from datetime import datetime, timedelta, timezone

from ..db import get_db

log = logging.getLogger(__name__)

SEVERITIES = ("critical", "high", "medium", "low", "info")
FINDING_STATUSES = ("open", "acknowledged", "resolved", "false_positive")
VALIDATION_STATUSES = ("unverified", "probable", "confirmed", "false_positive")


# ---------- repos ----------


def list_repos() -> list[dict]:
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_repos ORDER BY id"
        ).fetchall()]


def get_repo(repo_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audit_repos WHERE id = ?", (repo_id,)).fetchone()
    return dict(row) if row else None


def get_repo_by_name(owner: str, name: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM audit_repos WHERE owner = ? AND name = ?", (owner, name)
        ).fetchone()
    return dict(row) if row else None


def create_repo(owner: str, name: str, repo_url: str, branch: str,
                interval_hours: int, webhook_secret: str | None,
                github_token: str | None, enabled: bool) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO audit_repos (repo_url, owner, name, default_branch, "
            "scan_interval_hours, webhook_secret, github_token, enabled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, name) DO UPDATE SET "
            "repo_url=excluded.repo_url, default_branch=excluded.default_branch, "
            "scan_interval_hours=excluded.scan_interval_hours, "
            "webhook_secret=COALESCE(excluded.webhook_secret, audit_repos.webhook_secret), "
            "github_token=COALESCE(excluded.github_token, audit_repos.github_token), "
            "enabled=excluded.enabled "
            "RETURNING id",
            (repo_url, owner, name, branch, interval_hours, webhook_secret,
             github_token, int(enabled)),
        )
        row = cur.fetchone()
        if row:
            return row["id"]
        return conn.execute(
            "SELECT id FROM audit_repos WHERE owner=? AND name=?", (owner, name)
        ).fetchone()["id"]


def update_repo(repo_id: int, fields: dict) -> bool:
    allowed = {"enabled", "scan_interval_hours", "webhook_secret", "github_token",
               "default_branch", "last_commit_sha", "last_audit_at", "next_audit_at",
               "status", "status_detail", "webhook_hook_id", "semgrep_rules"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    sql = ", ".join(f"{k} = ?" for k in sets)
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE audit_repos SET {sql} WHERE id = ?", (*sets.values(), repo_id)
        )
        return cur.rowcount > 0


def delete_repo(repo_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM audit_repos WHERE id = ?", (repo_id,))
        return cur.rowcount > 0


# ---------- jobs ----------


def enqueue_job(repo_id: int, commit_sha: str, trigger: str) -> tuple[int, bool]:
    """Insert a queued job. Returns (job_id, created). Dedupes on
    (repo_id, commit_sha) — an existing non-failed job is reused."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, status FROM audit_jobs WHERE repo_id = ? AND commit_sha = ?",
            (repo_id, commit_sha),
        ).fetchone()
        if row and row["status"] not in ("failed",):
            return row["id"], False
        if row:  # failed job for same commit — retry it
            conn.execute(
                "UPDATE audit_jobs SET status='queued', attempt=attempt+1, "
                "error=NULL, trigger=? WHERE id=?",
                (trigger, row["id"]),
            )
            return row["id"], True
        cur = conn.execute(
            "INSERT INTO audit_jobs (repo_id, commit_sha, trigger) VALUES (?, ?, ?)",
            (repo_id, commit_sha, trigger),
        )
        return cur.lastrowid, True


def next_queued_job() -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM audit_jobs WHERE status = 'queued' ORDER BY id LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def job_running_count() -> int:
    with get_db() as conn:
        return conn.execute(
            "SELECT COUNT(*) c FROM audit_jobs WHERE status = 'running'"
        ).fetchone()["c"]


def set_job_status(job_id: int, status: str, **fields) -> None:
    allowed = {"started_at", "finished_at", "duration_s", "error",
               "new_findings", "fixed_findings", "stats", "attempt"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    cols = ["status", *sets.keys()]
    vals = [status, *sets.values(), job_id]
    with get_db() as conn:
        conn.execute(
            f"UPDATE audit_jobs SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
            vals,
        )


def get_job(job_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audit_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs(repo_id: int | None = None, limit: int = 50) -> list[dict]:
    with get_db() as conn:
        if repo_id:
            rows = conn.execute(
                "SELECT * FROM audit_jobs WHERE repo_id = ? ORDER BY id DESC LIMIT ?",
                (repo_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit_jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def recover_running_jobs() -> int:
    """On startup, jobs stuck 'running' go back to 'queued'."""
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE audit_jobs SET status='queued' WHERE status='running'"
        )
        return cur.rowcount


def latest_done_job(repo_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM audit_jobs WHERE repo_id = ? AND status = 'done' "
            "ORDER BY id DESC LIMIT 1", (repo_id,)
        ).fetchone()
    return dict(row) if row else None


# ---------- findings ----------


def upsert_finding(repo_id: int, job_id: int, f: dict, commit_sha: str, branch: str) -> tuple[int, str]:
    """Insert or refresh a finding by fingerprint. Returns (id, is_new)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, status, notified FROM audit_findings WHERE repo_id = ? AND fingerprint = ?",
            (repo_id, f["fingerprint"]),
        ).fetchone()
        if row:
            # refresh evidence/location; keep human-set status, reopen resolved
            new_status = row["status"]
            if new_status == "resolved":
                new_status = "open"
            conn.execute(
                "UPDATE audit_findings SET job_id=?, title=?, severity=?, confidence=?, "
                "cwe=COALESCE(?, cwe), cve=COALESCE(?, cve), file_path=?, start_line=?, "
                "end_line=?, code_evidence=?, explanation=COALESCE(?, explanation), "
                "prerequisites=COALESCE(?, prerequisites), remediation=COALESCE(?, remediation), "
                "validation_status=CASE WHEN validation_status='false_positive' THEN validation_status ELSE ? END, "
                "status=?, commit_sha=?, branch=?, last_seen=datetime('now') WHERE id=?",
                (job_id, f["title"], f["severity"], f.get("confidence", 50),
                 f.get("cwe"), f.get("cve"), f.get("file_path"), f.get("start_line"),
                 f.get("end_line"), f.get("code_evidence"), f.get("explanation"),
                 f.get("prerequisites"), f.get("remediation"),
                 f.get("validation_status", "unverified"), new_status,
                 commit_sha, branch, row["id"]),
            )
            return row["id"], False
        cur = conn.execute(
            "INSERT INTO audit_findings (repo_id, job_id, fingerprint, title, severity, "
            "confidence, cwe, cve, file_path, start_line, end_line, code_evidence, "
            "explanation, prerequisites, status, validation_status, remediation, source, "
            "branch, commit_sha) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (repo_id, job_id, f["fingerprint"], f["title"], f["severity"],
             f.get("confidence", 50), f.get("cwe"), f.get("cve"), f.get("file_path"),
             f.get("start_line"), f.get("end_line"), f.get("code_evidence"),
             f.get("explanation"), f.get("prerequisites"), "open",
             f.get("validation_status", "unverified"), f.get("remediation"),
             f["source"], branch, commit_sha),
        )
        return cur.lastrowid, True


def apply_ai_verdict(finding_id: int, verdict: dict, repo_id: int) -> None:
    """Store an AI triage verdict. AI can never set validation_status to
    'confirmed' — that status is reserved for known-vulnerability sources."""
    v = str(verdict.get("verdict", "unverified")).lower()
    if v == "false_positive":
        validation, status = "false_positive", "false_positive"
    elif v == "probable":
        validation, status = "probable", "open"
    elif v == "confirmed":
        validation, status = "probable", "open"  # AI-confirmed capped at probable
    else:
        validation, status = "unverified", "open"
    analysis = json.dumps({
        "verdict": v,
        "confidence": verdict.get("confidence"),
        "explanation": verdict.get("explanation"),
        "prerequisites": verdict.get("prerequisites"),
    })[:4000]
    with get_db() as conn:
        conn.execute(
            "UPDATE audit_findings SET validation_status=?, status=?, "
            "explanation=COALESCE(explanation, ?), prerequisites=COALESCE(prerequisites, ?), "
            "remediation=COALESCE(remediation, ?), confidence=MAX(confidence, ?), "
            "ai_analysis=? WHERE id=? AND repo_id=?",
            (validation, status, verdict.get("explanation"), verdict.get("prerequisites"),
             verdict.get("remediation"), int(verdict.get("confidence") or 0),
             analysis, finding_id, repo_id),
        )


def store_investigation(finding_id: int, result: dict) -> None:
    """Attach an investigation result inside the ai_analysis JSON object."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT ai_analysis FROM audit_findings WHERE id=?", (finding_id,)
        ).fetchone()
        analysis: dict = {}
        if row and row["ai_analysis"]:
            try:
                analysis = json.loads(row["ai_analysis"])
            except json.JSONDecodeError:
                analysis = {"notes": row["ai_analysis"][:2000]}
        analysis["investigation"] = result
        conn.execute(
            "UPDATE audit_findings SET ai_analysis=? WHERE id=?",
            (json.dumps(analysis)[:6000], finding_id),
        )


def _finding_filters(repo_id, severity, status, validation, min_confidence, q):
    clauses, params = [], []
    if repo_id:
        clauses.append("repo_id = ?"); params.append(repo_id)
    if severity:
        clauses.append("severity = ?"); params.append(severity)
    if status:
        clauses.append("status = ?"); params.append(status)
    if validation:
        clauses.append("validation_status = ?"); params.append(validation)
    if min_confidence is not None:
        clauses.append("confidence >= ?"); params.append(min_confidence)
    if q:
        clauses.append("(title LIKE ? OR file_path LIKE ? OR cve LIKE ?)")
        params += [f"%{q}%"] * 3
    return clauses, params


def count_findings(repo_id: int | None = None, severity: str | None = None,
                   status: str | None = None, validation: str | None = None,
                   min_confidence: int | None = None, q: str | None = None) -> int:
    clauses, params = _finding_filters(repo_id, severity, status, validation, min_confidence, q)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db() as conn:
        return conn.execute(
            f"SELECT COUNT(*) c FROM audit_findings {where}", params
        ).fetchone()["c"]


def list_findings(repo_id: int | None = None, severity: str | None = None,
                  status: str | None = None, validation: str | None = None,
                  min_confidence: int | None = None, q: str | None = None,
                  limit: int = 200) -> list[dict]:
    clauses, params = _finding_filters(repo_id, severity, status, validation, min_confidence, q)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT audit_findings.*, "
            f"(SELECT x.status FROM audit_fixes x WHERE x.finding_id = audit_findings.id "
            f"ORDER BY x.id DESC LIMIT 1) AS fix_status, "
            f"(SELECT x.pr_url FROM audit_fixes x WHERE x.finding_id = audit_findings.id "
            f"AND x.pr_url IS NOT NULL ORDER BY x.id DESC LIMIT 1) AS fix_pr_url "
            f"FROM audit_findings {where} ORDER BY "
            "CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 "
            "WHEN 'low' THEN 3 ELSE 4 END, confidence DESC LIMIT ?",
            (*params, limit),
        ).fetchall()]


def get_finding(finding_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audit_findings WHERE id = ?", (finding_id,)).fetchone()
    return dict(row) if row else None


# ---------- AI fix attempts ----------


def create_fix(finding_id: int, repo_id: int) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO audit_fixes (finding_id, repo_id) VALUES (?, ?)",
            (finding_id, repo_id),
        )
        return cur.lastrowid


def finish_fix(fix_id: int, status: str, **fields) -> None:
    allowed = {"branch", "pr_url", "summary", "error"}
    sets = ["status = ?", "finished_at = datetime('now')"]
    params: list = [status]
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k} = ?")
            params.append(v)
    params.append(fix_id)
    with get_db() as conn:
        conn.execute(f"UPDATE audit_fixes SET {', '.join(sets)} WHERE id = ?", params)


def get_fix(fix_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audit_fixes WHERE id = ?", (fix_id,)).fetchone()
    return dict(row) if row else None


def latest_fix_for_finding(finding_id: int) -> dict | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM audit_fixes WHERE finding_id = ? ORDER BY id DESC LIMIT 1",
            (finding_id,),
        ).fetchone()
    return dict(row) if row else None


def set_issue_url(finding_id: int, url: str) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE audit_findings SET issue_url = ? WHERE id = ?", (url, finding_id))


def open_findings_for_repo(repo_id: int, severity: str | None = None,
                           source: str | None = None,
                           limit: int = 30) -> list[dict]:
    clauses, params = ["repo_id = ?", "status = 'open'"], [repo_id]
    if severity:
        clauses.append("severity = ?"); params.append(severity)
    if source:
        clauses.append("source = ?"); params.append(source)
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM audit_findings WHERE {' AND '.join(clauses)} "
            "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
            "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END LIMIT ?",
            (*params, limit),
        ).fetchall()]


def fix_running_for_finding(finding_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM audit_fixes WHERE finding_id = ? AND status = 'running' LIMIT 1",
            (finding_id,),
        ).fetchone()
    return row is not None


def update_finding(finding_id: int, status: str) -> bool:
    if status not in FINDING_STATUSES:
        return False
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE audit_findings SET status=? WHERE id=?", (status, finding_id)
        )
        return cur.rowcount > 0


def mark_notified(finding_ids: list[int]) -> None:
    if not finding_ids:
        return
    with get_db() as conn:
        conn.execute(
            f"UPDATE audit_findings SET notified=1 WHERE id IN ({','.join('?' * len(finding_ids))})",
            finding_ids,
        )


def findings_for_job(job_id: int) -> list[dict]:
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_findings WHERE job_id = ?", (job_id,)
        ).fetchall()]


def stale_open_findings(repo_id: int, current_job_id: int) -> list[dict]:
    """Open findings not seen by the latest completed audit."""
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_findings WHERE repo_id = ? AND status = 'open' "
            "AND (job_id IS NULL OR job_id != ?)", (repo_id, current_job_id)
        ).fetchall()]


def resolve_findings(finding_ids: list[int]) -> int:
    if not finding_ids:
        return 0
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE audit_findings SET status='resolved' WHERE id IN ({','.join('?' * len(finding_ids))})",
            finding_ids,
        )
        return cur.rowcount


# ---------- webhook events ----------


def record_webhook(delivery_id: str, repo_id: int | None, event: str | None) -> tuple[bool, int | None]:
    """Idempotent insert. Returns (is_new, event_row_id)."""
    try:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO audit_webhook_events (delivery_id, repo_id, event) VALUES (?, ?, ?)",
                (delivery_id, repo_id, event),
            )
            return True, cur.lastrowid
    except Exception:  # noqa: BLE001 - UNIQUE constraint = duplicate delivery
        return False, None


def mark_webhook_processed(event_row_id: int) -> None:
    with get_db() as conn:
        conn.execute(
            "UPDATE audit_webhook_events SET processed=1 WHERE id=?", (event_row_id,)
        )
