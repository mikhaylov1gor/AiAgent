"""Тестовая модель за HTTP для ручной проверки разрешений без ключа и платных запросов.

    python -m interfaces.tests.demo_gateway          # слушает 127.0.0.1:14555
    python -m interfaces.tests.demo_gateway 14555 3  # отвечает с задержкой 3 секунды

На реплику «Создай крестики-нолики в <папка>» модель вызывает два write_file.
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 14555
DELAY = 0.0  # имитация раздумий модели, секунды
FILES = {
    "index.html": '<!doctype html>\n<div id="board"></div>\n<script src="game.js"></script>\n',
    "game.js": "// крестики-нолики\n",
}


def reply(messages):
    start = max(i for i, m in enumerate(messages) if m["role"] == "user")
    text = messages[start]["content"]
    done = [m["content"] for m in messages[start:] if m["role"] == "tool"]
    folder = text.partition(" в ")[2].strip().rstrip("\\/")
    names = list(FILES)
    if not text.startswith("Создай") or not folder:
        return {"content": "Напишите: Создай крестики-нолики в <полный путь к папке>"}
    if done and '"permission_denied"' in done[-1]:
        return {"content": "Доступ не выдан, файлы я не создавал."}
    if done and done[-1].startswith("Error:"):
        return {"content": done[-1]}
    if len(done) == len(names):
        return {"content": "Готово: " + "; ".join(done)}
    name = names[len(done)]
    arguments = json.dumps({"path": f"{folder}/{name}", "content": FILES[name]})
    return {"content": None, "tool_calls": [{
        "id": f"call_{len(messages)}", "type": "function",
        "function": {"name": "write_file", "arguments": arguments},
    }]}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        time.sleep(DELAY)
        message = {"role": "assistant", **reply(body["messages"])}
        data = json.dumps({"choices": [{"message": message}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    DELAY = float(sys.argv[2]) if len(sys.argv) > 2 else DELAY
    print(f"Тестовый шлюз: http://127.0.0.1:{port}/v1")
    try:
        HTTPServer(("127.0.0.1", port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
