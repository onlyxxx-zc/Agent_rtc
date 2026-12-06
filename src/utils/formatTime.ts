function normalizeTimestamp(ts?: number): number | null {
  if (typeof ts !== 'number' || !Number.isFinite(ts) || ts <= 0) return null;
  return ts < 1e12 ? ts * 1000 : ts;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

export function formatClockTime(ts?: number): string {
  const ms = normalizeTimestamp(ts);
  if (ms === null) return '';
  const date = new Date(ms);
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

export function formatSidebarTime(ts?: number): string {
  const ms = normalizeTimestamp(ts);
  if (ms === null) return '';
  const now = new Date();
  const date = new Date(ms);
  const diffMs = now.getTime() - ms;
  if (diffMs >= 0 && diffMs < 60 * 1000) return '刚刚';

  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 24 * 60 * 60 * 1000;

  if (ms >= startOfToday) {
    return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  }
  if (ms >= startOfYesterday) {
    return '昨天';
  }
  if (date.getFullYear() === now.getFullYear()) {
    return `${date.getMonth() + 1}/${date.getDate()}`;
  }
  return `${date.getFullYear()}/${date.getMonth() + 1}`;
}

export function formatDividerTime(ts?: number): string {
  const ms = normalizeTimestamp(ts);
  if (ms === null) return '';
  const now = new Date();
  const date = new Date(ms);
  const clock = `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 24 * 60 * 60 * 1000;

  if (ms >= startOfToday) {
    return `今天 ${clock}`;
  }
  if (ms >= startOfYesterday) {
    return `昨天 ${clock}`;
  }
  if (date.getFullYear() === now.getFullYear()) {
    return `${date.getMonth() + 1}月${date.getDate()}日 ${clock}`;
  }
  return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日 ${clock}`;
}

export function shouldShowTimeDivider(prevTs?: number, nextTs?: number): boolean {
  const next = normalizeTimestamp(nextTs);
  if (next === null) return false;
  const prev = normalizeTimestamp(prevTs);
  if (prev === null) return true;
  return next - prev >= 15 * 60 * 1000;
}

export function formatCallDuration(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(totalSeconds));
  const hours = Math.floor(safe / 3600);
  const mins = Math.floor((safe % 3600) / 60);
  const secs = safe % 60;
  if (hours > 0) {
    return `${pad2(hours)}:${pad2(mins)}:${pad2(secs)}`;
  }
  return `${pad2(mins)}:${pad2(secs)}`;
}

export function getTimeGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 6) return '夜深了';
  if (hour < 11) return '早上好';
  if (hour < 14) return '中午好';
  if (hour < 18) return '下午好';
  return '晚上好';
}
