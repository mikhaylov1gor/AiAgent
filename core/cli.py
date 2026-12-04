"""Временный CLI для проверки core. Постоянный интерфейс — в interfaces/cli.

    python3 -m core.cli                 # через LLM-шлюз
    python3 -m core.cli --offline       # без шлюза: инструменты вызываются вручную
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import replace

from core.agent_loop import Agent, ToolEvent
from core.compaction import CompactionConfig, CompactionResult, Compactor
from core.llm import GatewayClient, GatewayConfig, LLMError, LLMResponse, Message
from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary
from core.tools import ToolRegistry, Workspace, create_fs_tools

HELP = "Команды: /skills — список навыков, /compact — сжать историю, /reset — очистить, /exit — выйти."
OFFLINE_HELP = 'Офлайн-режим: вводите `имя_инструмента {JSON}`, например: read_file {"path": "README.md"}'


class OfflineLLM:
    """Заглушка вместо модели: превращает ввод пользователя в tool call.

    Позволяет прогнать весь цикл агента без шлюза.
    """

    async def complete(self, messages: list[Message], tools=None) -> LLMResponse:
        last = messages[-1]
        if last["role"] == "tool":
            return LLMResponse({"role": "assistant", "content": last["content"]})
        name, _, arguments = last["content"].partition(" ")
        if name not in {tool["function"]["name"] for tool in tools or []}:
            return LLMResponse({"role": "assistant", "content": OFFLINE_HELP})
        call = {
            "id": f"offline_{len(messages)}",
            "type": "function",
            "function": {"name": name, "arguments": arguments.strip() or "{}"},
        }
        return LLMResponse({"role": "assistant", "content": None, "tool_calls": [call]})


def print_event(event: ToolEvent) -> None:
    if event.result is None:
        arguments = event.arguments if len(event.arguments) <= 200 else event.arguments[:200] + "…"
        print(f"  → {event.name} {arguments}")
    elif event.result.startswith("Error:"):
        print(f"  ✗ {event.result.splitlines()[0]}")


def print_compaction(result: CompactionResult) -> None:
    print(f"  ⟳ контекст сжат: ~{result.tokens_before} → ~{result.tokens_after} токенов")


async def chat(agent: Agent, skills: SkillLibrary) -> None:
    while True:
        try:
            line = input("\nВы: ").strip()
        except EOFError:
            return
        if not line:
            continue
        if line in ("/exit", "/quit"):
            return
        if line == "/skills":
            for skill in skills.all():
                print(f"- {skill.name}: {skill.description}")
            continue
        if line == "/compact":
            try:
                if await agent.compact() is None:
                    print("Сжимать нечего.")
            except LLMError as exc:
                print(f"Ошибка LLM: {exc}", file=sys.stderr)
            continue
        if line == "/reset":
            agent.reset()
            print("История очищена.")
            continue
        try:
            answer = await agent.run(line)
        except LLMError as exc:
            print(f"Ошибка LLM: {exc}", file=sys.stderr)
            continue
        print(f"\nАссистент: {answer}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Временный CLI ассистента")
    parser.add_argument("--workspace", default=".", help="директория, доступная инструментам")
    parser.add_argument(
        "--skills", action="append", default=[], help="дополнительная папка навыков"
    )
    parser.add_argument("--model", help="имя модели в шлюзе (или LLM_MODEL)")
    parser.add_argument(
        "--context-tokens", type=int, help="окно модели в токенах (или LLM_CONTEXT_TOKENS)"
    )
    parser.add_argument("--offline", action="store_true", help="работать без LLM-шлюза")
    args = parser.parse_args()

    try:
        workspace = Workspace(args.workspace)
        config = GatewayConfig.from_env()
        if args.context_tokens is None:
            limits = CompactionConfig.from_env()
        else:
            limits = CompactionConfig(context_tokens=args.context_tokens)
    except ValueError as exc:
        parser.error(str(exc))
    if args.model:
        config = replace(config, model=args.model)

    # пользовательские папки идут первыми и могут переопределить встроенный навык
    skills = SkillLibrary([*args.skills, SKILLS_DIR])
    tools = ToolRegistry(create_fs_tools(workspace))
    if skills:
        tools.register(ReadSkillTool(skills))

    llm = OfflineLLM() if args.offline else GatewayClient(config)
    agent = Agent(
        llm=llm,
        tools=tools,
        system_prompt=load_system_prompt(skills),
        on_event=print_event,
        compactor=None if args.offline else Compactor(llm, limits),  # заглушка не суммаризирует
        on_compaction=print_compaction,
    )
    print(f"Workspace: {workspace.root}")
    print(OFFLINE_HELP if args.offline else f"Шлюз: {config.base_url}, модель: {config.model}")
    print(HELP)
    try:
        asyncio.run(chat(agent, skills))
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
