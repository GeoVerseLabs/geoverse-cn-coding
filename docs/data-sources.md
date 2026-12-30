# 数据源说明

本文说明服务能用哪些数据、从哪里来、能否再分发、坐标系与时效如何，以及评估过哪些来源、为什么没有采用。导入的操作步骤见 [import.md](import.md)，建库的输入格式见 [data.md](data.md)。

文中“实测”数字来自本仓库的脚本和命令，运行日期为 2026-12-30，Overture 版本 2026-12-16.0。

## 1. 总览

| 数据 | 来源 | 许可 | 坐标系 | 怎么用 |
|---|---|---|---|---|
| 省、市、县、乡四级区划（2023） | 国家统计局，经 modood/Administrative-divisions-of-China 整理 | WTFPL | — | **已内置** |
| 县级以上区划更新、历史旧名 | 国家地名信息库、民政部，经 yescallop/areacodes 整理 | CC0 1.0 | — | **已内置** |
| 行政区中心点 | Overture Maps divisions（源自 OpenStreetMap） | ODbL 1.0 | WGS84 | **已内置** |
| 乡级区划更新（民政部现行口径） | 中国行政区划数据集（持续更新版） | CC BY 4.0 | — | **一键导入** `divisions` |
| 区县、乡镇边界 | Overture Maps divisions | ODbL 1.0 | WGS84 | **一键导入** `boundaries` |
| 道路 | Overture Maps transportation（OpenStreetMap） | ODbL 1.0 | WGS84 | **一键导入** `roads` |
| 小区、学校、地铁站等公共设施 | Overture Maps base（OpenStreetMap） | ODbL 1.0 | WGS84 | **一键导入** `landmarks` |
| 有名称的楼宇 | Overture Maps buildings（OpenStreetMap） | ODbL 1.0 | WGS84 | **一键导入** `buildings` |
| 商业与服务地点 | Overture Maps places（Meta、Foursquare、Microsoft） | CDLA-Permissive-2.0 / Apache-2.0 | 多数 WGS84 | **一键导入** `pois` |
| 门牌、门店、签收坐标 | 自有业务数据 | 自有 | 视来源 | **文件导入** |
| 法定来源的边界、1:100 万基础地理数据 | 天地图、全国地理信息资源目录服务系统 | 平台条款 | CGCS2000 | 申请后**文件导入** |
| 学校、医院、标准地址等名录 | 各地政府公共数据开放平台 | 平台条款 | 视平台 | 下载后**文件导入** |
| OpenStreetMap 原始数据 | Geofabrik 分省下载 | ODbL 1.0 | WGS84 | 转换后**文件导入** |
| 在线兜底 | 天地图地理编码 | 平台条款 | CGCS2000 | 配置 `TIANDITU_TK` |

`cngeocoder sources` 和管理界面“数据导入”页列出同样的目录。

还缺的数据：**没有许可清晰、可批量获取的全国门牌数据**，门牌级精度只能靠自有数据积累；大陆商铺的公开数据覆盖率低于商业地图。

## 2. 选源原则

1. **许可清晰、可再分发**：内置和一键导入的数据必须是公共领域或开放许可（CC0、CC BY、WTFPL、ODbL、CDLA 等），并保留来源和署名。
2. **官方优先，开放数据补充**：区划代码以民政部、国家地名信息库为准；坐标、道路等官方不提供批量开放数据的部分，用 OpenStreetMap 和 Overture Maps 补充。
3. **不使用商业图商数据**：不抓取、不转存高德、百度、腾讯等地图服务的数据（含其 API 返回结果的批量缓存），也不使用由它们派生的“开源”数据包。
4. **坐标系明确**：每份数据标注坐标系，入库统一转 WGS84（见 `coords.py`）。坐标系判断不了的数据不收。
5. **可复现、可验证**：内置数据由 `scripts/sources/` 下的脚本生成，一键导入由 `cngeocoder` 命令完成，都记录源版本；生成后做交叉校验。

