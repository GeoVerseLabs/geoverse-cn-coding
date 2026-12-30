"""成批导入：人工修改保留、整体删除、导入期间的在线编辑、取消、锁、失败时原数据不变、服务热加载。"""

import csv
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import time

import pytest

from cngeocoder import importer
from cngeocoder.dataset import KnownNames, finalize, iter_fts, list_datasets, stale_count
from cngeocoder.edit import EditError, Forbidden, NotFound
from cngeocoder.engine import Engine, Settings
from cngeocoder.importer import REPLACING, Cancelled, FileLock, ImportBusy, ImportLock, ImportSession, remove_dataset
from cngeocoder.userdata import FileSpec, import_file

from .conftest import ROAD_LAT0, ROAD_LNG, square
from .samples import collection, feature


def shops(folder, *items, name="店.csv") -> FileSpec:
    """(编号, 名称[, 经度, 纬度]) → 一个门店文件。"""
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["编号", "名称", "经度", "纬度"])
        for uid, title, *xy in items:
            w.writerow([uid, title, *(xy or (ROAD_LNG + 0.0003 * uid, ROAD_LAT0 + 0.0003 * uid))])
    return FileSpec(path=path, coordsys="wgs84")


def editable(db) -> Engine:
    return Engine(Settings(db_path=db, editable=True))


def names(db, source="店") -> set[str]:
    with sqlite3.connect(db) as c:
        return {r[0] for r in c.execute("SELECT name FROM place WHERE source = ?", (source,))}


def digest(path) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def at(stage, action):
    """进度回调：第一次到达某个阶段时执行 action。"""
    done = []

    def report(now, _progress=None, _note=None):
        if now.startswith(stage) and not done:
            done.append(now)
            action()

    return report


# ---------------------------------------------------------------------- 数据集
def test_manual_changes_survive_reimport(mini_db, tmp_path):
    import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店"), (3, "云帆三店")))
    m = editable(mini_db).manager
    m.update_place("店:1", {"name": "云帆旗舰店"})
    m.delete_place("店:2")
    r = import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店"), (3, "云帆三店"), (4, "云帆四店")))["datasets"][0]
    assert names(mini_db) == {"云帆旗舰店", "云帆三店", "云帆四店"}  # 改过的以人工为准，删过的不会再出现
    assert (r["written"], r["removed"], r["kept_edits"]) == (2, 1, 2)
    # 新文件里已经没有这一行了，人工改过的仍然保留
    import_file(mini_db, shops(tmp_path, (4, "云帆四店")))
    assert names(mini_db) == {"云帆旗舰店", "云帆四店"}
    # 整体删除后再导入就是全新的一份
    assert remove_dataset(mini_db, "店")["deleted"]["rows"] == 2
    assert names(mini_db) == set()
    import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店")))
    assert names(mini_db) == {"云帆一店", "云帆二店"}


def test_delete_dataset(mini_db, tmp_path):
    before = {d["name"]: d["rows"] for d in list_datasets(editable(mini_db).store.conn())}
    assert set(before) == {"places.csv", "roads.geojson"}
    import_file(mini_db, shops(tmp_path, (1, "云帆一店")))
    editable(mini_db).manager.create_place({"name": "在线新增的点", "lng": ROAD_LNG, "lat": ROAD_LAT0})
    with pytest.raises(NotFound, match="数据集不存在"):
        remove_dataset(mini_db, "没有的")
    with pytest.raises(EditError, match="请逐条删除"):
        remove_dataset(mini_db, "manual")
    remove_dataset(mini_db, "店", actor="ops")
    eng = editable(mini_db)
    assert {d["name"]: d["rows"] for d in list_datasets(eng.store.conn())} == {**before, "manual": 1}
    change = eng.manager.list_changes()["items"][0]
    assert (change["op"], change["target"], change["actor"]) == ("dataset.delete", "店", "ops")
    # 建库时带来的数据也可以按来源整体删掉
    remove_dataset(mini_db, "places.csv")
    assert Engine(Settings(db_path=mini_db)).geocoder.geocode("北京市海淀区测试大厦")["results"][0]["precision"] != "poi"


