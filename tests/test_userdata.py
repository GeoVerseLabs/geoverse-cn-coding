"""导入用户自己的文件：预检（字段、坐标系、问题提示）与写入（地点、道路、边界、确认结果）。"""

import csv
import json
import sqlite3

import pytest

from cngeocoder import coords
from cngeocoder.dataset import list_datasets
from cngeocoder.edit import EditError
from cngeocoder.engine import Engine, Settings
from cngeocoder.geo import haversine
from cngeocoder.userdata import FileSpec, dataset_name, import_file, inspect

from .conftest import ROAD_LAT0, ROAD_LNG, STEP, square
from .samples import collection, feature, line, point, xlsx


def write(folder, name, content) -> str:
    """content 是行列表（写成 CSV）、字典（写成 JSON）或文本。"""
    p = folder / name
    if isinstance(content, list) and content and isinstance(content[0], (list, tuple)):
        with open(p, "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(content)
    else:
        p.write_text(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False), encoding="utf-8")
    return str(p)


@pytest.fixture
def check(mini_base, tmp_path):
    """预检一个文件。基础库只读，各测试共用。"""
    eng = Engine(Settings(db_path=mini_base))

    def run(name, content, regions=None, **kw):
        path = content if name is None else write(tmp_path, name, content)
        return inspect(FileSpec(path=path, **kw), eng.indexer, eng.store.conn(), regions, "me")

    return run


@pytest.fixture
def load(mini_db, tmp_path):
    """导入一个文件，返回 (该数据集的统计, 加载了新数据的引擎)。"""
    def run(name, content, regions=None, actor="me", **kw):
        path = content if name is None else write(tmp_path, name, content)
        r = import_file(mini_db, FileSpec(path=path, **kw), actor, regions=regions)
        return r["datasets"][0], Engine(Settings(db_path=mini_db))

    run.db = mini_db
    return run


def messages(checked, level=None):
    return [i["message"] for i in checked["issues"] if level in (None, i["level"])]


# ---------------------------------------------------------------------- 预检
def test_inspect_excel(check, tmp_path):
    path = xlsx(tmp_path / "门店.xlsx", {
        "门店": [["华北门店清单"], ["门店编号", "店名", "详细地址", "经度", "纬度", "店长电话"],
               ["S01", "甲店", "北京市海淀区测试路21号", ROAD_LNG, ROAD_LAT0 + 21 * STEP, "13800000000"],
               ["S02", "乙店", "北京市海淀区测试路31号", ROAD_LNG, ROAD_LAT0 + 31 * STEP, None]],
        "说明": [["说明"]]})
    c = check(None, path)
    assert c["format"] == "xlsx" and c["sheets"] == ["门店", "说明"] and c["header_row"] == 2
    assert c["name"] == "门店" and c["exists"] is None and c["kind"] == "places" and c["checked"] == 2 and not c["more"]
    assert c["mapping"] == {"uid": "门店编号", "name": "店名", "address": "详细地址", "lng": "经度", "lat": "纬度"}
    assert c["unused"] == ["店长电话"]  # 没有对应到字段的列（可能是个人信息）不导入，明确告诉用户
    assert c["preview"][0]["line"] == 3 and c["preview"][0]["values"]["店名"] == "甲店"
    assert not messages(c, "error") and c["coordsys"]["value"] is None and not c["coordsys"]["sure"]


def test_mapping_override(check):
    rows = [["名称", "分店", "经度", "纬度", "地址"], ["品牌", "甲店", 116.3, 39.96, "某地"]]
    c = check("a.csv", rows, mapping={"name": "分店", "address": ""}, coordsys="wgs84")
    assert c["mapping"] == {"name": "分店", "lng": "经度", "lat": "纬度"} and set(c["unused"]) == {"名称", "地址"}
    with pytest.raises(EditError, match="文件里没有这些列: 店名"):
        check("a.csv", rows, mapping={"name": "店名"})
    with pytest.raises(EditError, match="未知字段: nam"):
        check("a.csv", rows, mapping={"nam": "分店"})
    # 指定了合并的坐标列，就不再用自动识别的两列；反过来也一样
    both = [["名称", "坐标", "x", "y"], ["甲", "116.3,39.96", 1, 2]]
    assert check("b.csv", both, mapping={"location": "坐标"}, coordsys="wgs84")["mapping"] == {"name": "名称", "location": "坐标"}


