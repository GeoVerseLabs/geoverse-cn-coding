"""区划更新：内置名录（统计局口径）换成民政部口径。

两份名录的乡级编码大量错位，不能按编码覆盖；更新后，库里的地点、边界、确认结果、变更日志都要跟着换编码，新旧写法都能查到。
"""

import csv
import io
import json
import sqlite3

import pytest

from cngeocoder.admin import Admin, AdminIndex
from cngeocoder.dataset import list_datasets, read_admins, read_index
from cngeocoder.edit import EditError
from cngeocoder.engine import Engine, Settings
from cngeocoder.importer import import_pack
from cngeocoder.sources.divisions import URL, download, plan
from cngeocoder.sources.http import SourceError
from cngeocoder.sources.pack import PackWriter
from cngeocoder.userdata import FileSpec, import_file

from .conftest import square
from .samples import collection, feature
from .test_importer import at, editable
from .test_rebuild import build

LEVEL = {2: 1, 4: 2, 6: 3, 9: 4}


def admins(*items) -> list[Admin]:
    """(编码, 名称[, 经度, 纬度])"""
    return [Admin(c, n, LEVEL[len(c)], c[:{4: 2, 6: 4, 9: 6}.get(len(c), 0)] or None, *(xy or (None, None))) for c, n, *xy in items]


def rows(*items) -> list[dict]:
    """新名录：(编码, 名称[, 并入的区县])"""
    return [{"code": c, "name": n, "level": LEVEL[len(c)], **({"successor": into[0]} if into else {})} for c, n, *into in items]


SUZHOU = [("32", "江苏省"), ("3205", "苏州市"), ("320506", "吴中区"), ("320508", "姑苏区")]


def names(p) -> dict[str, str]:
    return {a.code: a.name for a in p.admins}


# ---------------------------------------------------------------------- 新旧对应
def test_shifted_codes_follow_names():
    old = [("320506001", "长桥街道", 120.6, 31.2), ("320506002", "越溪街道", 120.5, 31.1), ("320506003", "郭巷街道", 120.7, 31.3)]
    new = [("320506001", "越溪街道"), ("320506002", "郭巷街道"), ("320506003", "长桥街道"), ("320506004", "太湖街道")]
    p = plan(admins(*SUZHOU, *old), rows(*SUZHOU, *new))
    assert p.moved == {"320506001": "320506003", "320506002": "320506001", "320506003": "320506002"}
    assert p.added == ["320506004"] and not p.renamed and not p.dropped
    at_code = {a.code: (a.lng, a.lat) for a in p.admins}
    assert at_code["320506003"] == (120.6, 31.2) and at_code["320506004"] == (None, None)  # 位置跟着名称走


@pytest.mark.parametrize(("was", "now"), [
    (("320506100", "木渎镇"), ("320506011", "木渎街道")),  # 镇改街道
    (("320506027", "四季青地区"), ("320506027", "四季青镇")),
    (("320506101", "孙原镇"), ("320506101", "孙塬镇")),  # 同一编码下个别字不同
    (("320506102", "廿里镇"), ("320506102", "二十里镇")),
    (("320506103", "建南街道"), ("320506012", "建设南路街道")),  # 名录里用的是缩写
])
def test_renamed_towns(was, now):
    p = plan(admins(*SUZHOU, was), rows(*SUZHOU, now))
    assert names(p)[now[0]] == now[1] and not p.dropped and not p.added
    assert p.renamed == [(was[1], now[1], now[0])]
    index = AdminIndex(p.admins, p.aliases)
    for name in (was[1], now[1]):  # 改名之后，老地址照样能认
        assert index.resolve("苏州市吴中区" + name)[0].finest.code == now[0]


def test_opposite_names_are_not_the_same_town():
    """同一编码下“东城街道”变成“西城街道”，是编码换给了另一个街道，不是改名。"""
    p = plan(admins(*SUZHOU, ("320506001", "东城街道")), rows(*SUZHOU, ("320506001", "西城街道")))
    assert p.added == ["320506001"] and [a.name for a in p.dropped] == ["东城街道"] and p.moved == {"320506001": "320506"}
    assert ("东城街道", "320506", "hist") in p.aliases


