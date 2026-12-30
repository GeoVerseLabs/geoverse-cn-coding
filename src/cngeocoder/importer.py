"""成批导入：把公开数据源或用户自己的文件写进数据文件。

在线服务的数据文件不能长时间锁住，也不能写到一半出错，所以不在原文件上改，流程是：

1. 取导入锁（同一个数据文件同时只允许一个导入）；
2. 把数据文件完整复制一份（SQLite 在线备份，几秒内完成，不影响读写）；
3. 在副本上删旧、写新、重建索引，失败或取消时直接丢弃副本，线上数据不受影响；
4. 短暂锁住原文件，把复制之后新发生的在线编辑补到副本上，然后原子替换；
5. 服务进程发现文件换了，在后台重新加载，加载完再切换，期间继续用旧数据应答（见 ``Engine.sync``）。

命令行、管理界面、管理 API、MCP 都走这条路径；只读部署也能导入（要求数据文件所在目录可写）。
"""

from __future__ import annotations

import contextlib
import glob
import logging
import os
import shutil
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

from .build import PlaceIndexer
from .dataset import (
    CodeMap,
    DatasetWriter,
    KnownNames,
    check_owner,
    delete_dataset,
    ensure_schema,
    fill_missing_region,
    finalize,
    log_change,
    read_index,
    rekey_memory,
)
from .edit import EditError, Forbidden, NotFound, Regions, Writer, _change, _in_scope
from .store import SCHEMA_VERSION, file_identity

if TYPE_CHECKING:
    from .sources.pack import Pack

log = logging.getLogger(__name__)

# 进度回调 report(阶段, 完成比例 0~1 或 None, 说明)；要取消时在回调里抛 Cancelled
Report = Callable[[str, "float | None", "str | None"], None]
REPLACING = "替换数据文件"  # 最后一个阶段，从这里开始不能再取消


class ImportBusy(EditError):
    """已有导入在进行（HTTP 409）。"""

    status = 409


class Cancelled(Exception):
    """用户取消。"""


def _silent(_stage: str, _done: float | None = None, _note: str | None = None) -> None:
    pass


