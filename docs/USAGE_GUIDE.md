# BrushFlow 使用指南

本指南旨在帮助您快速上手并合理规划下行流量，以平衡您的 ISP 上下行比例。

## 1. 快速开始
1. 运行项目（推荐使用 `_run.cmd` 或 Docker）。
2. 访问管理后台：
   *   **Docker 部署**：浏览器访问 `http://localhost:8765`。
   *   **本地开发**：浏览器访问 `http://localhost:3000`，后端服务默认在 `http://localhost:8765`。
3. **添加链接**：前往“链接管理”，验证内置链接的可用性，或添加您信任的下载地址。
4. **启动任务**：在“任务管理”中新建任务，选择刚才添加的链接，设置并发数，点击“启动”。

## 2. Docker 访问地址与后端接口

Docker 部署时，前端 SPA 构建产物由后端 FastAPI 统一托管，前端页面、后端 API 和 WebSocket 共用 `.env` 中的 `BF_PORT`，默认端口为 `8765`。

| 用途 | 默认地址 |
|------|----------|
| 前端管理后台 | `http://localhost:8765` |
| 后端 API 基础路径 | `http://localhost:8765/api` |
| Swagger API 文档 | `http://localhost:8765/docs` |
| OpenAPI JSON | `http://localhost:8765/openapi.json` |
| ReDoc 文档 | `http://localhost:8765/redoc` |
| 健康检查 | `http://localhost:8765/api/health` |
| 实时 WebSocket | `ws://localhost:8765/ws/realtime` |
| IPTV 预览测试页 | `http://localhost:8765/iptv-test` |

如果部署到服务器，请将 `localhost` 替换为服务器 IP 或域名；如果修改了 `.env` 中的 `BF_PORT`，访问端口也需要同步替换。

### 获取当日流量

通过 REST API 获取当日累计流量和当前速度：

```http
GET http://localhost:8765/api/flow/today
```

返回示例：

```json
{
  "total_bytes": 123456789,
  "current_speed": 102400,
  "active_tasks": 2,
  "uptime_seconds": 0
}
```

字段说明：

*   `total_bytes`：今日累计下行流量，单位为 bytes。
*   `current_speed`：当前总速度，单位为 bytes/s。
*   `active_tasks`：运行中的下载任务数量。
*   `uptime_seconds`：当前实现中固定为 `0`。

PowerShell 调用示例：

```powershell
Invoke-RestMethod -Uri "http://localhost:8765/api/flow/today" -Method Get
```

WebSocket 也会每秒推送实时数据：

```json
{
  "type": "speed",
  "total_bytes_per_sec": 102400,
  "total_bytes": 123456789,
  "tasks": [
    { "task_id": 1, "speed": 51200 }
  ]
}
```

如果只需要实时速度和今日累计流量，可以使用 WebSocket；如果需要 `active_tasks` 等完整当日统计，建议使用 `GET /api/flow/today`。FastAPI 默认 Swagger/OpenAPI 不会列出 WebSocket 路由，`/ws/realtime` 请以本文档说明为准。

### IPTV 任务监控接口

任务监控回放的是任务自己下载到的分片，不访问上游，也不产生额外的下行流量。

查询监控状态：

```http
GET http://localhost:8765/api/iptv/tasks/7/monitor
```

返回示例：

```json
{
  "task_id": 7,
  "name": "洛阳新闻综合",
  "status": "running",
  "running": true,
  "channel_id": 124,
  "channel_name": "洛阳新闻综合",
  "buffered_segments": 16,
  "buffered_bytes": 6830208,
  "buffered_seconds": 18.0,
  "target_duration": 2,
  "data_kind": "ts",
  "playable": true,
  "last_data_age": 0.8,
  "stall_after": 20.0,
  "stalled": false,
  "captured_segments": 213,
  "captured_bytes": 90214576
}
```

字段说明：

*   `status`：任务当前状态；`running` 表示任务正在拉流（已暂停时为 `false`）。
*   `buffered_segments` / `buffered_bytes` / `buffered_seconds`：缓冲中可回放的分片数、字节数、总时长。
*   `data_kind`：最近一个分片的内容类型。`ts` 可以回放；`mp4`（fMP4）暂不支持回放；`unknown` 不是可识别的视频数据。
*   `playable`：缓冲时长足够播放器起播。
*   `last_data_age`：距最近一次收到分片数据的秒数；还没收到过时为 `null`。
*   `stalled` / `stall_after`：是否停滞，以及超过多少秒没收到数据视为停滞。
*   `captured_segments` / `captured_bytes`：本次监控期间截留的分片数与字节数。

任务未运行时，`running` 为 `false`，缓冲相关字段均为 0。

监控播放列表（由缓冲中的分片合成，随任务的下载不断向后滑动）：

```http
GET http://localhost:8765/api/iptv/tasks/7/monitor/playlist.m3u8
```

```text
#EXTM3U
#EXT-X-VERSION:5
#EXT-X-TARGETDURATION:3
#EXT-X-MEDIA-SEQUENCE:275
#EXT-X-DISCONTINUITY-SEQUENCE:1
#EXTINF:1.000,
segments/275.ts
#EXTINF:1.000,
segments/276.ts
```

分片内容：

```http
GET http://localhost:8765/api/iptv/tasks/7/monitor/segments/275.ts
```

三个接口都会为任务的监控缓冲续租：有人查询时任务才截留分片，停止查询约 90 秒后自动停止并释放内存。任务未运行时，播放列表和分片接口返回 404；分片滑出缓冲后同样返回 404。

