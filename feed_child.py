"""在子进程里拉取并解析一个 RSS 源。

由 plugin.py 的 ``fetch_feed`` 以脚本方式启动，一次一个源；插件进程从不导入本文件。源里的每个字节都由
它的主人决定，所以下载、解压、解析全在这里：总时长由父进程限制（这里再给自己定一个闹钟，父进程被强行
杀掉时也会结束），CPU 时间与内存由内核限制，超出时死的是这个子进程，不是所有插件共用的那个进程。

协议：参数是父进程的 sys.path（JSON）；stdin 是一个 JSON 对象（见 ``_answer``）；stdout 是回答：
``{"title": …, "items": […], "ids": […]}`` 或 ``{"error": "可以直接给麦麦看的原因"}``。
"""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import ipaddress
import json
import math
import re
import signal
import socket
import sys
from email.utils import parsedate_to_datetime
from html import unescape
from io import BytesIO
from typing import Any
from urllib.request import getproxies, proxy_bypass

# 父进程的路径只补缺的（它从用户的 site-packages 与 PYTHONPATH 找到的依赖），排在子进程自己的后面：
# 别的插件目录里叫 html.py 的文件不能顶掉标准库
if __name__ == "__main__":
    sys.path[:] = dict.fromkeys([*sys.path, *json.loads(sys.argv[1])])

try:
    import feedparser
    import httpx
except ImportError as exc:
    if __name__ != "__main__":
        raise
    print(json.dumps({"error": f"缺少依赖 {exc.name}：重启 MaiBot 会按 _manifest.json 自动安装"}))
    sys.exit()

# 进聊天前每一项截到的长度，按 21 个真实的源（2026-12，457 条）量过：
# 摘要用来决定要不要打开原文。六成条目的摘要本来就不到 500 字符，更长的多是播客介绍、论文摘要和全文
_MAX_SUMMARY_CHARS = 500
_MAX_TITLE_CHARS = 300  # 最长 239
_MAX_DATE_CHARS = 100  # RFC 822 与 ISO 的日期都不到 40
_MAX_URL_CHARS = 2000  # 最长的链接 956
# 更长的条目 ID 改用摘要值：截断会让两个条目变成同一个。上限与算法都和 plugin._short_id 相同，在这里就换：
# 回答里带着几百个 ID，插件要在所有插件共用的循环里读它。500 个 2000 字的四字节字符是 12 MB，200 字的 1.2 MB
_MAX_ID_CHARS = 200

# NAT64 公知前缀（RFC 6052），低 32 位是 IPv4 地址
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_TAG_RE = re.compile(r"<[^>]+>")
# 2026/12/25、2026.12.25、2026年12月25日：feedparser 只读出年份，月份取今天的、日期取 1（6.0.14 实测）
_YMD_RE = re.compile(r"^\s*(\d{4})\s*[/.年]\s*(\d{1,2})\s*[/.月]\s*(\d{1,2})日?")


class Refused(Exception):
    """可以直接给麦麦看的原因。"""


# --------------------------------------------------------------------------- #
# 出站安全（SSRF 防护）
# --------------------------------------------------------------------------- #


def _is_private_address(address: str) -> bool:
    """判断 IP 字符串是否不是公网单播地址（内网 / 环回 / 链路本地 / 运营商级 NAT / 保留 / 多播）。"""
    try:
        ip_obj = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip_obj.version == 6:
        # IPv4 映射 / 6to4 / NAT64 按内嵌的 IPv4 判断
        embedded = ip_obj.ipv4_mapped or ip_obj.sixtofour
        if embedded is None and ip_obj in _NAT64_PREFIX:
            embedded = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
        if embedded is not None:
            ip_obj = embedded
    return bool(
        not ip_obj.is_global
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or getattr(ip_obj, "is_site_local", False)
    )


def _resolve_public(host: str) -> list[str]:
    """解析 host（httpx 实际要连接的 ASCII 名或 IP 字面量），任一结果不是公网地址即拒绝。"""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise Refused(f"域名解析失败：{host}（{exc}）") from exc
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if any(_is_private_address(address) for address in addresses):
        raise Refused(
            f"目标地址 {host} 解析到内网/保留地址，已被安全策略拦截"
            "（可在配置 rss.allow_private_networks 中放行）"
        )
    return addresses


