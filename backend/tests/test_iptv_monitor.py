"""任务监控缓冲测试：截留任务下载的分片并合成播放列表。

重点是几条会直接误导使用者的行为：重复分片不能重播、租约过后旧分片不能
当直播放、停滞与可播放状态要如实反映任务是否真的在拿到数据。"""
import asyncio

from app.services.iptv_monitor import TaskMonitorBuffer, SegmentCapture, detect_kind
from app.services import hls_downloader as hls_mod


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def ts_segment(n: int, size=564) -> bytes:
    """构造同步字节位置正确的 MPEG-TS 分片，内容随 n 变化。"""
    return b"".join(bytes([0x47]) + bytes([n]) * 187 for _ in range(size // 188))


def watched_buffer(clock, segments):
    """被查看中的缓冲，并加入若干 (时长, 数据) 分片。"""
    buf = TaskMonitorBuffer(clock=clock)
    buf.touch()
    for duration, data in segments:
        buf.add([data], duration)
    return buf


def test_capture_only_while_watched():
    clock = FakeClock()
    buf = TaskMonitorBuffer(clock=clock)
    assert not buf.is_watched()

    buf.touch()
    assert buf.is_watched()
    clock.advance(TaskMonitorBuffer.LEASE_SECONDS + 1)
    assert not buf.is_watched()


def test_segments_kept_until_lease_expires_then_released():
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(1))])
    buf.release()
    assert buf.get(0) is not None  # 还有人在看，不能释放

    clock.advance(TaskMonitorBuffer.LEASE_SECONDS + 1)
    buf.release()
    assert buf.get(0) is None
    assert buf.playlist() is None


def test_stale_segments_dropped_when_watched_again_after_lease():
    """租约过期后再次打开监控：旧分片是过时的，不能当直播画面放出来。"""
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(1))])
    clock.advance(600)
    buf.touch()
    assert buf.snapshot()["buffered_segments"] == 0
    # 序号不回退，播放器才不会把新分片当成列表回卷
    buf.add([ts_segment(2)], 1.0)
    assert buf.get(1) is not None and buf.get(0) is None


def test_duplicate_segment_not_replayed():
    """刷新 token 后同一分片换个地址重下，内容相同：只保留一份。"""
    clock = FakeClock()
    data = ts_segment(1)
    buf = watched_buffer(clock, [(1.0, data)])
    assert buf.add([data], 1.0) is False
    assert buf.snapshot()["buffered_segments"] == 1


def test_evicts_oldest_beyond_limit():
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(i)) for i in range(TaskMonitorBuffer.MAX_SEGMENTS + 2)])
    segments = list(range(TaskMonitorBuffer.MAX_SEGMENTS + 2))
    kept = [seq for seq in segments if buf.get(seq) is not None]
    assert kept == segments[2:]
    # 播放列表的序号与保留的分片一致
    assert "segments/0.ts" not in buf.playlist() and "segments/1.ts" not in buf.playlist()
    assert "#EXT-X-MEDIA-SEQUENCE:2" in buf.playlist()


def test_byte_limit_yields_to_playable():
    """内存上限不能把缓冲压到起播线以下：超出就淘汰最老的，但淘汰后不够起播就停手。"""
    clock = FakeClock()
    big = b"\x00" * (6 * 1024 * 1024)
    buf = watched_buffer(clock, [(10.0, big + bytes([i])) for i in range(4)])
    # 10 秒的分片要攒够三个（30 秒）才够起播：三个 6MB 分片超出上限也留着，
    # 第四个来了才淘汰最老的，淘汰到起播线为止
    assert [seq for seq in range(4) if buf.get(seq) is not None] == [1, 2, 3]
    assert buf.snapshot()["buffered_bytes"] > TaskMonitorBuffer.MAX_BYTES
    assert buf.snapshot()["playable"] is True

    # 单个分片就超过上限：留着它自己，不会一个都不剩
    huge = b"\x00" * (TaskMonitorBuffer.MAX_BYTES + 1024)
    buf = watched_buffer(clock, [(20.0, huge)])
    assert buf.snapshot()["buffered_segments"] == 1
    assert buf.snapshot()["buffered_bytes"] == TaskMonitorBuffer.MAX_BYTES + 1024

    # 20 秒的分片起播线是 44 秒：一个、两个都不够，超限也不淘汰；
    # 够起播之后才照常淘汰到起播线为止
    buf.add([b"\x11" * len(huge)], 20.0)
    assert buf.snapshot()["buffered_segments"] == 2
    assert buf.snapshot()["playable"] is False
    buf.add([b"\x22" * len(huge)], 20.0)
    assert buf.snapshot()["playable"] is True
    buf.add([b"\x33" * len(huge)], 20.0)
    assert [seq for seq in range(4) if buf.get(seq) is not None] == [1, 2, 3]


