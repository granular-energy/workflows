import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "ai_review.py"


def _load_script() -> ModuleType:
    # scripts/ is not an importable package, so the module has to be loaded by path.
    spec = importlib.util.spec_from_file_location("ai_review", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ai_review = _load_script()

_FINDING = {"path": "a.py", "line": 3, "severity": "issue", "category": "bug", "body": "🤖 issue: Is x None here?"}
_MODELS = "lead openai/gpt-6.1-sol"
_CONFIG = {
    "agent": {
        "light": {"model": "openrouter/openai/gpt-6-luna"},
        "bug": {"model": "openrouter/moonshotai/kimi-k3.1-pro"},
        "deep": {"model": "openrouter/deepseek/deepseek-v5"},
    }
}


def _stream(*texts: str) -> str:
    events = [{"type": "step_start"}] + [{"type": "text", "part": {"text": t}} for t in texts]
    return "\n".join(json.dumps(e) for e in events) + "\nnot json\n"


def _answer(findings: list, notes: list | None = None) -> str:
    return "Done.\n\n```json\n" + json.dumps({"pr": 1, "findings": findings, "notes": notes or []}) + "\n```"


def test_extract_reads_the_json_block_of_the_last_text():
    stream = _stream(_answer([]), _answer([_FINDING], ["one note"]))

    assert ai_review.extract(stream) == {"status": "ok", "findings": [_FINDING], "notes": ["one note"]}


@pytest.mark.parametrize(
    ("stream", "reason"),
    [
        ("", "the review gave no JSON block"),
        (_stream("No block here."), "the review gave no JSON block"),
        (_stream("```json\n{not json}\n```"), "the JSON block does not parse"),
        (_stream('```json\n{"findings": "none"}\n```'), "the JSON block has no findings list"),
        (_stream(_answer([dict(_FINDING, severity="blocker")])), "a finding has no path, line, severity or body"),
        (_stream(_answer([dict(_FINDING, line="3")])), "a finding has no path, line, severity or body"),
    ],
    ids=["empty stream", "no block", "bad json", "no list", "unknown severity", "line not a number"],
)
def test_extract_is_not_available_without_valid_findings(stream, reason):
    assert ai_review.extract(stream) == {"status": "not available", "reason": reason, "findings": [], "notes": []}


def test_commentable_lines_are_the_added_and_context_lines_of_each_hunk():
    patch = "@@ -1,3 +1,3 @@\n a\n-b\n+c\n d\n@@ -10,2 +20,2 @@\n x\n+y\n\\ No newline at end of file"
    files = [{"filename": "a.py", "patch": patch}, {"filename": "logo.png"}]

    assert ai_review.commentable_lines(files) == {"a.py": {1, 2, 3, 20, 21}, "logo.png": set()}


def test_build_review_comments_on_lines_in_the_diff_and_lists_the_others_in_the_body():
    outside = dict(_FINDING, line=40, body="🤖 nit: Rename?")
    result = {"status": "ok", "findings": [_FINDING, outside], "notes": []}

    review = ai_review.build_review(result, {"a.py": {3}}, "Medium", _MODELS)

    assert review["event"] == "COMMENT"
    assert review["comments"] == [{"path": "a.py", "line": 3, "side": "RIGHT", "body": _FINDING["body"]}]
    assert review["body"].startswith(
        "🤖 AI review (Medium risk tier): 2 findings. A person still reviews this PR.\nModels: lead openai/gpt-6.1-sol.\n"
    )
    assert "`a.py` line 40:\n\n🤖 nit: Rename?" in review["body"]


def test_build_review_lists_the_notes_in_the_body():
    result = {
        "status": "ok",
        "findings": [],
        "notes": ["Review incomplete: both agents failed.", "No findings were validated."],
    }

    review = ai_review.build_review(result, {}, "Medium", _MODELS)

    assert review["body"] == (
        "🤖 AI review (Medium risk tier): 0 findings. A person still reviews this PR.\n"
        "Models: lead openai/gpt-6.1-sol.\n"
        "\n"
        "Notes from the review:\n"
        "\n"
        "- Review incomplete: both agents failed.\n"
        "- No findings were validated."
    )


def test_build_review_without_notes_has_no_notes_heading():
    result = {"status": "ok", "findings": [], "notes": []}

    review = ai_review.build_review(result, {}, "Medium", _MODELS)

    assert review["body"] == (
        "🤖 AI review (Medium risk tier): 0 findings. A person still reviews this PR.\nModels: lead openai/gpt-6.1-sol."
    )


def test_build_review_says_not_available_and_posts_no_comments():
    result = {"status": "not available", "reason": "the review gave no JSON block", "findings": [], "notes": []}

    review = ai_review.build_review(result, {}, "High", _MODELS)

    assert review == {
        "event": "COMMENT",
        "body": "🤖 AI review (High risk tier): not available (the review gave no JSON block).\n"
        "Models: lead openai/gpt-6.1-sol.",
        "comments": [],
    }


@pytest.mark.parametrize("tier", ["Medium", "High"])
def test_review_models_name_the_bug_and_validation_agents_above_the_low_tier(tier):
    models = ai_review.review_models(_CONFIG, tier, "openrouter/openai/gpt-6.1-sol")

    assert models == "lead openai/gpt-6.1-sol, bugs moonshotai/kimi-k3.1-pro, validation deepseek/deepseek-v5"


def test_review_models_name_only_the_lead_model_for_the_low_tier():
    assert ai_review.review_models(_CONFIG, "Low", "openrouter/openai/gpt-6.1-sol") == "lead openai/gpt-6.1-sol"


def test_review_models_read_the_agents_of_the_opencode_config():
    config = json.loads((_REPO_ROOT / ai_review.OPENCODE_CONFIG).read_text(encoding="utf-8"))

    assert ai_review.review_models(config, "High", "openrouter/openai/gpt-6.1-sol").startswith(
        "lead openai/gpt-6.1-sol, bugs "
    )
