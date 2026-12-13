"""MPEG-TS 去掉 MPEG-1/2 音频的测试。

带 MP2 音频的直播流 Chromium 系浏览器播不了，带着它画面会卡死；所以播不了的浏览器
回放前要把音频拿掉，播得了的（Safari）则保留声音。
重点是改写后的分片必须还是合法的 TS：PMT 的长度和 CRC 要对，其余的包一个字节
都不能变。"""
from app.services import mpegts
from app.services.mpegts import TS_PACKET, _crc32, strip_mpeg_audio
from app.services.iptv_monitor import TaskMonitorBuffer

PID_PMT, PID_VIDEO, PID_AUDIO = 0x1020, 0x1022, 0x1023


def _section(table_id: int, payload: bytes) -> bytes:
    """拼一个带 CRC 的 PSI 段：表 ID、段长度、正文、CRC。"""
    length = len(payload) + 4
    body = bytes((table_id, 0xB0 | (length >> 8), length & 0xFF)) + payload
    return body + _crc32(body)


def _pat(*pmt_pids: int) -> bytes:
    entries = b"".join(bytes((0, n, 0xE0 | pid >> 8, pid & 0xFF)) for n, pid in enumerate(pmt_pids, 1))
    return _section(0x00, b"\x00\x01\xc1\x00\x00" + entries)


def _pmt(streams: list[tuple[int, int]], info: bytes = b"", pcr: int = PID_VIDEO) -> bytes:
    entries = b"".join(bytes((kind, 0xE0 | pid >> 8, pid & 0xFF, 0xF0, 0)) for kind, pid in streams)
    return _section(0x02, b"\x00\x01\xc1\x00\x00" + bytes((0xE0 | pcr >> 8, pcr & 0xFF))
                    + bytes((0xF0 | len(info) >> 8, len(info) & 0xFF)) + info + entries)


def _packet(pid: int, payload: bytes = b"", pusi: bool = False, cc: int = 0) -> bytes:
    header = bytes((0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10 | cc))
    return header + payload.ljust(TS_PACKET - 4, b"\xff")


def _psi_packets(pid: int, section: bytes) -> list[bytes]:
    """一个段打成包：第一包带指针字段，装不下的部分接到后面的包里。"""
    payload = b"\x00" + section
    out = []
    while payload:
        out.append(_packet(pid, payload[:184], pusi=not out, cc=len(out)))
        payload = payload[184:]
    return out


def _pids(data: bytes) -> list[int]:
    return [((data[pos + 1] & 0x1F) << 8) | data[pos + 2] for pos in range(0, len(data) - TS_PACKET + 1, TS_PACKET)]


def _pmt_sections(data: bytes, pid: int = PID_PMT) -> list[bytes]:
    positions = mpegts._packets_by_pid(data).get(pid, [])
    return [section for section, _ in mpegts._sections(data, positions)]


def _media_packets(video: int = PID_VIDEO, audio: int = PID_AUDIO) -> list[bytes]:
    """视频包、音频包、视频包、音频包。"""
    return [
        _packet(video, b"\x00\x00\x01\xe0" + b"v" * 40, pusi=True),
        _packet(audio, b"\x00\x00\x01\xc0" + b"a" * 40, pusi=True),
        _packet(video, b"w" * 184, cc=1),
        _packet(audio, b"b" * 184, cc=1),
    ]


def _ts(pmt: bytes | None = None, info: bytes = b"", pat: bytes | None = None) -> bytes:
    """一段最小 TS：PAT、PMT，然后是视频包和音频包。"""
    return b"".join([
        *_psi_packets(0, pat if pat is not None else _pat(PID_PMT)),
        *_psi_packets(PID_PMT, pmt if pmt is not None else _pmt([(0x1B, PID_VIDEO), (0x03, PID_AUDIO)], info)),
        *_media_packets(),
    ])


def test_crc32_matches_real_cctv5hd_tables():
    """实测的 CCTV-5HD（61 机器）分片里的 PAT 和 PMT，CRC 原样抄自码流。"""
    assert _crc32(bytes.fromhex("00b00d0000c100000001f020")) == bytes.fromhex("e9336e98")
    assert _crc32(bytes.fromhex("02b0170001c10000f022f0001bf022f00003f023f000")) == bytes.fromhex("c8a26159")


