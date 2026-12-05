"""Core-compatible shell tool. The host only invokes Docker Compose."""
import argparse
import json
from pathlib import Path
import subprocess

from core.tools.base import Tool, ToolError

ROOT = Path(__file__).resolve().parents[2]


class ShellTool(Tool):
    name = "shell"
    description = "Run Bash or PowerShell 7 in an offline Linux container at /workspace."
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

    def execute(self, command, shell="bash", timeout=30):
        if shell not in ("bash", "pwsh") or type(timeout) is not int or not 1 <= timeout <= 120:
            raise ToolError("Expected bash or pwsh and a timeout of 1–120 seconds")
        request = json.dumps({"command": command, "shell": shell, "timeout": timeout})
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
        return json.loads(result.stdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=ShellTool.description)
    parser.add_argument("command")
    parser.add_argument("--shell", choices=["bash", "pwsh"], default="bash")
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    print(json.dumps(ShellTool().execute(**vars(args)), ensure_ascii=False))
