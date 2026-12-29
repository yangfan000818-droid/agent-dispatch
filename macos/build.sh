#!/bin/bash
set -eu

cd "$(dirname "$0")/.."
app=".tmp/Dispatch Panel.app"
contents="$app/Contents"
mkdir -p "$contents/MacOS"

xcrun swiftc -parse-as-library -O -target "$(uname -m)-apple-macosx13.0" \
    macos/*.swift -o "$contents/MacOS/DispatchPanel"
cp macos/Info.plist "$contents/"
bash macos/copy-resources.sh "$contents/Resources"
codesign --force --sign - "$app"
echo "$PWD/$app"
