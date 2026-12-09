"""The one reading of state/posted.jsonl that every caller shares.

Standard library only, and importing nothing else from the package. That is the
whole point of this module: the workflow's plan step runs *before* the package
is installed, so it cannot import pipeline.py (httpx, pydantic, dotenv) - and
when it carried its own copy of this logic, the copy drifted. It counted any
`published` row as live, while pipeline.py let a later `retracted` row reopen
the day, so a retracted day never got a publish job again. One implementation,
imported from both places, is what keeps them from disagreeing.

Statuses, in file order per date:
  published   a post went out; `posts` maps platform -> post id
  retracted   those posts were taken down; `posts` lists what came down
  rejected    a regenerated draft's headlines, for the ranker only - not an outcome
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

OUTCOMES = ("published", "retracted")


def read_entries(path: Path | str) -> list[dict]:
    """Every parseable row, oldest first. A missing file is an empty history."""
    path = Path(path)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def last_outcome_entry(path: Path | str, day: str) -> dict | None:
    """The most recent published-or-retracted row for a date, if any."""
    outcome = None
    for entry in read_entries(path):
        if entry.get("date") == day and entry.get("status") in OUTCOMES:
            outcome = entry
    return outcome


def is_live(path: Path | str, day: str) -> bool:
    """Whether a post for this date is currently up. The last outcome wins."""
    entry = last_outcome_entry(path, day)
    return bool(entry) and entry["status"] == "published"


def live_posts(path: Path | str, day: str) -> dict[str, str]:
    """platform -> post id for what is up right now, or {} if nothing is."""
    entry = last_outcome_entry(path, day)
    if not entry or entry["status"] != "published":
        return {}
    return dict(entry.get("posts") or {})


if __name__ == "__main__":
    # python -m newsletter.history <posted.jsonl> <YYYY-MM-DD>  ->  true / false
    print(str(is_live(sys.argv[1], sys.argv[2])).lower())
