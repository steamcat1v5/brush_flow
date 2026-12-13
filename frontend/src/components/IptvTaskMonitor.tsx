import { useCallback, useEffect, useRef, useState } from 'react';
import type { CSSProperties, PointerEvent as ReactPointerEvent } from 'react';
import { createPortal } from 'react-dom';
import { Button, Spin, Tag, Tooltip } from 'antd';
import {
  CloseOutlined, DisconnectOutlined, HolderOutlined, PauseCircleOutlined, StopOutlined,
  WarningOutlined,
} from '@ant-design/icons';
import Hls from 'hls.js';
import { getIptvTaskMonitor } from '../api';
import type { IptvTaskMonitor as MonitorStatus } from '../api';
import type { MpegAudioSupport } from '../utils/mpegAudioProbe';
import { statusColors, statusLabels } from '../utils/taskConstants';
import { MONITOR_HLS_CONFIG, canPlayMpegAudio } from '../utils/mpegAudioProbe';

const POLL_INTERVAL = 3000; // 状态轮询间隔，同时为后端的监控缓冲续租
const OFFLINE_AFTER_FAILURES = 2; // 连续这么多次取不到状态才提示断连
// 浏览器解不了这个流的编码（如 H.265 画面、AC-3 声音）：重试也一样，不再反复尝试
const UNDECODABLE = ['bufferAddCodecError', 'bufferIncompatibleCodecsError'];
// 探测浏览器播不播得了带 MPEG 音频的直播流，最多试这么多次；都测不出结论就按播不了处理
const MAX_PROBE_ATTEMPTS = 3;
const PANEL_WIDTH = 440;
const PANEL_MARGIN = 24;
/** 后端在任务不存在时返回的说明；接口本身不存在（后端是旧版本）时不是这句话 */
const TASK_GONE_DETAIL = '任务不存在';

export interface MonitorPos {
  left: number;
  top: number;
}

type View =
  | { kind: 'playing' }
  | { kind: 'buffering'; text: string }
  | { kind: 'notice'; tone: 'paused' | 'stopped' | 'error' | 'unsupported'; text: string };

interface PlayerError {
  detail: string;
  retryable: boolean; // false：浏览器解不了码，重试没有意义
}

function playerErrorText(err: PlayerError): string {
  return err.retryable
    ? `播放失败：${err.detail}，正在重试…`
    : `浏览器无法解码这个流的画面或声音（${err.detail}），任务下载到的数据本身可能是正常的`;
}

/** 根据任务监控状态决定浮窗显示什么：画面、等待提示，还是如实说明任务拿不到数据的原因。 */
function describe(status: MonitorStatus | null, taskGone: boolean, offline: boolean): View {
  if (taskGone) return { kind: 'notice', tone: 'stopped', text: '任务已不存在' };
  if (offline) return { kind: 'notice', tone: 'error', text: '无法获取监控状态：服务端不可达，正在重试…' };
  if (!status) return { kind: 'buffering', text: '正在获取任务状态…' };
  if (!status.running) {
    return status.status === 'paused'
      ? { kind: 'notice', tone: 'paused', text: '任务已暂停，恢复后继续显示' }
      : { kind: 'notice', tone: 'stopped', text: `任务${statusLabels[status.status] || '已停止'}，没有正在拉取的流` };
  }
  if (status.stalled) {
    return {
      kind: 'notice', tone: 'error',
      text: status.last_data_age === null
        ? '任务停滞：还没有下载到任何分片'
        : `任务停滞：已 ${Math.floor(status.last_data_age)} 秒没有收到数据`,
    };
  }
  if (status.buffered_segments === 0) return { kind: 'buffering', text: '等待任务下载分片…' };
  if (status.data_kind === 'mp4') {
    return {
      kind: 'notice', tone: 'unsupported',
      text: '该频道是 fMP4 分片格式，监控暂不支持回放（任务已下载到媒体数据）',
    };
  }
  if (status.data_kind !== 'ts') {
    return {
      kind: 'notice', tone: 'error',
      text: '任务下载到的不是可直接播放的视频分片（可能是加密流，或 token 失效后上游返回的错误页）',
    };
  }
  if (!status.playable) {
    return {
      kind: 'buffering',
      text: `缓冲中：已缓存 ${status.buffered_seconds} 秒，等待任务下载更多分片…`,
    };
  }
  return { kind: 'playing' };
}

