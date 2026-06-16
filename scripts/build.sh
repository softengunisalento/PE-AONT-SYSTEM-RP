#!/usr/bin/env bash
# Build node + register JARs locally (no Docker). Useful for IDE / smoke checks.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== Building node =="
(cd node && ./gradlew --no-daemon bootJar -x test)

echo "== Building register =="
(cd register && ./gradlew --no-daemon bootJar -x test)

echo
echo "Artifacts:"
ls -lh node/build/libs/*.jar register/build/libs/*.jar
