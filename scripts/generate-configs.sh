#!/usr/bin/env bash
# Generate nginx configs, resolver lists and build manifests for every tag in
# tags.json. String-valued tags map to their own CSV and use the tiered union
# pool; object-valued tags ({"country": ...}) derive from the global CSV and
# use the pdns source only.
set -euo pipefail

csvs_dir="${1:-csvs}"
out_dir="${2:-configs}"

for tag in $(jq -r 'keys[]' tags.json); do
  mkdir -p "${out_dir}/${tag}"
  csv=global.csv
  sources=(--sources pdns)
  path=$(jq -r --arg t "$tag" '.[$t] | strings' tags.json)
  if [[ -n "$path" ]]; then
    if [[ "$path" != nameservers.csv ]]; then
      csv="${tag}.csv"
    fi
    sources=(--sources pdns,openresolvers --openresolvers-file "${csvs_dir}/openresolvers.txt")
  fi
  eidolon --tag "$tag" --file "${csvs_dir}/${csv}" "${sources[@]}" \
    --output "${out_dir}/${tag}/nginx.conf" \
    --txt-output "${out_dir}/${tag}/resolvers.txt" \
    --manifest "${out_dir}/${tag}/manifest.json"
done
