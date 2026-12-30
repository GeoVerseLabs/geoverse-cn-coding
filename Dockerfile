# 单镜像部署：Python 运行时 + 内置行政区划数据 + 预建数据文件，无需 ES / PostGIS / Redis。
# 发布 linux/amd64（含海光、兆芯）与 linux/arm64（鲲鹏、飞腾）两个架构，见 .github/workflows/release.yml。
#
# 基础镜像固定到 digest，同一版本重建结果一致；升级步骤见 docs/release.md。
# 国内构建可换成镜像加速地址，digest 与仓库地址无关，原样保留即可：
#   --build-arg BASE_IMAGE=<registry-mirror>/library/python:3.12-slim-trixie@sha256:5b5f...
# Python 小版本须与 requirements.txt 的锁定环境（3.12）一致。
ARG BASE_IMAGE=python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${BASE_IMAGE}

# 国内构建可传入镜像源：--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
# 镜像源与 PyPI 文件相同，requirements.txt 里的哈希照样能校验通过。
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

LABEL org.opencontainers.image.title="cngeocoder" \
      org.opencontainers.image.description="面向中国地址的轻量地理编码服务：地址解析、正向/逆向地理编码、坐标系转换" \
      org.opencontainers.image.source="https://github.com/GeoVerseLabs/geoverse-cn-coding" \
      org.opencontainers.image.vendor="GeoVerse Labs" \
      org.opencontainers.image.licenses="Apache-2.0 AND ODbL-1.0 AND CC0-1.0 AND WTFPL"

WORKDIR /app

# 先装锁定版本的运行依赖（逐个校验哈希），这一层只在 requirements.txt 变化时重建
COPY requirements.txt ./
RUN pip install --index-url "${PIP_INDEX_URL}" --require-hashes -r requirements.txt

# 一键导入公开地图数据要用 pyarrow 读 GeoParquet，删掉用不到的云存储、Flight 等组件后约 100 MB。
# 不联网获取数据（只导入文件、数据包）的部署可以不装：--build-arg WITH_SOURCES=0
ARG WITH_SOURCES=1
COPY requirements-sources.txt ./
RUN if [ "${WITH_SOURCES}" = 1 ]; then \
        pip install --index-url "${PIP_INDEX_URL}" --require-hashes -r requirements-sources.txt \
        && cd "$(python -c 'import os, pyarrow; print(os.path.dirname(pyarrow.__file__))')" \
        && rm -rf tests include src *flight* *s3* *gcs* *azure* *orc* *_cpp_tests* \
        && python -I -c 'import pyarrow.compute, pyarrow.parquet'; \
    fi

# 再装本项目；依赖已在上一层装好，这里不再解析依赖
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip install --index-url "${PIP_INDEX_URL}" --no-deps . && useradd --system --uid 10001 app

# data/ 随镜像分发：许可见 /app/NOTICE 与 /app/data/README.md（centroids.csv 为 ODbL）
COPY data ./data
# 镜像内用“全国区划（含中心点、历史别名）+ 示例 POI”预建一份数据，开箱即可试用。
# 要导入、维护数据时，把可写的数据卷挂到 /data，设置 GEOCODER_DB=/data/geocoder.db 和 GEOCODER_EDITABLE=1：
# 数据卷是空的就自动放入这份内置数据（GEOCODER_SEED_DB）。自建的 geocoder.db 也放在 /data
RUN cngeocoder build --admin-dir data/admin \
        --places data/sample/places.csv \
        --roads data/sample/roads.geojson \
        --out /app/build/geocoder.db \
    && mkdir -p /data && chown app /data

ENV GEOCODER_DB=/app/build/geocoder.db \
    GEOCODER_SEED_DB=/app/build/geocoder.db \
    WORKERS=2
# 用数字 UID：K8s 开启 runAsNonRoot 时只能校验数字用户
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
    CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status != 200)"
CMD ["sh", "-c", "exec cngeocoder serve --host 0.0.0.0 --port 8000 --workers ${WORKERS}"]
