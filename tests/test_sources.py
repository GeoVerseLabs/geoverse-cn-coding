"""公开数据源：目录、地区、名称清洗、数据包，以及从开放地图读取一个地区（用内存里的假服务器，不联网）。"""

import io
import json
import zipfile

import pytest
import shapely
from shapely.geometry import shape

from cngeocoder import coords, sources
from cngeocoder.admin import is_zone
from cngeocoder.dataset import list_datasets, read_index
from cngeocoder.edit import EditError, Forbidden
from cngeocoder.engine import Engine, Settings
from cngeocoder.geo import haversine
from cngeocoder.importer import import_pack
from cngeocoder.sources import BY_KEY, DEFAULT, catalog, expand_regions, fetch, overture, resolve_region
from cngeocoder.sources.clean import building_base, clean_name, is_generic_name, is_sensitive, usable
from cngeocoder.sources.http import SourceError
from cngeocoder.sources.pack import Pack, PackWriter, is_pack

from .conftest import square

pa = pytest.importorskip("pyarrow")


# ---------------------------------------------------------------------- 目录、地区
def test_catalog():
    c = catalog()
    assert set(DEFAULT) < {s["key"] for s in c["auto"]} and "divisions" not in DEFAULT
    for s in c["auto"]:  # 许可和署名是硬性要求，每个来源都要写清楚
        assert all(s[k] for k in ("title", "what", "origin", "license", "license_url", "attribution", "homepage")), s["key"]
    for s in c["others"]:
        assert s["license"] and (s["mode"] == "builtin" or s["how"]), s["key"]
    assert BY_KEY["roads"].dataset("4403") == "overture-roads-4403" and BY_KEY["divisions"].dataset(None) == "divisions"


@pytest.mark.parametrize("text, code", [
    ("深圳市", "4403"), ("深圳", "4403"), ("440300", "4403"), ("440305", "440305"), ("深圳市南山区", "440305"), ("北京", "11"),
    ("吉林", "22"), ("吉林市", "2202"), ("广东省", "44"), ("苏州工业园区", "320576"), ("朝阳市", "2113"),
])
def test_resolve_region(admin_index, text, code):
    assert resolve_region(admin_index, text) == code


@pytest.mark.parametrize("text, message", [("鼓楼区", "有多个.*福州市鼓楼区（350102）"), ("没有这个地方", "认不出地区"), ("", "认不出地区"),
                                           ("999999", "未知区划编码")])
def test_unresolved_region(admin_index, text, message):
    with pytest.raises(EditError, match=message):
        resolve_region(admin_index, text)


def test_expand_regions(admin_index):
    assert expand_regions(admin_index, ["4403", "440305", "4403"]) == ["4403", "440305"]
    assert expand_regions(admin_index, ["11"]) == ["11"]  # 直辖市整个作为一个单位
    hubei = expand_regions(admin_index, ["42"])
    assert "4201" in hubei and "429004" in hubei and "4290" not in hubei  # 省直辖的仙桃市自成一个单位
    for code, message in (("81", "港澳台"), ("440305001", "最小按区县导入")):
        with pytest.raises(EditError, match=message):
            expand_regions(admin_index, [code])


# ---------------------------------------------------------------------- 名称清洗
@pytest.mark.parametrize("raw, expect", [
    ("Beijing Zoo 北京动物园", "北京动物园"), ("北京动物园(Beijing Zoo)", "北京动物园"), ("望京SOHO", "望京SOHO"), ("万达广场 B座", "万达广场B座"),
    ("OPPO 体验店", "OPPO体验店"), ("臺灣飯店", "台湾饭店"), ("（云帆大厦）", "云帆大厦"), ("Starbucks", None), ("", None), (None, None),
    ("ལྷ་ས། 拉萨站", "拉萨站"),
])
def test_clean_name(raw, expect):
    assert clean_name(raw) == expect


