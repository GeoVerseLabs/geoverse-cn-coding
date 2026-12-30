"""Overture Maps：按地区读取开放地图数据，清洗成可以导入的行。

数据是 S3 公开桶上的 GeoParquet，单个主题几十到几百 GB，这里只下载需要的部分：
先用目录（STAC）里的文件范围选文件，再用文件内的行组统计选行组，最后先读小列筛出命中的行，
有命中才下载几何列。一个城市通常只需几十到两百 MB。

需要 pyarrow（pip install "cngeocoder[sources]"）；导入已经生成的数据包则不需要。
"""

from __future__ import annotations

import functools
import io
import itertools
import json
import re
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import quote

import shapely
from shapely import STRtree
from shapely.geometry import mapping
from shapely.geometry.base import BaseGeometry

from ..admin import LEVEL_CITY, LEVEL_DISTRICT, LEVEL_PROVINCE, LEVEL_TOWN, Admin, AdminIndex, is_zone, short_names
from ..boundary import BoundaryIndex
from ..build import _uid
from ..coords import gcj02_to_wgs84
from ..geo import haversine
from .clean import CJK, building_base, clean_name, is_generic_name, split_alternatives, usable
from .http import Http, SourceError

BUCKET = "https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com"
STAC = "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/stac"
THEMES = {"division": "divisions", "division_area": "divisions", "segment": "transportation", "land_use": "base", "infrastructure": "base",
          "water": "base", "land": "base", "building": "buildings", "place": "places"}
BBox = tuple[float, float, float, float]


# ---------------------------------------------------------------------- 读取
class _Sparse(io.RawIOBase):
    """只含已下载区间的只读文件，交给 pyarrow 解码。"""

    def __init__(self, size: int, chunks: list[tuple[int, bytes]]):
        self.size, self.chunks, self.pos = size, chunks, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        self.pos = offset + (0 if whence == 0 else self.pos if whence == 1 else self.size)
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, n: int = -1) -> bytes:
        for start, data in self.chunks:
            i = self.pos - start
            if 0 <= i and i + n <= len(data):
                self.pos += n
                return data[i:i + n]
        raise OSError(f"读取了未下载的区间: {self.pos}+{n}")


def _coalesce(ranges: Iterable[tuple[int, int]], gap: int = 256 << 10) -> list[tuple[int, int]]:
    """相邻的区间合成一个请求。"""
    out: list[list[int]] = []
    for a, b in sorted(ranges):
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


