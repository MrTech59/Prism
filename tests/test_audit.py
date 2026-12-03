"""Tests for the security auditor: repo parsing, webhook auth/dedup,
job dedup, finding lifecycle, AI verdict capping, secret redaction.

Run: python -m pytest tests/ -v
"""

import hashlib
import hmac
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

# point the DB at a temp file before app modules resolve settings
tmp = tempfile.mkdtemp(prefix="prism-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(tmp) / 'test.db'}"
os.environ["UPLOAD_DIR"] = str(Path(tmp) / "uploads")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
get_settings.cache_clear()
from app.db import init_db  # noqa: E402
init_db()

from app.services import audit_git, audit_scanners, audit_store, auditor  # noqa: E402


@pytest.fixture(autouse=True)
def clean_tables():
    from app.db import get_db
    with get_db() as conn:
        for t in ("audit_findings", "audit_scans", "audit_jobs",
                  "audit_webhook_events", "audit_repos"):
            conn.execute(f"DELETE FROM {t}")
    yield


def _repo(**kw):
    args = dict(owner="octo", name="repo", repo_url="https://github.com/octo/repo",
                branch="main", interval_hours=24, webhook_secret="s3cret",
                github_token=None, enabled=True)
    args.update(kw)
    rid = audit_store.create_repo(**args)
    return audit_store.get_repo(rid)


# ---------- repo URL parsing ----------


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/owner/repo", ("owner", "repo")),
    ("https://github.com/owner/repo/", ("owner", "repo")),
    ("https://github.com/owner/repo.git", ("owner", "repo")),
    ("git@github.com:owner/repo.git", ("owner", "repo")),
    ("http://github.com/Owner.Name/repo-name_1", ("Owner.Name", "repo-name_1")),
])
def test_parse_repo_url(url, expected):
    assert audit_git.parse_repo_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://gitlab.com/owner/repo",
    "https://github.com/owner",
    "not a url",
    "https://github.com/owner/repo/extra",
    "ftp://github.com/o/r",
])
def test_parse_repo_url_invalid(url):
    assert audit_git.parse_repo_url(url) is None


# ---------- webhook signature ----------


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_verify_signature_ok():
    body = b'{"repository":{"full_name":"octo/repo"}}'
    assert auditor.verify_signature("s3cret", body, _sign("s3cret", body))


def test_verify_signature_bad():
    body = b"{}"
    assert not auditor.verify_signature("s3cret", body, _sign("other", body))
    assert not auditor.verify_signature("s3cret", body, None)
    assert not auditor.verify_signature("s3cret", body, "sha1=abc")
    assert not auditor.verify_signature("s3cret", body, "sha256=deadbeef")


@pytest.mark.asyncio
async def test_webhook_queues_audit_and_dedupes():
    repo = _repo()
    body = json.dumps({
        "repository": {"full_name": "octo/repo"},
        "head_commit": {"id": "a" * 40},
    }).encode()
    sig = _sign("s3cret", body)
    r1 = await auditor.handle_webhook(body, sig, "push", "d-1")
    assert r1["ok"] and r1["action"] == "audit_queued"
    # same delivery id -> duplicate, no second job
    r2 = await auditor.handle_webhook(body, sig, "push", "d-1")
    assert r2["action"] == "duplicate"
    # different delivery id, same sha -> job dedup via (repo, sha)
    r3 = await auditor.handle_webhook(body, sig, "push", "d-2")
    assert r3["action"] == "audit_exists"
    jobs = audit_store.list_jobs(repo_id=repo["id"])
    assert len(jobs) == 1 and jobs[0]["trigger"].startswith("webhook")


@pytest.mark.asyncio
async def test_webhook_rejects_bad_signature():
    _repo()
    body = json.dumps({"repository": {"full_name": "octo/repo"},
                       "head_commit": {"id": "b" * 40}}).encode()
    r = await auditor.handle_webhook(body, _sign("wrong", body), "push", "d-x")
    assert not r["ok"] and r["detail"] == "bad signature"
    assert audit_store.list_jobs() == []


@pytest.mark.asyncio
async def test_webhook_ignores_unmonitored():
    body = json.dumps({"repository": {"full_name": "other/repo"}}).encode()
    r = await auditor.handle_webhook(body, "sha256=x", "push", "d-y")
    assert r["ok"] and r["action"] == "ignored"


# ---------- job dedup / recovery ----------


def test_enqueue_dedup_and_retry():
    repo = _repo()
    jid1, c1 = audit_store.enqueue_job(repo["id"], "sha1", "manual")
    jid2, c2 = audit_store.enqueue_job(repo["id"], "sha1", "poll")
    assert jid1 == jid2 and c2 is False
    audit_store.set_job_status(jid1, "failed")
    jid3, c3 = audit_store.enqueue_job(repo["id"], "sha1", "manual")
    assert jid3 == jid1 and c3 is True
    assert audit_store.get_job(jid1)["status"] == "queued"


def test_recover_running_jobs():
    repo = _repo()
    jid, _ = audit_store.enqueue_job(repo["id"], "sha2", "manual")
    audit_store.set_job_status(jid, "running")
    assert audit_store.recover_running_jobs() == 1
    assert audit_store.get_job(jid)["status"] == "queued"


# ---------- findings ----------


def _finding(**kw):
    f = {
        "source": "semgrep", "title": "SQL injection", "severity": "high",
        "confidence": 60, "file_path": "app.py", "start_line": 10,
        "end_line": 12, "code_evidence": "cursor.execute(f\"...\")",
        "fingerprint": "fp1",
    }
    f.update(kw)
    return f


