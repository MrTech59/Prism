"""Delegate coding tasks to WrongStack (wstack), an autonomous coding
agent, running inside a memory-capped, non-root Docker container.

Admin-only. Local execution is never used for this tool. The Docker
socket is never mounted and only the validated workspace directory is
bind-mounted at /work.
"""

import asyncio
import base64
import logging
import re
import secrets
import shlex

from ..config import get_settings
from ..security import redact_text, validate_image_ref, validate_ssh_host
from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

CODER_TIMEOUT = 1500  # agent loops take minutes
MAX_OUTPUT = 12000
DEFAULT_IMAGE = "prism-dev:latest"
DEFAULT_PROVIDER = "vllm"
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
WS_ROOT = "/opt/prism-coder"
ALLOWED_PREFIXES = ("/opt/prism-coder", "/opt/prism-workspace", "/opt/prism-audit")
CONTAINER_USER = "1000:1000"
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._/:@-]{1,200}$")

_lock = asyncio.Lock()


def _host() -> str:
    return get_app_setting("code_exec_host") or get_settings().code_exec_host


def _host_dir(directory: str) -> str:
    """Resolve the tool's directory arg to a host path on the docker host."""
    directory = (directory or "default").strip() or "default"
    if directory.startswith("/"):
        if ".." in directory.split("/"):
            raise ValueError("directory must not contain '..'")
        if "\x00" in directory or not _SAFE_PATH_RE.fullmatch(directory):
            raise ValueError("directory contains unsafe characters")
        for prefix in ALLOWED_PREFIXES:
            if directory == prefix or directory.startswith(prefix + "/"):
                return directory
        raise ValueError(
            f"directory must be a name under {WS_ROOT} or start with one of: "
            + ", ".join(ALLOWED_PREFIXES)
        )
    # slug: no traversal, no weird chars (only a single path component)
    name = "".join(ch for ch in directory if ch.isalnum() or ch in "-_.")
    if not name or name in (".", ".."):
        name = "default"
    return f"{WS_ROOT}/{name}"


def _check_admin(user: dict | None) -> None:
    if not user or user.get("role") != "admin":
        raise PermissionError("Autonomous coding tools require an administrator account")
    if get_app_setting("coder_enabled") == "0":
        raise PermissionError("Autonomous coding tools are disabled")


# Lines wstack prints that are pure startup noise — everything else is
# shown to the user as live agent progress.
_NOISE_PREFIXES = (
    "WrongStack v", "Built on the wrong stack", "Project:", "Type /help",
    "Director mode", "fleet root", "manifest", "scratchpad", "subagents",
    "›", "ℹ",
)


def _interesting(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return not s.startswith(_NOISE_PREFIXES)


def _coder_docker_argv(host_dir: str, image: str, provider: str, model: str,
                       task_b64: str, container_name: str | None = None) -> list[str]:
    """Build the hardened docker argv for the coding agent."""
    validate_image_ref(image)
    name_args: list[str] = []
    if container_name:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container_name):
            raise ValueError("Invalid container name")
        name_args = ["--name", container_name]
    inner = (
        "wstack_path=/root/.wrongstack/bin/wstack; "
        "if command -v wstack >/dev/null 2>&1; then wstack_path=$(command -v wstack); "
        "elif [ -x /opt/wrongstack/bin/wstack ]; then wstack_path=/opt/wrongstack/bin/wstack; "
        "elif [ ! -x \"$wstack_path\" ]; then "
        "echo 'wstack not available to non-root container user' >&2; exit 127; fi; "
        f"exec \"$wstack_path\" \"$(printf %s {shlex.quote(task_b64)} | base64 -d)\" "
        f"--provider {shlex.quote(provider)} --model {shlex.quote(model)} --yolo"
    )
    return [
        "docker", "run", "--rm", *name_args,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "512",
        "--memory", "3g", "--memory-swap", "3g",
        "--cpus", "1.5",
        "--user", CONTAINER_USER,
        "--network", "bridge",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        "--env", "HOME=/tmp",
        "--volume", f"{host_dir}:/work:rw",
        "--workdir", "/work",
        image,
        "sh", "-c", inner,
    ]


