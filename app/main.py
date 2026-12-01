import hashlib
import hmac
import inspect
import traceback
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request

from app.ast_analyzer import analyze_blast_radius
from app.config import settings
from app.github_client import (
    fetch_commit_diff_and_files,
    fetch_pr_diff_and_files,
    parse_diff_added_lines,
    post_commit_comment,
    post_pr_review,
)
from app.reviewer import generate_pr_review

app = FastAPI(title="SentinelPR", version="1.0.0")


def verify_github_signature(payload_body: bytes, signature_header: str | None) -> bool:
    """Validate GitHub X-Hub-Signature-256 HMAC SHA-256 header."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    secret = settings.github_webhook_secret.strip().encode("utf-8")
    expected_mac = hmac.new(secret, msg=payload_body, digestmod=hashlib.sha256)
    expected_signature = f"sha256={expected_mac.hexdigest()}"
    return hmac.compare_digest(expected_signature, signature_header)


async def _invoke_reviewer(
    raw_diff: str,
    blast_radius_report: dict | str,
    parsed_files: list[dict],
    added_lines_map: dict[str, set[int]],
    repo_full_name: str,
    pr_number: int = 0,
):
    """Adapt arguments dynamically to match generate_pr_review's signature in app/reviewer.py."""
    sig = inspect.signature(generate_pr_review)
    param_names = list(sig.parameters.keys())

    candidates = {
        "raw_diff": raw_diff,
        "diff": raw_diff,
        "diff_text": raw_diff,
        "pr_diff": raw_diff,
        "code_diff": raw_diff,
        "blast_radius_report": blast_radius_report,
        "blast_radius": blast_radius_report,
        "ast_report": blast_radius_report,
        "ast_analysis": blast_radius_report,
        "parsed_files": parsed_files,
        "files": parsed_files,
        "changed_files": parsed_files,
        "added_lines_map": added_lines_map,
        "added_lines": added_lines_map,
        "repo_full_name": repo_full_name,
        "pr_number": pr_number,
    }

    kwargs = {name: candidates[name] for name in param_names if name in candidates}
    if len(kwargs) == len(param_names):
        result = generate_pr_review(**kwargs)
    else:
        # Positional fallback for custom parameter names: (diff/files, blast_radius)
        pos_args = []
        for idx, name in enumerate(param_names):
            if name in candidates:
                pos_args.append(candidates[name])
            elif idx == 0:
                pos_args.append(parsed_files if "file" in name else raw_diff)
            elif idx == 1:
                pos_args.append(blast_radius_report)
        result = generate_pr_review(*pos_args)

    if inspect.isawaitable(result):
        return await result
    return result


async def process_pr_review(owner: str, repo: str, pr_number: int, head_sha: str) -> None:
    """Background pipeline for Pull Requests: diff -> Tree-sitter AST -> Gemini -> PR review."""
    repo_full_name = f"{owner}/{repo}"
    print(f"[TASK STARTED] Processing {repo_full_name} PR #{pr_number}...", flush=True)
    try:
        print("[1/4] Fetching PR diff from GitHub...", flush=True)
        raw_diff, changed_files = await fetch_pr_diff_and_files(owner, repo, pr_number)
        if not changed_files:
            print(f"[SKIPPED] No reviewable Python files in PR #{pr_number}.", flush=True)
            return

        added_lines_map = parse_diff_added_lines(raw_diff)
        parsed_files = [
            {
                "file_path": path,
                "filename": path,
                "patch": raw_diff,
                "added_lines": sorted(added_lines_map.get(path, set())),
            }
            for path in changed_files
        ]

        print(f"[2/4] Running AST blast-radius analysis on {len(changed_files)} file(s)...", flush=True)
        blast_radius_report = await analyze_blast_radius(
            repo_full_name=repo_full_name,
            head_sha=head_sha,
            parsed_files=parsed_files,
        )

        print("[3/4] Calling Gemini API for code review...", flush=True)
        review_result = await _invoke_reviewer(
            raw_diff=raw_diff,
            blast_radius_report=blast_radius_report,
            parsed_files=parsed_files,
            added_lines_map=added_lines_map,
            repo_full_name=repo_full_name,
            pr_number=pr_number,
        )

        comments_count = len(getattr(review_result, "comments", []))
        print(f"[4/4] Posting {comments_count} inline comment(s) to PR #{pr_number}...", flush=True)
        await post_pr_review(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            commit_sha=head_sha,
            review=review_result,
            added_lines_map=added_lines_map,
        )
        print(
            f"[REVIEW POSTED] Posted {comments_count} inline comment(s) to PR #{pr_number}!",
            flush=True,
        )
    except Exception as exc:
        print(f"[TASK ERROR] Failed processing {repo_full_name} PR #{pr_number}: {exc}", flush=True)
        traceback.print_exc()


