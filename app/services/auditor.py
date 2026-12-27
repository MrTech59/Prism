"""Security auditor orchestrator.

- Job queue: persistent audit_jobs table drained by a single asyncio
  worker (MAX_CONCURRENT=1). Jobs survive restarts — 'running' jobs are
  re-queued on startup.
- Triggers: manual API call, GitHub webhook (HMAC-verified, idempotent
  via delivery_id), and a polling fallback that asks the GitHub API for
  the branch head on an interval.
- Pipeline per job: fetch+checkout commit -> semgrep/gitleaks/osv ->
  normalize+upsert findings -> resolve stale -> AI triage -> bounded
  investigation of top findings -> notifications.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets as _secrets
from datetime import datetime, timedelta, timezone

import httpx

from ..db import get_db
from ..settings_store import get_app_setting, set_app_setting
from . import audit_ai, audit_git, audit_scanners, audit_store, telegram

log = logging.getLogger(__name__)

MAX_CONCURRENT = 1
POLL_SECONDS = 60
JOB_RETRIES = 2
AI_BUDGET_PER_AUDIT = True  # investigations capped inside audit_ai

GH_API = "https://api.github.com"


# ---------- repo management ----------


def _gen_webhook_secret() -> str:
    return _secrets.token_hex(20)


async def register_repo(repo_url: str, scan_interval_hours: int = 24,
                        github_token: str | None = None,
                        enabled: bool = True) -> dict:
    parsed = audit_git.parse_repo_url(repo_url)
    if not parsed:
        raise ValueError("Not a valid GitHub repository URL "
                         "(expected https://github.com/owner/repo)")
    owner, name = parsed
    clean_url = f"https://github.com/{owner}/{name}"
    repo_id = audit_store.create_repo(
        owner, name, clean_url, "main", scan_interval_hours,
        _gen_webhook_secret(), github_token, enabled,
    )
    repo = audit_store.get_repo(repo_id)
    # discover default branch + verify access
    try:
        branch, sha = await _github_head(repo)
        repo["default_branch"] = branch or "main"
        repo["last_commit_sha"] = sha
        audit_store.update_repo(repo_id, {
            "default_branch": repo["default_branch"],
            "last_commit_sha": sha,
            "status": "ready",
            "status_detail": None,
            "next_audit_at": _next_audit(repo["scan_interval_hours"]).isoformat(),
        })
    except Exception as exc:  # noqa: BLE001
        audit_store.update_repo(repo_id, {"status": "error", "status_detail": str(exc)[:300]})
        raise ValueError(f"Cannot access repository (check URL/token): {exc}") from exc
    return audit_store.get_repo(repo_id)


async def _github_head(repo: dict) -> tuple[str, str]:
    """(default_branch, head_sha) via the GitHub API."""
    token = repo.get("github_token") or get_app_setting("github_token")
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        r = await client.get(f"{GH_API}/repos/{repo['owner']}/{repo['name']}")
        if r.status_code != 200:
            raise RuntimeError(f"GitHub API {r.status_code}: {r.text[:200]}")
        branch = r.json().get("default_branch") or "main"
        c = await client.get(
            f"{GH_API}/repos/{repo['owner']}/{repo['name']}/commits/{branch}")
        if c.status_code != 200:
            raise RuntimeError(f"GitHub commits API {c.status_code}")
        return branch, c.json().get("sha", "")


async def trigger_audit(repo_id: int, commit_sha: str | None = None,
                        trigger: str = "manual") -> dict:
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise ValueError("Repository not found")
    if not commit_sha:
        commit_sha = repo.get("last_commit_sha") or await _head_via_git(repo)
    job_id, created = audit_store.enqueue_job(repo_id, commit_sha, trigger)
    return {"job_id": job_id, "created": created, "commit_sha": commit_sha}


async def _head_via_git(repo: dict) -> str:
    sha = await audit_git.ensure_clone(repo)
    return sha


def public_repo_view(repo: dict) -> dict:
    """Strip secrets before returning to API consumers."""
    r = dict(repo)
    r.pop("github_token", None)
    r.pop("webhook_secret", None)
    # finding counts by severity for the overview card
    with get_db() as conn:
        counts = {row["severity"]: row["c"] for row in conn.execute(
            "SELECT severity, COUNT(*) c FROM audit_findings "
            "WHERE repo_id = ? AND status = 'open' GROUP BY severity", (repo["id"],)
        ).fetchall()}
        last_job = conn.execute(
            "SELECT id, status, finished_at, duration_s, new_findings, fixed_findings "
            "FROM audit_jobs WHERE repo_id = ? ORDER BY id DESC LIMIT 1", (repo["id"],)
        ).fetchone()
    r["open_findings"] = counts
    r["last_job"] = dict(last_job) if last_job else None
    return r


# ---------- webhook ----------


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


async def handle_webhook(body: bytes, signature: str | None,
                         event: str | None, delivery: str | None) -> dict:
    """Verify + enqueue. Returns {ok, action, detail}."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return {"ok": False, "detail": "invalid JSON"}
    repo_meta = payload.get("repository") or {}
    full_name = repo_meta.get("full_name") or ""
    if "/" not in full_name:
        return {"ok": False, "detail": "no repository in payload"}
    owner, name = full_name.split("/", 1)
    repo = audit_store.get_repo_by_name(owner, name)
    if not repo:
        return {"ok": True, "action": "ignored", "detail": "repo not monitored"}
    secret = repo.get("webhook_secret") or get_app_setting("github_webhook_secret")
    if not secret or not verify_signature(secret, body, signature):
        return {"ok": False, "detail": "bad signature"}
    if not repo.get("enabled"):
        return {"ok": True, "action": "ignored", "detail": "monitoring disabled"}

    # idempotency — GitHub retries deliveries
    delivery_id = delivery or hashlib.sha256(body).hexdigest()
    is_new, event_id = audit_store.record_webhook(delivery_id, repo["id"], event)
    if not is_new:
        return {"ok": True, "action": "duplicate", "detail": "delivery already seen"}

    sha = None
    action = "ignored"
    if event == "push":
        sha = ((payload.get("head_commit") or {}).get("id")
               or ((payload.get("commits") or [{}])[-1] or {}).get("id"))
        action = "push"
    elif event == "release":
        rel = payload.get("release") or {}
        sha = rel.get("target_commitish")
        action = "release"
    elif event == "ping":
        action = "ping"
    if sha and len(sha) >= 7:
        job_id, created = audit_store.enqueue_job(repo["id"], sha, f"webhook:{event or ''}")
        action = "audit_queued" if created else "audit_exists"
        detail = f"job {job_id} for {sha[:12]}"
    else:
        detail = f"event {event} recorded, no commit to audit"
    if event_id:
        audit_store.mark_webhook_processed(event_id)
    return {"ok": True, "action": action, "detail": detail}


