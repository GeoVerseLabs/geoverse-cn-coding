"""在线导入：HTTP 接口、MCP 工具，以及后台任务的权限、取消、中断和清理。

大多数用例让任务在当前进程里执行（省去启动子进程的时间）；上传导入的主流程用真正的子进程走一遍。
"""

import glob
import json
import os
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from cngeocoder import jobs, sources
from cngeocoder.api import create_app
from cngeocoder.engine import Engine, Settings
from cngeocoder.importer import REPLACING
from cngeocoder.jobs import run_job
from cngeocoder.sources.pack import PackWriter

from .conftest import ROAD_LAT0, ROAD_LNG
from .test_auth_coverage import ADMIN, HAIDIAN, READ, H, _keys_file
from .test_mcp import call

SHOPS = f"编号,名称,经度,纬度\n1,云帆书店,{ROAD_LNG},{ROAD_LAT0}\n2,云帆饭店,{ROAD_LNG},{ROAD_LAT0 + 0.001}\n"
SOURCES, FILES, JOBS = "/v1/admin/imports/sources", "/v1/admin/imports/files", "/v1/admin/imports"


@pytest.fixture
def svc(mini_db, tmp_path, monkeypatch):
    monkeypatch.setattr(Engine, "SYNC_INTERVAL", 0.05)
    eng = Engine(Settings(db_path=mini_db, editable=True, import_max_mb=1, api_keys_file=str(_keys_file(tmp_path))))
    with TestClient(create_app(engine=eng)) as c:
        c.engine = eng
        yield c


@pytest.fixture
def inline(monkeypatch):
    """任务在当前线程里执行，发起的请求返回时已经跑完。"""

    class Inline:
        def __init__(self, cmd, **_):
            self.code = run_job(cmd[-1])

        def wait(self):
            return self.code

    monkeypatch.setattr(jobs.subprocess, "Popen", Inline)
    monkeypatch.setattr(jobs.signal, "signal", lambda *_: None)  # 只能在主线程里设置
    monkeypatch.setattr(jobs.os, "nice", lambda _: 0)


class Pending:
    """子进程已经启动，但还没开始干活。run() 让它在当前线程里执行，end() 让它直接退出。"""

    def __init__(self, cmd, **_):
        self.path, self.code, self.ended = cmd[-1], 0, threading.Event()
        Pending.last = self

    def wait(self):
        self.ended.wait(30)
        return self.code

    def end(self, code=0):
        self.code = code
        self.ended.set()

    def run(self):
        self.end(run_job(self.path))


@pytest.fixture
def pending(inline, monkeypatch):
    monkeypatch.setattr(jobs.subprocess, "Popen", Pending)
    yield Pending
    Pending.last.end()


@pytest.fixture
def fetched(monkeypatch):
    """假的下载：给每个地区生成一个地标数据包，记下调用参数。"""
    calls = []

    def fetch(index, codes, keys, out, report, release=None):
        calls.append((list(codes), list(keys)))
        report("下载 地标", 0.5)
        with PackWriter(out) as w:
            for c in codes:
                w.add(f"overture-landmarks-{c}", "places", [{"uid": "a1", "name": "云帆公园", "lng": ROAD_LNG, "lat": ROAD_LAT0}],
                      {"source": "landmarks", "title": f"地标（{index.by_code[c].name}）", "coordsys": "wgs84",
                       "region": {"adcode": c, "name": index.by_code[c].name}})
            w.manifest["missing"] = ["某地（没有边界）"]
            return w.finish()

    monkeypatch.setattr(sources, "fetch", fetch)
    return calls


def upload(c, name="门店.csv", content=SHOPS, key=ADMIN):
    body = content if isinstance(content, bytes) else content.encode()
    return c.post(FILES, params={"filename": name}, content=body, headers=H(key))


def post(c, url, body=None, key=ADMIN):
    return c.post(url, json=body or {}, headers=H(key))


def get(c, url, key=ADMIN):
    return c.get(url, headers=H(key))


def wait(c, job, key=ADMIN) -> dict:
    """等任务结束；成功的再等到服务用上新数据。"""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        job = get(c, f"{JOBS}/{job['id']}", key).json()
        if job["status"] not in jobs.ACTIVE and job.get("live", True):
            return job
        time.sleep(0.05)
    raise AssertionError(f"任务没有结束: {job}")


