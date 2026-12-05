import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.permissions import (
    AccessController, ApprovalUI, PrivateData, ShellRequest, TaskCancelled, TaskPermissions,
)
from core.tools import ToolError, ToolRegistry, Workspace
from core.tools.guarded import create_guarded_fs_tools
from core.tools.shell import ShellTool


class FakeUI(ApprovalUI):
    def __init__(self, *answers):
        self.answers = list(answers)
        self.folders = []
        self.shells = []
        self.reports = []
        self.on_ask = None

    async def confirm_folder(self, request):
        self.folders.append(request)
        return self._answer()

    async def confirm_shell(self, prompt):
        self.shells.append(prompt.request)
        return self._answer()

    def report(self, ok, message):
        self.reports.append((ok, message))

    def _answer(self):
        if self.on_ask:
            self.on_ask()
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class FakeExecutor:
    def __init__(self):
        self.runs = []

    def execute(self, request):
        self.runs.append(request)
        return {"stdout": "ok", "exit_code": 0}


def snapshot(root):
    return sorted(
        (str(p.relative_to(root)), p.read_bytes() if p.is_file() else None)
        for p in root.rglob("*") if not p.is_symlink()
    )


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work" / "mine"
        self.other = self.root / "work" / "other"
        self.out = self.root / "Новая папка"
        for folder in (self.work, self.other, self.out, self.root / "data"):
            folder.mkdir(parents=True)
        (self.out / "old.txt").write_text("old text", encoding="utf-8")
        self.database = self.root / "data" / "state.sqlite3"
        self.database.write_text("db")
        self.executor = FakeExecutor()

    def task(self, *answers, text="", owner="42", task_id=1, ui=True):
        self.ui = FakeUI(*answers)
        self.permissions = TaskPermissions(
            owner, task_id, "cli", self.ui if ui else None, text
        )
        access = AccessController(
            Workspace(self.work), self.permissions,
            PrivateData((self.root / "work",), self.database),
        )
        self.registry = ToolRegistry(
            [*create_guarded_fs_tools(access), ShellTool(access, self.executor)]
        )
        return self.registry

    def call(self, name, **args):
        return asyncio.run(self.registry.execute(name, args))

    def denied(self, result, reason):
        payload = json.loads(result)
        self.assertEqual((payload["status"], payload["reason"]), ("denied", reason))

    def link(self, link, target):
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:  # Windows без прав на симлинки
            self.skipTest(f"symlinks unavailable: {exc}")


