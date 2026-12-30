# 数据接入与更新

数据有两种写入方式，写进的是同一个 SQLite 文件（默认 `var/geocoder.db`）：

| 方式 | 适合 | 说明 |
|---|---|---|
| **导入** `cngeocoder import` | 日常增加、更新数据 | 一键下载公开数据，或导入自己的 Excel、CSV、GeoJSON；服务不用停。见 [import.md](import.md) |
| **建库** `cngeocoder build` | 升级内置数据、更换表结构、流水线批量产出 | 从一组输入文件生成全新的数据文件，本文说明 |

单条修正可以在线完成（见 [admin.md](admin.md)）。各类数据的来源、许可与选用理由见 [data-sources.md](data-sources.md)。

```bash
cngeocoder build \
  --admin-dir data/admin \                 # 行政区划、别名、中心点（已内置，自动加载）
  --boundaries bounds/district.geojson \   # 行政区边界，可多个
  --centroids  bounds/centroids.csv \      # 额外的中心点，覆盖内置值
  --places     poi/orders.csv poi/osm_points.geojson \
  --roads      roads/roads.geojson \
  --coordsys   wgs84 \                     # 输入坐标系，行内 coordsys 列优先
  --keep       /data/geocoder.db \         # 带上旧数据文件里导入的数据集、在线编辑、确认结果
  --out var/geocoder.next.db
```

`--keep` 不写路径时取 `--out` 原来的文件。没有加 `--keep` 而旧文件里有导入的数据或在线编辑时，旧文件会备份成 `<输出文件>.bak`。

## 1. 行政区划