class Overture:
    """一个发布版本的读取器。用完要 close（或用 with）。"""

    def __init__(self, release: str | None = None, workers: int = 16, http: Http | None = None,
                 tick: Callable[[], None] = lambda: None):
        try:
            import pyarrow.compute  # noqa: F401
            import pyarrow.parquet  # noqa: F401
        except ImportError as e:
            raise SourceError('下载 Overture 数据需要 pyarrow：pip install "cngeocoder[sources]"；'
                              "或者在装了它的机器上用 cngeocoder fetch 生成数据包，拿到这里导入（导入不需要 pyarrow）") from e
        self.http = http or Http()
        self.tick = tick  # 每处理完一个行组调用一次，用来报告进度、响应取消
        self.release = release or self._latest()
        self.pool = ThreadPoolExecutor(workers, thread_name_prefix="overture")
        self._footer = functools.lru_cache(maxsize=96)(self._read_footer)

    def __enter__(self) -> Overture:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _latest(self) -> str:
        catalog = json.loads(self.http.get(f"{STAC}/catalog.json"))
        release = catalog.get("latest")
        if not release:
            raise SourceError("Overture 目录里没有最新版本号，请用 --release 指定")
        return release

    @functools.cached_property
    def _manifest(self) -> list[tuple[str, str, BBox]] | None:
        """全部数据文件：(类型, 路径, 范围)。没有这份清单时返回 None，退回逐个文件看统计信息。"""
        try:
            data = json.loads(self.http.get(f"{STAC}/{self.release}/manifest.geojson"))
            return [(f["properties"]["ovt_type"], f["properties"]["rel_path"], tuple(f["bbox"]))
                    for f in data["features"]]
        except (SourceError, KeyError, ValueError):
            return None

    def files(self, typ: str, bbox: BBox) -> list[str]:
        if self._manifest is not None:
            return [p for t, p, b in self._manifest if t == typ and _intersects(b, bbox)]
        out, token = [], ""
        prefix = f"release/{self.release}/theme={THEMES[typ]}/type={typ}/"
        while True:
            url = f"{BUCKET}/?list-type=2&prefix={quote(prefix)}" + (f"&continuation-token={token}" if token else "")
            page = self.http.get(url).decode()
            out += re.findall(r"<Key>([^<]+\.parquet)</Key>", page)
            m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", page)
            if not m:
                break
            token = quote(m.group(1))
        if not out:
            raise SourceError(f"Overture 没有版本 {self.release} 的 {typ} 数据（只保留最近两个版本），去掉 --release 用最新版")
        return out

    def _read_footer(self, path: str):
        """文件大小与 Parquet 元数据（在文件末尾，长度记在最后 8 字节里）。"""
        import pyarrow.parquet as pq

        url = f"{BUCKET}/{path}"
        tail, size = self.http.fetch(url, -(1 << 20))
        n = int.from_bytes(tail[-8:-4], "little") + 8
        if n > len(tail):
            tail = self.http.get(url, size - n, size)
        return size, pq.read_metadata(io.BytesIO(b"PAR1" + tail[-n:]))

    def scan(self, typ: str, bbox: BBox, columns: tuple[str, ...], where: Callable | None = None,
             where_columns: tuple[str, ...] = ()) -> Iterator[dict]:
        """与 bbox 相交的要素。where 接受 pyarrow 表（含 where_columns）返回布尔列，在下载其余列之前就筛掉不要的行。"""
        files = self.files(typ, bbox)
        jobs = []
        for path, (size, md) in zip(files, self.pool.map(self._footer, files), strict=True):
            index = {md.schema.column(i).path: i for i in range(md.num_columns)}
            for rg in range(md.num_row_groups):
                group = md.row_group(rg)

                def bound(col: str, side: str, group=group, index=index):
                    st = group.column(index[f"bbox.{col}"]).statistics
                    return getattr(st, side) if st is not None and st.has_min_max else None

                b = (bound("xmin", "min"), bound("ymin", "min"), bound("xmax", "max"), bound("ymax", "max"))
                if None in b or _intersects(b, bbox):
                    jobs.append((path, size, md, rg))
            self.tick()
        first = tuple(dict.fromkeys(("bbox", *where_columns)))
        for table in self._ordered(lambda j: self._read_group(*j, bbox, first, columns, where), jobs):
            self.tick()
            if table is not None:
                yield from table.to_pylist()

    def _ordered(self, fn: Callable, items: list) -> Iterator:
        """并行执行、按顺序产出；同时在途的数量有限，内存占用不随城市大小增长。"""
        it, pending = iter(items), deque()
        try:
            for x in itertools.islice(it, 24):
                pending.append(self.pool.submit(fn, x))
            while pending:
                yield pending.popleft().result()
                for x in itertools.islice(it, 1):
                    pending.append(self.pool.submit(fn, x))
        finally:
            for f in pending:
                f.cancel()

    def _read_group(self, path: str, size: int, md, rg: int, bbox: BBox, first: tuple[str, ...],
                    columns: tuple[str, ...], where: Callable | None):
        import pyarrow.compute as pc

        table = self._read_columns(path, size, md, rg, first)
        b = table["bbox"]
        mask = functools.reduce(pc.and_, (
            pc.less_equal(pc.struct_field(b, "xmin"), bbox[2]), pc.greater_equal(pc.struct_field(b, "xmax"), bbox[0]),
            pc.less_equal(pc.struct_field(b, "ymin"), bbox[3]), pc.greater_equal(pc.struct_field(b, "ymax"), bbox[1])))
        if where is not None:
            mask = pc.and_(mask, where(table))
        mask = pc.fill_null(mask, False)
        if not pc.any(mask).as_py():
            return None
        rest = tuple(c for c in columns if c not in first)
        out = table.filter(mask).drop_columns(["bbox"])
        if rest:
            more = self._read_columns(path, size, md, rg, rest).filter(mask)
            for c in rest:
                out = out.append_column(c, more[c])
        return out

    def _read_columns(self, path: str, size: int, md, rg: int, columns: tuple[str, ...]):
        import pyarrow.parquet as pq

        group, ranges = md.row_group(rg), []
        for i in range(md.num_columns):
            c = group.column(i)
            if c.path_in_schema.split(".")[0] in columns:
                start = c.data_page_offset
                if c.has_dictionary_page:
                    start = min(start, c.dictionary_page_offset)
                ranges.append((start, start + c.total_compressed_size))
        chunks = [(a, self.http.get(f"{BUCKET}/{path}", a, b)) for a, b in _coalesce(ranges)]
        # pre_buffer 会把相邻区间合并着读，可能读到没有下载的部分
        f = pq.ParquetFile(_Sparse(size, chunks), metadata=md, pre_buffer=False)
        return f.read_row_group(rg, columns=list(columns))


