"""数据集：成批导入的数据按名称管理，可以整体更新、整体删除，重建数据文件时可以带走。

- 点和道路：数据集名就是 ``place.source``；确认结果和边界没有 source 列，归属记在 ``dataset_item``；
- 同名再次导入 = 更新：删掉上一版再写新版。在线改过、删过的要素以人工修改为准，不会被新版覆盖；
- 全文索引是 contentless 表，删除要素后倒排里留有失效条目（检索时关联 place 表会过滤掉）。
  失效条目多了以后 ``rebuild_fts`` 从倒排里的词位还原 token 重建一遍，不需要重新解析地址；
- 这里的函数都在给定连接上执行，不管事务和文件替换；在线场景由 ``importer`` 在副本上调用。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import Any

from .admin import LEVEL_TOWN, Admin, AdminIndex
from .boundary import BoundaryIndex
from .build import PlaceIndexer, _pick, aggregate_memory, common_tokens, fill_center, read_boundary
from .edit import EditError, Forbidden, NotFound, Regions, Writer, _in_scope
from .geo import haversine
from .parser import AddressParser
from .store import DATASET_SCHEMA, SCHEMA_VERSION, region_tokens

log = logging.getLogger(__name__)

MANUAL = "manual"  # 在线逐条新增的要素的来源名，不是数据集，不能整体覆盖或删除
KIND_NAMES = {"places": "地点", "roads": "道路", "boundaries": "边界", "memory": "确认结果", "divisions": "行政区划"}
_MAX_SAMPLES = 100
_EDIT_OPS = "('place.upsert', 'place.delete')"


# ---------------------------------------------------------------------- 读
def read_index(db: sqlite3.Connection) -> tuple[AdminIndex, BoundaryIndex | None]:
    """从数据文件加载区划词典与边界索引。"""
    index = AdminIndex(read_admins(db), db.execute("SELECT alias, code, kind FROM admin_alias").fetchall())
    b = BoundaryIndex.from_wkb(db.execute("SELECT code, level, geom FROM admin WHERE geom IS NOT NULL"))
    return index, b or None


def read_admins(db: sqlite3.Connection) -> list[Admin]:
    return [Admin(code=c, name=n, level=lv, parent=p, lng=x, lat=y)
            for c, n, lv, p, x, y in db.execute("SELECT code, name, level, parent, lng, lat FROM admin")]


def list_datasets(db: sqlite3.Connection) -> list[dict]:
    """数据文件里的全部数据来源：导入的数据集、建库文件、在线新增（manual）。按导入时间倒序。"""
    rows: dict[str, dict] = {}
    for source, kind, n in db.execute("SELECT source, kind, COUNT(*) FROM place GROUP BY source, kind"):
        rows.setdefault(source or "", {})[kind] = n
    out = []
    try:
        registered = db.execute("SELECT name, kind, info, imported_at, actor FROM dataset").fetchall()
        items = dict(db.execute("SELECT i.dataset, COUNT(DISTINCT COALESCE(m.sample, i.key)) FROM dataset_item i "
                                "LEFT JOIN memory m ON i.kind = 'memory' AND m.key = i.key "
                                "WHERE i.kind != 'memory' OR m.key IS NOT NULL GROUP BY i.dataset"))
    except sqlite3.OperationalError:  # 旧版本建的数据文件，没有导入过
        registered, items = [], {}
    for name, kind, info, ts, actor in registered:
        counts = rows.pop(name, {})
        info = json.loads(info)
        n = sum(counts.values()) if kind in ("places", "roads") else items.get(name) or info.get("rows", 0)
        out.append({**info, "name": name, "kind": kind, "origin": info.get("origin", "file"), "rows": n,
                    "counts": counts, "imported_at": ts, "actor": actor})
    out.sort(key=lambda d: -d["imported_at"])
    for name, counts in sorted(rows.items()):
        out.append({"name": name, "kind": "roads" if set(counts) == {"road"} else "places",
                    "origin": "manual" if name == MANUAL else "build", "rows": sum(counts.values()), "counts": counts,
                    "title": "在线新增" if name == MANUAL else name})
    return out


def iter_fts(db: sqlite3.Connection) -> Iterator[tuple[int, str, str]]:
    """还原全文索引的内容：(要素 id, 名称 token, 地址 token)，按 id 升序，含失效条目。

    contentless 表取不回原文，但倒排记了每个词的行、列、位置，按位置排好就是写入时的 token 序列。
    """
    db.execute("CREATE VIRTUAL TABLE temp.fts_inst USING fts5vocab(main, place_fts, 'instance')")
    try:
        doc, name, addr = None, [], []
        for d, col, term in db.execute("SELECT doc, col, term FROM temp.fts_inst WHERE col != 'region' "
                                       "ORDER BY doc, col, offset"):
            if d != doc:
                if doc is not None:
                    yield doc, " ".join(name), " ".join(addr)
                doc, name, addr = d, [], []
            (name if col == "name" else addr).append(term)
        if doc is not None:
            yield doc, " ".join(name), " ".join(addr)
    finally:
        db.execute("DROP TABLE IF EXISTS temp.fts_inst")


def stale_count(db: sqlite3.Connection) -> tuple[int, int]:
    """(全文索引里的失效条目数, 现存要素数)。"""
    total = db.execute("SELECT COUNT(*) FROM place").fetchone()[0]
    return db.execute("SELECT COUNT(*) FROM place_fts_docsize").fetchone()[0] - total, total


# ---------------------------------------------------------------------- 收尾
def rebuild_fts(db: sqlite3.Connection) -> None:
    """重建全文索引：清掉失效条目，并按 place.adcode 重写行政区 token（区划编码变化、补全区划后需要）。"""
    db.execute("CREATE VIRTUAL TABLE place_fts_new USING fts5 (region, name, addr, content='')")
    tokens = iter_fts(db)
    cur = next(tokens, None)
    rows: list[tuple] = []
    for pid, code in db.execute("SELECT id, adcode FROM place ORDER BY id"):
        while cur is not None and cur[0] < pid:
            cur = next(tokens, None)
        name, addr = cur[1:] if cur is not None and cur[0] == pid else ("", "")
        rows.append((pid, region_tokens(code), name, addr))
        if len(rows) >= 20000:
            db.executemany("INSERT INTO place_fts_new(rowid, region, name, addr) VALUES (?,?,?,?)", rows)
            rows.clear()
    db.executemany("INSERT INTO place_fts_new(rowid, region, name, addr) VALUES (?,?,?,?)", rows)
    tokens.close()
    db.execute("DROP TABLE place_fts")
    db.execute("ALTER TABLE place_fts_new RENAME TO place_fts")


def finalize(db: sqlite3.Connection, reindex: bool = False) -> None:
    """一批修改写完后的整理：必要时重建全文索引，重算高频词，更新统计信息，回收空间。"""
    stale, total = stale_count(db)
    if reindex or stale > max(10000, total * 0.1):
        rebuild_fts(db)
    db.execute("INSERT INTO place_fts(place_fts) VALUES ('optimize')")
    db.execute("INSERT OR REPLACE INTO meta VALUES ('common_tokens', ?)",
               (json.dumps(common_tokens(db), ensure_ascii=False),))


def fill_missing_region(db: sqlite3.Connection, bindex: BoundaryIndex | None) -> int:
    """给没有区划编码的要素按边界补上（先导入了只有坐标的数据，后导入边界）。返回补上的条数；之后要重建全文索引。"""
    rows = db.execute("SELECT id, lng, lat FROM place WHERE adcode IS NULL").fetchall()
    if not rows or not bindex:
        return 0
    codes = bindex.locate_many([r[1] for r in rows], [r[2] for r in rows])
    found = [(c, c[:6] if len(c) >= 6 else None, r[0]) for r, c in zip(rows, codes, strict=True) if c]
    db.executemany("UPDATE place SET adcode = ?, district_code = ? WHERE id = ?", found)
    return len(found)


# ---------------------------------------------------------------------- 写
def ensure_schema(db: sqlite3.Connection) -> None:
    for stmt in DATASET_SCHEMA.split(";\n"):
        if stmt.strip():
            db.execute(stmt)


def edited_uids(db: sqlite3.Connection, name: str) -> dict[str, str]:
    """在线改过或删过的要素 uid → 最后一次操作。数据集整体删除之前的修改不算（删掉重导就是全新的一份）。"""
    row = db.execute("SELECT MAX(seq) FROM change_log WHERE op = 'dataset.delete' AND target = ?", (name,)).fetchone()
    return {uid: op for op, uid in db.execute(
        f"SELECT op, target FROM change_log WHERE op IN {_EDIT_OPS} AND seq > ? ORDER BY seq", (row[0] or 0,))}


def _drop_places(db: sqlite3.Connection, ids: list[tuple[int]]) -> None:
    db.executemany("DELETE FROM place_rtree WHERE id = ?", ids)
    db.executemany("DELETE FROM place WHERE id = ?", ids)


def edited_memory(db: sqlite3.Connection, parser: AddressParser) -> set[str]:
    """在线改过或删过的确认结果写法。这些写法已经由人工接管，数据集更新、删除都不再动它们。"""
    out: set[str] = set()
    for op, target in db.execute("SELECT op, target FROM change_log WHERE op LIKE 'memory.%'"):
        out.update([target] if op == "memory.delete" else parser.parse(target, alternatives=0).memory_keys())
    return out


def rekey_memory(db: sqlite3.Connection, old: AddressParser, new: AddressParser) -> int:
    """区划改名、撤并后，同一个地址的标准写法变了，用旧写法存的确认结果会查不到：补一条新写法的，归属不变。"""
    rows = []
    for row in db.execute("SELECT * FROM memory WHERE sample IS NOT NULL"):
        key = new.parse(row[6], alternatives=0).memory_keys()[-1]
        if key != row[0] and old.parse(row[6], alternatives=0).memory_keys()[-1] == row[0]:
            rows.append((key, *row))
    db.executemany("INSERT OR IGNORE INTO memory VALUES (?,?,?,?,?,?,?)", [(r[0], *r[2:]) for r in rows])
    db.executemany("INSERT OR IGNORE INTO dataset_item SELECT 'memory', ?, dataset FROM dataset_item "
                   "WHERE kind = 'memory' AND key = ?", [r[:2] for r in rows])
    return len(rows)


def _drop_items(db: sqlite3.Connection, name: str, parser: AddressParser) -> int:
    """清掉数据集名下的确认结果与边界。"""
    rows = db.execute("SELECT kind, key FROM dataset_item WHERE dataset = ?", (name,)).fetchall()
    memory = [k for kind, k in rows if kind == "memory"]
    if memory:
        keep = edited_memory(db, parser)
        memory = [k for k in memory if k not in keep]
        db.executemany("DELETE FROM memory WHERE key = ?", [(k,) for k in memory])
    bounds = [(k,) for kind, k in rows if kind == "boundary"]
    db.executemany("UPDATE admin SET geom = NULL WHERE code = ?", bounds)
    db.execute("DELETE FROM dataset_item WHERE dataset = ?", (name,))
    return len(memory) + len(bounds)


def check_owner(db: sqlite3.Connection, name: str, actor: str | None, regions: Regions) -> None:
    """区域管理员只能更新、删除自己导入的数据集：别人的数据集可能包含授权范围外的要素。"""
    if not regions:
        return
    ensure_schema(db)
    row = db.execute("SELECT actor FROM dataset WHERE name = ?", (name,)).fetchone()
    if row is None and db.execute("SELECT 1 FROM place WHERE source = ? LIMIT 1", (name,)).fetchone():
        raise Forbidden(f"“{name}”是建库时导入的数据，只有全局管理员可以更改")
    if row is not None and row[0] != actor:
        raise Forbidden(f"数据集“{name}”由其他人导入，只有全局管理员可以更改")


def delete_dataset(db: sqlite3.Connection, name: str, parser: AddressParser) -> dict:
    """整体删除一个数据集（或某个建库文件带来的全部要素），包括其中在线改过的。返回删除前的登记信息。"""
    if name == MANUAL:
        raise EditError("在线新增的要素不是数据集，请逐条删除")
    ensure_schema(db)
    row = db.execute("SELECT kind, info FROM dataset WHERE name = ?", (name,)).fetchone()
    if row and row[0] == "divisions":
        raise EditError("行政区划不能单独删除：用内置区划重新建库即可恢复")
    ids = db.execute("SELECT id FROM place WHERE source = ?", (name,)).fetchall()
    if row is None and not ids:
        raise NotFound(f"数据集不存在: {name}")
    _drop_places(db, ids)
    n = len(ids) + _drop_items(db, name, parser)
    db.execute("DELETE FROM dataset WHERE name = ?", (name,))
    return {**(json.loads(row[1]) if row else {}), "name": name, "rows": n}


class KnownNames:
    """一个范围内已有地点的名称和位置，用来判断“是不是已经有这个地点了”：附近有同名的就算。"""

    def __init__(self, db: sqlite3.Connection, bbox: tuple[float, float, float, float], radius: float,
                 skip_sources: tuple[str, ...] = ()):
        self.radius = radius
        self.names: dict[str, list[tuple[float, float, str]]] = {}
        self.settled: set[str] = set()
        rows = db.execute("SELECT p.source, p.name, p.alias, p.lng, p.lat FROM place_rtree r JOIN place p ON p.id = r.id "
                          "WHERE r.max_lng >= ? AND r.min_lng <= ? AND r.max_lat >= ? AND r.min_lat <= ? "
                          "AND p.kind = 'poi' AND p.name IS NOT NULL", (bbox[0], bbox[2], bbox[1], bbox[3]))
        for source, name, alias, lng, lat in rows:
            if not (source or "").startswith(skip_sources):
                for n in (name, *(alias.split("|") if alias else ())):
                    self.names.setdefault(n, []).append((lng, lat, source or ""))

    def settle(self, rows: Iterable[dict], weaker: str) -> None:
        """已有的只有一处、新的一批里也只有个别几条在别处的，当成同一个地点，相距再远也以已有的为准。

        商业地点来自用户签到、商家填报，“南山公园”会标到几公里外；连锁店在别处有很多条，不受影响。
        名称前缀为 weaker 的来源（楼宇，很多以租户的品牌命名）不当作依据。
        """
        away: Counter[str] = Counter()
        for r in rows:
            with contextlib.suppress(KeyError, TypeError, ValueError):  # 有问题的行写入时再说明原因
                if r["name"] in self.names and not self.has(r["name"], float(r["lng"]), float(r["lat"])):
                    away[r["name"]] += 1
        self.settled = {n for n, k in away.items()
                        if k <= 2 and sum(not s.startswith(weaker) for *_, s in self.names[n]) == 1}

    def has(self, name: str | None, lng: float, lat: float) -> bool:
        return name in self.settled or any(haversine(lng, lat, x, y) <= self.radius
                                           for x, y, _ in self.names.get(name, ()))


class DatasetWriter:
    """写入一个数据集。``replace`` 为真时先删掉上一版，否则按 uid 新增或覆盖（增量更新）。

    ``regions`` 限定区域管理员只能写入授权范围内的数据；``by_boundary`` 表示区划以边界点落面为准
    （来自公开地图、坐标可靠的数据），否则按“显式编码 > 地址解析 > 边界”确定；``known`` 是已有的更可信的地点，
    附近有同名的就不再写入（公开数据之间互有重复）。
    """

    BATCH = 5000

    def __init__(self, db: sqlite3.Connection, indexer: PlaceIndexer, name: str, next_id: int, *,
                 replace: bool = True, regions: Regions = None, by_boundary: bool = False,
                 known: KnownNames | None = None):
        if name == MANUAL:
            raise EditError(f"数据集名称不能用 {MANUAL}（保留给在线新增的要素）")
        self.db, self.indexer, self.name, self.next_id = db, indexer, name, next_id
        self.regions, self.by_boundary, self.known = regions, by_boundary, known
        ensure_schema(db)
        self._first_id = next_id
        self.edited = edited_uids(db, name)
        self.count: Counter[str] = Counter()
        self.skipped: Counter[str] = Counter()
        self.samples: list[dict] = []  # 跳过的行（行号、原因），只留前面若干条
        self._buf: list[tuple] = []
        if replace:
            old = [(i,) for i, uid in db.execute("SELECT id, uid FROM place WHERE source = ?", (name,))
                   if self.edited.get(uid) != "place.upsert"]
            _drop_places(db, old)
            self.count["removed"] = len(old) + _drop_items(db, name, indexer.parser)

    def skip(self, line: int | None, reason: str, what: Any = None) -> None:
        self.skipped[reason] += 1
        if len(self.samples) < _MAX_SAMPLES:
            self.samples.append({"line": line, "reason": reason, "value": str(what)[:80] if what else None})

    # ------------------------------------------------------------ 点、道路
    def add_point(self, row: dict, line: int | None = None) -> None:
        self.count["rows"] += 1
        label = _pick(row, "name") or _pick(row, "address")
        try:
            if self.by_boundary and self.indexer.bindex:
                with contextlib.suppress(KeyError, TypeError, ValueError):  # 坐标有问题的，由下面的 point 说明原因
                    code = self.indexer.bindex.locate(float(row["lng"]), float(row["lat"]))
                    if code:
                        row = {**row, "adcode": code}
            rec = self.indexer.point(row, self.next_id, self.name)
        except ValueError as e:
            return self.skip(line, str(e), label)
        place = rec[0]
        if not place[2] and not place[4]:
            return self.skip(line, "没有名称也没有门牌号", label)
        if self.known is not None and self.known.has(place[2], place[9], place[10]):
            self.count["duplicates"] += 1
            return
        self._push(rec, line, label)

    def add_road(self, props: dict, geometry: dict | None, line: int | None = None) -> None:
        self.count["rows"] += 1
        label = _pick(props, "name")
        try:
            rec = self.indexer.road(props, geometry, self.next_id, self.name)
        except ValueError as e:
            return self.skip(line, str(e), label)
        self._push(rec, line, label)

    def _push(self, rec: tuple, line: int | None, label: Any) -> None:
        if not _in_scope(rec[0][6], self.regions):
            return self.skip(line, "超出授权的数据范围", label)
        self._buf.append((rec, line, label))
        self.next_id += 1
        if len(self._buf) >= self.BATCH:
            self.flush()

    def flush(self) -> None:
        if not self._buf:
            return
        uids = [rec[0][16] for rec, _, _ in self._buf]
        old: dict[str, int] = {}
        for i in range(0, len(uids), 500):
            part = uids[i:i + 500]
            old.update(self.db.execute(f"SELECT uid, id FROM place WHERE uid IN ({','.join('?' * len(part))})", part))
        drop, rows, seen = [], [], set()
        for rec, line, label in self._buf:
            uid = rec[0][16]
            prev = old.get(uid)
            if uid in self.edited:
                self.count["kept_edits"] += 1
            elif uid in seen or (prev is not None and prev >= self._first_id):
                self.skip(line, "重复行", label)
            else:
                if prev is not None:  # 增量更新，或另一个数据集里的同一要素（区域有重叠）：以这次为准
                    drop.append((prev,))
                    self.count["updated"] += 1
                seen.add(uid)
                rows.append(rec)
        self._buf.clear()
        _drop_places(self.db, drop)
        self.db.executemany(f"INSERT INTO place VALUES ({','.join('?' * 17)})", [r[0] for r in rows])
        self.db.executemany("INSERT INTO place_fts(rowid, region, name, addr) VALUES (?,?,?,?)", [r[1] for r in rows])
        self.db.executemany("INSERT INTO place_rtree VALUES (?,?,?,?,?)", [r[2] for r in rows])
        self.count["written"] += len(rows)

    # ------------------------------------------------------------ 确认结果、边界
    def add_memory(self, rows: Iterable[tuple[int, dict]], coordsys: str) -> None:
        """地址写法 → 确认坐标，rows 是 (行号, 行)。在线改过、删过的写法以人工为准。"""
        parser = self.indexer.parser
        edited = edited_memory(self.db, parser)

        def checked():
            for line, row in rows:
                self.count["rows"] += 1
                address = _pick(row, "address")
                try:
                    lng, lat = float(_pick(row, "lng")), float(_pick(row, "lat"))
                    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
                        raise ValueError
                except (TypeError, ValueError):
                    self.skip(line, "缺少坐标或坐标格式错误", address)
                    continue
                if not address:
                    self.skip(line, "缺少地址")
                    continue
                yield row

        out = []
        for m in aggregate_memory(parser, checked(), coordsys):
            if m[0] in edited:
                self.count["kept_edits"] += 1
            elif not _in_scope(m[5], self.regions):
                self.skip(None, "超出授权的数据范围", m[6])
            else:
                out.append(m)
        self.db.executemany("INSERT OR REPLACE INTO memory VALUES (?,?,?,?,?,?,?)", out)
        self._own("memory", [m[0] for m in out])
        self.count["written"] += len({m[6] for m in out})  # 一个地址存原文和标准写法两条，按地址计数

    def add_boundary(self, feature: dict, coordsys: str = "wgs84", simplify: float = 0.0001,
                     line: int | None = None) -> None:
        import shapely

        self.count["rows"] += 1
        props = feature.get("properties") or {}
        try:
            a, geom = read_boundary(feature, self.indexer.index, coordsys, simplify)
        except ValueError as e:
            return self.skip(line, str(e), _pick(props, "name") or _pick(props, "adcode"))
        if not _in_scope(a.code, self.regions):
            return self.skip(line, "超出授权的数据范围", a.name)
        fill_center(a, geom)
        self.db.execute("UPDATE admin SET geom = ?, lng = ?, lat = ? WHERE code = ?",
                        (shapely.to_wkb(geom), a.lng, a.lat, a.code))
        self._own("boundary", [a.code])
        self.count["written"] += 1

    def _own(self, kind: str, keys: list[str]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO dataset_item VALUES (?,?,?)", [(kind, k, self.name) for k in keys])

    # ------------------------------------------------------------ 登记
    def register(self, kind: str, info: dict, actor: str | None = None) -> dict:
        """写完后登记数据集并记变更日志，返回统计。"""
        self.flush()
        c = self.count
        stats = {"rows": c["rows"], "written": c["written"], "removed": c["removed"], "updated": c["updated"],
                 "kept_edits": c["kept_edits"], "duplicates": c["duplicates"], "skipped": sum(self.skipped.values()),
                 "reasons": dict(self.skipped.most_common())}
        register(self.db, self.name, kind, {**info, **stats}, actor)
        return {**stats, "samples": self.samples}


def register(db: sqlite3.Connection, name: str, kind: str, info: dict, actor: str | None) -> None:
    ensure_schema(db)
    now = int(time.time())
    before = db.execute("SELECT info, imported_at FROM dataset WHERE name = ?", (name,)).fetchone()
    db.execute("INSERT OR REPLACE INTO dataset VALUES (?,?,?,?,?)",
               (name, kind, json.dumps(info, ensure_ascii=False), now, actor))
    old = {**json.loads(before[0]), "imported_at": before[1]} if before else None
    log_change(db, "dataset.import", name, {"name": name, "kind": kind, **info}, old, actor, now)


def log_change(db: sqlite3.Connection, op: str, target: str, data: Any, before: Any, actor: str | None,
               ts: int | None = None) -> None:
    db.execute("INSERT INTO change_log (ts, actor, op, target, data, before) VALUES (?,?,?,?,?,?)",
               (ts or int(time.time()), actor, op, target, json.dumps(data, ensure_ascii=False),
                json.dumps(before, ensure_ascii=False) if before is not None else None))


# ---------------------------------------------------------------------- 区划编码对应
def town_key(name: str) -> str:
    """乡镇名称的比对形式：“沁园街道办事处”“沁园街道”视为同一个，“某某地区办事处”“某某地区”同理。"""
    for suf in ("街道办事处", "地区办事处", "办事处"):
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)] + suf[:-3]
    return name


class CodeMap:
    """把旧区划编码换成新区划里的编码。

    统计局与民政部的乡级编码有大量错位（同一编码指不同的乡镇），所以按“上级 + 名称”对应，不按编码照搬；
    对不上时退到上级，保证结果一定落在正确的区县内。
    """

    def __init__(self, old: Iterable[Admin], index: AdminIndex, known: dict[str, str] | None = None):
        self.old = {a.code: a for a in old}
        self.index = index
        self._memo: dict[str, str | None] = dict(known or {})

    def __call__(self, code: str | None) -> str | None:
        if not code:
            return None
        if code not in self._memo:
            self._memo[code] = self._find(code)
        return self._memo[code]

    def _find(self, code: str) -> str | None:
        a, new = self.old.get(code), self.index.by_code.get(code)
        if a is None or (new is not None and town_key(new.name) == town_key(a.name)):
            return code if new is not None else None
        parent = self(a.parent)
        if new is not None and a.level != LEVEL_TOWN:
            return code  # 县级以上编码稳定，同码异名是改名
        same = [c for c in self.index.children.get(parent or "", ())
                if town_key(self.index.by_code[c].name) == town_key(a.name)]
        return same[0] if len(same) == 1 else parent


# ---------------------------------------------------------------------- 重建时带过来
class Kept:
    """重建数据文件时从旧文件带过来的内容：导入的数据集、在线编辑、确认结果、审核状态（``build --keep``）。

    旧文件里由建库文件带来的要素不带：它们由这次的建库输入提供。
    """

    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.db.execute("PRAGMA busy_timeout = 10000")
        meta = dict(self.db.execute("SELECT key, value FROM meta"))
        if meta.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"{path} 的表结构版本是 {meta.get('schema_version')}，当前为 {SCHEMA_VERSION}，无法直接带过来；"
                             "先用旧版本程序导出在线编辑（cngeocoder edits export），再用 --edits 重放")
        self.edit_version = int(meta.get("edit_version") or 0)
        try:
            self.datasets = {r[0]: r for r in self.db.execute("SELECT * FROM dataset")}
            self.items = self.db.execute("SELECT kind, key, dataset FROM dataset_item").fetchall()
        except sqlite3.OperationalError:
            self.datasets, self.items = {}, []
        self.has_divisions = any(r[1] == "divisions" for r in self.datasets.values())
        self.stats: dict[str, int] = {}
        self._map: CodeMap | None = None

    def close(self) -> None:
        self.db.close()

    def admins(self) -> list[Admin]:
        return read_admins(self.db)

    def aliases(self) -> list[tuple[str, str, str]]:
        return self.db.execute("SELECT alias, code, kind FROM admin_alias").fetchall()

    def _code_map(self, index: AdminIndex) -> CodeMap:
        if self._map is None:
            self._map = CodeMap(self.admins(), index)
        return self._map

    def boundaries(self, index: AdminIndex) -> dict[str, bytes]:
        """导入的边界：新区划编码 → WKB。"""
        cmap, out = self._code_map(index), {}
        for kind, key, _ in self.items:
            if kind != "boundary":
                continue
            new, row = cmap(key), self.db.execute("SELECT geom, level FROM admin WHERE code = ?", (key,)).fetchone()
            if new and row and row[0] and index.by_code[new].level == row[1]:
                out[new] = row[0]
        return out

    def carry_over(self, db: sqlite3.Connection, indexer: PlaceIndexer, next_id: int) -> int:
        cmap = self._code_map(indexer.index)
        db.executemany("INSERT OR REPLACE INTO dataset VALUES (?,?,?,?,?)", list(self.datasets.values()))
        next_id = self._places(db, cmap, next_id)
        owned = []
        for kind, key, name in self.items:
            if kind == "boundary":
                key = cmap(key)
            elif kind == "memory":
                row = self.db.execute("SELECT * FROM memory WHERE key = ?", (key,)).fetchone()
                if row:
                    db.execute("INSERT OR REPLACE INTO memory VALUES (?,?,?,?,?,?,?)", row)
            if key:
                owned.append((kind, key, name))
        db.executemany("INSERT OR REPLACE INTO dataset_item VALUES (?,?,?)", owned)
        if any(kind == "memory" for kind, _, _ in owned):
            rekey_memory(db, AddressParser(AdminIndex(self.admins(), self.aliases())), indexer.parser)
        db.executemany("INSERT OR REPLACE INTO review_state VALUES (?,?,?,?)",
                       self.db.execute("SELECT id, status, ts, actor FROM review_state").fetchall())
        self.stats["datasets"] = len(self.datasets)
        return self._edits(db, indexer, next_id)

    def _places(self, db: sqlite3.Connection, cmap: CodeMap, next_id: int) -> int:
        """数据集里的点和道路（含在线修改后的样子），连同全文索引里的 token 一起搬。"""
        names = [n for n, r in self.datasets.items() if r[1] in ("places", "roads")]
        if not names:
            return next_id
        marks = ",".join("?" * len(names))
        tokens = iter_fts(self.db)
        cur = next(tokens, None)
        n = 0
        for r in self.db.execute(f"SELECT p.*, r.min_lng, r.max_lng, r.min_lat, r.max_lat FROM place p "
                                 f"JOIN place_rtree r ON r.id = p.id WHERE p.source IN ({marks}) ORDER BY p.id", names):
            while cur is not None and cur[0] < r[0]:
                cur = next(tokens, None)
            name, addr = cur[1:] if cur is not None and cur[0] == r[0] else ("", "")
            code = cmap(r[6])
            row = (next_id, *r[1:6], code, code[:6] if code and len(code) >= 6 else None, *r[8:17])
            if db.execute("SELECT 1 FROM place WHERE uid = ?", (row[16],)).fetchone():
                continue
            db.execute(f"INSERT INTO place VALUES ({','.join('?' * 17)})", row)
            db.execute("INSERT INTO place_fts(rowid, region, name, addr) VALUES (?,?,?,?)",
                       (next_id, region_tokens(code), name, addr))
            db.execute("INSERT INTO place_rtree VALUES (?,?,?,?,?)", (next_id, *r[17:21]))
            next_id += 1
            n += 1
        tokens.close()
        self.stats["places"] = n
        return next_id

    def _edits(self, db: sqlite3.Connection, indexer: PlaceIndexer, next_id: int) -> int:
        """按顺序重放在线编辑，变更日志原样带走（之后再导入同名数据集时据此保留人工修改）。"""
        names = set(self.datasets)
        w = Writer(db, indexer, next_id)
        rows = self.db.execute("SELECT * FROM change_log ORDER BY seq").fetchall()
        for _seq, ts, actor, op, target, data, _before in rows:
            if op.startswith("dataset."):
                continue
            if op == "place.upsert":
                src = db.execute("SELECT source FROM place WHERE uid = ?", (target,)).fetchone()
                if src and src[0] in names:
                    continue  # 数据集里的要素搬过来时就是改后的样子
            try:
                w.apply(op, json.loads(data) if data else {}, actor, ts)
            except NotFound:
                pass  # 要删的要素这次没有导入
            except (EditError, KeyError, ValueError) as e:
                log.warning("在线编辑 #%s（%s %s）没有带过来: %s", _seq, op, target, e)
        db.executemany("INSERT OR REPLACE INTO change_log VALUES (?,?,?,?,?,?,?)", rows)
        self.stats["edits"] = len(rows)
        return w.next_id
