#!/usr/bin/env python3
import argparse
import http.client
import json
import os
import subprocess
import urllib.request
from pathlib import Path

PROMPT_FILE = Path(__file__).with_name("review_risk_prompt.md")
TIERS = ["Low", "Medium", "High"]
DEFAULT_MODEL = "openai/gpt-6-luna"
# The one host that serves the model. With fallbacks off, OpenRouter fails the request rather than
# send the code to any other host.
PROVIDER = "azure"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MAX_DIFF_CHARS = 120_000
REQUEST_TIMEOUT_SECONDS = 300
NOT_AVAILABLE = "not available"


class ModelUnavailable(Exception):
    pass


def build_request(model: str, prompt: str, floor: dict, diff: str, title: str, body: str) -> dict:
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"
    user = (
        f"Floor tier from the path script: {json.dumps(floor)}\n\n"
        f"PR title (author text): {title}\n\nPR description (author text):\n{body or '(none)'}\n\n"
        f"Diff:\n{diff}"
    )
    return {
        "model": model,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "usage": {"include": True},
        # Only the pinned host, and only while it keeps no prompts and does not train on them;
        # OpenRouter refuses the request otherwise.
        "provider": {"only": [PROVIDER], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"},
    }


def final_tier(floor_tier: str, answer: dict, diff: str) -> tuple[str, list[str]]:
    """Never below the floor. A raise counts only when at least one quoted line is a changed line of the diff."""
    changed_lines = {line[1:].strip() for line in diff.splitlines() if line[:1] in "+-" and line[1:].strip()}
    evidence = [e for e in answer.get("evidence", []) if isinstance(e, str) and e.strip() in changed_lines]
    tier = answer.get("tier")
    asked = tier if tier in TIERS else floor_tier
    if TIERS.index(asked) > TIERS.index(floor_tier) and evidence:
        return asked, evidence
    return floor_tier, evidence


def ask_model(request: dict, api_key: str) -> tuple[dict, float]:
    """One request, never retried. Raises ModelUnavailable for any failure or unusable answer."""
    http_request = urllib.request.Request(
        OPENROUTER_URL,
        data=json.dumps(request).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(http_request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            result = json.load(response)
        content = result["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ModelUnavailable("the model refused or gave no answer")
        answer = json.loads(content)
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as error:
        # OSError covers URLError, HTTPError and timeouts; ValueError covers bad JSON.
        raise ModelUnavailable(f"{type(error).__name__}: {error}") from error
    if not isinstance(answer, dict):
        raise ModelUnavailable("the answer is not a JSON object")
    return answer, result.get("usage", {}).get("cost", 0.0)


def rate(floor: dict, diff: str, title: str, body: str, api_key: str, model: str) -> dict:
    if not api_key:
        return {**floor, "model_step": NOT_AVAILABLE, "model_error": "no API key"}
    request = build_request(model, PROMPT_FILE.read_text(encoding="utf-8"), floor, diff, title, body)
    try:
        answer, cost = ask_model(request, api_key)
    except ModelUnavailable as error:
        return {**floor, "model_step": NOT_AVAILABLE, "model_error": str(error)}
    tier, evidence = final_tier(floor["tier"], answer, diff)
    raised = tier != floor["tier"]
    return {
        **floor,
        "tier": tier,
        "floor_tier": floor["tier"],
        "rule": f"raised by model: {answer.get('reason', '')}" if raised else floor["rule"],
        "evidence": evidence,
        "model_step": model,
        "cost_usd": cost,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Let a model raise the floor risk tier of a PR, never lower it.")
    parser.add_argument("--floor", type=Path, required=True, help="JSON output of review_risk.py")
    parser.add_argument("--git", nargs=2, metavar=("BASE", "HEAD"), required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()

    floor = json.loads(args.floor.read_text(encoding="utf-8"))
    base, head = args.git
    diff = subprocess.run(
        ["git", "diff", "--no-renames", f"{base}...{head}"], check=True, capture_output=True, text=True
    ).stdout
    rating = rate(
        floor,
        diff,
        os.environ.get("PR_TITLE", ""),
        os.environ.get("PR_BODY", ""),
        os.environ.get("OPENROUTER_API_KEY", ""),
        args.model,
    )
    print(json.dumps(rating, indent=2))


if __name__ == "__main__":
    main()