def test_town_moved_to_another_district():
    p = plan(admins(*SUZHOU, ("320506020", "横塘街道")), rows(*SUZHOU, ("320508011", "横塘街道")))
    assert p.moved == {"320506020": "320508011"} and names(p)["320508011"] == "横塘街道" and "320506020" not in names(p)


def test_statistical_zones_are_kept():
    """统计局给开发区单编的“区县”，民政部名录里没有：保留，同时按正式区划加上同名街道，借用它的位置。"""
    zone = [("320576", "苏州工业园区", 120.7, 31.3), ("320576001", "娄葑街道", 120.66, 31.29), ("320506900", "农场", 120.4, 31.0)]
    p = plan(admins(*SUZHOU, *zone), rows(*SUZHOU, ("320508010", "娄葑街道")))
    assert {"320576", "320576001", "320508010", "320506900"} <= set(names(p)) and p.kept == ["320576001", "320506900"]
    assert p.twins == {"320508010": "320576001"} and not p.moved
    twin = next(a for a in p.admins if a.code == "320508010")
    assert (twin.lng, twin.lat) == (120.66, 31.29)
    index = AdminIndex(p.admins, p.aliases)
    assert index.resolve("苏州工业园区娄葑街道")[0].finest.code == "320576001"
    assert index.resolve("苏州市姑苏区娄葑街道")[0].finest.code == "320508010"


def test_merged_counties():
    """重庆江北区、渝北区并入两江新区：老地址落到新区；宁波的江北区不受影响。"""
    base = [("50", "重庆市"), ("5001", "市辖区"), ("33", "浙江省"), ("3302", "宁波市"), ("330205", "江北区")]
    old = [("500105", "江北区"), ("500112", "渝北区"), ("500105001", "华新街街道", 106.55, 29.57), ("500105002", "江北城街道"),
           ("500112001", "双龙湖街道", 106.63, 29.72)]
    new = [("500157", "两江新区"), ("500157001", "华新街街道"), ("500157015", "双龙湖街道")]
    p = plan(admins(*base, *old), rows(*base, *new, ("500105", "江北区", "500157"), ("500112", "渝北区", "500157")))
    assert p.stats["counties_abolished"] == ["江北区", "渝北区"] and p.stats["counties_added"] == ["两江新区"]
    assert p.moved["500105001"] == "500157001" and p.moved["500105002"] == "500157"  # 找不到对应的归到新的区县
    district = next(a for a in p.admins if a.code == "500157")
    assert (district.lng, district.lat) == (106.59, 29.645)  # 新区县没有中心点，取下属乡镇的平均

    index = AdminIndex(p.admins, p.aliases)
    for text, code in (("重庆市江北区华新街街道建新东路", "500157001"), ("重庆市江北区", "500157"), ("重庆渝北", "500157"),
                       ("重庆市江北区江北城街道", "500157"), ("重庆市两江新区双龙湖街道", "500157015"), ("宁波市江北区", "330205"),
                       ("江北区", "330205")):
        assert index.resolve(text)[0].finest.code == code, text


def test_second_update_changes_nothing():
    old = admins(*SUZHOU, ("320506001", "长桥街道"), ("320506100", "木渎镇"), ("320576", "苏州工业园区"), ("320576001", "娄葑街道"))
    new = rows(*SUZHOU, ("320506011", "木渎街道"), ("320506003", "长桥街道"), ("320508010", "娄葑街道"))
    once = plan(old, new)
    twice = plan(once.admins, new)
    assert names(twice) == names(once) and not twice.moved and not twice.renamed and not twice.added and not twice.dropped


# ---------------------------------------------------------------------- 下载
class FakeHttp:
    def __init__(self, **files):
        self.files = {URL + k.replace("__", "/").replace("_csv", ".csv").replace("_md", ".md"): v for k, v in files.items()}

    def get(self, url, *_):
        return self.files[url]


def _csv(header, items) -> bytes:
    f = io.StringIO()
    csv.writer(f).writerows([header, *items])
    return f.getvalue().encode("utf-8-sig")


