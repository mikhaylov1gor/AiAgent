"""Build the team's agent for one persisted turn."""
import hashlib
from pathlib import Path

from core.agent_loop import Agent
from core.compaction import CompactionConfig, Compactor
from core.llm import GatewayClient
from core.permissions import AccessController, PrivateData, TaskPermissions
from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary
from core.tools import Tool, ToolRegistry, Workspace
from core.tools.guarded import create_guarded_fs_tools
from core.tools.shell import ShellTool
from memory.long_term import clean_fact, recall
from skills import create_skill_tools
from shared.config import ROOT, setting

class InfraShell:
    """Передаёт одобренные параметры адаптеру Infra без изменений."""

    async def execute(self, request):
        from infra.sandbox.executor import run_approved
        return await run_approved(request.host_dir, request.mode, request.shell,
                                  request.command, request.timeout)


def compaction_config():
    """Окно модели из LLM_CONTEXT_TOKENS: переменная окружения или .env в корне."""
    value = setting("LLM_CONTEXT_TOKENS")
    if value is None:
        return CompactionConfig()
    try:
        return CompactionConfig(context_tokens=int(value))
    except ValueError:
        raise ValueError("LLM_CONTEXT_TOKENS должно быть положительным целым числом.") from None


class RememberFact(Tool):
    name = "remember_fact"
    description = "Save a stable personal fact the owner explicitly asks you to remember."
    parameters = {"type": "object", "properties": {"text": {"type": "string"}},
                  "required": ["text"], "additionalProperties": False}

    def __init__(self, pending):
        self.pending = pending

    async def execute(self, text):
        self.pending.append(clean_fact(text))
        return "Факт принят."


class RecallFacts(Tool):
    name = "recall_facts"
    description = "Search this owner's saved facts across sessions. Use keywords from the question."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}},
                  "required": ["query"], "additionalProperties": False}

    def __init__(self, db, owner):
        self.db = db
        self.owner = owner

    async def execute(self, query):
        with self.db.transaction() as conn:
            return recall(conn, self.owner, query)


def build_agent(db, owner, pending, permissions=None, *, llm=None, workspace_root=None,
                shell_executor=None):
    owner_dir = hashlib.sha256(owner.encode()).hexdigest()
    workspaces = Path(workspace_root or ROOT / "docker-data" / "workspace")
    directory = workspaces / owner_dir
    directory.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(directory)
    if db.path.is_relative_to(workspace.root):
        raise ValueError("Храните базу памяти вне рабочего каталога инструментов.")
    skills = SkillLibrary([SKILLS_DIR])
    if permissions is None:  # без задачи подтверждать некому: только workspace
        permissions = TaskPermissions(owner, 0, "internal")
    # чужие workspace и база памяти недоступны даже с согласия пользователя
    access = AccessController(workspace, permissions, PrivateData((workspaces,), db.path))
    tools = ToolRegistry(create_guarded_fs_tools(access))
    # единственный shell агента: infra.sandbox.tool.ShellTool не спрашивает согласия
    tools.register(ShellTool(access, shell_executor or InfraShell()))
    tools.register(ReadSkillTool(skills))
    tools.register(RememberFact(pending))
    tools.register(RecallFacts(db, owner))
    for tool in create_skill_tools(db, owner):  # search, GitHub, reminders, calendars
        tools.register(tool)
    client = llm if llm is not None else GatewayClient()
    # у сводки свой клиент: её текст не должен выводиться как ответ пользователю
    summarizer = llm if llm is not None else GatewayClient(client.config)
    return Agent(client, tools, system_prompt=load_system_prompt(skills),
                 compactor=Compactor(summarizer, compaction_config()))