# ---------- polling fallback ----------


_last_poll: dict[int, datetime] = {}
POLL_MIN_INTERVAL = timedelta(minutes=15)  # stay well under GitHub's 60/hr unauth limit


async def _poll_repos() -> None:
    repos = [r for r in audit_store.list_repos() if r.get("enabled")]
    now = datetime.now()
    for repo in repos:
        last = _last_poll.get(repo["id"])
        if last and now - last < POLL_MIN_INTERVAL:
            continue
        _last_poll[repo["id"]] = now
        try:
            sha = await _poll_head(repo)
            if not sha:
                continue
            if sha != repo.get("last_commit_sha"):
                job_id, created = audit_store.enqueue_job(repo["id"], sha, "poll")
                if created:
                    log.info("poll detected new commit %s on %s/%s -> job %s",
                             sha[:12], repo["owner"], repo["name"], job_id)
                audit_store.update_repo(repo["id"], {"last_commit_sha": sha})
            # scheduled interval re-audit (also refreshes next_audit_at)
            nxt = repo.get("next_audit_at")
            if nxt:
                try:
                    if now >= datetime.fromisoformat(nxt):
                        sha = repo.get("last_commit_sha")
                        if sha:
                            audit_store.enqueue_job(repo["id"], sha, "schedule")
                        audit_store.update_repo(repo["id"], {
                            "next_audit_at": _next_audit(repo["scan_interval_hours"]).isoformat()})
                except (ValueError, TypeError):
                    pass
        except Exception as exc:  # noqa: BLE001
            log.warning("poll failed for repo %s: %r", repo["id"], exc)