KNOWN = [("测试大厦", ROAD_LNG + 0.0002, ROAD_LAT0 + 21 * STEP), ("月光花园", 116.47, 39.92), ("晨曦中心", 121.55, 31.22),
         ("星光广场", 125.28, 43.86), ("星光便利店", ROAD_LNG - 0.0012, ROAD_LAT0 + 21 * STEP), ("北京晨光体育场", 116.32, 39.96)]


@pytest.mark.parametrize("system", ["wgs84", "gcj02", "bd09"])
def test_coordsys_by_comparison(check, system):
    """没有写明坐标系时，与库里的同名地点比对。"""
    rows = [["名称", "经度", "纬度"]] + [[n, *coords.from_wgs84(x, y, system)] for n, x, y in KNOWN]
    c = check("a.csv", rows)["coordsys"]
    assert c["value"] == system and c["sure"] and f"按 {system.upper()} 换算" in c["reason"]
    # 同名地点太少时不下结论
    assert check("b.csv", rows[:5])["coordsys"]["value"] is None


def test_coordsys_ignores_imported_files(load, tmp_path):
    """第一次选错了坐标系，再传同一份文件时，不能拿写错的那份来印证。"""
    def again(name, eng):
        return inspect(FileSpec(path=str(tmp_path / name)), eng.indexer, eng.store.conn(), None, "me")["coordsys"]

    rows = [["名称", "经度", "纬度"]] + [[n, *coords.from_wgs84(x, y, "gcj02")] for n, x, y in KNOWN]
    _, eng = load("a.csv", rows, coordsys="wgs84")
    assert again("a.csv", eng)["value"] == "gcj02"
    # 同名地点全都来自自己导入的文件：不下结论
    _, eng = load("b.csv", [rows[0]] + [[f"自有网点{i}号", 116.3 + i * 0.01, 39.9] for i in range(8)], coordsys="wgs84")
    assert again("b.csv", eng)["value"] is None


def test_coordsys_by_column(check):
    row = ["甲", 116.3, 39.96]
    assert check("a.csv", [["名称", "经度(GCJ02)", "纬度(GCJ02)"], row])["coordsys"]["value"] == "gcj02"
    assert check("a.csv", [["名称", "bd_lng", "bd_lat"], row], mapping={"lng": "bd_lng", "lat": "bd_lat"})["coordsys"]["sure"] is False
    assert check("a.csv", [["名称", "百度经度", "百度纬度"], row])["coordsys"]["value"] == "bd09"
    assert check("a.csv", [["名称", "经度", "纬度"], row], coordsys="cgcs2000")["coordsys"]["value"] == "cgcs2000"
    with pytest.raises(EditError, match="不支持的坐标系"):
        check("a.csv", [["名称", "经度", "纬度"], row], coordsys="北京54")
    geo = check("a.geojson", collection(feature(point(116.3, 39.96), name="甲")))["coordsys"]
    assert geo["value"] == "wgs84" and not geo["sure"]  # 按规范推断，提醒用户确认


def test_coordsys_per_row(load):
    glng, glat = coords.from_wgs84(ROAD_LNG, ROAD_LAT0, "gcj02")
    d, eng = load("a.csv", [["名称", "经度", "纬度", "坐标系"], ["逐行甲", glng, glat, "高德"], ["逐行乙", glng, glat, "GCJ-02"],
                            ["逐行丙", ROAD_LNG, ROAD_LAT0, ""], ["逐行丁", ROAD_LNG, ROAD_LAT0, "北京54"]])
    assert d["written"] == 3 and d["reasons"] == {"不支持的坐标系: 北京54": 1}
    rows = eng.store.conn().execute("SELECT name, lng, lat FROM place WHERE source = 'a'").fetchall()
    assert len(rows) == 3 and all(haversine(x, y, ROAD_LNG, ROAD_LAT0) < 1 for _, x, y in rows)


