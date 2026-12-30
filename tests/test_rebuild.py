"""重新建库时把导入的数据集、在线编辑带过来（build --keep），以及没有要求保留时的备份。"""

import csv
import json
import os
import sqlite3

import pytest

from cngeocoder.admin import Admin, AdminIndex
from cngeocoder.cli import main
from cngeocoder.dataset import CodeMap, list_datasets
from cngeocoder.engine import Engine, Settings
from cngeocoder.userdata import FileSpec, import_file

from .conftest import ROAD_LAT0, ROAD_LNG, square
from .samples import collection, feature, line


def write(folder, name, content) -> str:
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8", newline="") as f:
        if name.endswith(".csv"):
            csv.writer(f).writerows(content)
        else:
            json.dump(content, f, ensure_ascii=False)
    return path


def manager(db):
    return Engine(Settings(db_path=db, editable=True)).manager


def names(db) -> dict[str, set[str]]:
    with sqlite3.connect(db) as c:
        out: dict[str, set[str]] = {}
        for source, name in c.execute("SELECT source, name FROM place WHERE source NOT IN ('places.csv', 'roads.geojson')"):
            out.setdefault(source, set()).add(name)
    return out


@pytest.fixture
def filled(mini_db, tmp_path) -> str:
    """导入了地点、道路、边界、确认结果四个数据集，又做过在线编辑的库。"""
    shops = [["编号", "名称", "经度", "纬度"], [1, "云帆一店", ROAD_LNG, ROAD_LAT0], [2, "云帆二店", ROAD_LNG, ROAD_LAT0 + 0.001],
             [3, "云帆三店", ROAD_LNG, ROAD_LAT0 + 0.002]]
    road = feature(line((ROAD_LNG - 0.01, ROAD_LAT0 + 0.02), (ROAD_LNG + 0.01, ROAD_LAT0 + 0.02)), name="云帆大道")
    for name, content in (("店.csv", shops), ("路.geojson", collection(road)),
                          ("界.geojson", collection(feature(square(113.93, 22.53, 0.05), adcode="440305"))),
                          ("签收.csv", [["地址", "经度", "纬度", "次数"], ["北京市海淀区测试路蓝色铁门", ROAD_LNG, ROAD_LAT0 + 0.006, 3]])):
        import_file(mini_db, FileSpec(path=write(tmp_path, name, content), coordsys="wgs84"), "me")
    m = manager(mini_db)
    m.update_place("店:1", {"name": "云帆旗舰店"})
    m.delete_place("店:2")
    m.create_place({"uid": "x1", "name": "在线新增的点", "lng": ROAD_LNG, "lat": ROAD_LAT0})
    m.add_memory("北京市海淀区测试路黄色铁门", ROAD_LNG, ROAD_LAT0 + 0.007)
    m.delete_place(m.list_places(q="测试大厦")["items"][0]["uid"])  # 建库文件里的要素
    return mini_db


def build(db, admin_dir, fixture_dir, *extra) -> int:
    return main(["build", "--admin-dir", admin_dir, "--out", db, "--places", str(fixture_dir / "places.csv"),
                 "--roads", str(fixture_dir / "roads.geojson"), "--boundaries", str(fixture_dir / "bounds.geojson"), *extra])


