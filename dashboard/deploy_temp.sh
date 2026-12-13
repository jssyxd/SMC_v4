#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
set -a
. ./snapshot.env
set +a
npx --yes vercel@latest deploy --temporary --yes \
  --env "SNAPSHOT_URL=http://45.124.64.89:8787" \
  --env "SNAPSHOT_TOKEN=${SNAPSHOT_TOKEN}"
