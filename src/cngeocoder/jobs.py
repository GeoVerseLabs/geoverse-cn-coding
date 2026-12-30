"""后台导入任务：管理界面、管理 API 和 MCP 发起的导入。

解析和建索引会占满一个 CPU 核心几十秒，放在服务进程里会拖慢查询，所以每个任务开一个低优先级的子进程
（``cngeocoder import-job``）。状态写在导入目录的 JSON 文件里，每个 worker 都能查到；服务重启不影响正在跑的任务。
同一时间只跑一个任务，由文件锁保证；子进程意外退出时锁随之释放，据此判断任务是否中断。

导入目录（默认是数据文件旁边的 imports）：``files/<编号>/`` 上传的文件，``jobs/<编号>.json`` 任务状态，
``jobs/<编号>.log`` 子进程日志，``cache/`` 下载的数据包（用完即删）。
"""

from __future__ import annotations

import contextlib
import glob
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from importlib.util import find_spec
from typing import TYPE_CHECKING

from .edit import EditError, Forbidden, NotFound, Regions, _in_scope
from .importer import REPLACING, Cancelled, FileLock, ImportBusy, Report, import_pack, remove_dataset
from .userdata import FileSpec, import_file

if TYPE_CHECKING:
    from .engine import Settings

log = logging.getLogger(__name__)

ACTIVE = ("queued", "running")
_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{9}")
_EXT = re.compile(r"(\.[A-Za-z0-9]{1,8}){1,2}$")
_KEEP_JOBS = 100
_KEEP_FILES = 24 * 3600  # 上传后没有导入的文件保留多久（秒）
_START_GRACE = 60  # 子进程多久还没有开始就视为启动失败（秒）


class TooLarge(EditError):
    status = 413


def _new_id() -> str:
    """按时间排序的编号：日期、时间、微秒（十六进制）和随机数。"""
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S-", time.localtime(now)) + f"{int(now % 1 * 1e6):05x}{secrets.token_hex(2)}"


