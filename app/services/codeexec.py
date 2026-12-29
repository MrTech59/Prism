"""Code/shell execution tools.

Secure defaults:
- Backend is isolated Docker (``code_exec_backend=docker``).
- Containers run as a non-root UID/GID (default 1000:1000, configurable),
  with all capabilities dropped, ``no-new-privileges``, a read-only PID
  limit, memory/CPU caps and a writable /tmp tmpfs only.
- Network is disabled (``code_exec_network=none``) unless an admin opts in.
- The Docker socket is never mounted; only an explicitly configured
  workspace directory is bind-mounted (per-user for regular accounts).
- Local host execution is disabled unless an administrator explicitly
  approves it via the dedicated settings confirmation flag.

All permissions are enforced server-side; tool definitions alone never
grant access.
"""

import asyncio
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from ..config import get_settings
from ..security import (
    redact_text,
    validate_image_ref,
    validate_ssh_host,
    validate_workspace_root,
)
from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

LOCAL_TIMEOUT = 30
DOCKER_TIMEOUT = 120
MAX_OUTPUT = 8000
MAX_CODE_CHARS = 200_000
MAX_COMMAND_CHARS = 20_000
WORKSPACE_HOST_DIR = "/opt/prism-workspace"
DEFAULT_IMAGE = "prism-dev:latest"
DEFAULT_BACKEND = "docker"
DEFAULT_NETWORK = "none"
DEFAULT_CONTAINER_USER = "1000:1000"
CONTAINER_MEMORY = "1g"
CONTAINER_CPUS = "1"
CONTAINER_PIDS = "256"

# Local Docker aliases: empty/local/localhost means "run docker on this host".
_LOCAL_HOSTS = {"", "local", "localhost"}


def _configured_host() -> str:
    return get_app_setting("code_exec_host") or get_settings().code_exec_host


def _settings() -> tuple[str, str, str, str]:
    raw_backend = (get_app_setting("code_exec_backend") or DEFAULT_BACKEND).strip().lower()
    backend = raw_backend if raw_backend in ("docker", "local") else "docker"
    image = get_app_setting("code_exec_image") or DEFAULT_IMAGE
    host = _configured_host()
    raw_net = (get_app_setting("code_exec_network") or DEFAULT_NETWORK).strip().lower()
    network = "bridge" if raw_net == "bridge" else "none"
    return backend, image, host, network


def _container_user() -> str:
    raw = (get_app_setting("code_exec_user") or DEFAULT_CONTAINER_USER).strip()
    parts = raw.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return DEFAULT_CONTAINER_USER
    if parts[0] == "0" or parts[1] == "0":
        return DEFAULT_CONTAINER_USER
    return raw


def _workspace_root() -> str:
    raw = get_app_setting("code_exec_workspace_root") or WORKSPACE_HOST_DIR
    return validate_workspace_root(raw)


def _workspace_for_user(user: dict) -> str:
    root = _workspace_root()
    if user.get("role") == "admin":
        return root
    uid = int(user["id"])
    return f"{root}/users/{uid}"


def local_execution_approved() -> bool:
    return get_app_setting("code_exec_allow_local") == "1"


def check_exec_permission(user: dict | None) -> None:
    """Server-side execution authorization. Raises PermissionError."""
    if not user or not user.get("role"):
        raise PermissionError("Authentication required for code execution")
    if get_app_setting("coding_mode") != "1":
        raise PermissionError("Code execution is disabled")
    is_admin = user.get("role") == "admin"
    if not is_admin and get_app_setting("code_exec_allow_users") != "1":
        raise PermissionError("Code execution is restricted to administrators")
    backend, _, _, _ = _settings()
    if backend == "local":
        if not is_admin:
            raise PermissionError("Unrestricted local execution is restricted to administrators")
        if not local_execution_approved():
            raise PermissionError(
                "Unrestricted local execution is disabled; use the isolated Docker "
                "backend or have an administrator explicitly approve it"
            )


def tools_available_for(user: dict | None) -> bool:
    """Whether run_code/run_shell should be offered to this user."""
    if not user or get_app_setting("coding_mode") != "1":
        return False
    is_admin = user.get("role") == "admin"
    if not is_admin and get_app_setting("code_exec_allow_users") != "1":
        return False
    backend, _, _, _ = _settings()
    if backend == "local":
        return is_admin and local_execution_approved()
    return True


