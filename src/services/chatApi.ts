import { AIGC_PROXY_HOST } from '@/config';

export const CHAT_API_BASE = `${AIGC_PROXY_HOST}/api/chat/conversations`;
export const CHAT_META_API_BASE = `${AIGC_PROXY_HOST}/api/chat`;

const OWNER_TOKEN_KEY = 'smart_cs_chat_owner_token';
const SIDEBAR_COLLAPSED_KEY = 'smart_cs_sidebar_collapsed';
const SYNC_CHANNEL_NAME = 'smart_cs_chat_history_sync';
const SYNC_STORAGE_KEY = 'smart_cs_chat_history_sync_ping';

export type TitleSource = 'default' | 'fallback' | 'auto' | 'manual';
export type ServiceMode = 'ai' | 'handoff_pending' | 'human_active';
export type AgentOnlineStatus = 'online' | 'busy' | 'offline';
export type TurnResponderType = 'ai' | 'user_only' | 'human' | 'system';

export interface SuggestedAction {
  type: 'transfer_human';
  label: string;
  subtitle?: string;
  agent_status: AgentOnlineStatus;
  reason?: string;
}

export interface HandoffTicket {
  ticket_id: string;
  conversation_id: string;
  owner_id: string;
  status: 'pending' | 'active' | 'resolved' | 'cancelled' | 'offline_message';
  trigger_source: string;
  reason: string;
  summary_snapshot: string;
  contact_info: string;
  agent_note: string;
  notify_count: number;
  last_notified_at?: number | null;
  created_at: number;
  accepted_at?: number | null;
  closed_at?: number | null;
  updated_at: number;
}

export interface PublicAgentStatus {
  status: AgentOnlineStatus;
  display_name: string;
  pending_count: number;
  work_hours: string;
}

export interface ConversationSummary {
  conversation_id: string;
  title: string;
  title_source: TitleSource;
  pinned: boolean;
  last_message_preview: string;
  turn_count: number;
  has_voice: boolean;
  is_generating: boolean;
  service_mode?: ServiceMode;
  active_ticket_id?: string | null;
  unread_for_agent?: number;
  created_at: number;
  updated_at: number;
}

export interface CreateConversationResponse {
  conversation_id: string;
  conversation_token: string;
  title: string;
  title_source: TitleSource;
  pinned: boolean;
  created_at: number;
  updated_at: number;
}

export interface ConversationListResponse {
  items: ConversationSummary[];
  next_cursor: string | null;
  total: number;
}

export interface ChatImageAttachment {
  id: string;
  name: string;
  mime_type: string;
  size: number;
  data_url: string;
}

export interface Turn {
  turn_id: string;
  turn_order?: number;
  input_type: 'text' | 'voice' | 'human_agent';
  responder_type?: TurnResponderType;
  sender_name?: string;
  user_text: string;
  assistant_text: string;
  images?: ChatImageAttachment[];
  suggested_action?: SuggestedAction;
  error?: string;
  route_tier?: 'fast' | 'standard' | 'deep';
  thinking?: boolean;
  status: 'generating' | 'completed' | 'failed' | 'cancelled';
  created_at?: number;
  updated_at?: number;
}

export interface PendingVoice {
  id: string;
  content: string;
}

export interface VoiceSession {
  id: string;
  status: string;
  playback: string;
  welcome_after_turns?: number | null;
  welcome_text?: string;
}

export interface ConversationSnapshot {
  conversation_id?: string;
  title?: string;
  title_source?: TitleSource;
  pinned?: boolean;
  last_message_preview?: string;
  turn_count?: number;
  has_voice?: boolean;
  service_mode?: ServiceMode;
  active_ticket_id?: string | null;
  active_ticket?: HandoffTicket | null;
  agent_display_name?: string;
  agent_status?: AgentOnlineStatus;
  unread_for_agent?: number;
  created_at?: number;
  updated_at?: number;
  turns: Turn[];
  last_event_seq: number;
  active_turn_id: string | null;
  pending_voice: PendingVoice[];
  voice_sessions: VoiceSession[];
}

export interface TurnSubmission {
  content?: string;
  images?: ChatImageAttachment[];
  pending_voice_id?: string;
  replace_turn_id?: string;
}

export type SsePayload = Record<string, unknown>;

