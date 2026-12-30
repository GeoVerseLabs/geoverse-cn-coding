"""在线导入的入口，管理 API、管理界面和 MCP 共用：检查权限和参数，发起后台任务（见 jobs.py）。

每个方法的 actor 是操作人，scope 是授权的数据范围（全局管理员为 None）。区域管理员只能导入范围内的地区，
只能看到、更新、删除自己导入的数据集和自己发起的任务。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from .dataset import list_datasets
from .edit import EditError, Forbidden, NotFound, ReadOnly, Regions, _in_scope
from .jobs import Jobs, Upload, missing_dependency
from .userdata import MODES, FileSpec, dataset_name, inspect

if TYPE_CHECKING:
    from .engine import Engine

MAX_REGIONS = 30


class Imports:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.jobs = Jobs(engine.settings)

    # ------------------------------------------------------------ 状态
    def status(self) -> dict:
        """能不能在线导入。reason 是整体不可用的原因，sources_reason 只影响一键导入（不影响文件导入）。"""
        reason = None
        if not self.engine.store.editable:
            reason = ("服务是只读的。设置 GEOCODER_EDITABLE=1 并把数据文件放在可写的目录后可以在线导入；"
                      "也可以在服务器上用命令行 cngeocoder import 导入，服务会自动加载")
        reason = reason or self.jobs.unavailable()
        from .sources import DEFAULT

        return {"enabled": reason is None, "reason": reason, "sources_reason": missing_dependency(DEFAULT),
                "max_mb": self.engine.settings.import_max_mb}

    def _ready(self) -> None:
        reason = self.status()["reason"]
        if reason:
            raise ReadOnly(reason)

    def catalog(self) -> dict:
        from .sources import catalog

        return {**catalog(), "import": self.status()}

    # ------------------------------------------------------------ 一键导入
    def start_sources(self, regions: list[str], keys: list[str] | None, actor: str | None, scope: Regions) -> dict:
        from .sources import BY_KEY, DEFAULT, expand_regions, resolve_region

        self._ready()
        keys = list(dict.fromkeys(keys or DEFAULT))
        unknown = [k for k in keys if k not in BY_KEY]
        if unknown:
            raise EditError(f"未知数据源: {'、'.join(unknown)}；可选：{'、'.join(BY_KEY)}")
        if scope and any(not BY_KEY[k].regional for k in keys):
            raise Forbidden("更新全国行政区划需要全局管理员")
        index = self.engine.admin
        codes = list(dict.fromkeys(resolve_region(index, r) for r in regions)) if any(BY_KEY[k].regional for k in keys) else []
        if not codes and any(BY_KEY[k].regional for k in keys):
            raise EditError("请选择地区")
        outside = [index.by_code[c].name for c in codes if not _in_scope(c, scope)]
        if outside:
            raise Forbidden(f"超出授权的数据范围: {'、'.join(outside)}")
        if len(expand_regions(index, codes)) > MAX_REGIONS:
            raise EditError(f"一次最多导入 {MAX_REGIONS} 个城市，请分批导入")
        title = "、".join([index.by_code[c].name for c in codes] or [BY_KEY[k].title for k in keys])
        return self.jobs.import_sources(codes, keys, title, actor, scope)

    # ------------------------------------------------------------ 文件
    def upload(self, filename: str, actor: str | None) -> Upload:
        self._ready()
        return self.jobs.upload(filename, actor)

    def check_file(self, file_id: str, options: dict, actor: str | None, scope: Regions) -> dict:
        """检查上传的文件：识别结果、问题和预览；数据包则列出其中的数据集。"""
        from .sources.pack import Pack, is_pack

        f = self.jobs.file(file_id, actor if scope else None)
        out: dict[str, Any] = {"file": {k: f[k] for k in ("id", "filename", "size", "uploaded_at")}}
        if is_pack(f["path"]):
            with Pack(f["path"]) as pack:
                sets = [{k: v for k, v in d.items() if k != "file"} for d in pack.datasets]
                return {**out, "pack": {"created_at": pack.manifest.get("created_at"), "datasets": sets,
                                        "missing": pack.manifest.get("missing") or []}}
        spec = FileSpec(path=f["path"], filename=f["filename"], **options)
        return {**out, "check": inspect(spec, self.engine.indexer, self.engine.store.conn(), scope, actor)}

    def start_file(self, file_id: str, options: dict, actor: str | None, scope: Regions) -> dict:
        self._ready()
        if options.get("name"):
            options = {**options, "name": dataset_name(options["name"])}
        return self.jobs.import_upload(file_id, options, actor, scope)

    def drop_file(self, file_id: str, actor: str | None, scope: Regions) -> None:
        self.jobs.drop_file(file_id, actor if scope else None)

    def import_rows(self, name: str, rows: list[dict], options: dict, actor: str | None, scope: Regions) -> dict:
        """直接给出若干行数据（MCP）：写成一个 JSON 文件，走同样的文件导入。"""
        name = dataset_name(name)
        if options.get("mode") not in (None, *MODES):
            raise EditError(f"mode 只能是 {' 或 '.join(MODES)}")
        up = self.upload(name + ".json", actor)
        try:
            up.write(json.dumps(rows, ensure_ascii=False).encode())
            f = up.finish()
        except BaseException:
            up.abort()
            raise
        options = {**options, "name": name}
        try:
            checked = self.check_file(f["id"], {k: v for k, v in options.items() if k != "mode"}, actor, scope)["check"]
            errors = [i["message"] for i in checked["issues"] if i["level"] == "error"]
            if errors:
                raise EditError("；".join(errors))
            if checked["coordsys"]["value"] is None:
                raise EditError("无法判断坐标系，请用 coordsys 指明（wgs84 / gcj02 / bd09 / cgcs2000）")
            return self.start_file(f["id"], {**options, "coordsys": checked["coordsys"]["value"]}, actor, scope)
        except BaseException:
            self.jobs.drop_file(f["id"])
            raise

    # ------------------------------------------------------------ 任务
    def job(self, job_id: str, actor: str | None, scope: Regions) -> dict:
        return self._live(self.jobs.get(job_id, actor if scope else None))

    def recent(self, limit: int, actor: str | None, scope: Regions) -> list[dict]:
        return [self._live(j) for j in self.jobs.recent(limit, actor if scope else None)]

    def cancel(self, job_id: str, actor: str | None, scope: Regions) -> dict:
        return self.jobs.cancel(job_id, actor if scope else None)

    def _live(self, job: dict) -> dict:
        """live 表示本进程是否已经加载了这次导入的数据（完成后约 2 秒内自动加载）。"""
        if job["status"] == "done":
            job["live"] = (job["result"] or {}).get("data_id") == self.engine.data_id
        return job

    # ------------------------------------------------------------ 数据集
    def datasets(self, actor: str | None, scope: Regions) -> list[dict]:
        items = list_datasets(self.engine.store.conn())
        return [d for d in items if d.get("actor") == actor and "imported_at" in d] if scope else items

    def delete_dataset(self, name: str, actor: str | None, scope: Regions) -> dict:
        self._ready()
        d = next((d for d in self.datasets(actor, scope) if d["name"] == name), None)
        if d is None:
            raise NotFound(f"数据集不存在: {name}")
        if d["origin"] == "manual":
            raise EditError("在线新增的要素不是数据集，请逐条删除")
        if d["kind"] == "divisions":
            raise EditError("行政区划不能单独删除：用内置区划重新建库即可恢复")
        return self.jobs.delete(name, d.get("title") or name, actor, scope)
