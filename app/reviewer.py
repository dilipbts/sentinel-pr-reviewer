import asyncio
import json
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field
from app.config import settings

client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(
        timeout=12_000,
        retry_options=types.HttpRetryOptions(attempts=1),
    ),
)

PREFERRED_MODELS = [
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.8-flash",
]


class InlineIssue(BaseModel):
    path: str = Field(description="Exact file path from the PR diff")
    line: int = Field(description="Exact line number from the numbered diff where the issue occurs")
    severity: str = Field(description="critical, warning, or suggestion")
    body: str = Field(description="Concise, actionable Markdown review comment with a concrete fix")


class PRReviewOutput(BaseModel):
    summary: str = Field(description="Brief high-level summary of the PR review and blast radius")
    comments: list[InlineIssue] = Field(default_factory=list)


async def _get_candidate_models() -> list[str]:
    candidates = list(PREFERRED_MODELS)
    try:
        async for m in await client.aio.models.list():
            name = m.name.removeprefix("models/")
            if (
                name.startswith("gemini-")
                and "embedding" not in name
                and "image" not in name
                and "tts" not in name
                and name not in candidates
            ):
                candidates.append(name)
    except Exception:
        pass
    return candidates


async def generate_pr_review(parsed_files: list[dict], blast_radius: dict) -> PRReviewOutput:
    prompt = f"""You are SentinelPR, a senior automated code reviewer.
Analyze the numbered PR diff and AST blast-radius context below.

Rules:
1. Only flag real bugs, edge cases (e.g., division by zero, unhandled nulls/exceptions), security vulnerabilities, or breaking changes affecting callers. Skip formatting nitpicks.
2. Every comment's `line` MUST match an exact added/modified line number shown on the left of `|` in the diff.
3. Keep each comment concise and include a concrete fix.

AST Blast Radius:
{json.dumps(blast_radius, indent=2)}

Changed Files (Numbered Diffs):
{json.dumps(parsed_files, indent=2)}
"""

    candidate_models = await _get_candidate_models()
    last_error = None

    for model_name in candidate_models:
        try:
            print(f"[LLM] Requesting review from {model_name}...", flush=True)
            response = await asyncio.wait_for(
                client.aio.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=PRReviewOutput,
                        temperature=0.2,
                    ),
                ),
                timeout=12.0,
            )
            print(f"[LLM] Response received from {model_name}.", flush=True)
            return PRReviewOutput.model_validate_json(response.text)
        except (errors.ServerError, errors.ClientError, asyncio.TimeoutError) as e:
            print(f"[LLM WARNING] {model_name} failed ({type(e).__name__}), trying next...", flush=True)
            last_error = e

    raise RuntimeError(f"All review models failed. Last error: {last_error}")