import asyncio
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from core.agent_loop import Agent
from core.llm import GatewayClient, GatewayConfig, LLMError, LLMResponse, parse_response
from core.tools import Tool, ToolRegistry, Workspace, create_fs_tools


def tool_call(call_id, name, **args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def calls(*items):
    return LLMResponse({"role": "assistant", "content": None, "tool_calls": list(items)})


def text(content):
    return LLMResponse({"role": "assistant", "content": content})


class ScriptedLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    async def complete(self, messages, tools=None):
        self.requests.append(messages)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class Cancelling(Tool):
    name = "cancel"
    description = "raises CancelledError"

    async def execute(self):
        raise asyncio.CancelledError


class AgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = ToolRegistry(create_fs_tools(Workspace(self.tmp.name)))

    def test_tool_round_trip(self):
        llm = ScriptedLLM(
            calls(tool_call("1", "write_file", path="a.txt", content="hi"), tool_call("2", "read_file", path="a.txt")),
            text("done"),
        )
        agent = Agent(llm, self.registry, system_prompt="sys")
        self.assertEqual(asyncio.run(agent.run("go")), "done")
        second = llm.requests[1]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "tool", "tool"])
        self.assertEqual(second[-1], {"role": "tool", "tool_call_id": "2", "content": "hi"})

    def test_iteration_limit(self):
        llm = ScriptedLLM(*[calls(tool_call(str(i), "list_dir")) for i in range(2)])
        agent = Agent(llm, self.registry, max_iterations=2)
        self.assertIn("лимит", asyncio.run(agent.run("go")))
        self.assertEqual(agent.history[-1]["role"], "assistant")

    def test_llm_error_on_first_step_rolls_back(self):
        agent = Agent(ScriptedLLM(LLMError("down")), self.registry)
        with self.assertRaises(LLMError):
            asyncio.run(agent.run("go"))
        self.assertEqual(agent.history, [])

    def test_interrupted_calls_get_answers(self):
        self.registry.register(Cancelling())
        llm = ScriptedLLM(calls(tool_call("1", "cancel"), tool_call("2", "list_dir")))
        agent = Agent(llm, self.registry)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(agent.run("go"))
        self.assertEqual([m.get("tool_call_id") for m in agent.history[2:]], ["1", "2"])


class GatewayClientTest(unittest.TestCase):
    def serve(self, *replies):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, self.headers.get("Authorization"), json.loads(body)))
                status, payload = replies[len(seen) - 1]
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        config = GatewayConfig(base_url=f"http://127.0.0.1:{server.server_port}/v1", model="m", api_key="test-key")
        return GatewayClient(config), seen

    def test_request_and_retry(self):
        ok = {"choices": [{"message": {"content": "hey"}, "finish_reason": "stop"}]}
        client, seen = self.serve((503, {}), (200, ok))
        response = asyncio.run(client.complete([{"role": "user", "content": "hi"}]))
        self.assertEqual(response.message["content"], "hey")
        self.assertEqual(len(seen), 2)
        path, auth, body = seen[-1]
        self.assertEqual((path, auth, body["model"]), ("/v1/chat/completions", "Bearer test-key", "m"))
        self.assertNotIn("tools", body)

    def test_client_error_is_not_retried(self):
        client, seen = self.serve((400, {"error": "bad"}))
        with self.assertRaisesRegex(LLMError, "HTTP 400"):
            asyncio.run(client.complete([]))
        self.assertEqual(len(seen), 1)

    def test_parse_normalizes_tool_calls(self):
        raw = {"choices": [{"message": {"tool_calls": [{"function": {"name": "f", "arguments": {"a": 1}}}]}}]}
        call = parse_response(json.dumps(raw).encode()).message["tool_calls"][0]
        self.assertTrue(call["id"])
        self.assertEqual(call["function"]["arguments"], '{"a": 1}')
        with self.assertRaises(LLMError):
            parse_response(b"<html>")


if __name__ == "__main__":
    unittest.main()
