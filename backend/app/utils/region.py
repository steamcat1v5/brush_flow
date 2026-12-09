"""链接归属地判定：判断主机名/IP 属于国内、国外还是内网。

判定规则：
- IP 字面量：私网/回环/链路本地/保留段 -> 内网；其余查中国地址段，命中 -> 国内，未命中 -> 国外。
- 域名：先 DNS 解析取 IP 再按上述规则；解析失败时 .cn 域名按国内处理，其余为未知。

中国地址段数据来自 APNIC delegated-apnic-latest（亚太地址分配总表），
离线存于 app/data/ 下，运行 `python -m app.utils.region` 可重新下载生成。
"""
import bisect
import ipaddress
import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REGION_CN = "cn"
REGION_ABROAD = "abroad"
REGION_LAN = "lan"
REGION_UNKNOWN = "unknown"

APNIC_URL = "https://ftp.apnic.net/stats/apnic/delegated-apnic-latest"

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_V4_FILE = _DATA_DIR / "cn_ipv4_ranges.txt"
_V6_FILE = _DATA_DIR / "cn_ipv6_ranges.txt"

# [start, end] 闭区间列表，按 start 升序；懒加载后缓存
_v4_ranges: list[tuple[int, int]] | None = None
_v6_ranges: list[tuple[int, int]] | None = None


def _load_ranges(path: Path) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    if path.exists():
        for line in path.read_text(encoding="ascii").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            start, end = line.split()
            ranges.append((int(start), int(end)))
    ranges.sort()
    return ranges


def _ensure_loaded() -> None:
    global _v4_ranges, _v6_ranges
    if _v4_ranges is None:
        _v4_ranges = _load_ranges(_V4_FILE)
    if _v6_ranges is None:
        _v6_ranges = _load_ranges(_V6_FILE)


def _in_ranges(value: int, ranges: list[tuple[int, int]]) -> bool:
    idx = bisect.bisect_right(ranges, (value, float("inf"))) - 1
    return idx >= 0 and ranges[idx][0] <= value <= ranges[idx][1]


def is_cn_ip(ip: str) -> bool:
    """判断 IP 是否落在中国的地址段内。"""
    addr = ipaddress.ip_address(ip)
    _ensure_loaded()
    if addr.version == 4:
        assert _v4_ranges is not None
        return _in_ranges(int(addr), _v4_ranges)
    assert _v6_ranges is not None
    return _in_ranges(int(addr), _v6_ranges)


_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # 运营商级 NAT，IPTV 内网源常用


def _classify_addr(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    if addr.is_multicast or addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        return REGION_LAN
    if addr.version == 4 and addr in _CGNAT:
        return REGION_LAN
    return REGION_CN if is_cn_ip(str(addr)) else REGION_ABROAD


def extract_host(url: str) -> str:
    """从 URL 提取主机名（不含端口），失败返回空串。"""
    try:
        return urlparse(url).hostname or ""
    except ValueError:
        return ""


def classify_host(host: str) -> str:
    """分类主机名/IP，返回 cn / abroad / lan / unknown。

    域名会做 DNS 解析（阻塞），请放到线程里跑，如 asyncio.to_thread。
    """
    if not host:
        return REGION_UNKNOWN
    host = host.strip().strip("[]")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return _classify_addr(addr)

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        # 解析失败：.cn 域名按国内处理，其余未知
        tld = host.rstrip(".").rsplit(".", 1)[-1].lower()
        return REGION_CN if tld == "cn" else REGION_UNKNOWN

    # 优先 IPv4，其次 IPv6
    v4 = [i[4][0] for i in infos if i[0] == socket.AF_INET]
    v6 = [i[4][0] for i in infos if i[0] == socket.AF_INET6]
    for candidate in v4 or v6:
        try:
            return _classify_addr(ipaddress.ip_address(candidate))
        except ValueError:
            continue
    return REGION_UNKNOWN


def _merge(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并重叠或相邻的区间。"""
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def regenerate_data() -> str:
    """从 APNIC 重新下载中国的地址分配，生成离线数据文件。"""
    import urllib.request

    req = urllib.request.Request(APNIC_URL, headers={"User-Agent": "BrushFlow/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        text = resp.read().decode("utf-8", errors="replace")

    v4: list[tuple[int, int]] = []
    v6: list[tuple[int, int]] = []
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        fields = line.split("|")
        if len(fields) < 7 or fields[1] != "CN":
            continue
        ftype, start, value = fields[2], fields[3], fields[4]
        try:
            base = int(ipaddress.ip_address(start))
            count = int(value) if ftype == "ipv4" else 1 << (128 - int(value))
        except ValueError:
            continue
        (v4 if ftype == "ipv4" else v6).append((base, base + count - 1))

    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    header = f"# China IP ranges, generated at {datetime.now(timezone.utc).isoformat()}\n# Source: {APNIC_URL}\n"
    for path, ranges in ((_V4_FILE, v4), (_V6_FILE, v6)):
        merged = _merge(ranges)
        path.write_text(header + "\n".join(f"{s} {e}" for s, e in merged) + "\n", encoding="ascii")
        print(f"{path.name}: {len(ranges)} 段 -> 合并后 {len(merged)} 段")

    # 清缓存，让本次进程立即生效
    global _v4_ranges, _v6_ranges
    _v4_ranges = None
    _v6_ranges = None
    return header


if __name__ == "__main__":
    regenerate_data()
