#!/bin/sh
# Runs as deploy-build-sample in a read-only export of the commit; everything shipped goes to $HADEPLOY_OUT.
set -eu
cp app.py "$HADEPLOY_OUT/app.py"
id -un >"$HADEPLOY_OUT/built-by"