def imported(c, name="门店", key=ADMIN, **options) -> dict:
    """上传并导入一个门店文件，返回结束后的任务。"""
    f = upload(c, key=key).json()["file"]
    r = post(c, f"{FILES}/{f['id']}", {"coordsys": "wgs84", "name": name, **options}, key)
    assert r.status_code == 202, r.text
    return wait(c, r.json(), key)


def matched(c, address) -> str | None:
    r = c.get("/v1/geocode", params={"address": address}, headers=H(READ)).json()["results"][0]
    return r["matched"].get("name") if r["precision"] == "poi" else None


def leftovers(c, kind) -> list[str]:
    return os.listdir(os.path.join(c.engine.imports.jobs.root, kind))


# ---------------------------------------------------------------------- 上传文件
def test_upload_check_import(svc):
    """主流程：上传 → 查看识别结果 → 改设置再查 → 导入（真正的子进程）→ 不重启就能查到 → 整体删除。"""
    r = upload(svc, "我的门店.csv", SHOPS.encode("gb18030"))
    assert r.status_code == 201, r.text
    f, check = r.json()["file"], r.json()["check"]
    assert f["filename"] == "我的门店.csv" and check["name"] == "我的门店" and check["encoding"] == "gb18030"
    assert check["mapping"]["name"] == "名称" and check["checked"] == 2 and check["coordsys"]["value"] is None
    url = f"{FILES}/{f['id']}"
    check = post(svc, url + "/inspect", {"coordsys": "wgs84", "name": "门店"}).json()["check"]
    assert check["coordsys"]["value"] == "wgs84" and check["name"] == "门店" and not check["exists"]
    assert matched(svc, "北京市海淀区云帆书店") is None  # 检查不写入

    r = post(svc, url, {"coordsys": "wgs84", "name": "门店"})
    assert r.status_code == 202 and r.json()["status"] == "queued" and r.json()["title"] == "门店" and r.json()["actor"] == "ops"
    job = wait(svc, r.json())
    assert job["status"] == "done" and job["progress"] == 1 and job["result"]["datasets"][0]["written"] == 2, job
    assert matched(svc, "北京市海淀区云帆书店") == "云帆书店"
    assert not {"params", "db", "scope"} & set(job)  # 内部信息不外泄
    assert post(svc, url + "/inspect").status_code == 404 and not leftovers(svc, "files")  # 导入后不留用户的文件

    sets = {d["name"]: d for d in get(svc, "/v1/admin/datasets").json()["items"]}
    assert sets["门店"]["rows"] == 2 and sets["门店"]["actor"] == "ops" and sets["门店"]["origin"] == "file"
    r = svc.delete("/v1/admin/datasets/门店", headers=H(ADMIN))
    assert r.status_code == 202 and wait(svc, r.json())["result"]["deleted"]["rows"] == 2
    assert matched(svc, "北京市海淀区云帆书店") is None
    assert [j["kind"] for j in get(svc, JOBS).json()["items"]] == ["delete", "file"]  # 新的在前


def test_pack_upload(svc, inline, tmp_path):
    """内网环境：在外网机器上用 fetch 生成数据包，上传后可以只选其中几个数据集。"""
    with PackWriter(str(tmp_path / "p.zip")) as w:
        for n in ("a", "b"):
            w.add(n, "places", [{"uid": "1", "name": f"云帆公园{n}", "lng": ROAD_LNG, "lat": ROAD_LAT0}], {"title": n, "license": "CC0"})
        w.finish()
    r = upload(svc, "p.zip", (tmp_path / "p.zip").read_bytes())
    assert [(d["name"], d["rows"], d["license"]) for d in r.json()["pack"]["datasets"]] == [("a", 1, "CC0"), ("b", 1, "CC0")]
    job = wait(svc, post(svc, f"{FILES}/{r.json()['file']['id']}", {"only": ["b"]}).json())
    assert [d["name"] for d in job["result"]["datasets"]] == ["b"]


