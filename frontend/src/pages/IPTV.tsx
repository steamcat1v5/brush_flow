import { useEffect, useState, useRef, useCallback } from 'react';
import {
  Button, Card, Modal, Form, Input, InputNumber, Select, Space, Table, Tag,
  message, Popconfirm, Switch, List, Drawer, Collapse, Empty, Typography, ConfigProvider, Tooltip,
} from 'antd';
import {
  PlusOutlined, PlayCircleOutlined, StopOutlined,
  DeleteOutlined, StopFilled, EditOutlined, SyncOutlined, EyeOutlined,
  VideoCameraOutlined, UnorderedListOutlined, FileTextOutlined, MonitorOutlined,
} from '@ant-design/icons';
import Hls from 'hls.js';
import TaskLogDrawer from '../components/TaskLogDrawer';
import ScheduleCollapse from '../components/ScheduleCollapse';
import IptvTaskMonitor from '../components/IptvTaskMonitor';
import VideoFloatWindow from '../components/VideoFloatWindow';
import { formatBytes } from '../utils/format';
import { defaultWindowPos } from '../utils/floatWindow';
import type { WindowPos } from '../utils/floatWindow';
import { statusColors, statusLabels } from '../utils/taskConstants';
import { usePolling } from '../hooks/usePolling';
import { useTaskActions, useLogDrawer } from '../hooks/useTaskActions';
import {
  getIptvSources, createIptvSource, deleteIptvSource, refreshIptvSource,
  getIptvChannels, getIptvTasks, createIptvTask, updateIptvTask,
  deleteIptvTask, startIptvTask, pauseIptvTask, resumeIptvTask,
  stopIptvTask, stopAllIptvTasks,
} from '../api';

interface IptvSource {
  id: number;
  name: string;
  m3u_url: string;
  region: string;
  channel_count: number;
  last_parsed_at: string | null;
}

interface IptvChannel {
  id: number;
  source_id: number;
  name: string;
  group_title: string;
  hls_url: string;
  region: string;
  removed: boolean;
}

interface IptvTask {
  id: number;
  source_id: number;
  channel_id: number;
  channel_name: string;
  channel_url: string;
  channel_region: string;
  name: string;
  status: string;
  speed_limit: number;
  target_bytes: number;
  total_downloaded: number;
  current_speed: number;
  auto_switch_enabled: boolean;
  auto_switch_interval: number;
  switch_mode: string;
  auto_start_cron: string | null;
  auto_stop_cron: string | null;
  created_at: string;
}

/** 一个打开着的频道预览浮窗 */
interface PreviewWindow {
  channel: IptvChannel;
  pos: WindowPos | null;
  width: number;
}

// 链接统一样式：平时显示为正文色，悬停时变主题蓝并带点划线
const linkTheme = {
  components: {
    Typography: {
      colorLink: 'rgba(0,0,0,0.88)',
      colorLinkHover: '#1677ff',
      colorLinkActive: '#0958d9',
      linkDecoration: 'none',
      linkHoverDecoration: 'underline dotted',
    },
  },
};

// ---- 链接归属地标签 ----
const REGION_META: Record<string, { label: string; color: string }> = {
  cn: { label: '国内', color: 'green' },
  abroad: { label: '国外', color: 'orange' },
  lan: { label: '内网', color: 'geekblue' },
  unknown: { label: '未知', color: 'default' },
};

function RegionTag({ region }: { region: string }) {
  const meta = REGION_META[region] || REGION_META.unknown;
  return <Tag color={meta.color}>{meta.label}</Tag>;
}