def test_high_bitrate_channel_is_not_squeezed_below_playable():
    """两个分片就超过内存上限的高码率频道（实测 CCTV-5HD：10.2 秒一个分片，
    每个约 11.5MB）：上限若把缓冲压到只剩最新一个，缓存时长永远停在
    "一个分片"，浮窗会一直缓冲、永远不出画面。"""
    clock = FakeClock()
    size = 11_500_000
    buf = watched_buffer(clock, [])
    buf.add([ts_segment(1, size)], 10.224)
    buf.add([ts_segment(2, size)], 10.224)
    status = buf.snapshot()
    # 合计 23MB 已超出上限：再淘汰一个就离起播线（26 秒）更远
    assert status["buffered_segments"] == 2
    assert status["buffered_bytes"] > TaskMonitorBuffer.MAX_BYTES
    assert status["playable"] is False

    buf.add([ts_segment(3, size)], 10.224)
    status = buf.snapshot()
    assert status["buffered_segments"] == 3
    assert status["playable"] is True

    # 够起播之后，超出上限的部分照常淘汰，不会越攒越多
    for n in (4, 5, 6):
        buf.add([ts_segment(n, size)], 10.224)
        status = buf.snapshot()
        assert status["buffered_segments"] == 3
        assert status["playable"] is True
    assert [seq for seq in range(6) if buf.get(seq) is not None] == [3, 4, 5]
    assert "#EXT-X-MEDIA-SEQUENCE:3" in buf.playlist()


def test_playlist_marks_discontinuity_between_generations():
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(1)), (1.0, ts_segment(2))])
    buf.new_generation()
    buf.add([ts_segment(3)], 1.0)
    lines = buf.playlist().splitlines()
    assert lines[lines.index("#EXT-X-DISCONTINUITY") + 2] == "segments/2.ts"
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:0" in lines
    # 列表滑动、跳变标记移出窗口后，跳变序号随之推进
    buf.reset()
    buf.add([ts_segment(4)], 2.0)
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:2" in buf.playlist()
    assert "#EXT-X-TARGETDURATION:3" in buf.playlist()


def test_playlist_target_duration_has_floor():
    """播放列表报的 TARGETDURATION 不低于 3 秒：播放器据此每 1.5~3 秒取一次列表，
    而不是 1 秒一个分片的流每秒取一到两次。分片更长时如实报。"""
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(i)) for i in range(3)])
    assert "#EXT-X-TARGETDURATION:3" in buf.playlist()
    buf.add([ts_segment(9)], 12.0)
    assert "#EXT-X-TARGETDURATION:12" in buf.playlist()
    # 起播与停滞判定仍按真实分片时长算，不受这个下限影响
    assert buf.snapshot()["target_duration"] == 12


def test_playlist_passes_options_to_segment_urls():
    """播放端取列表时带的参数原样接到每个分片地址后面，分片接口据此决定怎么回放。"""
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(1)), (1.0, ts_segment(2))])
    assert buf.playlist().splitlines()[-2:] == ["#EXTINF:1.000,", "segments/1.ts"]
    stripped = buf.playlist(segment_query="?strip_mpeg=1").splitlines()
    assert stripped[-4:] == ["#EXTINF:1.000,", "segments/0.ts?strip_mpeg=1",
                             "#EXTINF:1.000,", "segments/1.ts?strip_mpeg=1"]


def test_reset_clears_old_channel_but_sequence_continues():
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(1)), (1.0, ts_segment(2))])
    buf.reset()
    assert buf.playlist() is None
    buf.add([ts_segment(3)], 1.0)
    assert "segments/2.ts" in buf.playlist()


