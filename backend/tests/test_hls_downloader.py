"""HLS 下载器测试：重点覆盖 CDN 把 master playlist 回退当变体返回的场景。"""
import asyncio

import pytest

from app.services.hls_downloader import HlsDownloader, MasterPlaylistError


class FakeResponse:
    def __init__(self, status: int, text: str):
        self.status = status
        self._text = text

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    """只实现 fetch_segment_list 用到的最小接口。"""

    def __init__(self, text: str, status: int = 200):
        self._text = text
        self._status = status

    def get(self, url):
        return FakeResponse(self._status, self._text)


MASTER_PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=1,AVERAGE-BANDWIDTH=1\n"
    "/live/LYTV1.m3u8?hls_ctx=1h94gm84\n"
)

MEDIA_PLAYLIST = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-MEDIA-SEQUENCE:2914064\n"
    "#EXT-X-TARGETDURATION:1\n"
    "#EXTINF:1.000, no desc\n"
    "LYTV1-2914064.ts?hls_ctx=1h94gm84\n"
    "#EXTINF:1.000, no desc\n"
    "LYTV1-2914065.ts?hls_ctx=1h94gm84\n"
)


def test_resolve_stream_url_preserves_hls_ctx_when_bandwidth_is_first():
    url = "https://cdn.example.com/live/LYTV1.m3u8"
    variant = asyncio.run(HlsDownloader().resolve_stream_url(FakeSession(MASTER_PLAYLIST), url))
    assert variant == url + "?hls_ctx=1h94gm84"


def test_fetch_segment_list_raises_on_master_fallback():
    """变体地址返回 master playlist 时必须抛 MasterPlaylistError，而不是把
    变体 URL 行解析成"分片"（该 bug 曾导致任务以 ~100B/s 空转）。"""
    downloader = HlsDownloader()
    session = FakeSession(MASTER_PLAYLIST)
    with pytest.raises(MasterPlaylistError):
        asyncio.run(downloader.fetch_segment_list(session, "https://cdn.example.com/live/LYTV1.m3u8?hls_ctx=x"))


def test_fetch_segment_list_parses_media_playlist():
    downloader = HlsDownloader()
    session = FakeSession(MEDIA_PLAYLIST)
    segments = asyncio.run(downloader.fetch_segment_list(session, "https://cdn.example.com/live/LYTV1.m3u8?hls_ctx=x"))
    assert len(segments) == 2
    urls, durations = zip(*segments)
    assert "LYTV1-2914064.ts?hls_ctx=1h94gm84" in urls[0]
    assert all(d == 1.0 for d in durations)


def test_fetch_segment_list_returns_empty_on_http_error():
    downloader = HlsDownloader()
    session = FakeSession("ignored", status=404)
    segments = asyncio.run(downloader.fetch_segment_list(session, "https://cdn.example.com/live/LYTV1.m3u8"))
    assert segments == []