class _GuardedTransport(httpx.BaseTransport):
    """SSRF 防护传输层：检查过的地址就是实际连接的地址，重定向的每一跳同样经过这里。

    直连时把 httpx 要用的 ASCII 主机名只解析一次，全部结果须为公网地址，然后连接这些 IP 本身；
    Host 头、TLS 的 SNI 与证书校验仍用主机名。经代理时域名由代理解析，这里只能在发出前按本机
    解析结果检查一次。
    """

    def __init__(self) -> None:
        self._transports: dict[str, httpx.HTTPTransport] = {}

    @staticmethod
    def _proxy_for(url: httpx.URL) -> str:
        """传了 transport 后 httpx 不再读环境变量代理，这里按它的默认行为补上。"""
        env = getproxies()
        proxy = env.get(url.scheme) or env.get("all") or ""
        if not proxy or proxy_bypass(url.raw_host.decode("ascii")):
            return ""
        return proxy if "://" in proxy else f"http://{proxy}"

    def _transport_for(self, proxy: str) -> httpx.HTTPTransport:
        transport = self._transports.get(proxy)
        if transport is None:
            if proxy:
                transport = httpx.HTTPTransport(proxy=proxy)
            else:
                # 直连按 IP 建连接，所以不能复用：否则为 a.example 校验过证书的连接会被拿去请求
                # 解析到同一 IP 的 b.example
                transport = httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))
            self._transports[proxy] = transport
        return transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        addresses = _resolve_public(host)
        proxy = self._proxy_for(request.url)
        transport = self._transport_for(proxy)
        if proxy:
            return transport.handle_request(request)
        # 逐个地址尝试（没有 happy eyeballs），IPv4 在前：常见故障是 IPv6 路由丢包，
        # 先试它会每个请求都等满连接超时；没有路由的地址族则立即失败，不耽误下一个
        addresses.sort(key=lambda address: ":" in address)
        first: Exception | None = None
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,  # Host 头仍是原主机名
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return transport.handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                first = first or exc
        # 报第一个的原因：排在后面的多半是没有路由的 IPv6，它的“网络不可达”会盖住真正的原因
        raise first or Refused(f"域名解析失败：{host}")

    def close(self) -> None:
        for transport in self._transports.values():
            transport.close()


def _check_response(response: httpx.Response) -> None:
    """httpx 的响应钩子，重定向的每一跳都经过：不让正文还没轮到我们计数就在内存里膨胀。"""
    if response.has_redirect_location:
        # httpx 会把重定向的正文整个读进内存并解压，不设上限；没有人看它，直接丢掉
        response.stream.close()
        response.stream = httpx.ByteStream(b"")
        response.headers.pop("content-encoding", None)
        return
    codings = [coding.strip().lower() for coding in response.headers.get_list("content-encoding", split_commas=True)]
    # 套两层压缩时几百字节就能解出几 GB；br 与 zstd 没有请求过，解压也不限大小。单层 gzip 或 deflate 最多
    # 放大约 1000 倍，一次多出 64 MiB：实测（2026-12）子进程地址空间峰值 186 MiB，在内存上限之内
    # 其余的名字（aws-chunked、identity，或逗号后面空着）httpx 当作没有压缩，有的服务器会写在 gzip 旁边
    if codings.count("gzip") + codings.count("deflate") > 1 or {"br", "zstd"} & set(codings):
        raise Refused(f"不接受的内容编码：{', '.join(codings)}")


