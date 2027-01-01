"""Offline checks for tools/issue_form.py against the real issue forms and a fake `gh` CLI."""

from __future__ import annotations

import json
import os
import re
import runpy
import stat
import subprocess
import sys
from pathlib import Path
from typing import AbstractSet

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "issue_form.py"
FORMS = sorted(path.stem for path in (ROOT / ".github" / "ISSUE_TEMPLATE").glob("[0-9]*.yml"))
ISSUE_FORM = runpy.run_path(str(SCRIPT))
TASK_TYPES = {"01-bug": "Bug fix", "02-change": "Change"}
BRIEF_ANSWERS = {
    "acceptance": "- The guide lists the supported formats.\n- The guide omits unsupported formats.",
    "write_areas": "CONTRIBUTING.md\n.github/ISSUE_TEMPLATE/",
    "dependencies": "none",
    "blocked": "No",
    "risk": "Low",
}

FAKE_GH = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" >"$FAKE_GH_LOG"
if [ -n "${FAKE_GH_FAIL:-}" ]; then
  printf '%s\\n' "$FAKE_GH_FAIL" >&2
  exit 4
fi
if [ "$1 $2" = "issue view" ]; then
  printf '%s' "$FAKE_GH_VIEW"
else
  echo https://github.com/example/example/issues/1
fi
"""


def run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, cwd=ROOT, timeout=60
    )


def form(stem: str) -> dict:
    return yaml.safe_load((ROOT / ".github" / "ISSUE_TEMPLATE" / f"{stem}.yml").read_text())


def filled(stem: str, **answers: str | None) -> str:
    """A body in the browser's shape with every field answered with synthetic text."""
    parts = []
    for field in form(stem)["body"]:
        if field["type"] == "markdown":
            continue
        attributes = field["attributes"]
        if field["id"] in answers:
            value = answers[field["id"]]
            if value is None:
                continue
        elif field["type"] == "checkboxes":
            value = "\n".join(f"- [{'X' if i == 0 else ' '}] {o['label']}" for i, o in enumerate(attributes["options"]))
        elif field["type"] == "dropdown":
            value = attributes["options"][0]
        elif field["type"] == "input":
            value = "#10"
        else:
            value = "Synthetic text."
        parts.append(f"### {attributes['label']}\n\n{value}")
    return "\n\n".join(parts) + "\n"


def brief_body(stem: str, **overrides: str | None) -> str:
    return filled(stem, **(BRIEF_ANSWERS | {"work_type": TASK_TYPES[stem]} | overrides))


def fixture_is_eligible(
    stem: str,
    body: str,
    *,
    labels: set[str],
    resolved: AbstractSet[str] = frozenset(),
    brief_verified: bool = True,
) -> bool:
    """Exercise the documented intake contract with synthetic evidence and the real form checker."""
    schema = form(stem)
    if stem not in TASK_TYPES or ISSUE_FORM["check"](schema, body) or not set(schema["labels"]) <= labels:
        return False
    fields = dict(ISSUE_FORM["split_sections"](body)[1])
    if fields["Risk"] != "Low" or fields["Blocked"] != "No" or fields["Work type"] != TASK_TYPES[stem]:
        return False

    areas = fields["Write areas"].splitlines()
    if fields["Write areas"] == "_No response_" or len(areas) != len(set(areas)):
        return False
    for path in areas:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+)*/?", path):
            return False
        if {".", ".."} & set(path.split("/")):
            return False

    if fields["Dependencies"] != "none":
        dependencies = fields["Dependencies"].splitlines()
        if len(dependencies) != len(set(dependencies)) or "#12" in dependencies:
            return False
        if not all(re.fullmatch(r"#[1-9][0-9]*", issue) and issue in resolved for issue in dependencies):
            return False

    criteria = fields["Acceptance criteria"].splitlines()
    return brief_verified and all(line.startswith("- ") and line[2:].strip() for line in criteria)


@pytest.mark.parametrize("stem", TASK_TYPES)
def test_complete_agent_brief_is_eligible(stem: str, tmp_path: Path) -> None:
    body = brief_body(stem)
    path = tmp_path / "body.md"
    path.write_text(body)
    result = run("check", stem, str(path))
    assert result.returncode == 0, result.stderr
    assert fixture_is_eligible(stem, body, labels=set(form(stem)["labels"]))


@pytest.mark.parametrize("field_id", [*BRIEF_ANSWERS, "work_type"])
@pytest.mark.parametrize("missing", [None, "_No response_"])
def test_missing_brief_fields_are_ineligible(field_id: str, missing: str | None) -> None:
    body = brief_body("02-change", **{field_id: missing})
    assert not fixture_is_eligible("02-change", body, labels={"enhancement", "cloud-ok"})