async def process_commit_review(owner: str, repo: str, commit_sha: str) -> None:
    """Background pipeline for direct pushes to main: diff -> Tree-sitter AST -> Gemini -> commit comment."""
    repo_full_name = f"{owner}/{repo}"
    print(f"[TASK STARTED] Processing direct push {repo_full_name} @ {commit_sha[:7]}...", flush=True)
    try:
        print("[1/4] Fetching commit diff from GitHub...", flush=True)
        raw_diff, changed_files = await fetch_commit_diff_and_files(owner, repo, commit_sha)
        if not changed_files:
            print(f"[SKIPPED] No reviewable Python files in commit {commit_sha[:7]}.", flush=True)
            return

        added_lines_map = parse_diff_added_lines(raw_diff)
        parsed_files = [
            {
                "file_path": path,
                "filename": path,
                "patch": raw_diff,
                "added_lines": sorted(added_lines_map.get(path, set())),
            }
            for path in changed_files
        ]

        print(f"[2/4] Running AST blast-radius analysis on {len(changed_files)} file(s)...", flush=True)
        blast_radius_report = await analyze_blast_radius(
            repo_full_name=repo_full_name,
            head_sha=commit_sha,
            parsed_files=parsed_files,
        )

        print("[3/4] Calling Gemini API for code review...", flush=True)
        review_result = await _invoke_reviewer(
            raw_diff=raw_diff,
            blast_radius_report=blast_radius_report,
            parsed_files=parsed_files,
            added_lines_map=added_lines_map,
            repo_full_name=repo_full_name,
            pr_number=0,
        )

        comments_count = len(getattr(review_result, "comments", []))
        print(f"[4/4] Posting {comments_count} finding(s) to commit {commit_sha[:7]}...", flush=True)
        await post_commit_comment(owner, repo, commit_sha, review_result)
        print(f"[COMMIT REVIEW POSTED] Posted review to commit {commit_sha[:7]}!", flush=True)
    except Exception as exc:
        print(f"[TASK ERROR] Failed processing commit {commit_sha[:7]}: {exc}", flush=True)
        traceback.print_exc()


@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhook/github", status_code=202)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, str]:
    raw_body = await request.body()

    if not verify_github_signature(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    print(f"[WEBHOOK HIT] Event: {x_github_event}", flush=True)

    if x_github_event == "ping":
        return {"message": "pong"}

    if x_github_event == "push":
        payload = await request.json()
        commit_sha = payload.get("after")
        if not commit_sha or commit_sha == "0" * 40:
            return {"message": "Ignored branch deletion push"}
        repo_info = payload["repository"]
        owner = repo_info["owner"]["login"]
        repo = repo_info["name"]
        background_tasks.add_task(process_commit_review, owner, repo, commit_sha)
        return {"message": f"Queued commit review for {owner}/{repo}@{commit_sha[:7]}"}

    if x_github_event != "pull_request":
        return {"message": f"Ignored event: {x_github_event}"}

    payload = await request.json()
    action = payload.get("action")
    print(f"[PR ACTION] Received action='{action}'", flush=True)

    if action not in {"opened", "synchronize", "reopened"}:
        return {"message": f"Ignored PR action: {action}"}

    pr = payload["pull_request"]
    repo_info = payload["repository"]
    owner = repo_info["owner"]["login"]
    repo = repo_info["name"]
    pr_number = pr["number"]
    head_sha = pr["head"]["sha"]

    background_tasks.add_task(process_pr_review, owner, repo, pr_number, head_sha)
    return {"message": f"Queued review for {owner}/{repo} PR #{pr_number}"}