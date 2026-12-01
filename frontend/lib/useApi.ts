"use client";

import { useEffect, useState } from "react";

/**
 * 简单的客户端数据加载 hook：mount（或 deps 变化）时 fetch，
 * 可选按 refreshMs 后台轮询（不重新进入 loading 态），
 * 暴露 加载中 / 数据 / 错误 三种状态。
 */
export function useApi<T>(
  fetcher: () => Promise<T>,
  deps: unknown[],
  refreshMs = 0
) {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    let inFlight = false;

    const load = async (first: boolean) => {
      if (inFlight) return;
      inFlight = true;
      if (first) {
        setLoading(true);
        setError(null);
      }
      try {
        const d = await fetcher();
        if (alive) {
          setData(d);
          setError(null);
        }
      } catch (e: unknown) {
        if (alive) {
          setError(e instanceof Error ? e.message : String(e));
        }
      } finally {
        inFlight = false;
        if (alive && first) setLoading(false);
      }
    };

    void load(true);
    const timer =
      refreshMs > 0 ? window.setInterval(() => void load(false), refreshMs) : null;

    return () => {
      alive = false;
      if (timer !== null) window.clearInterval(timer);
    };
    // deps 由调用方显式传入；fetcher 每次渲染重建，不应触发重新请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, refreshMs]);

  return { data, loading, error };
}
