"""行政区边界点落面（Shapely 2 / GEOS STRtree，常驻内存）。

区县级全国约 2900 个面、乡镇约 4 万个面，STRtree 查询在微秒级，不需要 PostGIS。
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import shapely
from shapely import STRtree
from shapely.geometry.base import BaseGeometry

from .admin import LEVEL_DISTRICT, is_zone


class BoundaryIndex:
    def __init__(self, items: Iterable[tuple[str, int, BaseGeometry]]):
        by_level: dict[int, tuple[list[str], list[BaseGeometry]]] = {}
        # 开发区和它所在的正式区县会重叠，正式的排在前面，重叠处以正式的为准
        for code, level, geom in sorted(items, key=lambda i: (is_zone(i[0]), i[0])):
            if geom is None or geom.is_empty:
                continue
            codes, geoms = by_level.setdefault(level, ([], []))
            codes.append(code)
            geoms.append(geom)
        self.levels: dict[int, tuple[np.ndarray, list[BaseGeometry], STRtree]] = {}
        for level, (codes, geoms) in by_level.items():
            for g in geoms:
                shapely.prepare(g)
            self.levels[level] = (np.array(codes, dtype=object), geoms, STRtree(geoms))
        self._by_code = {c: g for codes, geoms, _ in self.levels.values() for c, g in zip(codes, geoms, strict=True)}

    @classmethod
    def from_wkb(cls, rows: Iterable[tuple[str, int, bytes]]) -> BoundaryIndex:
        return cls((code, level, shapely.from_wkb(wkb)) for code, level, wkb in rows)

    def __bool__(self) -> bool:
        return bool(self.levels)

    @property
    def finest_level(self) -> int:
        return max(self.levels) if self.levels else 0

    def locate(self, lng: float, lat: float) -> str | None:
        """返回包含该点的最细一级行政区编码。"""
        return self.locate_many(np.array([lng]), np.array([lat]))[0]

    def distance(self, code: str, lng: float, lat: float) -> float | None:
        """点到某个行政区的距离（度），在里面为 0；没有这个行政区的边界时返回 None。"""
        geom = self._by_code.get(code)
        return None if geom is None else float(geom.distance(shapely.Point(lng, lat)))

    def locate_many(self, lngs: np.ndarray, lats: np.ndarray) -> list[str | None]:
        """批量点落面，返回每个点所在的最细一级行政区编码。

        落在开发区里的点，如果同时在某个正式的区县内，取正式的区县（统计局把“净月街道”列在开发区下，
        而数据都按南关区编码）；只有开发区覆盖到的地方（苏州工业园区）才返回开发区的编码。
        """
        out: list[str | None] = [None] * len(lngs)
        if len(lngs) == 0:
            return out
        pts = shapely.points(np.asarray(lngs, dtype=float), np.asarray(lats, dtype=float))
        zones: dict[int, str] = {}
        for level in sorted(self.levels, reverse=True):
            codes, _, tree = self.levels[level]
            pending = np.array([i for i, v in enumerate(out) if v is None and (level >= LEVEL_DISTRICT or i not in zones)],
                               dtype=int)
            if len(pending) == 0:
                break
            best: dict[int, int] = {}
            pairs = tree.query(pts[pending], predicate="intersects")
            for pi, gi in zip(pairs[0], pairs[1], strict=True):
                i = int(pending[pi])
                best[i] = min(best.get(i, len(codes)), int(gi))
            for i, gi in best.items():
                if is_zone(codes[gi]):
                    zones.setdefault(i, codes[gi])
                else:
                    out[i] = codes[gi]
        for i, code in zones.items():
            if out[i] is None:
                out[i] = code
        return out
