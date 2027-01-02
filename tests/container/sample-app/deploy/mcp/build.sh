#!/bin/sh
# Runs as deploy-build-sample-mcp. Ships the sidecar and nothing of the app.
set -eu
cp mcp/server.py "$HADEPLOY_OUT/server.py"
id -un >"$HADEPLOY_OUT/built-by"