def test_issues(check):
    good = ["甲", "北京市海淀区测试路21号", 116.3, 39.952, "1"]
    c = check("a.csv", [["名称", "地址", "经度", "纬度", "编号"], good,
                        ["写反", "", 39.952, 116.3, "2"], ["没坐标", "", "", "", "3"], ["", "", 116.3, 39.952, "4"],
                        ["国外", "", 2.35, 48.85, "5"], ["不一致", "北京市海淀区测试路21号", 121.5, 31.2, "6"],
                        ["编号重复", "", 116.3, 39.952, "1"], ["乱码\ufffd", "", 116.3, 39.952, "8"]], coordsys="wgs84")
    by_text = {i["message"]: i for i in c["issues"]}

    def found(text):
        return next(i for m, i in by_text.items() if text in m)

    assert found("写反了")["lines"] == [3] and found("没有坐标")["lines"] == [4] and found("都是空的")["lines"] == [5]
    assert found("中国范围以外")["lines"] == [6] and found("坐标不在地址所写的行政区内")["lines"] == [7]
    assert "如 1" in found("编号有重复")["message"] and found("无法识别的字符")["lines"] == [9]
    assert not messages(c, "error")


@pytest.mark.parametrize("name, content, message", [
    ("a.csv", [["名称", "地址"], ["甲", "北京市海淀区测试路1号"]], "没有找到经纬度列"),
    ("a.csv", [["类别", "经度", "纬度"], ["甲", 116.3, 39.9]], "没有找到名称或地址列"),
    ("a.csv", [["名称", "x", "y"], ["甲", 39500000, 4400000]], "投影坐标"),
    ("a.geojson", collection(feature(line((116.3, 39.9), (116.4, 39.9)), 等级="主干路")), "没有找到道路名称列"),
    ("a.geojson", collection(feature(line((500000, 4400000), (500100, 4400000)), name="甲路")), "投影坐标"),
    ("a.geojson", collection(feature(square(116.3, 39.9, 0.1), adcode="999999")), None),
])
def test_blocking_errors(check, load, name, content, message):
    if message:
        assert any(message in m for m in messages(check(name, content), "error"))
        with pytest.raises(EditError, match=message):
            load(name, content, coordsys="wgs84")
    else:  # 不是整个文件的问题，但没有一行能写入
        assert "认不出对应的行政区" in messages(check(name, content), "warning")[0]
        with pytest.raises(EditError, match="没有可以写入的行.*认不出对应的行政区"):
            load(name, content)
    with sqlite3.connect(load.db) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'dataset'").fetchone() or not \
            db.execute("SELECT COUNT(*) FROM dataset").fetchone()[0]


# ---------------------------------------------------------------------- 写入
def test_import_places(load):
    glng, glat = coords.from_wgs84(ROAD_LNG + 0.001, ROAD_LAT0 + 0.003, "gcj02")
    rows = [["店名", "经度", "纬度", "区划代码", "门店编号", "别名"], ["云帆书店", glng, glat, "110108", "7", "云帆|帆书"],
            ["缺坐标的店", "", "", "", "8", ""]]
    d, eng = load("门店.csv", rows, coordsys="gcj02")
    assert (d["name"], d["written"], d["skipped"], d["coordsys"]) == ("门店", 1, 1, "gcj02")
    assert d["samples"] == [{"line": 3, "reason": "缺少坐标或坐标格式错误", "value": "缺坐标的店"}]
    r = eng.geocoder.geocode("海淀区云帆书店")["results"][0]
    assert r["matched"]["name"] == "云帆书店" and r["confidence"] >= 0.8
    assert haversine(r["location"]["lng"], r["location"]["lat"], ROAD_LNG + 0.001, ROAD_LAT0 + 0.003) < 1
    rec = eng.manager.list_places(q="云帆书店")["items"][0]
    assert rec["uid"] == "门店:7" and rec["alias"] == ["云帆", "帆书"] and rec["weight"] == 5
    info = list_datasets(eng.store.conn())[0]
    assert info["name"] == "门店" and info["origin"] == "file" and info["rows"] == 1 and info["actor"] == "me"


def test_geometry_becomes_point(load):
    """小区、园区的面按形状内的一个点写入。"""
    d, eng = load("小区.geojson", collection(feature(square(ROAD_LNG, ROAD_LAT0 + 0.002, 0.001), name="云帆花园")))
    r = eng.geocoder.geocode("云帆花园", city="北京市")["results"][0]
    assert d["written"] == 1 and haversine(r["location"]["lng"], r["location"]["lat"], ROAD_LNG, ROAD_LAT0 + 0.002) < 5


