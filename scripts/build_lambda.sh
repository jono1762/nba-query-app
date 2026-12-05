#!/usr/bin/env bash
# Build the web API's Lambda package in build/lambda/: the app's code plus its
# runtime dependencies, as wheels for Lambda's Linux on ARM (Graviton) and Python
# 3.12 (Amazon Linux 2023, glibc 2.34, so manylinux_2_28 wheels). template.yaml
# points the function at this folder, and `sam deploy` zips it.
#
# Left out: the dev tools, and nba-api with everything only it needs (pandas,
# numpy), which only the data download uses; the web API never imports it.
# boto3 (for SSM) comes with Lambda's Python runtime.
set -euo pipefail
cd "$(dirname "$0")/.."

out=build/lambda
rm -rf "$out"
mkdir -p "$out"

uv export --frozen --no-dev --no-hashes --no-emit-project --prune nba-api \
  --output-file build/lambda-requirements.txt --quiet
uv pip install --quiet \
  --target "$out" \
  --python-platform aarch64-manylinux_2_28 \
  --python-version 3.12 \
  --only-binary :all: \
  --requirement build/lambda-requirements.txt
cp -r src/nba_query_app "$out/"
find "$out" -name __pycache__ -type d -prune -exec rm -rf {} +

echo "Built $out ($(du -sh "$out" | cut -f1))"
