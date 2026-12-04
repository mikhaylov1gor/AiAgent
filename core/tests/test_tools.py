import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from core.tools import ToolRegistry, Workspace, create_fs_tools


class FsToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "ws"
        self.root.mkdir()
        (base / "secret.txt").write_text("secret")
        self.registry = ToolRegistry(create_fs_tools(Workspace(self.root)))

    def run_tool(self, name, **args):
        return asyncio.run(self.registry.execute(name, args))

    def test_write_read_edit(self):
        self.assertIn("Created", self.run_tool("write_file", path="a/b.txt", content="one\ntwo\n"))
        self.assertEqual(self.run_tool("read_file", path="a/b.txt"), "one\ntwo\n")
        self.run_tool("edit_file", path="a/b.txt", old_string="two", new_string="three")
        self.assertEqual((self.root / "a/b.txt").read_text(), "one\nthree\n")

    def test_read_paging(self):
        self.run_tool("write_file", path="n.txt", content="1\n2\n3\n4\n")
        result = self.run_tool("read_file", path="n.txt", offset=2, limit=2)
        self.assertEqual(result, "2\n3\n[lines 2-3 of 4]")

    def test_edit_requires_unique_match(self):
        self.run_tool("write_file", path="d.txt", content="x x")
        self.assertIn("occurs 2 times", self.run_tool("edit_file", path="d.txt", old_string="x", new_string="y"))
        self.run_tool("edit_file", path="d.txt", old_string="x", new_string="y", replace_all=True)
        self.assertEqual((self.root / "d.txt").read_text(), "y y")

    def test_edit_keeps_crlf(self):
        (self.root / "w.txt").write_bytes(b"a\r\nb\r\n")
        self.run_tool("edit_file", path="w.txt", old_string="a\nb", new_string="c\nd")
        self.assertEqual((self.root / "w.txt").read_bytes(), b"c\r\nd\r\n")

    def test_list_dir_is_hierarchical(self):
        self.run_tool("write_file", path="pkg/sub/m.py", content="")
        self.run_tool("write_file", path="top.txt", content="")
        self.assertEqual(self.run_tool("list_dir"), "./\n  pkg/\n    sub/\n      m.py\n  top.txt")
        self.assertNotIn("m.py", self.run_tool("list_dir", max_depth=2))

    def test_cannot_escape_workspace(self):
        os.symlink(self.root.parent, self.root / "link")
        for path in ("../secret.txt", str(self.root.parent / "secret.txt"), "link/secret.txt"):
            self.assertIn("outside the workspace", self.run_tool("read_file", path=path))

    def test_protected_files(self):
        (self.root / ".env").write_text("KEY=1")
        for path in (".env", ".ENV", ".git/hooks/pre-commit"):
            self.assertIn("forbidden", self.run_tool("write_file", path=path, content="x"))
        self.assertNotIn(".env", self.run_tool("list_dir"))

    def test_errors_are_returned_as_text(self):
        self.assertIn("unknown tool", self.run_tool("nope"))
        self.assertIn("missing required", self.run_tool("read_file"))
        self.assertIn("must be of type", self.run_tool("read_file", path=1))
        self.assertIn("unknown arguments", self.run_tool("read_file", path="a", foo=1))
        self.assertIn("not valid JSON", asyncio.run(self.registry.execute("read_file", "{")))


if __name__ == "__main__":
    unittest.main()
