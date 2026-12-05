"""Core-compatible shell tool. The host only invokes Docker Compose."""
import argparse
import json
import posixpath
from pathlib import Path
import subprocess

from core.tools.base import Tool, ToolError
from shared.config import ROOT, setting

SANDBOX_WORKSPACE = "/workspace"  # where docker-compose.yml mounts the host workspace
DESCRIPTION = (
    "Run a command in an isolated Linux container: Bash by default, "
    "or PowerShell 7 with shell='pwsh'. The container has no network. "
    "Only the working directory persists between calls. Each output stream is limited "
    "to 8192 bytes. Returns JSON with stdout, stderr, exit_code, timed_out and truncated; "
    "a timed out command has exit code 124."
)


def host_workspace():
    """Host directory that Docker Compose mounts at /workspace."""
    configured = setting("SANDBOX_WORKSPACE")
    return (ROOT / configured).resolve() if configured else ROOT / "docker-data" / "workspace"


def sandbox_cwd(host_dir):
    """Path of a host directory inside the sandbox, or None when the sandbox cannot see it."""
    try:
        relative = Path(host_dir).resolve().relative_to(host_workspace().resolve())
    except ValueError:
        return None
    return posixpath.normpath(posixpath.join(SANDBOX_WORKSPACE, relative.as_posix()))


def shell_tool_for(host_dir):
    """Shell tool whose working directory is the same folder that the file tools use."""
    cwd = sandbox_cwd(host_dir)
    return None if cwd is None else ShellTool(cwd)


class ShellTool(Tool):
    name = "shell"
    description = DESCRIPTION
    parameters = {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "shell": {"type": "string", "enum": ["bash", "pwsh"]},
            "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
        },
        "required": ["command"],
        "additionalProperties": False,
    }

    def __init__(self, cwd=None):
        self.cwd = cwd or SANDBOX_WORKSPACE
        if cwd:
            self.description = (
                f"{DESCRIPTION} The working directory is {cwd}: the same folder that "
                "read_file, write_file and list_dir use, so pass paths relative to it."
            )

    def execute(self, command, shell="bash", timeout=30):
        if shell not in ("bash", "pwsh") or type(timeout) is not int or not 1 <= timeout <= 120:
            raise ToolError("Expected bash or pwsh and a timeout of 1–120 seconds")
        request = json.dumps(
            {"command": command, "shell": shell, "timeout": timeout, "cwd": self.cwd}
        )
        try:
            result = subprocess.run(
                ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
                 "run", "--rm", "--no-deps", "-T", "sandbox"],
                cwd=ROOT, input=request, capture_output=True, encoding="utf-8",
                errors="replace", timeout=timeout + 90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ToolError(f"Docker Compose unavailable: {exc}") from exc
        if result.returncode:
            raise ToolError(f"Sandbox failed: {result.stderr[-2000:]}")
        output = json.loads(result.stdout)
        # An image built before the sandbox learned `cwd` silently ignores the folder.
        if self.cwd != SANDBOX_WORKSPACE and output.get("cwd") != self.cwd:
            raise ToolError("Sandbox image is out of date: run `docker compose build sandbox`")
        return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("command")
    parser.add_argument("--shell", choices=["bash", "pwsh"], default="bash")
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--cwd", help="working directory inside the sandbox (default /workspace)")
    args = parser.parse_args(argv)
    try:
        output = ShellTool(args.cwd).execute(args.command, args.shell, args.timeout)
    except ToolError as exc:
        raise SystemExit(f"Error: {exc}") from None
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
