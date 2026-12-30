# 数据导入

镜像和仓库只内置全国行政区划，小区、道路、门店这些地点要自己导入。有两类数据可以导：

- **公开数据**：选一个城市，一键下载并写入边界、道路、小区、学校、地铁站、写字楼、商铺等；
- **自己的数据**：门店、网点、客户地址、签收坐标、道路、边界，Excel、CSV、GeoJSON 等文件直接导入。

四个入口遵循同一套规则，写入的结果相同：

| 入口 | 适合 | 前提 |
|---|---|---|
| 管理界面 `/admin` 的“数据导入”页 | 数据维护人员 | 服务设置了 `GEOCODER_EDITABLE=1`，admin 密钥 |
| 命令行 `cngeocoder import` | 服务器上操作、定时任务、大文件 | 能写数据文件；服务只读也可以 |
| 管理 API `/v1/admin/imports/*` | 业务系统对接 | 同管理界面 |
| MCP 工具 | agent | 同管理界面。自己的数据是直接传一批地点（最多 2,000 行），不是传文件 |

导入期间服务照常响应，完成后 2~3 秒内自动用上新数据，不需要重启。

## 1. 一键导入公开数据

```bash
cngeocoder import --region 深圳市
```

地区可以写省、市、区县的名称或编码，一次写多个：`--region 苏州市 无锡市 220100`。管理界面上选好地区点“开始导入”。

默认导入前五种，用 `--sources` 选择其中几种：

| 名称 | 内容 | 来源与许可 |
|---|---|---|
| `boundaries` | 区县边界，以及能对上编码的乡镇、街道边界。逆地理据此判断所在行政区，其他数据据此归到乡镇 | Overture Maps / OpenStreetMap，ODbL 1.0 |
| `roads` | 有名称的道路，用于道路、交叉口定位和逆地理的“某某路附近” | 同上 |
| `landmarks` | 小区、学校、医院、公园、商场、园区、火车站、地铁站、公交站、桥梁、湖泊等 | 同上 |
| `buildings` | 有名称的写字楼、酒店、住宅楼 | 同上 |
| `pois` | 餐饮、酒店、商铺、公司、门诊 | Overture Maps places，CDLA-Permissive-2.0 / Apache-2.0 |
| `divisions` | 把内置的乡镇、街道（统计局 2023 版）更新到民政部现行口径。默认不选，见第 1.2 节 | 中国行政区划数据集（持续更新版），CC BY 4.0 |

`cngeocoder sources` 列出全部数据源、许可和注意事项。对外提供服务时要按许可署名，见 [data-sources.md](data-sources.md) 第 9 节。

实测深圳市用时 38 秒（下载约 30 秒，写入 5 秒），写入边界 84 个、道路 6,113 条、地标 17,664 个、楼宇 4,357 个、商业地点 2,983 个，数据文件从 3.4 MB 增加到 17 MB。

### 1.1 更新

再次导入同一地区就是更新：旧数据整体换成新下载的，你在线改过、删过的要素保持不变。Overture 每月发布一版，按季度更新一次就够用；`--release 2026-12-16.0` 可以指定版本（上游只保留最近两版）。

大陆的公开数据有明显的边界：城市里的道路、小区、学校、地铁站比较全，商铺覆盖率低于商业地图，**没有门牌号**。门牌级的精度要靠自己的数据。

### 1.2 更新乡镇、街道名录

```bash
cngeocoder import --sources divisions
```

更新的是全国名录，不分地区。新增、更名、撤并的乡镇街道和新设县市都会更新，旧名称仍然可以查到。实测共新增 632 个、更名 692 个，10,079 个乡级单位换了编码。

**乡级编码会改成民政部口径**，与统计局编码有大量不同。库里的要素、边界、确认结果、变更记录会一起换过来；但业务系统里如果存过乡级编码，更新前要先评估影响。县级及以上的编码只有撤并的才变（如重庆江北区、渝北区并入两江新区）。

更新过名录之后重新建库，要加 `--keep`（见第 6 节），否则会退回内置的 2023 版。

## 2. 导入自己的数据

### 2.1 步骤

管理界面：在“导入自己的数据”里选择文件，核对识别出的列、坐标系和提示，点“导入”。

命令行：

