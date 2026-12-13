"""MPEG-TS 分片改写：去掉 MPEG-1/2 音频。

运营商组播转 HLS 的频道多带 MP2（MPEG-1 Layer II）音频。Chromium 系浏览器播不了带这种
音频的直播流：画面走零点几秒就卡死在 HAVE_METADATA，也不报错。解码器并非解不了 MP2
——同样的分片做成点播列表就能播，时间戳大小也无关；问题在于 MPEG 音频帧本身不带
时间戳，hls.js 在 Chromium 里靠分片起点给它们定位（见其 buffer-controller 对 audio/mpeg
的处理）。Safari 则播得了。所以监控分片默认原样回放，只在播放端实测确认自己播不了时
才去掉音频——音频 PID 的包直接丢弃，PMT 里对应的条目删掉，播放器就按纯视频流处理。
"""
from collections.abc import Iterator

TS_PACKET = 188  # MPEG-TS 包长度
TS_SYNC = 0x47   # 包同步字节

PID_PAT = 0x0000
TABLE_PAT = 0x00
TABLE_PMT = 0x02
MPEG_AUDIO = frozenset((0x03, 0x04))  # ISO/IEC 11172-3 / 13818-3 音频（MP1/MP2/MP3）

# 承载区间：(包位置, 包内负载起始, 段内起始, 长度)
Span = tuple[int, int, int, int]


def _payload_start(packet: bytes) -> int:
    """负载在包里的起始位置，0 表示这个包没有负载。"""
    control = packet[3] >> 4 & 3
    if not control & 1:
        return 0
    return 5 + packet[4] if control & 2 else 4


def _section_length(head: bytes) -> int:
    """含表头和 CRC 的整段长度。"""
    return 3 + (((head[1] & 0x0F) << 8) | head[2])


def _crc32(section: bytes) -> bytes:
    """MPEG-2 规定的 CRC-32/MPEG-2（ISO/IEC 13818-1 附录 B）。"""
    crc = 0xFFFFFFFF
    for byte in section:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc.to_bytes(4, "big")


def _packets_by_pid(data: bytes) -> dict[int, list[int]]:
    """按 PID 归档各包的位置；同步字节对不上（不是干净的 TS）时返回空。"""
    by_pid: dict[int, list[int]] = {}
    for pos in range(0, len(data) - TS_PACKET + 1, TS_PACKET):
        if data[pos] != TS_SYNC:
            return {}
        by_pid.setdefault(((data[pos + 1] & 0x1F) << 8) | data[pos + 2], []).append(pos)
    return by_pid


def _sections(data: bytes, positions: list[int]) -> Iterator[tuple[bytes, list[Span]]]:
    """按出现顺序产出一个 PID 上的 PSI 段（PAT、PMT 这类表）：(段内容, 承载区间)。

    一个段可能跨多个包，一个包里也可能接着好几段。承载区间标出段的内容分散在
    哪些包的哪些字节里，改写后的段按这些区间写回原处。
    在分片开始前就起了头、拼不完整的段不产出。"""
    buf = bytearray()
    spans: list[Span] = []
    need = 0  # 当前段的总长度，0 表示还没有开始拼

    def _begin() -> bool:
        """buf 里是一个段的开头：读出段长度。不是的话清空。"""
        nonlocal need, buf, spans
        need = 0
        if len(buf) >= 3 and buf[0] != 0xFF:  # 0xFF 起头是填充字节
            need = _section_length(buf)
        if need < 12:  # 表头都放不下，不是合法的段
            buf, spans = bytearray(), []
            return False
        return True

    for pos in positions:
        packet = data[pos:pos + TS_PACKET]
        start = _payload_start(packet)
        if not start:
            continue
        if packet[1] & 0x40:  # 负载起始：指针字段之前是上一个段的结尾
            pointer = packet[start]
            if need and pointer:
                count = min(pointer, need - len(buf))
                spans.append((pos, start + 1, len(buf), count))
                buf += packet[start + 1:start + 1 + count]
                if len(buf) >= need:
                    yield bytes(buf), spans
            buf, spans, need = bytearray(), [], 0
            start += 1 + pointer
        elif not need:
            continue
        if start >= TS_PACKET:
            continue

        spans.append((pos, start, len(buf), TS_PACKET - start))
        buf += packet[start:]
        if not need and not _begin():
            continue
        while need and len(buf) >= need:
            # 最后一个承载区间可能跨到下一段，截到这一段为止
            last = spans[-1]
            used = need - last[2]
            yield bytes(buf[:need]), spans[:-1] + [(last[0], last[1], last[2], used)]
            buf, spans = buf[need:], [(last[0], last[1] + used, 0, last[3] - used)]
            if not _begin():
                break


