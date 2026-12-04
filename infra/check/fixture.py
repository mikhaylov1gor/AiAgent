"""Deterministic OpenAI-compatible provider for the offline integration check."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.send_error(404)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        last = request["messages"][-1]
        if last["role"] == "tool":
            if "infra-ok" not in last["content"] or last["tool_call_id"] != "call_test":
                return self.send_error(400, "Unexpected tool result")
            message = {"role": "assistant", "content": "infra-ok"}
            reason = "stop"
        else:
            if "shell" not in [tool["function"]["name"] for tool in request.get("tools", [])]:
                return self.send_error(400, "Missing shell tool")
            call = {
                "id": "call_test", "type": "function",
                "function": {"name": "shell", "arguments": json.dumps({"command": "printf infra-ok"})},
            }
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            reason = "tool_calls"
        body = json.dumps({
            "id": "chatcmpl-fixture", "object": "chat.completion", "created": 1,
            "model": request["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    HTTPServer(("", 8000), Provider).serve_forever()