// ---- 视频预览组件 ----
function VideoPreview({ url, onClose }: { url: string; onClose: () => void }) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  // 播放器出错时的回调走 ref：effect 只在换频道时重跑，回调换了（比如频道列表刷新）
  // 不必重建播放器
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;

    console.log('[VideoPreview] useEffect mount, url:', url);

    // 将原始 IPTV URL 转为代理 URL
    const parsed = new URL(url);
    const proxyUrl = `/api/iptv/stream${parsed.pathname}?base=${encodeURIComponent(parsed.origin)}${parsed.search ? '&' + parsed.search.slice(1) : ''}`;
    console.log('[VideoPreview] proxyUrl:', proxyUrl.substring(0, 120));

    if (Hls.isSupported()) {
      const hls = new Hls({
        enableWorker: false,
        maxBufferLength: 60,
        maxMaxBufferLength: 600,
        backBufferLength: 60,
      });
      hls.loadSource(proxyUrl);
      hls.attachMedia(video);

      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        video.play().catch(() => {});
      });
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (data.fatal) {
          message.error(`视频流加载失败: ${data.details || '未知错误'}`);
          onCloseRef.current();
        }
      });
      hlsRef.current = hls;
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = proxyUrl;
      video.addEventListener('loadedmetadata', () => video.play().catch(() => {}));
    } else {
      message.error('当前浏览器不支持 HLS 播放');
      onCloseRef.current();
    }

    return () => {
      console.log('[VideoPreview] useEffect cleanup (destroy hls)');
      if (hlsRef.current) {
        hlsRef.current.destroy();
        hlsRef.current = null;
      }
    };
  }, [url]);

  return (
    <video
      ref={videoRef}
      controls
      autoPlay
      muted
      style={{ width: '100%', height: '100%', display: 'block', objectFit: 'contain', background: '#000' }}
    />
  );
}

// 频道预览浮窗的初始宽度（像素）
const PREVIEW_WIDTH = 480;

