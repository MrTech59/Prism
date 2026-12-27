"""Managed git working copies for the security auditor.

Repos are cloned once into a managed directory, then updated with
`git fetch` + `git checkout` — never re-cloned. When the code-exec
backend is "docker", working copies live on the remote docker host
(so scanner containers can bind-mount them read-only) and all git
commands run over SSH. With the "local" backend they live under
data/audit-repos/ on the Prism host.

All repository content is untrusted: we only ever run `git` plumbing
commands (clone/fetch/checkout/diff/show) — never repo scripts.
"""

import asyncio
import logging
import re
import shlex
from pathlib import Path

from ..config import get_settings
from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

REMOTE_ROOT = "/opt/prism-audit"
LOCAL_ROOT = Path(get_settings().upload_dir).parent / "audit-repos"
GIT_TIMEOUT = 180


def backend() -> str:
    return get_app_setting("code_exec_backend") or "local"


def _host() -> str:
    host = get_app_setting("code_exec_host") or get_settings().code_exec_host
    from ..security import validate_ssh_host
    return validate_ssh_host(host)


def repo_dir(repo_id: int) -> str:
    return f"{REMOTE_ROOT}/{repo_id}" if backend() == "docker" else str(LOCAL_ROOT / str(repo_id))


def _clone_url(repo: dict) -> str:
    """https clone URL, with token embedded only when needed. The token
    is never logged — callers must not log this value."""
    url = repo["repo_url"]
    token = repo.get("github_token") or get_app_setting("github_token")
    if token and url.startswith("https://github.com/"):
        return url.replace("https://github.com/", f"https://x-access-token:{token}@github.com/", 1)
    return url


def _scrub(text: str, repo: dict) -> str:
    token = repo.get("github_token") or get_app_setting("github_token") or ""
    if token:
        text = text.replace(token, "***")
    return text


async def _ssh(host: str, cmd: str, timeout: int = GIT_TIMEOUT) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new", host, cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def _local(cmd: str, cwd: str, timeout: int = GIT_TIMEOUT) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "bash", "-c", cmd, cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def _git(repo: dict, *args: str, check: bool = True) -> tuple[int, str]:
    """Run `git <args>` inside the repo working copy."""
    d = repo_dir(repo["id"])
    if backend() == "docker":
        full = f"cd {shlex.quote(d)} && git " + " ".join(shlex.quote(a) for a in args)
        code, out = await _ssh(_host(), full)
    else:
        Path(d).mkdir(parents=True, exist_ok=True)
        full = "git " + " ".join(shlex.quote(a) for a in args)
        code, out = await _local(full, cwd=d)
    out = _scrub(out, repo)
    if check and code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({code}): {out.strip()[:400]}")
    return code, out


async def ensure_clone(repo: dict) -> str:
    """Clone if missing, else fetch. Returns HEAD sha of default branch."""
    d = repo_dir(repo["id"])
    branch = repo.get("default_branch") or "main"
    if backend() == "docker":
        code, out = await _ssh(_host(), f"test -d {shlex.quote(d)}/.git && echo yes || echo no")
        exists = out.strip() == "yes"
        if not exists:
            await _ssh(_host(), f"mkdir -p {REMOTE_ROOT}")
            url = _clone_url(repo)
            code, out = await _ssh(
                _host(),
                f"git clone --quiet {shlex.quote(url)} {shlex.quote(d)}",
                timeout=600,
            )
            if code != 0:
                raise RuntimeError(f"clone failed: {_scrub(out, repo).strip()[:400]}")
    else:
        Path(d).mkdir(parents=True, exist_ok=True)
        exists = (Path(d) / ".git").exists()
        if not exists:
            url = _clone_url(repo)
            proc = await asyncio.create_subprocess_exec(
                "git", "clone", "--quiet", url, d,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), 600)
            if proc.returncode != 0:
                raise RuntimeError(f"clone failed: {_scrub(out_b.decode('utf-8','replace'), repo).strip()[:400]}")
    # fetch + resolve default branch head
    await _git(repo, "fetch", "--quiet", "origin", branch)
    _, sha = await _git(repo, "rev-parse", f"origin/{branch}")
    return sha.strip()


async def checkout(repo: dict, sha: str) -> None:
    await _git(repo, "fetch", "--quiet", "origin", sha)
    await _git(repo, "checkout", "--quiet", "--force", sha)


async def head_sha(repo: dict) -> str:
    _, out = await _git(repo, "rev-parse", "HEAD")
    return out.strip()


async def changed_files(repo: dict, old_sha: str | None, new_sha: str) -> list[str]:
    """Files changed between the last audited commit and this one."""
    if not old_sha or old_sha == new_sha:
        return []
    code, out = await _git(repo, "diff", "--name-only", old_sha, new_sha, check=False)
    if code != 0:
        return []
    return [l.strip() for l in out.splitlines() if l.strip()]