def download(
    url: str, *, timeout: float, max_bytes: int, allow_http: bool, allow_private_networks: bool
) -> bytes:
    """取回解压后的正文，超过 max_bytes 即中止。"""

    def check_hop(request: httpx.Request) -> None:
        # httpx 的请求钩子，重定向的每一跳都经过
        if request.url.scheme == "http" and not allow_http:
            raise Refused("仅允许 https 订阅地址（可在配置 rss.allow_http 中放行 http）")
        if request.url.scheme not in ("http", "https") or not request.url.host:
            raise Refused("URL 必须是有效的 http/https 地址")

    if httpx.URL(url).userinfo:
        raise Refused("URL 不允许内嵌认证信息")
    body = bytearray()
    with (
        httpx.Client(
            follow_redirects=True,
            timeout=timeout,
            headers={"Accept-Encoding": "gzip, deflate"},
            event_hooks={"request": [check_hop], "response": [_check_response]},
            transport=None if allow_private_networks else _GuardedTransport(),
        ) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        for chunk in response.iter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise Refused(f"内容超过 {max_bytes >> 20} MiB，已中止下载")
    return bytes(body)


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def _clip(value: Any, limit: int) -> str:
    """并成一行再截断：换行会让一条摘要冒充模板里的另一条。"""
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _ymd_date(text: str) -> Any:
    """上面几种写法换成横线，再交给 feedparser 自己读（时间与时区照认）。"""
    iso, found = _YMD_RE.subn(lambda match: f"{match[1]}-{match[2]:0>2}-{match[3]:0>2}", text)
    return feedparser.datetimes._parse_date(iso) if found else None


feedparser.registerDateHandler(_ymd_date)


def _entry_date(entry: Any) -> str:
    return str(entry.get("published") or entry.get("updated") or "").strip()


def _entry_moment(entry: Any) -> int | None:
    """条目的时刻（UTC 时间戳），读不出来是 None。先后只按它排，插件不再自己读日期文字。"""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    try:
        # RSS 2.0 的日期没写时区，或者月份写在前面，feedparser 就不认；标准库认，没写时区的当作 UTC
        return calendar.timegm(parsed or parsedate_to_datetime(_entry_date(entry)).utctimetuple())
    except (ValueError, OverflowError):  # 不是日期；或者 0000-00-00 之类：feedparser 照样给出公元 0 年
        return None


def _entry_id(entry: Any, feed_url: str) -> str:
    """条目的身份。已见列表存在盘上，规则一变旧条目就会再来一遍。"""
    found = str(entry.get("id") or "").strip() or str(entry.get("link") or "").strip()
    if found and len(found) <= _MAX_ID_CHARS:
        return found
    title = str(entry.get("title") or "").strip()
    identity = found or f"{feed_url}|{title}|{_entry_date(entry)}"
    return "hash:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _entry_summary(entry: Any) -> str:
    contents = [content.get("value") for content in entry.get("content") or []]
    for html in (entry.get("summary"), *contents[:1]):
        if text := _clip(unescape(_TAG_RE.sub("", str(html or ""))), _MAX_SUMMARY_CHARS):
            return text
    return ""


def parse(content: bytes, url: str, *, max_items: int, max_ids: int) -> dict[str, Any]:
    """解析出 feed 标题与条目：按日期最新的 max_items 个（新的在前），接着是源里排在最前的 max_items 个
    里还没有的。同一个 ID 只留一条，所以最多两倍。ids 是按日期最新的 max_ids 个条目的 ID（新的在前），
    插件第一次见到这个源时拿它当基线。"""
    # 直接给 bytes 的话，feedparser 会先拿它当文件名去打开：正文是 /dev/zero 的源会读个没完
    parsed = feedparser.parse(BytesIO(content))
    if not parsed.get("version") and not parsed.entries:
        raise Refused("响应内容不是有效的 RSS/Atom feed")
    # 没有可读日期的排在后面，彼此保持源里的先后
    listed = [(_entry_moment(entry), entry) for entry in parsed.entries]
    newest = sorted(listed, key=lambda pair: float("-inf") if pair[0] is None else pair[0], reverse=True)
    title = _clip(parsed.feed.get("title"), _MAX_TITLE_CHARS) or _clip(url, _MAX_TITLE_CHARS)
    items: dict[str, dict[str, Any]] = {}
    # 源自己排在最前的也要看（0.4.3 看的正是这些）：热榜、“最近更新”一类的源，新来的条目日期可以比
    # 三十条都旧，或者没有日期
    for moment, entry in [*newest[:max_items], *listed[:max_items]]:
        item_id = _entry_id(entry, url)
        if item_id not in items:
            items[item_id] = {
                "id": item_id,
                "title": _clip(entry.get("title"), _MAX_TITLE_CHARS) or "（无标题）",
                "link": _clip(entry.get("link"), _MAX_URL_CHARS),
                "summary": _entry_summary(entry),
                "published": _clip(_entry_date(entry), _MAX_DATE_CHARS),
                "timestamp": moment,
                "feed_name": title,
                "feed_url": url,
            }
    ids: dict[str, None] = {}
    for _, entry in newest:
        if len(ids) >= max_ids:
            break
        ids[_entry_id(entry, url)] = None
    return {"title": title, "items": list(items.values()), "ids": list(ids)}


# --------------------------------------------------------------------------- #
# 子进程入口
# --------------------------------------------------------------------------- #


def _set_kernel_limits(cpu_seconds: int, memory_bytes: int) -> None:
    """CPU 时间、地址空间与核心转储的内核上限。Windows 没有 resource 模块，只剩父进程的总时限。"""
    # 整机或容器内存不够时，让内核先杀这个子进程，而不是所有插件共用的进程（只有 Linux 有这个文件）
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as file:
        file.write("1000")
    try:
        import resource
    except ImportError:
        return
    # 软硬上限相同：CPU 超时内核直接 SIGKILL
    for name, value in (("RLIMIT_CPU", cpu_seconds), ("RLIMIT_AS", memory_bytes), ("RLIMIT_CORE", 0)):
        with contextlib.suppress(ValueError, OSError):  # 系统不支持这一项（macOS 的 RLIMIT_AS），或已有更低的硬上限
            resource.setrlimit(getattr(resource, name), (value, value))


def _answer(request: dict[str, Any]) -> dict[str, Any]:
    url = request["url"]
    try:
        content = download(
            url,
            timeout=request["timeout"],
            max_bytes=request["max_bytes"],
            allow_http=request["allow_http"],
            allow_private_networks=request["allow_private_networks"],
        )
        return parse(content, url, max_items=request["max_items"], max_ids=request["max_ids"])
    except Refused as exc:
        reason = str(exc)
    except httpx.HTTPStatusError as exc:
        reason = f"HTTP {exc.response.status_code}"
    except MemoryError:
        reason = "内容占用的内存超过上限"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
    return {"error": _clip(reason, _MAX_TITLE_CHARS)}


def _main() -> None:
    request = json.load(sys.stdin)
    # 总时限平时由父进程执行；父进程被强行杀掉时没人来收，靠这个闹钟（Windows 没有）
    if hasattr(signal, "alarm"):
        signal.alarm(math.ceil(request["wall_seconds"]))
    _set_kernel_limits(request["cpu_seconds"], request["memory_bytes"])
    print(json.dumps(_answer(request)))


if __name__ == "__main__":
    _main()
