"""用户自己的数据文件：导入前的检查，以及导入。

``inspect`` 只读文件开头和若干抽样行，给出识别结果（编码、表头、字段对应、数据类型）、坐标系判断、
存在的问题和预览，供用户确认；``import_file`` 按确认后的设置写入，一个文件就是一个数据集。
坐标系弄错会让全部数据偏移几百米，所以判断不了时不猜，要求用户指明。
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from collections import Counter
from dataclasses import dataclass, field

import shapely
from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points

from . import coords
from .admin import AdminIndex
from .build import PlaceIndexer, _region_text, match_region
from .dataset import KIND_NAMES, MANUAL, check_owner
from .edit import EditError, Regions, region_conflict
from .geo import haversine
from .importer import ImportSession, Report, _silent, progress
from .tabular import (
    FIELDS,
    KIND_FIELDS,
    Table,
    canonical,
    coordsys_in,
    guess_coordsys,
    guess_kind,
    guess_mapping,
    number,
    open_table,
)

MODES = {"replace": "整体替换：删除这个数据集的旧数据，写入文件里的全部行",
         "merge": "增量：按编号更新已有的行、加入新的行，不删除旧数据"}
COORDSYS_NAMES = {"wgs84": "WGS84（GPS、OpenStreetMap）", "gcj02": "GCJ-02（高德、腾讯、国内谷歌地图）",
                  "bd09": "BD-09（百度地图）", "cgcs2000": "CGCS2000（天地图、测绘部门）"}
DEFAULT_WEIGHT = 5  # 用户自己的数据在名称同样匹配时优先于公开数据（权重 0–2）
_CHECK_ROWS = 2000
_MAX_NAME, _MAX_ADDRESS = 200, 500  # 与管理 API 的上限一致
_PROJECTED = "坐标不是经纬度，看起来是投影坐标（米）。请先在 QGIS 等软件里转换成经纬度再导入"
_GEOMETRY = {"roads": ("LineString", "线"), "boundaries": ("Polygon", "面")}
_BAD_NAME = re.compile(r"""[\x00-\x1f/\\?#%&<>"'|]""")


@dataclass
class FileSpec:
    """一个文件的导入设置。没有给出的项自动识别。"""

    path: str
    filename: str | None = None
    name: str | None = None  # 数据集名称，默认取文件名
    kind: str | None = None  # places | roads | boundaries | memory
    mapping: dict[str, str] | None = None  # 字段 → 列名；没写到的字段自动识别，写成空字符串表示不用
    coordsys: str | None = None
    mode: str = "replace"
    sheet: str | None = None
    header_row: int | None = None

    def open(self, index: AdminIndex) -> tuple[Table, str, dict[str, str]]:
        """(文件, 数据类型, 字段对应)。"""
        t = open_table(self.path, self.filename, self.sheet, self.header_row)
        given = self.mapping or {}
        bad = [k for k in given if k not in FIELDS]
        if bad:
            raise EditError(f"未知字段: {'、'.join(bad)}；可用: {'、'.join(FIELDS)}")
        chosen = {k: c for k, c in given.items() if c}
        unknown = [c for c in chosen.values() if c not in t.columns]
        if unknown:
            raise EditError(f"文件里没有这些列: {'、'.join(unknown)}；现有的列: {'、'.join(t.columns)}")
        drop = {*given, *(("lng", "lat") if "location" in chosen else ()), *(("location",) if {"lng", "lat"} & set(chosen) else ())}
        guess = guess_mapping(t.columns, [v for _, v, _ in t.sample()])
        found = {k: c for k, c in guess.items() if k not in drop and c not in chosen.values()} | chosen
        kind = self.kind
        if kind is None:
            regions = {a.name for a in index.by_code.values()}
            kind = guess_kind(t, found, lambda name: name.strip() in regions)
        if kind not in KIND_FIELDS:
            raise EditError(f"数据类型只能是 {'、'.join(f'{k}（{KIND_NAMES[k]}）' for k in KIND_FIELDS)}")
        if kind == "roads" and "name" not in found and "name" not in given and "road" in found:
            found["name"] = found.pop("road")
        return t, kind, {k: c for k, c in found.items() if k in KIND_FIELDS[kind]}


def dataset_name(raw: str) -> str:
    """数据集名称：默认取文件名（去掉扩展名）。名称会出现在网址和日志里，不能含特殊字符。"""
    name = re.sub(r"\s+", " ", raw).strip()
    if not name or len(name) > 60 or _BAD_NAME.search(name) or name in (".", ".."):
        raise EditError("数据集名称应为 1–60 个字，不能包含 / \\ ? # % & < > | 和引号")
    if name == MANUAL or name == "divisions" or name.startswith("overture-"):
        raise EditError(f"“{name}”是保留名称，请换一个")
    return name


def _default_name(filename: str) -> str:
    stem = re.sub(r"(\.(csv|tsv|txt|xlsx|xlsm|json|jsonl|ndjson|geojson|geojsonl))?(\.gz)?$", "", filename, flags=re.I)
    try:
        return dataset_name(_BAD_NAME.sub("_", stem).strip()[:60])
    except EditError:  # 空的，或者恰好是保留名称
        return "导入的数据"


# ---------------------------------------------------------------------- 一行 → 要素
def _geometry(value, given: dict | None) -> dict | None:
    """几何：GeoJSON 要素自带的，或某一列里的 WKT、GeoJSON、WKB（PostGIS 导出的十六进制）。"""
    if value in (None, ""):
        return given
    if isinstance(value, dict):
        return value
    text = re.sub(r"^SRID=\d+;", "", str(value).strip(), flags=re.I)
    try:
        if text.startswith("{"):
            return json.loads(text)
        geom = shapely.from_wkb(text) if re.fullmatch(r"[0-9A-Fa-f]{18,}", text) else shapely.from_wkt(text)
        return mapping(geom)
    except (ValueError, shapely.errors.ShapelyError) as e:
        raise ValueError("几何不是合法的 WKT 或 GeoJSON") from e


def _shape(geometry: dict) -> BaseGeometry:
    try:
        geom = shape(geometry)
    except Exception as e:  # noqa: BLE001 shapely 对非法几何抛的异常类型不统一
        raise ValueError("几何格式有误") from e
    if geom.is_empty:
        raise ValueError("几何是空的")
    if not all(map(math.isfinite, geom.bounds)):
        raise ValueError("几何里有无效的坐标")
    if max(map(abs, geom.bounds[::2])) > 180 or max(map(abs, geom.bounds[1::2])) > 90:
        raise ValueError(_PROJECTED)
    return geom


@dataclass
class Reader:
    """按设置把文件里的行转成可以写入的记录。预检与导入共用，保证看到的就是会写入的。"""

    kind: str
    mapping: dict[str, str]
    coordsys: str | None
    name: str

    def __call__(self, values: dict, geometry: dict | None) -> tuple[dict, dict | None]:
        m = self.mapping
        if geometry is None and "lng" in values and "lat" in values and "lng" not in m and "location" not in m:
            m = {**m, "lng": "lng", "lat": "lat"}  # GeoJSON 点要素的坐标
        row = canonical(values, m)
        geometry = _geometry(row.pop("geometry", None), geometry)
        geom = _shape(geometry) if geometry is not None else None
        system = row.get("coordsys") or self.coordsys or "wgs84"
        row["coordsys"] = coords.CoordSys.parse(coordsys_in(system) or system).value  # 逐行写的认不出时，这一行跳过
        if len(row.get("name", "")) > _MAX_NAME or len(row.get("address", "")) > _MAX_ADDRESS:
            raise ValueError("名称或地址过长，可能是引号、分隔符错位")
        if "uid" in row:
            row["uid"] = f"{self.name}:{row['uid']}"
        if self.kind == "places":
            if geom is not None and row.get("lng") is None:  # 面、线状的地点取形状内的一个点
                p = geom.representative_point()
                row["lng"], row["lat"] = p.x, p.y
            weight = number(row.get("weight"))
            row["weight"] = DEFAULT_WEIGHT if weight is None else weight
        elif self.kind == "memory":
            row["address"] = _region_text(row, row.get("address")) if row.get("address") else None
            row["count"] = max(1.0, number(row.get("count")) or 1)
        return row, geometry


# ---------------------------------------------------------------------- 预检
@dataclass
class _Issues:
    items: dict[str, dict] = field(default_factory=dict)

    def add(self, level: str, message: str, line: int | None = None) -> None:
        it = self.items.setdefault(message, {"level": level, "message": message, "count": 0, "lines": []})
        it["count"] += 1
        if line is not None and len(it["lines"]) < 5:
            it["lines"].append(line)

    def result(self) -> list[dict]:
        order = {"error": 0, "warning": 1, "info": 2}
        return sorted(self.items.values(), key=lambda i: (order[i["level"]], -i["count"]))


def inspect(spec: FileSpec, indexer: PlaceIndexer, db: sqlite3.Connection, regions: Regions = None,
            actor: str | None = None) -> dict:
    """检查文件，返回识别结果、问题和预览。不写任何数据。"""
    t, kind, found = spec.open(indexer.index)
    issues = _Issues()
    name = dataset_name(spec.name) if spec.name else _default_name(t.filename)
    exists = _existing(db, name)
    rows, parsed = [], []
    reader = Reader(kind, found, spec.coordsys, name)
    more = False
    for line, values, geom in t.rows():
        if len(rows) >= _CHECK_ROWS:
            more = True
            break
        rows.append((line, values))
        if any("\ufffd" in v for v in values.values() if isinstance(v, str)):
            issues.add("warning", "有无法识别的字符，文件可能不是用 UTF-8 或 GBK 保存的，请另存为 UTF-8 再导入", line)
        try:
            row, geom = reader(values, geom)
        except ValueError as e:
            wrong = str(e) == _PROJECTED
            issues.add("error" if wrong else "warning", str(e) if wrong else f"{e}，将跳过", line)
            continue
        parsed.append((line, row, geom))
        if "coordsys" in found and values.get(found["coordsys"]) in (None, ""):
            issues.add("warning", f"“{found['coordsys']}”是空的，按 {row['coordsys'].upper()} 处理", line)
        if row.get("lng") is not None and "lng" in found and number(values.get(found["lng"])) == row["lat"]:
            issues.add("info", "经度和纬度写反了，导入时自动对调", line)
    if not rows:
        raise EditError("文件里只有表头，没有数据")
    _check_fields(kind, found, t, parsed, issues)
    system = _coordsys(spec, t, kind, found, parsed, indexer, db)
    if not any(i["level"] == "error" for i in issues.items.values()):
        _check_rows(kind, found, parsed, system["value"], indexer, regions, issues)
    if exists and regions:
        try:
            check_owner(db, name, actor, regions)
        except EditError as e:
            issues.add("error", str(e))
    seen = Counter(r.get("uid") for _, r, _ in parsed if r.get("uid"))
    dup = [u for u, n in seen.items() if n > 1]
    if dup:
        issues.add("warning", f"编号有重复（如 {dup[0].split(':', 1)[1]}），重复的行只写入第一条")
    return {"filename": t.filename, "format": t.format, "encoding": t.encoding, "delimiter": t.delimiter,
            "sheet": t.sheet, "sheets": t.sheets, "header_row": t.header_row if t.tabular else None,
            "columns": t.columns, "geometry": t.geometry_types, "kind": kind, "mapping": found,
            "unused": [c for c in t.columns if c not in found.values() and c not in ("lng", "lat")],
            "fields": [{"key": k, "label": FIELDS[k].label} for k in KIND_FIELDS[kind]],
            "name": name, "exists": exists, "coordsys": system, "checked": len(rows), "more": more,
            "preview": [{"line": n, "values": {c: _short(v.get(c)) for c in t.columns}} for n, v in rows[:10]],
            "issues": issues.result()}


def _short(v) -> str:
    s = "" if v is None else v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= 60 else s[:59] + "…"


def _existing(db: sqlite3.Connection, name: str) -> dict | None:
    """同名数据集的现状：导入时会替换或合并到它。"""
    n = db.execute("SELECT COUNT(*) FROM place WHERE source = ?", (name,)).fetchone()[0]
    try:
        row = db.execute("SELECT kind, info, imported_at FROM dataset WHERE name = ?", (name,)).fetchone()
    except sqlite3.OperationalError:  # 旧版本建的数据文件
        row = None
    if row is None and not n:
        return None
    return {"kind": row[0] if row else None, "rows": n or json.loads(row[1]).get("written", 0) if row else n,
            "imported_at": row[2] if row else None}


def _check_fields(kind: str, found: dict, t: Table, parsed: list, issues: _Issues) -> None:
    """必需的列有没有对应上。"""
    located = "lng" in found and "lat" in found or "location" in found
    geometry = "geometry" in found or bool(t.geometry_types)
    points = any(r.get("lng") is not None for _, r, _ in parsed)
    if kind in ("places", "memory") and not (located or geometry or points):
        issues.add("error", "没有找到经纬度列。请指定经度、纬度对应的列；只有地址没有坐标的数据不能导入")
    if kind == "places" and not {"name", "address", "road_no"} & set(found):
        issues.add("error", "没有找到名称或地址列，请指定")
    if kind == "memory" and "address" not in found:
        issues.add("error", "没有找到地址列，请指定")
    if kind == "roads":
        if "name" not in found:
            issues.add("error", "没有找到道路名称列，请指定")
        if not geometry:
            issues.add("error", "道路需要线状几何（GeoJSON 的 LineString，或一列 WKT）")
    if kind == "boundaries":
        if not {"adcode", "name"} & set(found):
            issues.add("error", "没有找到区划编码或名称列，无法对应到行政区，请指定")
        if not geometry:
            issues.add("error", "边界需要面状几何（GeoJSON 的 Polygon，或一列 WKT）")


def _check_rows(kind: str, found: dict, parsed: list, system: str | None, indexer: PlaceIndexer, regions: Regions,
                issues: _Issues) -> None:
    located = kind in ("places", "memory")
    conflicts = []
    for i, (line, r, g) in enumerate(parsed):
        if not located:
            if g is None:
                issues.add("warning", "缺少几何，将跳过", line)
            elif not str(g.get("type")).endswith(_GEOMETRY[kind][0]):
                issues.add("warning", f"几何不是{_GEOMETRY[kind][1]}，将跳过", line)
            elif kind == "boundaries" and match_region(r, indexer.index) is None:
                issues.add("warning", "认不出对应的行政区，将跳过。优先按区划编码对应，没有编码时按名称", line)
            continue
        lng, lat = r.get("lng"), r.get("lat")
        if lng is None or lat is None:
            issues.add("warning", "没有坐标或坐标格式无法识别，将跳过", line)
        elif abs(lng) > 180 or abs(lat) > 90:
            issues.add("error", _PROJECTED, line)
        elif coords.out_of_china(lng, lat):
            issues.add("warning", "坐标在中国范围以外", line)
        elif i < 300 and (system or r.get("coordsys")):  # 地址写的行政区和坐标是否一致，抽查前面若干行
            code, _ = PlaceIndexer.admin_code(_TextOnly(indexer), r, r.get("address"), lng, lat)
            if code:
                x, y = coords.to_wgs84(lng, lat, r.get("coordsys") or system)
                if region_conflict(indexer.index, indexer.bindex, code, x, y):
                    conflicts.append(line)
        if kind == "places" and not r.get("name") and not r.get("address") and not r.get("road_no"):
            issues.add("warning", "名称和地址都是空的，将跳过", line)
        if kind == "memory" and not r.get("address"):
            issues.add("warning", "地址是空的，将跳过", line)
    if conflicts:
        issues.items["conflict"] = {"level": "warning", "count": len(conflicts), "lines": conflicts[:5],
                                    "message": "坐标不在地址所写的行政区内，请检查坐标、坐标系或地址"}
    if kind == "places" and "uid" not in found:
        issues.add("info", "没有编号列：再次导入时按内容对应，名称或坐标改过的行会当成新的一行。有编号列时建议指定")
    if regions:
        issues.add("info", "只会写入授权范围内的行，其余跳过")


class _TextOnly:
    """只按编码和文字判断行政区（不看坐标），用来和坐标比对。"""

    bindex = None

    def __init__(self, indexer: PlaceIndexer):
        self.by_code, self.parser = indexer.by_code, indexer.parser


# ---------------------------------------------------------------------- 坐标系判断
def _coordsys(spec: FileSpec, t: Table, kind: str, found: dict, parsed: list, indexer: PlaceIndexer,
              db: sqlite3.Connection) -> dict:
    """{value, sure, reason}。value 为 None 表示判断不了，需要用户指明。"""
    options = [{"value": k, "label": v} for k, v in COORDSYS_NAMES.items()]
    if spec.coordsys:
        try:
            value = coords.CoordSys.parse(spec.coordsys).value
        except ValueError as e:
            raise EditError(str(e)) from e
        return {"value": value, "sure": True, "reason": "由你指定", "options": options}
    if "coordsys" in found:
        return {"value": "wgs84", "sure": True, "reason": f"按“{found['coordsys']}”列逐行判断", "options": options}
    named = guess_coordsys(t.columns, found)
    if named:
        return {"value": named, "sure": True, "reason": "列名里写明了坐标系", "options": options}
    guess = compare_coordsys(kind, parsed, indexer, db)
    if guess:
        value, n, dist = guess
        return {"value": value, "sure": True, "options": options,
                "reason": f"与库里 {n} 个同名地点、道路比对，按 {value.upper()} 换算后只差约 {dist:.0f} 米"}
    if t.format == "geojson" or t.geometry_types:
        return {"value": "wgs84", "sure": False, "options": options,
                "reason": "按 GeoJSON 规范推断为 WGS84。如果数据来自高德、百度等国内地图，请改选对应的坐标系"}
    return {"value": None, "sure": False, "options": options,
            "reason": "无法自动判断。从高德、腾讯地图取的坐标选 GCJ-02，百度选 BD-09，GPS 设备选 WGS84"}


def compare_coordsys(kind: str, parsed: list, indexer: PlaceIndexer, db: sqlite3.Connection,
                     limit: int = 200) -> tuple[str, int, float] | None:
    """与库里已有的同名地点、道路比较：分别按三种坐标系换算，看哪一种离得最近。

    三种坐标系彼此相差约 500 米到 1 公里，同一个地点在两份数据里通常只差几十米，几个样本就能区分。
    """
    own = _file_datasets(db)
    systems = ("wgs84", "gcj02", "bd09")
    dists: dict[str, list[float]] = {s: [] for s in systems}
    step = max(1, len(parsed) // limit)
    for _, r, g in parsed[::step]:
        if kind in ("roads", "boundaries"):
            if g is None or kind == "boundaries":
                continue
            p = shape(g)
            p = shapely.line_interpolate_point(p, 0.5, normalized=True) if p.geom_type == "LineString" else p.centroid
            lng, lat = p.x, p.y
        else:
            lng, lat = r.get("lng"), r.get("lat")
        if lng is None or lat is None or coords.out_of_china(lng, lat):
            continue
        near = _same_named(kind, r, lng, lat, indexer, db, own)
        if not near:
            continue
        for s in systems:
            x, y = coords.to_wgs84(lng, lat, s)
            dists[s].append(min(_distance(x, y, target) for target in near))
    n = len(dists["wgs84"])
    if n < 5:
        return None
    med = {s: statistics.median(v) for s, v in dists.items()}
    best, second = sorted(med, key=med.get)[:2]
    return (best, n, med[best]) if med[best] < 150 and med[best] * 2.5 < med[second] else None


def _file_datasets(db: sqlite3.Connection) -> set[str]:
    """从文件导入的数据集。它们的坐标系也是当时选的，万一选错了，拿来核对只会把错的再印证一遍。"""
    try:
        rows = db.execute("SELECT name, info FROM dataset").fetchall()
    except sqlite3.OperationalError:  # 旧版本建的数据文件
        return set()
    return {name for name, info in rows if json.loads(info).get("origin", "file") == "file"}


def _same_named(kind: str, r: dict, lng: float, lat: float, indexer: PlaceIndexer, db: sqlite3.Connection,
                exclude: set[str]) -> list:
    """附近约 3 公里内同名的地点（坐标）和道路（线），不看 exclude 里的数据集。"""
    box = (lng - 0.03, lng + 0.03, lat - 0.03, lat + 0.03)
    names = {str(r["name"])} if r.get("name") else set()
    road = r.get("road")
    if kind == "roads":
        names, road = set(), r.get("name")
    elif not road and r.get("address"):
        road = indexer.parser.parse(_region_text(r, r["address"]), alternatives=0).road
    if not names and not road:
        return []
    rows = db.execute("SELECT p.kind, p.source, p.lng, p.lat, p.geom FROM place_rtree x JOIN place p ON p.id = x.id "
                      "WHERE x.max_lng >= ? AND x.min_lng <= ? AND x.max_lat >= ? AND x.min_lat <= ? "
                      "AND p.name IN (?, ?)", (*box, next(iter(names), ""), road or ""))
    out = []
    for k, source, x, y, geom in rows:
        if source not in exclude:
            out.append(shapely.from_wkb(geom) if k == "road" and geom else (x, y))
    return out


def _distance(lng: float, lat: float, target) -> float:
    if isinstance(target, tuple):
        return haversine(lng, lat, *target)
    p = nearest_points(target, shapely.Point(lng, lat))[0]
    return haversine(lng, lat, p.x, p.y)


# ---------------------------------------------------------------------- 导入
def import_file(db_path: str, spec: FileSpec, actor: str | None = None, report: Report = _silent,
                regions: Regions = None) -> dict:
    """把一个文件写成一个数据集。坐标系判断不了时报错，不猜。"""
    if spec.mode not in MODES:
        raise EditError(f"mode 只能是 {' 或 '.join(MODES)}")
    with ImportSession(db_path, report) as s:
        t, kind, found = spec.open(s.indexer.index)
        name = dataset_name(spec.name or _default_name(t.filename))
        check_owner(s.db, name, actor, regions)
        before = _existing(s.db, name)
        if before and before["kind"] and before["kind"] != kind:
            raise EditError(f"已有同名的数据集“{name}”，类型是{KIND_NAMES[before['kind']]}，请换一个名称")
        checked = inspect(spec, s.indexer, s.db, regions, actor)
        errors = [i["message"] for i in checked["issues"] if i["level"] == "error"]
        if errors:
            raise EditError("；".join(errors))
        system = checked["coordsys"]["value"]
        if system is None:
            raise EditError(f"无法判断坐标系，请指明（{' / '.join(COORDSYS_NAMES)}）")
        total = sum(1 for _ in t.rows())
        reader = Reader(kind, found, system, name)
        w = s.writer(name, replace=spec.mode == "replace", regions=regions)

        def rows():
            for _, (line, values, g) in progress(t.rows(), report, f"写入 {name}", total):
                try:
                    yield line, *reader(values, g)
                except ValueError as e:
                    w.count["rows"] += 1
                    w.skip(line, str(e))

        if kind == "memory":
            w.add_memory(((line, row) for line, row, _ in rows()), system)
        else:
            for line, row, geom in rows():
                if kind == "places":
                    w.add_point(row, line)
                elif kind == "roads":
                    w.add_road(row, geom, line)
                else:
                    w.add_boundary({"properties": row, "geometry": geom}, system, line=line)
        stats = w.register(kind, {"origin": "file", "title": name, "filename": t.filename, "coordsys": system,
                                  "mode": spec.mode, "mapping": found}, actor)
        if not stats["written"] and not stats["kept_edits"]:
            why = "、".join(f"{k} {n} 行" for k, n in stats["reasons"].items()) or "文件里没有数据"
            raise EditError(f"没有可以写入的行（{why}），数据没有改动")
        if kind == "boundaries":
            s.load_index()  # 提交时按新的边界给没有归属的要素补上行政区
        return {"datasets": [{"name": name, "title": name, "kind": kind, "coordsys": system, **stats}], **s.commit()}

