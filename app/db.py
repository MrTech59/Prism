import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT 'New chat',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    model TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS message_attachments (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    attachment_id INTEGER NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
    PRIMARY KEY (message_id, attachment_id)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt TEXT NOT NULL,
    schedule_type TEXT NOT NULL CHECK (schedule_type IN ('daily', 'interval')),
    schedule_value TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used TEXT,
    use_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_repos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_url TEXT NOT NULL,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    default_branch TEXT NOT NULL DEFAULT 'main',
    enabled INTEGER NOT NULL DEFAULT 1,
    scan_interval_hours INTEGER NOT NULL DEFAULT 24,
    webhook_secret TEXT,
    github_token TEXT,
    last_commit_sha TEXT,
    last_audit_at TEXT,
    next_audit_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    status_detail TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(owner, name)
);

CREATE TABLE IF NOT EXISTS audit_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES audit_repos(id) ON DELETE CASCADE,
    commit_sha TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'queued',
    attempt INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    duration_s REAL,
    error TEXT,
    new_findings INTEGER NOT NULL DEFAULT 0,
    fixed_findings INTEGER NOT NULL DEFAULT 0,
    stats TEXT
);

-- one audit per repo+commit regardless of trigger source
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_jobs_dedup
    ON audit_jobs(repo_id, commit_sha);
CREATE INDEX IF NOT EXISTS idx_audit_jobs_status ON audit_jobs(status, id);

CREATE TABLE IF NOT EXISTS audit_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id INTEGER NOT NULL REFERENCES audit_repos(id) ON DELETE CASCADE,
    job_id INTEGER REFERENCES audit_jobs(id) ON DELETE SET NULL,
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    confidence INTEGER NOT NULL DEFAULT 50,
    cwe TEXT,
    cve TEXT,
    file_path TEXT,
    start_line INTEGER,
    end_line INTEGER,
    code_evidence TEXT,
    explanation TEXT,
    prerequisites TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    validation_status TEXT NOT NULL DEFAULT 'unverified',
    remediation TEXT,
    source TEXT NOT NULL,
    branch TEXT,
    commit_sha TEXT,
    ai_analysis TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(repo_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_audit_findings_repo ON audit_findings(repo_id, status, severity);

CREATE TABLE IF NOT EXISTS audit_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES audit_jobs(id) ON DELETE CASCADE,
    scanner TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    findings_count INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    started_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL UNIQUE,
    repo_id INTEGER,
    event TEXT,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    processed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_fixes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL REFERENCES audit_findings(id) ON DELETE CASCADE,
    repo_id INTEGER NOT NULL REFERENCES audit_repos(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'running',
    branch TEXT,
    pr_url TEXT,
    summary TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_fixes_finding ON audit_fixes(finding_id, id);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    pass_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    last_used_at TEXT
);

-- idx_auth_tokens_user is created by _migrate_auth_tokens after old
-- plaintext-token tables have been rebuilt (the legacy table had no id).

CREATE TABLE IF NOT EXISTS registration_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT,
    used_by INTEGER,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS login_requests (
    id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'delivered')),
    approver_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    session_token TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS pairing_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS login_requests (
    id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'delivered')),
    approver_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    session_token TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS pairing_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS token_usage (
    day TEXT NOT NULL,
    user_id INTEGER NOT NULL DEFAULT -1,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, user_id, model)
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    kind TEXT NOT NULL DEFAULT 'task',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    conversation_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    read INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, read, id);

CREATE TABLE IF NOT EXISTS doc_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attachment_id INTEGER NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
    user_id INTEGER,
    chunk_idx INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_doc_chunks_att ON doc_chunks(attachment_id);
CREATE INDEX IF NOT EXISTS idx_doc_chunks_user ON doc_chunks(user_id);

CREATE TABLE IF NOT EXISTS conversation_usage (
    conversation_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (conversation_id, model)
);

CREATE TABLE IF NOT EXISTS prompt_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    name TEXT NOT NULL,
    system_prompt TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def _db_path() -> Path:
    url = get_settings().database_url
    assert url.startswith("sqlite:///"), "only sqlite is supported"
    return Path(url.removeprefix("sqlite:///"))


@contextmanager
def get_db():
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _migrate_auth_tokens(conn: sqlite3.Connection) -> None:
    """Upgrade plaintext-token auth_tokens rows to hashed, expiring sessions."""
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(auth_tokens)")]
    if not cols:
        return
    if "token_hash" in cols:
        # ensure columns added in later releases exist
        if "last_used_at" not in cols:
            conn.execute("ALTER TABLE auth_tokens ADD COLUMN last_used_at TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id, id)")
        return
    ttl_hours = 168
    try:
        ttl_hours = int(get_settings().session_ttl_hours)
    except Exception:  # noqa: BLE001
        pass
    conn.execute("ALTER TABLE auth_tokens RENAME TO auth_tokens_legacy")
    conn.execute("""
        CREATE TABLE auth_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at TEXT NOT NULL,
            last_used_at TEXT
        )
    """)
    rows = conn.execute(
        "SELECT token, user_id, created_at FROM auth_tokens_legacy"
    ).fetchall()
    for row in rows:
        raw = row["token"] or ""
        if not raw:
            continue
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        created = row["created_at"] or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        try:
            expires = (datetime.fromisoformat(created) + timedelta(hours=ttl_hours)).strftime(
                "%Y-%m-%d %H:%M:%S")
        except ValueError:
            expires = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT OR IGNORE INTO auth_tokens (token_hash, user_id, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (token_hash, row["user_id"], created, expires),
        )
    conn.execute("DROP TABLE auth_tokens_legacy")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_auth_tokens_user ON auth_tokens(user_id, id)")


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(SCHEMA)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(conversations)")]
        if "project_id" not in cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN project_id INTEGER")
        # multi-user: NULL user_id = legacy/admin-owned rows
        for table in ("conversations", "projects", "memories",
                      "scheduled_tasks", "attachments"):
            tcols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
            if "user_id" not in tcols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER")
        pcols = [r["name"] for r in conn.execute("PRAGMA table_info(projects)")]
        if "is_shared" not in pcols:
            conn.execute("ALTER TABLE projects ADD COLUMN is_shared INTEGER NOT NULL DEFAULT 0")
        acols = [r["name"] for r in conn.execute("PRAGMA table_info(audit_findings)")]
        if "issue_url" not in acols:
            conn.execute("ALTER TABLE audit_findings ADD COLUMN issue_url TEXT")
        rcols = [r["name"] for r in conn.execute("PRAGMA table_info(audit_repos)")]
        if "semgrep_rules" not in rcols:
            conn.execute("ALTER TABLE audit_repos ADD COLUMN semgrep_rules TEXT")
        if "webhook_hook_id" not in rcols:
            conn.execute("ALTER TABLE audit_repos ADD COLUMN webhook_hook_id INTEGER")
        ccols = [r["name"] for r in conn.execute("PRAGMA table_info(conversations)")]
        if "template_id" not in ccols:
            conn.execute("ALTER TABLE conversations ADD COLUMN template_id INTEGER")
        _migrate_auth_tokens(conn)
        # FTS5 for hybrid document search — optional, skip if unsupported
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS doc_chunks_fts "
                "USING fts5(chunk_id UNINDEXED, text)"
            )
        except sqlite3.OperationalError:
            pass