def test_playable_needs_one_cycle_of_headroom():
    """播放器起播后约两个分片时长才重取播放列表，期间只能靠手里已有的分片：
    缓冲不够跨过这段时间时不能起播。"""
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, ts_segment(i)) for i in range(3)])
    assert buf.snapshot()["playable"] is False
    clock.advance(5)
    buf.add([ts_segment(3)], 1.0)
    buf.add([ts_segment(4)], 1.0)
    buf.add([ts_segment(5)], 1.0)
    assert buf.snapshot()["playable"] is True


def test_playable_needs_three_ten_second_segments():
    """10 秒一个分片的流要攒够三个才起播（两个共 20 秒，够不到起播线 26 秒）：
    播放器起播后约 20 秒才第一次重取播放列表（hls.js 实测），两个分片刚够碰到边。"""
    clock = FakeClock()
    buf = watched_buffer(clock, [(10.0, ts_segment(1)), (10.0, ts_segment(2))])
    assert buf.snapshot()["playable"] is False
    buf.add([ts_segment(3)], 10.0)
    assert buf.snapshot()["playable"] is True


def test_snapshot_reports_stall_from_last_received_data():
    clock = FakeClock()
    buf = TaskMonitorBuffer(clock=clock)
    buf.touch()
    status = buf.snapshot()
    assert status["last_data_age"] is None and status["stalled"] is False

    clock.advance(TaskMonitorBuffer.STALL_SECONDS + 1)
    assert buf.snapshot()["stalled"] is True  # 打开监控后一直没收到数据

    buf.mark_data()
    clock.advance(TaskMonitorBuffer.STALL_SECONDS - 1)
    status = buf.snapshot()
    assert status["stalled"] is False and status["last_data_age"] == 19.0

    clock.advance(2)
    assert buf.snapshot()["stalled"] is True


def test_stall_threshold_scales_with_segment_duration():
    clock = FakeClock()
    buf = watched_buffer(clock, [(10.0, ts_segment(1))])
    clock.advance(25)
    assert buf.snapshot()["stalled"] is False  # 大分片流 30 秒才算停滞
    clock.advance(6)
    assert buf.snapshot()["stalled"] is True


def test_capture_marks_data_on_every_chunk():
    """分片下载途中就要算"在收到数据"，否则大分片会被误判为停滞。"""
    clock = FakeClock()
    buf = TaskMonitorBuffer(clock=clock)
    buf.touch()
    clock.advance(TaskMonitorBuffer.STALL_SECONDS + 1)
    assert buf.snapshot()["stalled"] is True

    sink = buf.capture()
    sink(b"abc")
    assert buf.snapshot()["stalled"] is False
    assert sink.chunks == [b"abc"]
    assert buf.snapshot()["buffered_segments"] == 0  # 没下载完整，不入缓冲


def test_detect_kind():
    assert detect_kind(ts_segment(1)) == "ts"
    assert detect_kind(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 600) == "mp4"
    assert detect_kind(b"\x00\x00\x00\x10moof" + b"\x00" * 600) == "mp4"
    # 加密分片 / HTTP 200 的错误页：字节数照常计入任务流量，但不是视频数据
    assert detect_kind(b"\x9c\x1f<\xa0" + bytes(range(256)) * 4) == "unknown"
    assert detect_kind(b"<html><body>403 Forbidden</body></html>") == "unknown"
    assert detect_kind(b"") == "unknown"


def test_snapshot_exposes_data_kind():
    clock = FakeClock()
    buf = watched_buffer(clock, [(1.0, b"<html>token expired</html>")])
    assert buf.snapshot()["data_kind"] == "unknown"
    buf.add([ts_segment(1)], 1.0)
    assert buf.snapshot()["data_kind"] == "ts"


# ---- 下载器 sink 回调 ----

class FakeContent:
    def __init__(self, chunks):
        self._chunks = chunks

    def iter_chunked(self, size):
        async def gen():
            for chunk in self._chunks:
                yield chunk
        return gen()


class FakeResponse:
    def __init__(self, chunks):
        self.status = 200
        self.content = FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def get(self, url):
        return FakeResponse([b"ab", b"cd", b"ef"])


def test_download_segment_forwards_chunks_to_sink():
    async def run():
        chunks = []
        total = await hls_mod.HlsDownloader().download_segment(
            FakeSession(), "https://cdn.example/1.ts", flow_callback=lambda n: None, sink=chunks.append)
        return total, chunks

    total, chunks = asyncio.run(run())
    assert total == 6
    assert chunks == [b"ab", b"cd", b"ef"]
