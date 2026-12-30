# cngeocoder：中国地址地理编码服务

面向中国地址的轻量地理编码服务：**地址结构化解析、正向地理编码、逆地理编码、坐标系转换**（WGS84 / GCJ-02 / BD-09 / CGCS2000）。
一个 Python 进程 + 一个 SQLite 数据文件，不依赖 Elasticsearch、PostGIS、Redis，适合私有化和离线部署。
内置 API Key 鉴权、数据管理界面 `/admin` 和 MCP 接入（`/mcp`），供 agent 查询与维护数据。

源码与完整文档：<https://github.com/GeoVerseLabs/geoverse-cn-coding>

## 快速开始

```bash
docker run -d -p 8000:8000 geoverse/cngeocoder:latest
curl "http://127.0.0.1:8000/v1/geocode?address=北京市朝阳区建国门外大街1号&coordsys=gcj02"
curl "http://127.0.0.1:8000/v1/reverse?location=116.4551,39.9087&coordsys=gcj02"
```

接口文档在 `http://127.0.0.1:8000/docs`，接口说明见 [README](https://github.com/GeoVerseLabs/geoverse-cn-coding#api)。

## 架构与 tag

支持 `linux/amd64`（含海光、兆芯）和 `linux/arm64`（鲲鹏、飞腾），拉取时自动选择。

| tag | 用途 |
|---|---|
| `X.Y.Z`，如 `0.2.0` | 固定版本，生产环境用这个 |
| `X.Y` / `latest` | 该小版本的最新版 / 最新正式版 |
| `X.Y.Z-amd64`、`X.Y.Z-arm64` | 单架构，用于离线导出、不支持多架构清单的旧版 Docker |

国内网络拉不到 Docker Hub 时，使用 [Releases](https://github.com/GeoVerseLabs/geoverse-cn-coding/releases) 说明里的国内仓库地址，tag 相同。

## 数据

镜像内预建了“全国省 / 市 / 区县 / 乡镇四级区划 + 历史旧名 + 区划中心点 + 示例 POI”的数据文件，开箱即可做地址标准化和区划级定位。
道路、小区、学校、地铁站、商铺等按城市一键导入，门店、签收坐标等自己的数据用文件导入：

```bash
docker run -d --name geocoder -p 8000:8000 -v geocoder-data:/data \
  -e GEOCODER_DB=/data/geocoder.db -e GEOCODER_EDITABLE=1 \
  -e GEOCODER_API_KEYS="ops:admin:sha256:<哈希>" geoverse/cngeocoder:latest

docker exec geocoder cngeocoder import --region 深圳市       # 公开数据，一个城市约 1 分钟
docker cp 门店.xlsx geocoder:/tmp/ && docker exec geocoder cngeocoder import /tmp/门店.xlsx --coordsys gcj02
```

也可以登录 `http://127.0.0.1:8000/admin` 在“数据导入”页操作，导入后不需要重启。支持的文件格式、坐标系判断、内网离线导入见 [数据导入文档](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/import.md)。

已有建好的数据文件时直接挂载：

```bash
docker run -d -p 8000:8000 -v $PWD/var:/data -e GEOCODER_DB=/data/geocoder.db \
  -e WORKERS=4 geoverse/cngeocoder:latest
```

## 常用配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `GEOCODER_DB` | 镜像内示例数据 | 数据文件路径 |
| `WORKERS` | 2 | worker 数，建议等于 CPU 核数，每个约 100 MB 内存 |
| `TIANDITU_TK` | 空 | 天地图 key，填写后低置信度结果走天地图兜底 |
| `GEOCODER_CACHE_SIZE` | 20000 | 进程内缓存条数 |
| `GEOCODER_API_KEYS` | 空 | API Key（`名称:角色:sha256:哈希`，逗号分隔）；配置后默认所有接口都要带密钥 |
| `GEOCODER_API_KEYS_FILE` | 空 | 密钥文件（JSON），可按密钥配限流、数据范围，约 5 秒热加载 |
| `GEOCODER_EDITABLE` | 0 | 允许通过 `/admin`、管理 API、MCP 导入和编辑数据；数据文件须在可写卷上，卷是空的时自动放入内置数据 |
| `GEOCODER_IMPORT_MAX_MB` | 200 | 上传文件的大小上限（MB） |

完整清单见 [README 配置一节](https://github.com/GeoVerseLabs/geoverse-cn-coding#配置)，部署与运维见 [deployment.md](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/deployment.md)。

## 鉴权与在线编辑

**生产环境务必配置 API Key**：没有配置密钥时查询与反馈接口是开放的。密钥用镜像自带的命令生成，配置里只放哈希：

```bash
docker run --rm geoverse/cngeocoder:latest cngeocoder keygen --name ops --role admin
```

在线编辑和导入需要把数据文件放在可写卷上，镜像内置的数据文件是只读的。用命名卷最简单（新卷自动属于 UID 10001，启动命令见上文“数据”）；用宿主机目录时先 `sudo chown -R 10001 <目录>`。

启动后用 admin 密钥登录 `http://127.0.0.1:8000/admin`。角色、数据范围、限流见 [auth.md](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/auth.md)，在线编辑与重建见 [admin.md](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/admin.md)，MCP 接入见 [mcp.md](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/mcp.md)。

## 运行说明

- 以 UID 10001（非 root）运行，监听 8000 端口；镜像自带 `HEALTHCHECK`，K8s 下请把存活、就绪探针配置为 `GET /health`（该接口始终不需要密钥）。
- 对公网暴露时仍建议放在网关之后，由网关做 TLS 与访问控制。
- 替换数据文件（用 `mv`，不要用 `cp` 覆盖）后几秒内自动加载，不需要重启；数据文件表结构随版本变化时需要用新版本重新建库，见 [CHANGELOG](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/CHANGELOG.md)。

## 许可

- 代码：Apache License 2.0。
- 镜像内数据：区划代码来自国家统计局、国家地名信息库（WTFPL / CC0）；区划中心点 © OpenStreetMap contributors, Overture Maps Foundation，按 **ODbL 1.0** 许可。
  再分发镜像或其中的数据文件须保持 ODbL；基于它对外提供服务时须署名 OpenStreetMap 贡献者。
- 一键导入的公开数据有各自的许可（ODbL、CDLA-Permissive-2.0、CC BY 4.0），用 `cngeocoder sources` 查看。
- 详见镜像内 `/app/NOTICE`、`/app/data/README.md`。
