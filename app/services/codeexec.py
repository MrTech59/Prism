"""Code/shell execution tools: run Python or bash inside Docker
containers on the remote docker host (over SSH).

All commands run in /workspace — a persistent directory on the docker
host bind-mounted into every container, so files survive between calls.
Backend (local/docker), image, and network mode are configurable in
settings. Network defaults to "none" for isolation; set
code_exec_network=bridge to allow pip/npm/git clone etc.
"""

import asyncio
import logging
import tempfile
from pathlib import Path

from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

LOCAL_TIMEOUT = 30
DOCKER_TIMEOUT = 120
MAX_OUTPUT = 8000
WORKSPACE_HOST_DIR = "/opt/prism-workspace"
DEFAULT_IMAGE = "prism-dev:latest"
DEFAULT_HOST = "root@192.168.3.137"


def _settings() -> tuple[str, str, str, str]:
    backend = get_app_setting("code_exec_backend") or "local"
    image = get_app_setting("code_exec_image") or DEFAULT_IMAGE
    host = get_app_setting("code_exec_host") or DEFAULT_HOST
    network = get_app_setting("code_exec_network") or "none"
    return backend, image, host, network


async def _local(code: str) -> str:
    with tempfile.TemporaryDirectory(prefix="prism-code-") as d:
        script = Path(d) / "script.py"
        script.write_text(code)
        try:
            proc = await asyncio.create_subprocess_exec(
                "python3", str(script),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=d,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), LOCAL_TIMEOUT)
            return _fmt(proc.returncode, out)
        except asyncio.TimeoutError:
            proc.kill()
            return f"Timed out after {LOCAL_TIMEOUT}s"
        except Exception as exc:  # noqa: BLE001
            return f"Execution error: {exc}"


async def _ssh_docker(host: str, remote_cmd: str, stdin_data: bytes | None) -> tuple[int | None, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        host, remote_cmd,
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(
        proc.communicate(stdin_data), DOCKER_TIMEOUT
    )
    return proc.returncode, out


def _docker_cmd(image: str, network: str, container_cmd: str) -> str:
    net = "bridge" if network == "bridge" else "none"
    return (
        f"docker run --rm -i --network {net} "
        f"-v {WORKSPACE_HOST_DIR}:/workspace -w /workspace "
        f"{image} {container_cmd}"
    )


async def _docker(image: str, host: str, network: str, container_cmd: str, stdin_data: bytes) -> str:
    try:
        code, out = await _ssh_docker(host, _docker_cmd(image, network, container_cmd), stdin_data)
        return _fmt(code, out)
    except asyncio.TimeoutError:
        return f"Timed out after {DOCKER_TIMEOUT}s"
    except Exception as exc:  # noqa: BLE001
        return f"Docker execution error: {exc}"


async def run_code(code: str) -> str:
    backend, image, host, network = _settings()
    log.info("run_code backend=%s image=%s net=%s len=%d", backend, image, network, len(code))
    if backend == "docker":
        # python3 if present, else python; script read from stdin
        inner = (
            "if command -v python3 >/dev/null 2>&1; then exec python3 -; "
            "elif command -v python >/dev/null 2>&1; then exec python -; "
            "else echo 'no python in image' >&2; exit 127; fi"
        )
        return await _docker(image, host, network, f"sh -c {inner!r}", code.encode())
    return await _local(code)


async def run_shell(command: str, description: str = "") -> str:
    backend, image, host, network = _settings()
    log.info("run_shell backend=%s image=%s net=%s cmd=%r", backend, image, network, command[:120])
    if backend == "docker":
        return await _docker(image, host, network, "bash -s", command.encode())
    # local shell fallback: run via bash -c
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), DOCKER_TIMEOUT)
        return _fmt(proc.returncode, out)
    except asyncio.TimeoutError:
        proc.kill()
        return f"Timed out after {DOCKER_TIMEOUT}s"
    except Exception as exc:  # noqa: BLE001
        return f"Shell execution error: {exc}"


def _fmt(code: int | None, out: bytes) -> str:
    text = out.decode("utf-8", "replace")[:MAX_OUTPUT]
    return f"exit {code}\n{text}" if text.strip() else f"exit {code} (no output)"


CODE_TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "run_code",
            "description": "Execute a Python script and return its output. Runs in /workspace (persistent across calls) inside a Docker container when docker backend is selected. Use for calculations, data processing, file generation, testing code. The script runs with a time limit; print results to stdout. Files written to /workspace persist for later calls.",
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
            "description": "Execute a bash shell command and return its output. Runs in /workspace (persistent) inside a Docker container when docker backend is selected. Use for file operations, git, builds, package installs (if network enabled), running scripts, listing directories. Chain commands with &&, pipes, etc.",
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