def test_strip_removes_mpeg_audio_and_rewrites_pmt():
    data = _ts()
    out = strip_mpeg_audio(data)
    # 两个音频包没了，PAT 和视频包原样保留，PMT 等同于只声明了视频的 PMT
    assert len(out) == len(data) - 2 * TS_PACKET
    assert _pids(out) == [0, PID_PMT, PID_VIDEO, PID_VIDEO]
    assert out[:TS_PACKET] == data[:TS_PACKET]
    assert out[TS_PACKET:2 * TS_PACKET] == _psi_packets(PID_PMT, _pmt([(0x1B, PID_VIDEO)]))[0]
    assert out[2 * TS_PACKET:] == data[2 * TS_PACKET:3 * TS_PACKET] + data[4 * TS_PACKET:5 * TS_PACKET]
    # 再处理一次不再变化
    assert strip_mpeg_audio(out) is out


def test_keeps_other_audio_codecs_untouched():
    """AAC 等浏览器能解的音频不在去掉之列：原样返回。"""
    for kind in (0x0F, 0x11, 0x06):
        data = _ts(pmt=_pmt([(0x1B, PID_VIDEO), (kind, PID_AUDIO)]))
        assert strip_mpeg_audio(data) is data


def test_keeps_other_streams_and_program_descriptors():
    """PMT 里还有别的流时只删 MPEG 音频条目，其余条目和节目描述符原样保留。"""
    info = b"\x0a\x04z h "
    data = _ts(pmt=_pmt([(0x1B, PID_VIDEO), (0x03, PID_AUDIO), (0x0F, PID_AUDIO + 1)], info))
    out = strip_mpeg_audio(data)
    assert _pids(out) == [0, PID_PMT, PID_VIDEO, PID_VIDEO]
    assert _pmt_sections(out) == [_pmt([(0x1B, PID_VIDEO), (0x0F, PID_AUDIO + 1)], info)]


def test_only_touches_the_program_with_mpeg_audio():
    """多节目的 TS：只有带 MPEG 音频的那个节目去掉音频，另一个节目原封不动。"""
    other_pmt, other_video, other_audio = PID_PMT + 1, PID_VIDEO + 10, PID_AUDIO + 10
    other = [*_psi_packets(other_pmt, _pmt([(0x1B, other_video), (0x0F, other_audio)], pcr=other_video)),
             *_media_packets(other_video, other_audio)]
    data = _ts(pat=_pat(PID_PMT, other_pmt)) + b"".join(other)
    out = strip_mpeg_audio(data)
    assert out.endswith(b"".join(other))
    assert _pmt_sections(out, other_pmt) == [_pmt([(0x1B, other_video), (0x0F, other_audio)], pcr=other_video)]


def test_rewrites_pmt_spanning_several_packets():
    """节目描述符很长时 PMT 跨两个包：包数和连续计数都不变，段变短，空出来的位置填 0xFF。"""
    info = b"\x01" + b"p" * 164  # 段长 191 字节，连指针字段共 192 字节
    data = _ts(info=info)
    assert len(_psi_packets(PID_PMT, _pmt([(0x1B, PID_VIDEO), (0x03, PID_AUDIO)], info))) == 2
    out = strip_mpeg_audio(data)
    assert _pids(out) == [0, PID_PMT, PID_PMT, PID_VIDEO, PID_VIDEO]
    packets = [out[i:i + TS_PACKET] for i in range(0, len(out), TS_PACKET)]
    assert [p[3] & 0x0F for p in packets[:3]] == [0, 0, 1]
    payload = packets[1][5:] + packets[2][4:]
    expected = _pmt([(0x1B, PID_VIDEO)], info)
    assert payload == expected + b"\xff" * (len(payload) - len(expected))