async def _terminate(proc, process_group: bool = False) -> None:
    try:
        if process_group and os.name != "nt":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _local_env() -> dict[str, str]:
    allow = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP",
             "SYSTEMROOT", "SystemRoot", "PATHEXT", "USERPROFILE")
    env = {k: os.environ[k] for k in allow if k in os.environ}
    env.setdefault("HOME", os.path.expanduser("~"))
    return env


def _prepare_local_workspace(host_dir: str) -> Path:
    p = Path(host_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


async def _local(code: str, workspace: str) -> str:
    with tempfile.TemporaryDirectory(prefix="prism-code-") as d:
        script = Path(d) / "script.py"
        script.write_text(code, encoding="utf-8")
        python = shutil.which("python3") or sys.executable or "python"
        try:
            proc = await asyncio.create_subprocess_exec(
                python, str(script),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=workspace,
                env=_local_env(),
                start_new_session=True,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), LOCAL_TIMEOUT)
            return _fmt(proc.returncode, out)
        except asyncio.TimeoutError:
            await _terminate(proc, process_group=True)
            return f"Timed out after {LOCAL_TIMEOUT}s"
        except Exception as exc:  # noqa: BLE001
            return f"Execution error: {redact_text(str(exc))}"


async def _ssh_docker(host: str, remote_cmd: str, stdin_data: bytes | None) -> tuple[int | None, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        host, remote_cmd,
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(stdin_data), DOCKER_TIMEOUT)
    except asyncio.TimeoutError:
        await _terminate(proc)
        raise
    return proc.returncode, out


def _docker_argv(workspace_host_dir: str, container_user: str, image: str,
                 network: str, container_argv: list[str],
                 container_name: str | None = None) -> list[str]:
    """Build a hardened ``docker run`` argv. No docker socket, non-root user."""
    net = "bridge" if network == "bridge" else "none"
    validate_workspace_root(workspace_host_dir)
    validate_image_ref(image)
    name_args: list[str] = []
    if container_name:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container_name):
            raise ValueError("Invalid container name")
        name_args = ["--name", container_name]
    return [
        "docker", "run", "--rm", *name_args, "-i",
        "--network", net,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", CONTAINER_PIDS,
        "--memory", CONTAINER_MEMORY,
        "--memory-swap", CONTAINER_MEMORY,
        "--cpus", CONTAINER_CPUS,
        "--user", container_user,
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
        "--env", "HOME=/tmp",
        "--volume", f"{workspace_host_dir}:/workspace:rw",
        "--workdir", "/workspace",
        image,
        *container_argv,
    ]


def _docker_cmd(image: str, network: str, container_cmd: str,
                workspace_host_dir: str = WORKSPACE_HOST_DIR,
                container_user: str = DEFAULT_CONTAINER_USER) -> str:
    """Backwards-compatible string form of the hardened docker command."""
    argv = _docker_argv(
        workspace_host_dir, container_user, image, network,
        shlex.split(container_cmd),
    )
    return shlex.join(argv)


async def _cleanup_container(host: str, container_name: str) -> None:
    """Force-remove a timed-out container so remote work cannot keep running."""
    argv = ["docker", "rm", "-f", container_name]
    try:
        if host in _LOCAL_HOSTS:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=10)
        else:
            ssh_host = validate_ssh_host(host)
            if not ssh_host:
                return
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                ssh_host, shlex.join(argv),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(), timeout=10)
    except Exception:  # noqa: BLE001 - best-effort cleanup
        pass


async def _prepare_remote_workspace(host: str, workspace_host_dir: str, container_user: str) -> None:
    uid = container_user.split(":")[0]
    gid = container_user.split(":")[1]
    cmd = (
        f"mkdir -p {shlex.quote(workspace_host_dir)} && "
        f"chown -R {shlex.quote(uid)}:{shlex.quote(gid)} {shlex.quote(workspace_host_dir)} "
        "2>/dev/null || true"
    )
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        host, cmd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        await asyncio.wait_for(proc.communicate(), timeout=15)
    except asyncio.TimeoutError:
        await _terminate(proc)


