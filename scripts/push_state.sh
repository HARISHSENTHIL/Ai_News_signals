#!/usr/bin/env sh
# Push the commit the workflow just made, surviving a race with another run.
#
# The steps used to end in `git pull --rebase --autostash || true; git push`.
# When two runs touched state/ at once (a publish and a retract, or two
# approvals), the rebase conflicted, `|| true` swallowed it, the repo was left
# mid-rebase and the push failed - after LinkedIn had already been called. The
# post was live and the history never said so, which is exactly the record
# publish_now() relies on to refuse posting a date twice.
#
# Two changes make that safe. .gitattributes merges state/posted.jsonl with the
# union driver, so concurrent appends combine instead of conflicting. And this
# retries with backoff, aborting a failed rebase cleanly between attempts, and
# exits non-zero if it never lands so the failure is red in the Actions tab.

set -u

attempt=1
while [ "$attempt" -le 5 ]; do
    if git pull --rebase --autostash && git push; then
        exit 0
    fi
    git rebase --abort 2>/dev/null || true
    echo "push attempt $attempt failed; retrying" >&2
    sleep $((attempt * 3))
    attempt=$((attempt + 1))
done

echo "could not push state after 5 attempts - history on main is now stale" >&2
exit 1