def test_import_roads(load):
    new = ((ROAD_LNG - 0.01, ROAD_LAT0 + 0.02), (ROAD_LNG + 0.01, ROAD_LAT0 + 0.02))
    d, eng = load("道路.geojson", collection(feature(line(*new), 路名="云帆大道"), feature(point(116.3, 39.9), 路名="不是线")))
    assert d["kind"] == "roads" and d["written"] == 1 and d["skipped"] == 1
    assert eng.geocoder.geocode("北京市海淀区云帆大道")["results"][0]["matched"]["name"] == "云帆大道"
    assert "云帆大道" in eng.reverse.reverse(ROAD_LNG, ROAD_LAT0 + 0.0202)["formatted_address"]
    # 表格里的一列 WKT 也可以；同名再次导入即更新
    wkt = f"LINESTRING({new[0][0]} {new[0][1]},{new[1][0]} {new[1][1]})"
    d, _ = load("道路.csv", [["道路名称", "wkt"], ["云帆大道", wkt], ["空几何路", "LINESTRING EMPTY"], ["坏几何路", "LINE(1 2"]],
                coordsys="wgs84")
    assert d["kind"] == "roads" and d["removed"] == 1 and d["written"] == 1 and d["skipped"] == 2


def test_import_boundaries(load):
    # 按编码、按名称都能对应；认不出的跳过
    d, eng = load("边界.geojson", collection(
        feature(square(116.20, 39.70, 0.02), 区划代码="110106", 名称="丰台区"),
        feature(square(121.55, 31.22, 0.05), 名称="浦东新区"),
        feature(square(100, 30, 0.1), 名称="某某区")))
    assert d["kind"] == "boundaries" and d["written"] == 2 and d["reasons"] == {"认不出对应的行政区": 1}
    assert eng.boundaries.locate(116.20, 39.70) == "110106" and eng.boundaries.locate(121.55, 31.22) == "310115"
    assert "丰台区" in eng.reverse.reverse(116.20, 39.70)["formatted_address"]
    assert [d["rows"] for d in list_datasets(eng.store.conn()) if d["name"] == "边界"] == [2]


def test_import_memory(load):
    """确认结果：地址写法对应到坐标。个别行有问题时跳过那一行，不影响其余的。"""
    x, y = ROAD_LNG + 0.002, ROAD_LAT0 + 0.006
    d, eng = load("签收.csv", [["省市", "地址", "经度", "纬度", "签收次数", "坐标系"],
                             ["北京市", "海淀区测试路蓝色铁门", x, y, 5, "wgs84"], ["北京市", "海淀区测试路蓝色铁门", x, y, "", ""],
                             ["", "", x, y, 1, ""], ["北京市", "海淀区测试路蓝色铁门", "无", y, 1, ""],
                             ["北京市", "海淀区测试路绿色铁门", x, y, 1, "未知"], ["北京市", "长" * 600, x, y, 1, ""]])
    assert d["kind"] == "memory" and d["rows"] == 6 and d["written"] == 1 and d["skipped"] == 4
    assert d["reasons"]["不支持的坐标系: 未知"] == 1
    r = eng.geocoder.geocode("北京市海淀区测试路蓝色铁门")["results"][0]
    assert r["confidence"] >= 0.8 and haversine(r["location"]["lng"], r["location"]["lat"], x, y) < 1
    assert [d["rows"] for d in list_datasets(eng.store.conn()) if d["name"] == "签收"] == [1]


@pytest.mark.parametrize("geometry", [
    None, "x", [], {}, {"type": "Polygon"}, {"type": "Polygon", "coordinates": []}, {"type": "Polygon", "coordinates": [[[1]]]},
    {"type": "Polygon", "coordinates": [[["a", "b"]]]}, {"type": "Blob", "coordinates": [1, 2]}, {"type": "Point", "coordinates": None},
    {"type": "Point", "coordinates": [116.3]}, {"type": "GeometryCollection", "geometries": []},
    {"type": "Polygon", "coordinates": [[[1e999, 0], [1, 1], [0, 1], [1e999, 0]]]},
])
def test_bad_geometry_is_skipped(load, check, geometry):
    good = feature(point(ROAD_LNG, ROAD_LAT0), name="好的地点")
    content = collection(good, feature(geometry, name="坏的地点"))
    assert messages(check("a.geojson", content), "warning")
    d, _ = load("a.geojson", content)
    assert d["written"] == 1 and d["skipped"] == 1