def test_section_tail_after_pointer_field():
    """段在包边界处断开时，结尾落在下一个包里、排在指针字段之后：结尾和新段都要写回。"""
    info = b"\x01" + b"p" * 345  # 段长 372 = 183 + 184 + 5 字节
    long_pmt = _pmt([(0x1B, PID_VIDEO), (0x03, PID_AUDIO)], info)
    assert len(long_pmt) == 372
    next_pmt = _pmt([(0x03, PID_AUDIO), (0x1B, PID_VIDEO)])
    data = b"".join([
        *_psi_packets(0, _pat(PID_PMT)),
        _packet(PID_PMT, b"\x00" + long_pmt[:183], pusi=True, cc=0),
        _packet(PID_PMT, long_pmt[183:367], cc=1),
        # 指针字段 5：它后面 5 字节是上一个 PMT 的结尾，再后面是下一个 PMT
        _packet(PID_PMT, b"\x05" + long_pmt[367:] + next_pmt, pusi=True, cc=2),
        *_media_packets(),
    ])
    out = strip_mpeg_audio(data)
    assert _pmt_sections(out) == [_pmt([(0x1B, PID_VIDEO)], info), _pmt([(0x1B, PID_VIDEO)])]
    packets = [out[i:i + TS_PACKET] for i in range(0, len(out), TS_PACKET)]
    assert [p[3] & 0x0F for p in packets[1:4]] == [0, 1, 2]
    # 上一个段去掉音频后正好在第二个包结尾处结束，第三个包里原来的结尾位置成了填充
    assert packets[2][4:] == _pmt([(0x1B, PID_VIDEO)], info)[183:]
    assert packets[3][4:] == (b"\x05" + b"\xff" * 5 + _pmt([(0x1B, PID_VIDEO)])).ljust(184, b"\xff")


def test_keeps_bytes_after_shortened_section():
    """有的打包器在段和 0xFF 填充之间留一个多余字节：原样留着，只动段本身。"""
    pmt = _pmt([(0x1B, PID_VIDEO), (0x03, PID_AUDIO)])
    data = b"".join([*_psi_packets(0, _pat(PID_PMT)), _packet(PID_PMT, b"\x00" + pmt + pmt[-1:], pusi=True), *_media_packets()])
    out = strip_mpeg_audio(data)
    assert out[TS_PACKET:2 * TS_PACKET] == _packet(
        PID_PMT, b"\x00" + _pmt([(0x1B, PID_VIDEO)]) + b"\xff" * 5 + pmt[-1:], pusi=True)


def test_leaves_unrecognized_input_untouched():
    for data in (b"", b"<html>403</html>", b"\x00" * 564, _packet(PID_VIDEO, b"w" * 184, pusi=True)):
        assert strip_mpeg_audio(data) is data
    # 同步字节对不上（分片里有坏包）时不做改写，免得错位
    corrupt = _ts()[:3 * TS_PACKET] + b"\x00" * TS_PACKET + _ts()[4 * TS_PACKET:]
    assert strip_mpeg_audio(corrupt) is corrupt


def test_monitor_segment_loses_mpeg_audio_only_on_request():
    """监控分片默认原样回放；播放端要求去掉 MPEG 音频时才去掉，结果缓存在分片上。

    播得了 MP2 直播流的浏览器（Safari）要保留声音，所以不能由后端一刀切地去音频。"""
    ts = _ts()
    buf = TaskMonitorBuffer(clock=lambda: 0.0)
    buf.touch()
    buf.add([ts], 10.0)
    seg = buf.get(0)
    assert seg.for_playback() is ts  # 默认就是任务下载到的原始字节
    assert seg.for_playback(strip_mpeg=True) == strip_mpeg_audio(ts)
    assert seg.for_playback(strip_mpeg=True) is seg.stripped  # 只处理一次
    assert seg.data == ts  # 原始内容不动，换个能解的浏览器来看还有声音
    assert buf.snapshot()["buffered_bytes"] == len(ts)  # 内存上限仍按任务下载到的字节数计


def test_monitor_segment_without_mpeg_audio_keeps_one_copy():
    """流里没有 MPEG 音频（如 AAC）：要求去音频拿到的就是原内容，不多占一份内存。"""
    ts = _ts(_pmt([(0x1B, PID_VIDEO), (0x0F, PID_AUDIO)]))
    buf = TaskMonitorBuffer(clock=lambda: 0.0)
    buf.touch()
    buf.add([ts], 10.0)
    assert buf.get(0).for_playback(strip_mpeg=True) is ts
