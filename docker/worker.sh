#!/usr/bin/env sh
set -eu
exec analyst-mcp schedule --interval-seconds "${SYNC_INTERVAL_SECONDS:-86400}" --sources "${SYNC_SOURCES:-arxiv,openalex,semantic_scholar}"
