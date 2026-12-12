import asyncio
import logging
import random
import time

import aiohttp

from app.config import settings
from app.constants import DEFAULT_USER_AGENT
from app.services.flow_tracker import flow_tracker
from app.services.hls_downloader import hls_downloader, MasterPlaylistError
from app.services.iptv_monitor import TaskMonitorBuffer
from app.services.task_logger import log_task
from app.services.base_runner import BaseTaskRunner, BaseEngine
from app.utils.limiter import TokenBucket
from app.database import async_session
from app.models.iptv_channel import IptvChannel
from sqlalchemy import select
from app.models.task import TaskStatus

logger = logging.getLogger(__name__)

# IPTV 任务在 flow_tracker 中使用 task_id + OFFSET，避免与下载任务 ID 冲突
IPTV_TASK_ID_OFFSET = 100000


class SessionRebuildNeeded(Exception):
    """CDN 异常状态疑似绑定在会话 Cookie 上（连续重新解析仍被回退），
    需要丢弃当前会话、用新 Cookie 重建后继续拉流。"""


class IptvTaskRunner(BaseTaskRunner):
    """单个 IPTV 任务的运行器：持续从 HLS 流下载分片。"""

    _task_type = "iptv"

    def __init__(self, task_id: int, hls_url: str, speed_limit: int = 0,
                 target_bytes: int = 0, auto_switch_enabled: bool = False,
                 auto_switch_interval: int = 1800, source_id: int = 0,
                 current_channel_id: int = 0, switch_mode: str = "random"):
        self.task_id = task_id
        self.hls_url = hls_url
        self.speed_limit = speed_limit
        self.target_bytes = target_bytes
        self.auto_switch_enabled = auto_switch_enabled
        self.auto_switch_interval = auto_switch_interval
        self.source_id = source_id
        self.current_channel_id = current_channel_id
        self.switch_mode = switch_mode

        self.status = TaskStatus.PENDING.value
        self.total_downloaded = 0
        self._stop_event = asyncio.Event()
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # 初始非暂停
        self._task: asyncio.Task | None = None
        self._limiter = TokenBucket(speed_limit, speed_limit * 2) if speed_limit > 0 else None
        self._session: aiohttp.ClientSession | None = None
        # 任务监控缓冲：截留最近下载的分片，供监控浮窗回放验证
        self.monitor = TaskMonitorBuffer()

    async def start(self):
        self.status = TaskStatus.RUNNING.value
        self._stop_event.clear()
        self._pause_event.set()
        self._task = asyncio.create_task(self._main_loop())
        logger.info(f"IPTV 任务 {self.task_id} 启动，频道 URL: {self.hls_url}")

    async def stop(self):
        self.status = TaskStatus.STOPPED.value
        self._stop_event.set()
        self._pause_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        logger.info(f"IPTV 任务 {self.task_id} 已停止，总下载: {self.total_downloaded}")
        await log_task(self.task_id, "iptv", "info", f"IPTV 任务停止，累计下载: {self.total_downloaded}")

    async def _main_loop(self):
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=20)
        headers = {"User-Agent": DEFAULT_USER_AGENT}

        # 获取全局限速器
        from app.services.iptv_engine import iptv_engine

        # 会话手动管理：正常情况下整个任务只用一个会话；当 CDN 把 master 回退
        # 当变体返回、且连续重新解析流地址无效时（异常状态疑似绑定会话 Cookie），
        # 重建会话（新 Cookie）再继续拉流，避免长时间空转
        session: aiohttp.ClientSession | None = None
        seen_segments: set[str] = set()
        self._switch_deadline = (time.monotonic() + self.auto_switch_interval
                           if self.auto_switch_enabled else float("inf"))
        retry_count = 0
        fallback_streak = 0  # 连续 master 回退次数（跨重新解析累计）

        try:
            while not self._stop_event.is_set():
                await self._pause_event.wait()
                if self._stop_event.is_set():
                    break

                if session is None:
                    session = aiohttp.ClientSession(timeout=timeout, headers=headers)
                    self._session = session

                try:
                    # 解析流地址
                    logger.debug(f"IPTV 任务 {self.task_id} 解析流地址: {self.hls_url[:80]}...")
                    variant_url = await hls_downloader.resolve_stream_url(session, self.hls_url)
                    logger.debug(f"IPTV 任务 {self.task_id} 变体地址: {variant_url[:80]}...")
                    await log_task(self.task_id, "iptv", "info", f"流地址解析成功，开始获取分片")
                    last_resolve_time = time.monotonic()
                    last_progress = time.monotonic()  # 最近一次拉到新分片的时间
                    last_fallback_log = 0.0  # 上次记录 master 回退日志的时间（限频）

                    while not self._stop_event.is_set():
                        await self._pause_event.wait()
                        if self._stop_event.is_set():
                            break

                        # 每 5 分钟重新解析流地址（刷新认证 token）
                        if time.monotonic() - last_resolve_time >= 300:
                            logger.debug(f"IPTV 任务 {self.task_id} 定期刷新流地址")
                            try:
                                variant_url = await hls_downloader.resolve_stream_url(session, self.hls_url)
                                last_resolve_time = time.monotonic()
                                seen_segments.clear()
                                self.monitor.new_generation()
                                await log_task(self.task_id, "iptv", "info", "流地址已刷新")
                            except Exception as e:
                                logger.warning(f"IPTV 任务 {self.task_id} 刷新流地址失败: {e}")

                        # 获取分片列表（返回 (url, duration) 元组）
                        try:
                            segments = await hls_downloader.fetch_segment_list(session, variant_url)
                        except MasterPlaylistError:
                            # CDN 把 master 回退当变体返回（token 失效/会话重置），
                            # 立即重新解析流地址，绝不把变体 URL 当分片下载；
                            # 连续多次重新解析仍被回退，说明异常状态绑定在会话上，
                            # 抛出 SessionRebuildNeeded 重建整个会话（新 Cookie）再继续
                            now = time.monotonic()
                            if now - last_fallback_log >= 60:
                                last_fallback_log = now
                                logger.info(f"IPTV 任务 {self.task_id} 播放列表被回退为 master，重新解析流地址")
                                await log_task(self.task_id, "iptv", "info",
                                               "播放列表被回退为 master（token 失效），重新解析流地址")
                            if now - last_resolve_time < 10:
                                await asyncio.sleep(5)  # 避免过频请求
                            variant_url = await hls_downloader.resolve_stream_url(session, self.hls_url)
                            last_resolve_time = time.monotonic()
                            seen_segments.clear()
                            self.monitor.new_generation()
                            fallback_streak += 1
                            if fallback_streak >= 3:
                                raise SessionRebuildNeeded(
                                    f"连续 {fallback_streak} 次重新解析仍被回退")
                            continue
                        if segments:
                            fallback_streak = 0  # 拿到真实分片列表，会话健康
                        new_segments = [(url, dur) for url, dur in segments if url not in seen_segments]
                        logger.debug(f"IPTV 任务 {self.task_id} 分片列表: {len(segments)} 个, 新增: {len(new_segments)} 个")

                        if new_segments:
                            last_progress = time.monotonic()

                        if not new_segments:
                            # 停滞检测：直播流正常每个周期都有新分片，
                            # 长时间无新分片说明流地址/会话已失效，强制刷新
                            if time.monotonic() - last_progress >= 120:
                                logger.info(f"IPTV 任务 {self.task_id} 超过 120s 无新分片，强制重新解析流地址")
                                await log_task(self.task_id, "iptv", "warn", "长时间无新分片，强制重新解析流地址")
                                variant_url = await hls_downloader.resolve_stream_url(session, self.hls_url)
                                last_resolve_time = time.monotonic()
                                seen_segments.clear()
                                self.monitor.new_generation()
                                last_progress = time.monotonic()
                            # 直播流：等待新分片
                            logger.debug(f"IPTV 任务 {self.task_id} 无新分片，等待 3s")
                            await asyncio.sleep(3)
                            # 检查是否需要换台
                            if (self.auto_switch_enabled and
                                    time.monotonic() >= self._switch_deadline):
                                await self._switch_channel(session)
                                break
                            continue

                        # 以实时速率逐个下载分片
                        for seg_url, seg_duration in new_segments:
                            if self._stop_event.is_set():
                                break
                            await self._pause_event.wait()

                            # 有人在看监控时截留分片，否则读完直接丢弃。逐个分片判断：
                            # 打开监控时正在下载的这一批，后面的分片也能截到，
                            # 不用等下一批才开始攒
                            capture = self.monitor.capture() if self.monitor.is_watched() else None
                            bytes_down = await hls_downloader.download_segment(
                                session=session,
                                segment_url=seg_url,
                                flow_callback=lambda n: flow_tracker.record(self.task_id + IPTV_TASK_ID_OFFSET, n),
                                limiter=self._limiter,
                                global_limiter=iptv_engine._global_limiter,
                                stop_event=self._stop_event,
                                sink=capture,
                            )
                            self.total_downloaded += bytes_down
                            self.monitor.mark_data()
                            # 停止任务会中断下载，截到的是不完整分片，不入缓冲
                            if capture and not self._stop_event.is_set():
                                self.monitor.add(capture.chunks, seg_duration)
                            if bytes_down > 0:
                                logger.debug(f"IPTV 任务 {self.task_id} 下载分片: {bytes_down} bytes, 累计: {self.total_downloaded}")
                            else:
                                logger.warning(f"IPTV 任务 {self.task_id} 分片下载 0 字节: {seg_url[:80]}")
                                await log_task(self.task_id, "iptv", "warn", f"分片下载 0 字节: {seg_url[:80]}")
                            seen_segments.add(seg_url)

                            # 限制 seen_segments 大小
                            if len(seen_segments) > 500:
                                # 移除最早的一半
                                to_remove = list(seen_segments)[:250]
                                for s in to_remove:
                                    seen_segments.discard(s)

                            # 检查目标量
                            if self.target_bytes > 0 and self.total_downloaded >= self.target_bytes:
                                asyncio.create_task(iptv_engine.complete_task(self.task_id))
                                return

                        if not self.monitor.is_watched():
                            self.monitor.release()

                        # 模拟实时播放：等待最后一个分片的时长再拉取新分片
                        last_duration = new_segments[-1][1] if new_segments else 5.0
                        logger.debug(f"IPTV 任务 {self.task_id} 等待 {last_duration:.1f}s 模拟播放")
                        await asyncio.sleep(last_duration)

                        # 检查是否需要换台
                        if (self.auto_switch_enabled and
                                time.monotonic() >= self._switch_deadline):
                            await self._switch_channel(session)
                            break  # 跳出内层循环，重新解析流地址

                        # 等待一小段时间再获取新分片
                        await asyncio.sleep(2)
                        retry_count = 0

                except asyncio.CancelledError:
                    break
                except SessionRebuildNeeded as e:
                    # 重建会话：丢弃当前会话（新 Cookie），外层循环下一轮自动重建
                    logger.warning(f"IPTV 任务 {self.task_id} {e}，重建下载会话")
                    await log_task(self.task_id, "iptv", "warn", "连续回退，重建下载会话后继续拉流")
                    fallback_streak = 0
                    retry_count = 0
                    if session and not session.closed:
                        try:
                            await session.close()
                        except Exception as ce:
                            logger.warning(f"IPTV 任务 {self.task_id} 关闭旧会话失败: {ce}")
                    session = None
                    await asyncio.sleep(1)
                except Exception as e:
                    retry_count += 1
                    wait = min(2 ** retry_count, 30)
                    logger.warning(f"IPTV 任务 {self.task_id} 出错: {e}，{wait}s 后重试")
                    await log_task(self.task_id, "iptv", "warn", f"出错: {e}，{wait}s 后重试")
                    await asyncio.sleep(wait)
                    # 连续失败 5 次且启用了自动换台，尝试换台
                    if retry_count >= 5 and self.auto_switch_enabled:
                        logger.info(f"IPTV 任务 {self.task_id} 连续失败 {retry_count} 次，尝试换台")
                        await log_task(self.task_id, "iptv", "warn", f"连续失败 {retry_count} 次，自动换台")
                        await self._switch_channel(session)
                        retry_count = 0

        except asyncio.CancelledError:
            pass
        finally:
            self._session = None
            if session and not session.closed:
                try:
                    await session.close()
                except Exception as ce:
                    logger.warning(f"IPTV 任务 {self.task_id} 关闭会话失败: {ce}")

    async def _switch_channel(self, session: aiohttp.ClientSession):
        """切换到同一源的另一个频道。"""
        try:
            async with async_session() as db:
                # 获取同一源的所有频道（已下架频道不再参与换台）
                stmt = select(IptvChannel).where(
                    IptvChannel.source_id == self.source_id,
                    IptvChannel.removed.is_(False),
                )
                result = await db.execute(stmt)
                channels = list(result.scalars().all())

                if len(channels) <= 1:
                    logger.info(f"IPTV 任务 {self.task_id} 只有一个频道，无法换台")
                    return

                # 排除当前频道
                other_channels = [c for c in channels if c.id != self.current_channel_id]
                if not other_channels:
                    return

                if self.switch_mode == "random":
                    new_channel = random.choice(other_channels)
                else:
                    # 顺序模式：找下一个
                    current_idx = next(
                        (i for i, c in enumerate(channels) if c.id == self.current_channel_id), 0
                    )
                    next_idx = (current_idx + 1) % len(channels)
                    new_channel = channels[next_idx]

                self.hls_url = new_channel.hls_url
                self.current_channel_id = new_channel.id
                self.monitor.reset()
                logger.info(
                    f"IPTV 任务 {self.task_id} 换台: {new_channel.name} ({new_channel.group_title})"
                )
                await log_task(self.task_id, "iptv", "info", f"换台: {new_channel.name} ({new_channel.group_title})")
        except Exception as e:
            logger.error(f"IPTV 任务 {self.task_id} 换台失败: {e}")
            await log_task(self.task_id, "iptv", "error", f"换台失败: {e}")

        # 重置换台定时器
        self._switch_deadline = time.monotonic() + self.auto_switch_interval