export interface HistorySyncMessage {
  type: 'refresh' | 'deleted';
  cid?: string;
  ts: number;
}

const ERROR_MESSAGES: Record<string, string> = {
  rtc_request_failed: '语音服务请求失败，请重试。',
  rtc_app_not_authorized: '当前 RTC 应用没有启动语音助手的权限。',
  rtc_callback_not_configured: '语音回调地址尚未配置。',
  rtc_not_configured: '语音服务尚未配置。',
  turn_busy: '助手正在回复，可以等它完成，或选择打断并发送。',
  turn_changed: '上一条回复状态已变化，请重新发送。',
  conversation_not_found: '该对话不存在或已被删除。',
  invalid_token: '本地会话凭证已失效，已为你重置。',
  invalid_title: '标题不能为空。',
  title_too_long: '标题长度不能超过 60 个字符。',
  human_active_voice_disabled: '人工顾问服务中，暂不支持开启 AI 语音通话。',
  handoff_rate_limited: '发起转人工过于频繁，请稍后再试。',
};

export class ChatRequestError extends Error {
  constructor(readonly status: number, readonly code?: string) {
    super(ERROR_MESSAGES[code ?? ''] ?? '请求失败，请重试。');
  }
}

export function getOwnerToken(): string | null {
  try {
    return window.localStorage.getItem(OWNER_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setOwnerToken(token: string): void {
  try {
    window.localStorage.setItem(OWNER_TOKEN_KEY, token);
  } catch {
    // Ignore storage quota or private mode restrictions.
  }
}

export function clearOwnerToken(): void {
  try {
    window.localStorage.removeItem(OWNER_TOKEN_KEY);
  } catch {
    // Ignore storage errors.
  }
}

export function getSavedSidebarCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1';
  } catch {
    return false;
  }
}

export function saveSidebarCollapsed(collapsed: boolean): void {
  try {
    window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? '1' : '0');
  } catch {
    // Ignore storage errors.
  }
}

async function parseErrorResponse(response: Response): Promise<ChatRequestError> {
  const body = await response.json().catch(() => null);
  const code = typeof body?.detail?.code === 'string' ? body.detail.code : undefined;
  return new ChatRequestError(response.status, code);
}

async function requestJson<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options);
  if (!response.ok) {
    throw await parseErrorResponse(response);
  }
  if (response.status === 204) {
    return undefined as unknown as T;
  }
  return response.json();
}

function buildAuthHeaders(token: string | null, existing?: HeadersInit): Headers {
  const headers = new Headers(existing);
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }
  return headers;
}

export async function listConversations(params?: {
  q?: string;
  limit?: number;
  cursor?: string;
  signal?: AbortSignal;
}): Promise<ConversationListResponse> {
  const token = getOwnerToken();
  if (!token) {
    return { items: [], next_cursor: null, total: 0 };
  }
  const search = new URLSearchParams();
  if (params?.q?.trim()) search.set('q', params.q.trim());
  if (params?.limit) search.set('limit', String(params.limit));
  if (params?.cursor) search.set('cursor', params.cursor);
  const qs = search.toString();
  const url = qs ? `${CHAT_API_BASE}?${qs}` : CHAT_API_BASE;

  try {
    return await requestJson<ConversationListResponse>(url, {
      method: 'GET',
      headers: buildAuthHeaders(token),
      signal: params?.signal,
    });
  } catch (failure) {
    if (failure instanceof ChatRequestError && failure.status === 401) {
      clearOwnerToken();
      return { items: [], next_cursor: null, total: 0 };
    }
    throw failure;
  }
}

export async function createConversation(title?: string): Promise<CreateConversationResponse> {
  const existingToken = getOwnerToken();
  const payload = title ? JSON.stringify({ title }) : undefined;
  const doCreate = async (token: string | null) => {
    const headers = buildAuthHeaders(token);
    if (payload) {
      headers.set('Content-Type', 'application/json');
    }
    return requestJson<CreateConversationResponse>(CHAT_API_BASE, {
      method: 'POST',
      headers,
      body: payload,
    });
  };

  let created: CreateConversationResponse;
  try {
    created = await doCreate(existingToken);
  } catch (failure) {
    // Backend DB reset during dev can invalidate cached owner token; transparently re-issue once.
    if (existingToken && failure instanceof ChatRequestError && failure.status === 401) {
      clearOwnerToken();
      created = await doCreate(null);
    } else {
      throw failure;
    }
  }
  setOwnerToken(created.conversation_token);
  return created;
}

