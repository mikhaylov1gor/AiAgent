"""Summarize JSON events from docker compose logs --no-log-prefix gateway."""
import json
import sys


def summarize(lines):
    totals = {"requests": 0, "errors": 0, "tokens": 0, "missing_usage": 0}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "llm.request":
            continue
        totals["requests"] += 1
        totals["errors"] += event["status"] == "error"
        if event.get("total_tokens") is None:
            totals["missing_usage"] += 1
        else:
            totals["tokens"] += event["total_tokens"]
    return totals


if __name__ == "__main__":
    print(json.dumps(summarize(sys.stdin)))
