"""Delegate coding tasks to WrongStack (wstack), an autonomous coding
agent, running inside a memory-capped Docker container on the remote
docker host.

The agent gets a real edit/run/verify loop with its own permission
policy (--yolo within the container). Only admins should reach this —
the tool is only offered to admin users in chat.py.
"""

import asyncio
import base64
import logging

from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

CODER_TIMEOUT = 1500  # agent loops take minutes
MAX_OUTPUT = 12000
DEFAULT_HOST = "root@192.168.3.137"
DEFAULT_IMAGE = "prism-dev:latest"
DEFAULT_PROVIDER = "vllm"
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
WS_ROOT = "/opt/prism-coder"
ALLOWED_PREFIXES = ("/opt/prism-coder", "/opt/prism-workspace", "/opt/prism-audit")

_lock = asyncio.Lock()


def _host_dir(directory: str) -> str:
    """Resolve the tool's directory arg to a host path on the docker host."""
    directory = (directory or "default").strip() or "default"
    if directory.startswith("/"):
        if ".." in directory.split("/"):
            raise ValueError("directory must not contain '..'")
        for prefix in ALLOWED_PREFIXES:
            if directory == prefix or directory.startswith(prefix + "/"):
                return directory
        raise ValueError(
            f"directory must be a name under {WS_ROOT} or start with one of: "
            + ", ".join(ALLOWED_PREFIXES)
        )
    # slug: no traversal, no weird chars
    name = "".join(ch for ch in directory if ch.isalnum() or ch in "-_.")
    if not name or name in (".", ".."):
        name = "default"
    return f"{WS_ROOT}/{name}"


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


async def delegate(task: str, directory: str = "default", on_progress=None) -> str:
    """Run a coding task through wstack. Returns the agent's transcript tail.

    on_progress, if given, is called with each interesting stdout line as
    the agent works (used to stream live progress into chat).
    """
    host_dir = _host_dir(directory)
    host = get_app_setting("code_exec_host") or DEFAULT_HOST
    image = get_app_setting("coder_image") or DEFAULT_IMAGE
    provider = get_app_setting("coder_provider") or DEFAULT_PROVIDER
    model = get_app_setting("coder_model") or DEFAULT_MODEL

    task_b64 = base64.b64encode(task.encode()).decode()
    remote = (
        f"mkdir -p {host_dir} && "
        f"docker run --rm --memory=3g --memory-swap=3g --cpus=1.5 "
        f"--network bridge "
        f"-v /root/.wrongstack:/root/.wrongstack "
        f"-v {host_dir}:/work -w /work "
        f"{image} "
        f"/root/.wrongstack/bin/wstack \"$(echo {task_b64} | base64 -d)\" "
        f"--provider {provider} --model {model} --yolo"
    )
    log.info("delegate_to_coder dir=%s task=%.80r", host_dir, task)

    if _lock.locked():
        return "Another coding task is already running — wait for it to finish."
    async with _lock:
        lines: list[str] = []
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
                    proc.kill()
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
            return f"Coding agent error: {exc}"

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
                "running in a Docker container on the remote host. Use for "
                "multi-file changes, bug fixes, features, refactors, or anything "
                "requiring a real edit-run-verify loop on a repository. Do NOT "
                "use for simple questions, lookups, or single commands — use "
                "run_code/run_shell for those. The agent works inside a "
                "persistent workspace; pass 'directory' to continue work in "
                "the same place across calls. Tasks take several minutes."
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