def test_index_survives_rebuild(mini_db, tmp_path):
    """删掉的要素在全文索引里留有失效条目；重建索引后清掉，其余要素的检索结果不变。"""
    import_file(mini_db, shops(tmp_path, *((i, f"云帆{i}号店") for i in range(1, 40))))
    remove_dataset(mini_db, "店")
    db = sqlite3.connect(mini_db, isolation_level=None)
    total = db.execute("SELECT COUNT(*) FROM place").fetchone()[0]
    assert stale_count(db) == (39, total)
    alive = {r[0] for r in db.execute("SELECT id FROM place")}
    tokens = {r[0]: r[1:] for r in iter_fts(db) if r[0] in alive}
    queries = ("北京市海淀区测试大厦", "海淀区测试路35号", "上海浦东晨曦中心", "测大")
    before = [Engine(Settings(db_path=mini_db)).geocoder.geocode(q)["results"][0]["matched"] for q in queries]
    finalize(db, reindex=True)
    assert stale_count(db) == (0, total) and {r[0]: r[1:] for r in iter_fts(db)} == tokens
    db.close()
    assert [Engine(Settings(db_path=mini_db)).geocoder.geocode(q)["results"][0]["matched"] for q in queries] == before


def test_region_filled_by_later_boundaries(mini_db, tmp_path):
    """先导入了只有名称和坐标的点，归不到行政区；之后导入边界时补上，带区县的写法也能查到。"""
    import_file(mini_db, shops(tmp_path, (1, "云帆书店", 113.93, 22.53)))
    assert editable(mini_db).manager.get_place("店:1")["adcode"] is None
    path = tmp_path / "边界.geojson"
    path.write_text(json.dumps(collection(feature(square(113.93, 22.53, 0.05), adcode="440305"))), encoding="utf-8")
    import_file(mini_db, FileSpec(path=str(path)))
    eng = editable(mini_db)
    assert eng.manager.get_place("店:1")["adcode"] == "440305"
    assert eng.geocoder.geocode("深圳市南山区云帆书店")["results"][0]["confidence"] >= 0.8
    # 删除边界数据集后，面没有了，要素的归属保留
    remove_dataset(mini_db, "边界")
    eng = editable(mini_db)
    assert eng.boundaries.locate(113.93, 22.53) is None and eng.manager.get_place("店:1")["adcode"] == "440305"


def test_known_names(mini_db):
    """公开数据之间互有重复：附近已有同名的不再写入。"""
    db = sqlite3.connect(mini_db)
    box = (116.0, 39.5, 117.0, 40.5)
    known = KnownNames(db, box, radius=500)
    x, y = ROAD_LNG + 0.0002, ROAD_LAT0 + 0.0021
    assert known.has("测试大厦", x + 0.001, y) and known.has("测大", x, y)  # 别名也算
    assert not known.has("测试大厦", x + 0.02, y) and not known.has("别的大厦", x, y) and not known.has(None, x, y)
    assert not KnownNames(db, box, 500, skip_sources=("places",)).has("测试大厦", x, y)
    # 已有的只有一处、新的一批里也只有个别标在远处的，当成同一个；远处有很多的（连锁店）不算
    def batch(name, *offsets):
        return [{"name": name, "lng": x + d, "lat": y} for d in offsets]

    known.settle([*batch("测试大厦", 0, 0.001, 0.5), *batch("星光便利店", 0.1, 0.2, 0.3), {"name": "测试大厦"}, {}], weaker="overture-")
    assert known.has("测试大厦", x + 0.5, y) and not known.has("星光便利店", x + 0.1, y)
    known.settle(batch("测试大厦", 0.5), weaker="places")  # 已有的来自不太可靠的来源，不能当依据
    assert not known.has("测试大厦", x + 0.5, y)


def test_owner(mini_db, tmp_path):
    spec = shops(tmp_path, (1, "云帆一店"))
    import_file(mini_db, spec, "甲", regions=("110108",))
    with pytest.raises(Forbidden, match="由其他人导入"):
        remove_dataset(mini_db, "店", "乙", regions=("110108",))
    with pytest.raises(Forbidden, match="建库时导入的数据"):
        remove_dataset(mini_db, "places.csv", "甲", regions=("110108",))
    remove_dataset(mini_db, "店", "甲", regions=("110108",))


