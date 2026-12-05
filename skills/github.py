"""GitHub через REST API: поиск репозиториев, файлы, коммиты, issues и pull request'ы.

Токен GITHUB_TOKEN не обязателен: без него доступны только публичные данные
и не более 60 запросов в час. Создание issue и pull request'а требует токен.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import time
from typing import Any, Callable
from urllib.parse import quote

from core.tools.base import Tool, ToolError
from shared.config import setting
from skills import cli, http

API = "https://api.github.com"
VERSION_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
MAX_FILE_BYTES = 1_000_000
MAX_TEXT_CHARS = 20_000
MAX_BODY_CHARS = 6_000
_REPO = re.compile(r"[\w.-]+/[\w.-]+")
REPO_PARAMETER = {"type": "string", "description": "Repository as owner/name"}


def describe_error(exc: http.HttpError, has_token: bool) -> str:
    """Объяснение ошибки GitHub API, по которому модель может исправить вызов."""
    message = exc.body[:200]
    try:
        message = json.loads(exc.body).get("message", message)
    except ValueError:
        pass
    headers = exc.headers or {}
    if exc.status in (403, 429) and headers.get("X-RateLimit-Remaining") == "0":
        reset = time.strftime("%H:%M UTC", time.gmtime(int(headers.get("X-RateLimit-Reset", 0))))
        return f"GitHub API rate limit exceeded; it resets at {reset}. Set GITHUB_TOKEN to raise the limit."
    if exc.status == 401:
        return "GitHub rejected the token: check GITHUB_TOKEN."
    if exc.status == 404:
        return "not found on GitHub. The repository or file may be private: set GITHUB_TOKEN to access it."
    return f"GitHub returned HTTP {exc.status}: {message}"


class GitHub:
    """Клиент REST API: один запрос — один вызов call()."""

    def __init__(self, token: str | None = None, default_repo: str | None = None,
                 fetch: Callable = http.request) -> None:
        self.token = token
        self.default_repo = default_repo
        self.fetch = fetch

    def repo(self, value: str | None = None) -> str:
        """Репозиторий в виде owner/name; без аргумента — GITHUB_DEFAULT_REPO."""
        value = (value or self.default_repo or "").strip().strip("/")
        if not _REPO.fullmatch(value):
            hint = "" if value or self.default_repo else " GITHUB_DEFAULT_REPO is not set."
            raise ToolError(f"pass the repository as owner/name, for example sivkaburka47/AiAgent.{hint}")
        return value

    def call(self, method: str, path: str, body: dict | None = None, params: dict | None = None) -> Any:
        headers = {**VERSION_HEADERS, **({"Authorization": f"Bearer {self.token}"} if self.token else {})}
        try:
            response = self.fetch(method, http.with_query(API + path, params), headers=headers, body=body)
        except http.HttpError as exc:
            raise ToolError(describe_error(exc, bool(self.token))) from exc
        return response.json()


def _limit(value: Any, low: int, high: int, name: str = "limit") -> int:
    """Целое в диапазоне: реестр проверяет только типы верхнего уровня."""
    if type(value) is not int or not low <= value <= high:
        raise ToolError(f"{name} must be between {low} and {high}")
    return value


def _issue(item: dict) -> dict[str, Any]:
    return {
        "number": item["number"],
        "title": item["title"],
        "state": item["state"],
        "author": (item.get("user") or {}).get("login"),
        "created": item["created_at"][:10],
        "comments": item.get("comments", 0),
        "labels": [label["name"] for label in item.get("labels", [])][:5],
        "url": item["html_url"],
    }


def _file_content(item: dict) -> dict[str, Any]:
    """Текст файла из ответа contents API; большие и бинарные файлы не декодируются."""
    if item.get("size", 0) > MAX_FILE_BYTES:
        return {"content": f"[file is too large to read: {item['size']} bytes; {item.get('download_url')}]",
                "truncated": True}
    data = base64.b64decode(item.get("content") or "")
    if b"\x00" in data[:8000]:
        return {"content": f"[binary file, {len(data)} bytes]", "truncated": True}
    text = data.decode("utf-8", "replace")
    return {"content": text[:MAX_TEXT_CHARS], "truncated": len(text) > MAX_TEXT_CHARS}


class _GitHubTool(Tool):
    def __init__(self, client: GitHub) -> None:
        self.client = client
        if client.default_repo and "repo" in self.parameters["properties"]:
            self.description += f" Defaults to {client.default_repo} when the repository is omitted."


class SearchRepos(_GitHubTool):
    name = "github_search_repos"
    description = "Search public GitHub repositories by keywords; returns name, url, stars and description."
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Keywords, for example 'personal assistant agent'"},
            "limit": {"type": "integer", "description": "Maximum results, 1 to 20, default 5"},
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def execute(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            raise ToolError("query must not be empty")
        data = self.client.call("GET", "/search/repositories",
                                params={"q": query, "per_page": _limit(limit, 1, 20)})
        return [{
            "repo": item["full_name"],
            "url": item["html_url"],
            "stars": item["stargazers_count"],
            "language": item.get("language"),
            "description": (item.get("description") or "")[:200],
        } for item in data.get("items", [])[:limit]]


class ReadFile(_GitHubTool):
    name = "github_read_file"
    description = ("Read a file or list a directory of a repository. `ref` is a branch, tag or commit; "
                   "without it the default branch is used.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "path": {"type": "string", "description": "Path inside the repository; empty lists the root"},
            "ref": {"type": "string", "description": "Branch, tag or commit"},
        },
        "additionalProperties": False,
    }

    def execute(self, repo: str | None = None, path: str = "", ref: str | None = None) -> dict[str, Any]:
        repo = self.client.repo(repo)
        path = path.strip("/")
        data = self.client.call("GET", f"/repos/{repo}/contents/{quote(path, safe='/')}", params={"ref": ref})
        if isinstance(data, list):
            entries = [{"name": item["name"], "type": item["type"], "size": item.get("size", 0)} for item in data]
            return {"repo": repo, "path": path, "entries": entries}
        return {"repo": repo, "path": data["path"], "sha": data["sha"][:7], **_file_content(data)}


class ListCommits(_GitHubTool):
    name = "github_list_commits"
    description = "List recent commits of a repository, optionally only those that changed one file."
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "limit": {"type": "integer", "description": "Maximum commits, 1 to 30, default 5"},
            "path": {"type": "string", "description": "Only commits that changed this file"},
        },
        "additionalProperties": False,
    }

    def execute(self, repo: str | None = None, limit: int = 5, path: str | None = None) -> list[dict[str, Any]]:
        repo = self.client.repo(repo)
        data = self.client.call("GET", f"/repos/{repo}/commits",
                                params={"per_page": _limit(limit, 1, 30), "path": path})
        return [{
            "sha": item["sha"][:7],
            "message": item["commit"]["message"].split("\n", 1)[0][:120],
            "author": (item.get("author") or {}).get("login") or item["commit"]["author"]["name"],
            "date": item["commit"]["author"]["date"][:10],
        } for item in data[:limit]]


class ListIssues(_GitHubTool):
    name = "github_list_issues"
    description = "List issues of a repository by state; pull requests are not included."
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "state": {"type": "string", "description": "open (default), closed or all"},
            "limit": {"type": "integer", "description": "Maximum issues, 1 to 30, default 10"},
        },
        "additionalProperties": False,
    }

    def execute(self, repo: str | None = None, state: str = "open", limit: int = 10) -> list[dict[str, Any]]:
        if state not in ("open", "closed", "all"):
            raise ToolError("state must be open, closed or all")
        data = self.client.call("GET", f"/repos/{self.client.repo(repo)}/issues",
                                params={"state": state, "per_page": _limit(limit, 1, 30)})
        return [_issue(item) for item in data if "pull_request" not in item][:limit]


class GetIssue(_GitHubTool):
    name = "github_get_issue"
    description = "Read one issue with its latest comments."
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "number": {"type": "integer", "description": "Issue number"},
        },
        "required": ["number"],
        "additionalProperties": False,
    }

    def execute(self, repo: str | None = None, number: int = 0) -> dict[str, Any]:
        path = f"/repos/{self.client.repo(repo)}/issues/{_limit(number, 1, 10_000_000, 'number')}"
        issue = self.client.call("GET", path)
        if "pull_request" in issue:
            raise ToolError(f"#{number} is a pull request, not an issue")
        comments = self.client.call("GET", path + "/comments", params={"per_page": 100})[-10:]
        return {
            **_issue(issue),
            "body": (issue.get("body") or "")[:MAX_BODY_CHARS],
            "comments": [{
                "author": (item.get("user") or {}).get("login"),
                "created": item["created_at"][:10],
                "body": (item.get("body") or "")[:500],
            } for item in comments],
        }


class CreateIssue(_GitHubTool):
    name = "github_create_issue"
    description = ("Create an issue in a repository on the user's behalf. Needs GITHUB_TOKEN; "
                   "use it only when the user asks to create an issue.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "title": {"type": "string", "description": "Issue title"},
            "body": {"type": "string", "description": "Issue text in Markdown"},
        },
        "required": ["title"],
        "additionalProperties": False,
    }

    def execute(self, title: str, body: str = "", repo: str | None = None) -> dict[str, Any]:
        title = title.strip()
        if not title:
            raise ToolError("title must not be empty")
        if not self.client.token:
            raise ToolError("creating issues needs GITHUB_TOKEN")
        created = self.client.call("POST", f"/repos/{self.client.repo(repo)}/issues",
                                   body={"title": title[:256], "body": body})
        return {"number": created["number"], "title": created["title"], "url": created["html_url"]}


class ListPullRequests(_GitHubTool):
    name = "github_list_pull_requests"
    description = "List open pull requests of a repository."
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "limit": {"type": "integer", "description": "Maximum number of pull requests, 1 to 50"},
        },
        "additionalProperties": False,
    }

    def execute(self, repo: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        limit = min(max(int(limit), 1), 50)
        data = self.client.call("GET", f"/repos/{self.client.repo(repo)}/pulls",
                                params={"state": "open", "per_page": str(limit)})
        return [{"number": item["number"], "title": item["title"],
                 "head": item["head"]["ref"], "base": item["base"]["ref"],
                 "draft": item.get("draft", False), "url": item["html_url"]}
                for item in data]


class CreatePullRequest(_GitHubTool):
    name = "github_create_pull_request"
    description = ("Create a pull request on the user's behalf. Needs GITHUB_TOKEN, and the head "
                   "branch must already be pushed to GitHub; use it only when the user asks.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "title": {"type": "string", "description": "Pull request title"},
            "head": {"type": "string", "description": "Branch with the changes, for example feature/ui"},
            "base": {"type": "string", "description": "Target branch; default is the repository's default branch"},
            "body": {"type": "string", "description": "Description in Markdown"},
        },
        "required": ["title", "head"],
        "additionalProperties": False,
    }

    def execute(self, title: str, head: str, base: str | None = None,
                body: str = "", repo: str | None = None) -> dict[str, Any]:
        title, head = title.strip(), head.strip()
        if not title or not head:
            raise ToolError("title and head must not be empty")
        if not self.client.token:
            raise ToolError("creating pull requests needs GITHUB_TOKEN")
        repo = self.client.repo(repo)
        if not base:
            base = self.client.call("GET", f"/repos/{repo}")["default_branch"]
        created = self.client.call("POST", f"/repos/{repo}/pulls",
                                   body={"title": title[:256], "head": head, "base": base, "body": body})
        return {"number": created["number"], "title": created["title"], "url": created["html_url"],
                "head": head, "base": created["base"]["ref"]}


class CreateBranch(_GitHubTool):
    name = "github_create_branch"
    description = ("Create a new branch from an existing one. Needs GITHUB_TOKEN; "
                   "use it when preparing changes for a pull request.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "name": {"type": "string", "description": "New branch name, for example feature/my-fix"},
            "from_branch": {"type": "string", "description": "Source branch; default is the "
                                                             "repository's default branch"},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    def execute(self, name: str, from_branch: str | None = None, repo: str | None = None) -> dict[str, Any]:
        if not self.client.token:
            raise ToolError("creating branches needs GITHUB_TOKEN")
        name = name.strip()
        if not name or name.startswith("/") or name.endswith("/") or not re.fullmatch(r"[\w./-]+", name):
            raise ToolError(f"branch name {name!r} is not valid")
        repo = self.client.repo(repo)
        if not from_branch:
            from_branch = self.client.call("GET", f"/repos/{repo}")["default_branch"]
        source = self.client.call("GET", f"/repos/{repo}/git/ref/heads/{quote(from_branch, safe='')}")
        created = self.client.call("POST", f"/repos/{repo}/git/refs",
                                   body={"ref": f"refs/heads/{name}", "sha": source["object"]["sha"]})
        return {"branch": name, "from": from_branch, "sha": created["object"]["sha"][:7]}


class CommitFile(_GitHubTool):
    name = "github_commit_file"
    description = ("Create or update a single text file on a branch with a commit. Needs GITHUB_TOKEN; "
                   "binary files are not supported. The branch must already exist on GitHub.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "path": {"type": "string", "description": "File path from the repository root, for example docs/notes.md"},
            "message": {"type": "string", "description": "Commit message"},
            "content": {"type": "string", "description": "New file text (UTF-8)"},
            "branch": {"type": "string", "description": "Target branch; default is the repository's default branch"},
        },
        "required": ["path", "message", "content"],
        "additionalProperties": False,
    }

    def execute(self, path: str, message: str, content: str, branch: str | None = None,
                repo: str | None = None) -> dict[str, Any]:
        if not self.client.token:
            raise ToolError("committing files needs GITHUB_TOKEN")
        path, message = path.strip().lstrip("/"), message.strip()
        if not path or not message:
            raise ToolError("path and message must not be empty")
        repo = self.client.repo(repo)
        if not branch:
            branch = self.client.call("GET", f"/repos/{repo}")["default_branch"]
        quoted = quote(path, safe="/")
        try:  # обновление требует sha текущего файла; 404 — создаём новый
            current = self.client.call("GET", f"/repos/{repo}/contents/{quoted}", params={"ref": branch})
            existing_sha = current["sha"]
        except ToolError:
            existing_sha = None
        body = {"message": message, "branch": branch,
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii")}
        if existing_sha:
            body["sha"] = existing_sha
        changed = self.client.call("PUT", f"/repos/{repo}/contents/{quoted}", body=body)
        return {"path": changed["content"]["path"], "branch": branch,
                "commit": changed["commit"]["sha"][:7], "url": changed["commit"]["html_url"]}


class MergePullRequest(_GitHubTool):
    name = "github_merge_pull_request"
    description = ("Merge a pull request. Needs GITHUB_TOKEN; use it only when the user asks to merge.")
    parameters = {
        "type": "object",
        "properties": {
            "repo": REPO_PARAMETER,
            "number": {"type": "integer", "description": "Pull request number"},
            "method": {"type": "string", "description": "merge, rebase or squash; default merge"},
            "delete_branch": {"type": "boolean", "description": "Delete the head branch after merging"},
        },
        "required": ["number"],
        "additionalProperties": False,
    }

    def execute(self, number: int, method: str = "merge", delete_branch: bool = False,
                repo: str | None = None) -> dict[str, Any]:
        if not self.client.token:
            raise ToolError("merging pull requests needs GITHUB_TOKEN")
        if method not in ("merge", "rebase", "squash"):
            raise ToolError("method must be merge, rebase or squash")
        repo = self.client.repo(repo)
        done = self.client.call("PUT", f"/repos/{repo}/pulls/{int(number)}/merge",
                                body={"merge_method": method, "delete_branch": delete_branch is True})
        return {"number": int(number), "merged": done.get("merged", True),
                "sha": (done.get("sha") or "")[:7], "method": method}


TOOLS = (SearchRepos, ReadFile, ListCommits, ListIssues, GetIssue, CreateIssue,
         ListPullRequests, CreatePullRequest, CreateBranch, CommitFile, MergePullRequest)


def create_github_tools(fetch: Callable = http.request) -> list[Tool]:
    """Инструменты GitHub с настройками из окружения и .env."""
    client = GitHub(setting("GITHUB_TOKEN"), setting("GITHUB_DEFAULT_REPO"), fetch)
    return [tool(client) for tool in TOOLS]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="GitHub: репозитории, файлы, коммиты и issues")
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="поиск репозиториев")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=5)
    file = commands.add_parser("file", help="файл или каталог; repo можно опустить")
    file.add_argument("path")
    file.add_argument("repo", nargs="?")
    file.add_argument("--ref")
    commits = commands.add_parser("commits", help="последние коммиты")
    commits.add_argument("repo", nargs="?")
    commits.add_argument("--limit", type=int, default=5)
    issues = commands.add_parser("issues", help="список issues")
    issues.add_argument("repo", nargs="?")
    issues.add_argument("--state", default="open")
    issue = commands.add_parser("issue", help="один issue с комментариями")
    issue.add_argument("number", type=int)
    issue.add_argument("repo", nargs="?")
    new = commands.add_parser("create-issue", help="создать issue (нужен токен)")
    new.add_argument("repo")
    new.add_argument("title")
    new.add_argument("body", nargs="?", default="")
    prs = commands.add_parser("prs", help="список открытых pull request'ов")
    prs.add_argument("repo", nargs="?")
    prs.add_argument("--limit", type=int, default=10)
    create_pr = commands.add_parser("create-pr", help="создать pull request (нужен токен)")
    create_pr.add_argument("repo")
    create_pr.add_argument("title")
    create_pr.add_argument("head")
    create_pr.add_argument("--base")
    create_pr.add_argument("--body", default="")
    branch = commands.add_parser("branch", help="создать ветку (нужен токен)")
    branch.add_argument("name")
    branch.add_argument("--from-branch", dest="from_branch")
    branch.add_argument("repo", nargs="?")
    commit = commands.add_parser("commit-file", help="создать/обновить файл с коммитом (нужен токен)")
    commit.add_argument("path")
    commit.add_argument("message")
    commit.add_argument("--branch")
    commit.add_argument("--file", required=True, help="локальный файл с новым содержимым")
    commit.add_argument("repo", nargs="?")
    merge = commands.add_parser("merge", help="смержить pull request (нужен токен)")
    merge.add_argument("number", type=int)
    merge.add_argument("--method", choices=["merge", "rebase", "squash"], default="merge")
    merge.add_argument("--delete-branch", action="store_true")
    merge.add_argument("repo", nargs="?")
    args = parser.parse_args(argv)
    tools = {tool.name.removeprefix("github_"): tool for tool in create_github_tools()}
    if args.command == "search":
        result = tools["search_repos"].execute(args.query, args.limit)
    elif args.command == "file":
        result = tools["read_file"].execute(args.repo, args.path, args.ref)
    elif args.command == "commits":
        result = tools["list_commits"].execute(args.repo, args.limit)
    elif args.command == "issues":
        result = tools["list_issues"].execute(args.repo, args.state)
    elif args.command == "issue":
        result = tools["get_issue"].execute(args.repo, args.number)
    elif args.command == "prs":
        result = tools["list_pull_requests"].execute(args.repo, args.limit)
    elif args.command == "create-pr":
        result = tools["create_pull_request"].execute(args.title, args.head, args.base, args.body, args.repo)
    elif args.command == "branch":
        result = tools["create_branch"].execute(args.name, args.from_branch, args.repo)
    elif args.command == "commit-file":
        content = open(args.file, encoding="utf-8").read()
        result = tools["commit_file"].execute(args.path, args.message, content, args.branch, args.repo)
    elif args.command == "merge":
        result = tools["merge_pull_request"].execute(args.number, args.method, args.delete_branch, args.repo)
    else:
        result = tools["create_issue"].execute(args.title, args.body, args.repo)
    print(json.dumps(result, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    cli.run(main)
