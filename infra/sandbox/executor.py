"""Trusted host-side entry point. Await directly so cancellation reaches Docker."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from core.tools.base import ToolError
from infra.sandbox.bind import pinned_directory

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml")]


async def _docker(*args, env=None, data=None, timeout=60):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *args, cwd=ROOT, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ))
    try:
        process = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        process = await spawn
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(data), timeout)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    return process.returncode, stdout, stderr.decode("utf-8", "replace")


async def _checked(*args, **kwargs):
    code, stdout, error = await _docker(*args, **kwargs)
    if code:
        raise ToolError(f"Docker failed: {error[-1500:]}")
    return stdout


async def run_approved(directory: Path, mode: str, shell: str, command: str,
                       timeout: int = 30) -> dict:
    """Execute one approved command; directory is the canonical path shown by Core."""
    with pinned_directory(Path(directory)) as source:
        return await _run(source, mode, shell, command, timeout)


async def _run(directory, mode, shell, command, timeout):
    if mode not in ("ro", "rw") or shell not in ("bash", "pwsh"):
        raise ValueError("Expected ro/rw and bash/pwsh")
    if type(timeout) is not int or not 1 <= timeout <= 120 or not isinstance(command, str):
        raise ValueError("Expected a command string and timeout of 1–120 seconds")
    env = os.environ.copy()
    env["SANDBOX_READ_ONLY"] = "true" if mode == "ro" else "false"
    if directory is not None:
        env["SANDBOX_WORKSPACE"] = str(directory)
    name = "assistant-shell-" + uuid4().hex
    # Start an inert process first. Only send the command after the bind exists.
    start = asyncio.create_task(_checked(
        *COMPOSE, "run", "--rm", "--no-deps", "-d", "-T", "--name", name,
        "--entrypoint", "/bin/sleep", "sandbox", str(timeout + 120), env=env,
    ))
    try:
        await asyncio.shield(start)
        data = json.dumps(dict(command=command, shell=shell, timeout=timeout)).encode()
        raw = await _checked("docker", "exec", "-i", name, "/usr/bin/python3", "-I",
                             "/opt/sandbox/runner.py", data=data, timeout=timeout + 15)
        return json.loads(raw)
    finally:
        # Even cancellation during Compose creation must wait for its outcome
        # before removing the container, otherwise creation can win the race.
        try:
            await asyncio.shield(start)
        finally:
            code, _, error = await _docker("docker", "rm", "-f", name)
            if code and "no such container" not in error.lower():
                raise ToolError(f"Could not confirm removal of {name}: {error[-500:]}")
