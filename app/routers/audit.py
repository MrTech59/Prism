"""Security auditor API.

/auth'd routes manage repos, trigger audits, and query findings/jobs.
The /webhook route is unauthenticated by design — GitHub can't send our
bearer token; authenticity is proven by the HMAC-SHA256 signature.
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import current_user, require_admin, require_auth
from ..services import audit_fix, audit_store, auditor

# Audit repositories/findings/jobs are global security data: every audit
# route is admin-only. The GitHub webhook stays unauthenticated by design
# (HMAC signature is its authentication).
router = APIRouter(prefix="/audit", tags=["audit"], dependencies=[Depends(require_admin)])
webhook_router = APIRouter(prefix="/audit", tags=["audit"])


class RepoIn(BaseModel):
    repo_url: str = Field(min_length=5, max_length=300)
    scan_interval_hours: int = Field(default=24, ge=1, le=720)
    github_token: str | None = None
    enabled: bool = True


class RepoPatch(BaseModel):
    enabled: bool | None = None
    scan_interval_hours: int | None = Field(default=None, ge=1, le=720)
    default_branch: str | None = None
    github_token: str | None = None
    webhook_secret: str | None = None
    semgrep_rules: str | None = None  # custom YAML rules; "" clears


class FindingPatch(BaseModel):
    status: str


# ---------- repos ----------


@router.get("/repos")
def list_repos():
    return {"repos": [auditor.public_repo_view(r) for r in audit_store.list_repos()]}


@router.post("/repos")
async def add_repo(body: RepoIn, admin: dict = Depends(require_admin)):
    try:
        repo = await auditor.register_repo(
            body.repo_url, body.scan_interval_hours,
            body.github_token, body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "repo": auditor.public_repo_view(repo)}


@router.get("/repos/{repo_id}")
def repo_detail(repo_id: int):
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    view = auditor.public_repo_view(repo)
    view["jobs"] = audit_store.list_jobs(repo_id=repo_id, limit=20)
    view["findings_summary"] = _severity_counts(repo_id)
    return view


def _severity_counts(repo_id: int) -> dict:
    from ..db import get_db
    with get_db() as conn:
        return {r["severity"]: r["c"] for r in conn.execute(
            "SELECT severity, COUNT(*) c FROM audit_findings "
            "WHERE repo_id=? AND status='open' GROUP BY severity", (repo_id,)
        ).fetchall()}


@router.patch("/repos/{repo_id}")
def patch_repo(repo_id: int, body: RepoPatch, admin: dict = Depends(require_admin)):
    fields = body.model_dump(exclude_none=True)
    if "enabled" in fields:
        fields["enabled"] = int(fields["enabled"])
    # secrets: empty string clears
    if "github_token" in fields and fields["github_token"] == "":
        fields["github_token"] = None
    if "semgrep_rules" in fields and fields["semgrep_rules"] == "":
        fields["semgrep_rules"] = None
    if not audit_store.update_repo(repo_id, fields):
        raise HTTPException(status_code=404, detail="Repo not found")
    return {"ok": True}


@router.delete("/repos/{repo_id}")
def remove_repo(repo_id: int, admin: dict = Depends(require_admin)):
    if not audit_store.delete_repo(repo_id):
        raise HTTPException(status_code=404, detail="Repo not found")
    return {"ok": True}


@router.post("/repos/{repo_id}/audit")
async def audit_now(repo_id: int, admin: dict = Depends(require_admin)):
    try:
        return await auditor.trigger_audit(repo_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/repos/{repo_id}/webhook-info")
def webhook_info(repo_id: int, admin: dict = Depends(require_admin)):
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    return {
        "webhook_url_path": "/audit/webhook",
        "secret": repo.get("webhook_secret"),
        "events": ["push", "release", "ping"],
        "content_type": "application/json",
    }


# ---------- auditor config (public URL + global semgrep rules) ----------


class AuditConfigIn(BaseModel):
    public_url: str | None = None
    semgrep_rules: str | None = None


@router.get("/config")
def get_audit_config(admin: dict = Depends(require_admin)):
    return auditor.audit_config()


@router.put("/config")
def put_audit_config(body: AuditConfigIn, admin: dict = Depends(require_admin)):
    auditor.set_audit_config(body.public_url, body.semgrep_rules)
    return {"ok": True}


# ---------- webhook auto-registration ----------


@router.post("/repos/{repo_id}/webhook-register")
async def webhook_register(repo_id: int, admin: dict = Depends(require_admin)):
    try:
        return await auditor.register_webhook(repo_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/repos/{repo_id}/webhook")
async def webhook_unregister(repo_id: int, admin: dict = Depends(require_admin)):
    try:
        return await auditor.unregister_webhook(repo_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------- SARIF export ----------

_SARIF_LEVEL = {"critical": "error", "high": "error", "medium": "warning",
                "low": "note", "info": "note"}


@router.get("/repos/{repo_id}/sarif")
def repo_sarif(repo_id: int):
    """Export findings as SARIF 2.1.0 for CI dashboards / code scanning."""
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    findings = audit_store.list_findings(repo_id=repo_id, limit=5000)
    rules, seen = [], set()
    results = []
    for f in findings:
        fp = f.get("fingerprint") or f["id"]
        if fp not in seen:
            seen.add(fp)
            rules.append({
                "id": fp,
                "name": f["title"][:120],
                "shortDescription": {"text": f["title"][:200]},
                "properties": {"severity": f["severity"], "source": f["source"]},
            })
        loc = None
        if f.get("file_path"):
            loc = {"physicalLocation": {
                "artifactLocation": {"uri": f["file_path"]},
                "region": {"startLine": f.get("start_line") or 1,
                           "endLine": f.get("end_line") or f.get("start_line") or 1},
            }}
        results.append({
            "ruleId": fp,
            "level": _SARIF_LEVEL.get(f["severity"], "warning"),
            "message": {"text": f["explanation"] or f["title"]},
            "locations": [loc] if loc else [],
            "properties": {
                "status": f["status"], "severity": f["severity"],
                "confidence": f.get("confidence"), "cwe": f.get("cwe"),
                "cve": f.get("cve"), "source": f["source"],
            },
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "Prism Auditor",
                    "version": "1.0",
                    "informationUri": "https://github.com/MrTech59/Prism",
                    "rules": rules,
                },
            },
            "results": results,
        }],
    }


# ---------- findings ----------


@router.get("/findings")
def findings(repo_id: int | None = None, severity: str | None = None,
             status: str | None = None, validation: str | None = None,
             min_confidence: int | None = None, q: str | None = None,
             limit: int = 200):
    if severity and severity not in audit_store.SEVERITIES:
        raise HTTPException(status_code=400, detail="invalid severity")
    limit = max(1, min(limit, 1000))
    return {"findings": audit_store.list_findings(
        repo_id=repo_id, severity=severity, status=status,
        validation=validation, min_confidence=min_confidence, q=q, limit=limit)}


@router.get("/findings/{finding_id}")
def finding_detail(finding_id: int):
    f = audit_store.get_finding(finding_id)
    if not f:
        raise HTTPException(status_code=404, detail="Finding not found")
    f["fix"] = audit_store.latest_fix_for_finding(finding_id)
    return f


@router.patch("/findings/{finding_id}")
def patch_finding(finding_id: int, body: FindingPatch, admin: dict = Depends(require_admin)):
    if not audit_store.update_finding(finding_id, body.status):
        raise HTTPException(status_code=400, detail="invalid status or finding not found")
    return {"ok": True}


@router.post("/findings/{finding_id}/fix", status_code=202)
async def fix_finding(finding_id: int, admin: dict = Depends(require_admin)):
    """Kick off an AI-generated fix branch + PR for this finding."""
    import asyncio
    finding = audit_store.get_finding(finding_id)
    if not finding:
        raise HTTPException(status_code=404, detail="Finding not found")
    repo = audit_store.get_repo(finding["repo_id"])
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    if finding.get("status") in ("resolved", "false_positive"):
        raise HTTPException(status_code=400, detail="Finding is already closed")
    if audit_store.fix_running_for_finding(finding_id):
        raise HTTPException(status_code=409, detail="A fix is already running for this finding")
    fix_id = audit_store.create_fix(finding_id, repo["id"])
    asyncio.create_task(audit_fix.run_fix(fix_id, repo, finding))
    return {"ok": True, "fix_id": fix_id}


@router.get("/fixes/{fix_id}")
def fix_status(fix_id: int):
    fix = audit_store.get_fix(fix_id)
    if not fix:
        raise HTTPException(status_code=404, detail="Fix not found")
    return fix


@router.post("/findings/{finding_id}/issue", status_code=201)
async def finding_issue(finding_id: int, admin: dict = Depends(require_admin)):
    """Open a GitHub issue documenting this finding."""
    finding = audit_store.get_finding(finding_id)
    if not finding:
        raise HTTPException(status_code=404, detail="Finding not found")
    repo = audit_store.get_repo(finding["repo_id"])
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    if finding.get("issue_url"):
        return {"ok": True, "issue_url": finding["issue_url"], "existing": True}
    url = await audit_fix.create_issue(repo, finding)
    if not url:
        raise HTTPException(
            status_code=400,
            detail="Could not create issue — check the repo's GitHub token "
                   "(needs repo scope) in Settings → Advanced.")
    audit_store.set_issue_url(finding_id, url)
    return {"ok": True, "issue_url": url}


@router.post("/fix-batch", status_code=202)
async def fix_batch(repo_id: int, severity: str | None = None,
                    source: str | None = None, limit: int = 25,
                    admin: dict = Depends(require_admin)):
    """One agent pass + one PR for many open findings on a repo."""
    import asyncio
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    findings = audit_store.open_findings_for_repo(
        repo_id, severity=severity, source=source,
        limit=min(limit, 30))
    if not findings:
        raise HTTPException(status_code=400, detail="No open findings match")
    running = [f for f in findings if audit_store.fix_running_for_finding(f["id"])]
    if running:
        raise HTTPException(
            status_code=409,
            detail=f"{len(running)} finding(s) already have a fix running")
    fix_ids = [audit_store.create_fix(f["id"], repo_id) for f in findings]
    asyncio.create_task(audit_fix.run_batch(repo, findings, fix_ids))
    return {"ok": True, "fix_ids": fix_ids, "count": len(findings)}


# ---------- jobs / history ----------


@router.get("/jobs")
def jobs(repo_id: int | None = None, limit: int = 50):
    limit = max(1, min(limit, 500))
    return {"jobs": audit_store.list_jobs(repo_id=repo_id, limit=limit)}


@router.get("/jobs/{job_id}")
def job_detail(job_id: int):
    job = audit_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job["scans"] = _scans_for_job(job_id)
    job["findings"] = audit_store.findings_for_job(job_id)
    return job


def _scans_for_job(job_id: int):
    from ..db import get_db
    with get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_scans WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()]


@router.get("/history/{repo_id}")
def history(repo_id: int, limit: int = 20):
    """Per-commit audit history. Each job carries new_findings /
    fixed_findings counts computed against the previous scan."""
    if not audit_store.get_repo(repo_id):
        raise HTTPException(status_code=404, detail="Repo not found")
    limit = max(1, min(limit, 500))
    return {"repo_id": repo_id, "jobs": audit_store.list_jobs(repo_id=repo_id, limit=limit)}


# ---------- webhook (unauthenticated; HMAC is the auth) ----------


@webhook_router.post("/webhook")
async def github_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get("x-hub-signature-256")
    event = request.headers.get("x-github-event")
    delivery = request.headers.get("x-github-delivery")
    result = await auditor.handle_webhook(body, signature, event, delivery)
    if not result.get("ok"):
        # bad signature -> 401; malformed payloads get a quiet 200 so
        # GitHub doesn't retry them forever
        if result.get("detail") == "bad signature":
            raise HTTPException(status_code=401, detail="bad signature")
        return {"ok": True, "action": "ignored", "detail": result.get("detail")}
    return result
