#!/usr/bin/env bash
set -euo pipefail

channel=$1
shift
artifact="$RUNNER_TEMP/release-dist"
mkdir "$artifact" "$artifact/packages"
uv lock --check
uv sync --locked --no-install-project
metadata=$(uv run --locked --no-sync python scripts/release_metadata.py \
    --channel "$channel" --notes "$artifact/release-notes.md" "$@")
version=$(printf '%s\n' "$metadata" | sed -n 's/^version=//p')
test -n "$version"
uv build --no-build-isolation --python .venv/bin/python --out-dir "$artifact/packages"

wheel="qatlib-$version-py3-none-any.whl"
sdist="qatlib-$version.tar.gz"
(
    cd "$artifact/packages"
    files=(*)
    test "${#files[@]}" -eq 2
    sha256sum "$wheel" "$sdist" > ../SHA256SUMS.txt
)
uvx --from twine==6.2.0 twine check --strict "$artifact/packages/"*
.venv/bin/python scripts/smoke_wheel.py "$artifact/packages/$wheel" \
    --version "$version" --workdir "$RUNNER_TEMP/wheel-smoke"

commit=$(git rev-parse HEAD)
tree=$(git rev-parse HEAD^{tree})
jq -n --arg channel "$channel" --arg version "$version" \
    --arg dispatch_sha "$GITHUB_SHA" --arg commit "$commit" --arg tree "$tree" \
    --arg tag "${RELEASE_TAG:-}" --arg tag_object "${TAG_OBJECT:-}" \
    --arg run_id "$GITHUB_RUN_ID" --arg attempt "$GITHUB_RUN_ATTEMPT" \
    --arg wheel "$wheel" --arg sdist "$sdist" \
    --argjson wheel_bytes "$(stat -c '%s' "$artifact/packages/$wheel")" \
    --argjson sdist_bytes "$(stat -c '%s' "$artifact/packages/$sdist")" \
    --rawfile sha256sums "$artifact/SHA256SUMS.txt" \
    '{channel: $channel, version: $version, dispatch_sha: $dispatch_sha, commit: $commit, tree: $tree,
      tag: $tag, tag_object: $tag_object, run_id: $run_id, attempt: $attempt,
      files: {($wheel): $wheel_bytes, ($sdist): $sdist_bytes}, sha256sums: $sha256sums}' \
    > "$artifact/provenance.json"
{
    echo "manifest_sha256=$(sha256sum "$artifact/SHA256SUMS.txt" | cut -d ' ' -f 1)"
    echo "version=$version"
} >> "$GITHUB_OUTPUT"
