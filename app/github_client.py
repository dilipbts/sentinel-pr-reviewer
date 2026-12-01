import httpx
from unidiff import PatchSet
from app.config import settings

IGNORED_EXTENSIONS = (".lock", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".min.js", ".pdf")
IGNORED_FILENAMES = ("package-lock.json", "yarn.lock", "poetry.lock", "uv.lock")


async def fetch_pr_diff(repo_full_name: str, pr_number: int) -> str:
    url = f"https://api.github.com/repos/{repo_full_name}/pulls/{pr_number}"
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github.v3.diff",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        return response.text


def parse_diff(raw_diff: str) -> list[dict]:
    patch_set = PatchSet(raw_diff)
    parsed_files = []

    for patched_file in patch_set:
        if patched_file.is_removed_file or patched_file.is_binary_file:
            continue

        file_path = patched_file.path
        if file_path.endswith(IGNORED_EXTENSIONS) or file_path.split("/")[-1] in IGNORED_FILENAMES:
            continue

        hunks_data = []
        for hunk in patched_file:
            lines_with_numbers = []
            for line in hunk:
                line_num = line.target_line_no if line.target_line_no is not None else "-"
                prefix = "+" if line.is_added else ("-" if line.is_removed else " ")
                lines_with_numbers.append(f"{line_num:>4} | {prefix}{line.value.rstrip()}")

            hunks_data.append("\n".join(lines_with_numbers))

        if hunks_data:
            parsed_files.append({
                "file_path": file_path,
                "diff_with_lines": "\n...\n".join(hunks_data),
            })

    return parsed_files


async def fetch_repo_tree(repo_full_name: str, head_sha: str) -> list[str]:
    url = f"https://api.github.com/repos/{repo_full_name}/git/trees/{head_sha}?recursive=1"
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        tree = response.json().get("tree", [])
        return [
            item["path"]
            for item in tree
            if item["type"] == "blob" and item["path"].endswith(".py")
        ]


async def fetch_file_content(repo_full_name: str, file_path: str, ref: str) -> str:
    url = f"https://api.github.com/repos/{repo_full_name}/contents/{file_path}?ref={ref}"
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        return response.text


async def post_pr_review(
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    summary_body: str,
    inline_comments: list[dict],
) -> None:
    url = f"https://api.github.com/repos/{repo_full_name}/pulls/{pr_number}/reviews"
    headers = {
        "Authorization": f"Bearer {settings.github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload = {
        "commit_id": head_sha,
        "body": summary_body,
        "event": "COMMENT",
        "comments": [
            {
                "path": c["path"],
                "line": c["line"],
                "side": "RIGHT",
                "body": c["body"],
            }
            for c in inline_comments
        ],
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, headers=headers, json=payload)
        response.raise_for_status()