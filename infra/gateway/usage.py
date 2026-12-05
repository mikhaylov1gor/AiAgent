import json

from litellm.integrations.custom_logger import CustomLogger


class UsageLogger(CustomLogger):
    def emit(self, status, kwargs, usage, start_time, end_time):
        print(json.dumps({
            "event": "llm.request",
            "status": status,
            "request_id": kwargs.get("litellm_call_id"),
            "model": kwargs.get("model"),
            "duration_ms": round((end_time - start_time).total_seconds() * 1000),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        }), flush=True)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        usage = getattr(response_obj, "usage", None)
        self.emit("ok", kwargs, usage.model_dump() if usage else {}, start_time, end_time)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        self.emit("error", kwargs, {}, start_time, end_time)


handler = UsageLogger()
