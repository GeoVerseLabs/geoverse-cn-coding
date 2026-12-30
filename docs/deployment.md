# 部署与运维

服务是一个进程 + 一个 SQLite 数据文件。部署只关心两件事：镜像（代码）和数据文件。两者分开发布、分开回滚。默认以只读方式打开数据文件；开启在线编辑后可以通过管理界面、管理 API、MCP 导入和修改数据（见 [import.md](import.md)、[admin.md](admin.md)）。

## 1. 部署形态

| 形态 | 做法 | 适用 |
|---|---|---|
| 单机 Docker | `docker compose up -d`（拉取已发布镜像；`--build` 从源码构建） | 试用、内网单节点 |
| 多副本 | 同一镜像起多个容器，前面挂负载均衡；数据文件每台本地一份 | 生产 |
| 私有化 / 离线 | 按目标机器架构拉取单架构 tag 后 `docker save` 导出，连同 `geocoder.db` 或数据包拷到目标环境 `docker load` | 无外网环境 |

离线导出示例（目标是鲲鹏、飞腾等 arm64 机器时用 `-arm64`，海光、兆芯等 x86 机器用 `-amd64`）：

```bash
docker pull geoverse/cngeocoder:X.Y.Z-arm64
docker save geoverse/cngeocoder:X.Y.Z-arm64 | gzip > cngeocoder-X.Y.Z-arm64.tar.gz
# 目标机器上
docker load < cngeocoder-X.Y.Z-arm64.tar.gz
```

离线环境的数据有两种带法：在外网机器上建好 `geocoder.db` 整个拷过去；或者用 `cngeocoder fetch` 生成各城市的数据包，在目标环境上传到管理界面或用命令行导入（见 [import.md](import.md) 第 4 节）。

镜像版本与 tag 规则见 [release.md](release.md)。

资源参考（单线程实测见 README“性能”）：

- 每个 worker 约 100–120 MB 内存（百万级 POI）；
- `WORKERS` 设为 CPU 核数，吞吐随核数线性增加；
- 磁盘为数据文件大小（百万级约 230 MB），另加日志。

## 2. 配置

全部通过环境变量注入，清单见 README“配置”。生产环境至少确认：

- `GEOCODER_DB=/data/geocoder.db`；只读部署挂载只读卷，开启在线编辑和导入（`GEOCODER_EDITABLE=1`）时挂载可写卷（数据文件和所在目录都要可写）。开启时卷是空的会自动放入镜像内置的数据；只读部署找不到数据文件则启动报错，避免挂载写错了却悄悄用上内置数据；
- `WORKERS` 与 CPU 核数一致；
- 需要兜底时配置 `TIANDITU_TK` 与 `TIANDITU_DAILY_QUOTA`，密钥走密钥管理；
- 需要回流时配置 `GEOCODER_REVIEW_LOG`、`GEOCODER_FEEDBACK_LOG`，指向可写卷；
- 要在线一键导入公开数据时，放行容器对外访问（地址见 [import.md](import.md) 第 4 节）。不允许联网的环境用数据包导入，镜像可以用 `--build-arg WITH_SOURCES=0` 构建，小约 100 MB；
- 配置 API Key（`GEOCODER_API_KEYS` 或 `GEOCODER_API_KEYS_FILE`），至少给数据维护人员一个 admin 密钥；业务方按需发 read / write 密钥，见 [auth.md](auth.md)。对公网暴露时仍建议放在网关之后，由网关做 TLS 与访问控制。
- 多 worker 共享同一个数据文件时，`GEOCODER_EDITABLE` 必须一致。

## 3. 数据发布

单节点、数据由运营人员维护时，直接在线导入就行（[import.md](import.md)）。多副本或者要先过评测再上线时，在一处产出数据文件，再分发到各节点：

```bash
# 1. 产出新的数据文件：在副本上导入，或者重新建库（二选一）
cp /data/geocoder.db var/geocoder.next.db && cngeocoder --db var/geocoder.next.db import 门店.xlsx --coordsys gcj02
cngeocoder build --places ... --roads ... --keep /data/geocoder.db --out var/geocoder.next.db
# 2. 评测卡口
cngeocoder --db var/geocoder.next.db eval data/eval/gold.csv --min-district-acc 0.95 --max-confident-wrong 0
# 3. 分发到各节点，先放到同一目录再改名替换
scp var/geocoder.next.db node1:/data/ && ssh node1 mv /data/geocoder.next.db /data/geocoder.db
```