# ---------------------------------------------------------------------- 导入期间
def test_edits_during_import(mini_db, tmp_path):
    """导入在副本上进行，期间服务照常接受在线编辑；替换前把这些编辑补到新文件上。"""
    import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店"), (3, "云帆三店")))
    eng = editable(mini_db)

    def edit():
        m = eng.manager
        m.create_place({"uid": "x1", "name": "期间新增的店", "lng": ROAD_LNG, "lat": ROAD_LAT0})
        m.update_place("店:1", {"name": "期间改名的店"})
        m.delete_place("店:2")
        m.delete_place("店:3")  # 新文件里没有这一行，副本上已经删掉了
        m.add_memory("北京市海淀区测试路黄色铁门", ROAD_LNG, ROAD_LAT0 + 0.001)

    r = import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店"), (4, "云帆四店")), report=at("更新索引", edit))
    assert r["edits_replayed"] == 5
    after = editable(mini_db)
    assert names(mini_db) == {"期间改名的店", "云帆四店"} and names(mini_db, "manual") == {"期间新增的店"}
    assert after.geocoder.geocode("北京市海淀区测试路黄色铁门")["results"][0]["confidence"] >= 0.8
    ops = [c["op"] for c in after.manager.list_changes(limit=20)["items"]]
    assert ops == ["memory.upsert", "place.delete", "place.delete", "place.upsert", "place.upsert", "dataset.import", "dataset.import"]
    assert int(after.store.meta()["edit_version"]) == r["edit_version"]
    # 再导入一次，期间的修改仍然作为人工修改保留
    import_file(mini_db, shops(tmp_path, (1, "云帆一店"), (2, "云帆二店")))
    assert names(mini_db) == {"期间改名的店"}


@pytest.mark.parametrize("stage", ["复制数据文件", "写入", "更新索引", REPLACING])
def test_cancel(mini_db, tmp_path, stage):
    spec, before = shops(tmp_path, (1, "云帆一店")), digest(mini_db)

    def stop():
        raise Cancelled

    with pytest.raises(Cancelled):
        import_file(mini_db, spec, report=at(stage, stop))
    assert digest(mini_db) == before and not glob.glob(mini_db + ".import-*")
    import_file(mini_db, spec)  # 锁已释放，可以重新导入
    assert names(mini_db) == {"云帆一店"}


def test_one_import_at_a_time(mini_db, tmp_path):
    lock = FileLock(mini_db + ".lock")
    assert not lock.held()
    with ImportSession(mini_db):
        assert lock.held()
        other = ImportLock(mini_db)
        assert not other.acquire(timeout=0)
        with pytest.raises(ImportBusy, match="已有导入任务"):
            other.acquire = lambda: False
            session = ImportSession(mini_db)
            session.lock = other
            session.__enter__()
    assert not lock.held()


def test_failures_leave_data_unchanged(mini_db, tmp_path, monkeypatch):
    spec, before = shops(tmp_path, (1, "云帆一店")), digest(mini_db)

    def unchanged():
        return digest(mini_db) == before and not glob.glob(mini_db + ".import-*")

    with monkeypatch.context() as m:
        m.setattr(importer.shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10 ** 9, 10 ** 9, 10 ** 6))
        with pytest.raises(EditError, match="磁盘空间不足"):
            import_file(mini_db, spec)
    assert unchanged()
    with monkeypatch.context() as m:  # 容器里只挂载了数据文件本身，不能替换
        def busy(_src, _dst):
            raise OSError(16, "Device or resource busy")

        m.setattr(importer.os, "replace", busy)
        with pytest.raises(EditError, match="请改为挂载它所在的目录"):
            import_file(mini_db, spec)
    assert unchanged()
    with sqlite3.connect(mini_db) as db:
        db.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
    db.close()
    with pytest.raises(EditError, match="版本不匹配"):
        import_file(mini_db, spec)
    with pytest.raises(EditError, match="数据文件不存在"):
        import_file(str(tmp_path / "none.db"), spec)


