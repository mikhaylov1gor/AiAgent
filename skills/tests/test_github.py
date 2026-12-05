import asyncio
import base64
import email.message
import json
import unittest

from core.tools import ToolRegistry
from core.tools.base import ToolError
from skills import http
from skills.github import GitHub, TOOLS, describe_error
from skills.tests.support import api, execute, json_reply, reply


def file_item(text, size=None, path="README.md"):
    data = text.encode("utf-8")
    return {"path": path, "sha": "0123456789abcdef", "size": size if size is not None else len(data),
            "content": base64.b64encode(data).decode(), "download_url": "https://raw/x"}


ISSUE = {"number": 3, "title": "Bug", "state": "open", "user": {"login": "ann"}, "body": "It breaks",
         "created_at": "2026-12-04T10:00:00Z", "html_url": "https://github.com/o/r/issues/3",
         "comments": 2, "labels": [{"name": "bug"}]}
COMMIT = {"sha": "abcdef1234", "commit": {
    "message": "Title\n\nLong body", "author": {"name": "Ann", "date": "2026-12-05T10:00:00Z"}}}


class ClientTest(unittest.TestCase):
    def test_request_headers_and_default_repo(self):
        fetch, calls = api(("GET", "/repos/o/r/commits", json_reply([])))
        GitHub("tok", "o/r", fetch).call("GET", "/repos/o/r/commits", params={"per_page": 5, "path": None})
        method, path, query, headers, body = calls[0]
        self.assertEqual((method, path, query, body), ("GET", "/repos/o/r/commits", {"per_page": "5"}, None))
        self.assertEqual((headers["Authorization"], headers["X-GitHub-Api-Version"]), ("Bearer tok", "2022-11-28"))
        fetch, calls = api(("GET", "/repos/o/r/commits", json_reply([])))
        GitHub(fetch=fetch).call("GET", "/repos/o/r/commits")
        self.assertNotIn("Authorization", calls[0][3])

    def test_repo_names(self):
        client = GitHub(None, "o/r", api()[0])
        self.assertEqual((client.repo(None), client.repo(" a/b "), client.repo("/c/d/")), ("o/r", "a/b", "c/d"))
        for bad in ("just-name", "http://x/y", "a/b/c"):
            with self.subTest(bad=bad), self.assertRaises(ToolError):
                client.repo(bad)
        with self.assertRaisesRegex(ToolError, "GITHUB_DEFAULT_REPO is not set"):
            GitHub(fetch=api()[0]).repo(None)

    def test_errors_are_explained(self):
        def failure(status, headers):
            message = email.message.Message()
            for key, value in headers.items():
                message[key] = value
            return http.HttpError(status, json.dumps({"message": "Validation Failed"}), "https://api.github.com/x", message)

        cases = [
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2000000000"},
             "rate limit exceeded; it resets at 03:33 UTC. Set GITHUB_TOKEN"),
            (401, {}, "check GITHUB_TOKEN"),
            (404, {}, "may be private"),
            (422, {}, "GitHub returned HTTP 422: Validation Failed"),
        ]
        for status, headers, message in cases:
            with self.subTest(status=status):
                self.assertIn(message, describe_error(failure(status, headers), True))