const NOTICE_ICONS = {
  paused: <PauseCircleOutlined />,
  stopped: <StopOutlined />,
  error: <WarningOutlined />,
  unsupported: <DisconnectOutlined />,
};

interface IptvTaskMonitorProps {
  taskId: number;
  taskName: string;
  /** 浮窗位置；null 表示停在默认的右下角 */
  pos: MonitorPos | null;
  onMove: (pos: MonitorPos) => void;
  onClose: () => void;
}

/**
 * IPTV 任务监控浮窗：实时回放任务自己下载到的分片。
 *
 * 与频道预览不同，数据来自后端截留的任务下载缓冲，不访问上游。任务拿不到
 * 可播放的数据时这里同样放不出来，因此可以用它验证任务确实在拿到有效视频流。
 * 切换监控的任务时由父组件换 key 重建，状态随之重置。
 */
export default function IptvTaskMonitor({ taskId, taskName, pos, onMove, onClose }: IptvTaskMonitorProps) {
  const [status, setStatus] = useState<MonitorStatus | null>(null);
  const [taskGone, setTaskGone] = useState(false);
  const [offline, setOffline] = useState(false); // 连续多次取不到状态（服务端不可达）
  const [playerError, setPlayerError] = useState<PlayerError | null>(null);
  // 这个浏览器播不播得了带 MPEG 音频的直播流；null 表示还没有可用的结论
  const [mpegAudio, setMpegAudio] = useState<MpegAudioSupport | null>(null);

  const panelRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  const nativeRef = useRef(false); // 走浏览器原生 HLS（Safari）时为 true
  const userPausedRef = useRef(false); // 用户用控制条主动暂停了画面
  const videoInputAtRef = useRef(-1e9); // 最近一次在视频上的按下/按键时刻
  const videoWasPlayingRef = useRef(false); // 那次操作之前画面是否在播
  // 上一次尝试创建播放器时对应的状态。每次轮询拿到的是新对象，借此让出错后的
  // 重建每次轮询最多一次，而不是销毁后立刻重建、再出错、再重建
  const attemptedForRef = useRef<MonitorStatus | null>(null);
  const dragRef = useRef<{ x: number; y: number; left: number; top: number } | null>(null);

  const destroyPlayer = useCallback(() => {
    userPausedRef.current = false;
    const video = videoRef.current;
    if (hlsRef.current) {
      hlsRef.current.destroy();
      hlsRef.current = null;
    } else if (nativeRef.current) {
      nativeRef.current = false;
      if (video) {
        video.pause();
        video.removeAttribute('src');
        video.load();
      }
    }
  }, []);

  // ---- 状态轮询 ----
  useEffect(() => {
    let cancelled = false;
    let failures = 0; // 连续失败次数，偶发失败一次不算断连
    const load = () => {
      getIptvTaskMonitor(taskId).then((r) => {
        if (cancelled) return;
        failures = 0;
        setStatus(r.data);
        setTaskGone(false);
        setOffline(false);
      }).catch((e: { response?: { status?: number; data?: { detail?: string } } }) => {
        if (cancelled) return;
        // 接口不存在的 404（后端还是旧版本）不能当成"任务已不存在"
        if (e.response?.status === 404 && e.response.data?.detail === TASK_GONE_DETAIL) setTaskGone(true);
        else setOffline(++failures >= OFFLINE_AFTER_FAILURES);
      });
    };
    load();
    const timer = setInterval(load, POLL_INTERVAL);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [taskId]);

  // 卸载时销毁播放器
  useEffect(() => () => destroyPlayer(), [destroyPlayer]);

  // 浏览器播不播得了带 MPEG 音频的直播流：打开监控就开始测，结论赶在缓冲攒够之前出来。
  // 没有结论多半是因为标签页在后台（浏览器会暂停后台里的静音视频，看不到播放进度），
  // 等页面重新可见时再测；连着几次都测不出就按播不了处理。
  // 走浏览器原生 HLS 的环境不经过 hls.js，不需要测，也没有 MSE 可测
  useEffect(() => {
    if (mpegAudio !== null || !Hls.isSupported()) return;
    let attempts = 0;
    const probe = () => {
      if (document.hidden) return;
      attempts += 1;
      canPlayMpegAudio().then((result) => {
        setMpegAudio(result !== 'unknown' || attempts >= MAX_PROBE_ATTEMPTS ? result : null);
      });
    };
    probe();
    document.addEventListener('visibilitychange', probe);
    return () => document.removeEventListener('visibilitychange', probe);
  }, [mpegAudio]);

  const view = describe(status, taskGone, offline);
  const playing = view.kind === 'playing';
  // 只有任务不再拉流（已停止/完成/被删除）时缓冲才作废。后端的 running 对"已暂停"
  // 也是 false，不能用它判断——暂停只是暂不拉流，缓冲还在，播放器要留着
  const stopped = taskGone || (status != null && status.status !== 'running' && status.status !== 'paused');

  // 每次状态变化都重新评估播放器：
  // - 任务停止：销毁播放器
  // - 有画面可放：没有播放器就创建；被暂停了（浏览器自行暂停后台页的视频、自动播放
  //   被拦截）就恢复。用户用控制条主动暂停的不干预
  // - 显示提示时（等待分片、任务暂停/停滞）：只暂停画面，播放器留着。
  //   任务恢复后从停下的位置接着放——不会重播，也不用重新缓冲
  // - 播放器出错被销毁后：提示一直显示，到下一次轮询再重建，直到成功加载播放列表
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    if (stopped) {
      destroyPlayer();
      return;
    }
    if (playing) {
      if (hlsRef.current || nativeRef.current) {
        if (video.paused && !userPausedRef.current) video.play().catch(() => {});
        return;
      }
      if (playerError && (!playerError.retryable || attemptedForRef.current === status)) return;

      const playlistUrl = `/api/iptv/tasks/${taskId}/monitor/playlist.m3u8`;
      if (Hls.isSupported()) {
        // 带 MPEG 音频的流，播不了的浏览器（Chromium 系）要让后端去掉音频才播得动，播得了的
        // （Safari）则保留声音。播不播得了要实测，没有结论之前先不建播放器，有了这里再走一遍
        if (mpegAudio === null) return;
        attemptedForRef.current = status;
        const hls = new Hls(MONITOR_HLS_CONFIG);
        // 播放列表加载成功才算恢复，提示随之消失
        hls.on(Hls.Events.MANIFEST_PARSED, () => {
          setPlayerError(null);
          video.play().catch(() => {});
        });
        hls.on(Hls.Events.ERROR, (_event, data) => {
          if (!data.fatal) return;
          destroyPlayer();
          const detail = data.details || '未知错误';
          setPlayerError({ detail, retryable: !UNDECODABLE.includes(detail) });
        });
        hls.loadSource(mpegAudio === 'playable' ? playlistUrl : `${playlistUrl}?strip_mpeg=1`);
        hls.attachMedia(video);
        hlsRef.current = hls;
      } else {
        // 走浏览器原生 HLS（如 iPhone 上的 Safari）：MPEG 音频也播得了，分片原样回放
        nativeRef.current = true;
        video.src = playlistUrl;
        video.play().catch(() => {});
      }
    } else if (!video.paused) {
      video.pause();
    }
  }, [playing, stopped, taskId, status, playerError, mpegAudio, destroyPlayer]);

  // 只有用户在视频上的操作（控制条、空格键）导致的暂停才保留。点一下会切换播放/暂停：
  // "原本在播、点完就停了"才是用户主动暂停；原本停着、点完刚播又被浏览器暂停的不算
  const markVideoInput = () => {
    videoInputAtRef.current = performance.now();
    videoWasPlayingRef.current = !videoRef.current?.paused;
  };
  const handlePause = () => {
    if (videoWasPlayingRef.current && performance.now() - videoInputAtRef.current < 1000) {
      userPausedRef.current = true;
    }
  };
  const handlePlay = () => { userPausedRef.current = false; };

  // ---- 拖动 ----
  const handleDragStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    // 关闭按钮上的按下不当作拖动
    if (e.button !== 0 || (e.target as HTMLElement).closest('button')) return;
    const rect = panelRef.current!.getBoundingClientRect();
    dragRef.current = { x: e.clientX, y: e.clientY, left: rect.left, top: rect.top };
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const handleDragMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    const panel = panelRef.current!;
    const maxLeft = Math.max(0, window.innerWidth - panel.offsetWidth);
    const maxTop = Math.max(0, window.innerHeight - panel.offsetHeight);
    onMove({
      left: Math.min(Math.max(0, drag.left + e.clientX - drag.x), maxLeft),
      top: Math.min(Math.max(0, drag.top + e.clientY - drag.y), maxTop),
    });
  };
  const handleDragEnd = () => { dragRef.current = null; };

  const panelStyle: CSSProperties = pos
    ? { left: pos.left, top: pos.top }
    : { right: PANEL_MARGIN, bottom: PANEL_MARGIN };
  const lastDataAge = status?.last_data_age;
  // 有画面可放、但还没测出浏览器播不播得了带 MPEG 音频的流：先不建播放器，等结论
  const probing = playing && mpegAudio === null && Hls.isSupported();
  const overlayText = probing
    ? '正在确认浏览器能否播放这个流…'
    : view.kind !== 'playing'
      ? view.text
      : playerError
        ? playerErrorText(playerError)
        : '';

  return createPortal(
    <div
      ref={panelRef}
      style={{
        ...panelStyle,
        position: 'fixed',
        width: `min(${PANEL_WIDTH}px, calc(100vw - ${2 * PANEL_MARGIN}px))`,
        zIndex: 999,
        background: '#fff',
        borderRadius: 8,
        overflow: 'hidden',
        boxShadow: '0 6px 16px rgba(0,0,0,0.08), 0 3px 6px -4px rgba(0,0,0,0.12), 0 9px 28px 8px rgba(0,0,0,0.05)',
      }}
    >
      <div
        onPointerDown={handleDragStart}
        onPointerMove={handleDragMove}
        onPointerUp={handleDragEnd}
        onPointerCancel={handleDragEnd}
        style={{
          display: 'flex', alignItems: 'center', gap: 8, padding: '0 8px 0 12px', height: 40,
          cursor: 'move', userSelect: 'none', touchAction: 'none',
          borderBottom: '1px solid #f0f0f0',
        }}
      >
        <HolderOutlined style={{ color: '#999' }} />
        <span
          title={taskName}
          style={{ flex: 1, minWidth: 0, fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
        >
          监控: {taskName}
        </span>
        <Tag color={statusColors[status?.status || ''] || 'default'} style={{ marginInlineEnd: 0 }}>
          {statusLabels[status?.status || ''] || '连接中'}
        </Tag>
        <Tooltip title="关闭监控">
          <Button type="text" size="small" icon={<CloseOutlined />} onClick={onClose} />
        </Tooltip>
      </div>

      <div style={{ position: 'relative', aspectRatio: '16 / 9', background: '#000' }}>
        <video
          ref={videoRef}
          muted
          autoPlay
          playsInline
          controls
          onPointerDown={markVideoInput}
          onKeyDown={markVideoInput}
          onPause={handlePause}
          onPlay={handlePlay}
          style={{ width: '100%', height: '100%', display: 'block', objectFit: 'contain' }}
        />
        {(view.kind !== 'playing' || playerError || probing) && (
          <div
            style={{
              position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column',
              alignItems: 'center', justifyContent: 'center', gap: 10, padding: 16,
              color: '#fff', textAlign: 'center', fontSize: 13, background: 'rgba(0,0,0,0.55)',
            }}
          >
            {(view.kind === 'buffering' || probing) && <Spin />}
            {view.kind === 'notice' && <span style={{ fontSize: 22 }}>{NOTICE_ICONS[view.tone]}</span>}
            {view.kind === 'playing' && playerError && <span style={{ fontSize: 22 }}><WarningOutlined /></span>}
            <span>{overlayText}</span>
          </div>
        )}
      </div>

      <div style={{ padding: '4px 12px', fontSize: 12, color: '#999', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {status?.channel_name ? `频道: ${status.channel_name} · ` : ''}
        已缓存 {status?.buffered_segments ?? 0} 个分片
        {lastDataAge != null ? ` · ${Math.floor(lastDataAge)} 秒前收到数据` : ''}
      </div>
    </div>,
    document.body,
  );
}
