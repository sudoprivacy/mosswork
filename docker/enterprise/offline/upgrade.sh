#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "$(realpath -- "$0")")/lifecycle.sh"
lifecycle_main upgrade "$@"