# ---------------------------------------------------------------------- 锁
class FileLock:
    """跨进程的排他锁。用一个空的 SQLite 文件实现：各平台一致，进程异常退出时由操作系统释放，不会留下死锁。

    owner 是参照文件，锁文件沿用它的权限和属主。
    """

    def __init__(self, path: str, owner: str | None = None):
        self.path, self.owner = path, owner
        self._conn: sqlite3.Connection | None = None

    def acquire(self, timeout: float = 5.0) -> bool:
        try:
            c = sqlite3.connect(self.path, timeout=timeout, isolation_level=None, check_same_thread=False)
            c.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            if "locked" in str(e):
                return False
            raise EditError(f"目录不可写，无法导入: {os.path.dirname(self.path)}") from e
        if self.owner:
            _same_owner(self.path, self.owner)
        self._conn = c
        return True

    def release(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def held(self) -> bool:
        """是否有别的进程持有。"""
        if not os.path.exists(self.path):
            return False
        probe = FileLock(self.path)
        try:
            if not probe.acquire(timeout=0):
                return True
        except EditError:
            return False
        probe.release()
        return False


class ImportLock(FileLock):
    """一个数据文件同一时间只能有一个导入。"""

    def __init__(self, db_path: str):
        path = os.path.realpath(db_path)
        super().__init__(path + ".lock", path)


def _same_owner(path: str, ref: str) -> None:
    """新文件沿用原数据文件的权限与属主：用 root 执行命令行导入后，服务账号仍然能读写。"""
    with contextlib.suppress(OSError):
        st = os.stat(ref)
        os.chmod(path, st.st_mode & 0o777)
        if hasattr(os, "chown") and (st.st_uid, st.st_gid) != (os.stat(path).st_uid, os.stat(path).st_gid):
            os.chown(path, st.st_uid, st.st_gid)


def _fsync(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------- 导入事务
class ImportSession:
    """一次成批修改。用法：

        with ImportSession(db_path, report) as s:
            w = s.writer("门店", regions=None)
            ...
            s.commit()

    没有调用 ``commit`` 就退出时，副本被删除，原文件不变。
    """

    def __init__(self, db_path: str, report: Report = _silent):
        if not os.path.exists(db_path):
            raise EditError(f"数据文件不存在: {db_path}（先运行 cngeocoder build）")
        self.path = os.path.realpath(db_path)
        self.report = report
        self.lock = ImportLock(self.path)
        self.tmp = f"{self.path}.import-{os.getpid()}.tmp"
        self.db: sqlite3.Connection = None  # type: ignore[assignment]  进入 with 后可用
        self.reindex = False  # 改了区划编码，收尾时必须重建全文索引
        self.recode: CodeMap | None = None  # 更新了区划：导入期间的在线编辑用的还是旧编码，补上时要换算
        self._writers: list[DatasetWriter] = []

    # ------------------------------------------------------------ 准备
    def __enter__(self) -> ImportSession:
        if not self.lock.acquire():
            raise ImportBusy("已有导入任务在进行，等它结束后再试")
        try:
            for f in glob.glob(glob.escape(self.path) + ".import-*.tmp"):  # 上次异常退出留下的副本
                os.remove(f)
            self._copy()
        except BaseException:
            self.close()
            raise
        return self

    def _copy(self) -> None:
        size = os.path.getsize(self.path)
        free = shutil.disk_usage(os.path.dirname(self.path)).free
        if free < size * 1.5 + 64e6:
            raise EditError(f"磁盘空间不足：导入需要约 {(size * 1.5 + 64e6) / 1e6:.0f} MB，剩余 {free / 1e6:.0f} MB")
        self.report("复制数据文件", 0.0, None)
        self.identity = file_identity(self.path)
        with contextlib.closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as src:
            src.execute("PRAGMA busy_timeout = 10000")
            meta = dict(src.execute("SELECT key, value FROM meta"))
            if meta.get("schema_version") != SCHEMA_VERSION:
                raise EditError(f"数据文件版本不匹配: {meta.get('schema_version')} != {SCHEMA_VERSION}（用当前版本重新建库）")
            self.db = sqlite3.connect(self.tmp, isolation_level=None)
            src.backup(self.db)
        db = self.db
        db.execute("PRAGMA journal_mode = OFF")  # 副本出错就整个丢弃，不需要回滚日志
        db.execute("PRAGMA synchronous = OFF")
        db.execute("PRAGMA cache_size = -262144")
        ensure_schema(db)
        db.execute("BEGIN")
        self.base_seq = db.execute("SELECT COALESCE(MAX(seq), 0) FROM change_log").fetchone()[0]
        row = db.execute("SELECT value FROM meta WHERE key = 'place_seq'").fetchone()
        self.next_id = int(row[0]) if row else db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM place").fetchone()[0]
        self.load_index()

    def load_index(self) -> None:
        """（重新）加载区划词典和边界：导入边界、更新区划之后，后面的数据集要用新的。"""
        index, bindex = read_index(self.db)
        self.indexer = PlaceIndexer(index, bindex)

    # ------------------------------------------------------------ 写
    def writer(self, name: str, **kw) -> DatasetWriter:
        for w in self._writers:
            self.next_id = max(self.next_id, w.next_id)
        w = DatasetWriter(self.db, self.indexer, name, self.next_id, **kw)
        self._writers.append(w)
        return w

    # ------------------------------------------------------------ 提交
    def commit(self) -> dict:
        """整理副本并替换原文件。返回新数据文件的标识与版本。"""
        db = self.db
        self.report("更新索引", None, None)
        if fill_missing_region(db, self.indexer.bindex):
            self.reindex = True
        finalize(db, self.reindex)
        for w in self._writers:
            self.next_id = max(self.next_id, w.next_id)
        data_id = uuid.uuid4().hex
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [("place_seq", str(self.next_id)),
                                                                     ("data_id", data_id)])
        db.execute("COMMIT")
        db.execute("PRAGMA analysis_limit = 1000")
        db.execute("ANALYZE")
        pages, free = (db.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count"))
        if free > pages * 0.2:
            db.execute("VACUUM")
        db.close()
        _fsync(self.tmp)

        self.report(REPLACING, None, None)
        with self._live() as live:
            if file_identity(self.path) != self.identity:
                raise EditError("数据文件在导入期间被替换（重新建库？），本次导入已放弃，请重新导入")
            version, edits = self._catch_up(live)
            _same_owner(self.tmp, self.path)
            try:
                os.replace(self.tmp, self.path)
            except OSError as e:
                raise EditError(f"无法替换数据文件 {self.path}: {e.strerror}。"
                                "如果容器里只挂载了数据文件本身，请改为挂载它所在的目录") from e
        with contextlib.suppress(OSError):  # 目录项落盘（Windows 不支持）
            _fsync(os.path.dirname(self.path))
        self.identity = file_identity(self.path)
        return {"data_id": data_id, "edit_version": version, "edits_replayed": edits}

    @contextlib.contextmanager
    def _live(self) -> Iterator[sqlite3.Connection]:
        """原数据文件的连接，持有写锁：替换完成之前，其他进程的在线编辑在这里排队，拿到锁后会发现文件已换。"""
        c = sqlite3.connect(f"file:{self.path}?mode=rw", uri=True, isolation_level=None)
        try:
            c.execute("PRAGMA busy_timeout = 30000")
            try:
                c.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                if "readonly" not in str(e):
                    raise
                # 数据文件对当前用户只读：不会有以同一身份运行的在线编辑，直接替换
            yield c
        finally:
            c.close()

    def _catch_up(self, live: sqlite3.Connection) -> tuple[int, int]:
        """把复制之后新发生的在线编辑补到副本上，返回 (新版本号, 补上的条数)。"""
        row = live.execute("SELECT value FROM meta WHERE key = 'edit_version'").fetchone()
        version = int(row[0]) + 1 if row else 1
        newer = live.execute("SELECT seq, ts, actor, op, target, data, before FROM change_log WHERE seq > ? "
                             "ORDER BY seq", (self.base_seq,)).fetchall()
        db = sqlite3.connect(self.tmp, isolation_level=None)
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("BEGIN")
        w = Writer(db, self.indexer, self.next_id)
        for r in newer:
            c = _change(r)
            if self.recode:
                for rec in (c["data"], c["before"]):
                    if isinstance(rec, dict) and rec.get("adcode"):
                        rec["adcode"] = self.recode(rec["adcode"])
            try:
                w.apply(c["op"], c["data"] or {}, c["actor"], c["ts"])
            except NotFound:
                pass  # 导入时已随旧数据删掉
            except (EditError, KeyError, ValueError) as e:
                log.warning("导入期间的在线编辑（%s %s）没有补上: %s", c["op"], c["target"], e)
            w.log(c["op"], c["target"], c["data"], c["before"], c["actor"], c["ts"])
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [("edit_version", str(version)),
                                                                     ("place_seq", str(w.next_id))])
        db.execute("COMMIT")
        db.close()
        _fsync(self.tmp)
        return version, len(newer)

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
        for f in (self.tmp, self.tmp + "-journal"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(f)
        self.lock.release()

    def __exit__(self, *_exc) -> None:
        self.close()


# ---------------------------------------------------------------------- 导入操作
def progress(rows: Iterable, report: Report, stage: str, total: int, start: float = 0.0, span: float = 1.0) -> Iterator:
    """逐行产出 (序号, 行)，每两千行报告一次进度（取消也在这时生效）。"""
    n = 0
    report(stage, start, None)
    for n, row in enumerate(rows, 1):
        if n % 2000 == 0:
            report(stage, start + span * min(1.0, n / max(total, 1)), f"{n:,} 行" + (f" / 共 {total:,} 行" if total else ""))
        yield n, row


def import_pack(db_path: str, path: str, actor: str | None = None, report: Report = _silent,
                only: Iterable[str] | None = None, regions: Regions = None) -> dict:
    """导入一个数据包（见 sources/pack.py）。only 限定其中的数据源或数据集名称。"""
    from .sources import AUTO, BY_KEY
    from .sources.pack import Pack

    order = {s.key: i for i, s in enumerate(AUTO)}
    with Pack(path) as pack:
        wanted = set(only) if only is not None else None
        sets = [d for d in pack.datasets if wanted is None or d["name"] in wanted or d.get("source") in wanted]
        if not sets:
            raise EditError("数据包里没有选中的数据集，包含：" + "、".join(d["name"] for d in pack.datasets))
        for d in sets:
            if regions and not _in_scope((d.get("region") or {}).get("adcode"), regions):
                raise Forbidden(f"{d.get('title') or d['name']} 超出授权的数据范围")
        # 先更新区划，再导边界，其他数据才能归到正确的乡镇；地点按可信程度排，后导入的遇到附近同名的就跳过
        sets.sort(key=lambda d: (-1 if d["kind"] == "divisions" else 0 if d["kind"] == "boundaries" else 1,
                                 order.get(d.get("source"), 99)))
        total, done = sum(d["rows"] for d in sets) or 1, 0
        with ImportSession(db_path, report) as s:
            out = []
            for d in sets:
                check_owner(s.db, d["name"], actor, regions)
                info = {k: v for k, v in d.items() if k not in ("file", "rows", "name", "kind")}
                info = {**info, "origin": "source", "created_at": pack.manifest.get("created_at")}
                rows = progress(pack.rows(d), report, f"写入 {d.get('title') or d['name']}", d["rows"], done / total,
                                d["rows"] / total)
                src = BY_KEY.get(d.get("source"))
                known = _known(s, d, pack, src.radius, order[src.key]) if src and src.radius and d.get("bbox") else None
                stats = _write_set(s, d, rows, info, actor, regions, known)
                out.append({"name": d["name"], "title": d.get("title"), "kind": d["kind"], **stats})
                done += d["rows"]
            return {"datasets": out, "missing": pack.manifest.get("missing") or [], **s.commit()}


def _known(s: ImportSession, d: dict, pack: Pack, radius: float, rank: int) -> KnownNames:
    """用户自己的数据、更可信的公开数据里已经有的地点；同级和更低级别的公开数据不参与比较。"""
    from .sources import AUTO

    lower = tuple(f"overture-{x.key}-" for i, x in enumerate(AUTO) if i >= rank and x.regional)
    known = KnownNames(s.db, tuple(d["bbox"]), radius, lower)
    if d["source"] == "pois":
        known.settle("overture-landmarks-", (r.get("name") for r in pack.rows(d)))
    return known


def _write_set(s: ImportSession, d: dict, rows: Iterator, info: dict, actor: str | None, regions: Regions,
               known: KnownNames | None) -> dict:
    if d["kind"] == "divisions":
        from .sources import divisions

        parser = s.indexer.parser
        s.recode, stats = divisions.update(s.db, [r for _, r in rows], d["name"], info, actor)
        s.reindex = True
        s.load_index()
        rekey_memory(s.db, parser, s.indexer.parser)
        return stats
    w = s.writer(d["name"], regions=regions, by_boundary=True, known=known)
    for line, r in rows:
        if d["kind"] == "boundaries":
            w.add_boundary({"properties": r, "geometry": r.get("geometry")}, simplify=0, line=line)
        elif d["kind"] == "roads":
            w.add_road(r, r.get("geometry"), line)
        else:
            w.add_point(r, line)
    stats = w.register(d["kind"], info, actor)
    if d["kind"] == "boundaries":
        s.load_index()
    return stats


def remove_dataset(db_path: str, name: str, actor: str | None = None, report: Report = _silent,
                   regions: Regions = None) -> dict:
    """整体删除一个数据集。"""
    with ImportSession(db_path, report) as s:
        check_owner(s.db, name, actor, regions)
        gone = delete_dataset(s.db, name, s.indexer.parser)
        log_change(s.db, "dataset.delete", name, {"name": name, "rows": gone["rows"]}, gone, actor)
        return {"deleted": gone, **s.commit()}
