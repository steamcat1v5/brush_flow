"""任务监控接口：分片默认原样回放，播放端实测自己播不了带 MPEG 音频的流时才去掉。

播得了的浏览器（Safari）要保留声音，所以去不去音频不能由后端一刀切，
由播放端用 strip_mpeg 参数指定。"""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import iptv as api
from app.services.iptv_monitor import TaskMonitorBuffer
from app.services.mpegts import strip_mpeg_audio
from tests.test_mpegts import _ts


@pytest.fixture
def monitored(monkeypatch):
    """一个正在运行的假任务：监控缓冲里有一个带 MP2 音频的分片。"""
    monitor = TaskMonitorBuffer(clock=lambda: 0.0)
    monitor.touch()
    monitor.add([_ts()], 1.0)
    runner = SimpleNamespace(monitor=monitor)
    monkeypatch.setattr(api.iptv_engine, "get_runner", lambda task_id: runner)
    return monitor


def test_segment_is_served_as_downloaded_by_default(monitored):
    content = asyncio.run(api.get_iptv_task_monitor_segment(7, 0))
    assert content.body == monitored.get(0).data


def test_segment_loses_mpeg_audio_only_on_request(monitored):
    original = asyncio.run(api.get_iptv_task_monitor_segment(7, 0)).body
    stripped = asyncio.run(api.get_iptv_task_monitor_segment(7, 0, strip_mpeg=True)).body
    assert stripped == strip_mpeg_audio(original) != original
    # 原始内容还在：换成播得了的浏览器来看，声音还在
    assert asyncio.run(api.get_iptv_task_monitor_segment(7, 0)).body == original


def test_segment_outside_buffer_is_404(monitored):
    with pytest.raises(HTTPException) as err:
        asyncio.run(api.get_iptv_task_monitor_segment(7, 5))
    assert err.value.status_code == 404


def test_playlist_carries_option_to_segment_urls(monitored):
    served = asyncio.run(api.get_iptv_task_monitor_playlist(7)).body
    assert b"\nsegments/0.ts\n" in served and b"strip_mpeg" not in served
    stripped = asyncio.run(api.get_iptv_task_monitor_playlist(7, strip_mpeg=True)).body
    assert b"\nsegments/0.ts?strip_mpeg=1\n" in stripped


def test_playlist_without_segments_is_404(monkeypatch):
    runner = SimpleNamespace(monitor=TaskMonitorBuffer(clock=lambda: 0.0))
    monkeypatch.setattr(api.iptv_engine, "get_runner", lambda task_id: runner)
    with pytest.raises(HTTPException) as err:
        asyncio.run(api.get_iptv_task_monitor_playlist(7))
    assert err.value.status_code == 404
