# DockSync

**飞牛 fnOS / 通用 Docker 的容器镜像更新检测与手动更新面板。**
只提示、不自动重启；确认后一键更新；更新前保留旧镜像，出错可一键回滚。

- 当前版本：**v1.1.0**（`linux/amd64`）
- 默认端口：`9999`（容器内外端口一致，可通过 `PORT` 环境变量自定义）
- 默认账号：`admin` / `admin123`（首次登录后可在右上角头像菜单修改密码）

## 镜像地址

| 平台 | 镜像 | 说明 |
|---|---|---|
| Docker Hub（飞牛 NAS / 群晖等推荐） | `xiaoyaozikeji/docksync:latest` | 在飞牛镜像仓库搜索 `xiaoyaozikeji` 或 `docksync` 即可看到中文说明并拉取 |
| GitHub Container Registry | `ghcr.io/zhugehang888888-sudo/docksync:latest` | 无需 Docker Hub 限流 |

当前版本标签：`v1.1.0`（`latest` 与 `v1.1.0` 指向同一镜像，架构 `linux/amd64`）。

## 它解决什么问题

飞牛 NAS 上跑的 Docker 服务（IPTV、影视、下载、工具类容器等）隔三岔五就有新版本，升级起来却处处别扭：飞牛自带镜像仓库里不少镜像不能直接点更新升级，手动去 GitHub / Docker Hub 逐个查版本又费时费力；而自动更新类工具一旦更新失败，很容易把正在用的容器搞崩，连旧镜像也一起弄丢。

DockSync 把「发现新版本」和「执行更新」分开：巡检只提示、不擅自动手，更新必须由你确认，过程全程可见，并保留旧镜像兜底，出错可一键回滚。

DockSync 的做法：

| 特性 | 说明 |
|---|---|
| 定时巡检 | 后台按设定间隔检查所有容器镜像是否有新版本，发现更新后页面提示（顶部横幅 + 标签页角标），**绝不自动重启容器** |
| 手动确认更新 | 单条或批量勾选后点击更新，全程 SSE 实时日志可见 |
| 认证比对 | 通过 Registry v2 Manifest Digest 精确比对，不依赖容器启动状态 |
| 复用加速源 | 自动读取本机 Docker `daemon.json` 里的 `registry-mirrors` 与 `auths`，并内置多级回退探测源；不修改 daemon.json、不重启 Docker |
| 安全重建 | 三层防护：净化旧容器失效引用 → 临时容器预检 → 备份式切换；失败自动恢复原容器，原容器不受影响 |
| 旧镜像保底可回滚 | 更新前自动给旧镜像打 `docksync-rollback/<容器名>:prev` 标签，更新记录支持一键回滚 |
| 友好提示 | 本地导入镜像、标签缺失、网络受限、需授权等场景分类提示；纯本地镜像可一键忽略，不算错误 |
| 认证与改密 | Bearer Token 登录态；头像菜单支持修改密码（旧会话立即失效）与退出登录 |

## 快速开始

### 方式一：Docker Compose 一键部署（推荐）

新建目录并保存 `docker-compose.yml`（端口默认 9999，可用 `PORT` 环境变量覆盖）：

```yaml
services:
  docksync:
    image: xiaoyaozikeji/docksync:latest
    container_name: docksync
    restart: unless-stopped
    ports:
      - "${PORT:-9999}:${PORT:-9999}"
    environment:
      TZ: Asia/Shanghai
      PORT: ${PORT:-9999}
      APP_PORT: ${PORT:-9999}
      DATA_DIR: /data
      HOST_DAEMON_JSON: /host/etc/docker/daemon.json
      ADMIN_USER: ${ADMIN_USER:-admin}
      ADMIN_PASSWORD: ${ADMIN_PASSWORD:-admin123}
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/data
      - /etc/docker/daemon.json:/host/etc/docker/daemon.json:ro
```

执行：

```bash
docker compose up -d
```

启动后浏览器访问 `http://<NAS_IP>:9999`。

> 自定义端口时 `-p` 与 `PORT`/`APP_PORT` 保持同一个值，例如 `PORT=8888 docker compose up -d`（容器内外一致）。
>
> 若宿主机没有 `/etc/docker/daemon.json`，请先创建内容为 `{}` 的空文件再启动（否则 Docker 会把该挂载点建成空目录）；也可以直接删除该挂载行，DockSync 会回退到内置探测源。

### 方式二：GHCR 镜像

仓库内已提供 `docker-compose-ghcr.yml`，仅需把镜像地址换成 GHCR：

```bash
docker compose -f docker-compose-ghcr.yml up -d
```

### 方式三：docker 命令直接启动

