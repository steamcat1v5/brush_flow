"""IPTV 引擎主循环测试：验证 master 回退的自动恢复与会话重建逻辑。

用脚本化的假 downloader 驱动真实的 IptvTaskRunner._main_loop，
不依赖数据库与真实网络。"""
import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from app.services import iptv_engine as iptv_engine_mod
from app.services.hls_downloader import MasterPlaylistError
from app.services.iptv_engine import IptvTaskRunner

SEG_URL = "https://fake.example/live/seg1.ts"


class ScriptedDownloader:
    """按脚本依次响应 fetch_segment_list；脚本耗尽后恒返回分片列表。"""

    # 每个分片的"下载内容"：同步字节位置正确的假 MPEG-TS 分片
    PAYLOAD = b"".join(b"\x47" + b"\x01" * 187 for _ in range(3))

    def __init__(self, script):
        self.script = list(script)
        self.resolve_calls = 0
        self.sinks = []  # 每次下载时引擎传入的 sink（None 表示未截留）

    async def resolve_stream_url(self, session, url):
        self.resolve_calls += 1
        return url + "#variant"

    async def fetch_segment_list(self, session, variant_url):
        item = self.script.pop(0) if self.script else "ok"
        if item == "fallback":
            raise MasterPlaylistError("变体地址返回了 master playlist")
        return [(SEG_URL, 1.0)]

    async def download_segment(self, session, segment_url, flow_callback,
                               limiter=None, global_limiter=None, stop_event=None, sink=None):
        self.sinks.append(sink)
        if sink:
            sink(self.PAYLOAD)
        flow_callback(1234)
        return 1234


async def fake_log_task(task_id, task_type, level, message):
    return None


async def run_scenario(monkeypatch, caplog, script, run_seconds, before_start=None):
    fake = ScriptedDownloader(script)
    monkeypatch.setattr(iptv_engine_mod, "hls_downloader", fake)
    monkeypatch.setattr(iptv_engine_mod, "log_task", fake_log_task)

    runner = IptvTaskRunner(task_id=901, hls_url="https://fake.example/live.m3u8")
    if before_start:
        before_start(runner)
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


# ---- 任务监控：截留任务自己下载的分片 ----

def test_monitor_receives_segments_only_while_watched(monkeypatch, caplog):
    """有人在看监控：分片字节进入监控缓冲；没人看：读完即丢，不多占内存。"""
    runners = []

    def keep_and_watch(runner):
        runners.append(runner)
        runner.monitor.touch()

    def keep(runner):
        runners.append(runner)

    watched = asyncio.run(run_scenario(monkeypatch, caplog, [], 0.5, before_start=keep_and_watch))
    unwatched = asyncio.run(run_scenario(monkeypatch, caplog, [], 0.5, before_start=keep))

    # 有人看：下载器收到截留回调，缓冲里就是任务下载到的字节
    assert watched.sinks and all(callable(s) for s in watched.sinks)
    monitor = runners[0].monitor
    seg = monitor.get(0)
    assert seg is not None and seg.data == ScriptedDownloader.PAYLOAD
    assert monitor.snapshot()["data_kind"] == "ts"
    assert "segments/0.ts" in monitor.playlist()

    # 没人看：不传截留回调，缓冲为空
    assert unwatched.sinks and all(s is None for s in unwatched.sinks)
    assert runners[1].monitor.snapshot()["buffered_segments"] == 0


def test_monitor_opened_mid_batch_captures_rest_of_batch(monkeypatch, caplog):
    """一批分片下到一半时有人打开监控：这一批里还没开始下载的分片就被截到，
    不用等下一批才开始攒。已经在下载的那个截不全，不截。"""

    class BatchDownloader(ScriptedDownloader):
        async def fetch_segment_list(self, session, variant_url):
            return [(SEG_URL, 1.0)] * 3

        async def download_segment(self, session, segment_url, flow_callback,
                                   limiter=None, global_limiter=None, stop_event=None, sink=None):
            self.sinks.append(sink)
            if len(self.sinks) == 1:
                runner.monitor.touch()  # 第一个分片下载途中才打开监控
            if sink:
                n = len(self.sinks)
                sink(b"".join(b"\x47" + bytes([n]) * 187 for _ in range(3)))
            flow_callback(1234)
            return 1234

    def open_midway(r):
        nonlocal runner, batch
        runner = r
        batch = BatchDownloader([])
        monkeypatch.setattr(iptv_engine_mod, "hls_downloader", batch)

    runner = batch = None
    asyncio.run(run_scenario(monkeypatch, caplog, [], 0.5, before_start=open_midway))
    assert len(batch.sinks) == 3
    assert batch.sinks[0] is None  # 打开监控时它已经在下载
    assert all(callable(s) for s in batch.sinks[1:])
    assert runner.monitor.snapshot()["buffered_segments"] == 2


