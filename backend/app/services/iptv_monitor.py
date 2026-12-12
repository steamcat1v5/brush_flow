"""IPTV 任务监控缓冲：截留任务自己下载的分片，供"任务监控"浮窗回放。

与频道预览（代理上游 m3u、另起一路连接重新拉流）不同，这里只保留任务
主循环已经下载到内存的分片字节，播放器读到的就是任务实际拉到的数据——
任务拿不到可播放数据时，浮窗同样放不出来。

只在有人查看监控时才截留（租约制），无人查看后停止截留并释放内存。
"""
import hashlib
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

TS_SYNC = 0x47  # MPEG-TS 包同步字节
TS_PACKET = 188  # MPEG-TS 包长度
MP4_BOX_TYPES = (b"ftyp", b"styp", b"moof", b"moov")


def detect_kind(data: bytes) -> str:
    """粗略识别分片内容：ts（MPEG-TS）、mp4（fMP4）、unknown（加密流、错误页等）。"""
    if (len(data) >= 3 * TS_PACKET
            and all(data[i] == TS_SYNC for i in (0, TS_PACKET, 2 * TS_PACKET))):
        return "ts"
    if data[4:8] in MP4_BOX_TYPES:
        return "mp4"
    return "unknown"


@dataclass
class MonitorSegment:
    seq: int          # 分片序号，任务生命周期内单调递增（换台/清空也不回退）
    generation: int   # 流代次：重新解析流地址或换台时递增
    duration: float
    data: bytes
    cc: int           # 该分片之前出现过的流代次变化次数（HLS 的跳变序号）
    kind: str         # detect_kind 的结果


class SegmentCapture:
    """一个分片下载期间的截留：边收边攒，下载完整后交给 add() 加入缓冲。

    作为下载器的 sink 回调使用；下载中途失败则整个对象被丢弃，
    不完整的分片不会进入缓冲。"""

    def __init__(self, monitor: "TaskMonitorBuffer"):
        self.chunks: list[bytes] = []
        self._monitor = monitor

    def __call__(self, chunk: bytes):
        self.chunks.append(chunk)
        self._monitor._mark_data()