内置 `data/admin/`：省、市、区县、乡镇四级共 44,711 条，来自统计用区划代码 2023 版（截至 2023-06-30）的社区整理版 [modood/Administrative-divisions-of-China](https://github.com/modood/Administrative-divisions-of-China)（WTFPL）和国家地名信息库 2025 年新增的区县。统计局自 2024 年起不再公开具体代码，乡镇、街道更新到民政部现行口径用 `cngeocoder import --sources divisions`（见 [import.md](import.md) 第 1.2 节）。

| 文件 | 字段 |
|---|---|
| `provinces.csv` | `code,name` |
| `cities.csv` | `code,name,provinceCode` |
| `areas.csv` | `code,name,cityCode,provinceCode` |
| `streets.csv` | `code,name,areaCode,provinceCode,cityCode` |
| `extra.csv` | `code,name,level,parent,source`（2023 版之后新增的现行区划、港澳台；脚本生成） |
| `history_aliases.csv` | `alias,code,old_code,changed_year`（995 条历史旧名；脚本生成） |
| `aliases.csv` | `alias,code,note`（人工维护的别名、口语简称） |
| `nicknames.csv` | `alias,code,note`（城市别称，如魔都、羊城） |
| `centroids.csv` | `adcode,name,lng,lat,coordsys,method`（38,961 个区划中心点，ODbL；脚本生成） |

`extra.csv` 和 `history_aliases.csv` 由 `scripts/sources/areacodes.py` 从 yescallop/areacodes（CC0）生成，县级以上区划因此更新到 2025 年，崇文区、萧山市这类旧名也能解析。`centroids.csv` 由 `scripts/sources/centroids.py` 从 Overture Maps 生成，让只到区县或乡镇的地址也有坐标。人工别名写在 `aliases.csv`；“县改区”“县级市改区”的旧称程序会自动生成。

## 2. 行政区边界（逆地理用）

GeoJSON FeatureCollection，属性里需要区划编码字段（`adcode` / `code` / `gb` / `区划代码`，6、9 或 12 位均可），几何为 Polygon / MultiPolygon。

- 一键导入：`cngeocoder import --region 深圳市 --sources boundaries`，来自 Overture（OSM），仅限内部判定使用；
- 法定来源：天地图行政区划服务（lbs.tianditu.gov.cn），CGCS2000 坐标，建库时加 `--boundaries`，或转成 GeoJSON 后用 `cngeocoder import` 导入；
- 有边界时，逆地理用点落面判定行政区，建库、导入时也会给没有编码的要素自动补编码；
- 建库默认按 0.0001°（约 10 米）简化边界，`--simplify 0` 关闭；
- 没有边界也能运行：逆地理退化为“周边要素投票 → 最近区县中心点”，结果里 `admin_source` 会标明来源。

边界数据对外展示涉及审图，使用前请确认合规。

## 3. POI / 门牌

建库的输入为 CSV 或 GeoJSON 点要素，字段名兼容英文、中文表头和 OSM 标签（`cngeocoder import` 认的列名更多，还支持 Excel 和自定义对应关系）：

| 含义 | 可用字段名 | 说明 |
|---|---|---|
| 名称 | `name` / `名称` | 纯门牌点可留空 |
| 别名 | `alias` / `别名` | `|` 分隔，如 `北大|北京大学`，参与检索 |
| 类型 | `kind` / `type` | `poi` 或 `address`，缺省时有名称为 poi |
| 地址 | `address` / `地址` | 完整地址，没给编码/路名时用它解析 |
| 省市区 | `province` `city` `district` | 可选，拼在地址前一起解析 |
| 路名 | `road` / `street` / `addr:street` | |
| 门牌 | `road_no` / `housenumber` / `addr:housenumber` | “18号”“甲13号”“100弄” |
| 区划编码 | `adcode` / `code` | 有则直接用，最可靠 |
| 坐标 | `lng`/`lon`/`x`，`lat`/`y` | GeoJSON 取几何 |
| 坐标系 | `coordsys` | `wgs84` / `gcj02` / `bd09` / `cgcs2000` |
| 热度 | `weight` | 同名候选时的排序加分 |
| 标识 | `uid` | 可选，要素的稳定标识；没有时按“来源文件 + 内容”生成。在线编辑与重放按 uid 定位 |

所属行政区的确定顺序：显式 `adcode` → 解析地址文本 → 边界点落面（文本与坐标冲突时以坐标为准）。

价值最高的是自有业务数据：订单地址 + 签收坐标、司机打点、人工标注。建议按“地址文本 + 坐标”导出，交给建库或导入流程解析和去噪。

## 4. 道路

GeoJSON LineString / MultiLineString，属性 `name`（必填）、`adcode`（可选，没有时用边界补）。道路用于“只到路名”的正向结果和逆地理的最近道路。城市道路可以一键导入：`cngeocoder import --region 深圳市 --sources roads`。

## 5. 兜底结果回流

配置 `TIANDITU_TK` 后，本地置信度低于 `GEOCODER_MIN_CONFIDENCE`（默认 0.6）且请求比本地结果更精细时调用天地图。设置 `GEOCODER_REVIEW_LOG` 后，每条兜底结果写一行 JSONL：

```json
{"address": "…", "lng": 116.4, "lat": 39.9, "precision": "poi", "source": "tianditu", "adcode": "110105"}
```

开启在线编辑时，这些结果进入管理界面的待审核队列，通过后直接写入确认结果；也可以把审核通过的记录整理成 CSV（`address,lng,lat,adcode`）用 `cngeocoder import` 导入。本地命中率会随业务持续提高。

### 历史确认结果

签收坐标、人工核验等“这个写法确认在哪”的记录，用 `--memory` 导入，口语化写法再来时直接命中：

```bash
cngeocoder build ... --memory var/feedback.jsonl data/confirmed.csv      # 建库时一起导入
cngeocoder import data/confirmed.csv --kind memory --coordsys gcj02      # 或者直接导入正在使用的数据文件
```

- CSV 字段 `address,lng,lat[,coordsys,count]`；JSONL 为 `/v1/feedback` 的输出格式；
- 同一写法多次确认取中位点，离散度超过 300 m 的不采用。规则详见 [colloquial.md](colloquial.md) 第 3 节；
- 入库前去掉收件人、电话等个人信息，只保留地址文本和坐标。

## 6. 发布流程

1. 建到新文件：`cngeocoder build ... --keep /data/geocoder.db --out var/geocoder.next.db`（写临时文件，完成后原子改名）；
2. 跑评测卡口：`cngeocoder --db var/geocoder.next.db eval data/eval/gold.csv --min-district-acc 0.95 --max-p90 500`；
3. 通过后替换线上文件（`mv geocoder.next.db /data/geocoder.db`）。服务发现文件被替换后在后台加载，2~3 秒内切换到新数据，正在处理的请求不受影响，不需要重启。

第 3 步要用 `mv` 整体替换，不要用 `cp` 覆盖正在使用的文件。

## 7. 金标准评测集

`data/eval/gold_sample.csv` 只是格式示例（坐标取自示例数据，指标必然很高）。生产评测集建议从真实业务抽样 1,000 条以上，按城市、地址类型（门牌 / POI / 农村地址）分层，坐标来自人工核验或签收点，字段：

```
address,city,expect_adcode,expect_lng,expect_lat,coordsys
```