def _write_json(path: str, obj: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Upload:
    """正在上传的文件：一块一块写，超过上限立即中止。"""

    def __init__(self, folder: str, file_id: str, filename: str, actor: str | None, limit: int):
        self.folder, self.limit, self.size = folder, limit, 0
        ext = _EXT.search(filename)
        self.meta = {"id": file_id, "filename": filename, "actor": actor, "uploaded_at": int(time.time()),
                     "file": "data" + (ext.group().lower() if ext else "")}
        os.makedirs(folder)
        self._f = open(os.path.join(folder, self.meta["file"]), "wb")  # noqa: SIM115 由 finish / abort 关闭

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.limit:
            raise TooLarge(f"文件超过 {self.limit >> 20} MB 的上限（GEOCODER_IMPORT_MAX_MB），"
                           "可以拆分后上传，或在服务器上用 cngeocoder import 导入")
        self._f.write(chunk)

    def finish(self) -> dict:
        self._f.close()
        if not self.size:
            raise EditError("文件是空的")
        self.meta["size"] = self.size
        _write_json(os.path.join(self.folder, "meta.json"), self.meta)
        return self.meta

    def abort(self) -> None:
        self._f.close()
        shutil.rmtree(self.folder, ignore_errors=True)


class Jobs:
    def __init__(self, settings: Settings):
        self.db_path = os.path.abspath(settings.db_path)
        self.root = os.path.abspath(settings.import_dir or os.path.join(os.path.dirname(self.db_path), "imports"))
        self.max_bytes = settings.import_max_mb << 20
        self.jobs, self.files, self.cache = (os.path.join(self.root, d) for d in ("jobs", "files", "cache"))
        self.lock = FileLock(os.path.join(self.root, "jobs.lock"))

    def unavailable(self) -> str | None:
        """为什么不能在线导入；None 表示可以。"""
        folder = os.path.dirname(os.path.realpath(self.db_path))
        if not os.access(folder, os.W_OK):
            return f"数据文件所在的目录不可写（{folder}）。导入会整体替换数据文件，请把数据文件放到可写的目录或数据卷"
        try:
            for d in (self.jobs, self.files, self.cache):
                os.makedirs(d, exist_ok=True)
        except OSError as e:
            return f"导入目录不可写（{self.root}）：{e.strerror}。可以用 GEOCODER_IMPORT_DIR 指定别的目录"
        return None

    def _ready(self) -> None:
        reason = self.unavailable()
        if reason:
            raise EditError(reason)

    # ------------------------------------------------------------ 上传的文件
    def upload(self, filename: str, actor: str | None) -> Upload:
        self._ready()
        self._sweep()
        name = os.path.basename(filename.replace("\\", "/")).strip()[:200]
        if not name:
            raise EditError("缺少文件名")
        file_id = _new_id()
        return Upload(os.path.join(self.files, file_id), file_id, name, actor, self.max_bytes)

    def file(self, file_id: str, only: str | None = None) -> dict:
        """上传的文件。only 限定上传者（区域管理员只能用自己上传的）。"""
        try:
            meta = _read_json(os.path.join(self._path(self.files, file_id), "meta.json"))
        except FileNotFoundError:
            meta = None
        if meta is None or (only is not None and meta["actor"] != only):
            raise NotFound("上传的文件不存在，可能已过期，请重新上传")
        return {**meta, "path": os.path.join(self.files, file_id, meta["file"])}

    def drop_file(self, file_id: str, only: str | None = None) -> None:
        self.file(file_id, only)
        shutil.rmtree(os.path.join(self.files, file_id), ignore_errors=True)

    @staticmethod
    def _path(folder: str, item_id: str, ext: str = "") -> str:
        if not _ID.fullmatch(item_id):
            raise NotFound(f"编号不存在: {item_id[:40]}")
        return os.path.join(folder, item_id + ext)

    # ------------------------------------------------------------ 发起
    def import_sources(self, regions: list[str], keys: list[str], title: str, actor: str | None,
                       scope: Regions = None) -> dict:
        """一键导入：下载选定地区、选定来源的公开数据并写入。regions 是库里的区划编码。"""
        if missing := missing_dependency(keys):
            raise EditError(missing)
        for code in regions:
            if not _in_scope(code, scope):
                raise Forbidden(f"超出授权的数据范围: {code}")
        return self._start("sources", title, {"regions": regions, "sources": keys}, actor, scope)

    def import_upload(self, file_id: str, options: dict, actor: str | None, scope: Regions = None) -> dict:
        """导入上传的文件或数据包。options 是 FileSpec 的各项设置。"""
        f = self.file(file_id, actor if scope else None)
        return self._start("file", options.get("name") or f["filename"], {"file": file_id, "options": options}, actor, scope)

    def delete(self, name: str, title: str, actor: str | None, scope: Regions = None) -> dict:
        return self._start("delete", f"删除 {title}", {"name": name}, actor, scope)

    def _start(self, kind: str, title: str, params: dict, actor: str | None, scope: Regions) -> dict:
        self._ready()
        self._sweep()
        busy = next((j for j in self._all() if j["status"] in ACTIVE), None)
        if busy:
            raise ImportBusy(f"已有任务在进行（{busy['title']}），等它结束后再试")
        job = {"id": _new_id(), "kind": kind, "title": title, "params": params, "actor": actor,
               "scope": list(scope) if scope else None, "db": self.db_path, "status": "queued", "stage": "准备",
               "progress": 0.0, "message": None, "created_at": int(time.time()), "started_at": None,
               "finished_at": None, "result": None, "error": None}
        path = self._path(self.jobs, job["id"], ".json")
        _write_json(path, job)
        with open(path[:-5] + ".log", "ab") as out:
            proc = subprocess.Popen([sys.executable, "-m", "cngeocoder.cli", "import-job", path], stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self._watch, args=(proc, path), name="cngeocoder-job", daemon=True).start()
        return self._view(job)

    def _watch(self, proc: subprocess.Popen, path: str) -> None:
        """等子进程结束。正常情况下它自己写好了结果；异常退出（内存不足被系统终止等）时在这里补上。"""
        code = proc.wait()
        with contextlib.suppress(OSError, ValueError):
            job = _read_json(path)
            if job["status"] in ACTIVE:
                why = "，可能是内存不足被系统终止" if code == -signal.SIGKILL else ""
                self._interrupted(job, path, f"任务异常退出（退出码 {code}{why}）")

    @staticmethod
    def _interrupted(job: dict, path: str, error: str) -> None:
        done = job["stage"] == REPLACING
        job.update(status="interrupted", finished_at=int(time.time()),
                   error=error + ("，数据可能已经更新，请查看数据集列表" if done else "，数据没有改动"))
        _write_json(path, job)

    # ------------------------------------------------------------ 查询、取消
    def get(self, job_id: str, only: str | None = None) -> dict:
        job = self._load(self._path(self.jobs, job_id, ".json"))
        if job is None or (only is not None and job["actor"] != only):
            raise NotFound(f"任务不存在: {job_id}")
        return self._view(job)

    def recent(self, limit: int = 20, only: str | None = None) -> list[dict]:
        """最近的任务，新的在前。only 限定发起人。"""
        return [self._view(j) for j in self._all() if only is None or j["actor"] == only][:limit]

    def cancel(self, job_id: str, only: str | None = None) -> dict:
        """请求取消。写入前随时可以停，原数据不变；正在替换数据文件时来不及取消。"""
        job = self.get(job_id, only)
        if job["status"] not in ACTIVE:
            raise EditError("任务已经结束")
        with open(self._path(self.jobs, job_id, ".cancel"), "w"):
            pass
        return self.get(job_id, only)

    def _all(self) -> list[dict]:
        paths = sorted(glob.glob(os.path.join(glob.escape(self.jobs), "*.json")), reverse=True)
        return [j for j in map(self._load, paths) if j]

    def _load(self, path: str) -> dict | None:
        """读任务状态；子进程已经不在的，标记为中断。"""
        try:
            job = _read_json(path)
            if job["status"] in ACTIVE and not self.lock.held() and \
                    (job["status"] == "running" or time.time() - job["created_at"] > _START_GRACE):
                job = _read_json(path)  # 子进程先写结果再释放锁：看到锁已释放后重读一次，才不会把刚完成的误判为中断
                if job["status"] in ACTIVE:
                    self._interrupted(job, path, "任务中断（服务器重启或进程被终止）")
            return job
        except (OSError, ValueError, KeyError):
            return None

    def _view(self, job: dict) -> dict:
        out = {k: v for k, v in job.items() if k not in ("params", "db", "scope")}
        if job["status"] in ACTIVE:
            out["cancelling"] = os.path.exists(self._path(self.jobs, job["id"], ".cancel"))
        return out

    def _sweep(self) -> None:
        """清理过期的上传文件、中断留下的下载缓存和很久以前的任务记录。"""
        old = time.time() - _KEEP_FILES
        for p in glob.glob(os.path.join(glob.escape(self.files), "*")):
            with contextlib.suppress(OSError):
                if os.path.getmtime(p) < old:
                    shutil.rmtree(p, ignore_errors=True)
        if not self.lock.held():
            for p in glob.glob(os.path.join(glob.escape(self.cache), "*")):
                with contextlib.suppress(OSError):
                    os.remove(p)
        for p in sorted(glob.glob(os.path.join(glob.escape(self.jobs), "*.json")), reverse=True)[_KEEP_JOBS:]:
            for f in glob.glob(glob.escape(p[:-5]) + ".*"):
                with contextlib.suppress(OSError):
                    os.remove(f)


def missing_dependency(keys: list[str] | tuple[str, ...]) -> str | None:
    """一键导入缺少的依赖；None 表示齐全。"""
    from .sources import BY_KEY

    if any(k in BY_KEY and BY_KEY[k].regional for k in keys) and find_spec("pyarrow") is None:
        return ("获取开放地图数据需要 pyarrow，请运行 pip install 'cngeocoder[sources]'。"
                "也可以在另一台装好的机器上用 cngeocoder fetch 生成数据包，再上传导入")
    return None


# ---------------------------------------------------------------------- 子进程
class _State:
    """子进程里的任务状态：写进度、响应取消。"""

    def __init__(self, path: str):
        self.path, self.flag = path, path[:-5] + ".cancel"
        self.job = _read_json(path)
        self._saved = 0.0

    def save(self, **kw) -> None:
        self.job.update(kw)
        self._saved = time.monotonic()
        _write_json(self.path, self.job)

    def report(self, stage: str, done: float | None = None, note: str | None = None) -> None:
        if os.path.exists(self.flag):
            raise Cancelled
        if stage == REPLACING:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        changed = stage != self.job["stage"]
        if changed or time.monotonic() - self._saved > 0.5:
            progress = self.job["progress"] if done is None else round(max(self.job["progress"], min(done, 1.0)), 3)
            self.save(stage=stage, progress=progress, message=note)

    def finish(self, status: str, **kw) -> None:
        self.save(status=status, finished_at=int(time.time()), message=None, **kw)


def _scaled(report: Report, start: float, span: float) -> Report:
    return lambda stage, done=None, note=None: report(stage, None if done is None else start + span * done, note)


def run_job(path: str) -> int:
    """执行一个任务（子进程入口）。结果写进任务文件，返回退出码。"""
    state = _State(path)
    job, root = state.job, os.path.dirname(os.path.dirname(path))
    lock = FileLock(os.path.join(root, "jobs.lock"))
    if not lock.acquire(timeout=2):
        state.finish("failed", error="已有任务在进行，等它结束后再试")
        return 1

    def stop(*_):
        raise Cancelled

    signal.signal(signal.SIGTERM, stop)
    with contextlib.suppress(OSError, AttributeError):
        os.nice(10)
    try:
        state.save(status="running", started_at=int(time.time()))
        state.report("准备", 0.0)
        result = _RUNNERS[job["kind"]](job, root, state.report)
        state.finish("done", progress=1.0, stage="完成", result=result)
        return 0
    except Cancelled:
        state.finish("cancelled", error="已取消，数据没有改动")
    except EditError as e:
        log.warning("任务失败: %s", e)
        state.finish("failed", error=str(e))
    except Exception as e:  # noqa: BLE001 任何异常都要写进任务状态，否则界面上一直显示进行中
        log.exception("任务失败")
        state.finish("failed", error=f"内部错误（{type(e).__name__}: {e}），数据没有改动。详细信息见服务器上的 {path[:-5]}.log")
    finally:
        lock.release()
    return 1


def _run_sources(job: dict, root: str, report: Report) -> dict:
    from . import sources
    from .dataset import read_index

    pack = os.path.join(root, "cache", job["id"] + ".zip")
    with contextlib.closing(sqlite3.connect(f"file:{job['db']}?mode=ro", uri=True)) as db:
        index, _ = read_index(db)
    try:
        sources.fetch(index, job["params"]["regions"], job["params"]["sources"], pack, _scaled(report, 0.0, 0.8))
        return import_pack(job["db"], pack, job["actor"], _scaled(report, 0.8, 0.2), regions=_scope(job))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(pack)


def _run_file(job: dict, root: str, report: Report) -> dict:
    from .sources.pack import is_pack

    folder = os.path.join(root, "files", job["params"]["file"])
    try:
        meta = _read_json(os.path.join(folder, "meta.json"))
    except FileNotFoundError as e:
        raise NotFound("上传的文件不存在，可能已过期，请重新上传") from e
    path, options = os.path.join(folder, meta["file"]), job["params"]["options"]
    if is_pack(path):
        result = import_pack(job["db"], path, job["actor"], report, only=options.get("only"), regions=_scope(job))
    else:
        options = {k: v for k, v in options.items() if k != "only"}
        spec = FileSpec(path=path, filename=meta["filename"], **options)
        result = import_file(job["db"], spec, job["actor"], report, _scope(job))
    shutil.rmtree(folder, ignore_errors=True)
    return result


def _run_delete(job: dict, _root: str, report: Report) -> dict:
    return remove_dataset(job["db"], job["params"]["name"], job["actor"], report, _scope(job))


def _scope(job: dict) -> Regions:
    return tuple(job["scope"]) if job["scope"] else None


_RUNNERS: dict[str, Callable[[dict, str, Report], dict]] = {"sources": _run_sources, "file": _run_file, "delete": _run_delete}