### 鉴权说明

当前后端 API 和 `ws://localhost:8765/ws/realtime` 均未实现登录验证、Token 校验或 Session 校验。若需要在公网访问，建议先通过 VPN、反向代理鉴权或防火墙限制访问范围。

## 3. 流量规划与安全
本工具提供了多层控制机制，建议您根据实际需求组合使用：

### A. 每日下载目标 (GB) —— [推荐设置]
*   **位置**：设置页面 -> 每日下载目标 (GB)
*   **作用**：这是一个“全局开关”。当今日所有任务产生的下行流量总和达到此值时，系统会**自动停止所有任务**。
*   **场景**：如果您计算出每天需要 50GB 下行流量来对冲 PCDN 上传，将其设为 `50`。这样即使您人不在电脑旁，系统也不会超刷。

### B. 定时自动启停 (Cron)
*   **位置**：设置页面 -> 自动启动/停止 Cron 表达式
*   **作用**：
    *   **自动启动**：默认 `0 0 * * *` (凌晨 0 点)，让系统在网络空闲期自动开始工作。
    *   **自动停止**：默认 `0 8 * * *` (早晨 8 点)，确保在您开始日常用网前停止。

### C. 任务级目标 (MB)
*   **位置**：新建任务弹窗 -> 目标下载量 (MB)
*   **作用**：只针对该特定任务。例如某些下载链接比较敏感，您只想用它刷 5GB，设为 `5120`。任务完成后，该任务状态会变为 `completed`。

## 4. 常见参数建议
*   **并发数 (Concurrency)**：
    *   国内主流 CDN (腾讯/阿里)：建议 **5-20**。
    *   教育网/开源镜像站：建议 **3-10**。
    *   *注意*：并发数过高（如 >50）可能导致您的 IP 被目标服务器封禁或被 ISP 识别为异常流量。
*   **任务最大速度 (KB/s)**：
    *   如果您不希望某个任务瞬间占满您的全部物理带宽（导致打游戏、看视频卡顿），可以设置限速。例如填入 `2048` 表示该任务下所有连接的总速度限制在 2MB/s。

### D. 全局最大下载速度 (KB/s)
*   **位置**：设置页面 -> 全局最大下载速度 (KB/s)
*   **作用**：限制整个程序的总下行带宽。无论同时运行多少个任务，总速度都不会超过此上限。
*   **场景**：如果您有一条 100M 带宽的线路，希望给刷流量工具分配 50M (约 6250 KB/s)，在这里设置即可。

## 5. IPTV 任务实时监控

IPTV 任务列表里，运行中的任务名称后面有一个监控图标（鼠标悬停提示“实时监控”）。点击后页面右下角出现一个浮窗，播放这个任务**自己刚下载到的**视频分片。

它和频道列表里的“预览”不同：预览是另起一路连接去拉频道源，能播只说明频道源本身没问题；监控回放的是任务实际下载到内存里的数据，能播才说明这个任务确实拿到了可播放的视频。

### 浮窗的提示

*   **有画面**：任务正在拿到可播放的分片。底部一行显示当前频道、缓冲里的分片数，以及多久前收到数据。
*   **缓冲中 / 等待任务下载分片**：任务刚启动或刚打开监控，分片还不够。要攒够「两个分片时长 + 4 秒」才起播：分片短的频道等几秒，分片长的（如 10 秒一个的高清频道）要等半分钟上下。
*   **任务停滞：已 N 秒没有收到数据**：任务有一段时间没有下载到任何数据，查看任务日志确认原因。
*   **任务下载到的不是可直接播放的视频分片**：流量在涨，但内容不是视频。可能的原因是 token 失效后上游返回了错误页，或频道是加密流。
*   **浏览器无法解码这个流的画面或声音**：频道编码浏览器不支持（如 H.265、AC-3）。任务下载的数据本身可能是正常的，可以换一个支持该编码的浏览器试试。
*   **任务已暂停 / 已停止**：暂停后恢复会从停下的位置接着放；重新启动任务后浮窗自动恢复。
*   **播放失败，正在重试**：播放器取数据出错，会自动重试。
*   **无法获取监控状态**：连不上后端，或后端还是旧版本。恢复后自动继续。

### 操作

*   按住浮窗标题栏可以拖动，拖出窗口边缘会自动贴边。
*   浮窗默认静音，用画面下方的控制条可以调音量、暂停、全屏。手动暂停后不会被自动恢复，再点一次播放即可。
*   点右上角的 × 关闭。同一时间只看一个任务，点另一个任务的图标会切换过去。
*   监控不产生额外的下行流量，也不影响任务的限速和流量统计。

### 已知限制

*   fMP4 分片的频道暂不支持回放，浮窗会给出提示。
*   带 MP2 音频（MPEG-1/2，运营商 IPTV 频道常见）的频道回放时没有声音：浏览器解不了这种音频，带着它整个播放会卡住，所以监控只回放画面。
*   上游播放列表里的 `#EXT-X-DISCONTINUITY`（如广告插播）不会带到监控画面里。

## 6. 如何查看效果
*   **仪表盘**：查看实时的下载速度、今日进度条。
*   **流量历史**：系统会自动记录每日总量，您可以切换“日/周/月”维度，对比分析长期的流量走势，确保您的上下行比例保持在安全区间。

---
**提示**：如果发现流量展示不正常，请尝试刷新页面。后端服务重启会自动重置僵尸任务状态。