def _intersects(a: BBox, b: BBox) -> bool:
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


def _named(table):
    import pyarrow.compute as pc

    return pc.is_valid(pc.struct_field(table["names"], "primary"))


# ---------------------------------------------------------------------- 名称
def names_of(names: dict | None) -> tuple[str | None, list[str]]:
    """(名称, 别名)：主名称没有中文时用中文译名；别名取简称、曾用名、官方全称。"""
    names = names or {}
    common = dict(names.get("common") or [])
    found = [clean_name(names.get("primary"))]
    found += [clean_name(common.get(k)) for k in ("zh-Hans", "zh-CN", "zh")]
    for rule in names.get("rules") or []:
        if rule.get("language") in (None, "zh", "zh-Hans", "zh-CN"):
            found += [clean_name(v) for v in split_alternatives(rule.get("value"))]
    uniq = [n for n in dict.fromkeys(found) if n]
    if not uniq:
        return clean_name(common.get("zh-Hant")), []
    return uniq[0], uniq[1:]


def region_names(raw: str | None) -> list[str]:
    """区划名称的几种写法：“武汉经济技术开发区（汉南区）”→ [武汉经济技术开发区, 汉南区]。"""
    out = []
    for part in re.split(r"[()（）/]", raw or ""):
        m = re.findall(r"[㐀-鿿·]+", part)
        if m:
            out.append(m[0])
    return list(dict.fromkeys(out))


# ---------------------------------------------------------------------- 地区范围
@dataclass
class Area:
    """要获取的地区：自身的面、下级区县的面，以及能对上编码的乡镇面。"""

    region: Admin
    polygon: BaseGeometry
    parts: list[tuple[Admin, BaseGeometry]]
    elsewhere: tuple[str, ...] = ()  # 其他省市的简称

    def __post_init__(self) -> None:
        shapely.prepare(self.polygon)
        items = [(a.code, a.level, g) for a, g in self.parts if a.level <= LEVEL_DISTRICT]
        if all(code != self.region.code for code, _, _ in items):
            items.append((self.region.code, self.region.level, self.polygon))
        self._index = BoundaryIndex(items)

    @property
    def bbox(self) -> BBox:
        return self.polygon.bounds

    def codes(self, points: list[tuple[float, float]]) -> list[str | None]:
        """每个点所在的区县编码；不在这个地区内的为 None。"""
        return self._index.locate_many([p[0] for p in points], [p[1] for p in points])


_SUBTYPES = {LEVEL_PROVINCE: ("region",), LEVEL_CITY: ("county", "localadmin"),
             LEVEL_DISTRICT: ("localadmin", "county"), LEVEL_TOWN: ("locality", "localadmin")}
_ZONE_SUBTYPES = ("localadmin", "county", "locality", "macrohood", "neighborhood")  # 开发区在 OSM 里没有统一的级别


