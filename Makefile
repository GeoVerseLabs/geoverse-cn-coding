PY ?= python3
DB ?= var/geocoder.db
PLACES ?= data/sample/places.csv
ROADS ?= data/sample/roads.geojson
VERSION := $(shell sed -n 's/^__version__ = "\(.*\)"/\1/p' src/cngeocoder/__init__.py)
IMAGE ?= geoverse/cngeocoder

.PHONY: install test lint data import sources serve eval bench lock release-check docker docker-smoke

install:
	$(PY) -m pip install -e ".[dev]"

test:
	$(PY) -m pytest -q

lint:
	$(PY) -m ruff check src tests scripts

# 用内置区划（含中心点、历史别名）+ 示例 POI 建库；接入自有数据时覆盖 PLACES/ROADS，另可加 BOUNDARIES、
# 在线编辑的变更记录 EDITS（cngeocoder edits export 导出）。KEEP=1 带上现有数据文件里导入的数据和在线编辑
data:
	cngeocoder build --places $(PLACES) --roads $(ROADS) \
		$(if $(BOUNDARIES),--boundaries $(BOUNDARIES),) $(if $(EDITS),--edits $(EDITS),) --out $(DB) $(if $(KEEP),--keep,)

# 一键导入一个或几个城市的公开数据（需要网络与 pyarrow）：make import REGION=深圳市
import:
	@test -n "$(REGION)" || { echo "用法：make import REGION=深圳市"; exit 2; }
	cngeocoder --db $(DB) import --region $(REGION)

# 重新生成内置补充数据（需要网络与 pip install -e ".[sources]"）
sources:
	$(PY) scripts/sources/areacodes.py
	$(PY) scripts/sources/centroids.py

serve:
	GEOCODER_DB=$(DB) cngeocoder serve --port 8000

# 评测卡口：标准地址区县准确率；口语化地址不允许“高置信度但错误”
eval:
	GEOCODER_DB=$(DB) cngeocoder eval data/eval/gold_sample.csv --min-district-acc 0.95 > /dev/null
	GEOCODER_DB=$(DB) cngeocoder eval data/eval/colloquial_sample.csv --min-district-acc 0.95 --max-confident-wrong 0 > /dev/null
	@echo "eval gates passed"

bench:
	$(PY) scripts/bench.py --n 1000000 --queries 5000

# 重新生成镜像用的锁定依赖（带哈希），requirements-sources.txt 另含一键导入公开数据要用的 pyarrow。
# 改了 pyproject.toml 的 dependencies 或 sources 后执行；需要 uv（pip install uv）。
# 锁定环境是 Python 3.12 / Linux，与 Dockerfile 的基础镜像一致；amd64 与 arm64 解析结果相同。
lock:
	uv pip compile pyproject.toml --python-version 3.12 --python-platform x86_64-unknown-linux-gnu \
		--generate-hashes --custom-compile-command "make lock" -o requirements.txt
	uv pip compile pyproject.toml --extra sources -c requirements.txt --python-version 3.12 \
		--python-platform x86_64-unknown-linux-gnu --generate-hashes --custom-compile-command "make lock" \
		-o requirements-sources.txt

# 版本号、CHANGELOG、docker-compose、README 是否一致（发布时加 TAG=vX.Y.Z 校验 tag）
release-check:
	$(PY) scripts/release_check.py $(if $(TAG),--tag $(TAG),)

docker:
	docker build -t $(IMAGE):$(VERSION) .

docker-smoke: docker
	scripts/docker_smoke.sh $(IMAGE):$(VERSION) $(VERSION)
