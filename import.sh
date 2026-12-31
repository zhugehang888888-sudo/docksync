#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "==> 导入 x86 镜像包（v1.1.0）"
docker load -i docksync-1.1.0-x86.tar

PORT="${PORT:-9999}" ./deploy.sh