class FilePermissionsTest(Base):
    def test_one_write_prompt_covers_the_tree(self):
        self.task(True, text=f"Создай игру в {self.out}")
        self.call("write_file", path=str(self.out / "css" / "a.css"), content="a")
        self.call("write_file", path=str(self.out / "index.html"), content="b")
        self.assertEqual(len(self.ui.folders), 1)
        # папка взята из сообщения пользователя, а не из первого вложенного файла
        self.assertEqual(self.ui.folders[0].folder, self.out)
        self.assertEqual(self.ui.folders[0].action, "создать css/a.css")
        self.assertEqual((self.out / "index.html").read_text(), "b")
        self.assertEqual(
            self.ui.reports[-1], (True, f"Записан файл: {self.out / 'index.html'}")
        )

    def test_without_a_mention_the_narrowest_folder_is_requested(self):
        self.task(True, True)
        self.call("write_file", path=str(self.out / "sub" / "a"), content="a")
        self.call("write_file", path=str(self.out / "b"), content="b")
        self.assertEqual([r.folder for r in self.ui.folders], [self.out / "sub", self.out])

    def test_mention_of_a_deeper_path_does_not_widen_access(self):
        self.task(True, text=f"Открой {self.root}/Новая папка/index.html")
        self.call("write_file", path=str(self.out / "index.html"), content="x")
        self.assertEqual(self.ui.folders[0].folder, self.out)

    def test_nothing_happens_before_the_answer_and_runs_once(self):
        target = self.root / "missing" / "index.html"
        self.task(True)
        seen = []
        self.ui.on_ask = lambda: seen.append(target.parent.exists())
        result = self.call("write_file", path=str(target), content="x")
        self.assertEqual(seen, [False])
        self.assertTrue(result.startswith("Created"), result)
        self.assertEqual(len(self.ui.reports), 1)

    def test_denial_is_structured_remembered_and_changes_nothing(self):
        before = snapshot(self.root)
        self.task(False)
        for path in ("new.txt", "new.txt", "deeper/x.txt"):
            result = self.call("write_file", path=str(self.out / path), content="x")
            self.assertEqual(json.loads(result)["status"], "denied")
        self.denied(result, "already_declined")
        self.assertEqual(len(self.ui.folders), 1)
        self.assertEqual(snapshot(self.root), before)

    def test_only_true_from_the_ui_grants_access(self):
        self.task("1")
        self.denied(self.call("write_file", path=str(self.out / "a"), content="x"), "user_declined")
        self.assertFalse((self.out / "a").exists())

    def test_model_arguments_cannot_grant_access(self):
        self.task()
        result = self.call("write_file", path=str(self.out / "a"), content="x", approved=True)
        self.assertIn("unknown arguments", result)
        self.assertFalse((self.out / "a").exists())

    def test_cancel_changes_nothing(self):
        before = snapshot(self.root)
        self.task(TaskCancelled())
        with self.assertRaises(TaskCancelled):
            self.call("write_file", path=str(self.out / "a"), content="x")
        self.assertEqual(snapshot(self.root), before)

    def test_read_grant_does_not_allow_writing(self):
        before = snapshot(self.root)
        self.task(True, False)
        self.assertIn("old.txt", self.call("list_dir", path=str(self.out)))
        self.assertEqual(self.call("read_file", path=str(self.out / "old.txt")), "old text")
        result = self.call("write_file", path=str(self.out / "old.txt"), content="new")
        self.denied(result, "user_declined")
        self.assertEqual([r.access for r in self.ui.folders], ["read", "write"])
        self.assertEqual(snapshot(self.root), before)

    def test_write_grant_does_not_allow_reading_or_editing(self):
        self.task(True, False)
        self.call("write_file", path=str(self.out / "a"), content="x")
        result = self.call("edit_file", path=str(self.out / "old.txt"),
                           old_string="old", new_string="new")
        self.denied(result, "user_declined")
        self.assertEqual([r.access for r in self.ui.folders], ["write", "read"])
        self.assertEqual((self.out / "old.txt").read_text(), "old text")

    def test_edit_after_both_grants(self):
        self.task(True, True)
        self.call("edit_file", path=str(self.out / "old.txt"), old_string="old", new_string="new")
        self.assertEqual((self.out / "old.txt").read_text(), "new text")

    def test_grant_expires_with_the_task_and_is_not_shared(self):
        self.task(True)
        self.call("write_file", path=str(self.out / "a"), content="x")
        finished, registry = self.permissions, self.registry
        finished.close()
        self.denied(asyncio.run(registry.execute(
            "write_file", {"path": str(self.out / "b"), "content": "x"})), "task_finished")
        for options in ({"task_id": 2}, {"owner": "7"}):
            self.task(False, **options)
            self.denied(self.call("write_file", path=str(self.out / "b"), content="x"),
                        "user_declined")
            self.assertEqual(len(self.ui.folders), 1)
        self.assertFalse((self.out / "b").exists())

    def test_no_access_to_parent_sibling_or_prefix(self):
        twin = self.root / "Новая папка 2"
        twin.mkdir()
        self.task(True, False, False)
        self.call("write_file", path=str(self.out / "a"), content="x")
        for path in (f"{twin}/a", f"{self.out}/../parent.txt"):
            self.denied(self.call("write_file", path=path, content="x"), "user_declined")
        self.assertEqual([r.folder for r in self.ui.folders], [self.out, twin, self.root])
        self.assertEqual(list(twin.iterdir()), [])
        self.assertFalse((self.root / "parent.txt").exists())

    def test_later_grant_of_a_parent_keeps_the_refusal(self):
        self.task(False, True)
        self.call("write_file", path=str(self.out / "sub" / "a"), content="x")
        self.call("write_file", path=str(self.out / "b"), content="x")
        self.denied(self.call("write_file", path=str(self.out / "sub" / "a"), content="x"),
                    "already_declined")
        self.assertFalse((self.out / "sub").exists())

    def test_link_out_of_the_granted_tree_is_refused(self):
        secret = self.root / "secret"
        secret.mkdir()
        (secret / "key").write_text("secret")
        self.link(self.out / "door", secret)
        self.link(self.out / "file", secret / "key")
        before = snapshot(secret)
        self.task(True, True)
        self.call("write_file", path=str(self.out / "a"), content="x")
        self.assertNotIn("key", self.call("list_dir", path=str(self.out)))
        for name, args in (
            ("write_file", {"path": str(self.out / "door" / "new"), "content": "x"}),
            ("write_file", {"path": str(self.out / "file"), "content": "x"}),
            ("read_file", {"path": str(self.out / "door" / "key")}),
            ("edit_file", {"path": str(self.out / "file"), "old_string": "s", "new_string": "t"}),
            ("list_dir", {"path": str(self.out / "door")}),
        ):
            self.assertIn("via a link", self.call(name, **args), name)
        self.assertEqual(len(self.ui.folders), 2)  # запись и чтение самой папки
        self.assertEqual(snapshot(secret), before)

    def test_link_out_of_the_workspace_is_refused(self):
        self.link(self.work / "door", self.out)
        self.task()
        for path in ("door/old.txt", "door/../x"):
            self.assertIn("via a link", self.call("read_file", path=path))
        self.assertEqual(self.ui.folders, [])

    def test_link_swapped_while_the_prompt_is_open(self):
        folder, elsewhere = self.root / "folder", self.root / "elsewhere"
        folder.mkdir()
        elsewhere.mkdir()
        self.task(True)

        def swap():
            folder.rmdir()
            self.link(folder, elsewhere)

        self.ui.on_ask = swap
        result = self.call("write_file", path=str(folder / "a"), content="x")
        self.assertIn("changed while waiting", result)
        self.assertEqual(list(elsewhere.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "junction есть только в Windows")
    def test_junction_out_of_the_granted_tree_is_refused(self):
        secret = self.root / "secret"
        secret.mkdir()
        (secret / "key").write_text("secret")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.out / "door"), str(secret)],
                       check=True, capture_output=True)
        self.task(True)
        self.assertNotIn("key", self.call("list_dir", path=str(self.out)))
        self.assertIn("via a link", self.call("read_file", path=str(self.out / "door" / "key")))

    def test_relative_escape_and_foreign_path_styles_are_ambiguous(self):
        self.task()
        paths = ["../../Новая папка/a", "~someone/a"]
        if os.name != "nt":
            paths.append("C:\\Users\\mikha\\Desktop\\a")
        for path in paths:
            self.assertIn("ambiguous", self.call("write_file", path=path, content="x"), path)
        self.assertEqual(self.ui.folders, [])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_forbidden_paths_are_never_offered(self):
        self.task()
        for path in (
            self.out / ".env", self.out / ".git" / "config",
            self.database, Path(f"{self.database}-journal"), self.other / "a",
        ):
            result = self.call("write_file", path=str(path), content="x")
            self.assertIn("forbidden", result, str(path))
        self.assertEqual(self.database.read_text(), "db")
        self.assertEqual(self.ui.folders, [])

    def test_filesystem_root_and_directory_as_file(self):
        self.task()
        self.assertIn("filesystem root", self.call("list_dir", path=self.root.anchor))
        self.assertIn("is a directory", self.call("read_file", path=str(self.out)))
        self.assertEqual(self.ui.folders, [])

    def test_workspace_works_without_prompts(self):
        self.task(ui=False)
        self.call("write_file", path="a/b.txt", content="x")
        self.assertEqual(self.call("read_file", path=str(self.work / "a" / "b.txt")), "x")
        self.assertEqual(self.permissions.unsupported, [])

    def test_failed_write_reports_the_reason(self):
        self.task(True)
        self.call("write_file", path=str(self.out / "old.txt" / "child"), content="x")
        ok, message = self.ui.reports[-1]
        self.assertFalse(ok)
        self.assertIn("child", message)


