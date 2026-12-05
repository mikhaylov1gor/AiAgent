"""Cross-team contract check with scripted CLI input and a real Docker executor."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import patch

from interfaces.agent import build_agent
from interfaces.cli.approval import TerminalApproval
from interfaces.cli.main import chat
from interfaces.service import ConversationService
from interfaces.tests.test_permissions import PlannedModel
from shared.db import Database


class CliDocker(unittest.IsolatedAsyncioTestCase):
    async def test_external_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            folder = root / "Новая папка"
            folder.mkdir()
            folder.chmod(0o777)
            model = PlannedModel()
            service = ConversationService(
                Database(root / "state.db"), "test",
                partial(build_agent, llm=model, workspace_root=root / "work"),
                approval_ui=TerminalApproval(interactive=lambda: True, flush=lambda: None),
            )
            write = {"command": "printf approved > result", "folder": str(folder),
                     "changes_files": True}
            read = {"command": "Get-Content result", "shell": "pwsh", "folder": str(folder)}
            for prompt, args, answer in [
                    ("deny", write, "2"), ("write", write, "1"), ("read", read, "1")]:
                model.plans[prompt] = [("shell", args)]
                with patch("builtins.input", side_effect=[prompt, answer, "/exit"]), redirect_stdout(io.StringIO()):
                    await chat(service)
                result = json.loads(model.results[-1])
                if prompt == "deny":
                    self.assertEqual(result["error"], "permission_denied")
                    self.assertFalse((folder / "result").exists())
                else:
                    self.assertEqual(result["exit_code"], 0, result)
                    self.assertEqual((folder / "result").read_text(), "approved")
                    if prompt == "read":
                        self.assertEqual(result["stdout"].strip(), "approved")