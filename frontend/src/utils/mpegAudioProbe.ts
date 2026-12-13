import Hls from 'hls.js';

/**
 * 监控浮窗用的 hls.js 配置。探测和正式播放必须共用这一份：探测要回答的正是
 * "这条播放路径在这个浏览器里播不播得动带 MPEG 音频的直播流"。
 */
export const MONITOR_HLS_CONFIG = {
  enableWorker: false,
  lowLatencyMode: false,
  liveDurationInfinity: true,
  // 起播点离直播沿的秒数。远大于缓冲时长，播放器会钳到缓冲里最老的片段：
  // 任务是分批下载分片的，从最老的片段起播才能攒下足够余量，不必每批都等
  liveSyncDuration: 1e6,
  maxBufferLength: 30,
  maxMaxBufferLength: 60,
  backBufferLength: 15,
} as const;

/**
 * 探测用的迷你 HLS 流：H.264 画面 + MP2 音频，三个 1 秒的分片，ffmpeg 合成的测试图案和单音。
 * 播放列表做成直播式的（没有 ENDLIST）：播不动只在直播列表下出现，同样的内容做成
 * 点播列表就能播。分片扩展名用 .mpegts 而不是惯例的 .ts：后者是 TypeScript 的扩展名，
 * 会被 ESLint 当源码解析。
 */
const PROBE_PLAYLIST = '/media/mpeg-audio-probe/index.m3u8';
const PROBE_SEGMENTS = 3;
/** 判为"播得了"要看到的播放进度。播不动时播放器会先走上零点几秒再停住，不能只看是否起了播 */
const PROGRESS_SECONDS = 2.0;
/** 分片都交给播放器之后，等这么久看进度 */
const PROGRESS_WAIT_MS = 4000;
/** 整个探测的兜底时限 */
const PROBE_TIMEOUT_MS = 15000;
const TICK_MS = 100;

/** unknown：这次没测出结论（多半是标签页在后台），不代表播不了 */
export type MpegAudioSupport = 'playable' | 'unplayable' | 'unknown';

/**
 * 用一段带 MP2 音频的迷你直播流，按监控的同一条播放路径实际播一次，看播不播得动。
 *
 * 不能问 MediaSource.isTypeSupported('audio/mpeg')：Chromium 系浏览器回答"支持"，
 * 但直播列表下复用的 MPEG 音频会让画面走零点几秒就卡死在 HAVE_METADATA，也不报错
 * （原始音频帧不带时间戳，hls.js 在 Chromium 里靠分片起点给它们定位）；Safari 则
 * 播得了。所以只能真播一次，并且只认实际播放进度：走够了才算播得了。readyState
 * 也不能当判据——数据刚缓冲齐、还没真正走起来时它照样往上走。
 */
function probeMpegAudio(playlist: string): Promise<MpegAudioSupport> {
  return new Promise((resolve) => {
    const video = document.createElement('video');
    video.muted = true;
    video.preload = 'auto';
    video.playsInline = true;
    // 放进文档，但不占位、看不见：不在文档里的视频，有的浏览器不急着解码
    video.style.cssText = 'position:fixed;left:0;top:0;width:2px;height:2px;opacity:0;pointer-events:none;';
    document.body.appendChild(video);

    let settled = false;
    let wait: ReturnType<typeof setTimeout> | undefined;
    let buffered = 0;
    let playedFrom: number | null = null; // 起播时的播放位置
    const hls = new Hls(MONITOR_HLS_CONFIG);
    const progress = () => (playedFrom === null ? 0 : video.currentTime - playedFrom);
    // 页面在后台时浏览器会暂停静音的视频，看不到进度不说明播不了，留待页面可见时再测
    const verdict = (): MpegAudioSupport => {
      if (progress() >= PROGRESS_SECONDS) return 'playable';
      return document.hidden || video.paused ? 'unknown' : 'unplayable';
    };
    const finish = (result: MpegAudioSupport) => {
      if (settled) return;
      settled = true;
      clearTimeout(deadline);
      clearTimeout(wait);
      clearInterval(tick);
      hls.destroy();
      video.remove();
      resolve(result);
    };
    const tick = setInterval(() => {
      if (video.paused) return;
      if (playedFrom === null) playedFrom = video.currentTime;
      if (progress() >= PROGRESS_SECONDS) finish('playable');
    }, TICK_MS);
    const deadline = setTimeout(() => finish(verdict()), PROBE_TIMEOUT_MS);

    video.addEventListener('error', () => finish('unknown'));
    hls.on(Hls.Events.MANIFEST_PARSED, () => {
      // 和正式播放器一样尝试起播；被自动播放策略拦下算没测出结论
      video.play().catch(() => {});
    });
    hls.on(Hls.Events.FRAG_BUFFERED, () => {
      buffered += 1;
      // 只认分片刚好交齐的那一次：之后播放器还会重复缓冲，不能让它把等待重新计时
      if (buffered !== PROBE_SEGMENTS) return;
      // 分片都交出去了：再给一段固定的时间，进度不够就下结论
      wait = setTimeout(() => finish(verdict()), PROGRESS_WAIT_MS);
    });
    hls.on(Hls.Events.ERROR, (_event, data) => {
      if (data.fatal) finish('unknown');
    });

    hls.loadSource(playlist);
    hls.attachMedia(video);
  });
}

let probing: Promise<MpegAudioSupport> | null = null;

/**
 * 这个浏览器用监控的播放路径播不播得了带 MPEG 音频的直播流。
 * 有结论的结果整个页面只测一次；没测出结论不缓存，下次调用再测。
 */
export function canPlayMpegAudio(): Promise<MpegAudioSupport> {
  probing ??= probeMpegAudio(PROBE_PLAYLIST).then((result) => {
    if (result === 'unknown') probing = null;
    return result;
  });
  return probing;
}