def test_file_replaced_during_import(mini_db, mini_base, tmp_path):
    """导入期间有人重新建库：以新建的为准，这次导入放弃，不能把它盖掉。"""
    def rebuild():
        shutil.copy(mini_base, mini_db + ".new")
        os.replace(mini_db + ".new", mini_db)

    with pytest.raises(EditError, match="在导入期间被替换"):
        import_file(mini_db, shops(tmp_path, (1, "云帆一店")), report=at("更新索引", rebuild))
    assert names(mini_db) == set() and digest(mini_db) == digest(mini_base)


def test_leftovers_and_permissions(mini_db, tmp_path):
    leftover = f"{mini_db}.import-99999.tmp"  # 上次异常退出留下的副本
    with open(leftover, "w") as f:
        f.write("x")
    os.chmod(mini_db, 0o640)
    import_file(mini_db, shops(tmp_path, (1, "云帆一店")))
    assert not os.path.exists(leftover) and os.stat(mini_db).st_mode & 0o777 == 0o640


# ---------------------------------------------------------------------- 服务热加载
@pytest.fixture
def quick(monkeypatch):
    """每次 sync 都真的检查。"""
    monkeypatch.setattr(Engine, "SYNC_INTERVAL", 0)

    def settle(eng):
        for _ in range(3):  # 文件大小和修改时间连续两次不变才加载
            eng.sync()
        if eng._loading is not None:
            eng._loading.join(timeout=30)

    return settle


@pytest.mark.parametrize("edit", [False, True])
def test_hot_reload(mini_db, tmp_path, quick, edit):
    eng = Engine(Settings(db_path=mini_db, editable=edit))
    assert eng.geocoder.geocode("海淀区云帆书店")["results"][0]["precision"] != "poi"
    r = import_file(mini_db, shops(tmp_path, (1, "云帆书店")))
    old = eng.geocoder  # 正在处理的请求仍然用旧数据，不会出错
    quick(eng)
    assert eng.data_id == r["data_id"] and eng.geocoder is not old
    assert eng.geocoder.geocode("海淀区云帆书店")["results"][0]["matched"]["name"] == "云帆书店"
    assert old.geocode("海淀区测试大厦")["results"][0]["matched"]["name"] == "测试大厦"
    if edit:  # 加载后在线编辑写到新文件里
        eng.manager.create_place({"name": "加载后新增的店", "lng": ROAD_LNG, "lat": ROAD_LAT0})
        assert names(mini_db, "manual") == {"加载后新增的店"}


def test_editing_right_after_replacement(mini_db, tmp_path):
    """文件刚被替换、服务还没加载时的在线编辑，不能写进已经被替换掉的旧文件。"""
    eng = editable(mini_db)
    import_file(mini_db, shops(tmp_path, (1, "云帆书店")))
    eng.manager.create_place({"name": "刚好这时新增的店", "lng": ROAD_LNG, "lat": ROAD_LAT0})
    assert names(mini_db, "manual") == {"刚好这时新增的店"} and names(mini_db) == {"云帆书店"}


def test_broken_file_keeps_old_data(mini_db, quick, caplog):
    eng = Engine(Settings(db_path=mini_db))
    with open(mini_db + ".new", "w") as f:
        f.write("not a database" * 1000)
    os.replace(mini_db + ".new", mini_db)
    quick(eng)
    assert "继续使用旧数据" in caplog.text
    assert eng.geocoder.geocode("海淀区测试大厦")["results"][0]["matched"]["name"] == "测试大厦"


def test_watch(mini_db, tmp_path, monkeypatch):
    """没有请求时也会自己发现新数据。"""
    monkeypatch.setattr(Engine, "SYNC_INTERVAL", 0.05)
    eng = Engine(Settings(db_path=mini_db))
    stop = eng.watch()
    try:
        r = import_file(mini_db, shops(tmp_path, (1, "云帆书店")))
        deadline = time.monotonic() + 20
        while eng.data_id != r["data_id"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert eng.data_id == r["data_id"]
    finally:
        stop()