def _pmt_streams(section: bytes) -> tuple[list[int], list[bytes]]:
    """PMT 段里的流：(MPEG 音频的 PID, 其余流的条目)。"""
    length = _section_length(section)
    info_length = ((section[10] & 0x0F) << 8) | section[11]
    audio: list[int] = []
    kept: list[bytes] = []
    i = 12 + info_length
    while i + 5 <= length - 4:  # 段尾 4 字节是 CRC
        size = 5 + (((section[i + 3] & 0x0F) << 8) | section[i + 4])
        if i + size > length - 4:
            break
        if section[i] in MPEG_AUDIO:
            audio.append(((section[i + 1] & 0x1F) << 8) | section[i + 2])
        else:
            kept.append(section[i:i + size])
        i += size
    return audio, kept


def _pmt_without(section: bytes, kept: list[bytes]) -> bytes:
    """用剩下的流条目重拼 PMT 段：表头的节目信息原样保留，长度和 CRC 重算。"""
    info_length = ((section[10] & 0x0F) << 8) | section[11]
    body = bytearray(section[:12 + info_length] + b"".join(kept))
    # 段长度字段不含 3 字节表头；CRC 的 4 字节要算进去
    length = len(body) + 1
    body[1:3] = bytes(((body[1] & 0xF0) | (length >> 8), length & 0xFF))
    return bytes(body) + _crc32(body)


def strip_mpeg_audio(data: bytes) -> bytes:
    """去掉分片里的 MPEG-1/2 音频。没有这种音频（或认不出 PSI）时原样返回。"""
    by_pid = _packets_by_pid(data)
    pat = by_pid.get(PID_PAT)
    if not pat:
        return data
    pmt_pids: set[int] = set()
    for section, _ in _sections(data, pat):
        if section[0] != TABLE_PAT:
            continue
        for i in range(8, _section_length(section) - 4, 4):
            if section[i] or section[i + 1]:  # 节目号 0 指向 NIT，不是 PMT
                pmt_pids.add(((section[i + 2] & 0x1F) << 8) | section[i + 3])

    drop: set[int] = set()  # 音频包的位置
    patches: dict[int, bytearray] = {}  # 改写后的 PMT 包
    for pid in pmt_pids:
        for section, spans in _sections(data, by_pid.get(pid, [])):
            if section[0] != TABLE_PMT:
                continue
            audio, kept = _pmt_streams(section)
            if len(audio) == 0:
                continue
            new = _pmt_without(section, kept)
            for audio_pid in audio:
                drop.update(by_pid.get(audio_pid, ()))
            for pos, begin, offset, count in spans:
                packet = patches.get(pos)
                if packet is None:
                    packet = patches[pos] = bytearray(data[pos:pos + TS_PACKET])
                # 新段比原来的短，空出来的位置填 0xFF（PSI 的填充字节）
                packet[begin:begin + count] = new[offset:offset + count].ljust(count, b"\xff")
    if not drop:
        return data

    pieces: list[bytes] = []
    prev = 0
    for pos in sorted(drop | patches.keys()):
        pieces.append(data[prev:pos])
        if pos in patches:
            pieces.append(patches[pos])
        prev = pos + TS_PACKET
    pieces.append(data[prev:])
    return b"".join(pieces)
