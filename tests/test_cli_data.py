"""命令行：数据源目录、下载数据包、一键导入、导入文件、数据集管理，以及空数据卷放入内置数据。"""

import json
import os
import shutil
import sqlite3

import pytest

from cngeocoder import cli_data, jobs, sources
from cngeocoder.cli import main
from cngeocoder.engine import Engine, Settings, seed_data
from cngeocoder.sources.pack import PackWriter

from .conftest import ADMIN_DIR, ROAD_LAT0, ROAD_LNG
from .samples import xlsx


@pytest.fixture
def cli(mini_db, capsys):
    """运行一条命令，返回 (退出码, 标准输出, 标准错误)。"""

    def run(*args, db=mini_db):
        code = main(["--db", str(db), *map(str, args)])
        out = capsys.readouterr()
        return code, out.out, out.err

    run.db = mini_db
    return run


@pytest.fixture
def shops(tmp_path) -> str:
    path = tmp_path / "门店.csv"
    path.write_text(f"店号,店名,X,Y\n1,云帆书店,{ROAD_LNG},{ROAD_LAT0}\n2,云帆饭店,{ROAD_LNG},{ROAD_LAT0 + 0.001}\n3,,1,2\n", encoding="utf-8")
    return str(path)


@pytest.fixture
def fetched(monkeypatch):
    calls = []

    def fetch(index, codes, keys, out, report, release=None):
        calls.append((list(codes), list(keys), release))
        report("下载 地标", 0.5)
        with PackWriter(out) as w:
            w.add("overture-landmarks-110108", "places", [{"uid": "a1", "name": "云帆公园", "lng": ROAD_LNG, "lat": ROAD_LAT0}],
                  {"source": "landmarks", "title": "地标（海淀区）", "license": "CDLA-Permissive-2.0", "coordsys": "wgs84"})
            w.manifest["missing"] = ["某地（没有边界）"]
            return w.finish()

    monkeypatch.setattr(sources, "fetch", fetch)
    return calls


def names(db, source) -> set[str]:
    with sqlite3.connect(db) as c:
        return {r[0] for r in c.execute("SELECT name FROM place WHERE source = ?", (source,))}


MAP = ("--map", "名称=店名", "lng=X", "纬度=Y", "uid=店号")


def test_sources(cli):
    code, out, _ = cli("sources", db="不存在.db")  # 不需要数据文件
    assert code == 0 and "import --region" in out and "ODbL" in out and "天地图" in out
    assert {s["key"] for s in json.loads(cli("sources", "--json")[1])["auto"]} == set(sources.BY_KEY)


def test_import_file(cli, shops):
    code, out, _ = cli("import", shops, *MAP, "--dry-run")
    assert code == 1 and "坐标系    未确定" in out and "请用 --coordsys 指明坐标系" in out and "名称 ← 店名" in out
    code, out, _ = cli("import", shops, *MAP, "--coordsys", "wgs84", "--dry-run")
    assert code == 0 and "检查了全部 3 行" in out and "第 4 行" in out and not names(cli.db, "门店")
    code, _, err = cli("import", shops, *MAP)
    assert code == 1 and err.count("错误：") == 1 and "坐标系" in err

    code, out, err = cli("import", shops, *MAP, "--coordsys", "wgs84")
    assert code == 0 and "门店：写入 2 条，跳过 1" in out and "第 4 行" in out and "更新索引" in err
    assert names(cli.db, "门店") == {"云帆书店", "云帆饭店"}
    r = json.loads(cli("import", shops, *MAP, "--coordsys", "wgs84", "--json", "--name", "店")[1])
    assert r["datasets"][0]["written"] == 2 and r["data_id"]

    out = cli("datasets")[1]
    assert "门店" in out and "2 条  文件导入" in out and "places.csv" in out and "建库" in out
    assert {d["name"] for d in json.loads(cli("datasets", "--json")[1])["items"]} == {"places.csv", "roads.geojson", "门店", "店"}
    assert cli("datasets", "delete", "店")[:2] == (0, "已删除 店（2 条）\n") and not names(cli.db, "店")
    code, _, err = cli("datasets", "delete", "店")
    assert code == 1 and "数据集不存在" in err


def test_excel_options(cli, tmp_path):
    book = xlsx(tmp_path / "book.xlsx", {"说明": [["随便写写"]], "门店": [["2026 年门店表"], ["名称", "经度", "纬度"],
                                                                 ["云帆书店", ROAD_LNG, ROAD_LAT0]]})
    code, _, err = cli("import", book, "--sheet", "门店", "--header-row", 2, "--coordsys", "wgs84", "--name", "店")
    assert code == 0, err
    assert names(cli.db, "店") == {"云帆书店"}


def test_import_regions(cli, fetched):
    code, out, err = cli("import", "--region", "海淀区", "上海", "--region", "440305", "--sources", "landmarks", "--release", "2026-12-16.0")
    assert code == 0 and fetched == [(["110108", "31", "440305"], ["landmarks"], "2026-12-16.0")]
    assert "地标（海淀区）：写入 1 条" in out and "没有取到：某地（没有边界）" in err and "下载 地标" in err
    assert names(cli.db, "overture-landmarks-110108") == {"云帆公园"}
    cli("import", "--region", "海淀区")
    assert fetched[-1][1] == list(sources.DEFAULT)


