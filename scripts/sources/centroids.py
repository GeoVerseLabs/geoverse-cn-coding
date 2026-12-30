"""生成行政区中心点 data/admin/centroids.csv：把 Overture Maps 的行政区划点（ODbL）按名称和上下级对应到区划编码。

    python scripts/sources/centroids.py

需要 pip install -e ".[sources]"，下载约 120 MB。没对上的写到 var/sources/centroids_report.csv，供人工核查。
上一版有、新版本没有的（多是撤并了的乡镇，内置名录里还在）沿用上一版的位置。
边界、道路、地点不在这里处理，用 cngeocoder fetch / import 按地区获取。
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

import shapely  # noqa: E402

from cngeocoder.admin import (  # noqa: E402
    LEVEL_CITY,
    LEVEL_DISTRICT,
    LEVEL_PROVINCE,
    LEVEL_TOWN,
    ZONE_NAME,
    Admin,
    is_zone,
    load_admin_csvs,
    short_names,
    zone_names,
)
from cngeocoder.geo import haversine  # noqa: E402
from cngeocoder.sources.overture import Overture  # noqa: E402

CHINA_BBOX = (73.4, 3.8, 135.1, 53.6)
COLUMNS = ("id", "geometry", "subtype", "names", "local_type", "region", "hierarchies", "capital_division_ids")
ISO_TO_GB = {"BJ": "11", "TJ": "12", "HE": "13", "SX": "14", "NM": "15", "LN": "21", "JL": "22", "HL": "23",
             "SH": "31", "JS": "32", "ZJ": "33", "AH": "34", "FJ": "35", "JX": "36", "SD": "37", "HA": "41",
             "HB": "42", "HN": "43", "GD": "44", "GX": "45", "HI": "46", "CQ": "50", "SC": "51", "GZ": "52",
             "YN": "53", "XZ": "54", "SN": "61", "GS": "62", "QH": "63", "NX": "64", "XJ": "65", "TW": "71",
             "HK": "81", "MO": "82"}
VAST = {"15", "51", "54", "62", "63", "65"}  # 幅员辽阔的省区，下级离上级中心可以很远
LEVEL_TITLE = {LEVEL_PROVINCE: "省级", LEVEL_CITY: "地级", LEVEL_DISTRICT: "县级", LEVEL_TOWN: "乡级"}
_CJK = re.compile(r"[㐀-鿿·]+")
_GENERIC_ZONE = re.compile(ZONE_NAME)
Point = tuple[float, float]


def clean(name: str | None) -> str | None:
    """名称里的第一段中文：“拉萨市 ལྷ་ས”→ 拉萨市。"""
    m = _CJK.search(name or "")
    return m.group() if m else None


def name_variants(name: str | None) -> list[str]:
    """“武汉经济技术开发区（汉南区）”→ [武汉经济技术开发区, 汉南区]。"""
    parts = [name, *re.findall(r"[（(]([^）)]+)[）)]", name or "")]
    return list(dict.fromkeys(c for c in map(clean, parts) if c))


def town_forms(name: str) -> list[str]:
    out = [name]
    if name.endswith("办事处"):
        out.append(name[:-3])
    if name.endswith("地区办事处"):
        out.append(name[:-5] + "地区")
    return out


def point(row: dict) -> Point:
    g = shapely.from_wkb(row["geometry"])
    if g.geom_type != "Point":
        g = g.representative_point()
    return round(g.x, 6), round(g.y, 6)


def km(a: Point, b: Point) -> float:
    return haversine(*a, *b) / 1000


def ancestors(row: dict) -> list[tuple[str, str, str | None]]:
    """上级，从大到小：(要素 id, 级别, 名称)，不含自己。"""
    return [(e["division_id"], e["subtype"], clean(e["name"])) for e in (row["hierarchies"] or [[]])[0]][:-1]


class Divisions:
    """Overture 的区划点，按级别、名称和上级建好索引。"""

    def __init__(self, rows: list[dict]):
        self.by_id = {r["id"]: r for r in rows}
        self.regions: dict[str | None, dict] = {}
        self.prefectures, self.counties = defaultdict(list), defaultdict(list)  # (省, 名称) → 要素
        self.towns = defaultdict(lambda: defaultdict(list))  # 所属区县的要素 id → 名称 → 乡镇、街道、村
        self.in_city = defaultdict(list)  # (所属地级市的要素 id, 名称) → 各种级别，给开发区用
        for r in rows:
            raw = (r["names"] or {}).get("primary")
            name, sub = clean(raw), r["subtype"]
            if not name:
                continue
            region = (r["region"] or "").removeprefix("CN-") or None  # 少数要素缺省份，按名称全国唯一兜底
            if sub == "region":
                self.regions[ISO_TO_GB.get(region)] = r
            elif sub == "county":
                for v in name_variants(raw):
                    self.prefectures[(region, v)].append(r)
            elif sub == "localadmin":
                for v in name_variants(raw):
                    self.counties[(region, v)].append(r)
            if sub in ("country", "region", "county"):
                continue
            up = ancestors(r)
            city = next((d for d, s, _ in reversed(up) if s == "county"), None)
            if city:
                for v in name_variants(raw):
                    self.in_city[(city, v)].append(r)
            if sub == "locality":
                # 挂到所属区县；东莞、中山这类不设区的市直接挂在地级市下
                owner = next((d for d, s, _ in up if s == "localadmin"), None) or city
                if owner:
                    self.towns[owner][name].append(r)

    def seat(self, row: dict) -> tuple[Point, str]:
        """驻地：capital_division_ids 指向的城镇点；没有时取区划自身的标注点。"""
        for cid in row["capital_division_ids"] or []:
            c = self.by_id.get(cid)
            if c is not None and c["geometry"]:
                return point(c), "seat"
        return point(row), "label"


class Matcher:
    def __init__(self, admins: list[Admin], divisions: Divisions):
        self.admins, self.d = admins, divisions
        self.by_code = {a.code: a for a in admins}
        self.children = defaultdict(list)
        for a in admins:
            self.children[a.parent].append(a)
        self.out: dict[str, tuple[Point, str]] = {}  # 编码 → (中心点, 取法)
        self.matched: dict[str, str] = {}  # 编码 → Overture 要素 id
        self.dropped: list[tuple] = []

    def run(self) -> None:
        for a in sorted(self.admins, key=lambda a: (a.level, a.code)):
            if a.virtual or is_zone(a.code):
                continue
            {LEVEL_PROVINCE: self._province, LEVEL_CITY: self._prefecture, LEVEL_DISTRICT: self._county,
             LEVEL_TOWN: self._town}[a.level](a)
        self._check()
        for a in self.admins:
            if a.level == LEVEL_DISTRICT and is_zone(a.code):
                self._zone(a)

    def _put(self, a: Admin, row: dict, pt: Point, method: str) -> None:
        self.out[a.code], self.matched[a.code] = (pt, method), row["id"]

    # ------------------------------------------------------------ 正式的行政区
    def _province(self, a: Admin) -> None:
        r = self.d.regions.get(a.code)
        if r is not None:
            # 北京市人民政府 2019 年迁至通州，“北京市”按惯例仍取市中心（标注点在天安门一带）
            self._put(a, r, *((point(r), "label") if a.code == "11" else self.d.seat(r)))

    def _named(self, table: dict, a: Admin) -> list[dict]:
        region = next(k for k, v in ISO_TO_GB.items() if v == a.code[:2])
        return table.get((region, a.name)) or table.get((None, a.name)) or []

    def _prefecture(self, a: Admin) -> None:
        found = self._named(self.d.prefectures, a)
        if len(found) == 1:
            self._put(a, found[0], *self.d.seat(found[0]))

    def _county(self, a: Admin) -> None:
        found = self._named(self.d.counties, a)
        city = self.by_code.get(a.code[:4])
        if len(found) > 1:  # 同省重名，看所属的地级市
            above = [{n for _, s, n in ancestors(c) if s == "county"} for c in found]
            if city is None or city.virtual:
                found = [c for c, up in zip(found, above, strict=True) if not up]
            else:
                found = [c for c, up in zip(found, above, strict=True) if city.name in up]
        if len(found) == 1:
            pt, method = self.d.seat(found[0])
            if method == "label":  # 没有标驻地时找同名的城镇点
                same = self.d.towns.get(found[0]["id"], {}).get(a.name, [])
                if len(same) == 1:
                    pt, method = point(same[0]), "seat"
            self._put(a, found[0], pt, method)
        elif city is not None and city.code in self.out and city.name == a.name:
            # 不设区的地级市（东莞、中山、儋州、嘉峪关）：同名的“区县”沿用市的中心点
            self.out[a.code], self.matched[a.code] = (self.out[city.code][0], "seat"), self.matched[city.code]

    def _town(self, a: Admin) -> None:
        pool = self.d.towns.get(self.matched.get(a.parent or "", ""), {})
        r = self._pick_town(pool, a.name)
        if r is not None:
            self._put(a, r, point(r), "locality")

    @staticmethod
    def _pick_town(pool: dict, name: str) -> dict | None:
        for v in town_forms(name):
            found = pool.get(v, [])
            if len(found) > 1:  # 同名的有多个时取乡镇而不是村
                found = [c for c in found if dict(c["local_type"] or []).get("en") in ("town", "city")] or found
            if len(found) == 1:
                return found[0]
        return None

    def _check(self) -> None:
        """离上级中心过远的视为对错了，去掉。省域跨度大（内蒙古东西约 2400 公里），地级市只做宽松检查。"""
        for code in sorted(self.out, key=len):
            a = self.by_code[code]
            up = next((c for c in (code[:6], code[:4], code[:2]) if c != code and c in self.out), None)
            if up is None:
                continue
            limit = {LEVEL_CITY: 2000, LEVEL_DISTRICT: 2000 if len(up) == 2 else 800 if code[:2] in VAST else 400,
                     LEVEL_TOWN: 300 if code[:2] in VAST else 150}[a.level]
            d = km(self.out[code][0], self.out[up][0])
            if d > limit:
                self.dropped.append((code, a.name, "离上级过远", round(d), up))
                del self.out[code]

    def keep(self, previous: dict[str, tuple[str, Point, str]]) -> int:
        """previous：上一版的 编码 → (名称, 中心点, 取法)。返回沿用的条数。"""
        gone = {d[0] for d in self.dropped}
        kept = {c: (pt, method) for c, (name, pt, method) in previous.items()
                if c not in self.out and c not in gone and c in self.by_code and self.by_code[c].name == name}
        self.out |= kept
        return len(kept)

    # ------------------------------------------------------------ 开发区
    def _zone(self, z: Admin) -> None:
        """统计局单列的开发区不是正式行政区，在 OpenStreetMap 里没有统一的级别，按名称在所属的市里找。

        找到的位置要和下属乡镇街道的中心对得上；找不到时就取下属乡镇街道的中心。
        """
        city = self.by_code[z.code[:4]]
        home = self.matched.get(city.code)
        if home is None:
            return
        uppers = [n for u in (city, self.by_code[z.code[:2]]) for n in (u.name, *short_names(u.name, u.level))]
        towns = {}
        for t in self.children[z.code]:
            r = self._pick_town({v: [c for c in self.d.in_city.get((home, v), []) if c["subtype"] == "locality"]
                                 for v in town_forms(t.name)}, t.name)
            if r is not None and km(point(r), self.out[city.code][0]) < 150:
                towns[t.code] = (t, r)
        middle = self._middle([point(r) for _, r in towns.values()])
        found = []
        for form in (z.name, *zone_names(z.name, uppers)):
            generic = _GENERIC_ZONE.fullmatch(form)  # “经济开发区”没有专名，同一个市里可能有好几个
            for r in self.d.in_city.get((home, form), []):
                far = km(point(r), middle) if middle else None
                if far is None and not generic or far is not None and far < (10 if generic else 30):
                    found.append((bool(generic), far or 0, r))
        if found:
            r = min(found, key=lambda f: f[:2])[2]
            self._put(z, r, point(r), "label")
        elif middle:
            self.out[z.code] = (middle, "towns")
        else:
            return
        for t, r in towns.values():
            if km(point(r), self.out[z.code][0]) < 60:
                self._put(t, r, point(r), "locality")

    @staticmethod
    def _middle(points: list[Point]) -> Point | None:
        """中间位置：到其余各点距离之和最小的那个点，个别对错的乡镇不会把它带偏。"""
        if not points:
            return None
        return min(points, key=lambda p: sum(km(p, q) for q in points))


def main() -> int:
    ap = argparse.ArgumentParser(description="生成行政区中心点 centroids.csv")
    ap.add_argument("--release", help="Overture Maps 版本，默认最新")
    ap.add_argument("--admin-dir", default=os.path.join(ROOT, "data", "admin"))
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "admin", "centroids.csv"))
    ap.add_argument("--report", default=os.path.join(ROOT, "var", "sources", "centroids_report.csv"), help="没对上的清单")
    args = ap.parse_args()

    def china(t):
        import pyarrow.compute as pc

        return pc.equal(t["country"], "CN")

    with Overture(args.release) as ov:
        release = ov.release
        print(f"下载 Overture Maps {release} 的行政区划点")
        rows = list(ov.scan("division", CHINA_BBOX, COLUMNS, china, ("country",)))
    m = Matcher(load_admin_csvs(args.admin_dir), Divisions(rows))
    m.run()
    print(f"沿用上一版: {m.keep(read(args.out))} 条")
    write(args.out, release, m)
    os.makedirs(os.path.dirname(args.report), exist_ok=True)
    real = [a for a in m.admins if not a.virtual]
    with open(args.report, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["adcode", "name", "status", "distance_km", "parent"])
        w.writerows(m.dropped)
        gone = {d[0] for d in m.dropped}
        w.writerows([a.code, a.name, "没有对上", "", ""] for a in real if a.code not in m.out and a.code not in gone)
    total, ok = Counter(a.level for a in real), Counter(m.by_code[c].level for c in m.out)
    for level, title in LEVEL_TITLE.items():
        print(f"{title}: {ok[level]}/{total[level]}（{ok[level] / total[level]:.1%}）")
    zones = [a for a in real if a.level == LEVEL_DISTRICT and is_zone(a.code)]
    print(f"其中开发区: {sum(a.code in m.out for a in zones)}/{len(zones)}")
    print(f"共 {len(m.out)} 条 → {args.out}；没对上的见 {args.report}")
    return 0


def read(path: str) -> dict[str, tuple[str, Point, str]]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return {r["adcode"]: (r["name"], (float(r["lng"]), float(r["lat"])), r["method"])
                for r in csv.DictReader(line for line in f if not line.startswith("#"))}


def write(path: str, release: str, m: Matcher) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(f"# 行政区划中心点（WGS84）。来源：Overture Maps Foundation divisions 主题 {release}，\n"
                "# 其数据主要来自 OpenStreetMap。本文件为派生数据库，按 ODbL 1.0 许可：\n"
                "# © OpenStreetMap contributors, Overture Maps Foundation。\n"
                "# 少数已撤并的乡镇沿用更早版本里的位置。\n"
                "# method: seat=区划驻地, label=区划标注点, locality=乡镇同名城镇点, towns=取下属乡镇街道居中的一个（开发区）。\n"
                "# 由 scripts/sources/centroids.py 生成，请勿手改。\n")
        w = csv.writer(f)
        w.writerow(["adcode", "name", "lng", "lat", "coordsys", "method"])
        for code in sorted(m.out):
            (x, y), method = m.out[code]
            w.writerow([code, m.by_code[code].name, f"{x:.6f}", f"{y:.6f}", "wgs84", method])


if __name__ == "__main__":
    sys.exit(main())