```bash
cngeocoder import 门店.xlsx --dry-run                    # 只检查，不写入
cngeocoder import 门店.xlsx --coordsys gcj02             # 从高德、腾讯地图取的坐标
cngeocoder import 门店.csv --map 名称=店名 经度=X 纬度=Y    # 列名认不出时自己指定
```

检查时会列出识别到的编码、表头、列对应关系、坐标系和有问题的行，例如：

```
文件      门店.csv（csv，gb18030，表头在第 1 行）
数据集    门店（新建）
类型      地点
坐标系    GCJ02（与库里 47 个同名地点、道路比对，按 GCJ02 换算后只差约 26 米）
字段      编号（更新时用来对应） ← 门店编号，名称 ← 店名，地址 ← 详细地址，经度 ← lng，纬度 ← lat
检查了全部 380 行
  [注意] 没有坐标或坐标格式无法识别，将跳过（3 行：第 18、97、203 行）
```

### 2.2 支持的文件

CSV、TSV、Excel（.xlsx）、JSON、JSONL、GeoJSON，以及它们的 `.gz` 压缩。CSV 自动识别 UTF-8、GBK、UTF-16 编码和分隔符；Excel 默认读第一个工作表，用 `--sheet` 换。表头上方有标题、说明行时会自动跳过，也可以用 `--header-row` 指定。

不支持老格式 .xls（请另存为 .xlsx）、Shapefile 和 KML（请先用 QGIS 或 ogr2ogr 转成 GeoJSON）。

### 2.3 四种数据

| 类型 | `--kind` | 必需的列 | 用途 |
|---|---|---|---|
| 地点 | `places` | 坐标，加上名称或地址 | 门店、网点、小区、门牌 |
| 道路 | `roads` | 名称，线状几何 | 自有路网、园区内部道路 |
| 行政区边界 | `boundaries` | 区划编码或名称，面状几何 | 天地图等法定来源的边界 |
| 确认结果 | `memory` | 地址，坐标 | “这种写法就是这个位置”：签收坐标、人工核验过的地址 |

类型自动判断，判断错了用 `--kind` 指定。只有地址、没有坐标的数据不能导入，请先用批量接口 `POST /v1/geocode/batch` 查坐标。

地点和确认结果的区别：地点会参与名称检索，相似的写法也能命中；确认结果只在写法相同（归一化之后）时直接返回那个坐标，适合“3 号楼后面那个红色铁门”这类不成名称的地址。

### 2.4 列名

常见的中英文列名都能认，如名称：`名称`、`店名`、`门店名称`、`name`；地址：`地址`、`详细地址`、`address`；坐标：`经度`/`纬度`、`lng`/`lat`、`x`/`y`，或者合在一列的 `经纬度`、`坐标`；编号：`编号`、`门店编号`、`id`。`--map` 里字段写中文名或英文名都行，写成 `地址=` 表示不使用这一列。

| 字段 | 说明 |
|---|---|
| 名称 `name`、别名 `alias` | 别名用 `|`、逗号、顿号分隔，都参与检索 |
| 地址 `address` | 完整地址。没有单独的路名、门牌号时从地址里解析 |
| 省 `province`、市 `city`、区县 `district` | 可选，和地址拼在一起判断行政区 |
| 路名 `road`、门牌号 `road_no` | 可选 |
| 经度 `lng`、纬度 `lat`，或 `location` | 十进制度或度分秒。写反了会自动对调 |
| 坐标系 `coordsys` | 可选，逐行写明坐标系时使用 |
| 区划编码 `adcode` | 可选，有的话最可靠 |
| 编号 `uid` | 强烈建议提供，再次导入时按它对应到原来的行 |
| 权重 `weight` | 可选，默认 5。名称同样匹配时权重高的排在前面；公开数据的权重是 0~2 |
| 几何 `geometry` | WKT 或 GeoJSON，用于道路和边界 |

### 2.5 坐标系

坐标系选错，全部数据会偏几百米，所以按下面的顺序判断，判断不了就要求你指明，不会猜：

1. 有坐标系列时逐行判断；
2. 列名里写明了的，如“经度(GCJ-02)”“百度经度”；
3. 和库里附近的同名地点、道路比对，看按哪种坐标系换算后重合。只和公开数据、建库数据比，不和从文件导入的比（那份也可能选错过）。所以**建议先一键导入所在城市的公开数据，再导自己的**；
4. GeoJSON 按规范视为 WGS84，会提示你核对。