def test_unusable_names():
    for name in ("北门", "9号楼", "学生宿舍10号楼", "食堂", "图书馆", "A座", "中国", "停车场入口"):
        assert is_generic_name(name) and not usable(name), name
    for name in ("北大", "云帆花园", "测试小学", "东方明珠"):
        assert usable(name), name
    for name in ("某某部队", "城东变电站", "武警支队", "石油储备库"):  # 不宜在公开地图上表示
        assert is_sensitive(name) and not usable(name), name
    assert usable("海军总医院") and usable("空军一号路")


@pytest.mark.parametrize("name, base", [("云帆花园7号楼", "云帆花园"), ("通用时代中心B座", "通用时代中心"), ("锦绣花园-3栋", "锦绣花园"),
                                        ("逸夫楼", None), ("7号楼", None), ("云帆大厦", None)])
def test_building_base(name, base):
    assert building_base(name) == base


# ---------------------------------------------------------------------- 数据包
def pack(path, *datasets) -> str:
    with PackWriter(str(path)) as w:
        for name, kind, rows, info in datasets:
            w.add(name, kind, rows, info)
        w.finish()
    return str(path)


def test_pack_round_trip(tmp_path):
    rows = [{"uid": "1", "name": "甲"}, {"uid": "2", "name": "乙\n丙"}]
    path = pack(tmp_path / "a.zip", ("overture-pois-1101", "places", rows, {"source": "pois", "title": "商业"}))
    assert is_pack(path) and not is_pack(__file__)
    with Pack(path) as p:
        assert p.datasets[0]["rows"] == 2 and list(p.rows(p.datasets[0])) == rows
    with pytest.raises(RuntimeError), PackWriter(str(tmp_path / "b.zip")) as w:
        w.add("x", "places", rows, {})
        raise RuntimeError
    assert [f.name for f in tmp_path.iterdir()] == ["a.zip"]  # 中途失败不留半成品


def _raw_pack(path, manifest, body=b'{"name": "x", "lng": 116.3, "lat": 39.95}\n') -> str:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", manifest if isinstance(manifest, str) else json.dumps(manifest))
        z.writestr("1.jsonl", body)
    return str(path)


def _manifest(**dataset):
    d = {"name": "overture-pois-110108", "kind": "places", "file": "1.jsonl", "rows": 1, "source": "pois", "bbox": [116, 39, 117, 40],
         "region": {"adcode": "110108"}, **dataset}
    return {"format": "cngeocoder-pack", "version": 1, "datasets": [{k: v for k, v in d.items() if v != "去掉"}]}


@pytest.mark.parametrize("manifest, message", [
    ("{oops", "不是有效的数据包"), ("[" * 100000, "不是有效的数据包"), ("[]", "不是 cngeocoder 数据包"), ("1", "不是 cngeocoder 数据包"),
    ({"format": "x"}, "不是 cngeocoder 数据包"), ({**_manifest(), "version": 9}, "格式版本是 9"), ({**_manifest(), "datasets": []}, "没有数据"),
    ({**_manifest(), "datasets": 3}, "清单有误"), ({**_manifest(), "datasets": ["x"]}, "清单有误"), (_manifest(kind="memory"), "清单有误"),
    (_manifest(file="../../etc/passwd"), "清单有误"), (_manifest(name="../x"), "清单有误"), (_manifest(rows="去掉"), "清单有误"),
    (_manifest(rows="1"), "清单有误"), (_manifest(bbox=[1, 2]), "清单有误"), (_manifest(bbox=5), "清单有误"),
    (_manifest(bbox=[1, 2, 3, "x"]), "清单有误"), (_manifest(region="110108"), "清单有误"),
])
def test_bad_packs(tmp_path, mini_db, manifest, message):
    with pytest.raises(EditError, match=message):
        import_pack(mini_db, _raw_pack(tmp_path / "a.zip", manifest))


def test_bad_pack_rows(tmp_path, mini_db):
    for body in (b"[1]\n", b"{oops\n"):
        with pytest.raises(EditError, match="内容损坏"):
            import_pack(mini_db, _raw_pack(tmp_path / "a.zip", _manifest(), body))
    body = b'{"name": "\xe7\x94\xb2"}\n{"name": "\xe4\xba\x91\xe5\xb8\x86\xe5\xba\x97", "lng": 116.3, "lat": 39.95}\n'
    r = import_pack(mini_db, _raw_pack(tmp_path / "a.zip", _manifest(), body))["datasets"][0]
    assert r["written"] == 1 and r["skipped"] == 1  # 个别行有问题只跳过该行


