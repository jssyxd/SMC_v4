#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

VERCEL_TOKEN=$(tail -n 1 "../vercel env.txt" | tr -d '\r' | sed 's/^ *//;s/ *$//')
export VERCEL_TOKEN

SNAPSHOT_TOKEN=$(grep '^SNAPSHOT_TOKEN=' snapshot.env | cut -d= -f2-)

npx --yes vercel@latest link --yes --project smc-okx-dashboard
printf '%s' "$SNAPSHOT_TOKEN" | npx vercel env add SNAPSHOT_TOKEN production
printf '%s' 'http://45.124.64.89:8787' | npx vercel env add SNAPSHOT_URL production
npx vercel --prod --yes
