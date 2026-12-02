"use client";

import { useEffect, useState } from "react";
import { getStatus, type StatusResponse } from "@/lib/api";

const BUILD_VERSION = process.env.NEXT_PUBLIC_APP_VERSION || "";

function jobView(status: StatusResponse | null) {
  const jobs = status?.jobs ?? [];
  // AI 唤醒的 skipped 不代表每日流程完成，主状态优先展示 daily/morning。
  const job = jobs.find((j) => !j.job_name.startsWith("ai-wakeup:")) ?? jobs[0];
  if (!job) return { text: "暂无任务", tone: "muted" };
  if (job.status === "running") {
    return { text: `${job.biz_date} 任务运行中`, tone: "running" };
  }
  if (job.status === "failed") {
    return { text: `${job.biz_date} 任务失败`, tone: "failed" };
  }
  if (job.status === "data_not_ready") {
    return { text: `${job.biz_date} 数据未就绪`, tone: "waiting" };
  }
  if (job.status === "success") {
    return { text: `${job.biz_date} 最近任务成功`, tone: "ok" };
  }
  if (job.status === "skipped") {
    return { text: `${job.biz_date} 任务已跳过`, tone: "muted" };
  }
  return { text: `${job.biz_date} 状态未知（${job.status}）`, tone: "muted" };
}

export default function StatusBar() {
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [error, setError] = useState(false);
  const job = jobView(status);

  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const poll = async () => {
      if (timer) clearTimeout(timer);
      if (document.visibilityState !== "visible") return;
      try {
        const next = await getStatus();
        if (alive) {
          setStatus(next);
          setError(false);
        }
      } catch {
        if (alive) setError(true);
      } finally {
        if (alive && document.visibilityState === "visible") {
          timer = setTimeout(poll, 15000);
        }
      }
    };

    const onVisible = () => {
      if (document.visibilityState === "visible") void poll();
    };

    void poll();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, []);

  const version = BUILD_VERSION || status?.version || "--";
  return (
    <div className="status-bar" aria-live="polite">
      <span className={`status-item status-${error ? "failed" : "ok"}`}>
        版本 {version}
      </span>
      <span className="status-item status-muted">
        行情 {status?.latest_bar_date || "无"}
      </span>
      <span className={`status-item status-${error ? "failed" : job.tone}`}>
        {error ? "后端未连接" : job.text}
      </span>
      {status && status.missing_decision_dates.length > 0 ? (
        <span className="status-item status-waiting">
          缺失决策 {status.missing_decision_dates.join("、")}
        </span>
      ) : null}
    </div>
  );
}