class IptvEngine(BaseEngine):
    """管理所有 IPTV 任务运行器的单例。"""

    _engine_name = "IPTV"

    def __init__(self):
        self._runners: dict[int, IptvTaskRunner] = {}
        self._global_limiter: TokenBucket | None = None

    async def start_task(self, task_id: int, hls_url: str, speed_limit: int = 0,
                         target_bytes: int = 0, auto_switch_enabled: bool = False,
                         auto_switch_interval: int = 1800, source_id: int = 0,
                         current_channel_id: int = 0, switch_mode: str = "random") -> IptvTaskRunner:
        if task_id in self._runners:
            await self._runners[task_id].stop()

        runner = IptvTaskRunner(
            task_id=task_id,
            hls_url=hls_url,
            speed_limit=speed_limit,
            target_bytes=target_bytes,
            auto_switch_enabled=auto_switch_enabled,
            auto_switch_interval=auto_switch_interval,
            source_id=source_id,
            current_channel_id=current_channel_id,
            switch_mode=switch_mode,
        )
        self._runners[task_id] = runner
        await runner.start()
        return runner

    async def stop_task(self, task_id: int):
        await self._stop_runner(task_id)

    async def pause_task(self, task_id: int):
        await self.pause_runner(task_id)

    async def resume_task(self, task_id: int):
        await self.resume_runner(task_id)

    async def complete_task(self, task_id: int):
        """IPTV 任务达量完成处理"""
        from app.models.iptv_task import IptvTask
        await self.complete_runner(task_id, "iptv", IptvTask)


iptv_engine = IptvEngine()