# ---------------------------------------------------------------------- 假的 Overture
RELEASE = "2026-12-16.0"
NAMES = pa.struct([("primary", pa.string()), ("common", pa.map_(pa.string(), pa.string())),
                   ("rules", pa.list_(pa.struct([("variant", pa.string()), ("language", pa.string()), ("value", pa.string())])))])
SOURCES = pa.list_(pa.struct([("dataset", pa.string()), ("license", pa.string())]))
COLUMNS = {
    "division_area": ("subtype", "class", "country"), "segment": ("subtype", "class"), "land_use": ("id", "class"),
    "infrastructure": ("id", "class"), "water": ("id", "class"), "land": ("id", "class"), "building": ("id", "subtype", "class"),
    "place": ("id", "confidence", "operating_status", "addresses", "sources"),
}
TYPES = {"confidence": pa.float64(), "sources": SOURCES, "addresses": pa.list_(pa.struct([("freeform", pa.string())]))}


def parquet(typ, rows, group=1000) -> bytes:
    """rows 是 (名称, 几何, 其余列)。名称可以是字符串，也可以是 {primary, common, rules}。"""
    import pyarrow.parquet as pq

    data = {"names": [], "geometry": [], "bbox": [], **{c: [] for c in COLUMNS[typ]}}
    for i, (name, geometry, extra) in enumerate(rows):
        g = shape(geometry) if isinstance(geometry, dict) else geometry
        data["names"].append(name if isinstance(name, dict) or name is None else {"primary": name})
        data["geometry"].append(shapely.to_wkb(g))
        data["bbox"].append(dict(zip(("xmin", "ymin", "xmax", "ymax"), g.bounds, strict=True)))
        for c in COLUMNS[typ]:
            data[c].append(extra.get(c, f"{typ}-{i}" if c == "id" else None))
    schema = {"names": NAMES, "geometry": pa.binary(), "bbox": pa.struct([(c, pa.float64()) for c in ("xmin", "ymin", "xmax", "ymax")]),
              **{c: TYPES.get(c, pa.string()) for c in COLUMNS[typ]}}
    out = io.BytesIO()
    pq.write_table(pa.table({c: pa.array(v, schema[c]) for c, v in data.items()}), out, row_group_size=group)
    return out.getvalue()


class FakeHttp:
    """只认识事先放好的几个地址；记下请求过的区间。"""

    def __init__(self, files: dict[str, bytes], bounds: dict[str, tuple], manifest: bool = True):
        self.bytes, self.log = 0, []
        self.files = {f"{overture.BUCKET}/{p}": d for p, d in files.items()}
        self.files[f"{overture.STAC}/catalog.json"] = json.dumps({"latest": RELEASE}).encode()
        if manifest:
            self.files[f"{overture.STAC}/{RELEASE}/manifest.geojson"] = json.dumps({"features": [
                {"properties": {"ovt_type": p.split("type=")[1].split("/")[0], "rel_path": p}, "bbox": list(bounds[p])}
                for p in files]}).encode()

    def get(self, url, start=None, end=None) -> bytes:
        return self.fetch(url, start, end)[0]

    def fetch(self, url, start=None, end=None):
        self.log.append((url, start, end))
        if "list-type=2" in url:  # 桶的文件列表，每页一个文件
            prefix = url.split("prefix=")[1].split("&")[0].replace("%3D", "=")
            keys = [k.removeprefix(overture.BUCKET + "/") for k in self.files if prefix in k]
            page = int(url.partition("continuation-token=")[2] or 0)
            more = f"<NextContinuationToken>{page + 1}</NextContinuationToken>" if page + 1 < len(keys) else ""
            return "".join(f"<Key>{k}</Key>" for k in keys[page:page + 1]).encode() + more.encode(), 0
        if url not in self.files:
            raise SourceError(f"下载失败（HTTP 404）: {url}")
        data = self.files[url]
        part = data if start is None else data[start:] if start < 0 else data[start:end]
        self.bytes += len(part)
        return part, len(data)