async def _docker(image: str, host: str, network: str, container_argv: list[str],
                  stdin_data: bytes, workspace_host_dir: str, container_user: str) -> str:
    container_name = f"prism-exec-{secrets.token_hex(8)}"
    try:
        image = validate_image_ref(image)
        argv = _docker_argv(workspace_host_dir, container_user, image, network,
                            container_argv, container_name=container_name)
    except ValueError as exc:
        return f"Docker execution error: {redact_text(str(exc))}"

    try:
        if host in _LOCAL_HOSTS:
            _prepare_local_workspace(workspace_host_dir)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(stdin_data), DOCKER_TIMEOUT)
            except asyncio.TimeoutError:
                await _terminate(proc)
                await _cleanup_container(host, container_name)
                return f"Timed out after {DOCKER_TIMEOUT}s"
            return _fmt(proc.returncode, out)

        host = validate_ssh_host(host)
        await _prepare_remote_workspace(host, workspace_host_dir, container_user)
        code, out = await _ssh_docker(host, shlex.join(argv), stdin_data)
        return _fmt(code, out)
    except asyncio.TimeoutError:
        await _cleanup_container(host, container_name)
        return f"Timed out after {DOCKER_TIMEOUT}s"
    except ValueError as exc:
        return f"Docker execution error: {redact_text(str(exc))}"
    except Exception as exc:  # noqa: BLE001
        return f"Docker execution error: {redact_text(str(exc))}"


async def run_code(code: str, user: dict | None = None) -> str:
    try:
        check_exec_permission(user)
        backend, image, host, network = _settings()
        workspace = _workspace_for_user(user)  # type: ignore[arg-type]
        container_user = _container_user()
    except PermissionError as exc:
        return f"Permission denied: {exc}"
    except ValueError as exc:
        return f"Execution error: {exc}"
    if len(code) > MAX_CODE_CHARS:
        return "Execution error: code exceeds size limit"
    log.info("run_code backend=%s image=%s net=%s len=%d user=%s", backend, image,
             network, len(code), user.get("id") if user else None)
    if backend == "docker":
        # python3 if present, else python; script read from stdin
        inner = (
            "if command -v python3 >/dev/null 2>&1; then exec python3 -; "
            "elif command -v python >/dev/null 2>&1; then exec python -; "
            "else echo 'no python in image' >&2; exit 127; fi"
        )
        return await _docker(image, host, network, ["sh", "-c", inner],
                             code.encode(), workspace, container_user)
    try:
        workspace_path = str(_prepare_local_workspace(workspace))
    except OSError as exc:
        return f"Execution error: {redact_text(str(exc))}"
    return await _local(code, workspace_path)


async def run_shell(command: str, description: str = "", user: dict | None = None) -> str:
    try:
        check_exec_permission(user)
        backend, image, host, network = _settings()
        workspace = _workspace_for_user(user)  # type: ignore[arg-type]
        container_user = _container_user()
    except PermissionError as exc:
        return f"Permission denied: {exc}"
    except ValueError as exc:
        return f"Execution error: {exc}"
    if len(command) > MAX_COMMAND_CHARS:
        return "Execution error: command exceeds size limit"
    log.info("run_shell backend=%s image=%s net=%s cmd=%r user=%s", backend, image,
             network, redact_text(command[:120]), user.get("id") if user else None)
    if backend == "docker":
        return await _docker(image, host, network, ["bash", "-s"],
                             command.encode(), workspace, container_user)

    # Local shell only after explicit admin approval (enforced above).
    try:
        workspace_path = str(_prepare_local_workspace(workspace))
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=workspace_path,
            env=_local_env(),
            start_new_session=True,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), DOCKER_TIMEOUT)
        except asyncio.TimeoutError:
            await _terminate(proc, process_group=True)
            return f"Timed out after {DOCKER_TIMEOUT}s"
        return _fmt(proc.returncode, out)
    except Exception as exc:  # noqa: BLE001
        return f"Shell execution error: {redact_text(str(exc))}"


def _fmt(code: int | None, out: bytes) -> str:
    text = (out or b"").decode("utf-8", "replace")[:MAX_OUTPUT]
    return f"exit {code}\n{text}" if text.strip() else f"exit {code} (no output)"


CODE_TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "run_code",
            "description": "Execute a Python script and return its output. Runs in an isolated, non-root Docker container with no network access unless an admin enabled it; files written to /workspace persist for later calls. Use for calculations, data processing, file generation, testing code. The script runs with a time limit; print results to stdout.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Complete Python script to execute"},
                    "description": {"type": "string", "description": "One-line summary of what the code does"},
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Execute a bash shell command and return its output. Runs in an isolated, non-root Docker container in /workspace (persistent) with no network access unless an admin enabled it. Use for file operations and running scripts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command(s) to execute"},
                    "description": {"type": "string", "description": "One-line summary of what the command does"},
                },
                "required": ["command"],
            },
        },
    },
]

# backwards-compatible alias used by chat.py
TOOL_DEFS = CODE_TOOL_DEFS