| 坐标从哪来 | 选 |
|---|---|
| 高德、腾讯地图，微信小程序 | `gcj02` |
| 百度地图 | `bd09` |
| GPS 设备、OpenStreetMap | `wgs84` |
| 天地图、测绘部门 | `cgcs2000` |

投影坐标（几十万、几百万的数字，单位是米）要先在 QGIS 里转成经纬度。

### 2.6 再次导入

一个文件就是一个数据集，名称默认取文件名，用 `--name` 指定。同名再次导入即更新：

- `--mode replace`（默认）：整体替换，文件里没有的行会被删掉。适合每次导出全量；
- `--mode merge`：按编号更新已有的行，加入新的行，不删除旧数据。适合每次只导出增量。

在管理界面、管理 API 或 MCP 里单独改过、删过的要素，以人工修改为准，再次导入不会覆盖，也不会让删掉的重新出现。

## 3. 查看和删除

```bash
cngeocoder datasets              # 名称、类型、条数、来源、许可、导入时间
cngeocoder datasets delete 门店   # 整体删除，包括其中在线修改过的要素
```

管理界面在“已有数据”里查看、更新和删除。每次导入、删除都记入变更记录。

同一个地点在几份数据里都有时，按 你自己的数据 → 地标 → 楼宇 → 商业地点 的顺序保留前面的，后面的不重复写入。

## 4. 内网环境

在能上网的机器上生成数据包，拷进去导入，内网一侧不需要联网，也不需要额外的依赖：

```bash
cngeocoder fetch --region 深圳市 --out shenzhen.zip       # 外网机器，另需 pip install pyarrow
cngeocoder import shenzhen.zip                          # 内网机器，或者在管理界面上传
```

外网机器上不需要先建库，在源码目录里运行即可；用镜像更简单：

```bash
docker run --rm -v $PWD:/out --user $(id -u) geoverse/cngeocoder:latest \
  cngeocoder fetch --region 深圳市 --out /out/shenzhen.zip
```

需要能访问的地址：`overturemaps-us-west-2.s3.us-west-2.amazonaws.com`、`overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com`（地图数据），`raw.githubusercontent.com`（乡镇名录）。支持 `HTTPS_PROXY` 代理。

## 5. Docker

镜像内置的数据文件是只读的，导入前把数据放到卷上。空的数据卷首次启动时自动放入内置数据。0.2.0 及更早的镜像没有导入功能，要用之后的版本，或者从源码构建（`docker build -t geoverse/cngeocoder:latest .`）：

```bash
docker run -d --name geocoder -p 8000:8000 -v geocoder-data:/data \
  -e GEOCODER_DB=/data/geocoder.db -e GEOCODER_EDITABLE=1 \
  -e GEOCODER_API_KEYS="ops:admin:sha256:<哈希>" geoverse/cngeocoder:latest

docker exec geocoder cngeocoder import --region 深圳市
docker cp 门店.xlsx geocoder:/tmp/ && docker exec geocoder cngeocoder import /tmp/门店.xlsx --coordsys gcj02
```

也可以用 admin 密钥登录 `http://127.0.0.1:8000/admin` 操作（密钥用 `cngeocoder keygen --name ops --role admin` 生成）。用宿主机目录代替卷时，先执行 `sudo chown -R 10001 <目录>`。

## 6. 与重新建库的关系

升级内置数据、换用新版本的表结构时要用 `cngeocoder build` 重新建库。加 `--keep` 会把旧数据文件里导入的数据集、在线编辑、确认结果和更新过的区划一起带过来：

```bash
cngeocoder build --places data/sample/places.csv --roads data/sample/roads.geojson --out /data/geocoder.db --keep
```

`--keep` 不写路径时取 `--out` 原来的文件。没有加 `--keep`、旧文件里又有这些数据时，旧文件会先备份成 `<数据文件>.bak` 并给出提示。

## 7. API 和 MCP

接口都需要 admin 角色，交互文档在 `/docs` 的 import 分组。导入是后台任务：发起后返回任务编号，再查进度。