def path_of(typ, part=0) -> str:
    return f"release/{RELEASE}/theme={overture.THEMES[typ]}/type={typ}/part-{part:05d}.parquet"


HD = (116.30, 39.96)  # 海淀区的中心附近
FAR = {"country": "CN", "subtype": "county"}


def _multi(primary, *rules, **common):
    return {"primary": primary, "common": list(common.items()), "rules": [
        {"variant": v, "language": lang, "value": value} for v, lang, value in rules]}


def dataset(index) -> dict[str, list]:
    """海淀区及周边的一小份开放地图数据。"""
    x, y = HD
    towns = {index.by_code[c].name: index.by_code[c] for c in index.children["110108"]}
    a, b = towns["海淀街道"], towns["四季青地区"]  # 同一个地方，地图上叫“四季青镇”
    osm = [{"dataset": "meta", "license": "CDLA-Permissive-2.0"}]
    shifted = coords.from_wgs84(x, y - 0.03, "gcj02")
    return {
        "division_area": [
            ("海淀区 Haidian", square(x, y, 0.12), {"country": "CN", "subtype": "county", "class": "land"}),
            (a.name, square(a.lng, a.lat, 0.01), {"country": "CN", "subtype": "localadmin"}),
            ("四季青镇", square(b.lng, b.lat, 0.01), {"country": "CN", "subtype": "locality", "class": "land"}),
            ("海淀区", square(x, y, 0.01), {"country": "KR", "subtype": "county"}),
            ("朝阳区", square(125.28, 43.86, 0.1), FAR), ("别处区", square(100, 30, 0.1), FAR)],
        "segment": [
            ("云帆路", {"type": "LineString", "coordinates": [[x, y], [x + 0.01, y]]}, {"subtype": "road", "class": "primary"}),
            ("云帆路", {"type": "LineString", "coordinates": [[x + 0.01, y], [x + 0.02, y]]}, {"subtype": "road", "class": "primary"}),
            ("云帆路", {"type": "LineString", "coordinates": [[x - 0.05, y + 0.05], [x - 0.05, y + 0.06]]}, {"subtype": "road", "class": "primary"}),
            ("云帆路出口匝道", {"type": "LineString", "coordinates": [[x, y], [x, y + 0.01]]}, {"subtype": "road", "class": "primary"}),
            ("人行小路", {"type": "LineString", "coordinates": [[x, y], [x, y + 0.01]]}, {"subtype": "road", "class": "footway"}),
            ("某某铁路", {"type": "LineString", "coordinates": [[x, y], [x, y + 0.01]]}, {"subtype": "rail", "class": "primary"}),
            (None, {"type": "LineString", "coordinates": [[x, y], [x, y + 0.01]]}, {"subtype": "road", "class": "primary"}),
            ("区外路", {"type": "LineString", "coordinates": [[x + 0.2, y], [x + 0.21, y]]}, {"subtype": "road", "class": "primary"})],
        "land_use": [
            (_multi("Yunfan Primary School", ("short", "zh", "云小"), zh="云帆小学"), square(x + 0.02, y + 0.02, 0.001), {"class": "school"}),
            ("云帆花园", square(x + 0.03, y, 0.002), {"class": "residential"}),
            ("某某部队", square(x, y, 0.001), {"class": "residential"}), ("北门", square(x, y, 0.001), {"class": "park"}),
            ("保密单位", square(x, y, 0.001), {"class": "military"}), ("海淀区", square(x, y, 0.001), {"class": "park"})],
        "infrastructure": [
            ("云帆路", {"type": "Point", "coordinates": [x, y]}, {"class": "subway_station"}),
            ("云帆路口东", {"type": "Point", "coordinates": [x, y]}, {"class": "bus_stop"}),
            ("云帆路口东", {"type": "Point", "coordinates": [x + 0.0005, y]}, {"class": "bus_stop"}),
            ("云帆", {"type": "Point", "coordinates": [x, y]}, {"class": "bridge"}),
            ("云帆桥", {"type": "Point", "coordinates": [x, y]}, {"class": "bridge"})],
        "water": [("云帆湖", square(x - 0.03, y, 0.002), {"class": "lake"})],
        "land": [("云帆山", {"type": "Point", "coordinates": [x - 0.04, y]}, {"class": "peak"})],
        "building": [
            ("云帆花园1号楼", square(x + 0.0295, y, 0.0001), {"class": "apartments"}),
            ("云帆花园2号楼", square(x + 0.0305, y, 0.0001), {"class": "apartments"}),
            ("云帆大厦", square(x + 0.01, y + 0.01, 0.0002), {"class": "office", "subtype": "commercial"}),
            ("云帆车库", square(x, y, 0.0002), {"class": "garage"}), ("云帆哨所", square(x, y, 0.0002), {"subtype": "military"})],
        "place": [
            ("云帆咖啡馆", {"type": "Point", "coordinates": [x, y - 0.02]},
             {"confidence": 0.9, "sources": osm, "addresses": [{"freeform": "云帆路8号"}]}),
            ("云帆书店", {"type": "Point", "coordinates": list(shifted)},
             {"confidence": 0.8, "sources": [{"dataset": "Microsoft", "license": "CDLA-Permissive-2.0"}]}),
            ("云帆大厦", {"type": "Point", "coordinates": [x + 0.011, y + 0.01]}, {"confidence": 0.95, "sources": osm}),
            ("可信度低的店", {"type": "Point", "coordinates": [x, y]}, {"confidence": 0.3, "sources": osm}),
            ("云帆旧店", {"type": "Point", "coordinates": [x, y]}, {"confidence": 0.9, "sources": osm, "operating_status": "permanently_closed"}),
            ("云帆连锁店", {"type": "Point", "coordinates": [x, y]}, {"confidence": 0.9, "sources": [{"dataset": "AllThePlaces", "license": "CC0-1.0"}]}),
            ("云帆特许店", {"type": "Point", "coordinates": [x, y]}, {"confidence": 0.9, "sources": [{"dataset": "x", "license": "专有"}]}),
            ("上海虹桥火车站", {"type": "Point", "coordinates": [x, y]}, {"confidence": 0.9, "sources": osm})],
    }