class ToolsTest(unittest.TestCase):
    def tools(self, *routes, token=None):
        fetch, calls = api(*routes)
        client = GitHub(token, "o/r", fetch)
        return {tool.name: tool for tool in (cls(client) for cls in TOOLS)}, calls

    def test_search(self):
        items = [{"full_name": "a/b", "html_url": "https://github.com/a/b", "stargazers_count": 5,
                  "language": "Python", "description": "Desc " * 100},
                 {"full_name": "c/d", "html_url": "https://github.com/c/d", "stargazers_count": 0},
                 {"full_name": "e/f", "html_url": "https://github.com/e/f", "stargazers_count": 1}]
        tools, calls = self.tools(("GET", "/search/repositories", json_reply({"items": items})))
        self.assertEqual(execute(tools["github_search_repos"], query="litellm", limit=2), [
            {"repo": "a/b", "url": "https://github.com/a/b", "stars": 5, "language": "Python", "description": "Desc " * 40},
            {"repo": "c/d", "url": "https://github.com/c/d", "stars": 0, "language": None, "description": ""}])
        self.assertEqual(calls[0][2], {"q": "litellm", "per_page": "2"})

    def test_read_file_and_directory(self):
        text = "Привет\n"
        tools, calls = self.tools(
            ("GET", "/repos/o/r/contents/", json_reply([{"name": "src", "type": "dir", "size": 0},
                                                        {"name": "a.txt", "type": "file", "size": 3}])),
            ("GET", "/repos/o/r/contents/a%20b.txt", json_reply(file_item(text, path="a b.txt"))),
            ("GET", "/repos/o/r/contents/big.bin", json_reply(file_item("", size=5_000_000, path="big.bin"))),
            ("GET", "/repos/o/r/contents/blob.bin", json_reply(file_item("\0\x01binary", path="blob.bin"))))
        read = tools["github_read_file"]
        self.assertEqual(execute(read, path="/"), {"repo": "o/r", "path": "", "entries": [
            {"name": "src", "type": "dir", "size": 0}, {"name": "a.txt", "type": "file", "size": 3}]})
        self.assertEqual(execute(read, path="a b.txt", ref="main"),
                         {"repo": "o/r", "path": "a b.txt", "sha": "0123456", "content": text, "truncated": False})
        self.assertEqual((calls[-1][1], calls[-1][2]), ("/repos/o/r/contents/a%20b.txt", {"ref": "main"}))
        self.assertIn("too large to read: 5000000 bytes", execute(read, path="big.bin")["content"])
        self.assertTrue(execute(read, path="blob.bin")["content"].startswith("[binary file, 8 bytes]"))

    def test_commits_issues_and_comments(self):
        pull = dict(ISSUE, number=7, title="PR", pull_request={"url": "x"})
        comment = {"user": {"login": "bob"}, "created_at": "2026-12-04T11:00:00Z", "body": "Same here"}
        tools, calls = self.tools(("GET", "/repos/o/r/commits", json_reply([COMMIT] * 8)),
                                  ("GET", "/repos/o/r/issues", json_reply([pull, ISSUE])),
                                  ("GET", "/repos/o/r/issues/3", json_reply(ISSUE)),
                                  ("GET", "/repos/o/r/issues/3/comments", json_reply([comment] * 12)))
        self.assertEqual(execute(tools["github_list_commits"], path="x.txt", limit=2),
                         [{"sha": "abcdef1", "message": "Title", "author": "Ann", "date": "2026-12-05"}] * 2)
        self.assertEqual(calls[0][2], {"per_page": "2", "path": "x.txt"})
        self.assertEqual([item["number"] for item in execute(tools["github_list_issues"])], [3])  # PR пропущен
        one = execute(tools["github_get_issue"], number=3)
        self.assertEqual((one["title"], one["labels"], one["body"]), ("Bug", ["bug"], "It breaks"))
        self.assertEqual(one["comments"], [{"author": "bob", "created": "2026-12-04", "body": "Same here"}] * 10)

    def test_pull_requests(self):
        pr = {"number": 7, "title": "Skills", "html_url": "https://github.com/o/r/pull/7", "draft": False,
              "head": {"ref": "feature/skills"}, "base": {"ref": "main"}}
        repo = {"default_branch": "main"}
        tools, calls = self.tools(("GET", "/repos/o/r/pulls", json_reply([pr])))
        listed = execute(tools["github_list_pull_requests"])
        self.assertEqual(listed[0]["number"], 7)
        self.assertEqual((listed[0]["head"], listed[0]["base"]), ("feature/skills", "main"))
        self.assertEqual(calls[0][2], {"state": "open", "per_page": "10"})
        tools, calls = self.tools(("POST", "/repos/o/r/pulls", json_reply(dict(pr, number=8))))
        self.assertEqual(execute(tools["github_create_pull_request"], title="New", head="feature/x"),
                         "Error: creating pull requests needs GITHUB_TOKEN")
        self.assertEqual(calls, [])
        tools, calls = self.tools(("GET", "/repos/o/r", json_reply(repo)),
                                  ("POST", "/repos/o/r/pulls", json_reply(dict(pr, number=8))), token="tok")
        made = execute(tools["github_create_pull_request"], title=" Skills ", head=" feature/skills ", body="Text")
        self.assertEqual(made["number"], 8)
        self.assertEqual(calls[0][1], "/repos/o/r")  # base не задан — смотрим ветку по умолчанию
        self.assertEqual(calls[1][4], {"title": "Skills", "head": "feature/skills",
                                       "base": "main", "body": "Text"})

    def test_branch_commit_and_merge(self):
        tools, calls = self.tools(
            ("GET", "/repos/o/r", json_reply({"default_branch": "main"})),
            ("GET", "/repos/o/r/git/ref/heads/main", json_reply({"object": {"sha": "abc1234"}})),
            ("POST", "/repos/o/r/git/refs", json_reply({"object": {"sha": "def5678"}})),
            ("GET", "/repos/o/r/contents/docs/notes.md", json_reply({"sha": "oldsha"})),
            ("PUT", "/repos/o/r/contents/docs/notes.md",
             json_reply({"content": {"path": "docs/notes.md"},
                         "commit": {"sha": "c0ffee0deadbeef", "html_url": "https://github.com/o/r/commit/c0ffee0"}})),
            ("PUT", "/repos/o/r/pulls/7/merge", json_reply({"merged": True, "sha": "deadbeefcafebabe"})),
            token="tok",
        )
        made = execute(tools["github_create_branch"], name="feature/x")
        self.assertEqual((made["branch"], made["from"], made["sha"]), ("feature/x", "main", "def5678"))
        self.assertEqual(calls[2][4], {"ref": "refs/heads/feature/x", "sha": "abc1234"})
        changed = execute(tools["github_commit_file"], path="/docs/notes.md", message="Update", content="Текст")
        self.assertEqual((changed["commit"], changed["path"]), ("c0ffee0", "docs/notes.md"))
        put = calls[5][4]
        self.assertEqual(put["sha"], "oldsha")  # обновление: sha текущего файла
        self.assertEqual(base64.b64decode(put["content"]).decode("utf-8"), "Текст")
        merged = execute(tools["github_merge_pull_request"], number=7, method="squash")
        self.assertEqual((merged["merged"], merged["sha"]), (True, "deadbee"))
        self.assertEqual(calls[6][1], "/repos/o/r/pulls/7/merge")
        self.assertEqual(calls[6][4], {"merge_method": "squash", "delete_branch": False})

    def test_commit_creates_file_when_missing(self):
        missing = http.HttpError(404, json.dumps({"message": "Not Found"}), "u")
        tools, calls = self.tools(
            ("GET", "/repos/o/r", json_reply({"default_branch": "main"})),
            ("GET", "/repos/o/r/contents/new.md", missing),
            ("PUT", "/repos/o/r/contents/new.md",
             json_reply({"content": {"path": "new.md"},
                         "commit": {"sha": "abc", "html_url": "https://github.com/o/r/commit/abc"}})),
            token="tok",
        )
        made = execute(tools["github_commit_file"], path="new.md", message="Add", content="hi")
        self.assertEqual(made["commit"], "abc")
        self.assertNotIn("sha", calls[2][4])  # создание: без sha

    def test_writes_require_token(self):
        tools, calls = self.tools(token=None)
        expected = (("github_create_branch", {"name": "x"}, "creating branches needs GITHUB_TOKEN"),
                    ("github_commit_file", {"path": "a", "message": "m", "content": "c"},
                     "committing files needs GITHUB_TOKEN"),
                    ("github_merge_pull_request", {"number": 1}, "merging pull requests needs GITHUB_TOKEN"))
        for name, kwargs, message in expected:
            with self.subTest(name=name):
                self.assertEqual(execute(tools[name], **kwargs), f"Error: {message}")
        self.assertEqual(calls, [])

    def test_create_issue_needs_a_token(self):
        created = json_reply({"number": 9, "title": "New", "html_url": "https://github.com/o/r/issues/9"})
        tools, calls = self.tools(("POST", "/repos/o/r/issues", created))
        self.assertEqual(execute(tools["github_create_issue"], title="New"), "Error: creating issues needs GITHUB_TOKEN")
        self.assertEqual(calls, [])
        tools, calls = self.tools(("POST", "/repos/o/r/issues", created), token="tok")
        self.assertEqual(execute(tools["github_create_issue"], title="  New  ", body="Text"),
                         {"number": 9, "title": "New", "url": "https://github.com/o/r/issues/9"})
        self.assertEqual((calls[0][0], calls[0][4], calls[0][3]["Authorization"]),
                         ("POST", {"title": "New", "body": "Text"}, "Bearer tok"))

    def test_validation_and_schemas(self):
        tools, _ = self.tools()
        registry = ToolRegistry(tools.values())
        for name, arguments in (
                ("github_search_repos", {"query": " "}), ("github_search_repos", {"query": "x", "limit": 21}),
                ("github_list_commits", {"limit": True}), ("github_list_commits", {"repo": "nope"}),
                ("github_get_issue", {}), ("github_get_issue", {"number": 0}),
                ("github_list_issues", {"state": "weird"})):
            with self.subTest(name=name, arguments=arguments):
                self.assertIn("Error:", asyncio.run(registry.execute(name, arguments)))
        self.assertEqual(len(registry.schemas()), len(TOOLS))
        self.assertIn("Defaults to o/r", tools["github_read_file"].description)
        self.assertNotIn("Defaults", tools["github_search_repos"].description)


if __name__ == "__main__":
    unittest.main()
