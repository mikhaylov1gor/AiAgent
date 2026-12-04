"""Run a tool round trip through the configured gateway and sandbox."""
import asyncio
import json

from core.llm import GatewayClient
from core.tools import ToolRegistry
from infra.sandbox.tool import ShellTool


async def main():
    client = GatewayClient()
    tools = ToolRegistry([ShellTool()])
    messages = [{"role": "user", "content":
                 "Use the shell tool once with Bash command 'printf infra-ok'. "
                 "Then reply with the command output."}]
    first = await client.complete(messages, tools.schemas())
    messages.append(first.message)
    calls = first.message.get("tool_calls", [])
    if len(calls) != 1 or calls[0]["function"]["name"] != "shell":
        raise RuntimeError("Expected one shell tool call")
    call = calls[0]
    output = await tools.execute("shell", call["function"]["arguments"])
    result = json.loads(output)
    if result["exit_code"] != 0 or result["stdout"].strip() != "infra-ok":
        raise RuntimeError("Unexpected shell output")
    messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
    final = await client.complete(messages)
    if "infra-ok" not in (final.message.get("content") or ""):
        raise RuntimeError("Expected the shell output in the final answer")
    print(json.dumps({"result": "ok", "usage": [first.usage, final.usage]}))


if __name__ == "__main__":
    asyncio.run(main())
