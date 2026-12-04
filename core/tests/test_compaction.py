import asyncio
import unittest

from core.agent_loop import Agent
from core.compaction import SUMMARY_PREFIX, CompactionConfig, Compactor
from core.llm import ContextOverflowError, LLMError
from core.tests.test_agent_loop import ScriptedLLM, calls, text, tool_call
from core.tools import ToolRegistry


def user(content):
    return {"role": "user", "content": content}


def step(call_id, result):
    return [
        calls(tool_call(call_id, "list_dir")).message,
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


def compactor(llm, tokens=1000):
    return Compactor(llm, CompactionConfig(context_tokens=tokens))


class CompactorTest(unittest.TestCase):
    def test_keeps_recent_messages_and_tool_pairs(self):
        history = [user("old " * 2000), text("ok").message, user("now"), *step("1", "r" * 300)]
        llm = ScriptedLLM(*[text("summary")] * 10)
        result = asyncio.run(compactor(llm).compact(history))
        self.assertEqual(result.history[0], user(SUMMARY_PREFIX + "summary"))
        self.assertEqual(result.history[-3:], history[-3:])
        self.assertGreater(len(llm.requests), 1)  # большая история суммаризируется порциями
        self.assertLess(result.tokens_after, result.tokens_before)

    def test_current_request_is_kept_verbatim(self):
        history = [user("task"), *step("1", "a" * 3000), *step("2", "b")]
        result = asyncio.run(compactor(ScriptedLLM(text("s"))).compact(history, force=True))
        self.assertEqual([m["role"] for m in result.history], ["user", "user", "assistant", "tool"])
        self.assertEqual(result.history[1], user("task"))
        self.assertEqual(result.history[-1]["tool_call_id"], "2")

    def test_huge_last_result_is_shortened(self):
        history = [user("old " * 500), text("ok").message, user("task"), *step("1", "z" * 9000)]
        result = asyncio.run(compactor(ScriptedLLM(*[text("s")] * 10)).compact(history))
        self.assertLess(len(result.history[-1]["content"]), 2100)
        self.assertEqual(len(history[-1]["content"]), 9000)  # исходная история не тронута

    def test_small_gain_does_not_call_model(self):
        history = [user("a"), text("b").message, user("task"), *step("1", "z" * 9000)]
        # пустой ScriptedLLM упал бы при любом обращении к модели
        self.assertIsNone(asyncio.run(compactor(ScriptedLLM(), tokens=4000).compact(history)))

    def test_nothing_to_compact(self):
        subject = compactor(ScriptedLLM())
        for history in ([], [user("a")], [user(SUMMARY_PREFIX + "s"), user("a")]):
            self.assertIsNone(asyncio.run(subject.compact(history, force=True)))

    def test_calibration_uses_gateway_usage(self):
        subject = compactor(ScriptedLLM())
        messages = [user("x" * 300)]
        before = subject.estimate(messages)
        subject.calibrate(messages, None, {"prompt_tokens": before * 2})
        self.assertAlmostEqual(subject.estimate(messages), before * 2, delta=2)


class AgentCompactionTest(unittest.TestCase):
    def agent(self, llm, tokens=1000):
        agent = Agent(llm, ToolRegistry(), compactor=compactor(llm, tokens))
        agent.history = [user("old " * 150), text("ok").message]
        return agent

    def test_compacts_before_request_when_near_limit(self):
        llm = ScriptedLLM(text("s"), text("answer"))
        agent = self.agent(llm, tokens=240)
        self.assertEqual(asyncio.run(agent.run("next")), "answer")
        self.assertTrue(agent.history[0]["content"].startswith(SUMMARY_PREFIX))

    def test_retries_after_overflow(self):
        llm = ScriptedLLM(ContextOverflowError("big"), text("s"), text("answer"))
        agent = self.agent(llm, tokens=100_000)
        self.assertEqual(asyncio.run(agent.run("next")), "answer")
        self.assertEqual(agent.history[-2], user("next"))

    def test_failed_summary_keeps_history(self):
        llm = ScriptedLLM(ContextOverflowError("big"), LLMError("down"))
        agent = self.agent(llm, tokens=100_000)
        original = list(agent.history)
        with self.assertRaises(ContextOverflowError):
            asyncio.run(agent.run("next"))
        self.assertEqual(agent.history, original)

    def test_request_rolls_back_after_compaction(self):
        llm = ScriptedLLM(text("s"), LLMError("down"))
        agent = self.agent(llm, tokens=240)
        with self.assertRaises(LLMError):
            asyncio.run(agent.run("next"))
        self.assertNotIn(user("next"), agent.history)


if __name__ == "__main__":
    unittest.main()
