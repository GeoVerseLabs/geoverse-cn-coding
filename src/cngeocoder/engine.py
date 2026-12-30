"""装配：从一个数据文件加载解析器、正向/逆向编码器和兜底服务。

数据文件被整体替换（重新建库、成批导入）后不用重启：每秒检查一次文件身份，变了就在后台线程加载新文件，
加载完一次性切换；加载期间和加载失败时继续用旧数据应答。
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .admin import AdminIndex
from .boundary import BoundaryIndex
from .build import PlaceIndexer
from .dataset import read_index
from .edit import DataManager
from .fallback import TiandituGeocoder
from .geocoder import Geocoder
from .imports import Imports
from .parser import AddressParser
from .reverse import ReverseGeocoder
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class Settings:
    db_path: str = "var/geocoder.db"
    tianditu_tk: str | None = None
    tianditu_url: str = "https://api.tianditu.gov.cn/geocoder"
    tianditu_daily_quota: int = 10000
    min_confidence: float = 0.6
    review_log: str | None = None
    feedback_log: str | None = None
    cache_size: int = 20000
    editable: bool = False              # 在线编辑（管理界面 / 管理 API / MCP 写操作）
    # 鉴权（见 auth.py）
    api_keys: str | None = None         # "名称:角色:密钥,..."，密钥可写成 sha256:<hex>
    api_keys_file: str | None = None    # JSON 或每行一条的密钥文件
    anonymous_role: str | None = None   # 未带密钥的请求的角色：none / read / write；默认见 auth.py
    allow_query_key: bool = False       # 是否接受 ?key= 传密钥（会进访问日志，默认关闭）
    rate_limit: int = 0                 # 每个调用方每分钟请求上限，0 不限
    public_docs: bool = True            # 是否开放 /docs、/openapi.json（关闭后不提供交互文档）
    mcp_origins: str | None = None      # /mcp 允许的浏览器 Origin，逗号分隔，* 为不限；默认只允许同源
    # 数据导入（见 importer.py、jobs.py）
    import_dir: str | None = None       # 上传文件、下载缓存、任务状态的目录，默认为数据文件同目录下的 imports
    import_max_mb: int = 200            # 上传文件大小上限（MB）

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ.get

        def flag(name: str, default: bool) -> bool:
            v = env(name)
            return default if v in (None, "") else v.strip().lower() in ("1", "true", "yes", "on")

        return cls(
            db_path=env("GEOCODER_DB", cls.db_path),
            tianditu_tk=env("TIANDITU_TK") or None,
            tianditu_url=env("TIANDITU_URL", cls.tianditu_url),
            tianditu_daily_quota=int(env("TIANDITU_DAILY_QUOTA", cls.tianditu_daily_quota)),
            min_confidence=float(env("GEOCODER_MIN_CONFIDENCE", cls.min_confidence)),
            review_log=env("GEOCODER_REVIEW_LOG") or None,
            feedback_log=env("GEOCODER_FEEDBACK_LOG") or None,
            cache_size=int(env("GEOCODER_CACHE_SIZE", cls.cache_size)),
            editable=flag("GEOCODER_EDITABLE", False),
            api_keys=env("GEOCODER_API_KEYS") or None,
            api_keys_file=env("GEOCODER_API_KEYS_FILE") or None,
            anonymous_role=env("GEOCODER_ANONYMOUS_ROLE") or None,
            allow_query_key=flag("GEOCODER_ALLOW_QUERY_KEY", False),
            rate_limit=int(env("GEOCODER_RATE_LIMIT") or 0),
            public_docs=flag("GEOCODER_PUBLIC_DOCS", True),
            mcp_origins=env("GEOCODER_MCP_ORIGINS") or None,
            import_dir=env("GEOCODER_IMPORT_DIR") or None,
            import_max_mb=int(env("GEOCODER_IMPORT_MAX_MB") or cls.import_max_mb),
        )


def seed_data(path: str) -> None:
    """数据文件还不存在时，放入 GEOCODER_SEED_DB 指定的那份（镜像内置的数据）：挂上空的数据卷就能启动和导入。

    只在要写数据时调用（在线编辑、命令行导入）。只读服务找不到数据文件多半是路径或挂载写错了，应当报错。
    """
    seed = os.environ.get("GEOCODER_SEED_DB")
    if not seed or os.path.exists(path) or not os.path.exists(seed):
        return
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".seed-", dir=folder)
        os.close(fd)
        try:
            shutil.copyfile(seed, tmp)
            os.chmod(tmp, 0o644)
            if not os.path.exists(path):  # 复制期间别的进程可能已经放好
                os.rename(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as e:
        raise ValueError(f"无法在 {folder} 创建数据文件：{e.strerror}。这个目录要允许当前用户写入"
                         f"（容器以 UID 10001 运行，挂载宿主机目录时先执行 chown -R 10001）") from e
    log.warning("数据文件 %s 不存在，已放入内置数据（全国区划和示例地点）", path)


@dataclass
class _Loaded:
    """从一个数据文件加载出来的全部对象。替换数据时整体换掉，正在处理的请求继续用手里的旧对象。"""

    store: Store
    admin: AdminIndex
    parser: AddressParser
    boundaries: BoundaryIndex | None
    geocoder: Geocoder
    reverse: ReverseGeocoder
    indexer: PlaceIndexer
    data_id: str | None
    version: int


class Engine:
    def __init__(self, settings: Settings):
        self.settings = settings
        if not os.path.exists(settings.db_path):
            raise FileNotFoundError(f"数据文件不存在: {settings.db_path}。检查 GEOCODER_DB 和数据卷挂载；"
                                    "还没有数据文件时先运行 cngeocoder build")
        self.fallback = TiandituGeocoder(settings.tianditu_tk, base_url=settings.tianditu_url,
                                         daily_quota=settings.tianditu_daily_quota) if settings.tianditu_tk else None
        self._data = self._load()
        self.manager = DataManager(self)
        self.imports = Imports(self)
        self._checked = time.monotonic()
        self._sync_lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._loading: threading.Thread | None = None
        self._pending: tuple | None = None  # 发现的新文件（inode、大小、修改时间）与最早可以加载的时间
        self._same_data = 0

    def _load(self) -> _Loaded:
        s, t0 = self.settings, time.time()
        store = Store(s.db_path, editable=s.editable)
        admin, boundaries = read_index(store.conn())
        parser = AddressParser(admin, road_lexicon=store.road_names())
        old = getattr(self, "_data", None)
        geocoder = Geocoder(store, admin, parser, fallback=old.geocoder.fallback if old else self.fallback,
                            cache_size=s.cache_size, min_confidence=s.min_confidence, review_log=s.review_log,
                            boundaries=boundaries)
        reverse = ReverseGeocoder(store, admin, boundaries, cache_size=s.cache_size)
        meta = store.meta()
        data = _Loaded(store, admin, parser, boundaries, geocoder, reverse, PlaceIndexer(admin, boundaries),
                       meta.get("data_id") or meta.get("built_at"), int(meta.get("edit_version") or 0))
        self.load_seconds = round(time.time() - t0, 2)
        log.info("engine loaded in %ss from %s", self.load_seconds, s.db_path)
        return data

    # 以下都取自当前加载的数据；一次请求里要用到多个时，先取 geocoder / reverse 对象再用，保证来自同一份数据
    store = property(lambda self: self._data.store)
    admin = property(lambda self: self._data.admin)
    parser = property(lambda self: self._data.parser)
    boundaries = property(lambda self: self._data.boundaries)
    geocoder = property(lambda self: self._data.geocoder)
    reverse = property(lambda self: self._data.reverse)
    indexer = property(lambda self: self._data.indexer)
    data_id = property(lambda self: self._data.data_id)

    # ------------------------------------------------------------ 数据变化后的一致性
    SYNC_INTERVAL = 1.0  # 秒；其他进程的在线编辑、数据文件替换最多延迟这么久被发现
    RETRY_INTERVAL = 30.0  # 秒；新文件加载失败后隔多久再试（文件本身又变了则立即再试）

    def sync(self) -> None:
        """请求入口处调用，每秒最多查一次：数据文件被整体替换时后台重新加载；在线编辑模式下，
        其他进程写入后清空本地缓存、刷新路名词典。"""
        if time.monotonic() - self._checked < self.SYNC_INTERVAL:
            return
        with self._sync_lock:
            if time.monotonic() - self._checked < self.SYNC_INTERVAL:
                return
            self._checked = time.monotonic()
            data = self._data
            if data.store.replaced():
                self._reload_later()
            elif data.store.editable:
                v = data.store.edit_version()
                if v != data.version:
                    data.version = v
                    data.parser.road_lexicon.update(data.store.road_names())
                    self._clear_caches()

    def watch(self) -> Callable[[], None]:
        """在后台每秒检查一次，访问量很低的服务导入完也能马上用上新数据。返回停止函数。"""
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(self.SYNC_INTERVAL):
                try:
                    self.sync()
                except Exception:  # noqa: BLE001 数据文件暂时读不了时下次再查
                    log.exception("检查数据文件时出错")

        threading.Thread(target=loop, name="cngeocoder-watch", daemon=True).start()
        return stop.set

    def _reload_later(self) -> None:
        if self._loading is not None and self._loading.is_alive():
            return
        try:
            st = os.stat(self.settings.db_path)
        except OSError:
            return
        # 正在拷贝的文件会持续变大：大小和修改时间连续两次检查不变才加载
        key = (st.st_ino, st.st_size, st.st_mtime_ns)
        if self._pending is None or self._pending[0] != key:
            self._pending = (key, 0.0)
            return
        if time.monotonic() < self._pending[1]:
            return
        self._loading = threading.Thread(target=self._reload_safely, args=(key,), name="cngeocoder-reload", daemon=True)
        self._loading.start()

    def _reload_safely(self, key: tuple) -> None:
        try:
            self.reload()
        except Exception as e:  # noqa: BLE001 新文件有问题时继续用旧数据，不影响服务
            self._pending = (key, time.monotonic() + self.RETRY_INTERVAL)
            log.error("数据文件已替换，但加载失败，继续使用旧数据: %s", e)

    def reload(self) -> bool:
        """数据文件被替换时重新加载并切换，返回是否切换。旧数据在没有请求使用后自动释放。"""
        with self._reload_lock:
            old = self._data
            if not old.store.replaced():
                return False
            data = self._load()
            self._pending = None
            self._data = data
            self._same_data = self._same_data + 1 if data.data_id == old.data_id else 0
            if self._same_data >= 3:
                # 内容没变、文件身份却一直在变：个别网络文件系统的 inode 不稳定，不能再当作替换的依据
                data.store.identity = None
                log.warning("文件系统的 inode 不稳定，停止自动检测数据文件替换；替换数据后请重启服务")
            log.info("data reloaded: data_id %s → %s", old.data_id, data.data_id)
            return True

    def on_edit(self, version: int, roads: set[str]) -> None:
        """本进程写入后立即生效（不等 sync）。"""
        self._data.version = version
        self.parser.road_lexicon.update(roads)
        self._clear_caches()

    def _clear_caches(self) -> None:
        self.geocoder.cache.clear()
        self.reverse.cache.clear()

    def info(self) -> dict:
        meta = self.store.meta()
        return {
            "db": os.path.abspath(self.settings.db_path),
            "data_id": self.data_id,
            "built_at": meta.get("built_at"),
            "schema_version": meta.get("schema_version"),
            "editable": self.store.editable,
            "edit_version": int(meta.get("edit_version") or 0),
            "counts": self.store.counts(),
            "boundary_levels": sorted(self.boundaries.levels) if self.boundaries else [],
            "fallback": self.fallback.stats() if self.fallback else None,
            "cache": {"geocode": self.geocoder.cache.stats(), "reverse": self.reverse.cache.stats()},
            "load_seconds": self.load_seconds,
        }