async def _poll_head(repo: dict) -> str | None:
    token = repo.get("github_token") or get_app_setting("github_token")
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    branch = repo.get("default_branch") or "main"
    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        r = await client.get(
            f"{GH_API}/repos/{repo['owner']}/{repo['name']}/commits/{branch}")
        if r.status_code == 200:
            return r.json().get("sha")
        if r.status_code == 404:
            return None
        r.raise_for_status()
    return None


# ---------- job pipeline ----------


async def run_job(job: dict) -> None:
    repo = audit_store.get_repo(job["repo_id"])
    if not repo:
        audit_store.set_job_status(job["id"], "failed", error="repo deleted", finished_at=_now())
        return
    started = datetime.now()
    audit_store.set_job_status(job["id"], "running", started_at=_now())
    audit_store.update_repo(repo["id"], {"status": "scanning", "status_detail": None})
    try:
        # 1. clone-once + fetch, then checkout the audited commit
        await audit_git.ensure_clone(repo)
        await audit_git.checkout(repo, job["commit_sha"])

        # 2. scanners (clear prior attempt's scan rows first)
        with get_db() as conn:
            conn.execute("DELETE FROM audit_scans WHERE job_id = ?", (job["id"],))
        scan = await audit_scanners.run_all(repo, job["id"])
        all_findings = [f for group in scan["findings"].values() for f in group]

        # 3. upsert + dedupe
        new_ids, seen_fps = [], set()
        for f in all_findings:
            fid, is_new = audit_store.upsert_finding(
                repo["id"], job["id"], f, job["commit_sha"], repo.get("default_branch") or "main")
            seen_fps.add(f["fingerprint"])
            if is_new:
                new_ids.append(fid)

        # 4. resolve findings absent from this scan — but only for
        # scanners that actually ran successfully, so a failed scanner
        # can't mass-resolve its own findings
        ok_sources = {"semgrep": "semgrep", "gitleaks": "gitleaks",
                      "osv-scanner": "osv-scanner"}
        good = {ok_sources[n] for n, (st, _, _) in scan["status"].items() if st == "done"}
        stale = [s for s in audit_store.stale_open_findings(repo["id"], job["id"])
                 if s.get("source") in good]
        fixed = audit_store.resolve_findings([s["id"] for s in stale])

        # 5. AI triage (bounded)
        verdicts = await audit_ai.triage(repo, all_findings[:audit_ai.MAX_TRIAGE])
        # map verdicts back: triage returns aligned with the list it got
        triaged = all_findings[:audit_ai.MAX_TRIAGE]
        fid_by_fp = {}
        with get_db() as conn:
            for row in conn.execute(
                "SELECT id, fingerprint FROM audit_findings WHERE repo_id = ? AND job_id = ?",
                (repo["id"], job["id"]),
            ).fetchall():
                fid_by_fp[row["fingerprint"]] = row["id"]
        for i, v in enumerate(verdicts):
            if v and i < len(triaged):
                fid = fid_by_fp.get(triaged[i]["fingerprint"])
                if fid:
                    audit_store.apply_ai_verdict(fid, v, repo["id"])

        # mark osv-scanner findings confirmed (known-vuln DB)
        with get_db() as conn:
            conn.execute(
                "UPDATE audit_findings SET validation_status='confirmed' "
                "WHERE repo_id=? AND job_id=? AND source='osv-scanner' "
                "AND validation_status != 'false_positive'",
                (repo["id"], job["id"]),
            )

        # 6. investigations for top significant findings
        candidates = audit_store.list_findings(repo_id=repo["id"], limit=audit_ai.MAX_INVESTIGATE * 4)
        investigated = 0
        for cand in candidates:
            if investigated >= audit_ai.MAX_INVESTIGATE:
                break
            if cand["severity"] not in ("critical", "high") or cand["status"] != "open":
                continue
            if cand.get("validation_status") == "false_positive":
                continue
            result = await audit_ai.investigate(repo, cand)
            if result:
                audit_store.store_investigation(cand["id"], result)
            investigated += 1

        # 7. notifications
        await _notify(repo, job["id"], new_ids, fixed)

        duration = (datetime.now() - started).total_seconds()
        stats = {"scanners": scan["status"], "total_findings": len(all_findings)}
        audit_store.set_job_status(
            job["id"], "done", finished_at=_now(), duration_s=round(duration, 1),
            new_findings=len(new_ids), fixed_findings=fixed, stats=json.dumps(stats),
            error=None)
        audit_store.update_repo(repo["id"], {
            "last_audit_at": _now(),
            "last_commit_sha": job["commit_sha"],
            "status": "ready",
            "status_detail": None,
            "next_audit_at": _next_audit(repo["scan_interval_hours"]).isoformat(),
        })
        log.info("audit job %s done: repo=%s/%s commit=%s findings=%d new=%d fixed=%d",
                 job["id"], repo["owner"], repo["name"], job["commit_sha"][:12],
                 len(all_findings), len(new_ids), fixed)
    except Exception as exc:  # noqa: BLE001
        log.exception("audit job %s failed", job["id"])
        attempt = job.get("attempt", 0)
        if attempt < JOB_RETRIES:
            audit_store.set_job_status(job["id"], "queued", error=repr(exc)[:500],
                                       attempt=attempt + 1)
        else:
            audit_store.set_job_status(job["id"], "failed", finished_at=_now(),
                                       error=repr(exc)[:500])
            audit_store.update_repo(repo["id"], {"status": "error",
                                                 "status_detail": repr(exc)[:300]})
            await telegram.send_message(
                f"⚠️ Security audit failed\n\n{repo['owner']}/{repo['name']}\n{repr(exc)[:300]}")


