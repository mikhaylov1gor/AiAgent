"""Core-compatible shell tool. The host only invokes Docker Compose."""
import argparse
import asyncio
import json
from core.tools.base import Tool
from infra.sandbox.executor import _run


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
        return asyncio.run(_run(None, "rw", shell, command, timeout))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=ShellTool.description)
    parser.add_argument("command")
    parser.add_argument("--shell", choices=["bash", "pwsh"], default="bash")
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    print(json.dumps(ShellTool().execute(**vars(args)), ensure_ascii=False))
