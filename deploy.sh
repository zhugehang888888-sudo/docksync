#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-9999}"
export PORT
echo "==> 目标端口: ${PORT}:${PORT}"

# 清理旧版（fnos-image-updater）容器与镜像残余，应用已更名为 DockSync
if docker ps -a --format '{{.Names}}' | grep -qx 'fnos-image-updater'; then
  echo "==> 移除旧版容器 fnos-image-updater"
  docker rm -f fnos-image-updater >/dev/null 2>&1 || true
fi
OLD_FNOS_IDS="$(docker images --format '{{.ID}}' --filter=reference='fnos-image-updater*' 2>/dev/null || true)"
for id in $OLD_FNOS_IDS; do
  echo "==> 移除旧版镜像 $id"
  docker rmi "$id" >/dev/null 2>&1 || true
done

# 记录旧版本镜像 ID（含当前容器正在使用的镜像），部署完成后统一清理
OLD_IDS="$(docker images --format '{{.ID}}' --filter=reference='docksync*' 2>/dev/null || true)"
CUR_BEFORE="$(docker inspect -f '{{.Image}}' docksync 2>/dev/null | cut -c1-12 || true)"
if [ -n "$CUR_BEFORE" ]; then OLD_IDS="$OLD_IDS $CUR_BEFORE"; fi
# 记录部署前已有的悬空镜像，避免误删用户其他容器的回滚旧镜像
BEFORE_DANGLING="$(docker images -f dangling=true -q 2>/dev/null || true)"

# 没有本地镜像时支持直接构建（导入 tar 包后此步自动跳过）
if ! docker image inspect docksync:1.1.0 >/dev/null 2>&1; then
  echo "==> 本地无镜像，开始构建 linux/amd64 镜像 docksync:1.1.0"
  docker build --platform linux/amd64 --build-arg APP_VERSION=1.1.0 -t docksync:1.1.0 -t docksync:latest .
fi

mkdir -p data
echo "==> 启动容器"
docker compose -f docker-compose.build.yml up -d

CURRENT_ID="$(docker inspect -f '{{.Image}}' docksync 2>/dev/null || true)"
echo "==> 清理上次部署的镜像残余"
for id in $OLD_IDS; do
  if [ "$id" != "$(echo "$CURRENT_ID" | cut -c1-12)" ]; then
    docker rmi "$id" >/dev/null 2>&1 || true
  fi
done
# 仅清理本次构建新增的悬空中间层，不动用户原有的悬空回滚镜像
AFTER_DANGLING="$(docker images -f dangling=true -q 2>/dev/null || true)"
for id in $AFTER_DANGLING; do
  case " $BEFORE_DANGLING " in
    *" $id "*) ;;
    *) docker rmi "$id" >/dev/null 2>&1 || true ;;
  esac
done

echo "==> 完成（DockSync v1.1.0），访问 http://<飞牛IP>:${PORT}  （账号 admin / 密码 admin123）"
docker ps --filter name=docksync --format '{{.Names}} | {{.Image}} | {{.Ports}} | {{.Status}}'
docker compose -f docker-compose.build.yml logs --tail=10 docksync
