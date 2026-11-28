"""Code execution tool: runs Python snippets either in a local
subprocess on the server or inside a Docker container on the remote
docker host (over SSH). Backend + image are configurable in settings.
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


async def _docker(code: str) -> str:
    image = get_app_setting("code_exec_image") or "prism-code:latest"
    host = get_app_setting("code_exec_host") or "root@192.168.3.137"
    # Try python3 then python so slim/distroless-style images both work
    inner = "if command -v python3 >/dev/null 2>&1; then exec python3 -; elif command -v python >/dev/null 2>&1; then exec python -; else echo 'no python in image' >&2; exit 127; fi"
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        host,
        f"docker run --rm -i --network none {image} sh -c {inner!r}",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(
            proc.communicate(code.encode()), DOCKER_TIMEOUT
        )
        return _fmt(proc.returncode, out)
    except asyncio.TimeoutError:
        proc.kill()
        return f"Timed out after {DOCKER_TIMEOUT}s"
    except Exception as exc:  # noqa: BLE001
        return f"Docker execution error: {exc}"


def _fmt(code: int | None, out: bytes) -> str:
    text = out.decode("utf-8", "replace")[:MAX_OUTPUT]
    return f"exit {code}\n{text}" if text.strip() else f"exit {code} (no output)"


async def run_code(code: str) -> str:
    backend = get_app_setting("code_exec_backend") or "local"
    log.info("run_code backend=%s len=%d", backend, len(code))
    if backend == "docker":
        return await _docker(code)
    return await _local(code)


TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "run_code",
            "description": "Execute a Python script and return its output. Use for calculations, data processing, file generation, testing code, or anything requiring computation. The script runs with a time limit; print results to stdout.",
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
]