class LiveDownloader(ScriptedDownloader):
    """模拟持续有新内容的直播流：每次取列表都给出一个没见过的分片。"""

    def __init__(self):
        super().__init__([])
        self.count = 0

    async def fetch_segment_list(self, session, variant_url):
        self.count += 1
        return [(f"{SEG_URL}?n={self.count}", 0.2)]

    async def download_segment(self, session, segment_url, flow_callback,
                               limiter=None, global_limiter=None, stop_event=None, sink=None):
        self.sinks.append(sink)
        if sink:
            sink(b"G" + segment_url.encode())  # 内容随地址变化，不会被当成重复分片
        flow_callback(1)
        return 1


def run_loop(monkeypatch, downloader, runner, body):
    """用给定的 downloader 驱动真实的主循环，body(runner) 是测试步骤。"""
    async def go():
        monkeypatch.setattr(iptv_engine_mod, "hls_downloader", downloader)
        monkeypatch.setattr(iptv_engine_mod, "log_task", fake_log_task)
        try:
            await runner.start()
            return await body(runner)
        finally:
            await runner.stop()

    return asyncio.run(go())


def test_monitor_buffer_survives_pause_and_resume(monkeypatch):
    """任务暂停只是暂不拉流：缓冲原样保留；恢复后新分片接着排，不算流代次变化。"""
    fake = LiveDownloader()

    async def steps(runner):
        runner.monitor.touch()
        await asyncio.sleep(0.5)
        before = runner.monitor.snapshot()["captured_segments"]
        await runner.pause()
        await asyncio.sleep(1.0)
        paused = runner.monitor.snapshot()["captured_segments"]
        await runner.resume()
        await asyncio.sleep(3.5)
        return before, paused, runner.monitor.snapshot()["captured_segments"], runner.monitor.playlist()

    runner = IptvTaskRunner(task_id=901, hls_url="https://fake.example/live.m3u8")
    before, paused, resumed, playlist = run_loop(monkeypatch, fake, runner, steps)

    assert before >= 1, "暂停前应已截留到分片"
    assert paused == before, "暂停期间不应有新分片进入缓冲"
    assert resumed > paused, "恢复后应继续截留新分片"
    assert "#EXT-X-DISCONTINUITY" not in playlist.splitlines(), "暂停/恢复不是流地址变化，不应标记跳变"
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:0" in playlist


def test_switching_channel_resets_monitor(monkeypatch):
    """换台：旧频道的分片清空；新频道的分片接着排，并算作一次流代次变化。"""
    fake = LiveDownloader()
    runner = IptvTaskRunner(task_id=901, hls_url="https://fake.example/a.m3u8",
                            source_id=1, current_channel_id=11)
    current = SimpleNamespace(id=11, name="当前频道", group_title="",
                              hls_url="https://fake.example/a.m3u8")
    other = SimpleNamespace(id=12, name="另一个频道", group_title="",
                            hls_url="https://fake.example/b.m3u8")

    @asynccontextmanager
    async def fake_session():
        # 换台只查一次"同一源下有哪些频道"，不连真实数据库
        rows = [current, other]

        async def execute(stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(iptv_engine_mod, "async_session", fake_session)

    async def steps(runner):
        runner.monitor.touch()
        await asyncio.sleep(0.5)
        old = [seq for seq in range(10) if runner.monitor.get(seq) is not None]
        await runner._switch_channel(None)
        emptied = runner.monitor.playlist()
        # 引擎每批分片之间要休眠 2 秒多，等它取到下一批
        await asyncio.sleep(3.0)
        return old, emptied, runner.monitor.playlist()

    old, emptied, playlist = run_loop(monkeypatch, fake, runner, steps)
    assert runner.hls_url == "https://fake.example/b.m3u8"
    assert old, "换台前应有旧频道的分片"
    assert emptied is None, "换台后旧频道的分片应被清空"
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:1" in playlist
    assert "#EXT-X-MEDIA-SEQUENCE:%d" % len(old) in playlist, "序号接着旧频道往下排"