async def read_snippet(repo: dict, path: str, start: int, end: int) -> str:
    """Read lines start..end of a file at the checked-out commit."""
    path = _safe_rel(path)
    end = min(int(end), int(start) + 80)
    start = max(1, int(start))
    if backend() == "docker":
        cmd = (
            f"cd {shlex.quote(repo_dir(repo['id']))} && "
            f"git show HEAD:{shlex.quote(path)} 2>/dev/null | sed -n '{start},{end}p'"
        )
        code, out = await _ssh(_host(), cmd, timeout=30)
    else:
        try:
            p = _local_target(repo, path)
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            out = "\n".join(lines[start - 1:end])
            code = 0
        except Exception as exc:  # noqa: BLE001
            return f"(unreadable: {exc})"
    return out if code == 0 else "(file not found at this commit)"


MAX_FILE_BYTES = 200_000


def _safe_rel(path: str) -> str:
    """Normalize a repo-relative path; reject traversal/abs/symlink-prone names."""
    path = str(path)[:500]
    if "\x00" in path or "\n" in path or "\r" in path:
        raise ValueError("invalid path")
    path = path.replace("\\", "/")
    if path.startswith("/src/"):
        path = path[5:]
    path = path.lstrip("/")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or ".git" in parts:
        raise ValueError("invalid path")
    return "/".join(parts)


def _local_target(repo: dict, path: str) -> Path:
    """Resolve a working-tree path and ensure it cannot escape via symlink."""
    base = Path(repo_dir(repo["id"])).resolve()
    target = (base / path).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError("path escapes repository") from exc
    return target


def _remote_guard(d: str, path: str, body: str) -> str:
    """Wrap a remote repo command with a canonical-path containment check."""
    qbase = shlex.quote(d)
    qpath = shlex.quote(path)
    return (
        f"cd {qbase} 2>/dev/null || exit 1; "
        f"base=$(realpath -m .) || exit 1; "
        f"target=$(realpath -m {qpath}) || exit 1; "
        f"case \"$target\" in \"$base\"|\"$base\"/*) ;; "
        f"*) echo 'path escapes repository' >&2; exit 1;; esac; "
        f"{body}"
    )


async def read_file(repo: dict, path: str) -> str:
    """Read a whole working-tree file (capped)."""
    path = _safe_rel(path)
    d = repo_dir(repo["id"])
    if backend() == "docker":
        cmd = _remote_guard(
            d, path,
            f"head -c {MAX_FILE_BYTES} {shlex.quote(path)} 2>/dev/null",
        )
        code, out = await _ssh(_host(), cmd, timeout=30)
        return out if code == 0 else "(file not found)"
    try:
        return _local_target(repo, path).read_text(
            encoding="utf-8", errors="replace")[:MAX_FILE_BYTES]
    except ValueError as exc:
        return f"(unreadable: {exc})"
    except Exception as exc:  # noqa: BLE001
        return f"(unreadable: {exc})"


async def write_file(repo: dict, path: str, content: str) -> None:
    """Overwrite a working-tree file. Content travels base64-encoded so
    arbitrary bytes/quotes survive the SSH hop."""
    import base64
    path = _safe_rel(path)
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("content too large")
    b64 = base64.b64encode(content.encode("utf-8")).decode()
    d = repo_dir(repo["id"])
    parent = str(Path(path).parent)
    if backend() == "docker":
        body = (
            f"mkdir -p {shlex.quote(parent)} && "
            f"echo {b64} | base64 -d > {shlex.quote(path)}"
        )
        cmd = _remote_guard(d, path, body)
        code, out = await _ssh(_host(), cmd, timeout=30)
        if code != 0:
            raise RuntimeError(f"write failed: {_scrub(out, repo).strip()[:200]}")
    else:
        p = _local_target(repo, path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Re-check after mkdir in case a parent was a dangling symlink.
        _local_target(repo, path)
        p.write_text(content, encoding="utf-8")


async def search(repo: dict, pattern: str, max_results: int = 20) -> str:
    """Bounded grep over the checked-out tree (fixed-string)."""
    if backend() == "docker":
        cmd = (
            f"cd {shlex.quote(repo_dir(repo['id']))} && "
            f"grep -rInF --exclude-dir=.git {shlex.quote(pattern[:200])} . 2>/dev/null | head -{max_results}"
        )
        _, out = await _ssh(_host(), cmd, timeout=60)
        return out.strip() or "(no matches)"
    # local: use git grep (respects the checkout, fast)
    _, out = await _git(repo, "grep", "-InF", pattern[:200], check=False)
    lines = [l for l in out.splitlines() if l.strip()][:max_results]
    return "\n".join(lines) or "(no matches)"


def parse_repo_url(url: str) -> tuple[str, str] | None:
    """Extract (owner, name) from a GitHub URL. Returns None if invalid."""
    url = url.strip().rstrip("/")
    url = re.sub(r"\.git$", "", url)
    m = re.match(r"^(?:https?://|git@)github\.com[:/]([^/]+)/([^/]+)/?$", url)
    if not m:
        return None
    owner, name = m.group(1), m.group(2)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        return None
    return owner, name