def test_merge_through_api(svc, inline):
    imported(svc)
    f = upload(svc, content=f"编号,名称,经度,纬度\n2,云帆大饭店,{ROAD_LNG},{ROAD_LAT0}\n").json()
    url = f"{FILES}/{f['file']['id']}"
    assert f["check"]["exists"]["rows"] == 2  # 提示会更新已有的数据集
    d = wait(svc, post(svc, url, {"mode": "merge", "coordsys": "wgs84"}).json())["result"]["datasets"][0]
    assert (d["written"], d["updated"]) == (1, 1)
    assert matched(svc, "北京市海淀区云帆书店") == "云帆书店" and matched(svc, "北京市海淀区云帆大饭店") == "云帆大饭店"


@pytest.mark.parametrize(("name", "content", "status", "message"), [
    ("门店.csv", b"", 400, "文件是空的"),
    ("照片.png", b"\x89PNG\r\n\x1a\n" + bytes(200), 400, "不支持的文件类型 .png"), ("门店.csv", b"\x89PNG\r\n" + bytes(200), 400, "不是文本"),
    ("大文件.csv", b"a,b\n" * 300_000, 413, "超过 1 MB 的上限"),
])
def test_rejected_uploads(svc, name, content, status, message):
    r = upload(svc, name, content)
    assert r.status_code == status and message in r.json()["detail"], r.text
    assert not leftovers(svc, "files")  # 不留下没用的文件


def test_uploaded_name_is_only_a_label(svc):
    r = upload(svc, "../../../tmp/x/../门店.csv").json()["file"]
    assert r["filename"] == "门店.csv" and leftovers(svc, "files") == [r["id"]]
    for bad in ("../../etc/passwd", "20260101-000000-abcdef", "%2e%2e%2fjobs"):
        assert post(svc, f"{FILES}/{bad}/inspect").status_code == 404
        assert get(svc, f"{JOBS}/{bad}").status_code == 404
    assert svc.delete(f"{FILES}/{r['id']}", headers=H(ADMIN)).status_code == 204
    assert svc.delete(f"{FILES}/{r['id']}", headers=H(ADMIN)).status_code == 404


def test_failed_import_keeps_file(svc, inline):
    """导入失败时说明原因，上传的文件还在，改完设置可以接着导入。"""
    url = f"{FILES}/{upload(svc).json()['file']['id']}"
    job = wait(svc, post(svc, url).json())
    assert job["status"] == "failed" and "坐标系" in job["error"] and job["result"] is None
    assert wait(svc, post(svc, url, {"coordsys": "wgs84"}).json())["status"] == "done"


def test_unexpected_error(svc, inline, monkeypatch):
    """程序出错时也要给出结果，不能让界面一直显示进行中。"""
    monkeypatch.setitem(jobs._RUNNERS, "file", lambda *_: 1 / 0)
    job = wait(svc, post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json())
    assert job["status"] == "failed" and "ZeroDivisionError" in job["error"] and "数据没有改动" in job["error"]


# ---------------------------------------------------------------------- 一键导入
def test_one_click_import(svc, inline, fetched):
    c = get(svc, "/v1/admin/sources").json()
    assert c["import"] == {"enabled": True, "reason": None, "sources_reason": None, "max_mb": 1}
    job = wait(svc, post(svc, SOURCES, {"regions": ["海淀区", "110108", "长春市"], "sources": ["landmarks"]}).json())
    assert fetched == [(["110108", "2201"], ["landmarks"])]  # 名称和编码是同一个地区，只下载一次
    assert job["title"] == "海淀区、长春市" and job["status"] == "done" and job["result"]["missing"] == ["某地（没有边界）"]
    assert matched(svc, "北京市海淀区云帆公园") == "云帆公园" and not leftovers(svc, "cache")

    fetched.clear()  # 不指定数据源时用默认的几种
    wait(svc, post(svc, SOURCES, {"regions": ["上海"]}).json())
    assert fetched == [(["31"], list(sources.DEFAULT))]


@pytest.mark.parametrize(("body", "message"), [
    ({"regions": ["深圳市"], "sources": ["amap"]}, "未知数据源: amap；可选：boundaries、"),
    ({"regions": []}, "请选择地区"),
    ({"regions": ["没有这个地方"]}, "没有这个地方"),
])
def test_bad_requests(svc, fetched, body, message):
    r = post(svc, SOURCES, body)
    assert r.status_code == 400 and message in r.json()["detail"] and not fetched


def test_too_many_cities(svc, fetched, monkeypatch):
    monkeypatch.setattr("cngeocoder.imports.MAX_REGIONS", 10)
    r = post(svc, SOURCES, {"regions": ["广东省"]})  # 21 个市
    assert r.status_code == 400 and "一次最多导入 10 个城市" in r.json()["detail"]


