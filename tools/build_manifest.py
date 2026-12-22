"""从已发布的 GitHub Release 生成 084 工具箱的在线更新清单。"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
CHANNEL_TAGS = {
    "stable": re.compile(r"build([1-9]\d{0,8})", re.I | re.ASCII),
    "test": re.compile(r"(?:test|v\d+\.\d+\.\d+-test\.)([1-9]\d{0,8})", re.I | re.ASCII),
}
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
MAX_PACKAGE = 256 * 1024 * 1024
# 新发布的默认镜像。自有存储可用 "https://downloads.example.com/{tag}/{filename}"。
# 已发布版本可直接编辑 updates/manifest.json 的 mirrors，下一次刷新会保留同一包的修改。
MIRROR_TEMPLATES = (
    "https://gh-proxy.org/{url}",
    "https://gh.hurl.live/{url}",
    "https://ghfast.top/{url}",
)


def fetch_releases(repository):
    result = []
    page = 1
    while True:
        url = f"https://api.github.com/repos/{repository}/releases?per_page=50&page={page}"
        request = Request(url, headers={"User-Agent": "084-toolbox-manifest",
                                        "Accept": "application/vnd.github+json",
                                        "X-GitHub-Api-Version": "2022-11-28"})
        with urlopen(request, timeout=30) as response:
            data = response.read(8 * 1024 * 1024 + 1)
            more = 'rel="next"' in response.headers.get("Link", "")
        if len(data) > 8 * 1024 * 1024:
            raise ValueError("GitHub 发布列表超出预期限额")
        items = json.loads(data)
        if not isinstance(items, list):
            raise ValueError("GitHub 发布列表格式错误")
        result.extend(items)
        if not more:
            return result
        page += 1


def candidates(releases):
    groups = {channel: {} for channel in CHANNEL_TAGS}
    for release in releases:
        if type(release.get("draft")) is not bool or type(release.get("prerelease")) is not bool:
            raise ValueError("GitHub 发布状态缺失")
        if release["draft"]:
            continue
        channel = "test" if release["prerelease"] else "stable"
        tag = release.get("tag_name")
        if not isinstance(tag, str):
            raise ValueError("GitHub 返回了无效标签")
        match = CHANNEL_TAGS[channel].fullmatch(tag)
        if match:
            groups[channel].setdefault(int(match[1]), []).append(release)
    return groups


def confirm_withdrawals(repository, old):
    # An empty successful listing must not erase working download links if the
    # release list and per-tag endpoints disagree temporarily.
    for item in old["releases"]:
        channel = item["channel"]
        tag = item["tag"]
        if channel not in CHANNEL_TAGS or not CHANNEL_TAGS[channel].fullmatch(tag):
            raise ValueError("原清单标签错误")
        url = f"https://api.github.com/repos/{repository}/releases/tags/{quote(tag, safe='')}"
        try:
            with urlopen(Request(url, headers={"User-Agent": "084-toolbox-manifest"}), timeout=30) as response:
                release = json.load(response)
        except HTTPError as exc:
            if exc.code == 404:
                continue
            raise
        if candidates([release])[channel]:
            raise ValueError(f"GitHub 仍公开列出 {tag}，暂时保留原清单")


def _valid_mirror(url):
    if not isinstance(url, str) or len(url) > 2048 or not url.isascii() or any(
            c.isspace() or ord(c) < 32 or ord(c) == 127 or c == chr(92) for c in url):
        return False
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        return False
    if (parsed.scheme != "https" or not host or parsed.netloc.lower() != host or parsed.fragment
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*", host)
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".test", ".invalid"))):
        return False
    return True


def checked_mirrors(urls):
    if not isinstance(urls, list) or len(urls) > 8 or not all(_valid_mirror(url) for url in urls):
        # Local publishing configuration errors must not retire a working release.
        raise RuntimeError("镜像设置无效：请使用最多八个无端口、无认证信息的公网 HTTPS 域名地址")
    return list(dict.fromkeys(urls))


def delta_entries(repository, tag, build, full_size, assets):
    """仅列出同一发布下最近十个可用来源。缺失或异常的增量不影响完整更新。"""
    pattern = re.compile(r"084-Toolbox-Delta([1-9][0-9]{0,8})-" + re.escape(tag) + r"\.zip")
    groups = {}
    for asset in assets:
        name = asset.get("name")
        match = pattern.fullmatch(name) if isinstance(name, str) else None
        if match and 103 <= int(match[1]) < build:
            groups.setdefault(int(match[1]), []).append(asset)
    result = []
    for source in sorted(groups, reverse=True):
        if len(groups[source]) != 1:
            continue
        asset = groups[source][0]
        url = f"https://github.com/{repository}/releases/download/{tag}/{asset['name']}"
        size, digest = asset.get("size"), asset.get("digest")
        if (asset.get("state") != "uploaded" or asset.get("browser_download_url") != url
                or type(size) is not int or not 0 < size < full_size
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            continue
        result.append({"from_build": source, "size": size, "sha256": digest[7:], "url": url})
        if len(result) == 10:
            break
    return result


def entry(repository, channel, build, matches, previous):
    if len(matches) != 1:
        raise ValueError(f"{channel} 有多个标签使用编号 {build}")
    release = matches[0]
    tag = release["tag_name"]
    prefix = "Test" if channel == "test" else "Build"
    filename = f"084-Toolbox-{prefix}{build}.zip"
    assets = [asset for asset in release["assets"] if asset.get("name") == filename]
    if len(assets) != 1 or assets[0].get("state") != "uploaded":
        raise ValueError(f"{tag} 的 {filename} 尚未就绪")
    asset = assets[0]
    url = f"https://github.com/{repository}/releases/download/{tag}/{filename}"
    size = asset.get("size")
    sha = asset.get("digest")
    if (asset.get("browser_download_url") != url or type(size) is not int or not 0 < size <= MAX_PACKAGE
            or not isinstance(sha, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", sha)):
        raise ValueError(f"{tag} 的下载地址、大小或 SHA-256 未通过验证")
    sha = sha[7:]
    mirrors = [template.format(url=url, filename=filename, tag=tag) for template in MIRROR_TEMPLATES]
    if previous and (previous["url"], previous["sha256"]) == (url, sha):
        mirrors = previous["mirrors"]
    body = release.get("body") or ""
    item = {"channel": channel, "build": build, "tag": tag, "size": size, "sha256": sha,
            "notes": body[:8000], "url": url, "mirrors": checked_mirrors(mirrors)}
    deltas = delta_entries(repository, tag, build, size, release["assets"])
    if deltas:
        item["deltas"] = deltas
    return item


def manifest(repository, releases, previous):
    if not REPO.fullmatch(repository) or repository.split("/")[1] in (".", ".."):
        raise ValueError("仓库名无效")
    if previous.get("repository") != repository or previous.get("schema") != 1:
        raise ValueError("原清单的仓库或格式错误")
    old = {item["channel"]: item for item in previous["releases"]}
    result = []
    errors = []
    for channel, by_build in candidates(releases).items():
        if not by_build:
            continue
        build = max(by_build)
        prior = old.get(channel)
        try:
            current = entry(repository, channel, build, by_build[build], prior)
        except ValueError as exc:
            errors.append(str(exc))
            # 不给上传中/损坏的新版本生成下载地址。仅保留仍然公开且未改变的旧包。
            if not prior or prior["build"] not in by_build or prior["build"] == build:
                continue
            try:
                current = entry(repository, channel, prior["build"], by_build[prior["build"]], prior)
            except ValueError:
                continue
            if (current["url"], current["size"], current["sha256"]) != (prior["url"], prior["size"], prior["sha256"]):
                continue
        result.append(current)
    # 旧版仍需原有标签与文件名校验字段。所有用户只接收构建号最高的一条更新。
    result = sorted(result, key=lambda item: item["build"], reverse=True)[:1]
    return {"schema": 1, "repository": repository, "releases": result}, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", "ua935483868-jpg/084-toolbox"))
    parser.add_argument("--output", type=Path, default=ROOT / "updates/manifest.json")
    parser.add_argument("--wait", action="store_true", help="等待刚发布或正在替换的附件")
    args = parser.parse_args()
    if not REPO.fullmatch(args.repository) or args.repository.split("/")[1] in (".", ".."):
        parser.error("无效仓库名")
    empty = {"schema": 1, "repository": args.repository, "releases": []}
    old = json.loads(args.output.read_text("utf-8")) if args.output.exists() else empty
    for delay in ([0, 12, 24, 48] if args.wait else [0]):
        if delay:
            time.sleep(delay)
        current, errors = manifest(args.repository, fetch_releases(args.repository), old)
        if not errors:
            break
    if not current["releases"] and old["releases"] and not errors:
        confirm_withdrawals(args.repository, old)
    rendered = json.dumps(current, ensure_ascii=False, indent=2) + "\n"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(".tmp")
    tmp.write_text(rendered, encoding="utf-8")
    tmp.replace(args.output)
    for message in errors:
        print(message, file=sys.stderr)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            print("incomplete=" + ("true" if errors else "false"), file=stream)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