```bash
docker run -d --name docksync --restart unless-stopped \
  -p 9999:9999 \
  -e TZ=Asia/Shanghai -e PORT=9999 -e APP_PORT=9999 \
  -e DATA_DIR=/data -e HOST_DAEMON_JSON=/host/etc/docker/daemon.json \
  -e ADMIN_USER=admin -e ADMIN_PASSWORD=admin123 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v ./data:/data \
  -v /etc/docker/daemon.json:/host/etc/docker/daemon.json:ro \
  xiaoyaozikeji/docksync:1.1.0
```

### 方式四：离线镜像包导入

发布包提供 `docksync-1.1.0-x86.tar`（`linux/amd64`，见 GitHub Releases 附件）、`docker-compose.yml`、`import.sh`、`deploy.sh`，把整个目录上传到 NAS 后执行：

```bash
# 默认端口 9999
bash import.sh

# 自定义端口（容器内外一致）
PORT=8888 bash import.sh
```

脚本会 `docker load` 导入镜像、以 `docker compose` 启动容器，并自动清理本次部署产生的旧镜像残余。数据保存在同目录 `./data/state.json`，升级不丢设置与历史。

## 源码与本地构建

源码已随本仓库公开，直接可读可改：

```
docksync/
├── app/
│   ├── __init__.py
│   ├── main.py            FastAPI 入口：登录鉴权、容器列表、巡检、更新/回滚 SSE、设置接口
│   ├── docker_client.py   Docker Engine API 封装：容器检查、拉取、安全重建、旧镜像备份
│   ├── registry.py        Registry v2 Manifest Digest 比对、加速源探测与回退
│   ├── state.py           状态持久化（/data/state.json）
│   ├── version.py         版本号唯一来源（APP_VERSION）
│   └── static/
│       ├── index.html     单页前端（原生 JS，无构建步骤）
│       └── favicon.svg
├── Dockerfile             基于 python:3.11-slim 构建，监听 ${APP_PORT:-9999}
├── requirements.txt       fastapi / uvicorn / requests / docker
├── VERSION                版本号（1.1.0）
├── deploy.sh              部署/升级脚本（本地无镜像时自动 docker build）
├── import.sh              导入离线镜像包并部署
└── docker-compose.yml     编排文件
```

本地构建镜像：

```bash
# 直接构建镜像
docker build --platform linux/amd64 --build-arg APP_VERSION=1.1.0 -t docksync:1.1.0 -t docksync:latest .

# 或用构建编排一键起容器（等价于 release 包内的 docker compose up -d）
docker compose -f docker-compose.build.yml up -d --build

# 或执行部署脚本（本地无镜像时自动构建并启动）
bash deploy.sh
```

> 仓库根的 `docker-compose.yml` / `docker-compose-ghcr.yml` 直接拉取已发布镜像；`docker-compose.build.yml` 用于从本仓库源码本地构建（`image: docksync:1.1.0` + `build: .`）。

版本号唯一来源为 `app/version.py` 中的 `APP_VERSION`，同步修改根目录 `VERSION` 与 `Dockerfile` 的 `APP_VERSION` 默认值。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PORT` / `APP_PORT` | `9999` | 服务监听端口，容器内外一致 |
| `DATA_DIR` | `/data` | 状态持久化目录（设置、历史、回滚点、忽略列表） |
| `ADMIN_USER` | `admin` | 管理员账号 |
| `ADMIN_PASSWORD` | `admin123` | 初始密码（改密后以面板内保存的为准） |
| `HOST_DAEMON_JSON` | `/host/etc/docker/daemon.json` | 读取宿主机 `daemon.json` 加速源的挂载路径 |
| `SELF_CONTAINER` | `docksync` | 自身容器名，巡检时自动跳过 |

## 升级

```bash
docker compose pull && docker compose up -d
```

数据保存在 `./data/state.json`，升级/重建容器不丢设置与历史。

## 权限说明

DockSync 需要挂载 `/var/run/docker.sock` 才能查询、重建本机容器并读取镜像信息；`/etc/docker/daemon.json` 仅以只读方式挂载，用于复用宿主机已有的镜像加速源与仓库凭据，面板不会修改该文件，也不会重启 Docker 服务。

## 数据与回滚说明

- 面板设置、巡检历史、更新记录、回滚点、忽略名单全部保存在 `./data/state.json`，重建/升级容器不丢。
- 每次更新前旧镜像自动打标签 `docksync-rollback/<容器名>:prev`，面板「更新记录」里可一键回滚。
- 清理旧镜像只会清理 DockSync 自身镜像的历史残余和本次构建中间层，不会动用户其他容器的镜像。

## 免责声明

本镜像仅供个人学习与本地测试使用，请遵守所在地区法律法规及相关服务条款；由此产生的任何后果由使用者自行承担。