async def _notify(repo: dict, job_id: int, new_ids: list[int], fixed: int) -> None:
    """Telegram on new critical/high findings + resolved summary.
    Unchanged findings are never re-notified (notified flag)."""
    try:
        if new_ids:
            with get_db() as conn:
                rows = conn.execute(
                    f"SELECT id, severity, title FROM audit_findings WHERE id IN "
                    f"({','.join('?' * len(new_ids))}) AND severity IN ('critical','high') "
                    "AND notified = 0",
                    new_ids,
                ).fetchall()
            if rows:
                lines = [f"🚨 {repo['owner']}/{repo['name']} — new findings:"]
                for r in rows[:10]:
                    lines.append(f"• [{r['severity'].upper()}] {r['title'][:120]}")
                await telegram.send_message("\n".join(lines)[:3900])
                audit_store.mark_notified([r["id"] for r in rows])
        if fixed:
            await telegram.send_message(
                f"✅ {repo['owner']}/{repo['name']} — {fixed} finding(s) resolved in latest audit")
    except Exception as exc:  # noqa: BLE001
        log.warning("audit notify failed: %r", exc)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_audit(interval_hours: int) -> datetime:
    return datetime.now() + timedelta(hours=max(1, interval_hours))


# ---------- runner ----------


async def _worker() -> None:
    running = 0
    while True:
        try:
            if running < MAX_CONCURRENT:
                job = audit_store.next_queued_job()
                if job:
                    audit_store.set_job_status(job["id"], "running")
                    running += 1
                    try:
                        await run_job(job)
                    finally:
                        running -= 1
                    continue
            await _poll_repos()
        except Exception as exc:  # noqa: BLE001
            log.warning("audit worker error: %r", exc)
        await asyncio.sleep(POLL_SECONDS)