def fetch_area(ov: Overture, index: AdminIndex, code: str) -> Area:
    """按库里的区划名称和中心点，找出对应的行政区面。"""
    region = index.by_code[code]
    depth = 1 if region.level == LEVEL_DISTRICT else 2
    below = [a for a in index.descendants(code, depth) if a.level in (LEVEL_DISTRICT, LEVEL_TOWN)]
    pts = [(a.lng, a.lat) for a in [region, *below] if a.lng is not None]
    if not pts:
        raise SourceError(f"{region.name}没有中心点坐标，无法确定范围")
    pad = 0.05 if len(pts) > 3 else 0.3
    bbox = (min(p[0] for p in pts) - pad, min(p[1] for p in pts) - pad,
            max(p[0] for p in pts) + pad, max(p[1] for p in pts) + pad)
    subtypes = {"region", "county", "localadmin", "locality"}
    if any(is_zone(a.code) for a in below):
        subtypes.update(_ZONE_SUBTYPES)

    def mainland(t):
        import pyarrow.compute as pc

        return pc.and_(pc.and_(pc.equal(t["country"], "CN"), pc.not_equal(pc.fill_null(t["class"], "land"), "maritime")),
                       pc.is_in(t["subtype"], value_set=_strings(*subtypes)))

    shapes: dict[tuple[str, str], list[BaseGeometry]] = {}
    for r in ov.scan("division_area", bbox, ("names", "subtype", "geometry"), mainland, ("country", "class", "subtype")):
        geom = shapely.from_wkb(r["geometry"])
        for n in region_names((r["names"] or {}).get("primary")):
            shapes.setdefault((r["subtype"], n), []).append(geom)

    def find(a: Admin, inside: BaseGeometry | None = None) -> BaseGeometry | None:
        """同名的面里取包含该区划中心点的；没有中心点时要求唯一。"""
        for sub in _ZONE_SUBTYPES if a.level == LEVEL_DISTRICT and is_zone(a.code) else _SUBTYPES[a.level]:
            for name in _name_forms(a.name):
                cands = shapes.get((sub, name), [])
                if inside is not None:
                    cands = [g for g in cands if inside.contains(g.representative_point())]
                if a.lng is not None:
                    pt = shapely.Point(a.lng, a.lat)
                    cands = [g for g in cands if g.distance(pt) < 0.05] or (cands if inside is not None else [])
                if len(cands) == 1:
                    return cands[0]
                if cands:
                    return min(cands, key=lambda g: g.distance(pt)) if a.lng is not None else None
        return None

    own = find(region)
    parts: list[tuple[Admin, BaseGeometry]] = []
    districts = [region] if region.level == LEVEL_DISTRICT else [a for a in below if a.level == LEVEL_DISTRICT]
    for d in districts:
        g = own if d is region or (len(districts) == 1 and d.name == region.name) else find(d)
        if g is None:
            continue
        parts.append((d, g))
        for t in index.descendants(d.code, 1):
            town = find(t, inside=g)
            if town is not None:
                parts.append((t, town))
    if own is None and parts:
        own = shapely.union_all([g for a, g in parts if a.level == LEVEL_DISTRICT and not is_zone(a.code)])
    if own is None:
        raise SourceError(f"Overture {ov.release} 里没有找到{region.name}的行政区边界，暂时无法按地区获取")
    if region.level != LEVEL_DISTRICT:
        parts.insert(0, (region, own))
    others = {n for a in index.by_code.values() if a.level <= LEVEL_CITY and not a.virtual and not code.startswith(a.code)
              for n in short_names(a.name, a.level)}
    return Area(region, own, parts, tuple(sorted(others)))


def _name_forms(name: str) -> list[str]:
    out = [name]
    if name.endswith("街道办事处"):
        out.append(name[:-3])
    elif name.endswith("地区办事处"):
        out += [name[:-3], name[:-5] + "镇", name[:-5] + "乡"]
    return out


def _strings(*values: str):
    import pyarrow as pa

    return pa.array(values)


def _geojson(geom: BaseGeometry, tolerance: float) -> dict:
    return json.loads(json.dumps(mapping(shapely.set_precision(geom.simplify(tolerance), 1e-6))))


def boundary_rows(area: Area) -> list[dict]:
    return [{"adcode": a.code, "name": a.name, "geometry": _geojson(g, 0.00005)} for a, g in area.parts]


# ---------------------------------------------------------------------- 道路
_ROAD_CLASSES = ("motorway", "trunk", "primary", "secondary", "tertiary", "residential", "living_street",
                 "unclassified", "service", "pedestrian")
_ROAD_NAME = re.compile(r"(?:路|街|道|巷|弄|胡同|高速|快线|快速|环|线|径|条|里|大道[东西南北中])"
                        r"(?:[东西南北中]段|[一二三四五六七八九十]段)?$")
