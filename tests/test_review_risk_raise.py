import importlib.util
import io
import json
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "review_risk_raise.py"

_DIFF = """\
diff --git a/x.py b/x.py
--- a/x.py
+++ b/x.py
@@ -1,2 +1,2 @@
 unchanged_line = 1
-old_value = 1
+DELETE FROM meter_reading
"""


def _load_script() -> ModuleType:
    # scripts/ is not an importable package, so the module has to be loaded by path.
    spec = importlib.util.spec_from_file_location("review_risk_raise", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


raise_step = _load_script()


@pytest.fixture(autouse=True)
def _prompt_file(tmp_path, monkeypatch):
    # The caller repo supplies the prompt in CI; this repo has none next to the script.
    prompt = tmp_path / "review_risk_prompt.md"
    prompt.write_text("prompt", encoding="utf-8")
    monkeypatch.setattr(raise_step, "PROMPT_FILE", prompt)


def test_raise_with_a_changed_line_as_evidence_is_kept():
    answer = {"tier": "High", "evidence": ["DELETE FROM meter_reading"]}

    assert raise_step.final_tier("Medium", answer, _DIFF) == ("High", ["DELETE FROM meter_reading"])


def test_raise_without_evidence_from_the_diff_keeps_the_floor():
    answer = {"tier": "High", "evidence": ["DROP TABLE customer"]}

    assert raise_step.final_tier("Medium", answer, _DIFF) == ("Medium", [])


def test_an_unchanged_context_line_is_not_evidence():
    answer = {"tier": "High", "evidence": ["unchanged_line = 1"]}

    assert raise_step.final_tier("Low", answer, _DIFF) == ("Low", [])


def test_the_model_cannot_lower_the_floor():
    answer = {"tier": "Low", "evidence": ["DELETE FROM meter_reading"]}

    assert raise_step.final_tier("High", answer, _DIFF) == ("High", ["DELETE FROM meter_reading"])


def test_an_unknown_tier_keeps_the_floor():
    answer = {"tier": "Critical", "evidence": ["DELETE FROM meter_reading"]}

    assert raise_step.final_tier("Medium", answer, _DIFF)[0] == "Medium"


def test_request_pins_azure_with_no_fallback_zero_retention_and_no_training():
    request = raise_step.build_request("m", "prompt", {"tier": "Low"}, _DIFF, "title", "")

    assert request["provider"] == {
        "only": ["azure"],
        "allow_fallbacks": False,
        "zdr": True,
        "data_collection": "deny",
    }


def test_a_long_diff_is_truncated():
    request = raise_step.build_request("m", "prompt", {"tier": "Low"}, "+x\n" * 100_000, "title", "")

    assert request["messages"][1]["content"].endswith("[diff truncated]")


_FLOOR = {"tier": "Medium", "rule": "sensitive path"}


def _fake_urlopen(monkeypatch: pytest.MonkeyPatch, outcome: object) -> list[dict]:
    """Records the body of each request; `outcome` is an exception to raise or the response JSON to return."""
    sent: list[dict] = []

    def urlopen(request, timeout):
        sent.append(json.loads(request.data))
        if isinstance(outcome, BaseException):
            raise outcome
        return io.BytesIO(json.dumps(outcome).encode())

    monkeypatch.setattr(raise_step.urllib.request, "urlopen", urlopen)
    return sent


def _response(content: object) -> dict:
    return {"choices": [{"message": {"content": content}}], "usage": {"cost": 0.002}}


def test_the_request_body_sent_to_openrouter_pins_the_provider(monkeypatch):
    sent = _fake_urlopen(monkeypatch, _response(json.dumps({"tier": "Medium", "evidence": []})))

    raise_step.rate(_FLOOR, _DIFF, "title", "", "key", "m")

    assert sent[0]["provider"]["only"] == ["azure"]
    assert sent[0]["provider"]["allow_fallbacks"] is False


@pytest.mark.parametrize(
    "outcome",
    [
        urllib.error.HTTPError("url", 503, "Service Unavailable", Message(), None),
        urllib.error.URLError("no route"),
        TimeoutError("timed out"),
        {"error": {"message": "No allowed providers are available"}},
        _response(None),
        _response("not json"),
        _response(json.dumps(["High"])),
    ],
    ids=["http-error", "network-error", "timeout", "no-choices", "refusal", "bad-json", "not-an-object"],
)
def test_a_failed_request_keeps_the_floor_and_is_sent_once(monkeypatch, outcome):
    sent = _fake_urlopen(monkeypatch, outcome)

    rating = raise_step.rate(_FLOOR, _DIFF, "title", "", "key", "m")

    assert rating["tier"] == "Medium"
    assert rating["rule"] == "sensitive path"
    assert rating["model_step"] == "not available"
    assert len(sent) == 1


def test_without_an_api_key_no_request_is_sent_and_the_floor_stands(monkeypatch):
    sent = _fake_urlopen(monkeypatch, _response(json.dumps({"tier": "High", "evidence": []})))

    rating = raise_step.rate(_FLOOR, _DIFF, "title", "", "", "m")

    assert (rating["tier"], rating["model_step"], sent) == ("Medium", "not available", [])


def test_a_model_answer_below_the_floor_is_ignored(monkeypatch):
    answer = {"tier": "Low", "reason": "tiny", "evidence": ["DELETE FROM meter_reading"]}
    _fake_urlopen(monkeypatch, _response(json.dumps(answer)))

    rating = raise_step.rate(_FLOOR, _DIFF, "title", "", "key", "m")

    assert (rating["tier"], rating["rule"], rating["model_step"]) == ("Medium", "sensitive path", "m")


def test_a_model_raise_with_evidence_sets_the_tier(monkeypatch):
    answer = {"tier": "High", "reason": "destructive SQL", "evidence": ["DELETE FROM meter_reading"]}
    _fake_urlopen(monkeypatch, _response(json.dumps(answer)))

    rating = raise_step.rate(_FLOOR, _DIFF, "title", "", "key", "m")

    assert (rating["tier"], rating["floor_tier"], rating["rule"]) == (
        "High",
        "Medium",
        "raised by model: destructive SQL",
    )
