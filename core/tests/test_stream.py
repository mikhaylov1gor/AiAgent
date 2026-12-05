import asyncio
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from core.llm import GatewayClient, GatewayConfig, LLMError


def sse(*deltas, finish="stop", done=True, usage=None):
    lines = [{"choices": [{"delta": delta}]} for delta in deltas]
    if finish:
        lines.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    if usage:
        lines.append({"choices": [], "usage": usage})
    text = "".join(f"data: {json.dumps(line)}\n\n" for line in lines)
    return 200, "text/event-stream", text + ("data: [DONE]\n\n" if done else "")


class StreamTest(unittest.TestCase):
    def serve(self, *responses):
        queue, requests = list(responses), []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                status, kind, body = queue.pop(0)
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.client = GatewayClient(GatewayConfig(f"http://127.0.0.1:{server.server_port}/v1"))
        self.deltas = []
        self.client.on_delta = lambda kind, text: self.deltas.append((kind, text))
        self.requests = requests

    def complete(self):
        return asyncio.run(self.client.complete([{"role": "user", "content": "hi"}]))

    def test_reasoning_content_and_tool_calls(self):
        self.serve(sse(
            {"reasoning_content": "думаю "}, {"reasoning": "ещё"}, {"content": "При"},
            {"content": "вет"},
            {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "list_dir", "arguments": '{"pa'}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": 'th":"."}'}}]},
            finish="tool_calls", usage={"prompt_tokens": 7},
        ))
        response = self.complete()
        self.assertEqual(self.deltas, [("reasoning", "думаю "), ("reasoning", "ещё"),
                                       ("content", "При"), ("content", "вет")])
        self.assertEqual(response.message["content"], "Привет")
        self.assertNotIn("reasoning", json.dumps(response.message))
        self.assertEqual(response.message["tool_calls"][0]["function"],
                         {"name": "list_dir", "arguments": '{"path":"."}'})
        self.assertEqual(response.usage, {"prompt_tokens": 7})
        self.assertTrue(self.requests[0]["stream"])

    def test_plain_json_answer_is_accepted(self):
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]})
        self.serve((200, "application/json", body))
        self.assertEqual(self.complete().message["content"], "ok")

    def test_gateway_that_rejects_streaming(self):
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]})
        self.serve((400, "application/json", "stream unsupported"), (200, "application/json", body))
        self.assertEqual(self.complete().message["content"], "ok")
        self.assertNotIn("stream", self.requests[1])

    def test_truncated_stream_is_an_error_and_is_not_repeated(self):
        self.serve(sse({"content": "пол"}, finish=None, done=False))
        with self.assertRaisesRegex(LLMError, "before the answer was complete"):
            self.complete()
        self.assertEqual(len(self.requests), 1)

    def test_without_a_handler_there_is_no_streaming(self):
        self.serve((200, "application/json", json.dumps({"choices": [{"message": {"content": "ok"}}]})))
        self.client.on_delta = None
        self.complete()
        self.assertNotIn("stream", self.requests[0])


if __name__ == "__main__":
    unittest.main()
