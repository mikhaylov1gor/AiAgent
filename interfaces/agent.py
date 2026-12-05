"""Build the team's agent for one persisted turn."""
import hashlib
from pathlib import Path

from core.agent_loop import Agent
from core.compaction import Compactor
from core.llm import GatewayClient
from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary
from core.tools import Tool, ToolRegistry, Workspace, create_fs_tools
from infra.sandbox.tool import shell_tool_for
from memory.long_term import clean_fact, recall
from skills import create_skill_tools
from shared.config import ROOT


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


def build_agent(db, owner, pending, *, llm=None, workspace_root=None):
    owner_dir = hashlib.sha256(owner.encode()).hexdigest()
    directory = Path(workspace_root or ROOT / "docker-data" / "workspace") / owner_dir
    directory.mkdir(parents=True, exist_ok=True)
    workspace = Workspace(directory)
    if db.path.is_relative_to(workspace.root):
        raise ValueError("Храните базу памяти вне рабочего каталога инструментов.")
    skills = SkillLibrary([SKILLS_DIR])
    tools = ToolRegistry(create_fs_tools(workspace))
    shell = shell_tool_for(workspace.root)  # same folder as the file tools, when visible
    if shell:
        tools.register(shell)
    tools.register(ReadSkillTool(skills))
    tools.register(RememberFact(pending))
    tools.register(RecallFacts(db, owner))
    for tool in create_skill_tools(db, owner):  # search, GitHub, reminders, calendars
        tools.register(tool)
    client = llm if llm is not None else GatewayClient()
    return Agent(client, tools, system_prompt=load_system_prompt(skills), compactor=Compactor(client))