## 3. 行政区划代码

### 3.1 统计用区划代码 2023（乡级基线）

- **文件**：`data/admin/provinces.csv`、`cities.csv`、`areas.csv`、`streets.csv`（省 31、地 342、县 2,978、乡 41,352 条）。
- **出处**：国家统计局《统计用区划代码和城乡划分代码》2023 版（截至 2023-06-30），社区整理版 [modood/Administrative-divisions-of-China](https://github.com/modood/Administrative-divisions-of-China)，WTFPL 许可。
- **时效**：该项目说明，国家统计局自 2024 年 10 月起继续公开编制规则，但不再公开具体代码，因此 2023 版是可获得的最后一版乡级全量数据。
- **特点**：除正式行政区外，还含 124 个统计局为开发区、管理区单编的县级代码（编码第 5 位为 7，如 320576 苏州工业园区）。地址里常直接写开发区名称，所以保留。
- **已知问题**：少数乡镇名称带了区县前缀（如“济源市沁园街道”），加载时自动去掉。

### 3.2 县级以上区划代码 2025 更新

- **文件**：`data/admin/extra.csv`（8 条）。
- **出处**：[yescallop/areacodes](https://github.com/yescallop/areacodes)，CC0 1.0。该项目收录 1981–2025 年县级以上区划代码 6,824 条记录及新旧代码对应关系，数据取自国家地名信息库 2025 年行政区划代码、民政部历年《中华人民共和国县级以上行政区划代码》和《县级以上行政区划变更情况》。
- **补充内容**：统计用 2023 版之后新设或缺漏的现行区划：三沙市西沙区、南沙区（2020），新疆和田地区和康县、和安县（2024），重庆市两江新区（2025）；以及按 GB/T 2260 补充的台湾省、香港特别行政区、澳门特别行政区省级代码。
- **生成**：`python scripts/sources/areacodes.py`。

### 3.3 区划历史旧名

- **文件**：`data/admin/history_aliases.csv`（995 条，覆盖 989 个历史名称）。
- **出处**：同 3.2。脚本沿“变更 / 撤销 → 新代码”链条追到现行代码。同一代码在不同年份可能指代不同区域，追溯时按年份取对应记录。
- **用途**：解析使用旧名的地址，如“崇文区”→110101 东城区、“萧山市”→330109 萧山区、“万县市”→500101 万州区、“海门市”→320614 海门区。
- **过滤规则**：
  - 与任何现行名称同名的旧名不收（现行名优先，如“巢湖市”）；
  - “郊区”“城区”“矿区”等泛称不收；
  - 指向超过 3 个现行区域的名称不收。
- **权重**：匹配权重低于现行全称和人工别名（`aliases.csv`），只在没有更好解释时生效。

### 3.4 乡级区划更新到民政部口径（一键导入 `divisions`）

- **出处**：[nbsetsail/real-china-division](https://github.com/nbsetsail/real-china-division)（中国行政区划数据集，持续更新版），CC BY 4.0，实测版本 0.4.0（2026-09-19）。整理自民政部地名信息库，含 1980 年以来的变更事件。
- **为什么不直接替换内置名录**：两份名录的乡级编码大量错位（同一编码常常是相邻的两个街道），直接换会让已经存了统计局编码的业务系统对不上，所以做成可选的更新，由使用方决定。
- **更新规则**：按“所属区县 + 名称”对应，不按编码；镇改街道、个别字不同的识别为更名，旧名保留为别名；统计局单编的开发区、农场等民政部名录里没有的保留，同时按民政部名录在正式区县下加上同名街道。库里已有的要素、边界、确认结果、变更记录跟着换编码。
- **实测**：共 45,285 条，新增 632、更名 692、换编码 10,079、保留 3,390、移除 60；新设岑岭县、草湖市，重庆江北区、渝北区并入两江新区。下载约 1 秒，写入约 2 秒。
- **交叉核对**：与另一份独立整理的 [zzycjcg/cn-division-snapshots](https://github.com/zzycjcg/cn-division-snapshots)（国家地名信息库 2025-12-31 快照）比对，两边共有的 38,526 个乡级编码中 38,519 个名称相同。该项目声明数据受原始来源的版权声明约束，所以只用于核对，不引入。
- **已知缺口**：上游没有收录东莞、中山、儋州等不设区的市和新疆兵团城市的乡镇，这些保留内置名录里的（东莞、中山的编码与国家地名信息库一致）。

### 3.5 官方渠道与更新机制

- 《行政区划代码管理办法》（民政部令第 79 号，2025-09-01 起施行）规定：省级、地级、县级代码由国务院民政部门确定；乡级代码由省级民政部门确定，每年 1 月和 7 月发布。
- 官方查询入口：国家地名信息库（dmfw.mca.gov.cn）、全国行政区划信息查询平台（xzqh.mca.gov.cn）。开发环境访问不到这两个站点，没有核实它们是否提供批量下载。

## 4. 行政区中心点

- **文件**：`data/admin/centroids.csv`（38,961 条，WGS84）。建库时自动加载，用于：
  - “北京市海淀区”这类只到区划的地址返回坐标；
  - 没有边界数据时，逆地理用最近区县中心点兜底；
  - 一键导入时辅助对应乡镇边界。
- **出处**：[Overture Maps Foundation](https://overturemaps.org/) divisions 主题 2026-12-16.0。该主题的中国数据主要来自 OpenStreetMap，按 ODbL 1.0 许可。
- **生成方法**（`python scripts/sources/centroids.py`，下载约 120 MB，用时约 25 秒）：
  1. 省级用 ISO 3166-2 代码对应 GB 代码；地级、县级在同一省内按中文名称匹配，同名时用上级名称区分；乡级在所属区县范围内按名称匹配，镇、乡、街道、地区办事处的不同写法视为同一处。
  2. 坐标优先取区划**驻地**，没有驻地时取区划标注点。北京市人民政府 2019 年迁至通州，“北京市”按惯例取市中心标注点。
  3. 统计局单编的开发区没有对应的区划点，取下属乡镇、街道中位置居中的一个。
  4. 子级距上级中心过远的剔除。
  5. 已撤并、新版本里没有的乡镇沿用上一版的位置（内置名录里还有它们）。
- **覆盖率（实测）**：

  | 层级 | 有中心点 | 说明 |
  |---|---|---|
  | 省级 | 31 / 34 | 港澳台在 Overture 中不归入 CN |
  | 地级 | 332 / 333 | 缺三沙市 |
  | 县级 | 2,951 / 2,983 | 其中开发区 100 / 124。其余缺 8 个：金门县、南海诸岛相关和重庆江北区、渝北区 |
  | 乡级 | 35,647 / 41,352（86%） | 没对上的多为农场、林场、开发区内设单位 |

- **许可义务**：本文件是 ODbL 派生数据库，单独成文件并在文件头注明许可和署名。再分发时须保持 ODbL，对外提供服务时须标注 OpenStreetMap 署名。这些义务只约束该数据文件，不影响仓库代码的许可。

## 5. 一键导入的开放地图数据

都取自 [Overture Maps](https://overturemaps.org/) 的公开 S3 桶：每月发布一版，匿名可读，按地区只下载需要的部分（一个城市几十到两百 MB），不需要下载全量。上游只保留最近两版，所以默认取最新版。

### 5.1 各主题的内容与处理

| 数据源 | 内容 | 主要处理 |
|---|---|---|
| `boundaries` | 区县面，以及乡镇、街道面 | 按上下级和名称对应到区划编码，对不上的不收 |
| `roads` | 有名称的机动车道路和步行街 | 同一区县内同名、首尾相接或相距 400 米以内的路段合成一条 |
| `landmarks` | 小区、学校、医院、公园、商场、园区、寺庙、桥梁、车站、湖泊、山峰 | 同名且相距很近的（公交站的两个方向、学校的几块用地）合并 |
| `buildings` | 有名称的写字楼、酒店、住宅楼 | “云帆花园 7 号楼”归到“云帆花园”，同一小区的多栋楼合成一个点 |
| `pois` | 餐饮、酒店、商铺、公司、门诊 | 只取可信度 0.6 以上、有中文名的；按来源转换坐标系（第 5.2 节） |

所有名称都经过同一套清洗：去掉外文对照，繁体转简体，去掉离开上下文就没有意义的名称（“9 号楼”“北门”“食堂”）；**军事设施、电力和油气设施不收**。

同一地点在几份数据里都有时只写入一次，保留的优先顺序是 自有数据、地标、楼宇、商业地点。商业数据里与地标同名、只有个别一两条标在远处的，视为标错了位置，也不写入。

### 5.2 坐标系核实

商业地点由多家公司提供，坐标系不一致。用上海、广州、成都、武汉、杭州、西安六城的 OpenStreetMap 同名地点逐条比对（中位距离）：

| 提供方 | 样本 | 视为 WGS84 | 视为 GCJ-02 | 结论 |
|---|---|---|---|---|
| Meta | 1,135 | **95 米** | 493 米 | WGS84 |
| Foursquare | 462 | **90 米** | 484 米 | WGS84 |
| Microsoft | 19 | 495 米 | **43 米** | GCJ-02，导入时转换 |
| AllThePlaces | 5 | 900 米 | 859 米 | 各品牌不一致，无法判断，**不收** |

商业地点的位置误差中位数约 90 米，明显大于道路和地标，所以优先级最低。

### 5.3 导入量（实测）

| 城市 | 用时 | 边界 | 道路 | 地标 | 楼宇 | 商业地点 | 数据文件 |
|---|---|---|---|---|---|---|---|
| 深圳市 | 38 秒 | 84 | 6,113 | 17,664 | 4,357 | 2,983 | 3.4 → 17 MB |

### 5.4 边界的使用限制

`boundaries` 是民间绘制的，与法定界线有出入，**只用于判断坐标属于哪个行政区**，不要对外展示或提供下载。正式场景应换成法定来源的边界（第 6.1 节）。因此边界不内置在仓库和镜像里，由使用方自行导入。

## 6. 需要自行获取后导入的数据

### 6.1 法定来源的边界和基础地理数据

| 来源 | 说明 |
|---|---|
| 天地图行政区划服务（lbs.tianditu.gov.cn） | 国家地理信息公共服务平台，CGCS2000，需申请 key，按服务条款使用 |
| 全国地理信息资源目录服务系统（www.webmap.cn） | 国家基础地理信息中心运维，提供 1:100 万公众版基础地理信息数据（含县级行政区、居民地、道路等），注册后下载 |

转成 GeoJSON 后导入：`cngeocoder import 区县.geojson --kind boundaries --coordsys cgcs2000`。属性里需要区划编码（`adcode`、`gb`、`区划代码` 等）或名称。开发环境访问不到这两个站点，图层、字段与使用条件以下载说明为准。

### 6.2 自有业务数据

**对命中率帮助最大**：订单地址 + 签收坐标、门店网点、司机打点、人工标注。入库前须去除收件人、电话等个人信息（《个人信息保护法》），只保留“地址文本 + 坐标”。

天地图兜底结果可以写入待审核队列，确认后写入本地（见 [data.md](data.md) 第 5 节），需遵守天地图服务条款中关于数据存储的约定。

### 6.3 政府公共数据开放平台

北京、上海、深圳、浙江等平台发布学校、医院、养老机构、停车场、公交站等名录，部分带坐标。各平台条款和坐标系不同，通常要求注册并注明来源；使用前逐个确认。只有地址、没有坐标的名录要先补坐标。

### 6.4 OpenStreetMap 原始数据

一键导入的数据大部分就来自 OpenStreetMap，每月更新一次。需要当天的数据，或者想自己决定取哪些类别时，从 Geofabrik 下载分省数据，用 [osmium-tool](https://osmcode.org/osmium-tool/) 转成 GeoJSON：

```bash
osmium tags-filter guangdong-latest.osm.pbf n/addr:housenumber n/name -o pts.osm.pbf
osmium export pts.osm.pbf --geometry-types=point -o osm_points.geojson
cngeocoder import osm_points.geojson --kind places --coordsys wgs84
```

## 7. 在线兜底服务

- **天地图地理编码**（`TIANDITU_TK`）：坐标为 CGCS2000，与 WGS84 按同一坐标系处理；每日配额和并发上限以账户类型和控制台为准，代码内置配额计数和熔断；只在本地结果置信度不足时调用。
- **商用 API**（高德、百度、腾讯）：只能按合同使用。返回 GCJ-02 / BD-09 坐标，且服务条款一般限制结果的缓存和转存，不能拿来批量建库。

## 8. 评估过、没有采用的来源

| 来源 | 原因 |
|---|---|
| DataV.GeoAtlas、Vonng/adcode 围栏、AreaCity-JsSpider-StatsGov | 边界或坐标源自高德等商业图商（原则 3） |
| 来源不明的“全国 POI 数据包”“乡镇点位数据” | 权属不明 |
| Overture addresses | 没有中国大陆的门牌 |
| AllThePlaces | 大陆范围内坐标系按品牌各不相同，无法统一转换 |
| Foursquare OS Places（单独下载） | 已包含在 Overture places 里 |
| geoBoundaries、Natural Earth | 名称为拼音，国界表示不符合我国标准 |
| GeoNames | 中国大陆以拼音为主，开发环境访问不到，没有实测 |
| 邮政编码数据集 | 开源的几份来源不明或多年未更新 |

## 9. 许可与署名

| 许可 | 涉及数据 | 义务 |
|---|---|---|
| CC0 1.0 / WTFPL | 区划代码、历史旧名 | 无强制义务，仍建议注明来源 |
| CC BY 4.0 | `divisions` 乡级区划更新 | 署名“数据来源：中国行政区划数据集（持续更新版）· https://github.com/nbsetsail/real-china-division” |
| ODbL 1.0 | 区划中心点；一键导入的边界、道路、地标、楼宇 | 对外提供服务时署名“© OpenStreetMap contributors, Overture Maps Foundation”；再分发派生数据库须保持 ODbL；与其他数据合并形成派生数据库时，该数据库同样受 ODbL 约束 |
| CDLA-Permissive-2.0 / Apache-2.0 | 一键导入的商业地点（Meta、Microsoft / Foursquare） | 再分发时附许可文本与署名 |

每个数据集的许可和署名随数据一起保存，`cngeocoder datasets`、管理界面“已有数据”和 `GET /v1/admin/datasets` 都能查到。建议在产品“关于”页加上：“地址数据部分来自国家地名信息库、OpenStreetMap 贡献者（ODbL）和 Overture Maps Foundation”。

把自有数据和 ODbL 数据合在一个文件里**对外分发数据文件**时，整个文件受 ODbL 约束；只在内部使用，或者只对外提供查询结果时，不需要公开自有数据。具体以法务意见为准。

## 10. 合规要点

以下是工程上需要注意的事项，具体以法务意见为准：

1. **地图展示**：对外公开展示地图须使用经审核的底图并标注审图号；本服务只输出坐标和文本，不提供底图。
2. **边界数据**：未经审核的边界（含 OSM 派生边界）只做内部点落面判定，不对外展示、不对外提供下载。
3. **坐标对外提供**：面向公众的地图类应用在国内通常使用 GCJ-02 坐标，可用接口的 `coordsys=gcj02` 参数输出。对外提供坐标服务的形态需法务确认。
4. **敏感设施**：一键导入已去掉军事、电力、油气设施；导入自有数据时同样不要包含。
5. **个人信息**：业务地址数据含个人信息，导入前去标识化，日志不保留原始收件信息。
6. **数据出境**：测绘地理信息数据和规模化的位置数据出境受限。海外部署或海外团队访问国内数据前，需要评估。

## 11. 内置数据清单

| 文件 | 内容 | 来源 | 许可 | 生成方式 |
|---|---|---|---|---|
| `data/admin/provinces.csv` 等 4 个 | 省、地、县、乡四级区划代码（2023） | 国家统计局 → modood | WTFPL | 下载 |
| `data/admin/extra.csv` | 2023 版之后新增的现行区划、港澳台省级 | 国家地名信息库 → yescallop/areacodes；GB/T 2260 | CC0 1.0 | `scripts/sources/areacodes.py` |
| `data/admin/history_aliases.csv` | 区划历史旧名 → 现行代码 | 民政部 → yescallop/areacodes | CC0 1.0 | `scripts/sources/areacodes.py` |
| `data/admin/aliases.csv` | 人工维护的别名（口语简称、撤地设市等） | 依据民政部公开的区划变更 | 随仓库 | 人工 |
| `data/admin/nicknames.csv` | 城市口语别称（魔都、羊城等） | 人工整理 | 随仓库 | 人工 |
| `data/admin/centroids.csv` | 省、地、县、乡中心点 38,961 个 | Overture Maps divisions 2026-12-16.0（OSM） | **ODbL 1.0** | `scripts/sources/centroids.py` |
| `data/sample/places.csv` | 30 个知名地点 | 公开资料中的近似坐标（GCJ-02） | 随仓库 | 人工，仅演示 |
| `data/sample/roads.geojson` | 6 条道路的近似折线 | 人工绘制 | 随仓库 | 人工，仅演示 |
| `data/eval/gold_sample.csv`、`colloquial_sample.csv` | 评测集示例 | 取自示例数据 | 随仓库 | 人工 |

每份生成文件的文件头都写明了来源、许可和生成脚本；`data/README.md` 有同样的清单。

## 12. 更新节奏

| 数据 | 上游节奏 | 建议做法 |
|---|---|---|
| 县级以上区划代码、历史旧名 | 民政部年度发布；areacodes 跟进 | 每年初重跑 `areacodes.py`，变更时补 `aliases.csv` |
| 乡级区划 | 省级民政部门每年 1 月、7 月发布；数据集跟进 | 每年 2 月、8 月执行 `cngeocoder import --sources divisions` |
| 区划中心点 | Overture 每月发布 | 每季度重跑 `centroids.py`，核对 `var/sources/centroids_report.csv` |
| 边界、道路、地点 | Overture 每月发布 | 按业务城市每季度执行一次 `cngeocoder import --region …` |
| 业务 POI / 门牌 | 持续 | 每天或每周导出后 `cngeocoder import`，同名数据集即更新 |

## 13. 参考

- [yescallop/areacodes](https://github.com/yescallop/areacodes)：县级以上区划代码 1981–2025，CC0
- [modood/Administrative-divisions-of-China](https://github.com/modood/Administrative-divisions-of-China)：统计用区划代码 2023 整理版，WTFPL
- [nbsetsail/real-china-division](https://github.com/nbsetsail/real-china-division)：民政部口径四级区划与变更事件，CC BY 4.0
- [zzycjcg/cn-division-snapshots](https://github.com/zzycjcg/cn-division-snapshots)：国家地名信息库年度快照，用于交叉核对
- [《行政区划代码管理办法》全文](https://www.gov.cn/gongbao/2025/issue_12226/202508/content_7036972.html)，中国政府网
- [民政部出台《行政区划代码管理办法》](https://www.news.cn/20250707/6f736052004d482eaf004f559fecf7df/c.html)，新华网
- [Overture Maps 数据指南](https://docs.overturemaps.org/guides/)；[各主题的署名与许可](https://docs.overturemaps.org/attribution/)
- [天地图 Web 服务 API](http://lbs.tianditu.gov.cn/server/guide.html)
- [OpenStreetMap 版权与许可](https://www.openstreetmap.org/copyright)