def start() -> asyncio.Task:
    n = audit_store.recover_running_jobs()
    if n:
        log.info("re-queued %d interrupted audit jobs", n)
    return asyncio.create_task(_worker())


# ---------- chat/MCP-facing tools ----------


def _summarize_repo(r: dict) -> str:
    counts = r.get("open_findings") or {}
    sev = ", ".join(f"{k}:{v}" for k, v in counts.items()) or "none"
    return (f"#{r['id']} {r['owner']}/{r['name']} [{r['status']}] "
            f"branch={r['default_branch']} last_audit={r.get('last_audit_at') or 'never'} "
            f"open={sev}")


async def handle_tool(name: str, args: dict) -> dict:
    """Dispatch for chat tool calls. Returns {ok, content|error}."""
    try:
        if name == "audit_list_repos":
            repos = [public_repo_view(r) for r in audit_store.list_repos()]
            if not repos:
                return {"ok": True, "content": "No repositories registered for security auditing."}
            return {"ok": True, "content": "\n".join(_summarize_repo(r) for r in repos)}
        if name == "audit_trigger":
            repo_id = int(args.get("repo_id") or 0)
            res = await trigger_audit(repo_id)
            return {"ok": True, "content": json.dumps(res)}
        if name == "audit_findings":
            repo_id = int(args.get("repo_id") or 0) or None
            sev = args.get("severity")
            sev = sev if sev in audit_store.SEVERITIES else None
            status = args.get("status")
            findings = audit_store.list_findings(
                repo_id=repo_id, severity=sev, status=status, limit=30)
            if not findings:
                return {"ok": True, "content": "No matching findings."}
            total = audit_store.count_findings(repo_id=repo_id, severity=sev, status=status)
            lines = []
            for f in findings:
                loc = f"{f.get('file_path')}:{f.get('start_line')}" if f.get("file_path") else (f.get("cve") or "")
                lines.append(f"[{f['severity'].upper()}/{f['validation_status']}] {f['title'][:100]} ({loc})")
            content = "\n".join(lines)
            params = []
            if repo_id:
                params.append(f"repo={repo_id}")
            if sev:
                params.append(f"severity={sev}")
            if status:
                params.append(f"status={status}")
            link = "/#/security?tab=findings" + ("&" + "&".join(params) if params else "")
            if total > len(findings):
                content += (f"\n\nShowing {len(findings)} of {total} findings. "
                            f"Full interactive list (filterable, with evidence): {link}")
            else:
                content += f"\n\nFull interactive list (filterable, with evidence): {link}"
            return {"ok": True, "content": content}
        if name == "audit_status":
            jobs = audit_store.list_jobs(limit=10)
            if not jobs:
                return {"ok": True, "content": "No audit jobs yet."}
            lines = [f"job#{j['id']} repo={j['repo_id']} {j['status']} commit={j['commit_sha'][:10]} trigger={j['trigger']}" for j in jobs]
            return {"ok": True, "content": "\n".join(lines)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}
    return {"ok": False, "error": f"unknown tool {name}"}