def test_values_of_other_types(load):
    """JSON 里的数字、列表、对象出现在文字字段里，不影响导入。"""
    base = {"lng": ROAD_LNG, "lat": ROAD_LAT0}
    d, eng = load("a.json", [{**base, "name": 798}, {**base, "name": "云帆书店", "address": ["x"], "alias": ["帆书"], "weight": "高"},
                             {**base, "name": "云帆茶馆", "adcode": 110108, "weight": 1e999}, {**base, "name": True}],
                  coordsys="wgs84")
    assert d["written"] == 3 and d["skipped"] == 1
    items = {p["name"]: p for p in eng.manager.list_places(q="云帆")["items"]}
    assert items["云帆书店"]["alias"] == ["帆书"] and items["云帆书店"]["weight"] == 5 and items["云帆茶馆"]["weight"] == 5


# ---------------------------------------------------------------------- 数据集名称、更新方式、数据范围
def test_dataset_name():
    assert dataset_name("  我的  门店 ") == "我的 门店"
    for bad in ("", "a/b", "a?b", "..", "x" * 61, "a\nb/"):
        with pytest.raises(EditError, match="1–60 个字"):
            dataset_name(bad)
    for bad in ("manual", "divisions", "overture-pois-4403"):
        with pytest.raises(EditError, match="保留名称"):
            dataset_name(bad)


def test_default_name(check):
    rows = [["名称", "经度", "纬度"], ["甲", 116.3, 39.96]]
    assert check("华北 门店#1.csv", rows)["name"] == "华北 门店_1"
    assert check("manual.csv", rows)["name"] == "导入的数据"  # 文件名恰好是保留名称


def test_replace_and_merge(load):
    def rows(*items):
        return [["编号", "名称", "经度", "纬度"]] + [[i, n, ROAD_LNG, ROAD_LAT0 + 0.0001 * i] for i, n in items]

    d, _ = load("店.csv", rows((1, "云帆一店"), (2, "云帆二店")), coordsys="wgs84")
    assert d["written"] == 2 and d["removed"] == 0
    d, eng = load("店.csv", rows((2, "云帆二号店"), (3, "云帆三店")), coordsys="wgs84", mode="merge")
    assert (d["written"], d["updated"], d["removed"]) == (2, 1, 0)
    assert {p["name"] for p in eng.manager.list_places(q="云帆")["items"]} == {"云帆一店", "云帆二号店", "云帆三店"}
    d, eng = load("店.csv", rows((3, "云帆三店"), (3, "云帆三店重复")), coordsys="wgs84")
    assert (d["written"], d["removed"], d["reasons"]) == (1, 3, {"重复行": 1})
    assert {p["name"] for p in eng.manager.list_places(q="云帆")["items"]} == {"云帆三店"}
    with pytest.raises(EditError, match="mode 只能是"):
        load("店.csv", rows((1, "x")), coordsys="wgs84", mode="append")


def test_name_taken_by_another_kind(load):
    load("数据.csv", [["名称", "经度", "纬度"], ["甲", 116.3, 39.96]], coordsys="wgs84")
    with pytest.raises(EditError, match="已有同名的数据集.*类型是地点"):
        load("数据.geojson", collection(feature(line((116.3, 39.9), (116.4, 39.9)), name="甲路")))


def test_unknown_coordsys_is_not_guessed(load):
    with pytest.raises(EditError, match="无法判断坐标系"):
        load("a.csv", [["名称", "经度", "纬度"], ["没见过的店", 116.3, 39.96]])


def test_regions(load, check):
    rows = [["名称", "经度", "纬度"], ["海淀的店", ROAD_LNG, ROAD_LAT0], ["朝阳的店", 116.47, 39.92]]
    d, eng = load("店.csv", rows, coordsys="wgs84", regions=("110108",), actor="海淀")
    assert d["written"] == 1 and d["reasons"] == {"超出授权的数据范围": 1}
    assert "只会写入授权范围内的行" in messages(check("店.csv", rows, regions=("110108",), coordsys="wgs84"), "info")[-1]
    with pytest.raises(EditError, match="由其他人导入"):
        load("店.csv", rows, coordsys="wgs84", regions=("110108",), actor="别人")
    d, _ = load("店.csv", rows, coordsys="wgs84", actor="全局管理员")
    assert d["written"] == 2