_NOT_ROAD = re.compile(r"匝道|停车|车道|通道|步道|栈道|绿道|跑道|赛道|[出入]口|联络线|铁路|地铁|轨道")


def road_rows(ov: Overture, area: Area, admin_names: set[str]) -> list[dict]:
    """同一区县内同名、相连（或相距不远）的路段合成一条；跨区县的道路在每个区县各有一条。"""
    import pyarrow.compute as pc

    def wanted(t):
        return pc.and_(pc.equal(t["subtype"], "road"), pc.and_(_named(t), pc.is_in(t["class"], value_set=_strings(
            *_ROAD_CLASSES))))

    names, geoms = [], []
    for r in ov.scan("segment", area.bbox, ("names", "geometry"), wanted, ("subtype", "class", "names")):
        name, alias = names_of(r["names"])
        name = next((n for n in [name, *alias] if n and _ROAD_NAME.search(n) and not _NOT_ROAD.search(n)), None)
        if name and not is_generic_name(name) and name not in admin_names:
            names.append(name)
            geoms.append(shapely.from_wkb(r["geometry"]))
    mids = [(p.x, p.y) for p in shapely.line_interpolate_point(geoms, 0.5, normalized=True)] if geoms else []
    groups: dict[tuple[str, str], list[BaseGeometry]] = {}
    for name, geom, code in zip(names, geoms, area.codes(mids), strict=True):
        if code:
            groups.setdefault((code, name), []).append(geom)
    out = []
    for (code, name), lines in sorted(groups.items(), key=lambda kv: kv[0]):
        for k, geom in enumerate(_connect(lines)):
            out.append({"uid": _uid("overture", "road", code, name, k), "name": name, "adcode": code,
                        "geometry": _geojson(geom, 0.00002)})
    return out


def _connect(lines: list[BaseGeometry], gap: float = 0.004) -> list[BaseGeometry]:
    """首尾相接的路段接成一条线；相距 gap 度（约 400 米）以内的视为同一条路（双向分开画的、被路口隔断的）。"""
    merged = shapely.line_merge(shapely.multilinestrings(lines)) if len(lines) > 1 else lines[0]
    parts = list(shapely.get_parts(merged))
    if len(parts) == 1:
        return parts
    root = list(range(len(parts)))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    for a, b in STRtree(parts).query(parts, predicate="dwithin", distance=gap).T:
        root[find(int(a))] = find(int(b))
    clusters: dict[int, list[BaseGeometry]] = {}
    for i, p in enumerate(parts):
        clusters.setdefault(find(i), []).append(p)
    out = [shapely.multilinestrings(c) if len(c) > 1 else c[0] for c in clusters.values()]
    return sorted(out, key=lambda g: (-g.length, g.bounds))


# ---------------------------------------------------------------------- 点
# 收录的类别与权重（同分时权重高的优先）。没列出的不收：路灯、栏杆、树木、河流（线状，不适合用一个点代表），
# 在建与规划用地，以及军事用地、电厂、变电站等不宜公开表示的设施
_LANDMARKS: dict[str, dict[str, float]] = {
    "land_use": {"university": 2, "college": 1.5, "school": 1, "kindergarten": 0.5, "education": 1, "hospital": 2,
                 "clinic": 1, "park": 1.5, "national_park": 2, "nature_reserve": 1, "garden": 0.5, "residential": 1,
                 "commercial": 1, "retail": 1.5, "industrial": 1, "institutional": 1, "works": 1, "plaza": 1,
                 "pedestrian": 1, "stadium": 1.5, "recreation_ground": 0.5, "golf_course": 1, "winter_sports": 1,
                 "theme_park": 2, "zoo": 2, "water_park": 1, "resort": 1, "marina": 1, "religious": 1,
                 "cemetery": 0.5, "driving_school": 0.5},
    "infrastructure": {"subway_station": 2, "railway_station": 2, "airport": 2, "international_airport": 2,
                       "regional_airport": 2, "municipal_airport": 2, "bus_station": 1.5, "bus_stop": 0,
                       "ferry_terminal": 1, "pier": 0.5, "bridge": 0.5, "toll_booth": 0.5, "observation": 1},
    "water": {"lake": 0.5, "reservoir": 0.5, "pond": 0, "water": 0, "bay": 0.5},
    "land": {"peak": 0.5, "volcano": 0.5, "island": 0.5, "islet": 0, "beach": 0.5},
}
_MUST_END = {"bridge": ("桥", "立交"), "toll_booth": ("收费站",), "pier": ("码头", "栈桥"),
             "pond": ("湖", "池", "塘", "潭", "泊"), "water": ("湖", "海", "池", "潭", "泊", "淀", "塘", "水库"),
             "pedestrian": ("街", "广场", "巷", "里")}


