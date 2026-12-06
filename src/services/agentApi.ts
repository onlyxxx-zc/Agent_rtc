import { AIGC_PROXY_HOST } from '@/config';
import {
  AgentOnlineStatus,
  ChatImageAttachment,
  ConversationSnapshot,
  HandoffTicket,
  ServiceMode,
  Turn,
} from './chatApi';

export const AGENT_API_BASE = `${AIGC_PROXY_HOST}/api/agent`;

const AGENT_TOKEN_KEY = 'smart_cs_agent_session_token';
const AGENT_SOUND_KEY = 'smart_cs_agent_sound_enabled';

export type ManualAgentStatus = 'auto' | 'online' | 'busy' | 'offline';

export interface AgentPresence {
  agent_id: string;
  display_name: string;
  status: AgentOnlineStatus;
  manual_status: ManualAgentStatus;
  work_hours_start: string;
  work_hours_end: string;
  work_hours: string;
  pending_count: number;
  active_count: number;
  offline_message_count: number;
  workbench_active: boolean;
  last_heartbeat_at: number;
  notify_provider: string;
}

export interface AgentTicketItem extends HandoffTicket {
  title: string;
  last_message_preview: string;
  service_mode: ServiceMode;
  unread_for_agent: number;
  has_voice: boolean;
  turn_count: number;
}

export interface AgentTicketListResponse {
  counts: {
    pending: number;
    active: number;
    offline_message: number;
    resolved: number;
    cancelled: number;
  };
  items: AgentTicketItem[];
}

export interface CustomerEpisode {
  conversation_id: string;
  title: string;
  updated_at: number;
  rolling_summary?: string;
  turns: Array<{
    turn_order: number;
    user_text: string;
    assistant_text: string;
  }>;
}

export interface AgentConversationDetail {
  conversation: ConversationSnapshot;
  ticket: HandoffTicket | null;
  owner_profile: Record<string, unknown>;
  recent_episodes: CustomerEpisode[];
  advisor_note: string;
}

export class AgentRequestError extends Error {
  constructor(readonly status: number, readonly code?: string, message?: string) {
    super(message || code || '请求失败');
  }
}

export function getAgentToken(): string | null {
  try {
    return window.localStorage.getItem(AGENT_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setAgentToken(token: string): void {
  try {
    window.localStorage.setItem(AGENT_TOKEN_KEY, token);
  } catch {
    // Ignore storage quota errors.
  }
}

export function clearAgentToken(): void {
  try {
    window.localStorage.removeItem(AGENT_TOKEN_KEY);
  } catch {
    // Ignore storage errors.
  }
}

export function getAgentSoundEnabled(): boolean {
  try {
    return window.localStorage.getItem(AGENT_SOUND_KEY) !== '0';
  } catch {
    return true;
  }
}

export function saveAgentSoundEnabled(enabled: boolean): void {
  try {
    window.localStorage.setItem(AGENT_SOUND_KEY, enabled ? '1' : '0');
  } catch {
    // Ignore storage errors.
  }
}

const AGENT_ERROR_LABELS: Record<string, string> = {
  invalid_agent_key: '工作台口令不正确，请重试。',
  invalid_magic_token: '微信免登链接无效，请重新从最新提醒打开或使用口令登录。',
  magic_token_expired: '该免登链接已超过 30 分钟有效期，请使用口令登录。',
  agent_unauthorized: '坐席登录已过期，请重新登录。',
  conversation_not_found: '该顾客会话不存在或已被删除。',
};

async function parseAgentError(response: Response): Promise<AgentRequestError> {
  const body = await response.json().catch(() => null);
  const code = typeof body?.detail?.code === 'string' ? body.detail.code : undefined;
  const msg = AGENT_ERROR_LABELS[code ?? ''] ?? (typeof body?.detail === 'string' ? body.detail : '请求失败，请重试。');
  return new AgentRequestError(response.status, code, msg);
}

async function agentRequest<T>(path: string, options?: RequestInit, requireAuth = true): Promise<T> {
  const headers = new Headers(options?.headers);
  if (requireAuth) {
    const token = getAgentToken();
    if (!token) {
      throw new AgentRequestError(401, 'agent_unauthorized', AGENT_ERROR_LABELS.agent_unauthorized);
    }
    headers.set('Authorization', `Bearer ${token}`);
  }
  const response = await fetch(`${AGENT_API_BASE}${path}`, {
    ...options,
    headers,
  });
  if (!response.ok) {
    const err = await parseAgentError(response);
    if (err.status === 401 && requireAuth) {
      clearAgentToken();
    }
    throw err;
  }
  if (response.status === 204) {
    return undefined as unknown as T;
  }
  return response.json();
}

export async function agentLogin(
  accessKey: string,
  deviceLabel = 'web_workbench'
): Promise<{ agent_token: string; expires_at: number }> {
  const res = await agentRequest<{ agent_token: string; expires_at: number }>(
    '/auth/login',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ access_key: accessKey, device_label: deviceLabel }),
    },
    false
  );
  setAgentToken(res.agent_token);
  return res;
}