- 替换后**不需要重启**：服务每秒检查一次，发现文件换了就在后台加载，2~3 秒内切换，期间继续用旧数据响应。加载失败时继续使用旧数据并记错误日志，30 秒后重试。
- 用 `mv` 整体替换，不要用 `cp`、`rsync --inplace` 直接覆盖正在使用的文件。
- 重新建库要加 `--keep`，否则在线修改和导入的数据不会带过来（旧文件会备份成 `<输出文件>.bak`）。生成到替换之间如果还有人在改，先暂停编辑。
- 旧数据文件保留至少一个版本，回滚时同样用 `mv` 换回。
- **升级镜像不会更新数据卷里的内置数据**：内置的区划、中心点有更新时，用新镜像执行一次 `cngeocoder build ... --keep`（见 [import.md](import.md) 第 6 节）。
- 表结构（`SCHEMA_VERSION`）不一致时服务拒绝启动；升级代码前先用新代码重建数据文件。
- 个别网络文件系统的 inode 不稳定，服务会停止自动检测并记一条警告日志，这时替换数据后要重启。

## 4. 监控

| 项目 | 方式 | 关注点 |
|---|---|---|
| 存活 | `GET /health` | 镜像自带 HEALTHCHECK |
| 数据版本 | `GET /v1/meta` 的 `data_id`、`counts` | 各副本一致；发布、导入后确认已更新 |
| 导入 | `GET /v1/admin/imports` 的 `status` | `failed`、`interrupted` 的任务 |
| 缓存 | `/v1/meta` 的 `cache.hits / misses` | 命中率骤降可能是流量模式变化 |
| 兜底 | `/v1/meta` 的 `fallback.breaker`、`quota_used` | 熔断打开或配额接近上限 |
| 在线编辑 | `/v1/meta` 的 `edit_version`、`counts.changes` | 各副本一致 |
| 鉴权 | 管理界面“概览”的密钥调用计数、`/v1/admin/auth` 的 `denied` | 错误密钥、越权请求突增 |
| 结果质量 | 定期抽样业务请求的 `confidence` 分布与 `signals` | 低置信度占比上升说明数据覆盖不足 |

接口延迟、错误率由网关或 uvicorn 访问日志统计。

## 5. 常见问题

| 现象 | 原因与处理 |
|---|---|
| 启动报“数据文件版本不匹配” | 代码与数据文件的 `SCHEMA_VERSION` 不同，用当前代码重建数据文件 |
| 启动报“数据文件不存在” | `GEOCODER_DB` 路径或挂载错误。要从空的数据卷开始，设置 `GEOCODER_EDITABLE=1` |
| 启动报“无法在 … 创建数据文件” | 挂载的宿主机目录不允许 UID 10001 写入，先执行 `sudo chown -R 10001 <目录>` |
| 替换数据后结果没变 | 用 `cp` 覆盖了原文件，或副本间数据文件不一致；比较各副本 `/v1/meta` 的 `data_id`，看日志里有没有加载失败 |
| 不能在线导入 | 管理界面“数据导入”页会写明原因，见 [import.md](import.md) 第 9 节 |
| 兜底不生效 | 未配置 `TIANDITU_TK`；熔断处于 open；当日配额用完；本地结果置信度已 ≥ 阈值 |
| 某地址结果不对 | 先看结果的 `signals` 和 `parsed`；能直接修的在管理界面改要素或加确认结果，否则按“地址匹配问题”模板提 Issue |
| 启动报“在线编辑需要数据文件及其所在目录可写” | 开了 `GEOCODER_EDITABLE=1` 但挂载为只读，或镜像内置数据文件（/app/build）；改为挂载可写卷 |
| 全部请求 401 | 配置了密钥后匿名默认不可访问；请求带上密钥，或设置 `GEOCODER_ANONYMOUS_ROLE=read` |
| 启动报密钥配置错误 | 按报错指出的条目修正（格式、角色、长度、重名） |
| 管理界面提示“服务未配置 API Key” | 管理功能必须有 admin 密钥，配置 `GEOCODER_API_KEYS` |

## 6. 回滚

- **代码**：回到上一个镜像 tag 重启。如果新版本改了 `SCHEMA_VERSION`，需同时换回旧版数据文件。
- **数据**：用 `mv` 换回上一版数据文件，自动加载。只是某次导入的数据有问题时，删除那个数据集或重新导入正确的文件即可，不需要整体回滚。开启在线编辑时，旧文件之后的在线修改不在旧文件里：先从当前文件导出变更记录，换回后可按需用 `cngeocoder build --edits` 补回。