TOOL_DEFS = [
    {"type": "function", "function": {
        "name": "audit_list_repos",
        "description": "List GitHub repositories registered for security auditing, with status and open finding counts.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "audit_findings",
        "description": "List security findings from audits. Filter by repo_id, severity (critical|high|medium|low|info), status (open|acknowledged|resolved|false_positive). Results are capped at 30; when truncated the response includes a dashboard link — always share that link with the user so they can see the full list.",
        "parameters": {"type": "object", "properties": {
            "repo_id": {"type": "integer"},
            "severity": {"type": "string"},
            "status": {"type": "string"},
        }}}},
    {"type": "function", "function": {
        "name": "audit_trigger",
        "description": "Trigger a security audit of a monitored repository now.",
        "parameters": {"type": "object", "properties": {
            "repo_id": {"type": "integer"},
        }, "required": ["repo_id"]}}},
    {"type": "function", "function": {
        "name": "audit_status",
        "description": "Show recent security audit jobs and their status.",
        "parameters": {"type": "object", "properties": {}}}},
]


# ---------- webhook auto-registration + audit config ----------

WEBHOOK_EVENTS = ["push", "release"]


def audit_config() -> dict:
    """Non-secret auditor settings shown in the UI."""
    return {
        "public_url": get_app_setting("audit_public_url") or "",
        "semgrep_rules": get_app_setting("audit_semgrep_rules") or "",
    }


def set_audit_config(public_url: str | None, semgrep_rules: str | None) -> None:
    if public_url is not None:
        set_app_setting("audit_public_url", public_url.strip().rstrip("/"))
    if semgrep_rules is not None:
        set_app_setting("audit_semgrep_rules", semgrep_rules)


def _gh_headers(repo: dict) -> dict:
    token = repo.get("github_token") or get_app_setting("github_token")
    headers = {"Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def register_webhook(repo_id: int) -> dict:
    """Create (or update) the GitHub webhook for a monitored repo."""
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise ValueError("Repository not found")
    if not (repo.get("github_token") or get_app_setting("github_token")):
        raise ValueError("A GitHub token is required — set one on the repo or in Settings → Advanced")
    base = get_app_setting("audit_public_url")
    if not base:
        raise ValueError("Set the auditor public URL first (Repositories tab → Webhook setup)")
    webhook_url = f"{base.rstrip('/')}/audit/webhook"
    secret = repo.get("webhook_secret")
    if not secret:
        secret = _gen_webhook_secret()
        audit_store.update_repo(repo_id, {"webhook_secret": secret})
        repo["webhook_secret"] = secret
    payload = {
        "name": "web",
        "active": True,
        "events": WEBHOOK_EVENTS,
        "config": {
            "url": webhook_url,
            "content_type": "json",
            "secret": secret,
            "insecure_ssl": "0",
        },
    }
    hook_id = repo.get("webhook_hook_id")
    method = "PATCH" if hook_id else "POST"
    path = (f"/repos/{repo['owner']}/{repo['name']}/hooks/{hook_id}"
            if hook_id else f"/repos/{repo['owner']}/{repo['name']}/hooks")
    async with httpx.AsyncClient(timeout=20, headers=_gh_headers(repo)) as client:
        r = await client.request(method, f"{GH_API}{path}", json=payload)
        if r.status_code not in (200, 201):
            raise ValueError(f"GitHub API {r.status_code}: {r.text[:300]}")
        new_id = r.json().get("id", hook_id)
    audit_store.update_repo(repo_id, {"webhook_hook_id": new_id})
    return {"ok": True, "hook_id": new_id, "url": webhook_url, "events": WEBHOOK_EVENTS}


async def unregister_webhook(repo_id: int) -> dict:
    repo = audit_store.get_repo(repo_id)
    if not repo:
        raise ValueError("Repository not found")
    hook_id = repo.get("webhook_hook_id")
    if hook_id:
        async with httpx.AsyncClient(timeout=20, headers=_gh_headers(repo)) as client:
            r = await client.delete(
                f"{GH_API}/repos/{repo['owner']}/{repo['name']}/hooks/{hook_id}")
            if r.status_code not in (200, 204, 404):
                raise ValueError(f"GitHub API {r.status_code}: {r.text[:300]}")
    audit_store.update_repo(repo_id, {"webhook_hook_id": None})
    return {"ok": True}