export async function agentExchangeMagicToken(
  magicToken: string,
  deviceLabel = 'wechat_h5'
): Promise<{
  agent_token: string;
  expires_at: number;
  conversation_id: string;
  ticket_id: string;
}> {
  const res = await agentRequest<{
    agent_token: string;
    expires_at: number;
    conversation_id: string;
    ticket_id: string;
  }>(
    '/auth/exchange',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ magic_token: magicToken, device_label: deviceLabel }),
    },
    false
  );
  setAgentToken(res.agent_token);
  return res;
}

export async function agentLogout(): Promise<void> {
  try {
    await agentRequest<void>('/auth/logout', { method: 'POST' }, true);
  } catch {
    // Ignore logout errors and clear local token.
  } finally {
    clearAgentToken();
  }
}

export async function getAgentPresence(): Promise<AgentPresence> {
  return agentRequest<AgentPresence>('/presence', { method: 'GET' });
}

export async function updateAgentPresence(patch: {
  manual_status?: ManualAgentStatus;
  work_hours_start?: string;
  work_hours_end?: string;
  display_name?: string;
}): Promise<AgentPresence> {
  return agentRequest<AgentPresence>('/presence', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function sendAgentHeartbeat(): Promise<void> {
  await agentRequest<void>('/heartbeat', { method: 'POST' });
}

export async function sendAgentTestNotification(): Promise<{
  ok: boolean;
  provider: string;
  detail: string;
}> {
  return agentRequest<{ ok: boolean; provider: string; detail: string }>('/notify/test', {
    method: 'POST',
  });
}

export async function listAgentTickets(
  status: 'open' | 'pending' | 'active' | 'offline_message' | 'closed' | 'all' = 'open',
  limit = 60
): Promise<AgentTicketListResponse> {
  return agentRequest<AgentTicketListResponse>(
    `/tickets?status=${encodeURIComponent(status)}&limit=${limit}`,
    { method: 'GET' }
  );
}

export async function getAgentConversationDetail(cid: string): Promise<AgentConversationDetail> {
  return agentRequest<AgentConversationDetail>(`/conversations/${cid}`, { method: 'GET' });
}

export async function acceptAgentConversation(
  cid: string,
  greeting?: string
): Promise<{ service_mode: ServiceMode; ticket: HandoffTicket; voice_stopped: boolean }> {
  return agentRequest(`/conversations/${cid}/accept`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(greeting ? { greeting } : {}),
  });
}

export async function sendAgentMessage(
  cid: string,
  payload: {
    client_message_id?: string;
    content?: string;
    images?: ChatImageAttachment[];
  }
): Promise<{ turn_id: string; turn: Turn; duplicate: boolean; ticket: HandoffTicket | null }> {
  return agentRequest(`/conversations/${cid}/messages`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

export async function draftAgentReply(cid: string, hint = ''): Promise<{ draft: string }> {
  return agentRequest<{ draft: string }>(`/conversations/${cid}/draft-reply`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ hint }),
  });
}

export async function saveAgentNote(
  cid: string,
  note: string
): Promise<{ saved: boolean; advisor_note: string }> {
  return agentRequest(`/conversations/${cid}/notes`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ note }),
  });
}

export async function closeAgentHandoff(
  cid: string,
  payload?: { agent_note?: string; closing_message?: string }
): Promise<{ service_mode: ServiceMode; ticket: HandoffTicket | null; closed: boolean }> {
  return agentRequest(`/conversations/${cid}/close`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload ?? {}),
  });
}

export async function openAgentEvents(after: number, signal?: AbortSignal): Promise<Response> {
  const token = getAgentToken();
  if (!token) {
    throw new AgentRequestError(401, 'agent_unauthorized', AGENT_ERROR_LABELS.agent_unauthorized);
  }
  const response = await fetch(`${AGENT_API_BASE}/events?after=${after}`, {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'text/event-stream',
    },
    signal,
  });
  if (!response.ok) {
    throw await parseAgentError(response);
  }
  return response;
}
