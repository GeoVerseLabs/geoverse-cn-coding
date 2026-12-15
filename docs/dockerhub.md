# cngeocoder：中国地址地理编码服务

面向中国地址的轻量地理编码服务：**地址结构化解析、正向地理编码、逆地理编码、坐标系转换**（WGS84 / GCJ-02 / BD-09 / CGCS2000）。
一个 Python 进程 + 一个 SQLite 数据文件，不依赖 Elasticsearch、PostGIS、Redis，适合私有化和离线部署。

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
| `X.Y.Z`，如 `0.1.1` | 固定版本，生产环境用这个 |
| `X.Y` / `latest` | 该小版本的最新版 / 最新正式版 |
| `X.Y.Z-amd64`、`X.Y.Z-arm64` | 单架构，用于离线导出、不支持多架构清单的旧版 Docker |

国内网络拉不到 Docker Hub 时，使用 [Releases](https://github.com/GeoVerseLabs/geoverse-cn-coding/releases) 说明里的国内仓库地址，tag 相同。

## 数据

镜像内预建了“全国省 / 市 / 区县 / 乡镇四级区划 + 历史旧名 + 区划中心点 + 示例 POI”的数据文件，开箱即可做地址标准化和区划级定位。
门牌、POI 级效果取决于自有数据：按 [数据接入文档](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/data.md) 建库后挂载进容器：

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

完整清单见 [README 配置一节](https://github.com/GeoVerseLabs/geoverse-cn-coding#配置)，部署与运维见 [deployment.md](https://github.com/GeoVerseLabs/geoverse-cn-coding/blob/main/docs/deployment.md)。

## 运行说明

- 以 UID 10001（非 root）运行，监听 8000 端口；镜像自带 `HEALTHCHECK`，K8s 下请把存活、就绪探针配置为 `GET /health`。
- 服务本身不带鉴权，对外暴露时放在网关之后。
- 数据文件以只读方式打开，替换数据文件后重启容器生效。

## 许可

- 代码：Apache License 2.0。
- 镜像内数据：区划代码来自国家统计局、国家地名信息库（WTFPL / CC0）；区划中心点 © OpenStreetMap contributors, Overture Maps Foundation，按 **ODbL 1.0** 许可。
  再分发镜像或其中的数据文件须保持 ODbL；基于它对外提供服务时须署名 OpenStreetMap 贡献者。
- 详见镜像内 `/app/NOTICE`、`/app/data/README.md`。
