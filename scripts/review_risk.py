#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
import tomllib
from pathlib import Path

RULES_FILE = Path(__file__).with_name("review_risk_rules.toml")


def glob_regex(pattern: str) -> re.Pattern[str]:
    """`**` spans folders, `*` stays in one folder, `{a,b}` is a choice."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "{":
            end = pattern.index("}", i)
            choices = [glob_regex(p).pattern[1:-1] for p in pattern[i + 1 : end].split(",")]
            out, i = out + "(?:" + "|".join(choices) + ")", end + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile("^" + out + "$")


type Patterns = list[re.Pattern[str]]
type Groups = dict[str, Patterns]


class Rules:
    def __init__(self, path: Path = RULES_FILE):
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        app = raw["APP"]

        def compile_list(patterns: list[str]) -> Patterns:
            return [glob_regex(p.replace("{app}", app)) for p in patterns]

        def compile_groups(name: str) -> Groups:
            return {k: compile_list(v) for k, v in raw.get(name, {}).items()}

        self.size: dict[str, int] = raw["size"]
        self.generated = compile_list(raw["generated"])
        self.not_production = compile_list(raw["not_production"])
        self.always_high_any = compile_groups("always_high_any")
        self.always_high = compile_groups("always_high")
        self.always_high_except = compile_groups("always_high_except")
        self.high_if_deletions = compile_groups("high_if_deletions")
        self.sensitive = compile_groups("sensitive")
        self.medium_any = compile_groups("medium_any")
        self.layers = compile_groups("layers")


def _matches(path: str, patterns: Patterns) -> bool:
    return any(p.match(path) for p in patterns)


def _group_hits(path: str, groups: Groups, exceptions: Groups) -> list[str]:
    return [
        name
        for name, patterns in groups.items()
        if _matches(path, patterns) and not _matches(path, exceptions.get(name, []))
    ]


def rate(files: list[dict], rules: Rules) -> dict:
    """The floor tier from paths and sizes only, so text the PR author writes cannot lower it.

    files: [{"path", "additions", "deletions"}].
    """
    counted = [f for f in files if not _matches(f["path"], rules.generated)]
    production = [f for f in counted if not _matches(f["path"], rules.not_production)]
    production_lines = sum(f["additions"] + f["deletions"] for f in production)

    high_areas, sensitive_areas, medium_areas, layers = set(), set(), set(), set()
    first_file_of_area: dict[str, str] = {}

    def hit(areas: set[str], names: list[str], path: str) -> None:
        areas.update(names)
        for name in names:
            first_file_of_area.setdefault(name, path)

    for f in counted:
        hit(high_areas, _group_hits(f["path"], rules.always_high_any, {}), f["path"])
    for f in production:
        path = f["path"]
        hit(high_areas, _group_hits(path, rules.always_high, rules.always_high_except), path)
        if f["deletions"]:
            hit(high_areas, _group_hits(path, rules.high_if_deletions, {}), path)
        hit(sensitive_areas, _group_hits(path, rules.sensitive, {}), path)
        layers.update(_group_hits(path, rules.layers, {}))
    # Generated files count here: a poetry.lock change alone can change what the production image installs.
    for f in files:
        if not _matches(f["path"], rules.not_production):
            hit(medium_areas, _group_hits(f["path"], rules.medium_any, {}), f["path"])
    largest_production_file = max(production, key=lambda f: f["additions"] + f["deletions"], default=None)

    size = rules.size
    facts = {
        "production_lines": production_lines,
        "files": len(counted),
        "layers": sorted(layers),
    }

    def result(tier: str, rule: str, areas: set[str]) -> dict:
        """example: the first file of the first area, or for a size rule the largest production file."""
        if areas:
            example = first_file_of_area[min(areas)]
        elif tier != "Low" and largest_production_file is not None:
            example = largest_production_file["path"]
        else:
            example = None
        return {"tier": tier, "rule": rule, "areas": sorted(areas), "example": example, **facts}

    if high_areas:
        return result("High", "always-high path", high_areas)
    if production_lines > size["high_production_lines"] or len(counted) > size["high_files"]:
        return result("High", "large change", set())
    if sensitive_areas and production_lines > size["sensitive_high_lines"]:
        return result("High", "sensitive path, large", sensitive_areas)
    if sensitive_areas and len(layers) >= size["sensitive_high_layers"]:
        return result("High", "sensitive path, many layers", sensitive_areas)
    if sensitive_areas:
        return result("Medium", "sensitive path", sensitive_areas)
    if medium_areas:
        return result("Medium", "runtime dependency", medium_areas)
    if not production:
        return result("Low", "no production code", set())
    return result("Medium", "other production code", set())


def parse_numstat(numstat: str) -> list[dict]:
    files = []
    for line in numstat.splitlines():
        additions, deletions, path = line.split("\t", 2)
        # A binary file shows "-"; count it as one changed line.
        files.append(
            {
                "path": path,
                "additions": 1 if additions == "-" else int(additions),
                "deletions": 0 if deletions == "-" else int(deletions),
            }
        )
    return files


def files_from_git(base: str, head: str) -> list[dict]:
    numstat = subprocess.run(
        ["git", "diff", "--numstat", "--no-renames", f"{base}...{head}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return parse_numstat(numstat)


def main() -> None:
    parser = argparse.ArgumentParser(description="Rate the floor risk tier (Low, Medium, High) of a PR.")
    parser.add_argument("--git", nargs=2, metavar=("BASE", "HEAD"), required=True, help="the diff BASE...HEAD")
    parser.add_argument("--rules", type=Path, default=RULES_FILE)
    args = parser.parse_args()
    print(json.dumps(rate(files_from_git(*args.git), Rules(args.rules)), indent=2))


if __name__ == "__main__":
    main()
