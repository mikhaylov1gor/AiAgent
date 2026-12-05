"""Run with python -m unittest infra.sandbox.test_permissions -v (Docker required)."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from infra.sandbox import executor
from infra.sandbox.tool import ShellTool


class Permissions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.first = self.root / "Новая папка"
        self.second = self.root / "second"
        for path in (self.first, self.second):
            path.mkdir(mode=0o777)
            path.chmod(0o777)

    async def test_files(self):
        run = executor.run_approved
        out = await run(self.first, "rw", "bash", "printf sample > result")
        self.assertEqual(out["exit_code"], 0, out)
        out = await run(self.first, "ro", "pwsh", "Get-Content result")
        self.assertEqual(out["stdout"].strip(), "sample", out)
        out = await run(self.first, "ro", "bash", "echo changed > result")
        self.assertNotEqual(out["exit_code"], 0)
        self.assertEqual((self.first / "result").read_text(), "sample")
        missing = self.root / "missing"
        with self.assertRaises((ValueError, FileNotFoundError)):
            await run(missing, "rw", "bash", "true")
        self.assertFalse(missing.exists())
        self.assertEqual(set(ShellTool.parameters["properties"]), {"shell", "command", "timeout"})
        self.assertFalse(ShellTool.parameters["additionalProperties"])

    async def test_parallel(self):
        for path in (self.first, self.second):
            (path / "marker").write_text(path.name, encoding="utf-8")
        outputs = await asyncio.gather(*(executor.run_approved(
            path, "ro", "bash", "cat marker") for path in (self.first, self.second)))
        self.assertEqual([x["stdout"] for x in outputs], [self.first.name, self.second.name])

    async def test_inspect_cancel_and_timeout(self):
        name_id = executor.uuid4()
        name = "assistant-shell-" + name_id.hex
        with patch.object(executor, "uuid4", return_value=name_id):
            job = asyncio.create_task(executor.run_approved(self.first, "ro", "bash", "sleep 30"))
            try:
                for _ in range(150):
                    code, raw, _ = await executor._docker("docker", "inspect", name)
                    if code == 0 and json.loads(raw)[0]["State"]["Running"]:
                        break
                    await asyncio.sleep(.1)
                else:
                    self.fail("Container did not start")
                state = json.loads(raw)[0]
                self.assertEqual(state["HostConfig"]["NetworkMode"], "none")
                self.assertTrue(state["HostConfig"]["ReadonlyRootfs"])
                self.assertNotEqual(state["Config"]["User"].split(":")[0], "0")
                binds = [m for m in state["Mounts"] if m["Type"] == "bind"]
                self.assertEqual(len(binds), 1)
                mount = binds[0]
                self.assertEqual(mount["Destination"], "/workspace")
                source = mount["Source"].replace(chr(92), "/")
                if source.startswith("/proc/"):
                    self.assertTrue(self.first.samefile(source))
                else:
                    self.assertTrue(source.endswith(self.first.as_posix().split(":")[-1]), source)
                self.assertFalse(mount["RW"])
            finally:
                job.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await job
            self.assertNotEqual((await executor._docker("docker", "inspect", name))[0], 0)
            out = await executor.run_approved(self.first, "rw", "bash", "sleep 20", 1)
            self.assertTrue(out["timed_out"])
            self.assertEqual(out["exit_code"], 124)
            self.assertNotEqual((await executor._docker("docker", "inspect", name))[0], 0)

    async def test_partial_start(self):
        uid = executor.uuid4()
        name = "assistant-shell-" + uid.hex
        original = executor._checked

        async def fail_after_start(*args, **kwargs):
            await original(*args, **kwargs)
            raise RuntimeError("Simulated lost start acknowledgement")

        with patch.object(executor, "uuid4", return_value=uid), patch.object(
                executor, "_checked", side_effect=fail_after_start):
            with self.assertRaisesRegex(RuntimeError, "lost start"):
                await executor.run_approved(self.first, "rw", "bash", "touch unexpected")
        self.assertNotEqual((await executor._docker("docker", "inspect", name))[0], 0)
        self.assertFalse((self.first / "unexpected").exists())

    async def test_redirected_parent(self):
        import os
        import subprocess
        alias = self.root / "redirect"
        if os.name == "nt":
            subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(alias), str(self.first)],
                           check=True, capture_output=True)
        else:
            alias.symlink_to(self.first, target_is_directory=True)
        with self.assertRaises(ValueError):
            await executor.run_approved(alias, "rw", "bash", "touch unexpected")
        self.assertFalse((self.first / "unexpected").exists())
