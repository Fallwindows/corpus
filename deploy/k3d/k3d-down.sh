#!/usr/bin/env bash
# Delete ONLY the k3d cluster named `cpx` (and nothing else).
set -euo pipefail
k3d cluster delete cpx
