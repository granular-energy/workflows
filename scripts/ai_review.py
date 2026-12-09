#!/usr/bin/env python3
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SEVERITIES = {"issue", "question", "nit"}
NOT_AVAILABLE = "not available"
_FENCED_JSON = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL)
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
OPENCODE_CONFIG = Path("ai-review/opencode.json")
LOW_TIER = "Low"
# The subagents that agents-standard.md names for each review role. agents-low.md runs every role on the lead model.
_STANDARD_ROLE_AGENTS = (("bugs", "bug"), ("validation", "deep"))


def _not_available(reason: str) -> dict:
    return {"status": NOT_AVAILABLE, "reason": reason, "findings": [], "notes": []}


def extract(stream: str) -> dict:
    """The findings from the last fenced json block of the final text in an `opencode run --format json` stream."""
    texts = []
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "text":
            texts.append(event.get("part", {}).get("text", ""))
    blocks = _FENCED_JSON.findall(texts[-1]) if texts else []
    if not blocks:
        return _not_available("the review gave no JSON block")
    try:
        answer = json.loads(blocks[-1])
    except json.JSONDecodeError:
        return _not_available("the JSON block does not parse")
    findings = answer.get("findings")
    if not isinstance(findings, list):
        return _not_available("the JSON block has no findings list")
    for finding in findings:
        valid = (
            isinstance(finding, dict)
            and isinstance(finding.get("path"), str)
            and isinstance(finding.get("line"), int)
            and finding.get("severity") in SEVERITIES
            and isinstance(finding.get("body"), str)
        )
        if not valid:
            return _not_available("a finding has no path, line, severity or body")
    return {"status": "ok", "findings": findings, "notes": [str(n) for n in answer.get("notes", [])]}


def commentable_lines(files: list[dict]) -> dict[str, set[int]]:
    """The new-side lines of each file that the PR diff shows: GitHub accepts a line comment only on these."""
    lines: dict[str, set[int]] = {}
    for f in files:
        shown, line = set(), 0
        for row in (f.get("patch") or "").splitlines():
            if hunk := _HUNK_HEADER.match(row):
                line = int(hunk.group(1))
            elif not row.startswith("-") and not row.startswith("\\"):
                shown.add(line)
                line += 1
        lines[f["filename"]] = shown
    return lines


def review_models(config: dict, tier: str, lead_model: str) -> str:
    """The model of each review role that runs for the tier, without the OpenRouter prefix."""
    roles = [("lead", lead_model)]
    if tier != LOW_TIER:
        roles += [(role, config["agent"][agent]["model"]) for role, agent in _STANDARD_ROLE_AGENTS]
    return ", ".join(f"{role} {model.removeprefix('openrouter/')}" for role, model in roles)


def build_review(result: dict, commentable: dict[str, set[int]], tier: str, models: str) -> dict:
    """One COMMENT review: a line comment for each finding in the diff, the others in the body. Never an approval."""
    header = f"🤖 AI review ({tier} risk tier)"
    models_line = f"Models: {models}."
    if result["status"] != "ok":
        body = f"{header}: {NOT_AVAILABLE} ({result['reason']}).\n{models_line}"
        return {"event": "COMMENT", "body": body, "comments": []}
    comments, outside = [], []
    for finding in result["findings"]:
        if finding["line"] in commentable.get(finding["path"], set()):
            comments.append(
                {"path": finding["path"], "line": finding["line"], "side": "RIGHT", "body": finding["body"]}
            )
        else:
            outside.append(f"`{finding['path']}` line {finding['line']}:\n\n{finding['body']}")
    count = len(result["findings"])
    body = [f"{header}: {count} finding{'' if count == 1 else 's'}. A person still reviews this PR.", models_line]
    if outside:
        body += ["", "Findings on lines outside the diff:", "", "\n\n---\n\n".join(outside)]
    if result["notes"]:
        body += ["", "Notes from the review:", "", *(f"- {note}" for note in result["notes"])]
    return {"event": "COMMENT", "body": "\n".join(body), "comments": comments}


def _gh(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, input=stdin).stdout


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract and post the findings of the AI review.")
    commands = parser.add_subparsers(dest="command", required=True)
    extract_command = commands.add_parser("extract")
    extract_command.add_argument("stream", type=Path)
    post_command = commands.add_parser("post")
    post_command.add_argument("result", type=Path)
    post_command.add_argument("--repo", required=True)
    post_command.add_argument("--pr", required=True)
    post_command.add_argument("--sha", required=True)
    post_command.add_argument("--tier", required=True)
    args = parser.parse_args()

    if args.command == "extract":
        stream = args.stream.read_text(encoding="utf-8") if args.stream.exists() else ""
        json.dump(extract(stream), sys.stdout, indent=2)
        return
    result = json.loads(args.result.read_text(encoding="utf-8")) if args.result.exists() else None
    result = result or _not_available("the review job gave no result")
    files = json.loads(_gh("api", "--paginate", "--slurp", f"repos/{args.repo}/pulls/{args.pr}/files"))
    commentable = commentable_lines([f for page in files for f in page])
    config = json.loads(OPENCODE_CONFIG.read_text(encoding="utf-8"))
    models = review_models(config, args.tier, os.environ["REVIEW_MODEL"])
    review = build_review(result, commentable, args.tier, models)
    review["commit_id"] = args.sha
    _gh(
        "api",
        f"repos/{args.repo}/pulls/{args.pr}/reviews",
        "--method",
        "POST",
        "--input",
        "-",
        stdin=json.dumps(review),
    )


if __name__ == "__main__":
    main()