class TaskMonitorBuffer:
    """单个 IPTV 任务的分片缓冲，并按需合成直播播放列表。"""

    MAX_SEGMENTS = 16  # 最多保留的分片数
    MAX_BYTES = 16 * 1024 * 1024  # 缓冲内存上限（单个分片超过上限时只保留它自己）
    LEASE_SECONDS = 90.0  # 最后一次查看后继续截留的时间
    STALL_SECONDS = 20.0  # 这么久没收到任何数据视为停滞
    DEDUPE_WINDOW = 64  # 按内容识别重复分片时回看的分片数
    CYCLE_SLACK = 4.0  # 任务相邻两批分片的间隔约为「分片时长 + 2~3 秒」
    PLAYLIST_TARGET_FLOOR = 3  # 播放列表里 TARGETDURATION 的下限（秒）

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._segments: dict[int, MonitorSegment] = {}  # 按插入顺序即序号顺序
        self._digests: deque[bytes] = deque(maxlen=self.DEDUPE_WINDOW)
        self._bytes = 0
        self._next_seq = 0
        self._generation = 0
        self._cc = 0
        self._watched_until = 0.0
        self._watched_since = 0.0
        self._last_data_at: float | None = None
        # 本次查看期间累计截留的分片数与字节数
        self.captured_segments = 0
        self.captured_bytes = 0

    def touch(self):
        """登记一次查看（续租）。"""
        if not self.is_watched():
            # 过了租约期的旧分片不能当直播数据放，丢弃并重新计时
            self._clear()
            self._watched_since = self._clock()
        self._watched_until = self._clock() + self.LEASE_SECONDS

    def is_watched(self) -> bool:
        """是否有人在看。引擎据此决定是否截留分片。"""
        return self._clock() < self._watched_until

    def release(self):
        """无人查看时释放缓冲（引擎每批分片下载完后调用）。"""
        if self._segments and not self.is_watched():
            self._clear()

    def capture(self) -> SegmentCapture:
        """开始下载一个分片：返回交给下载器 sink 的回调。"""
        return SegmentCapture(self)

    def mark_data(self):
        """任务成功下载了一个分片（无论是否有人在看），用于判断任务是否停滞。"""
        self._last_data_at = self._clock()

    def _mark_data(self):
        """分片下载过程中收到了一块数据。"""
        self._last_data_at = self._clock()

    def _clear(self):
        self._segments.clear()
        self._digests.clear()
        self._bytes = 0
        self.captured_segments = 0
        self.captured_bytes = 0

    def add(self, chunks: list[bytes], duration: float) -> bool:
        """把一个下载完整的分片加入缓冲。返回 False 表示是重复分片，未加入。"""
        if not chunks:
            return False
        data = b"".join(chunks)
        # 刷新 token 后，同一分片会换个地址被重下一遍：内容相同，按内容去重，
        # 否则播放器会把重叠的时间戳整体后移，等于重播一段
        digest = hashlib.sha1(data).digest()
        if digest in self._digests:
            return False
        self._digests.append(digest)

        seg = MonitorSegment(
            seq=self._next_seq, generation=self._generation,
            duration=duration, data=data, cc=self._cc, kind=detect_kind(data),
        )
        self._next_seq += 1
        self._segments[seg.seq] = seg
        self._bytes += len(data)
        self.captured_segments += 1
        self.captured_bytes += len(data)
        self._last_data_at = self._clock()

        # 内存上限是硬性的：再大的分片也只多留它自己一个
        while (len(self._segments) > self.MAX_SEGMENTS
               or (self._bytes > self.MAX_BYTES and len(self._segments) > 1)):
            self._bytes -= len(self._segments.pop(next(iter(self._segments))).data)
        return True

    def new_generation(self):
        """重新解析了流地址：后续分片可能来自新的上游会话。"""
        self._generation += 1
        self._cc += 1

    def reset(self):
        """换台：清空旧频道的分片，序号接着排。"""
        self._segments.clear()
        self._digests.clear()
        self._bytes = 0
        self.new_generation()

    def get(self, seq: int) -> MonitorSegment | None:
        return self._segments.get(seq)

    def snapshot(self) -> dict:
        """缓冲状态，供监控浮窗显示与判断能否播放。"""
        now = self._clock()
        segments = list(self._segments.values())
        buffered_seconds = sum(seg.duration for seg in segments)
        target = max((math.ceil(seg.duration) for seg in segments), default=0)
        # 任务每批分片下载完后要休眠约「分片时长 + 2 秒」才取下一批。
        # 起播后没有别的来源补充画面，所以缓冲不足以跨过一个取流周期就不能起播。
        # 不按分片个数要求：播放器只需 1 个分片就能起播，而按个数卡会让
        # 分片很大的流在内存上限内永远凑不够数
        playable = buffered_seconds >= target + self.CYCLE_SLACK
        stall_after = max(self.STALL_SECONDS, 3 * target)
        # 还没收到过数据时，从开始查看的时刻算起
        last_data = self._last_data_at if self._last_data_at is not None else self._watched_since
        return {
            "buffered_segments": len(segments),
            "buffered_bytes": self._bytes,
            "buffered_seconds": round(buffered_seconds, 1),
            "target_duration": target,
            "data_kind": segments[-1].kind if segments else "",
            "playable": playable,
            "last_data_age": (round(now - self._last_data_at, 1)
                              if self._last_data_at is not None else None),
            "stall_after": stall_after,
            "stalled": now - last_data > stall_after,
            "captured_segments": self.captured_segments,
            "captured_bytes": self.captured_bytes,
        }

    def playlist(self) -> str | None:
        """把缓冲中的分片合成直播媒体播放列表；没有分片时返回 None。"""
        segments = list(self._segments.values())
        if not segments:
            return None
        # 播放器按 TARGETDURATION 的 0.5~1 倍决定多久重新取一次播放列表。按真实时长报的话，
        # 1 秒一个分片的流每秒要取 1~2 次；规范里它是分片时长的上限，报大一点是允许的。
        # 画面因此晚两三秒，对监控无妨
        target = max(math.ceil(max(seg.duration for seg in segments)), self.PLAYLIST_TARGET_FLOOR)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:5",
            f"#EXT-X-TARGETDURATION:{target}",
            f"#EXT-X-MEDIA-SEQUENCE:{segments[0].seq}",
            f"#EXT-X-DISCONTINUITY-SEQUENCE:{segments[0].cc}",
        ]
        prev = None
        for seg in segments:
            # 上游会话可能变过，时间戳不保证衔接，标记跳变让播放器重新对齐
            if prev is not None and seg.generation != prev.generation:
                lines.append("#EXT-X-DISCONTINUITY")
            lines.append(f"#EXTINF:{seg.duration:.3f},")
            # 相对地址：相对本播放列表所在目录解析
            lines.append(f"segments/{seg.seq}.ts")
            prev = seg
        return "\n".join(lines) + "\n"
