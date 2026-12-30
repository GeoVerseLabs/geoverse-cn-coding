# GeoVerse 中国地址编码服务（cngeocoder）

面向中国地址的轻量地理编码服务：**地址结构化解析、正向地理编码、逆地理编码、坐标系转换**，带数据管理界面、API Key 鉴权和 MCP 接入。
按《地址解析与逆地理编码落地方案（国内 / 海外）》中的国内方案实现，并针对执行效率和部署简易性做了技术选型：
**一个 Python 进程 + 一个 SQLite 数据文件**，不依赖 Elasticsearch、PostGIS、Redis。

- 全国省 / 市 / 区县 / 乡镇四级区划词典、995 条历史旧名、3.9 万个区划中心点内置，开箱即可做地址标准化和区划级定位；
- **数据导入**：道路、小区、学校、地铁站、写字楼、商铺等公开数据选城市一键导入，自己的 Excel、CSV、GeoJSON 直接上传，服务不用停，见 [docs/import.md](docs/import.md)；
- 百万级 POI 下，单线程解析 0.08 ms、门牌 0.32 ms、POI 0.54 ms、逆地理 0.27 ms；
- 一个 Docker 镜像即可部署，私有化或离线环境把镜像和 `.db` 文件拷过去就能运行；
- 数据可在线维护：管理界面 `/admin`、管理 API、MCP 工具三种入口，单条修改立即生效并记入可重放的变更记录；
- 内置 API Key 鉴权（read / write / admin 三级角色 + 限流），agent 可通过 MCP（HTTP 或 stdio）查询和维护数据。

选型理由、与参考方案的差异和升级条件见 [docs/tech-selection.md](docs/tech-selection.md)；全部文档见 [docs/README.md](docs/README.md)。

