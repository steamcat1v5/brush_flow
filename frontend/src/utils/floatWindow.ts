/** 视频浮窗（VideoFloatWindow）的位置、尺寸计算。样式上的高度和组件里保持一致。 */

/** 画面的宽高比：拉伸只改宽度，高度跟着画面走，画面不会变形 */
export const ASPECT = 16 / 9;
/** 标题栏高度（像素） */
export const TITLE_HEIGHT = 40;
/** 底栏高度（像素） */
export const FOOTER_HEIGHT = 24;
/** 停在默认位置（右下角）时离窗口边缘的距离（像素） */
export const WINDOW_MARGIN = 24;
/** 同一个位置叠着开多个浮窗时，每多一个往上、往左错开这么多：先开的不被后开的盖住标题栏 */
const CASCADE = 36;

/** 小于这个宽度标题栏就放不下标题和关闭按钮了 */
export const WINDOW_MIN_WIDTH = 300;
export const WINDOW_DEFAULT_WIDTH = 440;

export interface WindowPos {
  left: number;
  top: number;
}

/**
 * 页面可视区域的宽高，不含滚动条。window.innerWidth/innerWidth 是含滚动条的，
 * 按它算边界会把浮窗塞到滚动条底下，拖到最右边时关闭按钮被遮住一截。
 */
export function viewportSize(): { width: number; height: number } {
  const root = document.documentElement;
  return { width: root.clientWidth, height: root.clientHeight };
}

/** 浮窗的总高度：标题栏、底栏是固定高度，画面按宽度算 */
export function floatWindowHeight(width: number): number {
  return TITLE_HEIGHT + FOOTER_HEIGHT + width / ASPECT;
}

/** 默认位置（右下角）的坐标。index 是叠放的序号，0 就是贴着右下角 */
export function defaultWindowPos(width: number, index = 0): WindowPos {
  const offset = index * CASCADE;
  const { width: viewportWidth, height: viewportHeight } = viewportSize();
  return {
    left: Math.max(0, viewportWidth - width - WINDOW_MARGIN - offset),
    top: Math.max(0, viewportHeight - floatWindowHeight(width) - WINDOW_MARGIN - offset),
  };
}