export async function callConversation<T>(
  cid: string,
  path: string,
  options?: RequestInit
): Promise<T> {
  const token = getOwnerToken();
  if (!token) {
    throw new ChatRequestError(401, 'invalid_token');
  }
  return requestJson<T>(`${CHAT_API_BASE}/${cid}${path}`, {
    ...options,
    headers: buildAuthHeaders(token, options?.headers),
  });
}

export async function getConversationSnapshot(
  cid: string,
  signal?: AbortSignal
): Promise<ConversationSnapshot> {
  return callConversation<ConversationSnapshot>(cid, '', { method: 'GET', signal });
}

export async function updateConversation(
  cid: string,
  patch: { title?: string; pinned?: boolean }
): Promise<ConversationSummary> {
  return callConversation<ConversationSummary>(cid, '', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
}

export async function deleteConversation(cid: string): Promise<void> {
  await callConversation<void>(cid, '', { method: 'DELETE' });
}

export async function getPublicAgentStatus(signal?: AbortSignal): Promise<PublicAgentStatus> {
  return requestJson<PublicAgentStatus>(`${CHAT_META_API_BASE}/agent/status`, {
    method: 'GET',
    signal,
  });
}

export interface RequestHandoffResponse {
  ticket: HandoffTicket;
  service_mode: ServiceMode;
  agent_status: AgentOnlineStatus;
  system_turn?: Turn;
  already_active?: boolean;
}

export async function requestConversationHandoff(
  cid: string,
  payload?: { trigger?: string; reason?: string; contact?: string }
): Promise<RequestHandoffResponse> {
  return callConversation<RequestHandoffResponse>(cid, '/handoff', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload ?? {}),
  });
}

export async function cancelConversationHandoff(
  cid: string
): Promise<{ service_mode: ServiceMode; closed: boolean }> {
  return callConversation<{ service_mode: ServiceMode; closed: boolean }>(cid, '/handoff', {
    method: 'DELETE',
  });
}

export async function openConversationEvents(
  cid: string,
  after: number,
  signal?: AbortSignal
): Promise<Response> {
  const token = getOwnerToken();
  if (!token) {
    throw new ChatRequestError(401, 'invalid_token');
  }
  const response = await fetch(`${CHAT_API_BASE}/${cid}/events?after=${after}`, {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'text/event-stream',
    },
    signal,
  });
  if (!response.ok) {
    throw await parseErrorResponse(response);
  }
  return response;
}

export function broadcastHistorySync(event: Omit<HistorySyncMessage, 'ts'>): void {
  const message: HistorySyncMessage = { ...event, ts: Date.now() };
  try {
    if (typeof BroadcastChannel !== 'undefined') {
      const channel = new BroadcastChannel(SYNC_CHANNEL_NAME);
      channel.postMessage(message);
      channel.close();
      return;
    }
  } catch {
    // Fallback to localStorage ping below.
  }
  try {
    window.localStorage.setItem(SYNC_STORAGE_KEY, JSON.stringify(message));
  } catch {
    // Ignore storage errors.
  }
}

export function subscribeHistorySync(handler: (event: HistorySyncMessage) => void): () => void {
  let channel: BroadcastChannel | null = null;
  if (typeof BroadcastChannel !== 'undefined') {
    try {
      channel = new BroadcastChannel(SYNC_CHANNEL_NAME);
      channel.onmessage = (ev: MessageEvent<HistorySyncMessage>) => {
        if (ev.data && typeof ev.data.type === 'string') {
          handler(ev.data);
        }
      };
    } catch {
      channel = null;
    }
  }

  const onStorage = (ev: StorageEvent) => {
    if (ev.key !== SYNC_STORAGE_KEY || !ev.newValue) return;
    try {
      const parsed = JSON.parse(ev.newValue) as HistorySyncMessage;
      if (parsed && typeof parsed.type === 'string') {
        handler(parsed);
      }
    } catch {
      // Ignore malformed payload.
    }
  };
  window.addEventListener('storage', onStorage);

  return () => {
    window.removeEventListener('storage', onStorage);
    if (channel) {
      channel.close();
    }
  };
}
