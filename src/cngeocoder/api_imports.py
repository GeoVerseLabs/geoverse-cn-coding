"""数据导入的 HTTP 接口（admin 角色）：数据源目录、一键导入、上传文件、任务进度、数据集管理。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from .auth import Principal
from .imports import Imports


class SourceImport(BaseModel):
    regions: list[str] = Field([], max_length=30, description="省、市、区县的名称或编码；只更新行政区划时不需要")
    sources: list[str] | None = Field(None, max_length=20, description="数据源（见 /v1/admin/sources），默认为全部常用数据源")


class FileOptions(BaseModel):
    """文件的读取方式。没有给出的项自动识别。"""

    name: str | None = Field(None, max_length=60, description="数据集名称，默认取文件名")
    kind: Literal["places", "roads", "boundaries", "memory"] | None = Field(
        None, description="places 地点、roads 道路、boundaries 行政区边界、memory 确认结果")
    mapping: dict[str, str] | None = Field(None, description="字段 → 列名，如 {\"name\": \"店名\", \"lng\": \"X\"}。"
                                                            "没写到的字段自动识别，写成空字符串表示不使用")
    coordsys: str | None = Field(None, description="wgs84 / gcj02 / bd09 / cgcs2000")
    sheet: str | None = Field(None, max_length=100, description="Excel 工作表")
    header_row: int | None = Field(None, ge=1, description="表头所在行，从 1 开始")

    def options(self) -> dict:
        return self.model_dump(exclude_none=True)


class FileImport(FileOptions):
    mode: Literal["replace", "merge"] = Field("replace", description="replace 整体替换同名数据集，merge 按编号增量更新")
    only: list[str] | None = Field(None, description="数据包：只导入其中的这些数据集")


def add_routes(app: FastAPI, imports: Callable[[], Imports], admin: Any) -> None:
    @app.get("/v1/admin/sources", tags=["import"])
    def sources(_p: Principal = admin) -> dict:
        """数据源目录：能一键导入的（auto）、需要自行获取的（others），以及当前服务能不能导入。"""
        return imports().catalog()

    @app.post("/v1/admin/imports/sources", status_code=202, tags=["import"])
    def import_sources(body: SourceImport, p: Principal = admin) -> dict:
        """一键导入：下载指定地区的公开数据并写入。返回后台任务，用 GET /v1/admin/imports/{id} 查进度。"""
        return imports().start_sources(body.regions, body.sources, p.name, p.regions)

    @app.post("/v1/admin/imports/files", status_code=201, tags=["import"],
              openapi_extra={"requestBody": {"required": True, "content": {"application/octet-stream": {
                  "schema": {"type": "string", "format": "binary"}}}}})
    async def upload(request: Request, filename: str = Query(..., min_length=1, max_length=255, description="原文件名"),
                     p: Principal = admin) -> dict:
        """上传文件（请求体就是文件内容），返回识别结果、问题和预览。还没有写入数据，确认后再发起导入。"""
        im = imports()
        up = await run_in_threadpool(im.upload, filename, p.name)
        try:
            async for chunk in request.stream():
                if chunk:
                    await run_in_threadpool(up.write, chunk)
            f = await run_in_threadpool(up.finish)
            return await run_in_threadpool(im.check_file, f["id"], {}, p.name, p.regions)
        except BaseException:  # 超过上限、客户端断开、认不出的格式：不留下文件
            await run_in_threadpool(up.abort)
            raise

    @app.post("/v1/admin/imports/files/{file_id}/inspect", tags=["import"])
    def inspect_file(file_id: str, body: FileOptions, p: Principal = admin) -> dict:
        """换一种读取方式（字段对应、坐标系、工作表……）重新检查。"""
        return imports().check_file(file_id, body.options(), p.name, p.regions)

    @app.post("/v1/admin/imports/files/{file_id}", status_code=202, tags=["import"])
    def import_file(file_id: str, body: FileImport, p: Principal = admin) -> dict:
        """按给定的设置导入上传的文件，返回后台任务。"""
        return imports().start_file(file_id, body.options(), p.name, p.regions)

    @app.delete("/v1/admin/imports/files/{file_id}", status_code=204, tags=["import"])
    def drop_file(file_id: str, p: Principal = admin) -> None:
        imports().drop_file(file_id, p.name, p.regions)

    @app.get("/v1/admin/imports", tags=["import"])
    def jobs(limit: int = Query(20, ge=1, le=100), p: Principal = admin) -> dict:
        """最近的导入任务，新的在前。"""
        return {"items": imports().recent(limit, p.name, p.regions)}

    @app.get("/v1/admin/imports/{job_id}", tags=["import"])
    def job(job_id: str, p: Principal = admin) -> dict:
        return imports().job(job_id, p.name, p.regions)

    @app.post("/v1/admin/imports/{job_id}/cancel", tags=["import"])
    def cancel(job_id: str, p: Principal = admin) -> dict:
        return imports().cancel(job_id, p.name, p.regions)

    @app.get("/v1/admin/datasets", tags=["import"])
    def datasets(p: Principal = admin) -> dict:
        """数据文件里的全部数据来源。区域管理员只能看到自己导入的。"""
        return {"items": imports().datasets(p.name, p.regions)}

    @app.delete("/v1/admin/datasets/{name:path}", status_code=202, tags=["import"])
    def delete_dataset(name: str, p: Principal = admin) -> dict:
        """整体删除一个数据集，返回后台任务。"""
        return imports().delete_dataset(name, p.name, p.regions)
