#!/usr/bin/env bash
# Compatibility entry point for qatlib 0.4.x.
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec "$BASH" "$script_dir/../qatlib/env/setup_runner.sh" "$@"