@pytest.fixture(scope="module")
def published(admin_index) -> dict[str, bytes]:
    every = list(admin_index.by_code.values())
    upper = [(a.code.ljust(6, "0"), a.name, a.level) for a in every if a.level < 4 and not a.virtual]
    towns = [(a.code, a.name) for a in every if a.level == 4] + [("440305999", "旧镇（2025年撤销）")]
    events = [("撤销", "3", "440399", "440305", "老南山县"), ("撤销", "3", "440305", "440304", "还在用的"), ("更名", "3", "440398", "440305", "x")]
    return {"data__divisions_csv": _csv(["code", "name", "level"], upper),
            "data__townships_csv": _csv(["township_code", "township_name"], towns),
            "data__change_events_csv": _csv(["type", "level", "old_code", "new_code", "old_name"], events),
            "CHANGELOG_md": "# 更新\n\n## [0.4.0] - 2026-09-19\n\n## [0.3.0] - 2026-01-01\n".encode()}


def test_download(published):
    got, version = download(FakeHttp(**published))
    assert version == "0.4.0（2026-09-19）"
    by = {r["code"]: r for r in got}
    assert by["44"]["level"] == 1 and by["4403"]["name"] == "深圳市" and by["440305001"]["level"] == 4
    assert "440305999" not in by  # 已撤销的乡镇不要
    assert [r for r in got if r.get("successor")] == [{"code": "440399", "name": "老南山县", "level": 3, "successor": "440305"}]


@pytest.mark.parametrize(("change", "message"), [
    ({"data__divisions_csv": b"id,title\n1,x\n"}, "格式变了"),
    ({"data__townships_csv": _csv(["township_code", "township_name"], [("440305001", "南头街道")])}, "不完整"),
    ({"data__divisions_csv": _csv(["code", "name", "level"], [("440000", "广东省", "省级")])}, "格式变了"),
])
def test_unexpected_download(published, change, message):
    """对方改了格式或只给了一部分时，不能拿去更新。"""
    with pytest.raises(SourceError, match=message):
        download(FakeHttp(**{**published, **change}))


# ---------------------------------------------------------------------- 写入数据文件
def pack(path, new) -> str:
    with PackWriter(str(path)) as w:
        w.add("divisions", "divisions", new, {"source": "divisions", "title": "行政区划", "release": "0.4.0"})
        w.finish()
    return str(path)


@pytest.fixture
def updated(mini_db, tmp_path):
    """(数据文件, 更新包)。假设的变更：石景山区并入海淀区，万寿路街道与永定路街道编码对调，四季青地区改称四季青镇。"""
    with sqlite3.connect(mini_db) as db:
        now = {a.code: a.name for a in read_admins(db)}
    swap = {"110108001": "110108002", "110108002": "110108001"}
    new = [(swap.get(c, "110108101" if c == "110107001" else c), "四季青镇" if n == "四季青地区" else n)
           for c, n in now.items() if c == "110107001" or not c.startswith("110107")]
    return mini_db, pack(tmp_path / "div.zip", rows(*new, ("110107", "石景山区", "110108")))


def _fill(db, folder) -> None:
    """石景山区、万寿路街道里各有一些数据：导入的门店和边界、在线新增的点、确认结果。"""
    (folder / "店.csv").write_text("编号,名称,经度,纬度,区划编码\n"
                                  "1,云帆万寿店,116.29,39.90,110108001\n2,云帆石景山店,116.20,39.91,110107001\n"
                                  "3,云帆老山店,116.23,39.91,110107002\n", encoding="utf-8")
    (folder / "界.geojson").write_text(json.dumps(collection(
        feature(square(116.20, 39.91, 0.01), adcode="110107001"), feature(square(116.29, 39.90, 0.01), adcode="110108001"))))
    for name in ("店.csv", "界.geojson"):
        import_file(db, FileSpec(path=str(folder / name), coordsys="wgs84"))
    m = editable(db).manager
    m.create_place({"uid": "x1", "name": "在线新增的点", "lng": 116.201, "lat": 39.911, "adcode": "110107001"})
    m.add_memory("北京市石景山区八宝山街道黄色铁门", 116.202, 39.912)


def _codes(db) -> dict[str, str]:
    with sqlite3.connect(db) as c:
        assert not c.execute("SELECT 1 FROM place WHERE length(adcode) >= 6 AND district_code != substr(adcode, 1, 6)").fetchall()
        return dict(c.execute("SELECT name, adcode FROM place WHERE source IN ('店', 'manual')"))


AFTER = {"云帆万寿店": "110108002", "云帆石景山店": "110108101", "云帆老山店": "110108", "在线新增的点": "110108101"}