// ---- 主页面 ----
export default function IPTV() {
  const [sources, setSources] = useState<IptvSource[]>([]);
  const [tasks, setTasks] = useState<IptvTask[]>([]);
  const { logDrawer, openLog, closeLog } = useLogDrawer();

  // 频道抽屉
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerSource, setDrawerSource] = useState<IptvSource | null>(null);
  const [drawerChannels, setDrawerChannels] = useState<IptvChannel[]>([]);

  // 视频预览
  // 频道预览浮窗：每个频道一个，可以同时开任意多个。位置和大小只记在页面里
  const [previews, setPreviews] = useState<PreviewWindow[]>([]);
  // 叠在最前面的那个浮窗：预览按频道 id 记，任务监控固定记作 'monitor'
  const [frontKey, setFrontKey] = useState<number | 'monitor' | null>(null);

  // 任务监控浮窗（同一时间只看一个任务）；位置记在页面里，关闭再打开还在原处
  const [monitorTask, setMonitorTask] = useState<IptvTask | null>(null);
  const [monitorPos, setMonitorPos] = useState<WindowPos | null>(null);

  // 弹窗
  const [sourceModalOpen, setSourceModalOpen] = useState(false);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [editingTask, setEditingTask] = useState<IptvTask | null>(null);
  const [taskFormChannels, setTaskFormChannels] = useState<IptvChannel[]>([]);
  const [taskFormGroups, setTaskFormGroups] = useState<string[]>([]);

  const [sourceForm] = Form.useForm();
  const [taskForm] = Form.useForm();
  const autoSwitchEnabled = Form.useWatch('auto_switch_enabled', { form: taskForm, preserve: true });

  const load = useCallback(() => {
    getIptvSources().then((r) => setSources(r.data));
    getIptvTasks().then((r) => setTasks(r.data));
  }, []);

  usePolling(load, 2000, [load]);

  const { handleAction } = useTaskActions({
    startFn: startIptvTask,
    pauseFn: pauseIptvTask,
    resumeFn: resumeIptvTask,
    stopFn: stopIptvTask,
    deleteFn: deleteIptvTask,
    onRefresh: load,
    taskLabel: 'IPTV 任务',
  });

  // ---- 频道抽屉 ----
  const handleOpenDrawer = async (source: IptvSource) => {
    setDrawerSource(source);
    setDrawerOpen(true);
    const r = await getIptvChannels(source.id);
    setDrawerChannels(r.data);
  };

  const getGroupedChannels = () => {
    const groups: Record<string, IptvChannel[]> = {};
    for (const ch of drawerChannels) {
      const g = ch.group_title || 'Other';
      if (!groups[g]) groups[g] = [];
      groups[g].push(ch);
    }
    return groups;
  };

  // ---- 视频预览 ----
  const handlePreview = (channel: IptvChannel) => {
    setPreviews((list) => {
      // 同一个频道只开一个：已经开着就只是把它提到最前
      if (list.some((p) => p.channel.id === channel.id)) return list;
      // 新开的和已有的错开叠放，先前开的不被它盖住
      return [...list, { channel, pos: defaultWindowPos(PREVIEW_WIDTH, list.length), width: PREVIEW_WIDTH }];
    });
    setFrontKey(channel.id);
  };
  const updatePreview = (channelId: number, change: Partial<Pick<PreviewWindow, 'pos' | 'width'>>) => {
    setPreviews((list) => list.map((p) => (p.channel.id === channelId ? { ...p, ...change } : p)));
  };
  // 关掉叠在最前面的浮窗后，让原来紧挨着它下面的那个顶上，免得剩下的浮窗都要先点一下
  // "激活"才能操作。浮窗不分先后时监控排在预览后面渲染、盖着预览，所以有监控浮窗就是
  // 它，否则是最后开的那个预览
  const closePreview = (channelId: number) => {
    if (frontKey === channelId) {
      const rest = previews.filter((p) => p.channel.id !== channelId);
      setFrontKey(monitorTask ? 'monitor' : rest.length > 0 ? rest[rest.length - 1].channel.id : null);
    }
    setPreviews((list) => list.filter((p) => p.channel.id !== channelId));
  };
  const closeMonitor = () => {
    setMonitorTask(null);
    if (frontKey === 'monitor') {
      setFrontKey(previews.length > 0 ? previews[previews.length - 1].channel.id : null);
    }
  };

  // ---- 从抽屉快速创建任务 ----
  const handleQuickCreateTask = (source: IptvSource, channel: IptvChannel) => {
    setDrawerOpen(false);
    setEditingTask(null);
    taskForm.resetFields();
    // 加载频道列表
    getIptvChannels(source.id).then((r) => {
      setTaskFormChannels(r.data);
      const groups = [...new Set(r.data.map((c: IptvChannel) => c.group_title))] as string[];
      setTaskFormGroups(groups);
    });
    taskForm.setFieldsValue({
      source_id: source.id,
      channel_id: channel.id,
      name: channel.name,
    });
    setTaskModalOpen(true);
  };

  // ---- m3u 源操作 ----
  const handleAddSource = async () => {
    const values = await sourceForm.validateFields();
    await createIptvSource(values);
    message.success('m3u 源已添加并解析');
    setSourceModalOpen(false);
    sourceForm.resetFields();
    load();
  };

  const handleDeleteSource = async (id: number) => {
    await deleteIptvSource(id);
    message.success('源已删除');
    load();
  };

  const handleRefreshSource = async (id: number) => {
    const res = await refreshIptvSource(id);
    message.success(`已刷新，共 ${res.data.channel_count} 个频道`);
    load();
  };

  // ---- IPTV 任务操作 ----
  const handleOpenCreate = () => {
    setEditingTask(null);
    taskForm.resetFields();
    setTaskFormChannels([]);
    setTaskFormGroups([]);
    setTaskModalOpen(true);
  };

  const handleOpenEdit = (task: IptvTask) => {
    setEditingTask(task);
    getIptvChannels(task.source_id).then((r) => {
      setTaskFormChannels(r.data);
      const groups = [...new Set(r.data.map((c: IptvChannel) => c.group_title))] as string[];
      setTaskFormGroups(groups);
    });
    taskForm.setFieldsValue({
      source_id: task.source_id,
      channel_id: task.channel_id,
      name: task.name,
      speed_limit: task.speed_limit / 1024,
      target_bytes: task.target_bytes / (1024 * 1024),
      auto_switch_enabled: task.auto_switch_enabled,
      auto_switch_interval: task.auto_switch_interval / 60,
      switch_mode: task.switch_mode,
      auto_start_cron: task.auto_start_cron || undefined,
      auto_stop_cron: task.auto_stop_cron || undefined,
    });
    setTaskModalOpen(true);
  };

  const handleSourceChange = (sourceId: number) => {
    getIptvChannels(sourceId).then((r) => {
      setTaskFormChannels(r.data);
      const groups = [...new Set(r.data.map((c: IptvChannel) => c.group_title))] as string[];
      setTaskFormGroups(groups);
    });
    taskForm.setFieldValue('channel_id', undefined);
  };

  const handleSubmitTask = async () => {
    await taskForm.validateFields();
    const values = taskForm.getFieldsValue(true);
    const payload = {
      ...values,
      speed_limit: (values.speed_limit || 0) * 1024,
      target_bytes: (values.target_bytes || 0) * 1024 * 1024,
      auto_switch_interval: (values.auto_switch_interval || 30) * 60,
      auto_start_cron: values.auto_start_cron || null,
      auto_stop_cron: values.auto_stop_cron || null,
    };

    if (editingTask) {
      await updateIptvTask(editingTask.id, payload);
      message.success('IPTV 任务已更新');
    } else {
      await createIptvTask(payload);
      message.success('IPTV 任务已创建');
    }

    setTaskModalOpen(false);
    load();
  };

  const columns = [
    { title: 'ID', dataIndex: 'id', width: 60 },
    {
      title: '名称', dataIndex: 'name',
      render: (v: string, record: IptvTask) => (
        <Space size={6} wrap>
          {/* 任务名即链接（href 为其频道的 hls 地址），右键可直接复制链接 */}
          {record.channel_url ? (
            <Typography.Link href={record.channel_url} target="_blank">{v}</Typography.Link>
          ) : (
            <span>{v}</span>
          )}
          {record.status === 'running' && (
            <Tooltip title="实时监控：回放任务已下载的分片">
              <Button
                type="text"
                size="small"
                icon={<MonitorOutlined />}
                aria-label="实时监控"
                onClick={() => { setMonitorTask(record); setFrontKey('monitor'); }}
              />
            </Tooltip>
          )}
          {record.channel_url && <RegionTag region={record.channel_region} />}
        </Space>
      ),
    },
    {
      title: '频道', dataIndex: 'channel_name', width: 120,
      render: (v: string) => v || '-',
    },
    {
      title: '状态', dataIndex: 'status', width: 100,
      render: (s: string) => <Tag color={statusColors[s] || 'default'}>{statusLabels[s] || s}</Tag>,
    },
    {
      title: '已下载', dataIndex: 'total_downloaded', width: 120,
      render: (v: number) => formatBytes(v),
    },
    {
      title: '当前速度', dataIndex: 'current_speed', width: 120,
      render: (v: number) => formatBytes(v) + '/s',
    },
    {
      title: '自动换台', dataIndex: 'auto_switch_enabled', width: 90,
      render: (v: boolean, record: IptvTask) =>
        v ? <Tag color="blue">{Math.round(record.auto_switch_interval / 60)}分</Tag> : <Tag>关</Tag>,
    },
    {
      title: '定时启动', dataIndex: 'auto_start_cron', width: 100,
      render: (v: string | null) => v || '-',
    },
    {
      title: '定时停止', dataIndex: 'auto_stop_cron', width: 100,
      render: (v: string | null) => v || '-',
    },
    {
      title: '操作', width: 240,
      render: (_: unknown, record: IptvTask) => (
        <Space>
          {(record.status === 'pending' || record.status === 'stopped' || record.status === 'failed' || record.status === 'completed') && (
            <Button type="link" size="small" icon={<PlayCircleOutlined />} onClick={() => handleAction('start', record.id, record.status)}>启动</Button>
          )}
          {record.status === 'running' && (
            <Button type="link" size="small" danger icon={<StopOutlined />} onClick={() => handleAction('stop', record.id)}>停止</Button>
          )}
          <Button type="link" size="small" icon={<EditOutlined />} onClick={() => handleOpenEdit(record)}>编辑</Button>
          <Button type="link" size="small" icon={<FileTextOutlined />} onClick={() => openLog(record.id, record.name)}>日志</Button>
          <Popconfirm title="确定删除?" onConfirm={() => handleAction('delete', record.id)}>
            <Button type="link" size="small" danger icon={<DeleteOutlined />}>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const groupedChannels = getGroupedChannels();

  return (
    <ConfigProvider theme={linkTheme}>
    <div>
      {/* m3u 源管理 */}
      <Card
        title="m3u 源"
        size="small"
        style={{ marginBottom: 16 }}
        extra={
          <Button size="small" icon={<PlusOutlined />} onClick={() => { sourceForm.resetFields(); setSourceModalOpen(true); }}>
            添加源
          </Button>
        }
      >
        {sources.length === 0 ? (
          <div style={{ color: '#999', padding: 16, textAlign: 'center' }}>
            暂无 m3u 源，请点击"添加源"导入 IPTV 播放列表
          </div>
        ) : (
          <List
            size="small"
            dataSource={sources}
            renderItem={(source) => (
              <List.Item
                actions={[
                  <Button key="channels" type="link" size="small" icon={<UnorderedListOutlined />}
                    onClick={() => handleOpenDrawer(source)}>查看频道</Button>,
                  <Button key="refresh" type="link" size="small" icon={<SyncOutlined />}
                    onClick={() => handleRefreshSource(source.id)}>刷新</Button>,
                  <Popconfirm key="del" title="删除此源及其所有频道?" onConfirm={() => handleDeleteSource(source.id)}>
                    <Button type="link" size="small" danger icon={<DeleteOutlined />}>删除</Button>
                  </Popconfirm>,
                ]}
              >
                <List.Item.Meta
                  title={
                    <Space size={6} wrap>
                      {/* 源名即链接（href 为原始 m3u 地址），右键可直接复制链接 */}
                      <Typography.Link href={source.m3u_url} target="_blank">
                        {source.name}
                      </Typography.Link>
                      <RegionTag region={source.region} />
                    </Space>
                  }
                  description={
                    <Space size="small">
                      <Tag>{source.channel_count} 个频道</Tag>
                      {source.last_parsed_at && (
                        <span style={{ color: '#999', fontSize: 12 }}>
                          上次解析: {new Date(source.last_parsed_at).toLocaleString()}
                        </span>
                      )}
                    </Space>
                  }
                />
              </List.Item>
            )}
          />
        )}
      </Card>

      {/* IPTV 任务管理 */}
      <Card
        title="IPTV 任务"
        extra={
          <Space>
            <Popconfirm title="确定停止所有运行中的 IPTV 任务?" onConfirm={async () => { await stopAllIptvTasks(); load(); }}>
              <Button danger icon={<StopFilled />}>全部停止</Button>
            </Popconfirm>
            <Button type="primary" icon={<PlusOutlined />} onClick={handleOpenCreate}>新建任务</Button>
          </Space>
        }
      >
        <Table dataSource={[...tasks].sort((a, b) => a.id - b.id)} columns={columns} rowKey="id" size="middle" />
      </Card>

      {/* 频道列表抽屉 */}
      <Drawer
        title={drawerSource ? `${drawerSource.name} - 频道列表` : '频道列表'}
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        width={560}
        // 列表上要能开着预览浮窗（999），边挑频道边看：抽屉压到它下面。弹窗（1000）仍在最上层
        zIndex={900}
      >
        {drawerChannels.length === 0 ? (
          <Empty description="暂无频道" />
        ) : (
          <Collapse
            defaultActiveKey={Object.keys(groupedChannels)}
            items={Object.entries(groupedChannels).map(([group, channels]) => ({
              key: group,
              label: `${group} (${channels.length})`,
              children: (
                <List
                  size="small"
                  dataSource={channels}
                  renderItem={(ch) => (
                    <List.Item
                      actions={[
                        <Button key="preview" type="link" size="small" icon={<EyeOutlined />}
                          onClick={() => handlePreview(ch)}>预览</Button>,
                        <Button key="task" type="link" size="small" icon={<VideoCameraOutlined />}
                          onClick={() => handleQuickCreateTask(drawerSource!, ch)}>创建任务</Button>,
                      ]}
                    >
                      <List.Item.Meta
                        title={
                          <Space size={6} wrap>
                            {/* 频道名即链接（href 为原始 hls 地址），右键可直接复制链接 */}
                            <Typography.Link href={ch.hls_url} target="_blank">
                              {ch.name}
                            </Typography.Link>
                            <RegionTag region={ch.region} />
                            {ch.removed && <Tag color="default">已下架</Tag>}
                          </Space>
                        }
                      />
                    </List.Item>
                  )}
                />
              ),
            }))}
          />
        )}
      </Drawer>

      {/* 视频预览浮窗：可以同时开多个，每个频道一个 */}
      {previews.map(({ channel, pos, width }) => (
        <VideoFloatWindow
          key={channel.id}
          title={`预览: ${channel.name}`}
          footer={channel.group_title}
          pos={pos}
          onMove={(next) => updatePreview(channel.id, { pos: next })}
          width={width}
          onResize={(next) => updatePreview(channel.id, { width: next })}
          onRaise={() => setFrontKey(channel.id)}
          active={frontKey === channel.id}
          onClose={() => closePreview(channel.id)}
        >
          <VideoPreview url={channel.hls_url} onClose={() => closePreview(channel.id)} />
        </VideoFloatWindow>
      ))}

      {/* 添加源弹窗 */}
      <Modal
        title="添加 m3u 源"
        open={sourceModalOpen}
        onOk={handleAddSource}
        onCancel={() => setSourceModalOpen(false)}
        destroyOnClose
      >
        <Form form={sourceForm} layout="vertical">
          <Form.Item name="name" label="源名称" rules={[{ required: true }]}>
            <Input placeholder="例如：上海联通 IPTV" />
          </Form.Item>
          <Form.Item name="m3u_url" label="m3u 地址" rules={[{ required: true }]}>
            <Input placeholder="https://example.com/playlist.m3u" />
          </Form.Item>
        </Form>
      </Modal>

      {/* 创建/编辑 IPTV 任务弹窗 */}
      <Modal
        title={editingTask ? "编辑 IPTV 任务" : "新建 IPTV 任务"}
        open={taskModalOpen}
        onOk={handleSubmitTask}
        onCancel={() => setTaskModalOpen(false)}
        destroyOnClose
        width={520}
      >
        <Form form={taskForm} layout="vertical">
          <Form.Item name="source_id" label="选择 m3u 源" rules={[{ required: true }]}>
            <Select placeholder="选择一个 m3u 源" onChange={handleSourceChange}>
              {sources.map((s) => (
                <Select.Option key={s.id} value={s.id}>{s.name} ({s.channel_count} 频道)</Select.Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="channel_id" label="选择频道" rules={[{ required: true }]}>
            <Select placeholder="选择一个频道" showSearch optionFilterProp="label">
              {taskFormGroups.map((group) => (
                <Select.OptGroup key={group} label={group}>
                  {taskFormChannels.filter((c) => c.group_title === group).map((c) => (
                    <Select.Option key={c.id} value={c.id} label={c.name}>{c.name}</Select.Option>
                  ))}
                </Select.OptGroup>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="name" label="任务名称" rules={[{ required: true }]}>
            <Input placeholder="输入任务名称" />
          </Form.Item>
          <Form.Item name="speed_limit" label="任务最大速度 (KB/s, 0=不限)" initialValue={0}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item name="target_bytes" label="目标下载量 (MB, 0=无限)" initialValue={0}>
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>

          <Collapse size="small" items={[{
            key: 'auto-switch',
            label: (
              <Space size="small">
                <span>自动换台</span>
                {autoSwitchEnabled ? <Tag color="blue">已启用</Tag> : <Tag>未启用</Tag>}
              </Space>
            ),
            children: (
              <>
                <Form.Item name="auto_switch_enabled" label="启用自动换台" valuePropName="checked" initialValue={false}>
                  <Switch />
                </Form.Item>
                <Form.Item name="auto_switch_interval" label="换台间隔 (分钟)" initialValue={30}>
                  <InputNumber min={1} max={1440} style={{ width: '100%' }} />
                </Form.Item>
                <Form.Item name="switch_mode" label="换台模式" initialValue="random" style={{ marginBottom: 0 }}>
                  <Select>
                    <Select.Option value="random">随机</Select.Option>
                    <Select.Option value="sequential">顺序</Select.Option>
                  </Select>
                </Form.Item>
              </>
            ),
          }]} />

          <ScheduleCollapse form={taskForm} style={{ marginTop: 8 }} />

          {editingTask?.status === 'running' && (
            <div style={{ color: '#faad14', fontSize: '12px', marginTop: 8 }}>
              任务正在运行，修改后的设置将在下次启动时生效。
            </div>
          )}
        </Form>
      </Modal>

      <TaskLogDrawer
        open={logDrawer.open}
        onClose={closeLog}
        taskId={logDrawer.taskId}
        taskType="iptv"
        taskName={logDrawer.taskName}
      />

      {monitorTask && (
        <IptvTaskMonitor
          key={monitorTask.id}
          taskId={monitorTask.id}
          taskName={monitorTask.name}
          pos={monitorPos}
          onMove={setMonitorPos}
          onRaise={() => setFrontKey('monitor')}
          active={frontKey === 'monitor'}
          onClose={closeMonitor}
        />
      )}
    </div>
    </ConfigProvider>
  );
}
