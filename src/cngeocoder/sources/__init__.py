"""数据源目录：有哪些数据可以用、什么许可、怎么导入。

能一键导入的（``AUTO``）按地区自动下载、清洗、写入；其余（``OTHERS``）说明怎么取得、取得后怎么导入。
获取与导入分成两步，中间产物是一个数据包（见 pack.py）：能上网的机器上 ``cngeocoder fetch`` 生成，
拷到内网后用命令行或管理界面导入；在线一键导入就是把两步连着做。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass

from ..admin import LEVEL_CITY, LEVEL_DISTRICT, LEVEL_PROVINCE, LEVEL_TOWN, MUNICIPALITIES, AdminIndex, native_code
from ..edit import EditError
from .http import SourceError
from .pack import PackWriter

__all__ = ["AUTO", "BY_KEY", "DEFAULT", "OTHERS", "Source", "SourceError", "catalog", "expand_regions", "fetch",
           "resolve_region"]

_OSM = {"license": "ODbL-1.0", "license_url": "https://opendatacommons.org/licenses/odbl/1-0/",
        "attribution": "© OpenStreetMap contributors, Overture Maps Foundation"}


@dataclass(frozen=True)
class Source:
    key: str
    title: str
    kind: str  # 数据类型：places | roads | boundaries | divisions
    what: str
    origin: str
    license: str
    license_url: str
    attribution: str
    homepage: str
    note: str = ""
    default: bool = True  # 一键导入时默认选中
    regional: bool = True  # 按地区获取；False 为全国一份
    radius: float = 0  # 附近（米）已有同名地点时不再写入；0 为不检查

    def dataset(self, code: str | None) -> str:
        """数据集名称：每个来源、每个地区一份，重复导入即更新。"""
        return f"overture-{self.key}-{code}" if self.regional else self.key


AUTO = (
    Source("boundaries", "行政区边界", "boundaries",
           "区县边界和能对上编码的乡镇、街道边界。逆地理编码准确判断所在行政区，其他数据自动归到正确的乡镇街道",
           "Overture Maps divisions 主题（主要来自 OpenStreetMap）", homepage="https://docs.overturemaps.org/guides/divisions/",
           note="民间绘制，与法定界线有出入，只用于归属判断。公开展示边界地图时应使用带审图号的标准地图", **_OSM),
    Source("roads", "道路", "roads", "有名称的道路，同一区县内同名路段合成一条。用于道路、交叉口定位和逆地理的“某某路附近”",
           "Overture Maps transportation 主题（OpenStreetMap）", homepage="https://docs.overturemaps.org/guides/transportation/",
           **_OSM),
    Source("landmarks", "地标与公共设施", "places",
           "小区、学校、医院、公园、商场、园区、寺庙、桥梁、火车站、地铁站、公交站、湖泊、山峰等",
           "Overture Maps base 主题（OpenStreetMap）", homepage="https://docs.overturemaps.org/guides/base/",
           note="已去掉军事设施、电力油气设施和没有辨识度的名称", radius=500, **_OSM),
    Source("buildings", "楼宇", "places", "有名称的写字楼、酒店、住宅楼等建筑。同一小区的多栋楼合成一个点",
           "Overture Maps buildings 主题（名称来自 OpenStreetMap）", homepage="https://docs.overturemaps.org/guides/buildings/",
           radius=800, **_OSM),
    Source("pois", "商业与服务地点", "places", "餐饮、酒店、商铺、公司、门诊等，部分带地址",
           "Overture Maps places 主题（Meta、Foursquare、Microsoft 等）", license="CDLA-Permissive-2.0 / Apache-2.0",
           license_url="https://docs.overturemaps.org/attribution/",
           attribution="Overture Maps Foundation（Meta、Microsoft、Foursquare 等）",
           homepage="https://docs.overturemaps.org/guides/places/",
           note="大陆覆盖率低于商业地图，位置精度参差；只取可信度 0.6 以上的，微软来源已从 GCJ-02 转换", radius=1500),
    Source("divisions", "乡级行政区划更新", "divisions",
           "把内置的乡镇、街道（统计局 2023 版）更新到民政部现行口径，含新设、更名、撤并的乡镇街道和新设县市",
           "中国行政区划数据集（持续更新版），整理自民政部地名信息库", license="CC-BY-4.0",
           license_url="https://creativecommons.org/licenses/by/4.0/",
           attribution="数据来源：中国行政区划数据集（持续更新版）· https://github.com/nbsetsail/real-china-division",
           homepage="https://github.com/nbsetsail/real-china-division",
           note="乡级编码会改成民政部口径，与统计局编码有大量不同。业务系统里存过乡级编码的，更新前先确认影响",
           default=False, regional=False),
)
BY_KEY = {s.key: s for s in AUTO}
DEFAULT = tuple(s.key for s in AUTO if s.default)

# 不能一键导入的数据源。mode：builtin 已内置；manual 自行取得后用文件导入；online 查询时在线调用
OTHERS = (
    {"key": "admin", "mode": "builtin", "title": "行政区划", "what": "省、市、县、乡四级名称与编码（2023 年）",
     "license": "WTFPL", "homepage": "https://github.com/modood/Administrative-divisions-of-China"},
    {"key": "aliases", "mode": "builtin", "title": "区划旧名与别称", "what": "撤县设区等历史旧名，以及简称、俗称",
     "license": "CC0-1.0（旧名）", "homepage": "https://github.com/yescallop/areacodes"},
    {"key": "centroids", "mode": "builtin", "title": "行政区中心点", "what": "约 3.8 万个省、市、县、乡中心点",
     "license": "ODbL-1.0", "homepage": "https://docs.overturemaps.org/guides/divisions/"},
    {"key": "own", "mode": "manual", "title": "自有业务数据",
     "what": "门店、网点、客户地址、签收坐标。对命中率帮助最大，也最符合自己的使用场景",
     "how": "导出成 Excel 或 CSV，用文件导入，列名会自动识别", "license": "自有"},
    {"key": "opendata", "mode": "manual", "title": "政府公共数据开放平台",
     "what": "各省市开放的标准地址、学校、医院、公园、公交站等名录",
     "how": "在当地平台下载 CSV、Excel 或 JSON 后用文件导入。先看清使用条款和坐标系",
     "license": "以各平台条款为准"},
    {"key": "tianditu-boundary", "mode": "manual", "title": "天地图、全国地理信息资源目录服务系统",
     "what": "法定来源的行政区边界、1:100 万基础地理数据",
     "how": "注册申请后下载，转成 GeoJSON（QGIS 或 ogr2ogr）后用文件导入，坐标系选 CGCS2000", "license": "以平台条款为准",
     "homepage": "https://www.webmap.cn/"},
    {"key": "osm", "mode": "manual", "title": "OpenStreetMap 全量数据",
     "what": "比一键导入更新更及时，也可以自己决定取哪些类别",
     "how": "从 Geofabrik 下载分省数据，用 osmium 或 ogr2ogr 导出 GeoJSON 后用文件导入", "license": "ODbL-1.0",
     "homepage": "https://download.geofabrik.de/asia/china.html"},
    {"key": "tianditu", "mode": "online", "title": "天地图地理编码",
     "what": "本地数据定位不到时在线查询，结果进待审核队列，确认后写入本地",
     "how": "设置环境变量 TIANDITU_TK", "license": "以平台条款为准", "homepage": "https://lbs.tianditu.gov.cn/"},
)


def catalog() -> dict:
    return {"auto": [asdict(s) for s in AUTO], "others": [dict(s) for s in OTHERS]}


# ---------------------------------------------------------------------- 地区
def resolve_region(index: AdminIndex, text: str) -> str:
    """地区名称或编码 → 库里的编码。重名时报错并列出候选。"""
    text = (text or "").strip()
    if text.isdigit():
        code = native_code(text)
        if code not in index.by_code:
            raise EditError(f"未知区划编码: {text}")
        return code
    chains = index.resolve(text, top=5) if text else []
    exact = [a for a in index.lookup_name(text) if a.level < LEVEL_TOWN]
    if len({a.code for a in exact}) == 1:
        return exact[0].code
    if len(exact) > 1:  # “鼓楼区”全国有好几个；“吉林”既是省又是市，取上级
        top = min(a.level for a in exact)
        best = [a for a in exact if a.level == top]
        if len(best) == 1 and top < LEVEL_DISTRICT:
            return best[0].code
        full = "、".join(f"{''.join(x.name for _, x in sorted(index.lineage(a.code).items()))}（{a.code}）" for a in exact[:8])
        raise EditError(f"“{text}”有多个，请写全称或编码：{full}")
    if chains and chains[0].finest is not None and chains[0].end == len(text):
        return chains[0].finest.code
    raise EditError(f"认不出地区“{text}”，请写省、市、区县的名称或编码")


def expand_regions(index: AdminIndex, codes: Iterable[str]) -> list[str]:
    """一键导入的单位是地级市（直辖市按市，也可以只选一个区县）；选了省就展开成它的各个市。"""
    out: list[str] = []
    for code in codes:
        a = index.by_code[code]
        if a.code[:2] in ("71", "81", "82"):
            raise EditError("港澳台地区暂不支持一键导入，请用文件导入")
        if a.level == LEVEL_TOWN:
            raise EditError(f"最小按区县导入：{a.name}属于{index.by_code[code[:6]].name}")
        if a.level == LEVEL_PROVINCE and code not in MUNICIPALITIES:
            # 省直辖的县级市（仙桃、济源、石河子等）挂在占位节点下，各自作为一个单位
            kids = index.descendants(code, 1)
            out += sorted(k.code for k in kids if k.level in (LEVEL_CITY, LEVEL_DISTRICT))
        else:
            out.append(code)
    return list(dict.fromkeys(out))


def region_title(index: AdminIndex, code: str) -> str:
    return "".join(a.name for _, a in sorted(index.lineage(code).items()))


# ---------------------------------------------------------------------- 获取
Report = Callable[[str, "float | None", "str | None"], None]


def fetch(index: AdminIndex, codes: Iterable[str], keys: Iterable[str], out: str, report: Report,
          release: str | None = None) -> dict:
    """下载并清洗选定地区、选定数据源的数据，写成一个数据包。返回数据包的清单。"""
    wanted = [s for s in AUTO if s.key in set(keys)]
    unknown = set(keys) - set(BY_KEY)
    if unknown:
        raise EditError(f"未知数据源: {'、'.join(sorted(unknown))}；可选：{'、'.join(BY_KEY)}")
    regional = [s for s in wanted if s.regional]
    units = expand_regions(index, codes) if regional else []
    if regional and not units:
        raise EditError("需要指定地区")
    total = len(units) * len(regional) + sum(1 for s in wanted if not s.regional)
    done = 0
    with PackWriter(out) as pack:
        if any(s.key == "divisions" for s in wanted):
            from . import divisions

            report("下载 乡级行政区划更新", done / total, None)
            rows, version = divisions.download()
            _add(pack, BY_KEY["divisions"], None, None, rows, version)
            done += 1
        if units:
            from . import overture as ov

            state = {"stage": "", "done": 0.0}

            def tick() -> None:
                report(state["stage"], state["done"], f"已下载 {client.http.bytes / 1e6:.0f} MB")

            report("连接 Overture Maps", done / total, None)
            names = set(index.forms)
            makers = {"roads": ov.road_rows, "landmarks": ov.landmark_rows, "buildings": ov.building_rows,
                      "pois": ov.poi_rows}
            missing = []
            with ov.Overture(release, tick=lambda: tick()) as client:
                for code in units:
                    title = region_title(index, code)
                    state.update(stage=f"下载 {title} 行政区边界", done=done / total)
                    tick()
                    try:
                        area = ov.fetch_area(client, index, code)
                    except SourceError as e:
                        if len(units) == 1:
                            raise
                        missing.append(f"{title}（{e}）")  # 整省导入时个别市缺边界，不影响其他市
                        done += len(regional)
                        continue
                    for s in regional:
                        state.update(stage=f"下载 {title} {s.title}", done=done / total)
                        tick()
                        rows = ov.boundary_rows(area) if s.key == "boundaries" else makers[s.key](client, area, names)
                        _add(pack, s, code, title, rows, client.release, list(area.bbox))
                        done += 1
                pack.manifest["missing"] = missing
        return pack.finish()


def _add(pack: PackWriter, s: Source, code: str | None, region: str | None, rows: list[dict], release: str,
         bbox: list[float] | None = None) -> None:
    pack.add(s.dataset(code), s.kind, rows, {
        "source": s.key, "title": f"{s.title}（{region}）" if region else s.title,
        "region": {"adcode": code, "name": region} if code else None, "bbox": bbox, "release": release,
        "license": s.license, "license_url": s.license_url, "attribution": s.attribution, "url": s.homepage,
        "coordsys": "wgs84", "fetched_at": time.strftime("%Y-%m-%d")})
