import asyncio
import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from core.tools import ToolRegistry
from infra.sandbox import tool
from infra.sandbox.runner import resolve_cwd
from infra.sandbox.tool import SANDBOX_WORKSPACE, ShellTool, sandbox_cwd, shell_tool_for
from shared.config import ROOT


def workspace(*parts):
    return ROOT.joinpath("docker-data", "workspace", *parts)


class SandboxFolderTest(unittest.TestCase):
    def test_folder_inside_workspace_is_visible(self):
        self.assertEqual(sandbox_cwd(workspace("abc")), "/workspace/abc")
        self.assertEqual(sandbox_cwd(workspace("abc", "x", "..", "y")), "/workspace/abc/y")
        self.assertEqual(sandbox_cwd(workspace()), SANDBOX_WORKSPACE)

    def test_folder_outside_workspace_gets_no_tool(self):
        self.assertIsNone(sandbox_cwd(ROOT / "core"))
        self.assertIsNone(sandbox_cwd(ROOT / "docker-data"))  # parent of the workspace
        self.assertIsNone(shell_tool_for(ROOT / "docker-data"))

    def test_workspace_location_can_be_overridden(self):
        with patch.dict("os.environ", {"SANDBOX_WORKSPACE": str(ROOT / "elsewhere")}):
            self.assertEqual(sandbox_cwd(ROOT / "elsewhere" / "abc"), "/workspace/abc")
            self.assertIsNone(sandbox_cwd(workspace("abc")))

    def test_shell_tool_starts_in_the_requested_folder(self):
        shell = shell_tool_for(workspace("abc"))
        self.assertEqual(shell.cwd, "/workspace/abc")
        self.assertIn("/workspace/abc", shell.schema()["function"]["description"])
        self.assertNotIn("working directory is", ShellTool().schema()["function"]["description"])
        self.assertEqual(ShellTool().cwd, SANDBOX_WORKSPACE)


class ResolveCwdTest(unittest.TestCase):
    def test_workspace_and_its_folders(self):
        for value, expected in ((None, "/workspace"), ("", "/workspace"), ("/workspace/", "/workspace"),
                                ("/workspace/abc/", "/workspace/abc"),
                                ("/workspace/abc/../abc/x", "/workspace/abc/x")):
            with self.subTest(value=value):
                self.assertEqual(resolve_cwd(value), expected)

    def test_nothing_outside_the_workspace(self):
        for value in ("/", "/etc", "/workspace/../etc", "workspace/abc", "/workspace-other/x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve_cwd(value)


class ShellToolTest(unittest.TestCase):
    def execute(self, arguments, reply, *args):
        """Run the tool with Docker Compose replaced by a scripted reply."""
        seen = []

        def run(argv, **options):
            seen.append(json.loads(options["input"]))
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply), stderr="")

        with patch("infra.sandbox.tool.subprocess.run", run):
            output = asyncio.run(ToolRegistry([ShellTool(*args)]).execute("shell", arguments))
        return seen[0], output

    def test_request_carries_the_working_directory(self):
        request, output = self.execute({"command": "pwd"}, {"cwd": "/workspace/abc", "stdout": "x"}, "/workspace/abc")
        self.assertEqual(request, {"command": "pwd", "shell": "bash", "timeout": 30, "cwd": "/workspace/abc"})
        self.assertEqual(json.loads(output), {"cwd": "/workspace/abc", "stdout": "x"})  # the registry returns text

    def test_outdated_image_is_reported(self):
        for reply in ({"stdout": "x"}, {"cwd": "/workspace", "stdout": "x"}):
            with self.subTest(reply=reply):
                self.assertIn("out of date", self.execute({"command": "ls"}, reply, "/workspace/abc")[1])
        # Without a custom folder the older image behaves the same, so it is accepted.
        self.assertEqual(json.loads(self.execute({"command": "ls"}, {"stdout": "x"})[1])["stdout"], "x")

    def test_docker_failures_become_tool_errors(self):
        registry = ToolRegistry([ShellTool()])
        for failure in (OSError("no docker"), subprocess.TimeoutExpired("docker", 1)):
            with self.subTest(failure=failure), patch("infra.sandbox.tool.subprocess.run", side_effect=failure):
                self.assertIn("Docker Compose unavailable", asyncio.run(registry.execute("shell", {"command": "ls"})))
        stopped = subprocess.CompletedProcess([], 125, stdout="", stderr="daemon is stopped")
        with patch("infra.sandbox.tool.subprocess.run", return_value=stopped):
            output = asyncio.run(registry.execute("shell", {"command": "ls"}))
        self.assertIn("Sandbox failed", output)
        self.assertIn("daemon is stopped", output)

    def test_bad_arguments(self):
        registry = ToolRegistry([ShellTool()])
        for arguments in ({"command": "ls", "shell": "cmd"}, {"command": "ls", "timeout": 121},
                          {"command": "ls", "timeout": 1.5}, {"command": "ls", "extra": 1}):
            with self.subTest(arguments=arguments):
                self.assertIn("Error:", asyncio.run(registry.execute("shell", arguments)))

    def test_command_line(self):
        reply = {"cwd": "/workspace/abc", "stdout": "/workspace/abc"}
        with patch.object(ShellTool, "execute", autospec=True, return_value=reply) as execute, \
                redirect_stdout(io.StringIO()) as out:
            tool.main(["pwd", "--cwd", "/workspace/abc"])
        self.assertEqual(execute.call_args.args[1:], ("pwd", "bash", 30))
        self.assertEqual(execute.call_args.args[0].cwd, "/workspace/abc")
        self.assertEqual(json.loads(out.getvalue()), reply)


if __name__ == "__main__":
    unittest.main()