@pytest.fixture(scope="module")
def index(mini_base):
    import sqlite3

    with sqlite3.connect(mini_base) as db:
        return read_index(db)[0]


@pytest.fixture
def http(index, monkeypatch) -> FakeHttp:
    files, bounds = {}, {}
    for typ, rows in dataset(index).items():
        files[path_of(typ)] = parquet(typ, rows, group=2)
        bounds[path_of(typ)] = (73, 18, 135, 54)
        files[path_of(typ, 1)] = parquet(typ, [("欧洲", square(2.3, 48.8, 0.1), {})])
        bounds[path_of(typ, 1)] = (2, 48, 3, 49)
    fake = FakeHttp(files, bounds)
    monkeypatch.setattr(overture, "Http", lambda *_a, **_kw: fake)
    return fake


def by_name(rows) -> dict[str, dict]:
    return {r["name"]: r for r in rows}


def test_fetch_area(index, http):
    with overture.Overture() as ov:
        assert ov.release == RELEASE
        area = overture.fetch_area(ov, index, "110108")
    assert [(a.code[:6], a.level) for a, _ in area.parts][0] == ("110108", 3)
    assert {a.name for a, _ in area.parts} == {"海淀区", "海淀街道", "四季青地区"}
    assert area.bbox == pytest.approx((HD[0] - 0.12, HD[1] - 0.12, HD[0] + 0.12, HD[1] + 0.12))  # 不是韩国那条同名的
    assert area.codes([HD, (120, 30)]) == ["110108", None]
    rows = overture.boundary_rows(area)
    assert rows[0]["adcode"] == "110108" and shape(rows[0]["geometry"]).is_valid
    # 只下载可能相交的文件和行组：欧洲那个文件没有碰，国内文件里远处的行组也没有取几何
    urls = [u for u, _, _ in http.log if u.endswith(".parquet")]
    assert urls and all(u.endswith("part-00000.parquet") for u in urls)


