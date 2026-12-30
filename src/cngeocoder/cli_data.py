"""命令行的数据部分：数据源目录、一键导入、导入自己的文件、数据集管理。

导入在当前进程里执行，进度写到标准错误。正在运行的服务会自动加载新数据，不需要停机。
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import sqlite3
import sys
import tempfile
import time

from .edit import EditError


def add_commands(sub) -> None:
    from .sources import BY_KEY, DEFAULT
    from .userdata import COORDSYS_NAMES, MODES

    s = sub.add_parser("sources", help="有哪些数据源、许可、怎么导入")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_sources)

    def region_args(p, required: bool) -> None:
        p.add_argument("--region", nargs="+", action="extend", required=required, metavar="地区",
                       help="省、市、区县的名称或编码，可以写多个")
        p.add_argument("--sources", nargs="+", choices=list(BY_KEY), metavar="数据源",
                       help=f"{'、'.join(BY_KEY)}；默认 {'、'.join(DEFAULT)}")
        p.add_argument("--release", help="Overture Maps 版本，默认最新")

    f = sub.add_parser("fetch", help="下载公开数据，生成可以拷到内网导入的数据包")
    region_args(f, required=False)
    f.add_argument("--out", required=True, help="数据包文件，如 shenzhen.zip")
    f.set_defaults(func=cmd_fetch)

    i = sub.add_parser("import", help="导入数据：--region 一键导入公开数据，或者给出自己的文件、数据包",
                       formatter_class=argparse.RawDescriptionHelpFormatter,
                       epilog="例：\n  cngeocoder import --region 深圳市\n"
                              "  cngeocoder import 门店.xlsx --name 门店 --coordsys gcj02 --dry-run\n"
                              "  cngeocoder import 门店.csv --map 名称=店名 经度=X 纬度=Y\n  cngeocoder import shenzhen.zip")
    i.add_argument("file", nargs="?", help="CSV、Excel（xlsx）、JSON、GeoJSON 文件，或 fetch 生成的数据包")
    region_args(i, required=False)
    i.add_argument("--name", help="数据集名称，默认取文件名。同名再次导入即更新")
    i.add_argument("--kind", choices=["places", "roads", "boundaries", "memory"],
                   help="数据类型：地点、道路、行政区边界、确认结果；默认自动识别")
    i.add_argument("--coordsys", choices=list(COORDSYS_NAMES), help="坐标系，默认自动判断，判断不了时会报错")
    i.add_argument("--map", nargs="+", action="extend", metavar="字段=列名", help="指定字段对应的列，如 名称=店名 经度=X；默认自动识别")
    i.add_argument("--mode", choices=list(MODES), default="replace", help="replace 整体替换（默认），merge 按编号增量更新")
    i.add_argument("--sheet", help="Excel 工作表，默认第一个")
    i.add_argument("--header-row", type=int, help="表头所在行（从 1 开始），默认自动判断")
    i.add_argument("--dry-run", action="store_true", help="只检查，不写入")
    i.add_argument("--json", action="store_true", help="结果输出为 JSON")
    i.set_defaults(func=cmd_import)

    d = sub.add_parser("datasets", help="已导入的数据集")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_datasets)
    ds = d.add_subparsers(dest="datasets_cmd")
    rm = ds.add_parser("delete", help="整体删除一个数据集")
    rm.add_argument("name")
    rm.set_defaults(func=cmd_delete)

    j = sub.add_parser("import-job", help=argparse.SUPPRESS)  # 服务进程启动的后台任务
    j.add_argument("path")
    j.set_defaults(func=cmd_job)


# ---------------------------------------------------------------------- 公用
def _db_path(args) -> str:
    from .engine import Settings

    path = args.db or Settings.from_env().db_path
    if not os.path.exists(path):
        raise EditError(f"数据文件不存在: {path}（先运行 cngeocoder build，或用 --db 指定）")
    return path


def _read(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)


def _actor() -> str:
    try:
        return "cli:" + getpass.getuser()
    except (KeyError, OSError):  # 容器里的用户可能没有名字
        return "cli"


class Progress:
    """进度显示：终端里原地刷新，重定向到文件时每个阶段一行。"""

    def __init__(self, out=None):
        self.out = out or sys.stderr
        self.live = self.out.isatty()
        self.stage, self.at, self.width = "", 0.0, 0

    def __call__(self, stage: str, done: float | None = None, note: str | None = None) -> None:
        if not self.live:
            if stage != self.stage:
                print(stage, file=self.out, flush=True)
            self.stage = stage
            return
        if stage == self.stage and time.monotonic() - self.at < 0.1:
            return
        self.stage, self.at = stage, time.monotonic()
        text = (f"{done * 100:3.0f}%  " if done is not None else "      ") + stage + (f"  {note}" if note else "")
        width = sum(2 if ord(c) > 0x2e80 else 1 for c in text)
        self.out.write("\r" + text + " " * max(0, self.width - width))
        self.out.flush()
        self.width = width

    def close(self) -> None:
        if self.live and self.width:
            self.out.write("\r" + " " * self.width + "\r")
            self.out.flush()


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------- 数据源、下载
def cmd_sources(args) -> int:
    from .sources import catalog

    c = catalog()
    if args.json:
        _print_json(c)
        return 0
    print("一键导入（cngeocoder import --region 地区 [--sources 名称…]）\n")
    for s in c["auto"]:
        print(f"  {s['key']:<11}{s['title']}{'' if s['default'] else '（默认不选）'}\n{'':13}{s['what']}\n"
              f"{'':13}来源：{s['origin']}；许可：{s['license']}")
        if s["note"]:
            print(f"{'':13}注意：{s['note']}")
    print("\n其他数据\n")
    how = {"builtin": "已内置", "manual": "自行获取后导入文件", "online": "在线查询"}
    for s in c["others"]:
        print(f"  {s['title']}（{how[s['mode']]}）\n{'':13}{s['what']}" + (f"\n{'':13}{s['how']}" if s.get("how") else ""))
    return 0


def _regions(args, index) -> tuple[list[str], list[str]]:
    from .sources import BY_KEY, DEFAULT, resolve_region

    keys = args.sources or list(DEFAULT)
    if any(BY_KEY[k].regional for k in keys) and not args.region:
        raise EditError("请用 --region 指定地区，如 --region 深圳市")
    return [resolve_region(index, r) for r in args.region or ()], keys


def _fetch(args, index, out: str, progress: Progress) -> dict:
    from .jobs import missing_dependency
    from .sources import fetch

    codes, keys = _regions(args, index)
    if missing := missing_dependency(keys):
        raise EditError(missing)
    return fetch(index, codes, keys, out, progress, args.release)


def cmd_fetch(args) -> int:
    from .admin import AdminIndex, load_admin_aliases, load_admin_csvs
    from .dataset import read_index
    from .engine import Settings

    path = args.db or Settings.from_env().db_path
    if os.path.exists(path):  # 优先用数据文件里的区划（可能更新过）
        with contextlib.closing(_read(path)) as db:
            index, _ = read_index(db)
    else:
        folder = os.environ.get("GEOCODER_ADMIN_DIR", "data/admin")
        index = AdminIndex(load_admin_csvs(folder), load_admin_aliases(folder))
        _load_centers(index, os.path.join(folder, "centroids.csv"))
    progress = Progress()
    try:
        m = _fetch(args, index, args.out, progress)
    finally:
        progress.close()
    print(f"已生成 {args.out}（{os.path.getsize(args.out) / 1e6:.1f} MB）")
    for d in m["datasets"]:
        print(f"  {d['title']}  {d['rows']:,} 条  {d['license']}")
    _print_missing(m)
    print("导入：cngeocoder import " + args.out)
    return 0


def _load_centers(index, path: str) -> None:
    import csv

    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for r in csv.DictReader(line for line in f if not line.startswith("#")):
                a = index.by_code.get(r["adcode"]) or index.by_code.get(r["adcode"].rstrip("0"))
                if a is not None:
                    a.lng, a.lat = float(r["lng"]), float(r["lat"])


def _print_missing(result: dict) -> None:
    for m in result.get("missing") or []:
        print(f"  没有取到：{m}", file=sys.stderr)


# ---------------------------------------------------------------------- 导入
def cmd_import(args) -> int:
    from .dataset import read_index
    from .importer import import_pack
    from .sources.pack import is_pack

    path = _db_path(args)
    if bool(args.file) == bool(args.region or args.sources):
        raise EditError("请给出要导入的文件，或者用 --region 指定地区一键导入公开数据（二选一）")
    progress = Progress()
    try:
        if args.file is None:
            with tempfile.TemporaryDirectory(prefix="cngeocoder-") as tmp:
                with contextlib.closing(_read(path)) as db:
                    index, _ = read_index(db)
                pack = os.path.join(tmp, "data.zip")
                _fetch(args, index, pack, progress)
                result = import_pack(path, pack, _actor(), progress)
        elif not os.path.exists(args.file):
            raise EditError(f"文件不存在: {args.file}")
        elif is_pack(args.file):
            result = import_pack(path, args.file, _actor(), progress, only=args.sources)
        else:
            return _import_file(args, path, progress)
    finally:
        progress.close()
    return _print_result(result, args.json)


def _import_file(args, path: str, progress: Progress) -> int:
    from .userdata import FileSpec, import_file

    spec = FileSpec(path=args.file, filename=os.path.basename(args.file), name=args.name, kind=args.kind,
                    mapping=_mapping(args.map), coordsys=args.coordsys, mode=args.mode, sheet=args.sheet,
                    header_row=args.header_row)
    if args.dry_run or args.map:
        checked = _inspect(path, spec)
        if args.map:  # 只指定了部分字段时，其余的仍然自动识别
            spec.mapping = checked["mapping"]
        if args.dry_run:
            progress.close()
            if args.json:
                _print_json(checked)
            else:
                _print_inspect(checked)
            return 0 if checked["coordsys"]["value"] and all(i["level"] != "error" for i in checked["issues"]) else 1
    result = import_file(path, spec, _actor(), progress)
    progress.close()
    return _print_result(result, args.json)


def _mapping(pairs: list[str] | None) -> dict[str, str] | None:
    """“名称=店名”“lng=X” → {字段: 列名}。字段可以写英文名，也可以写中文名。"""
    if not pairs:
        return None
    from .tabular import FIELDS

    labels = {f.label: k for k, f in FIELDS.items()} | {n: k for k, f in FIELDS.items() for n in f.names}
    out = {}
    for pair in pairs:
        key, eq, column = pair.partition("=")
        key = key.strip()
        if not eq or (key not in FIELDS and key not in labels):
            raise EditError(f"--map 的格式是 字段=列名，字段可用：{'、'.join(f'{k}（{f.label}）' for k, f in FIELDS.items())}")
        out[key if key in FIELDS else labels[key]] = column.strip()
    return out


def _inspect(path: str, spec) -> dict:
    from .build import PlaceIndexer
    from .dataset import read_index
    from .userdata import inspect

    with contextlib.closing(_read(path)) as db:
        return inspect(spec, PlaceIndexer(*read_index(db)), db)


_LEVELS = {"error": "错误", "warning": "注意", "info": "提示"}


def _print_inspect(c: dict) -> None:
    from .dataset import KIND_NAMES
    from .tabular import FIELDS

    where = "，".join(str(v) for v in (c["format"], c["encoding"], c["sheet"] and f"工作表 {c['sheet']}",
                                      c["header_row"] and f"表头在第 {c['header_row']} 行") if v)
    print(f"文件      {c['filename']}（{where}）")
    print(f"数据集    {c['name']}" + (f"（已有 {c['exists']['rows']:,} 条，导入会更新它）" if c["exists"] else "（新建）"))
    print(f"类型      {KIND_NAMES[c['kind']]}")
    cs = c["coordsys"]
    print(f"坐标系    {cs['value'].upper() if cs['value'] else '未确定'}（{cs['reason']}）")
    print("字段      " + "，".join(f"{FIELDS[k].label} ← {v}" for k, v in c["mapping"].items()))
    if c["unused"]:
        print("未使用的列  " + "、".join(c["unused"]))
    print(f"检查了{'前' if c['more'] else '全部'} {c['checked']:,} 行")
    for i in c["issues"]:
        lines = f"：第 {'、'.join(map(str, i['lines']))} 行{'等' if i['count'] > len(i['lines']) else ''}" if i["lines"] else ""
        print(f"  [{_LEVELS[i['level']]}] {i['message']}" + (f"（{i['count']} 行{lines}）" if i["lines"] else ""))
    if not c["coordsys"]["value"]:
        print("请用 --coordsys 指明坐标系")


def _print_result(r: dict, as_json: bool) -> int:
    if as_json:
        _print_json(r)
        return 0
    for d in r["datasets"]:
        if d["kind"] == "divisions":
            print(f"{d.get('title') or d['name']}：共 {d['divisions']:,} 个，其中新增 {d['added']:,}，更名 {d['renamed']:,}，"
                  f"换编码 {d['recoded']:,}，撤销 {d['dropped']:,}")
            for label, names in (("新设区县", d["counties_added"]), ("撤销区县", d["counties_abolished"])):
                if names:
                    print(f"    {label}：{'、'.join(names)}")
            continue
        extra = [f"更新 {d['updated']:,}" if d.get("updated") else "", f"删除旧数据 {d['removed']:,}" if d.get("removed") else "",
                 f"保留在线修改 {d['kept_edits']:,}" if d.get("kept_edits") else "", f"跳过 {d['skipped']:,}" if d.get("skipped") else ""]
        print(f"{d.get('title') or d['name']}：写入 {d['written']:,} 条" + "".join(f"，{e}" for e in extra if e))
        for why, n in (d.get("reasons") or {}).items():
            lines = [str(s["line"]) for s in d.get("samples") or [] if s["reason"] == why and s["line"]][:5]
            print(f"    跳过 {n:,} 条：{why}" + (f"（第 {'、'.join(lines)} 行{'等' if n > len(lines) else ''}）" if lines else ""))
    _print_missing(r)
    return 0


# ---------------------------------------------------------------------- 数据集
def cmd_datasets(args) -> int:
    from .dataset import KIND_NAMES, list_datasets

    with contextlib.closing(_read(_db_path(args))) as db:
        items = list_datasets(db)
    if args.json:
        _print_json({"items": items})
        return 0
    for d in items:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(d["imported_at"])) if d.get("imported_at") else ""
        origin = {"source": "一键导入", "file": "文件导入", "build": "建库", "manual": "在线编辑"}.get(d["origin"], d["origin"])
        print(f"{d['name']}\n    {d.get('title') or d['name']}  {KIND_NAMES.get(d['kind'], d['kind'])} {d['rows']:,} 条  {origin} {when}"
              + (f"\n    {d['license']}  {d['attribution']}" if d.get("license") else ""))
    if not items:
        print("还没有数据。cngeocoder import --region 地区 可以一键导入公开数据")
    return 0


def cmd_delete(args) -> int:
    from .importer import remove_dataset

    progress = Progress()
    try:
        r = remove_dataset(_db_path(args), args.name, _actor(), progress)
    finally:
        progress.close()
    print(f"已删除 {args.name}（{r['deleted']['rows']:,} 条）")
    return 0


def cmd_job(args) -> int:
    from .jobs import run_job

    return run_job(args.path)