def test_keep(filled, mini_admin_dir, fixture_dir, tmp_path):
    before = {d["name"]: d for d in list_datasets(sqlite3.connect(filled))}
    changes = manager(filled).list_changes(limit=100)["total"]
    assert build(filled, mini_admin_dir, fixture_dir, "--keep") == 0
    assert not os.path.exists(filled + ".bak")

    assert names(filled) == {"店": {"云帆旗舰店", "云帆三店"}, "路": {"云帆大道"}, "manual": {"在线新增的点"}}
    after = {d["name"]: d for d in list_datasets(sqlite3.connect(filled))}
    for name in ("店", "路", "界", "签收"):
        assert {k: after[name][k] for k in ("rows", "imported_at", "actor", "origin")} == \
            {k: before[name][k] for k in ("rows", "imported_at", "actor", "origin")}
    eng = Engine(Settings(db_path=filled, editable=True))
    assert eng.manager.list_changes(limit=100)["total"] == changes
    assert eng.boundaries.locate(113.93, 22.53) == "440305"
    for text in ("北京市海淀区测试路蓝色铁门", "北京市海淀区测试路黄色铁门", "海淀区云帆三店"):
        assert eng.geocoder.geocode(text)["results"][0]["confidence"] >= 0.8, text
    assert not eng.manager.list_places(q="测试大厦")["items"]  # 在线删掉的建库要素，重建后仍然是删掉的

    # 重建之后再导入同名数据集，仍然认得哪些是人工改过、删过的
    path = write(tmp_path, "店.csv", [["编号", "名称", "经度", "纬度"], *([i, f"云帆新{i}店", ROAD_LNG, ROAD_LAT0] for i in (1, 2, 3))])
    r = import_file(filled, FileSpec(path=path, coordsys="wgs84"))["datasets"][0]
    assert names(filled)["店"] == {"云帆旗舰店", "云帆新3店"} and r["kept_edits"] == 2


def test_backup_without_keep(filled, mini_admin_dir, fixture_dir, capsys):
    kept = names(filled)
    assert build(filled, mini_admin_dir, fixture_dir) == 0
    err = capsys.readouterr().err
    assert "4 个导入的数据集" in err and "条在线编辑" in err and "--keep" in err
    assert names(filled) == {} and names(filled + ".bak") == kept
    # 从备份里带回来
    assert build(filled, mini_admin_dir, fixture_dir, "--keep", filled + ".bak") == 0
    assert names(filled) == kept


def test_no_backup_when_nothing_to_lose(mini_db, mini_admin_dir, fixture_dir, capsys):
    assert build(mini_db, mini_admin_dir, fixture_dir) == 0
    assert not os.path.exists(mini_db + ".bak") and "备份" not in capsys.readouterr().err


def test_keep_needs_same_schema(filled, mini_admin_dir, fixture_dir, capsys):
    with sqlite3.connect(filled) as db:
        db.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    db.close()
    assert build(filled, mini_admin_dir, fixture_dir, "--keep") == 1
    assert "edits export" in capsys.readouterr().err
    assert names(filled)["店"] == {"云帆旗舰店", "云帆三店"}  # 旧文件原样保留


def test_build_waits_for_import(filled, mini_admin_dir, fixture_dir, monkeypatch, capsys):
    from cngeocoder import importer

    with importer.ImportSession(filled):
        monkeypatch.setattr(importer.ImportLock, "acquire", lambda self, timeout=5.0: False)
        assert build(filled, mini_admin_dir, fixture_dir) == 1
    assert "正在导入数据" in capsys.readouterr().err


def test_code_map():
    """两份区划的乡级编码错位时，按“上级 + 名称”对应，不按编码照搬；对不上的退到上级。"""
    def admins(*rows):
        return [Admin(c, n, {2: 1, 4: 2, 6: 3, 9: 4}[len(c)], c[:-2] if len(c) < 9 else c[:6]) for c, n in rows]

    old = admins(("11", "北京市"), ("1101", "市辖区"), ("110108", "海淀区"), ("110109", "老区"), ("110108001", "甲街道"),
                 ("110108002", "乙街道办事处"), ("110108003", "丙镇"), ("110109001", "丁镇"))
    new = admins(("11", "北京市"), ("1101", "市辖区"), ("110108", "海淀新区"), ("110108001", "乙街道"), ("110108002", "甲街道"))
    cmap = CodeMap(old, AdminIndex(new), known={"110109": "110108"})
    assert cmap("110108001") == "110108002" and cmap("110108002") == "110108001"  # 错位的编码按名称换回来
    assert cmap("110108") == "110108"  # 县级编码稳定，改名不影响
    assert cmap("110108003") == "110108"  # 新区划里没有这个乡镇
    assert cmap("110109001") == "110108" and cmap(None) is None and cmap("999999") is None
