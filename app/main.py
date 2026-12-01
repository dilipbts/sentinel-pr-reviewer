import asyncio
import hashlib
import hmac
import traceback
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from app.ast_analyzer import analyze_blast_radius
from app.config import settings
from app.github_client import fetch_pr_diff, parse_diff, post_pr_review
from app.reviewer import generate_pr_review

app = FastAPI(title="SentinelPR Webhook Gateway")


def verify_github_signature(payload_body: bytes, signature_header: str | None) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected_signature = (
        "sha256="
        + hmac.new(
            key=settings.github_webhook_secret.encode("utf-8"),
            msg=payload_body,
            digestmod=hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(expected_signature, signature_header)


async def process_pull_request(repo_full_name: str, pr_number: int, head_sha: str):
    print(f"[TASK STARTED] Processing {repo_full_name} PR #{pr_number}...", flush=True)
    try:
        print("[1/4] Fetching PR diff from GitHub...", flush=True)
        raw_diff = await fetch_pr_diff(repo_full_name, pr_number)
        parsed_files = parse_diff(raw_diff)
        if not parsed_files:
            print("[SKIPPED] No reviewable files in diff.", flush=True)
            return

        print(f"[2/4] Running AST blast-radius analysis on {len(parsed_files)} file(s)...", flush=True)
        blast_radius = await analyze_blast_radius(repo_full_name, head_sha, parsed_files)

        print("[3/4] Calling Gemini API for code review...", flush=True)
        review = await asyncio.wait_for(
            generate_pr_review(parsed_files, blast_radius),
            timeout=30.0,
        )

        inline_comments = [
            {
                "path": c.path,
                "line": c.line,
                "body": f"**[{c.severity.upper()}]** {c.body}",
            }
            for c in review.comments
        ]

        print(f"[4/4] Posting {len(inline_comments)} inline comment(s) to GitHub...", flush=True)
        await post_pr_review(
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            summary_body=f"### SentinelPR Automated Review\n\n{review.summary}",
            inline_comments=inline_comments,
        )
        print(f"[REVIEW POSTED] Posted {len(inline_comments)} inline comment(s) to PR #{pr_number}!", flush=True)
    except asyncio.TimeoutError:
        print("[ERROR] Gemini API timed out after 30 seconds.", flush=True)
    except Exception as e:
        print(f"[ERROR] Failed processing PR #{pr_number}: {e}", flush=True)
        traceback.print_exc()


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.post("/webhook/github", status_code=202)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
):
    raw_body = await request.body()
    print(f"[WEBHOOK HIT] Event: {x_github_event}", flush=True)

    if not verify_github_signature(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    if x_github_event != "pull_request":
        return {"message": f"Ignored event: {x_github_event}"}

    payload = await request.json()
    action = payload.get("action")
    print(f"[PR ACTION] Received action='{action}'", flush=True)

    if action not in {"opened", "synchronize", "reopened"}:
        return {"message": f"Ignored PR action: {action}"}

    repo_full_name = payload["repository"]["full_name"]
    pr_number = payload["pull_request"]["number"]
    head_sha = payload["pull_request"]["head"]["sha"]

    background_tasks.add_task(process_pull_request, repo_full_name, pr_number, head_sha)

    return {
        "status": "accepted",
        "repo": repo_full_name,
        "pr_number": pr_number,
    }