def test_without_pyarrow(svc, inline, fetched, monkeypatch):
    """没装 pyarrow 时只影响一键导入，文件照样能导。"""
    monkeypatch.setattr(jobs, "find_spec", lambda _name: None)
    status = get(svc, "/v1/admin/sources").json()["import"]
    assert status["enabled"] and "pyarrow" in status["sources_reason"]
    r = post(svc, SOURCES, {"regions": ["深圳市"]})
    assert r.status_code == 400 and "pip install pyarrow" in r.json()["detail"]
    assert imported(svc)["status"] == "done"


# ---------------------------------------------------------------------- 权限
def test_roles(svc):
    assert svc.get("/v1/admin/sources").status_code == 401
    for r in (get(svc, "/v1/admin/sources", READ), post(svc, SOURCES, {"regions": ["深圳市"]}, READ), upload(svc, key=READ)):
        assert r.status_code == 403


def test_regional_admin(svc, inline, fetched):
    """区域管理员只能往自己的范围里导，也只看得到自己导入的东西。"""
    ops = imported(svc, "总部门店")
    ops_file = upload(svc).json()["file"]["id"]
    for r in (get(svc, f"{JOBS}/{ops['id']}", HAIDIAN), post(svc, f"{JOBS}/{ops['id']}/cancel", key=HAIDIAN),
              post(svc, f"{FILES}/{ops_file}/inspect", key=HAIDIAN), post(svc, f"{FILES}/{ops_file}", key=HAIDIAN),
              svc.delete("/v1/admin/datasets/总部门店", headers=H(HAIDIAN))):
        assert r.status_code == 404, r.text
    assert get(svc, JOBS, HAIDIAN).json()["items"] == [] == get(svc, "/v1/admin/datasets", HAIDIAN).json()["items"]

    for body, message in (({"regions": ["朝阳区", "海淀区"]}, "朝阳区"), ({"regions": ["北京市"]}, "北京市"),
                          ({"regions": [], "sources": ["divisions"]}, "全局管理员")):
        r = post(svc, SOURCES, body, HAIDIAN)
        assert r.status_code in (400, 403) and message in r.json()["detail"], r.text
    assert not fetched
    job = wait(svc, post(svc, SOURCES, {"regions": ["海淀区"]}, HAIDIAN).json(), HAIDIAN)
    assert job["status"] == "done", job["error"]

    mine = imported(svc, "海淀门店", HAIDIAN)
    assert mine["status"] == "done" and mine["result"]["datasets"][0]["written"] == 2
    taken = imported(svc, "总部门店", HAIDIAN)  # 不能用同名数据覆盖别人的
    assert taken["status"] == "failed" and "其他人" in taken["error"]
    assert {d["name"] for d in get(svc, "/v1/admin/datasets", HAIDIAN).json()["items"]} == {"海淀门店", "overture-landmarks-110108"}
    assert len(get(svc, JOBS).json()["items"]) == 4  # 全局管理员看得到全部


# ---------------------------------------------------------------------- 取消、中断、占用
def test_cancel(svc, pending, mini_db):
    before = os.stat(mini_db).st_ino
    job = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    assert post(svc, f"{JOBS}/{job['id']}/cancel").json()["cancelling"] is True
    pending.last.run()
    job = wait(svc, job)
    assert job["status"] == "cancelled" and "没有改动" in job["error"] and os.stat(mini_db).st_ino == before
    r = post(svc, f"{JOBS}/{job['id']}/cancel")
    assert r.status_code == 400 and "已经结束" in r.json()["detail"]


def test_one_job_at_a_time(svc, pending):
    first = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    other = upload(svc, "另一批.csv").json()["file"]["id"]
    r = post(svc, f"{FILES}/{other}", {"coordsys": "wgs84"})
    assert r.status_code == 409 and "门店.csv" in r.json()["detail"]
    # 两个请求同时到达、都通过了检查时，由锁保证只有一个在跑
    lock = svc.engine.imports.jobs.lock
    assert lock.acquire()
    pending.last.run()
    lock.release()
    assert "已有任务在进行" in wait(svc, first)["error"]


