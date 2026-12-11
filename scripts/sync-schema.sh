#!/usr/bin/env bash
# Canonical schemas live in schema/v1/: robot.schema.json and
# hitl-approver-enrollment.schema.json. Two copies of each must be kept in sync:
#   - cli/src/robot_md/schemas/v1/   (bundled with Python package)
#   - site/schema/v1/                (served at robotmd.dev/schema/v1/)
# Run this after editing a canonical schema. CI and cli/tests/test_schema.py
# verify the copies match.

set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"

for name in robot.schema.json hitl-approver-enrollment.schema.json; do
  cp "$REPO/schema/v1/$name" "$REPO/cli/src/robot_md/schemas/v1/$name"
  cp "$REPO/schema/v1/$name" "$REPO/site/schema/v1/$name"
done
echo "✓ Schemas synced to cli/ and site/"