[![CI](https://github.com/GeoVerseLabs/geoverse-cn-coding/actions/workflows/ci.yml/badge.svg)](https://github.com/GeoVerseLabs/geoverse-cn-coding/actions/workflows/ci.yml)

## 针对国内地址的处理

| 问题 | 例子 | 处理 |
|---|---|---|
| 层级省略、简称 | “广东深圳南山科技园”“海淀区中关村大街27号” | AC 自动机一次扫出全部候选，动态规划找“位置递增、层级递增、编码前缀一致”的最优链，按编码补全上级 |
| 同名区县 | 北京 / 长春“朝阳区” | 直辖市、省会先验打破平局，同时保留多种解释，由检索阶段按数据判定 |
| 旧名、撤并、县改区 | 崇文区、襄樊市、密云县 | 别名表 + 自动生成旧称 |
| 民族自治地方 | “黔东南苗族侗族自治州”→“黔东南” | 按民族名逐级剥离生成简称 |
| 特殊建制 | 东莞、中山（不设区）；济源、仙桃（省直辖） | 层级补全时特殊处理 |
| 路名里的地名 | “中山东路”“朝阳北路” | 简称后紧跟“路/街/东/北…”时不当行政区 |
| 中文数字 | “人民路三段十八号”“三号楼二单元” | 只在量词前转换，“二七区”“十堰市”不受影响 |
| 门牌写法 | “100弄5号”“甲13号”“93号院”“3-2-501” | 规则切分出 road / road_no / building / unit / room |
| 噪声 | 收件人、手机号、“麻烦送到…谢谢”“放菜鸟驿站” | 归一化剔除，删掉的片段在 `signals.removed` 里可查 |
| 坐标系 | WGS84 / GCJ-02 / BD-09 / CGCS2000 | 内部统一 WGS84，接口用 `coordsys` 参数，只在出入口转换 |

解析输出结构：`province / city / district / town / community / road / road_no / poi / building / unit / floor / room` + 各级 adcode。

### 口语化与非标准写法

繁体、行政区错别字（海定区）、城市别称（魔都）、简称俗称（北大、工体）、子位置（南广场、B出口）、省略写法（腾讯大厦）、方位描述（往东 500 米、XX 对面的 YY）、交叉口都有专门处理。每个结果带 `signals` 说明置信度来源；多地同名时给出 `alternatives`。业务确认过的写法可通过 `POST /v1/feedback` 回流，下次建库后直接命中。

在口语化评测集上，与没有这些处理时相比：高置信度且正确 80% → 93.3%，高置信度但错误 3 条 → 0 条，负样本（数据中没有的地点）拒绝率 85.7% → 100%。样本量小，用真实城市数据做的留出评测见 [docs/colloquial.md](docs/colloquial.md)。

## 架构

```mermaid
flowchart LR
  subgraph offline["离线建库"]
    A["区划 CSV + 别名"] --> B["cngeocoder build"]
    C["边界 GeoJSON"] --> B
    D["POI / 门牌 CSV、GeoJSON"] --> B
    E["道路 GeoJSON"] --> B
    B --> F[("geocoder.db<br/>admin、place<br/>FTS5、R-Tree")]
  end
  subgraph online["在线服务（单进程）"]
    Q1["正向请求"] --> P["归一化 + 行政区链 + 详细地址切分"]
    P --> G["候选：门牌精确/插值 → POI → 道路 → 区划中心"]
    G --> S["重打分 + 置信度"]
    S -->|"置信度不足"| T["天地图兜底<br/>配额 + 熔断"]
    Q2["逆向请求"] --> R["边界点落面 / 周边投票<br/>最近门牌、道路、POI"]
  end
  subgraph manage["数据维护"]
    U["管理界面 /admin<br/>管理 API"] --> M["DataManager<br/>写入 + 变更记录"]
    AG["agent（MCP）"] --> M
  end
  subgraph imports["数据导入"]
    S1["公开数据<br/>Overture / OSM、民政部口径区划"] --> J["导入任务<br/>在副本上写入"]
    S2["自己的文件<br/>Excel、CSV、GeoJSON"] --> J
  end
  F -.->|"只读 mmap"| G
  F -.->|"只读 mmap"| R
  M -->|"GEOCODER_EDITABLE=1"| F
  J -->|"整体替换，自动加载"| F
  F -.->|"build --keep 带走导入与在线编辑"| B
```

所有请求先过 API Key 鉴权（`auth.py`）：认证 → 角色授权 → 限流，调用方名称记入变更记录。

| 模块 | 职责 |
|---|---|
| `normalize.py` | 全角半角、噪声剔除、中文数字 |
| `colloquial.py` | 繁简转换、收寄件口语清洗、简称生成 |
| `admin.py` | 区划词典、简称/别名、AC 自动机、层级消歧 |
| `parser.py` | 详细地址切分（乡镇、社区、道路门牌、POI、楼栋单元室） |
| `tokenizer.py` | 中文 bigram、FTS5 查询表达式、名称相似度 |
| `store.py` | SQLite 访问层（FTS5 全文、R*Tree 空间、按路名取门牌） |
| `geocoder.py` | 正向：候选生成、门牌插值、交叉口、变体比对、同名歧义、历史确认、置信度、兜底 |
| `reverse.py` / `boundary.py` | 逆向：点落面、周边投票、最近道路、方位描述 |
| `coords.py` | WGS84 / GCJ-02 / BD-09 互转 |
| `fallback/tianditu.py` | 天地图兜底（配额、熔断） |
| `build.py` | 离线建库 ETL；`PlaceIndexer` 与在线编辑、导入共用 |
| `sources/` | 数据源目录；下载并清洗 Overture Maps、乡级区划更新；生成数据包 |
| `tabular.py` / `userdata.py` | 读取 Excel、CSV、JSON、GeoJSON，识别列名和坐标系；检查并导入用户的文件 |
| `dataset.py` / `importer.py` | 数据集的写入、更新、删除；在副本上写入后替换数据文件 |
| `jobs.py` / `imports.py` / `api_imports.py` | 后台导入任务、权限检查、HTTP 接口 |
| `edit.py` | 在线数据维护：要素与确认结果增删改、待审核队列、变更记录与重放 |
| `auth.py` | API Key 鉴权、角色、限流 |
| `mcp_server.py` | MCP 服务（Streamable HTTP + stdio） |
| `api.py` / `cli.py`、`cli_data.py` / `static/admin.html` | HTTP API、命令行、管理界面 |

## 数据管理、鉴权与 MCP

```bash
cngeocoder keygen --name ops --role admin                 # 输出 key 和配置条目
export GEOCODER_API_KEYS="ops:admin:sha256:<哈希>" GEOCODER_EDITABLE=1
make serve                                                # 浏览器打开 http://127.0.0.1:8000/admin
claude mcp add --transport http cngeocoder http://127.0.0.1:8000/mcp --header "Authorization: Bearer <key>"
```

| 文档 | 内容 |
|---|---|
| [docs/import.md](docs/import.md) | 一键导入公开数据、导入自己的文件、内网离线导入 |
| [docs/admin.md](docs/admin.md) | 管理界面、管理 API、写入规则、变更记录与重建 |
| [docs/auth.md](docs/auth.md) | 鉴权流程、角色、密钥配置、限流 |
| [docs/mcp.md](docs/mcp.md) | MCP 接入（HTTP / stdio）、工具列表、agent 维护约定 |

## 快速开始

### 本地运行

```bash
pip install -e ".[dev]"
make data          # 内置区划 + 示例 POI 建库 → var/geocoder.db
make test          # 553 个测试
make serve         # http://127.0.0.1:8000/docs
```

### 导入数据

内置数据只有行政区划和几十个示例地点。导入一个城市的公开数据约 1 分钟：

```bash
pip install pyarrow                                  # 只有下载公开数据需要；.[dev] 已包含
cngeocoder import --region 深圳市                     # 边界、道路、小区、学校、地铁站、写字楼、商铺
cngeocoder geocode "深圳南山科技园腾讯滨海大厦" --coordsys gcj02
```

导入自己的文件，先检查再写入：

```bash
cngeocoder import 门店.xlsx --dry-run                 # 列出识别到的列、坐标系和有问题的行
cngeocoder import 门店.xlsx --coordsys gcj02
cngeocoder datasets                                  # 已导入的数据集；datasets delete 名称 整体删除
```

正在运行的服务 2~3 秒内自动用上新数据。也可以在管理界面“数据导入”页、管理 API 或 MCP 里操作，见 [docs/import.md](docs/import.md)。

不建库也能先试解析：

```bash
cngeocoder parse "广东深圳南山科技园腾讯滨海大厦" "上海市徐汇区漕溪北路100弄5号301室"
```

### Docker

镜像发布在 Docker Hub，支持 linux/amd64（含海光、兆芯）和 linux/arm64（鲲鹏、飞腾）：

```bash
docker run -d -p 8000:8000 geoverse/cngeocoder:0.2.0
curl "http://127.0.0.1:8000/v1/geocode?address=北京朝阳望京SOHO T3 1201室&coordsys=gcj02"
```

| tag | 用途 |
|---|---|
| `0.2.0` | 固定版本，生产环境用这个 |
| `0.2` / `latest` | 0.2.x 的最新版 / 最新正式版 |
| `0.2.0-amd64`、`0.2.0-arm64` | 单架构，用于离线导出、不支持多架构清单的旧版 Docker |

国内网络拉不到 Docker Hub 时，换成 [Releases](https://github.com/GeoVerseLabs/geoverse-cn-coding/releases) 说明里的国内仓库地址，tag 相同；docker compose 用 `CNGEOCODER_IMAGE=<国内仓库地址> docker compose up -d`。

镜像内预建了一份“全国区划 + 示例 POI”的数据文件。已有建好的数据文件时挂载进去：

```bash
docker run -d -p 8000:8000 -v $PWD/var:/data -e GEOCODER_DB=/data/geocoder.db \
  -e WORKERS=4 -e TIANDITU_TK=<天地图 key> geoverse/cngeocoder:0.2.0
```

要在容器里导入、维护数据，把数据文件放到可写的数据卷上并设置 `GEOCODER_EDITABLE=1`，空的数据卷会自动放入内置数据，示例见 [docs/import.md](docs/import.md#5-docker)。0.2.0 及更早的镜像没有导入功能，请用之后的版本或从源码构建。

从源码构建用 `docker compose up -d --build` 或 `make docker`。国内构建可替换基础镜像和 pip 源，基础镜像保留 Dockerfile 里的 digest：

```bash
docker build \
  --build-arg BASE_IMAGE=<镜像加速地址>/library/python:3.12-slim-trixie@sha256:<与 Dockerfile 相同> \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  -t geoverse/cngeocoder:0.2.0 .
```

镜像的发布流程、tag 规则和国内仓库同步见 [docs/release.md](docs/release.md)。

## API

所有接口支持 `coordsys=wgs84|gcj02|bd09|cgcs2000`（默认 wgs84），交互文档在 `/docs`。

| 接口 | 说明 |
|---|---|
| `GET /v1/parse?address=&city=` | 地址结构化解析 |
| `GET /v1/geocode?address=&city=&coordsys=&focus=lng,lat&limit=&fallback=` | 正向地理编码；`city` 可传名称或区划编码，`focus` 为位置偏好 |
| `POST /v1/geocode/batch` | 批量正向，`{"items":[{"id":1,"address":"…","city":"…"}],"coordsys":"gcj02"}`，单次 ≤ 1000 |
| `GET /v1/reverse?location=lng,lat&coordsys=&radius=&poi_limit=` | 逆地理编码 |
| `POST /v1/reverse/batch` | 批量逆地理 |
| `GET /v1/convert?location=&from=&to=` | 坐标系转换 |
| `POST /v1/feedback` | 回传确认坐标 `{"address","location","coordsys","source"}`，下次建库用 `--memory` 导入（需配置 `GEOCODER_FEEDBACK_LOG`） |
| `GET /v1/meta` · `GET /health` | 数据版本、计数、缓存与兜底状态；健康检查 |
| `GET /v1/auth/whoami` | 当前密钥的名称与角色 |
| `/v1/admin/*` | 数据管理（admin 角色），见 [docs/admin.md](docs/admin.md) |
| `/v1/admin/sources` · `/v1/admin/imports/*` · `/v1/admin/datasets` | 数据源目录、导入任务、数据集（admin 角色），见 [docs/import.md](docs/import.md#7-api-和-mcp) |
| `GET /admin` | 数据管理界面 |
| `POST /mcp` | MCP 服务，见 [docs/mcp.md](docs/mcp.md) |

配置了 API Key 后，请求需带 `Authorization: Bearer <key>` 或 `X-API-Key: <key>`；`/health` 始终开放。每个接口所需的角色写在 OpenAPI 的 `x-required-role` 里；密钥还可以限定数据范围（如只维护北京）、禁止触发兜底、单独限流。见 [docs/auth.md](docs/auth.md)。

正向结果示例（示例数据，`coordsys=gcj02`）：

```json
{
  "status": "ok",
  "query": "北京朝阳望京SOHO T3 1201室",
  "results": [{
    "location": {"lng": 116.481053, "lat": 39.996311},
    "precision": "poi",
    "confidence": 0.968,
    "source": "local",
    "formatted_address": "北京市朝阳区阜通东大街6号望京SOHO-T3-1201室",
    "components": {"province": "北京市", "city": "北京市", "district": "朝阳区", "poi": "望京SOHO",
                   "building": "T3", "room": "1201室", "...": "..."},
    "adcode": {"province": "110000", "city": "110100", "district": "110105", "town": null},
    "matched": {"id": 6, "kind": "poi", "name": "望京SOHO", "road": "阜通东大街", "road_no": "6号"}
  }],
  "coordsys": "gcj02"
}
```

`precision` 取值：`door`（门牌）、`interpolated`（门牌插值）、`poi`、`road`、`community`、`town`、`district`、`city`、`province`。
`confidence` 综合了名称相似度、门牌是否命中、结果精度是否达到输入地址的精度；只给到区县的输入命中区县中心，置信度也是高的。

逆地理结果示例：

```json
{
  "formatted_address": "北京市朝阳区建国门外大街1号",
  "description": "中国国际贸易中心东北49米",
  "adcode": {"province": "110000", "city": "110100", "district": "110105", "town": null},
  "admin_source": "nearby",
  "road": {"name": "建国门外大街", "distance": 25.0},
  "pois": [{"name": "中国国际贸易中心", "distance": 48.7, "direction": "东北"}]
}
```

`admin_source`：`boundary`（边界点落面）、`boundary+nearby`（边界 + 周边要素细化到乡镇）、`nearby`（周边要素投票）、`centroid`（最近区县中心）。

## 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `GEOCODER_DB` | `var/geocoder.db` | 数据文件 |
| `WORKERS` | 2（容器内） | uvicorn worker 数，每个约 100 MB |
| `TIANDITU_TK` | 空 | 天地图 key，填写后开启兜底 |
| `TIANDITU_DAILY_QUOTA` | 10000 | 兜底每日配额 |
| `GEOCODER_MIN_CONFIDENCE` | 0.6 | 低于该置信度才考虑兜底 |
| `GEOCODER_REVIEW_LOG` | 空 | 兜底结果写入的待审核 JSONL |
| `GEOCODER_CACHE_SIZE` | 20000 | 进程内 LRU 缓存条数 |
| `GEOCODER_FEEDBACK_LOG` | 空 | `/v1/feedback` 写入的 JSONL，进入待审核队列，或建库时 `--memory` 导入 |
| `GEOCODER_EDITABLE` | 0 | 允许在线编辑和导入（需要数据文件及所在目录可写），见 [docs/admin.md](docs/admin.md) |
| `GEOCODER_IMPORT_MAX_MB` | 200 | 上传文件的大小上限（MB） |
| `GEOCODER_IMPORT_DIR` | 数据文件旁的 `imports` | 上传的文件和导入任务的状态放在哪里 |
| `GEOCODER_SEED_DB` | 空（镜像里为内置数据） | 数据文件不存在时先放入这一份，只在允许编辑的服务和命令行导入时生效 |
| `GEOCODER_API_KEYS` | 空 | API Key，`名称:角色:密钥`，逗号分隔；`cngeocoder keygen` 生成 |
| `GEOCODER_API_KEYS_FILE` | 空 | 密钥文件（JSON，可按密钥配限流） |
| `GEOCODER_ANONYMOUS_ROLE` | 无密钥 `write` / 有密钥 `none` | 未带密钥的请求的角色 |
| `GEOCODER_RATE_LIMIT` | 0 | 每个调用方每分钟请求上限，0 不限 |

鉴权的其余配置（`GEOCODER_ALLOW_QUERY_KEY`、`GEOCODER_PUBLIC_DOCS`、`GEOCODER_MCP_ORIGINS`）见 [docs/auth.md](docs/auth.md)。

## 数据

数据来源与许可见 [docs/data-sources.md](docs/data-sources.md)，接入、更新与发布流程见 [docs/data.md](docs/data.md)。仓库内置：

- `data/admin/`：
  - 全国四级区划 44,711 条：统计用区划代码 2023 版，加上国家地名信息库 2025 年新增的区县；
  - 历史旧名 995 条、人工别名和城市别称；
  - 区划中心点 38,961 个（源自 Overture/OSM，ODbL；覆盖地级 332/333、区县 2,951/2,983、乡镇 86%）；
- `data/sample/`：30 个知名地点、6 条道路，坐标为公开资料中的近似值（GCJ-02），**仅用于演示和测试**；
- `data/eval/`：评测集格式示例、口语化评测集。

内置数据用 `make sources` 重新生成。城市里的道路、地点、边界不内置，按需一键导入：

| 数据 | 来源 | 许可 | 深圳市实测 |
|---|---|---|---|
| 区县、乡镇边界 | Overture Maps / OpenStreetMap | ODbL 1.0 | 84 个 |
| 道路 | 同上 | ODbL 1.0 | 6,113 条 |
| 小区、学校、医院、公园、车站等 | 同上 | ODbL 1.0 | 17,664 个 |
| 有名称的楼宇 | 同上 | ODbL 1.0 | 4,357 个 |
| 商业与服务地点 | Overture Maps places | CDLA-Permissive-2.0 / Apache-2.0 | 2,983 个 |
| 乡镇、街道更新到民政部现行口径（可选，不分地区） | 中国行政区划数据集（持续更新版） | CC BY 4.0 | 全国新增 632、更名 692 |

公开数据没有门牌。门牌级效果取决于自有数据（订单地址 + 签收坐标、司机打点等），这一点与参考方案的判断一致：效果主要取决于数据，其次才是算法。

## 性能

`scripts/bench.py` 生成随机 POI/门牌（三分之一为纯门牌点）后建库压测，单线程、不走缓存，开发容器实测：

| 数据量 | 建库 | 数据文件 | 服务加载 | 地址解析 | 正向·POI | 正向·门牌 | 逆地理 |
|---|---|---|---|---|---|---|---|
| 20 万 | 15 s | 49 MB | 0.32 s | 0.08 ms | 0.36 ms | 0.26 ms | 0.13 ms |
| 100 万 | 79 s | 232 MB | 0.32 s | 0.08 ms | 0.54 ms（P95 1.2） | 0.32 ms（P95 0.57） | 0.27 ms（P95 0.49） |

百万级时进程内存峰值约 120 MB（含建库过程）。在线服务无网络往返，吞吐随 worker 数（CPU 核数）线性增加。合成数据的名称是随机拼的，命中率（99.7%）只说明检索链路正确，不代表真实地址的准确率；真实准确率请用业务金标准集评测：

```bash
cngeocoder --db var/geocoder.db eval data/eval/gold.csv --min-district-acc 0.95 --max-p90 500
```

## 目录

```
src/cngeocoder/   服务代码
data/admin/       区划词典、历史旧名、别名、中心点（出处见 data/README.md）
data/sample/      示例 POI / 道路
data/eval/        评测集示例
docs/             技术选型、数据源、数据导入、建库、口语化处理、部署运维、数据管理、鉴权、MCP
.github/          CI、PR 与 Issue 模板、Dependabot
scripts/bench.py  性能基准
scripts/sources/  内置数据的生成脚本（历史旧名、中心点）
tests/            单元与接口测试（合成数据）
```

## 已知限制与后续计划

- 内置的乡级区划是统计局 2023 版（县级以上已更新到 2025）。更新到民政部现行口径要执行一次 `cngeocoder import --sources divisions`，乡级编码会随之改变，所以不默认替换；
- 未内置行政区边界和真实地点：边界有合规要求，一键导入的边界只建议内部判定用；没有许可清晰的全国门牌数据，门牌要靠自有数据；
- 一键导入不含港澳台；公开数据里大陆商铺的覆盖率低于商业地图；
- 不做输入联想和拼音检索，需要时单独加 suggest 服务；
- 规则解析对口语化、错别字地址召回有限，可按评测集难例接入 MGeo 做结构化与重排；
- 同一时间只能有一个导入任务，导入时先复制数据文件，需要约一倍的临时空间；数据超过数千万条时，按选型文档升级存储层；
- 鉴权是进程内的 API Key + 限流，限流在各 worker 内独立计数；需要 OAuth、集中限流时放在网关之后。

## 参与开发

开发环境、分支与提交规范、PR 检查项和数据贡献规则见 [CONTRIBUTING.md](CONTRIBUTING.md)；部署与运维见 [docs/deployment.md](docs/deployment.md)；版本变化见 [CHANGELOG.md](CHANGELOG.md)。

## 数据来源与许可

代码按 [Apache License 2.0](LICENSE) 许可；数据文件按各自来源的许可（见 [NOTICE](NOTICE) 与 [data/README.md](data/README.md)）。


- 区划代码：[modood/Administrative-divisions-of-China](https://github.com/modood/Administrative-divisions-of-China)（WTFPL），原始数据来自国家统计局统计用区划代码；
- 县级以上区划更新与历史旧名：[yescallop/areacodes](https://github.com/yescallop/areacodes)（CC0），原始数据来自国家地名信息库、民政部；
- 区划中心点：© OpenStreetMap contributors, Overture Maps Foundation（ODbL 1.0）；
- 一键导入的数据不随仓库分发，许可见上文“数据”一节，对外提供服务时按 [docs/data-sources.md](docs/data-sources.md) 第 9 节署名；
- 坐标转换算法为业界公开的 GCJ-02 / BD-09 近似算法；
- 不包含、也不应导入抓取自商业图商的数据。
