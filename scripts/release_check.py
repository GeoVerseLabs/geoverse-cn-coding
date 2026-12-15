"""发布前一致性检查：版本号只在 src/cngeocoder/__init__.py 维护，其他地方必须与它一致。

检查项：
- tag（发布时传入）必须是 v + 版本号；
- CHANGELOG.md 有该版本的小节，发布时还要求写明日期；
- docker-compose.yml 默认镜像 tag、README 里的镜像 tag 与版本号一致。

用法：
    python scripts/release_check.py                     # CI：只查一致性
    python scripts/release_check.py --tag v0.1.1        # 发布：再查 tag 与日期
    python scripts/release_check.py --print-version     # 输出版本号
    python scripts/release_check.py --image-tags        # 输出要打的镜像 tag（正式版含 X.Y 与 latest）
    python scripts/release_check.py --notes out.md      # 把 CHANGELOG 中该版本的小节写入文件
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?$")


def read_version() -> str:
    text = (ROOT / "src/cngeocoder/__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__ = "([^"]+)"', text, re.M)
    if not m:
        sys.exit("src/cngeocoder/__init__.py 里找不到 __version__")
    if not SEMVER.match(m.group(1)):
        sys.exit(f"版本号 {m.group(1)} 不是语义化版本（X.Y.Z 或 X.Y.Z-rc.1）")
    return m.group(1)


def image_tags(version: str) -> list[str]:
    """正式版打 X.Y.Z、X.Y、latest；预发布版只打 X.Y.Z-xxx，避免覆盖 latest。"""
    major, minor, _, pre = SEMVER.match(version).groups()
    return [version] if pre else [version, f"{major}.{minor}", "latest"]


def changelog_section(version: str) -> tuple[str | None, str]:
    """返回（标题行里的日期，小节正文）。没有该版本小节时正文为空串。"""
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(rf"^## \[{re.escape(version)}\](.*)$", text, re.M)
    if not m:
        return None, ""
    date = re.search(r"\d{4}-\d{2}-\d{2}", m.group(1))
    nxt = re.search(r"^## \[", text[m.end():], re.M)
    body = text[m.end(): m.end() + nxt.start()] if nxt else text[m.end():]
    return (date.group(0) if date else None), body.strip()


def check(version: str, tag: str | None) -> list[str]:
    errors = []
    if tag is not None and tag != f"v{version}":
        errors.append(f"tag {tag} 与版本号不符，应为 v{version}（版本号在 src/cngeocoder/__init__.py）")

    date, body = changelog_section(version)
    if not body:
        errors.append(f"CHANGELOG.md 缺少 “## [{version}] - YYYY-MM-DD” 小节")
    elif tag is not None and date is None:
        errors.append(f"CHANGELOG.md 的 [{version}] 小节标题缺少发布日期")

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    if f"${{CNGEOCODER_TAG:-{version}}}" not in compose:
        errors.append(f"docker-compose.yml 的默认镜像 tag 应为 ${{CNGEOCODER_TAG:-{version}}}")

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    found = set(re.findall(r"cngeocoder:(\d+\.\d+\.\d+[0-9A-Za-z.-]*)", readme))
    if not found:
        errors.append("README.md 里没有带版本号的镜像示例（cngeocoder:X.Y.Z）")
    elif found != {version}:
        errors.append(f"README.md 里的镜像版本 {sorted(found)} 与 {version} 不一致")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tag", help="发布用的 git tag，例如 v0.1.1")
    ap.add_argument("--print-version", action="store_true")
    ap.add_argument("--image-tags", action="store_true")
    ap.add_argument("--notes", metavar="FILE")
    args = ap.parse_args()

    version = read_version()
    if args.print_version:
        print(version)
        return 0
    if args.image_tags:
        print(" ".join(image_tags(version)))
        return 0

    errors = check(version, args.tag)
    if errors:
        for e in errors:
            print(f"✗ {e}", file=sys.stderr)
        return 1
    if args.notes:
        Path(args.notes).write_text(changelog_section(version)[1] + "\n", encoding="utf-8")
    print(f"✓ 版本 {version} 一致" + (f"，tag {args.tag} 可以发布" if args.tag else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
