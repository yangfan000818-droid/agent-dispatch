#!/bin/bash
set -eu

destination="${1:?missing resource destination}"
case "$destination" in
    /*) ;;
    *) destination="$PWD/$destination" ;;
esac
root="$(CDPATH= cd -P -- "$(dirname "$0")/.." && pwd -P)"

/usr/bin/python3 -I -B - "$root" "$destination" <<'PY'
from pathlib import Path
import sys

root, destination = map(Path, sys.argv[1:])

def identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino

# Compare physical directories, including symlink and case-insensitive APFS aliases.
protected = {identity(path) for path in (root, *root.parents)}
sources = {identity(root / name) for name in ("scripts", "resources")}

def exclude_sources(physical):
    if any(parent.exists() and identity(parent) in sources for parent in (physical, *physical.parents)):
        sys.exit(f"Unsafe resource destination: {destination}")

def check_destination(*, strict):
    physical = destination.resolve(strict=strict)
    if physical.exists() and identity(physical) in protected:
        sys.exit(f"Unsafe resource destination: {destination}")
    exclude_sources(physical)

# Resolve aliases and '..' before creating anything, then verify the actual destination.
check_destination(strict=False)
for path in (*reversed(destination.parents), destination):
    if not path.exists():
        exclude_sources(path.parent.resolve(strict=True))
        path.mkdir()
check_destination(strict=True)
PY

stage="$(mktemp -d "$destination/.copy-resources.XXXXXX")"
phase=staging
cleanup() {
    local status=$? failed=0 name
    trap - EXIT
    trap '' INT TERM
    if [[ $phase == backup || $phase == installing ]]; then
        for name in resources scripts; do
            # A signal can arrive just after mv, before the next shell statement.
            if [[ $phase == installing && ! -e "$stage/new/$name" ]] &&
                [[ -e "$destination/$name" || -L "$destination/$name" ]]; then
                mv "$destination/$name" "$stage/new/$name" || { failed=1; continue; }
            fi
            if [[ -e "$stage/old/$name" || -L "$stage/old/$name" ]]; then
                mv "$stage/old/$name" "$destination/$name" || failed=1
            fi
        done
    fi
    if [[ $failed == 1 ]]; then
        printf 'Resource rollback failed; backups retained at %s\n' "$stage" >&2
        exit 1
    fi
    rm -rf "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

validate() {
    test -f "$1/scripts/dispatch.py"
    test -f "$1/scripts/dispatch_lib/cli.py"
    test -f "$1/resources/review-schema.json"
}

mkdir -p "$stage/old" "$stage/new/scripts/dispatch_lib" "$stage/new/resources"
cp "$root/scripts/dispatch.py" "$stage/new/scripts/"
cp "$root"/scripts/dispatch_lib/*.py "$stage/new/scripts/dispatch_lib/"
cp "$root/resources/review-schema.json" "$stage/new/resources/"
validate "$stage/new"

phase=backup
for name in scripts resources; do
    if [[ -e "$destination/$name" || -L "$destination/$name" ]]; then
        mv "$destination/$name" "$stage/old/$name"
    fi
done
phase=installing
for name in scripts resources; do
    mv "$stage/new/$name" "$destination/$name"
done
validate "$destination"
phase=committed