@pytest.mark.parametrize(("code", "stage", "message"), [
    (-9, "写入", "可能是内存不足被系统终止），数据没有改动"), (3, "写入", "退出码 3），数据没有改动"), (-9, REPLACING, "数据可能已经更新")])
def test_worker_dies(svc, pending, code, stage, message):
    job = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    state = jobs._State(pending.last.path)
    state.save(stage=stage)
    pending.last.end(code)
    job = wait(svc, job)
    assert job["status"] == "interrupted" and message in job["error"]


def test_interrupted_by_restart(svc, pending):
    """服务重启后没有人等着子进程了，从锁是否有人持有判断任务还在不在。"""
    job = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    state, lock = jobs._State(pending.last.path), svc.engine.imports.jobs.lock
    url = f"{JOBS}/{job['id']}"
    assert get(svc, url).json()["status"] == "queued"  # 刚发起、子进程还没拿到锁，不算中断
    lock.acquire()
    state.save(status="running", stage="写入")
    assert get(svc, url).json()["status"] == "running"
    lock.release()
    job = get(svc, url).json()
    assert job["status"] == "interrupted" and "中断" in job["error"] and job["finished_at"]
    # 中断之后可以重新发起
    job = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    pending.last.run()
    assert wait(svc, job)["status"] == "done"


def test_never_started(svc, pending, monkeypatch):
    job = post(svc, f"{FILES}/{upload(svc).json()['file']['id']}", {"coordsys": "wgs84"}).json()
    monkeypatch.setattr(jobs, "_START_GRACE", -1)
    assert get(svc, f"{JOBS}/{job['id']}").json()["status"] == "interrupted"


def test_cleanup(svc, inline, monkeypatch):
    """过期的上传文件、中断留下的下载缓存、很久以前的任务记录会被清掉。"""
    old = upload(svc).json()["file"]["id"]
    j = svc.engine.imports.jobs
    os.utime(os.path.join(j.files, old), (1, 1))
    with open(os.path.join(j.cache, "x.zip"), "w"):
        pass
    monkeypatch.setattr(jobs, "_KEEP_JOBS", 3)
    first = imported(svc)
    assert not leftovers(svc, "files") and not leftovers(svc, "cache")
    r = post(svc, f"{FILES}/{old}")
    assert r.status_code == 404 and "重新上传" in r.json()["detail"]
    for _ in range(4):
        imported(svc)
    assert len(glob.glob(os.path.join(j.jobs, "*.json"))) == 4  # 发起时留 3 个旧的，加上这一个
    assert get(svc, f"{JOBS}/{first['id']}").status_code == 404
    with open(os.path.join(j.jobs, "20260101-000000-aaaaaa.json"), "w") as f:
        f.write("{")  # 写坏的记录不影响列表
    assert get(svc, JOBS).status_code == 200


# ---------------------------------------------------------------------- 不能导入的情形
def test_read_only_service(mini_db, tmp_path, fetched):
    eng = Engine(Settings(db_path=mini_db, api_keys_file=str(_keys_file(tmp_path))))
    with TestClient(create_app(engine=eng)) as c:
        status = get(c, "/v1/admin/sources").json()["import"]
        assert not status["enabled"] and "GEOCODER_EDITABLE=1" in status["reason"] and "cngeocoder import" in status["reason"]
        for r in (post(c, SOURCES, {"regions": ["深圳市"]}), upload(c), c.delete("/v1/admin/datasets/places.csv", headers=H(ADMIN))):
            assert r.status_code == 409 and "只读" in r.json()["detail"]
        assert {d["name"] for d in get(c, "/v1/admin/datasets").json()["items"]} == {"places.csv", "roads.geojson"}


def test_unwritable_folders(mini_db, tmp_path, monkeypatch):
    (tmp_path / "f").write_text("")
    reason = jobs.Jobs(Settings(db_path=mini_db, import_dir=str(tmp_path / "f" / "x"))).unavailable()
    assert "导入目录不可写" in reason and "GEOCODER_IMPORT_DIR" in reason
    j = jobs.Jobs(Settings(db_path=mini_db, import_dir=str(tmp_path / "elsewhere")))
    assert j.unavailable() is None and j.root == str(tmp_path / "elsewhere")
    monkeypatch.setattr(jobs.os, "access", lambda *_: False)  # 以 root 跑测试时改权限不起作用
    assert "数据文件所在的目录不可写" in j.unavailable()