def _transit_name(cls: str, name: str) -> tuple[str, list[str]] | None:
    """站点标注通常只有站名（“知春路”“小井”），补上类型才有辨识度，也不会和同名道路、村镇混淆。"""
    if cls == "railway_station":
        return (name if name.endswith("站") else name + "站"), []
    base = re.sub(r"^(?:地铁|公交)|\([^)]*\)$", "", name)
    base = re.sub(r"(?:地铁|轻轨|公交|公共汽车)?(?:首末|总)?站$", "", base)
    if len(base) < 2 or (cls == "bus_stop" and is_generic_name(base)):
        return None
    if cls == "subway_station":
        return base + "地铁站", [base + "站"]
    return base + "公交站", []


def landmark_rows(ov: Overture, area: Area, admin_names: set[str]) -> list[dict]:
    pts = _Points(area, admin_names)
    for typ, classes in _LANDMARKS.items():
        def wanted(t, classes=classes):
            import pyarrow.compute as pc

            return pc.and_(_named(t), pc.is_in(t["class"], value_set=_strings(*classes)))

        for r in ov.scan(typ, area.bbox, ("id", "names", "class", "geometry"), wanted, ("class", "names")):
            cls = r["class"]
            name, alias = names_of(r["names"])
            if name is None or (cls in _MUST_END and not name.endswith(_MUST_END[cls])):
                continue
            if cls in ("subway_station", "railway_station", "bus_stop"):
                made = _transit_name(cls, name)
                if made is None:
                    continue
                name, alias = made
            pts.add(r["id"], name, alias, shapely.from_wkb(r["geometry"]), classes[cls])
    return pts.rows(500)


_SKIP_BUILDING_SUBTYPES = ("military", "outbuilding", "service", "agricultural")
_SKIP_BUILDINGS = ("garage", "garages", "parking", "shed", "roof", "hut", "greenhouse", "carport", "outbuilding", "shelter",
                   "kiosk", "grandstand", "bunker", "service", "toilets", "guardhouse", "transformer_tower", "storage_tank")


def building_rows(ov: Overture, area: Area, admin_names: set[str]) -> list[dict]:
    """有名称的建筑。同一小区、同一写字楼的多栋（“某某花园7号楼”）合成一个点，用去掉楼号的名称。"""
    import pyarrow.compute as pc

    def wanted(t):
        skip = pc.or_(pc.is_in(t["subtype"], value_set=_strings(*_SKIP_BUILDING_SUBTYPES)),
                      pc.is_in(t["class"], value_set=_strings(*_SKIP_BUILDINGS)))
        return pc.and_(_named(t), pc.invert(pc.fill_null(skip, False)))

    pts = _Points(area, admin_names)
    for r in ov.scan("building", area.bbox, ("id", "names", "class", "geometry"), wanted, ("subtype", "class", "names")):
        name, alias = names_of(r["names"])
        if name is None or (r["class"] == "train_station" and not name.endswith("站")):
            continue
        base = building_base(name)
        weight = 1.0 if r["class"] in ("commercial", "office", "hotel", "retail", "stadium", "library") else 0.5
        pts.add(r["id"], base or name, [] if base else alias, shapely.from_wkb(r["geometry"]), weight, part=bool(base))
    return pts.rows(500)


# 别的城市的车站、机场标到了本地（昆山的“上海虹桥火车站”），一定是错的
_TERMINAL = re.compile(r"(?:火车站|高铁站|动车站|客运站|汽车站|机场|航站楼)$")
_POI_LICENSES = {"CDLA-Permissive-2.0", "Apache-2.0", "CC0-1.0", "CC-BY-4.0"}


