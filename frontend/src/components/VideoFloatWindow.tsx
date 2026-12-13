import { useEffect, useRef, useState } from 'react';
import type { PointerEvent as ReactPointerEvent, ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Button, Tooltip } from 'antd';
import { CloseOutlined, HolderOutlined } from '@ant-design/icons';
import {
  ASPECT, FOOTER_HEIGHT, TITLE_HEIGHT, WINDOW_MARGIN, WINDOW_MIN_WIDTH, viewportSize,
} from '../utils/floatWindow';
import type { WindowPos } from '../utils/floatWindow';

const clamp = (value: number, min: number, max: number) => Math.min(Math.max(value, min), Math.max(min, max));

interface VideoFloatWindowProps {
  title: string;
  /** 位置；null 表示停在默认的右下角 */
  pos: WindowPos | null;
  onMove: (pos: WindowPos) => void;
  /** 宽度（像素）。高度不用给，跟着宽度按画面比例走 */
  width: number;
  /** 传入后可以拖右下角拉伸；不传则大小固定 */
  onResize?: (width: number) => void;
  /** 点到窗口上时调用。多个浮窗叠在一起时，被点的那个提到最前 */
  onRaise?: () => void;
  /** 是否在最前面 */
  active?: boolean;
  /** 标题右边的小部件，如状态标签 */
  headerExtra?: ReactNode;
  /** 底栏文字 */
  footer?: ReactNode;
  onClose: () => void;
  /** 画面区域，按 16:9 铺满 */
  children: ReactNode;
}

/**
 * 视频浮窗：标题栏可拖动，右下角可拉伸，内容是一块 16:9 的画面区域。
 *
 * 任务监控和频道预览共用。位置和大小由调用方保存，这里只负责画出来和上报拖动、
 * 拉伸的结果。直接挂在 body 上，不受页面里弹层、抽屉的裁剪影响。
 */