```bash
KEY=cng_xxx; API=http://127.0.0.1:8000/v1/admin
# 一键导入
curl -X POST $API/imports/sources -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"regions":["深圳市"],"sources":["boundaries","roads","landmarks"]}'
# 上传文件（请求体就是文件内容），返回识别结果 check 和文件编号 file.id；确认无误后再导入
curl -X POST "$API/imports/files?filename=stores.csv" -H "Authorization: Bearer $KEY" --data-binary @stores.csv
curl -X POST $API/imports/files/<文件编号> -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"门店","coordsys":"gcj02","mode":"replace"}'
# 进度，任务编号是上面两个导入请求返回的 id
curl $API/imports/<任务编号> -H "Authorization: Bearer $KEY"
```

| 接口 | 说明 |
|---|---|
| `GET /v1/admin/sources` | 数据源目录，以及当前服务能不能导入、为什么 |
| `POST /v1/admin/imports/sources` | 一键导入，`{"regions": [...], "sources": [...]}`；`sources` 不填为默认的五种，一次最多 30 个城市 |
| `POST /v1/admin/imports/files?filename=` | 上传文件并检查，还不写入 |
| `POST /v1/admin/imports/files/{id}/inspect` | 换一种读取方式重新检查，`{"name","kind","mapping","coordsys","sheet","header_row"}` |
| `POST /v1/admin/imports/files/{id}` | 导入，参数同上，另有 `mode`；数据包可以用 `only` 只选其中几个数据集 |
| `DELETE /v1/admin/imports/files/{id}` | 放弃上传的文件（24 小时没有导入的也会自动清理） |
| `GET /v1/admin/imports` · `GET /v1/admin/imports/{id}` | 最近的任务、单个任务的状态和结果。`live` 为真表示服务已经用上新数据 |
| `POST /v1/admin/imports/{id}/cancel` | 取消，原数据不变 |
| `GET /v1/admin/datasets` · `DELETE /v1/admin/datasets/{name}` | 数据集列表、整体删除 |

任务状态 `status`：`queued`、`running`、`done`、`failed`、`cancelled`、`interrupted`（服务器重启或进程被终止）。同一时间只能有一个导入任务，忙时返回 409。

MCP 对应的工具是 `list_data_sources`、`import_data_source`、`import_places`（直接传一批地点，最多 2,000 行）、`get_import_status`、`list_datasets`、`delete_dataset`，见 [mcp.md](mcp.md)。

限定了数据范围的 admin 密钥只能导入范围内的地区，范围外的行会跳过；只能看到和删除自己导入的数据集；不能更新全国名录。

## 8. 资源与安全

- 导入先在数据文件的副本上进行，成功后整体替换，失败或取消时原数据不变。需要的临时空间约等于数据文件大小，导入期间其他人在线做的修改会补到新文件里。
- 服务发起的导入在单独的低优先级进程里跑，不占用查询进程。20 万条的库导入 5 万条约 9 秒。
- 上传文件的大小上限是 200 MB（`GEOCODER_IMPORT_MAX_MB`），更大的文件用命令行。上传的文件和任务状态放在数据文件旁边的 `imports` 目录，用 `GEOCODER_IMPORT_DIR` 换位置；文件导入后立即删除。
- 业务数据导入前请去掉收件人姓名、电话等个人信息，只保留地址和坐标。
- 不要导入抓取自高德、百度等商业地图的数据，见 [data-sources.md](data-sources.md) 第 2 节。

## 9. 常见问题

| 现象 | 原因与处理 |
|---|---|
| 界面提示“服务是只读的” | 设置 `GEOCODER_EDITABLE=1` 并把数据文件放在可写的目录；或者在服务器上用命令行导入 |
| 提示需要 pyarrow | 一键导入公开数据的额外依赖：`pip install pyarrow`（源码安装时也可以写 `pip install -e ".[sources]"`）。构建镜像时用了 `WITH_SOURCES=0` 的，改用数据包 |
| 提示有多个同名地区 | 写上上级，如“南京市鼓楼区”，或者直接写编码 |
| 导入后有些行查不到 | 看结果里“跳过”的原因和行号；用 `--dry-run` 重新检查 |
| 全部地点偏了几百米 | 坐标系选错了。改对之后用同一个名称重新导入即可 |
| 结果是别处的同名地点 | 查询时带上城市或区县，见 [colloquial.md](colloquial.md) 第 2 节 |
| 提示“已有任务在进行” | 同一时间只能有一个导入，等它结束，或在界面上取消 |