def test_rows(index, http):
    with overture.Overture() as ov:
        area, admin = overture.fetch_area(ov, index, "110108"), set(index.forms)
        roads = overture.road_rows(ov, area, admin)
        marks = by_name(overture.landmark_rows(ov, area, admin))
        buildings = by_name(overture.building_rows(ov, area, admin))
        pois = by_name(overture.poi_rows(ov, area, admin))
    # 首尾相接的两段合成一条，几公里外的同名路另成一条；匝道、步道、铁路、没名称的、区外的都不要
    assert [r["name"] for r in roads] == ["云帆路", "云帆路"] and len({r["uid"] for r in roads}) == 2
    assert shape(roads[0]["geometry"]).length == pytest.approx(0.02, abs=1e-5) and roads[0]["adcode"] == "110108"

    assert set(marks) == {"云帆小学", "云帆花园", "云帆路地铁站", "云帆路口东公交站", "云帆桥", "云帆湖", "云帆山"}
    assert marks["云帆小学"]["alias"] == "云小" and marks["云帆路地铁站"]["alias"] == "云帆路站"
    assert set(buildings) == {"云帆花园", "云帆大厦"}  # 两栋楼合成小区一个点，在两栋楼中间
    assert haversine(buildings["云帆花园"]["lng"], buildings["云帆花园"]["lat"], HD[0] + 0.03, HD[1]) < 2
    assert set(pois) == {"云帆咖啡馆", "云帆书店", "云帆大厦"} and pois["云帆咖啡馆"]["address"] == "云帆路8号"
    assert haversine(pois["云帆书店"]["lng"], pois["云帆书店"]["lat"], HD[0], HD[1] - 0.03) < 1  # 微软来源从 GCJ-02 换算过来


def test_without_manifest(index, http):
    """没有文件清单时，退回到列出桶里的文件（分页），再按各文件的统计信息筛选。"""
    del http.files[f"{overture.STAC}/{RELEASE}/manifest.geojson"]
    with overture.Overture() as ov:
        assert ov.files("place", (0, 0, 1, 1)) == [path_of("place"), path_of("place", 1)]
        assert {a.name for a, _ in overture.fetch_area(ov, index, "110108").parts} == {"海淀区", "海淀街道", "四季青地区"}
        with pytest.raises(SourceError, match="只保留最近两个版本"):
            overture.Overture("2020-01-01.0", http=http).files("place", (0, 0, 1, 1))


def test_no_boundary(index, http):
    with overture.Overture() as ov, pytest.raises(SourceError, match="没有找到朝阳区的行政区边界"):
        overture.fetch_area(ov, index, "110105")


# ---------------------------------------------------------------------- 一键导入：下载 → 数据包 → 写入
def test_fetch_and_import(index, http, mini_db, tmp_path):
    out, seen = str(tmp_path / "hd.zip"), []
    m = fetch(index, ["110108", "110105"], DEFAULT, out, lambda *a: seen.append(a))
    assert [d["name"] for d in m["datasets"]] == [f"overture-{k}-110108" for k in DEFAULT]
    assert len(m["missing"]) == 1 and "朝阳区" in m["missing"][0]  # 有的地区取不到，其余照常
    assert m["datasets"][1]["title"] == "道路（北京市海淀区）" and m["datasets"][1]["license"] == "ODbL-1.0"
    assert m["datasets"][1]["release"] == RELEASE and seen[0][1] == 0 and max(s[1] for s in seen) <= 1

    r = import_pack(mini_db, out, "me")
    stats = {d["name"].split("-")[1]: d for d in r["datasets"]}
    assert r["missing"] == m["missing"] and stats["boundaries"]["written"] == 3 and stats["roads"]["written"] == 2
    assert stats["buildings"]["written"] == 1 and stats["buildings"]["duplicates"] == 1  # 地标里已有“云帆花园”
    assert stats["pois"]["written"] == 2 and stats["pois"]["duplicates"] == 1  # 楼宇里已有“云帆大厦”
    eng = Engine(Settings(db_path=mini_db))
    for text, name in (("北京市海淀区云帆大厦", "云帆大厦"), ("海淀区云帆花园", "云帆花园"), ("云帆路地铁站", "云帆路地铁站")):
        assert eng.geocoder.geocode(text, city="北京")["results"][0]["matched"]["name"] == name
    info = next(d for d in list_datasets(eng.store.conn()) if d["name"] == "overture-roads-110108")
    assert info["origin"] == "source" and info["attribution"].startswith("© OpenStreetMap") and info["region"]["adcode"] == "110108"

    again = {d["name"].split("-")[1]: d for d in import_pack(mini_db, out)["datasets"]}  # 重复导入就是更新，不会越来越多
    assert all(again[k]["written"] == stats[k]["written"] == again[k]["removed"] for k in stats)


