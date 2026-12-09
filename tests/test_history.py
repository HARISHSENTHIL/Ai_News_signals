"""One reading of the history file, shared by the workflow and the code.

The workflow's plan step used to carry its own copy of "is this day published",
and it disagreed with pipeline.py after a retract: it counted any `published`
row, so a retracted day never got a publish job again. These tests pin the
shared module's semantics and keep the workflow on it.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

from newsletter import history

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-10-30"


def _write(path, *rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_history_imports_only_the_standard_library():
    """The plan step runs before `pip install`, so one third-party import here
    would break every run of the workflow."""
    tree = ast.parse((ROOT / "src/newsletter/history.py").read_text())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import would pull in the package"
            modules.add(node.module.split(".")[0])
    assert modules <= set(sys.stdlib_module_names) | {"__future__"}, modules


def test_the_workflow_plan_step_uses_the_shared_function():
    workflow = (ROOT / ".github/workflows/run.yml").read_text()
    assert "from newsletter.history import is_live" in workflow
    assert 'entry.get("status") == "published"' not in workflow, "the old inline copy is back"


def test_the_plan_step_import_works_without_the_package_installed(tmp_path):
    """Run it the way the workflow does: a bare interpreter, src on the path."""
    _write(tmp_path / "posted.jsonl", {"date": DAY, "status": "published", "posts": {}})
    out = subprocess.run(
        [sys.executable, "-S", "-c",
         "import sys; sys.path.insert(0, 'src'); from newsletter.history import is_live; "
         f"print(is_live({str(tmp_path / 'posted.jsonl')!r}, {DAY!r}))"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "True"


def test_a_retract_reopens_the_day(tmp_path):
    path = tmp_path / "posted.jsonl"
    _write(
        path,
        {"date": DAY, "status": "published", "posts": {"linkedin": "a"}},
        {"date": DAY, "status": "retracted", "posts": {"linkedin": "a"}},
    )
    assert not history.is_live(path, DAY)
    assert history.live_posts(path, DAY) == {}


def test_rejected_rows_and_other_dates_are_ignored(tmp_path):
    path = tmp_path / "posted.jsonl"
    _write(
        path,
        {"date": DAY, "status": "published", "posts": {"linkedin": "a"}},
        {"date": DAY, "status": "rejected", "headlines": []},
        {"date": "2026-10-31", "status": "retracted", "posts": {}},
    )
    assert history.is_live(path, DAY)
    assert history.live_posts(path, DAY) == {"linkedin": "a"}


def test_a_missing_or_corrupt_file_is_empty(tmp_path):
    assert not history.is_live(tmp_path / "absent.jsonl", DAY)
    path = tmp_path / "posted.jsonl"
    path.write_text("not json\n\n" + json.dumps({"date": DAY, "status": "published"}) + "\n")
    assert history.is_live(path, DAY)
