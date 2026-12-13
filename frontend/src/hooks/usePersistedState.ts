import { useState } from 'react';

/**
 * 存在浏览器本地存储里的状态：刷新页面、下次打开还在。
 *
 * isValid 用来校验读出来的内容（旧版本留下的格式、手工改过的值），校验不过就退回
 * 默认值。本地存储读不了或写不了（如隐私模式）时不报错，这时只在本次页面内有效。
 */
export function usePersistedState<T>(
  key: string,
  defaultValue: T,
  isValid?: (value: unknown) => value is T,
): [T, (v: T | ((prev: T) => T)) => void] {
  const [value, setValue] = useState<T>(() => {
    try {
      const stored = localStorage.getItem(key);
      if (stored === null) return defaultValue;
      const parsed: unknown = JSON.parse(stored);
      return isValid ? (isValid(parsed) ? parsed : defaultValue) : (parsed as T);
    } catch {
      return defaultValue;
    }
  });
  const persistedSetValue = (v: T | ((prev: T) => T)) => {
    setValue((prev) => {
      const next = v instanceof Function ? v(prev) : v;
      try {
        localStorage.setItem(key, JSON.stringify(next));
      } catch {
        // 存不了就只在本次页面内有效
      }
      return next;
    });
  };
  return [value, persistedSetValue];
}