class ShellPermissionsTest(Base):
    def run_shell(self, **args):
        return self.call("shell", **{"command": "ls  -la\n# 'как есть'",
                                     "folder": str(self.out), **args})

    def test_every_run_needs_its_own_approval(self):
        self.task(True, True)
        self.run_shell()
        self.run_shell()
        self.assertEqual(len(self.ui.shells), 2)
        self.assertEqual(
            self.executor.runs[0],
            ShellRequest(self.out, "ro", "bash", "ls  -la\n# 'как есть'", 30),
        )

    def test_file_grant_does_not_allow_shell_and_denial_is_remembered(self):
        self.task(True, False)
        self.call("write_file", path=str(self.out / "a"), content="x")
        self.denied(self.run_shell(changes_files=True), "user_declined")
        self.denied(self.run_shell(changes_files=True), "already_declined")
        self.assertEqual([r.mode for r in self.ui.shells], ["rw"])
        self.assertEqual(self.executor.runs, [])

    def test_approval_is_single_use_and_bound_to_parameters(self):
        self.task(True, True)
        request = ShellRequest(self.out, "ro", "bash", "ls", 30)
        approval = asyncio.run(self.permissions.approve_shell(request))
        with self.assertRaises(ToolError):
            approval.consume(ShellRequest(self.out, "rw", "bash", "ls", 30))
        approval.consume(request)
        with self.assertRaises(ToolError):
            approval.consume(request)
        expired = asyncio.run(self.permissions.approve_shell(request))
        self.permissions.close()
        with self.assertRaises(ToolError):
            expired.consume(request)

    def test_folder_replaced_while_the_prompt_is_open(self):
        folder = self.root / "folder"
        folder.mkdir()
        self.task(True)

        def replace():
            folder.rename(self.root / "moved")
            folder.mkdir()

        self.ui.on_ask = replace
        self.assertIn("replaced while waiting", self.run_shell(folder=str(folder)))
        self.assertEqual(self.executor.runs, [])

    def test_model_cannot_choose_mount_or_approval(self):
        self.task()
        for extra in ({"mode": "rw"}, {"host_dir": "/"}, {"approved": True}):
            self.assertIn("unknown arguments", self.run_shell(**extra))
        self.assertEqual(self.executor.runs, [])

    def test_workspace_shell_needs_no_prompt(self):
        self.task(ui=False)
        self.call("shell", command="ls")
        self.assertEqual(self.executor.runs, [ShellRequest(self.work, "rw", "bash", "ls", 30)])

    def test_forbidden_mounts(self):
        self.link(self.work / "door", self.out)
        self.task()
        for folder in (self.root, self.root / "data", self.other, self.out / "none", "door",
                       self.root.anchor):
            self.assertTrue(self.run_shell(folder=str(folder)).startswith("Error:"), folder)
        self.assertEqual((self.ui.shells, self.executor.runs), ([], []))

    def test_channel_without_prompts(self):
        self.task(ui=False)
        self.denied(self.run_shell(), "channel_unsupported")
        self.assertEqual(self.executor.runs, [])


if __name__ == "__main__":
    unittest.main()