def test_what_cannot_be_deleted(svc, inline):
    svc.engine.manager.create_place({"name": "在线新增的点", "lng": ROAD_LNG, "lat": ROAD_LAT0})
    with sqlite3.connect(svc.engine.settings.db_path) as db:
        db.execute("INSERT INTO dataset (name, kind, info, imported_at) VALUES ('divisions', 'divisions', '{}', 1)")
    for name, status, message in (("manual", 400, "逐条删除"), ("divisions", 400, "重新建库"), ("没有的", 404, "不存在")):
        r = svc.delete(f"/v1/admin/datasets/{name}", headers=H(ADMIN))
        assert r.status_code == status and message in r.json()["detail"]
    r = svc.delete("/v1/admin/datasets/roads.geojson", headers=H(ADMIN))  # 建库时的数据可以删
    assert wait(svc, r.json())["status"] == "done"


# ---------------------------------------------------------------------- MCP
def tool(c, _tool, **args):
    r = call(c, _tool, args, key=ADMIN)
    return r["content"][0]["text"] if r.get("isError") else json.loads(r["content"][0]["text"])


def test_mcp_import(svc, inline, fetched):
    assert {s["key"] for s in tool(svc, "list_data_sources")["auto"]} >= set(sources.DEFAULT)
    rows = [{"uid": "1", "name": "云帆书店", "lng": ROAD_LNG, "lat": ROAD_LAT0}, {"uid": "2", "name": "云帆饭店", "lng": ROAD_LNG,
                                                                              "lat": ROAD_LAT0 + 0.001}]
    job = tool(svc, "import_places", name="门店", rows=rows, coordsys="wgs84")
    assert wait(svc, job)["status"] == "done"
    assert tool(svc, "get_import_status", id=job["id"])["result"]["datasets"][0]["written"] == 2
    wait(svc, tool(svc, "import_places", name="门店", rows=[{**rows[0], "name": "云帆旗舰店"}], coordsys="wgs84"))
    assert next(d for d in tool(svc, "list_datasets")["items"] if d["name"] == "门店")["rows"] == 2  # 默认按编号更新，不删旧的
    assert matched(svc, "北京市海淀区云帆旗舰店") == "云帆旗舰店" and matched(svc, "北京市海淀区云帆饭店") == "云帆饭店"
    wait(svc, tool(svc, "import_places", name="门店", rows=rows[:1], coordsys="wgs84", mode="replace"))
    assert next(d for d in tool(svc, "list_datasets")["items"] if d["name"] == "门店")["rows"] == 1

    wait(svc, tool(svc, "import_data_source", regions=["海淀区"], sources=["landmarks"]))
    assert fetched == [(["110108"], ["landmarks"])]
    wait(svc, tool(svc, "delete_dataset", name="门店"))
    assert "门店" not in {d["name"] for d in tool(svc, "list_datasets")["items"]}
    assert len(tool(svc, "get_import_status")["items"]) == 5


@pytest.mark.parametrize(("args", "message"), [
    ({"rows": "x"}, "rows"), ({"rows": [1]}, "rows"), ({"rows": [{"name": "x"}] * 2001}, "2000"),
    ({"rows": [{"name": "云帆书店", "lng": ROAD_LNG, "lat": ROAD_LAT0}]}, "coordsys"),  # 判断不出坐标系，不猜
    ({"rows": [{"name": "云帆书店"}], "coordsys": "wgs84"}, "经度"),
    ({"rows": [{"name": "云帆书店", "lng": ROAD_LNG, "lat": ROAD_LAT0}], "coordsys": "wgs84", "mode": "append"}, "mode"),
    ({"rows": [{"name": "云帆书店", "lng": ROAD_LNG, "lat": ROAD_LAT0}], "coordsys": "wgs84", "name": "manual"}, "manual"),
])
def test_mcp_bad_rows(svc, args, message):
    assert message in tool(svc, "import_places", **{"name": "门店", **args})
    assert not glob.glob(os.path.join(svc.engine.imports.jobs.files, "*"))


def test_mcp_roles(svc):
    for name in ("list_data_sources", "import_places", "delete_dataset"):
        r = svc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}, headers=H(READ))
        assert "error" in r.json() or r.json()["result"].get("isError")
