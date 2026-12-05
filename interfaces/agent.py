"""Build the team's agent for one persisted turn."""
import hashlib
import importlib
from pathlib import Path

from core.agent_loop import Agent
from core.compaction import Compactor
from core.llm import GatewayClient
from core.permissions import AccessController, PrivateData, TaskPermissions
from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary
from core.tools import Tool, ToolRegistry, Workspace
from core.tools.guarded import create_guarded_fs_tools
from core.tools.shell import ShellTool
from memory.long_term import clean_fact, recall
from shared.config import ROOT

SHELL_ADAPTER = "infra.sandbox.adapter"


def load_shell_executor():
    """Адаптер Infra: `create_executor()` → объект по контракту `ShellExecutor`.

    Пока модуля нет, shell модели не выдаётся: другого пути запуска не регистрируется.
    """
    try:
        module = importlib.import_module(SHELL_ADAPTER)
    except ModuleNotFoundError as exc:
        if exc.name != SHELL_ADAPTER:
            raise
        return None
    return module.create_executor()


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
    executor = shell_executor if shell_executor is not None else load_shell_executor()
    if executor is not None:
        tools.register(ShellTool(access, executor))
    tools.register(ReadSkillTool(skills))
    tools.register(RememberFact(pending))
    tools.register(RecallFacts(db, owner))
    client = llm if llm is not None else GatewayClient()
    return Agent(client, tools, system_prompt=load_system_prompt(skills), compactor=Compactor(client))