def poi_rows(ov: Overture, area: Area, admin_names: set[str], min_confidence: float = 0.6) -> list[dict]:
    """商业与公共服务地点。各数据提供方的坐标系不一致：微软来源在中国大陆是 GCJ-02，转成 WGS84；
    AllThePlaces 抓自各品牌官网，坐标系混杂、无法判断，不用。"""
    import pyarrow.compute as pc

    def wanted(t):
        closed = pc.is_in(pc.fill_null(t["operating_status"], "open"), value_set=_strings("permanently_closed"))
        return pc.and_(pc.and_(_named(t), pc.greater_equal(t["confidence"], min_confidence)), pc.invert(closed))

    pts = _Points(area, admin_names)
    for r in ov.scan("place", area.bbox, ("id", "names", "confidence", "addresses", "sources", "geometry"), wanted,
                     ("names", "confidence", "operating_status")):
        origin = {s.get("dataset") for s in r["sources"] or []} - {"Overture"}
        licenses = {s["license"] for s in r["sources"] or [] if s.get("license")}
        if "AllThePlaces" in origin or not licenses <= _POI_LICENSES:
            continue
        name, alias = names_of(r["names"])
        if name is None or len(name) > 40 or (name.startswith(area.elsewhere) and _TERMINAL.search(name)):
            continue
        geom = shapely.from_wkb(r["geometry"])
        if origin == {"Microsoft"}:
            geom = shapely.Point(gcj02_to_wgs84(geom.x, geom.y))
        address = ((r["addresses"] or [{}])[0] or {}).get("freeform")
        pts.add(r["id"], name, alias, geom, round(r["confidence"], 2),
                address=address if address and CJK.search(address) else None)
    return pts.rows(200)


_TRIVIAL = re.compile(r"厕所|公厕|洗手间|卫生间|ATM|取款机|停车场[出入]口|垃圾")


class _Points:
    """收集点要素：剪到地区范围内、去掉没有辨识度的名称、合并同名近邻。"""

    def __init__(self, area: Area, admin_names: set[str]):
        self.area, self.admin_names = area, admin_names
        self.items: list[tuple] = []

    def add(self, uid: str, name: str, alias: list[str], geom: BaseGeometry, weight: float, part: bool = False,
            address: str | None = None) -> None:
        if not usable(name) or name in self.admin_names or _TRIVIAL.search(name):
            return
        alias = [a for a in alias if a != name and usable(a) and a not in self.admin_names]
        self.items.append((uid, name, alias, _anchor(geom), weight, part, address))

    def rows(self, radius: float) -> list[dict]:
        """同名且相距 radius 米以内的只留一个（公交站的两个方向、同一所学校的几块用地、同一小区的多栋楼）。"""
        groups: dict[str, list[list]] = {}
        for item, code in zip(self.items, self.area.codes([i[3] for i in self.items]), strict=True):
            if code is None:
                continue
            for g in groups.setdefault(item[1], []):
                if haversine(*g[0][0][3], *item[3]) <= radius:
                    g.append((item, code))
                    break
            else:
                groups[item[1]].append([(item, code)])
        out = []
        for name, clusters in groups.items():
            for c in clusters:
                whole = [m for m in c if not m[0][5]]  # 有整体要素时用它的位置，只有单栋时取各栋的中心
                if whole:
                    (uid, _, _, (x, y), weight, _, address), code = max(whole, key=lambda m: (m[0][4], m[0][0]))
                else:
                    (uid, _, _, _, weight, _, address), code = min(c, key=lambda m: m[0][0])
                    x = sum(m[0][3][0] for m in c) / len(c)
                    y = sum(m[0][3][1] for m in c) / len(c)
                    uid = _uid("overture", name, uid)
                row = {"uid": uid, "name": name, "lng": round(x, 6), "lat": round(y, 6), "adcode": code, "weight": weight}
                alias = list(dict.fromkeys(a for m in c for a in m[0][2]))
                if alias:
                    row["alias"] = "|".join(alias[:6])
                if address:
                    row["address"] = address
                out.append(row)
        return out


def _anchor(geom: BaseGeometry) -> tuple[float, float]:
    """代表位置：形状的中心；中心落在外面时（环形、弯曲的）取形状上的点。"""
    if geom.geom_type != "Point":
        c = geom.centroid
        geom = c if geom.contains(c) else geom.representative_point()
    return geom.x, geom.y
