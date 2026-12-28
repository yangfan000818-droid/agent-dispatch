#!/bin/bash
set -eu

destination="$1"
mkdir -p "$destination/scripts/dispatch_lib" "$destination/resources"
root="$(cd "$(dirname "$0")/.." && pwd)"
cp "$root/scripts/dispatch.py" "$destination/scripts/"
cp "$root"/scripts/dispatch_lib/*.py "$destination/scripts/dispatch_lib/"
cp "$root/resources/review-schema.json" "$destination/resources/"