@pytest.mark.parametrize(
    "overrides",
    [
        {"risk": "Elevated"}, {"risk": "High"}, {"risk": "Low / High"}, {"risk": "Unknown"},
        {"blocked": "Yes"}, {"blocked": "No or Yes"}, {"work_type": "Bug fix"}, {"work_type": "Bug fix, Change"},
        {"write_areas": "/"}, {"write_areas": "."}, {"write_areas": "/docs/"}, {"write_areas": "docs/../tools/"},
        {"write_areas": "docs//example.md"}, {"write_areas": "docs/*.md"},
        {"write_areas": "docs/\ndocs/"}, {"write_areas": "docs/, tests/"},
        {"write_areas": "CONTRIBUTING.md\n\n### Risk\n\nHigh"},
        {"dependencies": "example/example#23"}, {"dependencies": "#23, #24"}, {"dependencies": "#023"},
        {"dependencies": "#12"}, {"dependencies": "#23\n#23"}, {"dependencies": "none\n#23"},
        {"acceptance": "Synthetic text."},
    ],
)
def test_ambiguous_blocked_or_higher_risk_brief_is_ineligible(overrides: dict[str, str]) -> None:
    body = brief_body("02-change", **overrides)
    assert not fixture_is_eligible(
        "02-change", body, labels={"enhancement", "cloud-ok"}, resolved={"#12", "#23", "#24"},
    )


def test_dependencies_require_resolution_and_scope_requires_verification() -> None:
    body = brief_body("02-change", dependencies="#23\n#24")
    assert fixture_is_eligible("02-change", body, labels={"enhancement"}, resolved={"#23", "#24"})
    assert not fixture_is_eligible("02-change", body, labels={"enhancement"}, resolved={"#23"})
    assert not fixture_is_eligible("02-change", body, labels={"enhancement"}, resolved={"#23", "#24"}, brief_verified=False)
    assert not fixture_is_eligible("02-change", body, labels={"cloud-ok"}, resolved={"#23", "#24"})


@pytest.mark.parametrize("stem", TASK_TYPES)
def test_manual_brief_can_be_left_blank_and_legacy_body_stays_ineligible(stem: str) -> None:
    brief_ids = ("write_areas", "dependencies", "blocked", "work_type", "risk")
    manual = filled(stem, **dict.fromkeys(brief_ids, "_No response_"))
    assert ISSUE_FORM["check"](form(stem), manual) == []
    assert not fixture_is_eligible(stem, manual, labels=set(form(stem)["labels"]))
    legacy = filled(stem, **dict.fromkeys(brief_ids))
    assert not fixture_is_eligible(stem, legacy, labels=set(form(stem)["labels"]))


@pytest.mark.parametrize("stem", ["03-evaluation", "04-subtask"])
def test_other_forms_stay_manual(stem: str) -> None:
    body = filled(stem)
    assert ISSUE_FORM["check"](form(stem), body) == []
    assert not fixture_is_eligible(stem, body, labels={"enhancement", "cloud-ok"})


@pytest.fixture
def gh(tmp_path: Path) -> dict[str, str]:
    fake = tmp_path / "bin" / "gh"
    fake.parent.mkdir()
    fake.write_text(FAKE_GH)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return {
        **os.environ,
        "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_LOG": str(tmp_path / "gh.log"),
        "FAKE_GH_VIEW": "{}",
    }


