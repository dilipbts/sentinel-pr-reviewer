import re
import httpx
from app.config import settings


def _github_headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.github_token.strip()}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _resolve_repo_path(owner_or_full: str, repo_or_next: str | None = None) -> tuple[str, str | None]:
    """Support both 'owner/repo' as a single string and separate (owner, repo) arguments."""
    if "/" in owner_or_full:
        return owner_or_full, repo_or_next
    return f"{owner_or_full}/{repo_or_next}", None


def parse_diff_added_lines(raw_diff: str) -> dict[str, set[int]]:
    """Map each modified file path to the exact set of right-side line numbers added in the diff."""
    added_lines: dict[str, set[int]] = {}
    current_file: str | None = None
    right_line = 0

    for line in raw_diff.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            added_lines.setdefault(current_file, set())
        elif line.startswith("@@ ") and current_file:
            match = re.search(r"\+(\d+)", line)
            if match:
                right_line = int(match.group(1))
        elif current_file and not line.startswith("--- "):
            if line.startswith("+"):
                added_lines[current_file].add(right_line)
                right_line += 1
            elif line.startswith("-"):
                continue
            else:
                right_line += 1

    return added_lines


async def fetch_repo_tree(owner_or_full: str, repo_or_ref: str, ref: str | None = None) -> list[dict]:
    """Fetch recursive git tree entries accepting either (repo_full_name, ref) or (owner, repo, ref)."""
    if ref is None:
        repo_full_name, target_ref = owner_or_full, repo_or_ref
    else:
        repo_full_name, target_ref = f"{owner_or_full}/{repo_or_ref}", ref

    tree_url = f"https://api.github.com/repos/{repo_full_name}/git/trees/{target_ref}?recursive=1"
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.get(tree_url, headers=_github_headers())
        if resp.status_code != 200:
            print(f"[GITHUB ERROR] Repo tree {resp.status_code}: {resp.text}", flush=True)
            return []
        return resp.json().get("tree", [])


async def fetch_file_content(
    owner_or_full: str,
    repo_or_path: str,
    path_or_ref: str,
    ref: str | None = None,
) -> str:
    """Fetch raw file content accepting either (repo_full_name, path, ref) or (owner, repo, path, ref)."""
    if ref is None:
        repo_full_name, file_path, target_ref = owner_or_full, repo_or_path, path_or_ref
    else:
        repo_full_name, file_path, target_ref = f"{owner_or_full}/{repo_or_path}", path_or_ref, ref

    raw_url = f"https://api.github.com/repos/{repo_full_name}/contents/{file_path}?ref={target_ref}"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(raw_url, headers=_github_headers("application/vnd.github.raw+json"))
        if resp.status_code != 200:
            print(f"[GITHUB ERROR] File content ({file_path}) {resp.status_code}: {resp.text}", flush=True)
            return ""
        return resp.text


async def fetch_pr_diff_and_files(owner: str, repo: str, pr_number: int) -> tuple[str, list[str]]:
    """Fetch unified diff and changed Python filenames for a Pull Request."""
    pr_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}"
    files_url = f"{pr_url}/files?per_page=100"

    async with httpx.AsyncClient(timeout=20.0) as client:
        files_resp = await client.get(files_url, headers=_github_headers())
        if files_resp.status_code != 200:
            print(f"[GITHUB ERROR] PR files {files_resp.status_code}: {files_resp.text}", flush=True)
            return "", []

        changed_files = [
            f["filename"]
            for f in files_resp.json()
            if f["filename"].endswith(".py") and f.get("status") != "removed"
        ]
        if not changed_files:
            return "", []

        diff_resp = await client.get(pr_url, headers=_github_headers("application/vnd.github.v3.diff"))
        if diff_resp.status_code != 200:
            print(f"[GITHUB ERROR] PR diff {diff_resp.status_code}: {diff_resp.text}", flush=True)
            return "", changed_files

        return diff_resp.text, changed_files


async def fetch_commit_diff_and_files(owner: str, repo: str, commit_sha: str) -> tuple[str, list[str]]:
    """Fetch unified diff and changed Python filenames for a direct commit push."""
    url = f"https://api.github.com/repos/{owner}/{repo}/commits/{commit_sha}"

    async with httpx.AsyncClient(timeout=20.0) as client:
        meta_resp = await client.get(url, headers=_github_headers())
        if meta_resp.status_code != 200:
            print(f"[GITHUB ERROR] Commit fetch {meta_resp.status_code}: {meta_resp.text}", flush=True)
            return "", []

        changed_files = [
            f["filename"]
            for f in meta_resp.json().get("files", [])
            if f["filename"].endswith(".py") and f.get("status") != "removed"
        ]
        if not changed_files:
            return "", []

        diff_resp = await client.get(url, headers=_github_headers("application/vnd.github.v3.diff"))
        if diff_resp.status_code != 200:
            print(f"[GITHUB ERROR] Commit diff {diff_resp.status_code}: {diff_resp.text}", flush=True)
            return "", changed_files

        return diff_resp.text, changed_files


async def fetch_repo_python_files(owner: str, repo: str, ref: str, max_files: int = 30) -> dict[str, str]:
    """Fetch repository Python source files at a commit SHA."""
    tree = await fetch_repo_tree(owner, repo, ref)
    py_contents: dict[str, str] = {}

    py_paths = [
        item["path"]
        for item in tree
        if item.get("type") == "blob" and item.get("path", "").endswith(".py")
    ][:max_files]

    for path in py_paths:
        content = await fetch_file_content(owner, repo, path, ref)
        if content:
            py_contents[path] = content

    return py_contents


async def post_pr_review(
    owner: str,
    repo: str,
    pr_number: int,
    commit_sha: str,
    review,
    added_lines_map: dict[str, set[int]],
) -> None:
    """Post an automated review with inline diff comments onto a Pull Request."""
    url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}/reviews"
    valid_comments = []

    for c in review.comments:
        file_lines = added_lines_map.get(c.path, set())
        if not file_lines:
            continue
        target_line = c.line if c.line in file_lines else min(file_lines, key=lambda x: abs(x - c.line))
        valid_comments.append(
            {
                "path": c.path,
                "line": target_line,
                "side": "RIGHT",
                "body": c.body,
            }
        )

    payload = {
        "commit_id": commit_sha,
        "body": f"### SentinelPR Automated Review\n\n{review.summary}",
        "event": "COMMENT",
        "comments": valid_comments,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=_github_headers(), json=payload)
        if resp.status_code not in (200, 201):
            print(f"[GITHUB ERROR] Post PR review {resp.status_code}: {resp.text}", flush=True)


async def post_commit_comment(owner: str, repo: str, commit_sha: str, review) -> None:
    """Post SentinelPR's summary and line findings directly onto a pushed commit."""
    url = f"https://api.github.com/repos/{owner}/{repo}/commits/{commit_sha}/comments"
    lines = [f"### SentinelPR Automated Commit Review\n\n{review.summary}\n"]
    for c in review.comments:
        lines.append(f"- **`{c.path}` (Line {c.line}):** {c.body}")

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=_github_headers(), json={"body": "\n".join(lines)})
        if resp.status_code not in (200, 201):
            print(f"[GITHUB ERROR] Commit comment {resp.status_code}: {resp.text}", flush=True)