export default function VideoFloatWindow({
  title, pos, onMove, width, onResize, onRaise, active, headerExtra, footer, onClose, children,
}: VideoFloatWindowProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const resizeRef = useRef<{ x: number; y: number; width: number; frameHeight: number } | null>(null);
  // 排在后面的浮窗上正按着鼠标（按在画面上）
  const [pressing, setPressing] = useState(false);

  // 点到窗口的任何地方都提到最前。排在后面的浮窗，按在画面上同样只是为了把它提到前面，
  // 但 <video> 自带控制条，事件一落到它身上浏览器就按"点一下画面，暂停/播放"处理，
  // 而且拦不住（不经过 DOM 的 click 事件）。所以浮窗不在最前时拿一层透明的东西盖住画面，
  // 这次按下落在这层上；鼠标松开（在哪儿松开都一样）才撤掉
  useEffect(() => {
    if (!pressing) return;
    const release = () => setPressing(false);
    document.addEventListener('pointerup', release, true);
    document.addEventListener('pointercancel', release, true);
    return () => {
      document.removeEventListener('pointerup', release, true);
      document.removeEventListener('pointercancel', release, true);
    };
  }, [pressing]);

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
    const { width: viewportWidth, height: viewportHeight } = viewportSize();
    // 拖出窗口边缘就贴边停住，标题栏不会跑到够不着的地方
    const maxLeft = Math.max(0, viewportWidth - panel.offsetWidth);
    const maxTop = Math.max(0, viewportHeight - panel.offsetHeight);
    onMove({
      left: clamp(drag.left + e.clientX - drag.x, 0, maxLeft),
      top: clamp(drag.top + e.clientY - drag.y, 0, maxTop),
    });
  };
  const handleDragEnd = () => { dragRef.current = null; };

  // 最新的 onMove。父组件几乎每次渲染都会传一个新的函数进来（页面定时刷新任务列表），
  // 而下面盯着可视区域变化的监听只在挂载时装一次，回调里用它
  const onMoveRef = useRef(onMove);
  useEffect(() => {
    onMoveRef.current = onMove;
  }, [onMove]);

  // 可视区域变了（窗口缩放、关掉抽屉后滚动条回来等）：伸出可视区域的浮窗拉回来，
  // 免得关闭按钮被压在滚动条下面
  useEffect(() => {
    const keepInside = () => {
      const panel = panelRef.current;
      if (!panel) return;
      const { width, height } = viewportSize();
      const rect = panel.getBoundingClientRect();
      const left = clamp(rect.left, 0, Math.max(0, width - rect.width));
      const top = clamp(rect.top, 0, Math.max(0, height - rect.height));
      if (left !== rect.left || top !== rect.top) onMoveRef.current({ left, top });
    };
    // 滚动条出现、消失不触发 window 的 resize，但会改变可视区域的大小
    const observer = new ResizeObserver(keepInside);
    observer.observe(document.documentElement);
    return () => observer.disconnect();
  }, []);

  // ---- 拉伸 ----
  const handleResizeStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    const panel = panelRef.current!;
    // 标题栏和底栏的高度不随宽度变，记下来才能算出拉伸后的总高度
    resizeRef.current = {
      x: e.clientX, y: e.clientY, width: panel.offsetWidth,
      frameHeight: panel.offsetHeight - bodyRef.current!.offsetHeight,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const handleResizeMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const start = resizeRef.current;
    if (!start || !onResize) return;
    // 斜着拖时看横竖哪个方向动得多，宽度跟着它走：往右下拖变大，往左上拖变小
    const dx = e.clientX - start.x;
    const dy = (e.clientY - start.y) * ASPECT;
    const frameHeight = start.frameHeight;
    const { width: viewportWidth, height: viewportHeight } = viewportSize();
    // 最大到占满窗口（两边各留一点边）
    const maxWidth = Math.min(
      viewportWidth - 2 * WINDOW_MARGIN,
      (viewportHeight - frameHeight) * ASPECT,
    );
    const nextWidth = clamp(start.width + (Math.abs(dx) > Math.abs(dy) ? dx : dy), WINDOW_MIN_WIDTH, maxWidth);
    onResize(nextWidth);
    // 位置按左上角记，长大后会往右下伸：伸出窗口边缘的部分推回来
    const rect = panelRef.current!.getBoundingClientRect();
    onMove({
      left: Math.min(rect.left, viewportWidth - nextWidth),
      top: Math.min(rect.top, viewportHeight - frameHeight - nextWidth / ASPECT),
    });
  };
  const handleResizeEnd = () => { resizeRef.current = null; };

  const panelStyle = pos
    ? { left: pos.left, top: pos.top }
    : { right: WINDOW_MARGIN, bottom: WINDOW_MARGIN };

  return createPortal(
    <div
      ref={panelRef}
      onPointerDown={onRaise}
      style={{
        ...panelStyle,
        position: 'fixed',
        // 窗口比保存的宽度还窄时（比如换了块小屏幕）自动收窄，不伸出窗口。
        // 百分比按不含滚动条的可视区域算
        width: `min(${width}px, calc(100% - ${2 * WINDOW_MARGIN}px))`,
        zIndex: active ? 999 : 998,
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
          display: 'flex', alignItems: 'center', gap: 8, padding: '0 8px 0 12px', height: TITLE_HEIGHT,
          cursor: 'move', userSelect: 'none', touchAction: 'none',
          borderBottom: '1px solid #f0f0f0',
        }}
      >
        <HolderOutlined style={{ color: '#999' }} />
        <span
          title={title}
          style={{ flex: 1, minWidth: 0, fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
        >
          {title}
        </span>
        {headerExtra}
        <Tooltip title="关闭">
          <Button type="text" size="small" icon={<CloseOutlined />} onClick={onClose} />
        </Tooltip>
      </div>

      <div ref={bodyRef} style={{ position: 'relative', aspectRatio: '16 / 9', background: '#000' }}>
        {children}
        {onRaise && (!active || pressing) && (
          <div onPointerDown={() => setPressing(true)} style={{ position: 'absolute', inset: 0, zIndex: 2 }} />
        )}
      </div>

      <div
        style={{
          height: FOOTER_HEIGHT, padding: `0 ${onResize ? 20 : 12}px 0 12px`, fontSize: 12, color: '#999',
          display: 'flex', alignItems: 'center',
        }}
      >
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{footer}</span>
      </div>

      {onResize && (
        <div
          onPointerDown={handleResizeStart}
          onPointerMove={handleResizeMove}
          onPointerUp={handleResizeEnd}
          onPointerCancel={handleResizeEnd}
          title="拖动调整大小"
          style={{
            // 右下角的一小块斜纹
            position: 'absolute', right: 0, bottom: 0, width: 20, height: 20,
            cursor: 'nwse-resize', touchAction: 'none', userSelect: 'none',
            background: 'repeating-linear-gradient(135deg, transparent 0 4px, #bfbfbf 4px 6px)',
            clipPath: 'polygon(100% 0, 100% 100%, 0 100%)',
          }}
        />
      )}
    </div>,
    document.body,
  );
}
