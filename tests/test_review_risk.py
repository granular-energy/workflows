import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "review_risk.py"
_APP = "src/app"
_ORDERS = f"{_APP}/domain/orders/place.py"
_ENDPOINT = f"{_APP}/api/meters.py"


def _load_script() -> ModuleType:
    # scripts/ is not an importable package, so the module has to be loaded by path.
    spec = importlib.util.spec_from_file_location("review_risk", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


review_risk = _load_script()
RULES = review_risk.Rules(Path(__file__).with_name("review_risk_rules.toml"))


def _rate(*files: tuple[str, int, int]) -> dict:
    return review_risk.rate([{"path": p, "additions": a, "deletions": d} for p, a, d in files], RULES)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("tests/**", "tests/a/b.py", True),
        ("**/*.md", "README.md", True),
        ("**/*.md", "docs/a/b.md", True),
        ("scripts/*.py", "scripts/a/b.py", False),
        ("{a,b}/x.py", "b/x.py", True),
        ("{a,b}/x.py", "c/x.py", False),
        ("a.py", "a_py", False),
    ],
)
def test_glob_regex_spans_folders_only_with_double_star(pattern, path, expected):
    assert bool(review_risk.glob_regex(pattern).match(path)) is expected


@pytest.mark.parametrize(
    ("files", "tier", "rule", "areas"),
    [
        ([("README.md", 200, 0), ("tests/test_x.py", 300, 0)], "Low", "no production code", []),
        ([("openapi/api.json", 5000, 0)], "Low", "no production code", []),
        ([(_ENDPOINT, 1, 0)], "Medium", "other production code", []),
        ([("Dockerfile", 1, 0)], "Medium", "other production code", []),
        ([(f"{_APP}/docs/faq.md", 40, 2)], "Medium", "other production code", []),
        ([(_ENDPOINT, 1001, 0)], "High", "large change", []),
        ([(f"{_APP}/api/a{n}.py", 1, 0) for n in range(51)], "High", "large change", []),
        ([(f"{_APP}/auth/token.py", 1, 0)], "High", "always-high path", ["auth"]),
        ([(f"{_APP}/domain/billing_run.py", 1, 0)], "High", "always-high path", ["billing"]),
        ([(".github/workflows/test.yml", 1, 0)], "High", "always-high path", ["ci_workflow"]),
        ([("scripts/review_risk_rules.toml", 1, 1)], "High", "always-high path", ["risk_rules"]),
        ([(f"{_APP}/auth/messages.py", 10, 0)], "Medium", "sensitive path", ["other_auth"]),
        ([("rules/api.rego", 10, 0)], "Medium", "sensitive path", ["policies"]),
        ([("rules/api.rego", 10, 1)], "High", "always-high path", ["policy_edit"]),
        ([("rules/api.test.rego", 10, 10)], "Low", "no production code", []),
        ([(_ORDERS, 10, 0)], "Medium", "sensitive path", ["orders"]),
        ([(_ORDERS, 101, 0)], "High", "sensitive path, large", ["orders"]),
        (
            [(_ORDERS, 5, 0), (_ENDPOINT, 5, 0), (f"{_APP}/data/meters.py", 5, 0)],
            "High",
            "sensitive path, many layers",
            ["orders"],
        ),
        ([("package.json", 1, 1)], "Medium", "runtime dependency", ["dependencies"]),
        ([("package.lock", 40, 40)], "Medium", "runtime dependency", ["dependencies"]),
    ],
)
def test_rate_applies_the_first_matching_rule(files, tier, rule, areas):
    rating = _rate(*files)

    assert (rating["tier"], rating["rule"], rating["areas"]) == (tier, rule, areas)


def test_generated_files_are_not_counted():
    assert _rate(("openapi/api.json", 5000, 0), ("README.md", 5, 0))["files"] == 1


@pytest.mark.parametrize(
    ("files", "example"),
    [
        ([("README.md", 5, 0), (_ORDERS, 10, 0)], _ORDERS),
        (
            [(f"{_APP}/api/a.py", 400, 0), (f"{_APP}/api/b.py", 700, 0), ("tests/test_b.py", 2000, 0)],
            f"{_APP}/api/b.py",
        ),
        ([("README.md", 5, 0)], None),
    ],
)
def test_example_is_the_file_that_set_the_tier_or_the_largest_for_a_size_rule(files, example):
    assert _rate(*files)["example"] == example


def test_parse_numstat_counts_a_binary_file_as_one_line():
    files = review_risk.parse_numstat("3\t1\ta.py\n-\t-\tlogo.png\n")

    assert files == [
        {"path": "a.py", "additions": 3, "deletions": 1},
        {"path": "logo.png", "additions": 1, "deletions": 0},
    ]
