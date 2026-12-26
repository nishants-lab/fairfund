#!/usr/bin/env bash
# Push the data commit at HEAD to main without losing it to a concurrent push.
#
# Four jobs commit data to main: the daily and monthly refresh, Heal NAV Gaps and
# Weekly Analytics. On 20 Dec 2026 a heal run lost its work: a daily refresh
# pushed while it ran, its plain `git push` was rejected (fetch first) and the
# nine NAV points it had filled were dropped. Each writer keeps its own
# concurrency group (a shared group lets a queued run of one workflow silently
# cancel a queued run of another), so pushes from different workflows can meet;
# this script makes that safe.
#
# Usage: bash scripts/ci/push_main.sh <workflow file> [extra `gh workflow run` args]
#   1. Push. If rejected, fetch main, rebase onto it and push again.
#   2. If the rebase conflicts (both sides rebuilt the same data files, such as
#      the one-line funds.json), abort it, start a fresh run of <workflow file>
#      on the new main with redo=true to redo the work, and fail this run so it
#      is visible. A redo run (FF_REDO=true) starts no other, so it cannot loop.
# Needs GH_TOKEN with actions: write for step 2.
set -uo pipefail

wf="${1:?usage: push_main.sh <workflow file> [gh workflow run args]}"
shift
remote="${FF_PUSH_REMOTE:-origin}"
branch="${FF_PUSH_BRANCH:-main}"
tries="${FF_PUSH_TRIES:-5}"
pause="${FF_PUSH_SLEEP:-5}"

for i in $(seq 1 "$tries"); do
  if git push "$remote" "HEAD:$branch"; then
    echo "Pushed to $branch on try $i"
    exit 0
  fi
  [ "$i" -lt "$tries" ] || break
  sleep $((pause * i))
  if ! git fetch "$remote" "+refs/heads/$branch:refs/remotes/$remote/$branch"; then
    continue
  fi
  if git rebase "$remote/$branch"; then
    echo "Main moved on during this run; rebased onto it and pushing again"
    continue
  fi
  git rebase --abort >/dev/null 2>&1 || true
  echo "::error::Newer commits on $branch changed the same data files; this run's data was not saved."
  if [ "${FF_REDO:-false}" = "true" ]; then
    echo "::error::This run was already a redo, so it starts no other. Run $wf again by hand."
  elif gh workflow run "$wf" --repo "${GITHUB_REPOSITORY:?}" --ref "$branch" -f redo=true "$@"; then
    echo "::error::Started a fresh run of $wf on the new $branch to redo this work."
  else
    echo "::error::Could not start a fresh run of $wf. Run it again by hand."
  fi
  exit 1
done
echo "::error::Push to $branch still rejected after $tries tries."
exit 1
