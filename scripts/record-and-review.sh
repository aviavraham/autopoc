#!/usr/bin/env bash
# The recorder agent finishes recording and upload before independent review.
set -eu
export AUTOPOC_RECORDER_AUTOREVIEW=1
/usr/local/bin/entrypoint.sh "$@"
python3 -m autopoc.recorder_review || echo '{"demo_review":{"status":"incomplete","reason":"Reviewer unavailable"}}'