def _check(db) -> Engine:
    """更新之后，每一处的编码都换了，新旧写法都能查到。"""
    assert _codes(db) == AFTER
    eng = Engine(Settings(db_path=db, editable=True))
    assert eng.boundaries.locate(116.20, 39.91) == "110108101" and eng.boundaries.locate(116.29, 39.90) == "110108002"
    for text in ("北京市石景山区云帆石景山店", "北京市海淀区云帆石景山店", "北京市海淀区万寿路街道云帆万寿店", "北京市石景山区八宝山街道黄色铁门",
                 "北京市海淀区八宝山街道黄色铁门"):
        r = eng.geocoder.geocode(text)["results"][0]
        assert r["confidence"] >= 0.8 and r["adcode"]["district"] == "110108", text
    return eng


def test_update(updated, tmp_path):
    db, path = updated
    _fill(db, tmp_path)
    r = import_pack(db, path, "me")["datasets"][0]
    assert (r["renamed"], r["counties_abolished"], r["counties_added"]) == (1, ["石景山区"], [])
    eng = _check(db)
    log = {c["op"]: c for c in eng.manager.list_changes(limit=20)["items"]}
    assert log["place.upsert"]["data"]["adcode"] == "110108101"  # 以后用变更日志重放，也是新编码
    info = next(d for d in list_datasets(eng.store.conn()) if d["name"] == "divisions")
    assert info["release"] == "0.4.0" and info["renamed"] == 1

    again = import_pack(db, path)["datasets"][0]
    assert (again["recoded"], again["renamed"], again["added"], again["dropped"]) == (0, 0, 0, 0)
    _check(db)


def test_update_survives_rebuild(updated, tmp_path, mini_admin_dir, fixture_dir):
    """更新过区划的库用 build --keep 重建，不会退回内置的旧名录。"""
    db, path = updated
    _fill(db, tmp_path)
    import_pack(db, path)
    assert build(db, mini_admin_dir, fixture_dir, "--keep") == 0
    _check(db)


def test_edits_during_update(updated, tmp_path):
    """更新期间服务用的还是旧名录：这时新增的要素、确认结果带着旧编码，补到新文件时要换过来。"""
    db, path = updated
    _fill(db, tmp_path)
    eng = editable(db)

    def edit():
        eng.manager.create_place({"uid": "x2", "name": "更新期间新增的点", "lng": 116.291, "lat": 39.901, "adcode": "110108001"})
        eng.manager.update_place("店:3", {"name": "云帆老山旗舰店"})
        eng.manager.add_memory("北京市石景山区老山街道蓝色铁门", 116.232, 39.912)

    assert import_pack(db, path, report=at("更新索引", edit))["edits_replayed"] == 3
    got = _codes(db)
    assert got["更新期间新增的点"] == "110108002" and got["云帆老山旗舰店"] == "110108"
    r = editable(db).geocoder.geocode("北京市石景山区老山街道蓝色铁门")["results"][0]
    assert r["confidence"] >= 0.8 and r["adcode"]["district"] == "110108"


def test_boundaries_and_centers_move_with_names(updated, tmp_path):
    db, path = updated
    with sqlite3.connect(db) as c:
        before = {a.name: (a.lng, a.lat) for a in read_admins(c) if a.parent == "110108"}
    import_pack(db, path)
    with sqlite3.connect(db) as c:
        index, _ = read_index(c)
        after = {index.by_code[k].name: index.by_code[k] for k in index.children["110108"]}
    assert after["万寿路街道"].code == "110108002" and (after["万寿路街道"].lng, after["万寿路街道"].lat) == before["万寿路街道"]
    assert (after["四季青镇"].lng, after["四季青镇"].lat) == before["四季青地区"]


@pytest.mark.parametrize("bad", [{"code": "11", "name": "北京市", "level": "1"}, {"code": "1101", "name": "x", "level": 3}, {"name": "x"},
                                 {"code": "110108001", "name": None, "level": 4}, {"code": "11010x", "name": "x", "level": 3}])
def test_bad_rows_change_nothing(mini_db, tmp_path, bad):
    before = _codes(mini_db)
    with pytest.raises(EditError, match="区划名录内容有误"):
        import_pack(mini_db, pack(tmp_path / "bad.zip", [*rows(("11", "北京市")), bad]))
    assert _codes(mini_db) == before