def test_user_data_comes_first(index, http, mini_db, tmp_path):
    """用户自己的数据里已有的地点，公开数据里的同名近邻不再写入。"""
    from cngeocoder.userdata import FileSpec, import_file

    own = tmp_path / "店.csv"
    own.write_text(f"名称,经度,纬度\n云帆大厦,{HD[0] + 0.0101},{HD[1] + 0.01}\n", encoding="utf-8")
    import_file(mini_db, FileSpec(path=str(own), coordsys="wgs84"))
    fetch(index, ["110108"], ["buildings"], str(tmp_path / "b.zip"), lambda *_: None)
    r = import_pack(mini_db, str(tmp_path / "b.zip"))["datasets"][0]
    assert r["duplicates"] == 1 and r["written"] == 1


def test_import_part_of_pack(index, http, mini_db, tmp_path):
    out = str(tmp_path / "hd.zip")
    fetch(index, ["110108"], ["roads", "landmarks"], out, lambda *_: None)
    assert [d["name"] for d in import_pack(mini_db, out, only=["roads"])["datasets"]] == ["overture-roads-110108"]
    with pytest.raises(EditError, match="没有选中的数据集，包含：overture-roads-110108、overture-landmarks-110108"):
        import_pack(mini_db, out, only=["pois"])
    with pytest.raises(Forbidden, match="超出授权的数据范围"):
        import_pack(mini_db, out, regions=("110105",))
    with pytest.raises(Forbidden, match="由其他人导入"):  # 全局管理员导入过的，区域管理员不能覆盖
        import_pack(mini_db, out, "海淀", regions=("110108",))
    assert len(import_pack(mini_db, out, "海淀", only=["landmarks"], regions=("110108",))["datasets"]) == 1


def test_fetch_arguments(index, http, tmp_path):
    out = str(tmp_path / "x.zip")
    for codes, keys, message in ((["110108"], ["nope"], "未知数据源: nope"), ([], ["roads"], "需要指定地区"),
                                 (["110105"], ["roads"], "没有找到朝阳区的行政区边界")):
        with pytest.raises(EditError, match=message):
            fetch(index, codes, keys, out, lambda *_: None)
    assert not list(tmp_path.iterdir())


def test_cancel_while_downloading(index, http, tmp_path):
    def stop(stage, *_):
        if "道路" in stage:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fetch(index, ["110108"], ["roads"], str(tmp_path / "x.zip"), stop)
    assert not list(tmp_path.iterdir())


def test_pyarrow_is_optional(monkeypatch):
    """没装 pyarrow 时说明怎么装，以及不装的办法；导入数据包不需要它。"""
    import sys

    from cngeocoder import jobs

    monkeypatch.setitem(sys.modules, "pyarrow.compute", None)
    with pytest.raises(SourceError, match="cngeocoder fetch"):
        overture.Overture()
    monkeypatch.setattr(jobs, "find_spec", lambda _name: None)
    assert "cngeocoder\\[sources\\]".replace("\\", "") in jobs.missing_dependency(DEFAULT)
    assert jobs.missing_dependency(["divisions"]) is None


def test_zones_exist(admin_index):
    assert is_zone("320576") and not is_zone("320505") and sources.region_title(admin_index, "440305") == "广东省深圳市南山区"
