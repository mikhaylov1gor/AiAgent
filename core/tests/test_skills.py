import asyncio
import tempfile
import unittest
from pathlib import Path

from core.prompts import SKILLS_DIR, load_system_prompt
from core.skills import ReadSkillTool, SkillLibrary, parse_frontmatter
from core.tools import ToolRegistry


class SkillsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "skills"
        self.add("alpha", "---\nname: alpha\ndescription: >\n  first line\n  second line\n---\nDo it.")
        (self.root / "alpha" / "ref.txt").write_text("reference")
        (self.root.parent / "secret.txt").write_text("secret")

    def add(self, folder, text):
        (self.root / folder).mkdir(parents=True)
        (self.root / folder / "SKILL.md").write_text(text, encoding="utf-8")

    def test_frontmatter(self):
        meta, body = parse_frontmatter('---\r\nname: "x"\r\ndescription: a: b\r\n---\r\n\r\nBody\r\n')
        self.assertEqual((meta, body), ({"name": "x", "description": "a: b"}, "Body"))

    def test_broken_and_duplicate_skills_are_skipped(self):
        self.add("broken", "no frontmatter")
        self.add("nodesc", "---\nname: nodesc\n---\n")
        self.add("zz-copy", "---\nname: alpha\ndescription: copy\n---\n")
        with self.assertLogs("core.skills", "WARNING"):
            library = SkillLibrary([self.root])
        self.assertEqual([s.name for s in library.all()], ["alpha"])
        self.assertEqual(library.get("alpha").description, "first line second line")

    def test_read_skill(self):
        registry = ToolRegistry([ReadSkillTool(SkillLibrary([self.root]))])

        def read(**args):
            return asyncio.run(registry.execute("read_skill", args))

        self.assertEqual(read(name="alpha"), "Do it.")
        self.assertEqual(read(name="alpha", file="ref.txt"), "reference")
        self.assertIn("outside", read(name="alpha", file="../../secret.txt"))
        self.assertIn("unknown skill", read(name="beta"))

    def test_prompt_lists_skills_without_bodies(self):
        prompt = load_system_prompt(SkillLibrary([self.root]))
        self.assertIn("- alpha: first line second line", prompt)
        self.assertNotIn("Do it.", prompt)

    def test_bundled_skills_load(self):
        self.assertIsNotNone(SkillLibrary([SKILLS_DIR]).get("code-review"))


if __name__ == "__main__":
    unittest.main()