async def _terminate(proc) -> None:
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except Exception:  # noqa: BLE001
        pass


async def delegate(task: str, directory: str = "default", on_progress=None,
                   user: dict | None = None) -> str:
    """Run a coding task through wstack. Returns the agent's transcript tail.

    on_progress, if given, is called with each interesting stdout line as
    the agent works (used to stream live progress into chat).
    """
    try:
        _check_admin(user)
    except PermissionError as exc:
        return f"Permission denied: {exc}"
    try:
        host_dir = _host_dir(directory)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    host = validate_ssh_host(_host())
    if not host or host in ("local", "localhost"):
        return "Coding agent error: code_exec_host must be configured for a Docker host"
    image = get_app_setting("coder_image") or DEFAULT_IMAGE
    provider = (get_app_setting("coder_provider") or DEFAULT_PROVIDER).strip()
    model = (get_app_setting("coder_model") or DEFAULT_MODEL).strip()
    if not _SAFE_ARG_RE.fullmatch(provider):
        return "Coding agent error: invalid provider setting"
    if not _SAFE_ARG_RE.fullmatch(model):
        return "Coding agent error: invalid model setting"
    try:
        image = validate_image_ref(image)
    except ValueError as exc:
        return f"Coding agent error: {redact_text(str(exc))}"

    task_b64 = base64.b64encode(task.encode("utf-8")).decode("ascii")
    container_name = f"prism-coder-{secrets.token_hex(8)}"
    docker_argv = _coder_docker_argv(host_dir, image, provider, model, task_b64,
                                     container_name=container_name)
    remote = (
        f"mkdir -p {shlex.quote(host_dir)} && "
        f"(chown -R {shlex.quote(CONTAINER_USER.split(':')[0])}:{shlex.quote(CONTAINER_USER.split(':')[1])} "
        f"{shlex.quote(host_dir)} 2>/dev/null || true) && "
        + shlex.join(docker_argv)
    )
    async def _cleanup_remote() -> None:
        try:
            p = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                host, f"docker rm -f {shlex.quote(container_name)} 2>/dev/null || true",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.communicate(), timeout=10)
        except Exception:  # noqa: BLE001
            pass

    log.info("delegate_to_coder dir=%s task=%.80r", host_dir, redact_text(task))

    if _lock.locked():
        return "Another coding task is already running — wait for it to finish."
    async with _lock:
        lines: list[str] = []
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                host, remote,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            deadline = asyncio.get_running_loop().time() + CODER_TIMEOUT
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await _terminate(proc)
                    await _cleanup_remote()
                    return f"Coding agent timed out after {CODER_TIMEOUT // 60} minutes."
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), timeout=min(remaining, 5))
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\n")
                lines.append(line)
                if on_progress and _interesting(line):
                    try:
                        on_progress(line)
                    except Exception:  # noqa: BLE001
                        pass
            await proc.wait()
        except Exception as exc:  # noqa: BLE001
            if proc is not None:
                await _terminate(proc)
                await _cleanup_remote()
            return f"Coding agent error: {redact_text(str(exc))}"

    text = "\n".join(lines)
    tail = text[-MAX_OUTPUT:]
    if proc.returncode != 0:
        return f"exit {proc.returncode}\n{tail}"
    return tail or "(coding agent produced no output)"


TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "delegate_to_coder",
            "description": (
                "Hand a coding task to the autonomous coding agent (WrongStack) "
                "running in a sandboxed Docker container on the remote host. "
                "Admin-only. Use for multi-file changes, bug fixes, features, "
                "refactors, or anything requiring a real edit-run-verify loop on "
                "a repository. Pass 'directory' to continue work in the same "
                "place across calls. Tasks take several minutes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "Detailed task description for the coding agent",
                    },
                    "directory": {
                        "type": "string",
                        "description": (
                            "Workspace to work in: a name under the coder root "
                            "(default 'default') or an absolute path under "
                            "/opt/prism-coder, /opt/prism-workspace, or "
                            "/opt/prism-audit"
                        ),
                    },
                    "description": {
                        "type": "string",
                        "description": "One-line summary of the task",
                    },
                },
                "required": ["task"],
            },
        },
    },
]