def test_fetch(cli, fetched, tmp_path, monkeypatch):
    """下载和导入可以分两步：外网机器上只需要区划数据，不需要建好的库。"""
    out = tmp_path / "sz.zip"
    code, text, _ = cli("fetch", "--region", "海淀区", "--out", out)
    assert code == 0 and "地标（海淀区）  1 条  CDLA-Permissive-2.0" in text and f"cngeocoder import {out}" in text
    monkeypatch.setenv("GEOCODER_ADMIN_DIR", ADMIN_DIR)
    assert cli("fetch", "--region", "深圳", "--out", out, db=tmp_path / "没有.db")[0] == 0 and fetched[-1][0] == ["4403"]
    code, text, _ = cli("import", out)
    assert code == 0 and names(cli.db, "overture-landmarks-110108") == {"云帆公园"}


@pytest.mark.parametrize(("args", "message"), [
    (["import"], "请给出要导入的文件"), (["import", "x.csv", "--region", "深圳市"], "二选一"),
    (["import", "没有.csv"], "文件不存在: 没有.csv"), (["import", "--sources", "roads"], "--region 指定地区"),
    (["import", "--region", "没有这个地方"], "没有这个地方"), (["fetch", "--region", "朝阳区", "--out", "x.zip"], "有多个"),
])
def test_bad_arguments(cli, fetched, args, message):
    code, _, err = cli(*args)
    assert code == 1 and message in err and "Traceback" not in err and not fetched


def test_bad_mapping(cli, shops):
    for bad in ("店名", "什么=店名"):
        code, _, err = cli("import", shops, "--map", bad)
        assert code == 1 and "字段=列名" in err
    code, _, err = cli("import", shops, "--map", "名称=没有的列", "--coordsys", "wgs84")
    assert code == 1 and "没有的列" in err


def test_missing_parts(cli, shops, monkeypatch, tmp_path):
    code, _, err = cli("import", shops, db=tmp_path / "没有.db")
    assert code == 1 and "cngeocoder build" in err
    monkeypatch.setattr(jobs, "find_spec", lambda _name: None)
    code, _, err = cli("import", "--region", "深圳市")
    assert code == 1 and "pip install pyarrow" in err


def test_ctrl_c(cli, fetched, monkeypatch):
    def stop(*_, **__):
        raise KeyboardInterrupt

    monkeypatch.setattr(sources, "fetch", stop)
    code, _, err = cli("import", "--region", "海淀区")
    assert code == 130 and "已取消" in err and not names(cli.db, "overture-landmarks-110108")


def test_progress_in_terminal():
    """终端里原地刷新一行，换成短的内容时把上一次多出的字符盖掉。"""

    class Tty:
        text = ""

        def write(self, s):
            self.text += s

        def isatty(self):
            return True

        def flush(self):
            pass

    p = cli_data.Progress(Tty())
    p("下载 深圳市 道路", 0.25, "已下载 12 MB")
    p("更新索引", 1.0)
    p.close()
    lines = p.out.text.split("\r")
    assert lines[1].startswith(" 25%  下载 深圳市 道路  已下载 12 MB") and lines[2].startswith("100%  更新索引   ")
    assert lines[3].strip() == lines[4] == "" and "\n" not in p.out.text


# ---------------------------------------------------------------------- 空数据卷
def test_seed_data(cli, mini_db, shops, tmp_path, monkeypatch):
    """数据卷是空的：命令行导入和可编辑的服务先放入镜像内置的数据；已有数据文件时不动它。"""
    volume = tmp_path / "data" / "geocoder.db"
    monkeypatch.setenv("GEOCODER_SEED_DB", mini_db)
    code, _, err = cli("import", shops, *MAP, "--coordsys", "wgs84", db=volume)
    assert code == 0, err
    assert names(volume, "门店") and names(volume, "places.csv") == names(mini_db, "places.csv") and not names(mini_db, "门店")
    before = os.stat(volume).st_ino
    seed_data(str(volume))
    assert os.stat(volume).st_ino == before and not [f for f in os.listdir(volume.parent) if f.startswith(".seed")]


@pytest.mark.parametrize("editable", ["1", "0"])
def test_seed_when_serving(mini_db, tmp_path, monkeypatch, editable):
    """只读服务找不到数据文件，多半是路径或挂载写错了，要报错，不能悄悄换成内置数据。"""
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *_, **__: Engine(Settings.from_env()))  # 服务进程启动时做的事
    db = tmp_path / "data" / "x.db"
    for k, v in (("GEOCODER_SEED_DB", mini_db), ("GEOCODER_DB", str(db)), ("GEOCODER_EDITABLE", editable)):
        monkeypatch.setenv(k, v)
    assert main(["serve"]) == (0 if editable == "1" else 1) and db.exists() == (editable == "1")


def test_seed_errors(mini_db, tmp_path, monkeypatch):
    monkeypatch.setenv("GEOCODER_SEED_DB", str(tmp_path / "没有.db"))
    seed_data(str(tmp_path / "a" / "x.db"))
    assert not (tmp_path / "a").exists()  # 没有内置数据可放时什么也不做
    monkeypatch.setenv("GEOCODER_SEED_DB", mini_db)
    (tmp_path / "f").write_text("")
    with pytest.raises(ValueError, match="chown -R 10001"):
        seed_data(str(tmp_path / "f" / "x.db"))
    monkeypatch.setattr(shutil, "copyfile", lambda *_: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    with pytest.raises(ValueError, match="No space left"):
        seed_data(str(tmp_path / "b" / "x.db"))
    assert os.listdir(tmp_path / "b") == []
