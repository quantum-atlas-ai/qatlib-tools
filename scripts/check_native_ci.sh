#!/usr/bin/env bash
# A green Linux-only push is sufficient for daily development. At publication,
# recover the successful native jobs for the exact source from the CI workflow.
set -euo pipefail
sha=${1:?expected a full source SHA}
[[ "$sha" =~ ^[0-9a-f]{40}$ ]]
api="repos/${GITHUB_REPOSITORY:?}/actions"
runs=$(gh api --method GET "$api/workflows/ci.yml/runs" --paginate \
  -f head_sha="$sha" -f status=success -F per_page=100 --jq \
  '.workflow_runs[] | select(.event == "workflow_dispatch" or .event == "push") | .id')
for run in $runs; do
  jobs=$(gh api --paginate --slurp "$api/runs/$run/jobs?per_page=100")
  if jq -e --arg sha "$sha" '
      [.[].jobs[] | select(.head_sha == $sha and .conclusion == "success") | .name] as $passed |
      (["Native Windows unit tests", "Wheel smoke (windows-latest, Python 3.12)",
        "Wheel smoke (macos-15, Python 3.12)"] - $passed) == []
    ' <<<"$jobs" >/dev/null; then
    echo "Native CI verified at $sha in run $run"
    exit 0
  fi
done
echo "Run the full CI workflow at $sha and wait for Windows and macOS to pass." >&2
exit 1