def test_upsert_dedup_and_reopen():
    repo = _repo()
    jid, _ = audit_store.enqueue_job(repo["id"], "sha3", "manual")
    fid1, new1 = audit_store.upsert_finding(repo["id"], jid, _finding(), "sha3", "main")
    assert new1 is True
    fid2, new2 = audit_store.upsert_finding(repo["id"], jid, _finding(), "sha3", "main")
    assert fid2 == fid1 and new2 is False
    # resolved finding reopens when seen again
    audit_store.update_finding(fid1, "resolved")
    _, _ = audit_store.upsert_finding(repo["id"], jid, _finding(), "sha3", "main")
    assert audit_store.get_finding(fid1)["status"] == "open"


def test_stale_resolution_only_for_seen_job():
    repo = _repo()
    j1, _ = audit_store.enqueue_job(repo["id"], "old", "manual")
    audit_store.upsert_finding(repo["id"], j1, _finding(), "old", "main")
    j2, _ = audit_store.enqueue_job(repo["id"], "new", "manual")
    # finding from j1 not re-emitted by j2 -> stale
    stale = audit_store.stale_open_findings(repo["id"], j2)
    assert len(stale) == 1
    assert audit_store.resolve_findings([s["id"] for s in stale]) == 1
    assert audit_store.get_finding(stale[0]["id"])["status"] == "resolved"


def test_ai_verdict_capping():
    repo = _repo()
    jid, _ = audit_store.enqueue_job(repo["id"], "sha4", "manual")
    fid, _ = audit_store.upsert_finding(repo["id"], jid, _finding(), "sha4", "main")
    # AI "confirmed" must be capped at probable — never confirmed
    audit_store.apply_ai_verdict(fid, {"verdict": "confirmed", "confidence": 99,
                                       "explanation": "looks real"}, repo["id"])
    f = audit_store.get_finding(fid)
    assert f["validation_status"] == "probable"
    # false positive flows through
    audit_store.apply_ai_verdict(fid, {"verdict": "false_positive"}, repo["id"])
    f = audit_store.get_finding(fid)
    assert f["validation_status"] == "false_positive" and f["status"] == "false_positive"


# ---------- scanner parsers ----------


def test_parse_semgrep():
    raw = json.dumps({"results": [{
        "check_id": "python.lang.security.audit.eval-detected",
        "path": "app.py", "start": {"line": 5}, "end": {"line": 5},
        "extra": {"message": "eval() use", "severity": "ERROR",
                  "metadata": {"cwe": "CWE-95"}},
    }]})
    out = audit_scanners._parse_semgrep(raw)
    assert len(out) == 1
    f = out[0]
    assert f["severity"] == "high" and f["cwe"] == "CWE-95"
    assert f["file_path"] == "app.py" and f["start_line"] == 5


def test_parse_gitleaks_redacts_secret():
    raw = json.dumps([{
        "Description": "AWS Access Key", "File": "config.py",
        "StartLine": 3, "EndLine": 3, "RuleID": "aws-access-token",
        "Secret": "AKIAIOSFODNN7EXAMPLE", "Match": "aws_key = \"AKIAIOSFODNN7EXAMPLE\"",
    }])
    out = audit_scanners._parse_gitleaks(raw)
    assert len(out) == 1
    f = out[0]
    assert "AKIAIOSFODNN7EXAMPLE" not in (f["code_evidence"] or "")
    assert "CWE-798" in (f["cwe"] or "")


def test_parse_osv():
    raw = json.dumps({"results": [{
        "source": {"path": "package-lock.json"},
        "packages": [{
            "package": {"name": "lodash", "version": "4.17.20", "ecosystem": "npm"},
            "vulnerabilities": [{
                "id": "GHSA-xxxx-yyyy-zzzz",
                "aliases": ["CVE-2021-23337"],
                "summary": "Command injection in lodash",
                "details": "lodash template vulnerable",
                "severity": [{"score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}],
                "affected": [{"ranges": [{"events": [{"introduced": "0"}, {"fixed": "4.17.21"}]}]}],
            }],
        }],
    }]})
    out = audit_scanners._parse_osv(raw)
    assert len(out) == 1
    f = out[0]
    assert f["source"] == "osv-scanner" and f["cve"] == "CVE-2021-23337"
    assert f["confidence"] == 95
    assert "4.17.21" in (f["remediation"] or "")


def test_parse_garbage_returns_empty():
    assert audit_scanners._parse_semgrep("not json") == []
    assert audit_scanners._parse_gitleaks("{") == []
    assert audit_scanners._parse_osv("") == []


# ---------- finding filters ----------


def test_list_findings_filters():
    repo = _repo()
    jid, _ = audit_store.enqueue_job(repo["id"], "sha5", "manual")
    audit_store.upsert_finding(repo["id"], jid, _finding(title="sql"), "sha5", "main")
    audit_store.upsert_finding(repo["id"], jid,
                               _finding(title="xss", severity="low", fingerprint="fp2"), "sha5", "main")
    assert len(audit_store.list_findings(repo_id=repo["id"])) == 2
    assert len(audit_store.list_findings(repo_id=repo["id"], severity="high")) == 1
    assert len(audit_store.list_findings(repo_id=repo["id"], q="xss")) == 1
    assert len(audit_store.list_findings(min_confidence=80)) == 0