@pytest.mark.parametrize("stem", FORMS)
def test_a_filled_body_passes_and_the_skeleton_does_not(stem: str, tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled(stem))
    assert run("check", stem, str(body)).returncode == 0

    body.write_text(run("skeleton", stem).stdout)
    result = run("check", stem, str(body))
    assert result.returncode == 1
    assert "remove the hint comments" in result.stderr
    required = [f for f in form(stem)["body"] if f.get("validations", {}).get("required")]
    assert all(f"{f['attributes']['label']}: required" in result.stderr for f in required)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda body: "Intro line.\n\n" + body, "text before the first section"),
        (lambda body: body.replace("### Proposal", "### Suggestion"), "sections must be exactly"),
        (lambda body: body + "\n### Notes\n\nExtra.\n", "sections must be exactly"),
        (lambda body: body.replace("### Acceptance criteria\n\nSynthetic text.", "### Acceptance criteria\n\n_No response_"), "Acceptance criteria: required"),
        (lambda body: body.replace("### Acceptance criteria\n\nSynthetic text.", "### Acceptance criteria\n\n"), "Acceptance criteria: required"),
        (lambda body: body.replace("### Out of scope\n\nSynthetic text.", "### Out of scope\n\n"), "Out of scope: write _No response_"),
        (lambda body: body.replace("- [ ] Tables (generated migration)\n", ""), "Affected contracts: list every option"),
    ],
)
def test_change_form_rejects_bodies_that_drift_from_the_form(change, message: str, tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(change(filled("02-change")))

    result = run("check", "02-change", str(body))

    assert result.returncode == 1
    assert message in result.stderr


def test_headings_inside_code_fences_are_not_sections(tmp_path: Path) -> None:
    fenced = "Synthetic text.\n\n```markdown\n### Proposal\n```\n\n~~~~\n### Out of scope\n~~~~"
    body = tmp_path / "body.md"
    body.write_text(filled("02-change").replace("### Problem\n\nSynthetic text.", "### Problem\n\n" + fenced, 1))

    result = run("check", "02-change", str(body))

    assert result.returncode == 0, result.stderr


def test_bug_form_rejects_an_unknown_area_and_a_multi_line_version(tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled("01-bug").replace("UI (apps/web)", "Somewhere").replace("### Version\n\n#10", "### Version\n\n#10\nsecond line"))

    result = run("check", "01-bug", str(body))

    assert result.returncode == 1
    assert "Area: one of" in result.stderr
    assert "Version: a single line" in result.stderr


def test_create_passes_title_body_and_the_form_labels_to_gh(gh: dict[str, str], tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled("01-bug"))

    result = run("create", "01-bug", "--title", "Inbox: example", "--body-file", str(body), env=gh)

    assert result.returncode == 0, result.stderr
    args = Path(gh["FAKE_GH_LOG"]).read_text().splitlines()
    assert args == ["issue", "create", "--title", "Inbox: example", "--body-file", str(body), "--label", "bug"]


@pytest.mark.parametrize(
    ("title", "expected"),
    [("Compare speech providers", "Eval: Compare speech providers"), ("Eval: Compare speech providers", "Eval: Compare speech providers")],
)
def test_create_starts_the_title_with_the_form_title(title: str, expected: str, gh: dict[str, str], tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled("03-evaluation"))

    result = run("create", "03-evaluation", "--title", title, "--body-file", str(body), env=gh)

    assert result.returncode == 0, result.stderr
    args = Path(gh["FAKE_GH_LOG"]).read_text().splitlines()
    assert args[args.index("--title") + 1] == expected


@pytest.mark.parametrize("title", ["Eval: ", "Eval:", "  "])
def test_create_rejects_a_title_that_is_only_the_form_title(title: str, gh: dict[str, str], tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled("03-evaluation"))

    result = run("create", "03-evaluation", "--title", title, "--body-file", str(body), env=gh)

    assert result.returncode == 1
    assert "the title is empty" in result.stderr
    assert not Path(gh["FAKE_GH_LOG"]).exists()


def test_forms_shows_the_title_default() -> None:
    result = run("forms")

    assert result.returncode == 0
    assert 'title starts with "Eval: "' in next(line for line in result.stdout.splitlines() if line.startswith("03-evaluation:"))


@pytest.mark.parametrize("command", ["check", "create"])
def test_a_missing_body_file_gets_a_message(command: str, gh: dict[str, str], tmp_path: Path) -> None:
    missing = tmp_path / "missing.md"
    args = ["check", "02-change", str(missing)] if command == "check" else ["create", "02-change", "--title", "Example", "--body-file", str(missing)]

    result = run(*args, env=gh)

    assert result.returncode == 1
    assert result.stderr.startswith(f"issue_form: cannot read {missing}")
    assert "Traceback" not in result.stderr
    assert not Path(gh["FAKE_GH_LOG"]).exists()


def test_create_does_not_call_gh_when_the_body_fails(gh: dict[str, str], tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text("Free text without the form's sections.\n")

    result = run("create", "02-change", "--title", "Example", "--body-file", str(body), env=gh)

    assert result.returncode == 1
    assert not Path(gh["FAKE_GH_LOG"]).exists()


def test_verify_finds_the_form_and_requires_its_label(gh: dict[str, str]) -> None:
    gh["FAKE_GH_VIEW"] = json.dumps({"body": filled("04-subtask"), "labels": [{"name": "enhancement"}]})
    ok = run("verify", "7", env=gh)
    assert ok.returncode == 0, ok.stderr
    assert "#7 follows 04-subtask" in ok.stdout

    gh["FAKE_GH_VIEW"] = json.dumps({"body": filled("04-subtask"), "labels": []})
    unlabeled = run("verify", "7", env=gh)
    assert unlabeled.returncode == 1
    assert "missing label(s): enhancement" in unlabeled.stderr

    gh["FAKE_GH_VIEW"] = json.dumps({"body": "## Goal\n\nFree text.\n", "labels": [{"name": "enhancement"}]})
    freeform = run("verify", "7", env=gh)
    assert freeform.returncode == 1
    assert "match no form" in freeform.stderr


def test_verify_reports_why_gh_failed_without_a_traceback(gh: dict[str, str]) -> None:
    gh["FAKE_GH_FAIL"] = "GraphQL: Could not resolve to an issue or pull request with the number of 7."

    result = run("verify", "7", env=gh)

    assert result.returncode == 4
    assert result.stderr.startswith("issue_form: gh issue view 7 failed: GraphQL: Could not resolve")
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("command", ["verify", "create"])
def test_a_missing_gh_gets_a_one_line_message(command: str, tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text(filled("01-bug"))
    empty = tmp_path / "empty-path"
    empty.mkdir()
    args = ["verify", "7"] if command == "verify" else ["create", "01-bug", "--title", "Example", "--body-file", str(body)]

    result = run(*args, env={**os.environ, "PATH": str(empty)})

    assert result.returncode == 1
    assert result.stderr.startswith("issue_form: gh not found")
    assert len(result.stderr.strip().splitlines()) == 1
    assert "Traceback" not in result.stderr
