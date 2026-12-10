"""IPTV 引擎主循环测试：验证 master 回退的自动恢复与会话重建逻辑。

用脚本化的假 downloader 驱动真实的 IptvTaskRunner._main_loop，
不依赖数据库与真实网络。"""
import asyncio
import logging

from app.services import iptv_engine as iptv_engine_mod
from app.services.hls_downloader import MasterPlaylistError
from app.services.iptv_engine import IptvTaskRunner

SEG_URL = "https://fake.example/live/seg1.ts"


class ScriptedDownloader:
    """按脚本依次响应 fetch_segment_list；脚本耗尽后恒返回分片列表。"""

    def __init__(self, script):
        self.script = list(script)
        self.resolve_calls = 0

    async def resolve_stream_url(self, session, url):
        self.resolve_calls += 1
        return url + "#variant"

    async def fetch_segment_list(self, session, variant_url):
        item = self.script.pop(0) if self.script else "ok"
        if item == "fallback":
            raise MasterPlaylistError("变体地址返回了 master playlist")
        return [(SEG_URL, 1.0)]

    async def download_segment(self, session, segment_url, flow_callback,
                               limiter=None, global_limiter=None, stop_event=None):
        flow_callback(1234)
        return 1234


async def fake_log_task(task_id, task_type, level, message):
    return None


async def run_scenario(monkeypatch, caplog, script, run_seconds):
    fake = ScriptedDownloader(script)
    monkeypatch.setattr(iptv_engine_mod, "hls_downloader", fake)
    monkeypatch.setattr(iptv_engine_mod, "log_task", fake_log_task)

    runner = IptvTaskRunner(task_id=901, hls_url="https://fake.example/live.m3u8")
    try:
        with caplog.at_level(logging.INFO, logger="app.services.iptv_engine"):
            await runner.start()
            await asyncio.sleep(run_seconds)
    finally:
        await runner.stop()
    return fake


def test_recovery_within_threshold_keeps_session(monkeypatch, caplog):
    """连续 2 次回退后恢复正常：循环内自行恢复，不触发会话重建。"""
    fake = asyncio.run(run_scenario(monkeypatch, caplog, ["fallback", "fallback"], 13.5))

    # 初始解析 + 2 次回退后的重新解析 = 3 次，未触发重建
    assert fake.resolve_calls == 3
    assert not any("重建下载会话" in r.message for r in caplog.records)
    assert any("回退" in r.message for r in caplog.records)


def test_consecutive_fallbacks_trigger_session_rebuild(monkeypatch, caplog):
    """连续 3 次回退：触发会话重建（新 Cookie），随后自动恢复拉流。"""
    fake = asyncio.run(run_scenario(monkeypatch, caplog, ["fallback", "fallback", "fallback"], 16.0))

    # 初始解析 + 3 次回退中的 2 次重解析 + 重建后的 1 次解析 = 4 次
    assert fake.resolve_calls == 4
    assert any("重建下载会话" in r.message for r in caplog.records)
