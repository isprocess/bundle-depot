#!/usr/bin/env bash
# 下载固定摘要的外部工具链文件：每次尝试使用独立临时文件，仅在大小和 SHA-256
# 都匹配后原子转正。仅供 GitHub Actions 的原生 runner 在执行器目录中调用。
set -euo pipefail

if [[ $# -ne 5 ]]; then
  echo "usage: download-pinned.sh <https-url> <bytes> <sha256> <output> <label>" >&2
  exit 64
fi

download_url="$1"
expected_bytes="$2"
expected_sha256="$3"
output_path="$4"
label="$5"

[[ "$download_url" == https://* ]]
[[ "$expected_bytes" =~ ^[1-9][0-9]*$ ]]
[[ "$expected_sha256" =~ ^[0-9a-f]{64}$ ]]
[[ -n "$output_path" ]]
[[ "$label" =~ ^[a-z0-9._-]+$ ]]

mkdir -p "$(dirname "$output_path")"
run_token="${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-0}-$$"
delays=(2 5 10)

for attempt in 1 2 3 4; do
  partial="${output_path}.part-${run_token}-${attempt}"
  rm -f -- "$partial"
  download_ok=false
  if curl \
      --fail \
      --location \
      --silent \
      --show-error \
      --proto '=https' \
      --tlsv1.2 \
      --connect-timeout 20 \
      --max-time 300 \
      --max-filesize "$expected_bytes" \
      "$download_url" \
      --output "$partial"
  then
    if node - "$partial" "$expected_bytes" "$expected_sha256" <<'NODE'
const fs = require('node:fs');
const crypto = require('node:crypto');
const [path, expectedBytes, expectedSha256] = process.argv.slice(2);
const bytes = fs.readFileSync(path);
const actualSha256 = crypto.createHash('sha256').update(bytes).digest('hex');
if (bytes.length !== Number(expectedBytes) || actualSha256 !== expectedSha256) {
  process.exit(1);
}
console.log(`bytes=${bytes.length} sha256=${actualSha256}`);
NODE
    then
      download_ok=true
    fi
  fi

  if [[ "$download_ok" == true ]]; then
    mv -f -- "$partial" "$output_path"
    printf 'download_verified label=%s bytes=%s sha256=%s\n' \
      "$label" "$expected_bytes" "$expected_sha256"
    exit 0
  fi
  rm -f -- "$partial"
  if [[ "$attempt" -lt 4 ]]; then
    delay="${delays[$((attempt - 1))]}"
    printf 'download_retry label=%s attempt=%s delay_seconds=%s\n' \
      "$label" "$attempt" "$delay" >&2
    sleep "$delay"
  fi
done

printf 'download_failed label=%s expected_bytes=%s expected_sha256=%s\n' \
  "$label" "$expected_bytes" "$expected_sha256" >&2
exit 1
