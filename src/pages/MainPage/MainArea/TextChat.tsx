import {
  ChangeEvent,
  ClipboardEvent,
  DragEvent,
  Fragment,
  FormEvent,
  KeyboardEvent,
  MutableRefObject,
  ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { v4 as uuid } from 'uuid';
import { Input, Modal, Tooltip } from '@arco-design/web-react';
import {
  IconArrowDown,
  IconArrowRight,
  IconArrowUp,
  IconBook,
  IconCheck,
  IconClose,
  IconCompass,
  IconCopy,
  IconCustomerService,
  IconExclamationCircle,
  IconImage,
  IconMenu,
  IconMenuUnfold,
  IconPhone,
  IconPlus,
  IconRefresh,
  IconTag,
  IconVoice,
} from '@arco-design/web-react/icon';
import BrandMark from '@/components/BrandMark';
import RichMessageText from '@/components/RichMessageText';
import UserAvatar from '@/components/UserAvatar';
import {
  callConversation,
  cancelConversationHandoff,
  ChatImageAttachment,
  ChatRequestError,
  ConversationSnapshot,
  ConversationSummary,
  createConversation,
  getConversationSnapshot,
  getPublicAgentStatus,
  HandoffTicket,
  openConversationEvents,
  PendingVoice,
  PublicAgentStatus,
  requestConversationHandoff,
  ServiceMode,
  SsePayload,
  SuggestedAction,
  Turn,
  TurnSubmission,
  VoiceSession,
} from '@/services/chatApi';
import {
  formatClockTime,
  formatDividerTime,
  getTimeGreeting,
  shouldShowTimeDivider,
} from '@/utils/formatTime';
import useChatVoice from './useChatVoice';
import useVoiceTextSync from './useVoiceTextSync';
import { turnSyncKey, welcomeSyncKey } from './voiceTextSync';
import VoiceIsland, { VoiceVisualTone } from './VoiceIsland';
import style from './TextChat.module.less';

export interface VoiceGuardHandle {
  isActive: () => boolean;
  stop: () => Promise<void>;
}

export interface TextChatProps {
  activeCid: string | null;
  activeTitle?: string;
  initialDraft?: string;
  sidebarCollapsed: boolean;
  isMobile: boolean;
  focusSignal: number;
  voiceGuardRef: MutableRefObject<VoiceGuardHandle | null>;
  onToggleSidebar: () => void;
  onNewChat: () => void;
  onDraftChange: (cid: string | null, text: string) => void;
  onConversationCreated: (summary: ConversationSummary) => void;
  onConversationUpdated: (summary: ConversationSummary) => void;
  onConversationMissing: (cid: string) => void;
}

interface StarterCard {
  label: string;
  prompt: string;
  icon: ReactNode;
}

const MAX_UPLOAD_IMAGES = 4;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

const STARTER_CARDS: StarterCard[] = [
  {
    label: '全类目商品',
    prompt: '暴龙商城目前有哪些核心品类，各品类大概什么价位？',
    icon: <IconBook />,
  },
  {
    label: '选品与送礼',
    prompt: '预算 500 元左右想挑实用礼物，数码 3C 或家居小家电怎么选？',
    icon: <IconCompass />,
  },
  {
    label: '优惠与售后',
    prompt: '满减和新人优惠券怎么叠加？衣服尺码不合或快递破损怎么退换？',
    icon: <IconTag />,
  },
];

const empty: ConversationSnapshot = {
  turns: [],
  last_event_seq: 0,
  active_turn_id: null,
  pending_voice: [],
  voice_sessions: [],
};

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        resolve(reader.result);
      } else {
        reject(new Error('读取图片失败'));
      }
    };
    reader.onerror = () => reject(new Error('读取图片失败'));
    reader.readAsDataURL(file);
  });
}

function upsertById<T extends { id: string }>(items: T[], nextItem: T): T[] {
  const index = items.findIndex((item) => item.id === nextItem.id);
  if (index === -1) return [...items, nextItem];
  const copy = items.slice();
  copy[index] = nextItem;
  return copy;
}

function upsertTurn(turns: Turn[], nextTurn: Turn): Turn[] {
  const index = turns.findIndex((item) => item.turn_id === nextTurn.turn_id);
  if (index === -1) return [...turns, nextTurn];
  const copy = turns.slice();
  copy[index] = nextTurn;
  return copy;
}

function parseSseFrame(rawBlock: string): { event: string; data: string } | null {
  let event = 'message';
  const dataLines: string[] = [];
  rawBlock.split(/\r?\n/).forEach((line) => {
    if (!line || line.startsWith(':')) return;
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'event') event = value;
    else if (field === 'data') dataLines.push(value);
  });
  if (!dataLines.length) return null;
  return { event, data: dataLines.join('\n') };
}

function applyChatEvent(
  current: ConversationSnapshot,
  eventName: string,
  data: SsePayload
): ConversationSnapshot | null {
  const seq = typeof data.event_seq === 'number' ? data.event_seq : null;
  if (seq === null || seq <= current.last_event_seq) return current;
  if (seq > current.last_event_seq + 1) return null;

  if (eventName === 'conversation.updated') {
    const conv = data.conversation as Partial<ConversationSummary> | undefined;
    return {
      ...current,
      last_event_seq: seq,
      ...(conv?.title ? { title: conv.title } : {}),
      ...(conv?.title_source ? { title_source: conv.title_source } : {}),
      ...(typeof conv?.pinned === 'boolean' ? { pinned: conv.pinned } : {}),
    };
  }

  if (eventName === 'turn.accepted') {
    const turn = data.turn as Turn | undefined;
    if (!turn) return null;
    const pendingId = typeof data.pending_voice_id === 'string' ? data.pending_voice_id : null;
    return {
      ...current,
      last_event_seq: seq,
      active_turn_id: turn.status === 'generating' ? turn.turn_id : current.active_turn_id,
      turns: upsertTurn(current.turns, turn),
      pending_voice: pendingId
        ? current.pending_voice.filter((item) => item.id !== pendingId)
        : current.pending_voice,
    };
  }

  if (eventName === 'human.message' || eventName === 'handoff.timeout_hint') {
    const turn = data.turn as Turn | undefined;
    if (!turn) return { ...current, last_event_seq: seq };
    return {
      ...current,
      last_event_seq: seq,
      turns: upsertTurn(current.turns, turn),
    };
  }

  if (
    eventName === 'handoff.requested' ||
    eventName === 'handoff.accepted' ||
    eventName === 'handoff.closed'
  ) {
    const nextMode =
      data.service_mode === 'ai' ||
      data.service_mode === 'handoff_pending' ||
      data.service_mode === 'human_active'
        ? (data.service_mode as ServiceMode)
        : current.service_mode ?? 'ai';
    const nextTicket =
      eventName === 'handoff.closed'
        ? null
        : (data.ticket as HandoffTicket | undefined) ?? current.active_ticket ?? null;
    const sysTurn = (data.system_turn ?? data.turn) as Turn | undefined;
    return {
      ...current,
      last_event_seq: seq,
      service_mode: nextMode,
      active_ticket_id: nextTicket ? nextTicket.ticket_id : null,
      active_ticket: nextTicket,
      turns: sysTurn ? upsertTurn(current.turns, sysTurn) : current.turns,
    };
  }

  if (eventName === 'answer.delta') {
    const turnId = typeof data.turn_id === 'string' ? data.turn_id : '';
    const text = typeof data.text === 'string' ? data.text : '';
    const index = current.turns.findIndex((item) => item.turn_id === turnId);
    if (index === -1) return null;
    const turns = current.turns.slice();
    turns[index] = {
      ...turns[index],
      assistant_text: `${turns[index].assistant_text}${text}`,
    };
    return { ...current, last_event_seq: seq, turns };
  }

  if (eventName === 'turn.route') {
    const turnId = typeof data.turn_id === 'string' ? data.turn_id : '';
    const index = current.turns.findIndex((item) => item.turn_id === turnId);
    if (index === -1) return null;
    const turns = current.turns.slice();
    const routeTier =
      data.route_tier === 'fast' || data.route_tier === 'standard' || data.route_tier === 'deep'
        ? data.route_tier
        : undefined;
    turns[index] = {
      ...turns[index],
      ...(routeTier ? { route_tier: routeTier } : {}),
      ...(typeof data.thinking === 'boolean' ? { thinking: data.thinking } : {}),
    };
    return { ...current, last_event_seq: seq, turns };
  }

  if (
    eventName === 'turn.completed' ||
    eventName === 'turn.failed' ||
    eventName === 'turn.cancelled'
  ) {
    const turnId = typeof data.turn_id === 'string' ? data.turn_id : '';
    const status = eventName.slice('turn.'.length) as Turn['status'];
    const index = current.turns.findIndex((item) => item.turn_id === turnId);
    if (index === -1) return null;
    const turns = current.turns.slice();
    const errorCode = typeof data.error === 'string' && data.error ? data.error : undefined;
    const suggestedAction = data.suggested_action as SuggestedAction | undefined;
    turns[index] = {
      ...turns[index],
      status,
      ...(errorCode ? { error: errorCode } : {}),
      ...(suggestedAction ? { suggested_action: suggestedAction } : {}),
    };
    return {
      ...current,
      last_event_seq: seq,
      active_turn_id: current.active_turn_id === turnId ? null : current.active_turn_id,
      turns,
    };
  }

  if (eventName === 'voice.input_pending') {
    const draft = data.draft as PendingVoice | undefined;
    if (!draft) return null;
    return {
      ...current,
      last_event_seq: seq,
      pending_voice: upsertById(current.pending_voice, draft),
    };
  }

  if (eventName === 'voice.input_removed') {
    const pendingId = typeof data.pending_voice_id === 'string' ? data.pending_voice_id : '';
    return {
      ...current,
      last_event_seq: seq,
      pending_voice: current.pending_voice.filter((item) => item.id !== pendingId),
    };
  }

  if (eventName === 'voice.session' || eventName === 'voice.state') {
    const voiceSession = data.voice as VoiceSession | undefined;
    if (!voiceSession) return null;
    return {
      ...current,
      last_event_seq: seq,
      voice_sessions: upsertById(current.voice_sessions, voiceSession),
    };
  }

  return { ...current, last_event_seq: seq };
}

function extractSummaryFromSnapshot(snapshot: ConversationSnapshot): ConversationSummary | null {
  if (!snapshot.conversation_id || !snapshot.title) return null;
  return {
    conversation_id: snapshot.conversation_id,
    title: snapshot.title,
    title_source: snapshot.title_source ?? 'default',
    pinned: Boolean(snapshot.pinned),
    last_message_preview: snapshot.last_message_preview ?? '',
    turn_count: snapshot.turn_count ?? snapshot.turns.length,
    has_voice: Boolean(snapshot.has_voice),
    is_generating: snapshot.active_turn_id !== null,
    created_at: snapshot.created_at ?? Date.now(),
    updated_at: snapshot.updated_at ?? Date.now(),
  };
}

function TextChat({
  activeCid,
  activeTitle,
  initialDraft = '',
  sidebarCollapsed,
  isMobile,
  focusSignal,
  voiceGuardRef,
  onToggleSidebar,
  onNewChat,
  onDraftChange,
  onConversationCreated,
  onConversationUpdated,
  onConversationMissing,
}: TextChatProps) {
  const activeCidRef = useRef<string | null>(activeCid);
  const justCreatedCidRef = useRef<string | null>(null);
  const creatingRef = useRef<Promise<string> | null>(null);
  const switchEpochRef = useRef(0);
  const prevCidRef = useRef<string | null>(activeCid);

  const [view, setView] = useState<ConversationSnapshot>(empty);
  const [loadingSnapshot, setLoadingSnapshot] = useState(Boolean(activeCid));
  const scrollArea = useRef<HTMLDivElement>(null);
  const stickToBottomRef = useRef(true);
  const [isScrolled, setIsScrolled] = useState(false);
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  const inputRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const latestSeq = useRef(0);
  const inFlight = useRef(false);
  const composing = useRef(false);
  const retry = useRef<{ cid: string; body: string; id: string }>();
  const [draft, setDraft] = useState(initialDraft);
  const draftRef = useRef(initialDraft);
  const [pendingImages, setPendingImages] = useState<ChatImageAttachment[]>([]);
  const [localImagesByTurn, setLocalImagesByTurn] = useState<Record<string, ChatImageAttachment[]>>(
    {}
  );
  const [previewImage, setPreviewImage] = useState<ChatImageAttachment | null>(null);
  const [isDraggingImage, setIsDraggingImage] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const [syncLost, setSyncLost] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const [agentStatusInfo, setAgentStatusInfo] = useState<PublicAgentStatus | null>(null);
  const [handoffBusy, setHandoffBusy] = useState(false);
  const [offlineModalOpen, setOfflineModalOpen] = useState(false);
  const [offlineContact, setOfflineContact] = useState('');
  const [offlineReason, setOfflineReason] = useState('');

  const greeting = useMemo(() => getTimeGreeting(), []);

  // 轮询公开人工顾问实时在线状态（30 秒刷新一次）
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const loadStatus = () => {
      getPublicAgentStatus(controller.signal)
        .then((info) => {
          if (active) setAgentStatusInfo(info);
        })
        .catch(() => undefined);
    };
    loadStatus();
    const timer = window.setInterval(loadStatus, 30000);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(timer);
    };
  }, []);

  const onCreatedRef = useRef(onConversationCreated);
  const onUpdatedRef = useRef(onConversationUpdated);
  const onMissingRef = useRef(onConversationMissing);
  const onDraftChangeRef = useRef(onDraftChange);
  onCreatedRef.current = onConversationCreated;
  onUpdatedRef.current = onConversationUpdated;
  onMissingRef.current = onConversationMissing;
  onDraftChangeRef.current = onDraftChange;

  useEffect(() => {
    draftRef.current = draft;
    const el = inputRef.current;
    if (el) {
      el.style.height = 'auto';
      el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
    }
  }, [draft]);

  useEffect(() => {
    if (focusSignal > 0) {
      inputRef.current?.focus();
    }
  }, [focusSignal]);

  useEffect(() => {
    if (!previewImage) return undefined;
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        setPreviewImage(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [previewImage]);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  // Keep per-conversation drafts when switching between conversations or new-chat mode.
  useEffect(() => {
    if (prevCidRef.current !== activeCid) {
      const previousCid = prevCidRef.current;
      const isJustCreated = justCreatedCidRef.current === activeCid && previousCid === null;
      if (!isJustCreated) {
        onDraftChangeRef.current(previousCid, draftRef.current);
        setDraft(initialDraft);
        draftRef.current = initialDraft;
        setPendingImages([]);
      } else {
        onDraftChangeRef.current(null, '');
      }
      prevCidRef.current = activeCid;
    }
  }, [activeCid, initialDraft]);

  const handleCopyText = useCallback((id: string, text: string) => {
    if (!text) return;
    navigator.clipboard
      ?.writeText(text)
      .then(() => {
        setCopiedId(id);
        if (copyTimerRef.current) {
          window.clearTimeout(copyTimerRef.current);
        }
        copyTimerRef.current = window.setTimeout(() => {
          setCopiedId((current) => (current === id ? null : current));
        }, 1800);
      })
      .catch(() => undefined);
  }, []);

  const addImageFiles = useCallback(
    async (files: File[]) => {
      if (!files.length) return;
      const imageFiles = files.filter((file) => file.type.startsWith('image/'));
      if (!imageFiles.length) {
        setError('仅支持上传图片格式（PNG、JPG、WEBP、GIF）。');
        return;
      }

      const remainingSlots = MAX_UPLOAD_IMAGES - pendingImages.length;
      if (remainingSlots <= 0) {
        setError(`单条消息最多上传 ${MAX_UPLOAD_IMAGES} 张图片。`);
        return;
      }

      const selected = imageFiles.slice(0, remainingSlots);
      if (imageFiles.length > remainingSlots) {
        setError(
          `单条消息最多上传 ${MAX_UPLOAD_IMAGES} 张图片，已自动截取前 ${remainingSlots} 张。`
        );
      } else {
        setError('');
      }

      const oversized = selected.find((file) => file.size > MAX_IMAGE_BYTES);
      if (oversized) {
        setError(`图片「${oversized.name}」超过 10MB 限制，请压缩后再试。`);
        return;
      }

      try {
        const encoded = await Promise.all(
          selected.map(async (file): Promise<ChatImageAttachment> => {
            const dataUrl = await readFileAsDataUrl(file);
            return {
              id: uuid(),
              name: file.name || 'image.png',
              mime_type: file.type || 'image/png',
              size: file.size,
              data_url: dataUrl,
            };
          })
        );
        setPendingImages((prev) => [...prev, ...encoded].slice(0, MAX_UPLOAD_IMAGES));
      } catch {
        setError('读取图片失败，请重新选择。');
      }
    },
    [pendingImages.length]
  );

  const handleFileInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    const fileList = event.target.files ? Array.from(event.target.files) : [];
    event.target.value = '';
    if (fileList.length) {
      void addImageFiles(fileList);
    }
  };

  const handlePaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = event.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      if (item.kind === 'file' && item.type.startsWith('image/')) {
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    }
    if (files.length) {
      event.preventDefault();
      void addImageFiles(files);
    }
  };

  const handleDragOver = (event: DragEvent<HTMLElement>) => {
    if (event.dataTransfer?.types?.includes('Files')) {
      event.preventDefault();
      setIsDraggingImage(true);
    }
  };

  const handleDragLeave = (event: DragEvent<HTMLElement>) => {
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
      setIsDraggingImage(false);
    }
  };

  const handleDrop = (event: DragEvent<HTMLElement>) => {
    event.preventDefault();
    setIsDraggingImage(false);
    const files = event.dataTransfer?.files ? Array.from(event.dataTransfer.files) : [];
    if (files.length) {
      void addImageFiles(files);
    }
  };

  const removePendingImage = (imageId: string) => {
    setPendingImages((prev) => prev.filter((item) => item.id !== imageId));
  };

  const ensureConversation = useCallback(async (): Promise<string> => {
    if (activeCidRef.current) return activeCidRef.current;
    if (!creatingRef.current) {
      creatingRef.current = createConversation()
        .then((created) => {
          justCreatedCidRef.current = created.conversation_id;
          activeCidRef.current = created.conversation_id;
          latestSeq.current = 0;
          onCreatedRef.current({
            conversation_id: created.conversation_id,
            title: created.title,
            title_source: created.title_source,
            pinned: created.pinned,
            last_message_preview: '',
            turn_count: 0,
            has_voice: false,
            is_generating: false,
            created_at: created.created_at,
            updated_at: created.updated_at,
          });
          return created.conversation_id;
        })
        .finally(() => {
          creatingRef.current = null;
        });
    }
    return creatingRef.current;
  }, []);

  const call = useCallback(
    async <T,>(path: string, options?: RequestInit): Promise<T> => {
      const cid = await ensureConversation();
      return callConversation<T>(cid, path, options);
    },
    [ensureConversation]
  );

  const refresh = useCallback(
    async (
      signal?: AbortSignal,
      targetCid?: string,
      forceReset = false
    ): Promise<ConversationSnapshot | undefined> => {
      const cid = targetCid ?? activeCidRef.current;
      if (!cid) return undefined;
      const epoch = switchEpochRef.current;
      const snapshot = await getConversationSnapshot(cid, signal);
      if (signal?.aborted || activeCidRef.current !== cid || switchEpochRef.current !== epoch) {
        return undefined;
      }
      if (forceReset || snapshot.last_event_seq >= latestSeq.current) {
        latestSeq.current = snapshot.last_event_seq;
      }
      setView((current) =>
        forceReset || snapshot.last_event_seq >= current.last_event_seq ? snapshot : current
      );
      setLoadingSnapshot(false);
      setSyncLost(false);
      const summary = extractSummaryFromSnapshot(snapshot);
      if (summary) {
        onUpdatedRef.current(summary);
      }
      return snapshot;
    },
    []
  );

  const sync = useVoiceTextSync(activeCid, view);
  const voice = useChatVoice(call, refresh, setError, sync.callbacks);

  // 人工顾问接入后，若本地仍有活跃 AI 语音会话则自动平滑挂断
  useEffect(() => {
    if (view.service_mode === 'human_active' && voice.status !== 'idle') {
      void voice.stop();
    }
  }, [view.service_mode, voice.status, voice.stop]);

  useEffect(() => {
    voiceGuardRef.current = {
      isActive: () => voice.status !== 'idle',
      stop: voice.stop,
    };
    return () => {
      voiceGuardRef.current = null;
    };
  }, [voice.status, voice.stop, voiceGuardRef]);

  useEffect(() => {
    const isJustCreated = activeCid !== null && justCreatedCidRef.current === activeCid;
    justCreatedCidRef.current = null;
    activeCidRef.current = activeCid;
    switchEpochRef.current += 1;
    stickToBottomRef.current = true;
    setIsScrolled(false);
    setShowScrollBottom(false);

    if (!isJustCreated) {
      latestSeq.current = 0;
      retry.current = undefined;
      setView(empty);
      setError('');
      setSyncLost(false);
      setLoadingSnapshot(Boolean(activeCid));
    }

    if (!activeCid) {
      return undefined;
    }

    const targetCid = activeCid;
    const epoch = switchEpochRef.current;
    const controller = new AbortController();
    let expired = false;

    const wait = (ms: number) =>
      new Promise<void>((resolve) => {
        const timerId = window.setTimeout(resolve, ms);
        controller.signal.addEventListener(
          'abort',
          () => {
            window.clearTimeout(timerId);
            resolve();
          },
          { once: true }
        );
      });

    async function subscribe() {
      /* eslint-disable no-await-in-loop */
      let forceResetSeq = false;
      while (!controller.signal.aborted && !expired) {
        if (activeCidRef.current !== targetCid || switchEpochRef.current !== epoch) return;
        try {
          const snapshot = await refresh(controller.signal, targetCid, forceResetSeq);
          if (controller.signal.aborted || !snapshot) return;
          let cursor = forceResetSeq
            ? snapshot.last_event_seq
            : Math.max(snapshot.last_event_seq, latestSeq.current);
          forceResetSeq = false;
          const response = await openConversationEvents(targetCid, cursor, controller.signal);
          if (!response.body) {
            throw new Error('SSE response stream is unavailable');
          }
          setSyncLost(false);
          const reader = response.body.getReader();
          const decoder = new TextDecoder();
          let buffer = '';
          let needsSnapshot = false;

          try {
            while (!controller.signal.aborted && !expired && !needsSnapshot) {
              const { value, done } = await reader.read();
              if (done) break;
              buffer += decoder.decode(value, { stream: true });
              const blocks = buffer.split(/\r?\n\r?\n/);
              buffer = blocks.pop() ?? '';
              for (const block of blocks) {
                const parsed = parseSseFrame(block);
                if (!parsed) continue;
                if (parsed.event === 'conversation_not_found') {
                  expired = true;
                  onMissingRef.current(targetCid);
                  break;
                }
                if (parsed.event === 'snapshot_required') {
                  forceResetSeq = true;
                  needsSnapshot = true;
                  break;
                }
                let payload: SsePayload;
                try {
                  payload = JSON.parse(parsed.data) as SsePayload;
                } catch {
                  continue;
                }
                if (
                  payload.conversation &&
                  typeof (payload.conversation as ConversationSummary).conversation_id === 'string'
                ) {
                  onUpdatedRef.current(payload.conversation as ConversationSummary);
                }
                const seq = typeof payload.event_seq === 'number' ? payload.event_seq : null;
                if (seq !== null) {
                  if (seq > latestSeq.current + 1) {
                    needsSnapshot = true;
                    break;
                  }
                  if (seq > cursor) cursor = seq;
                  if (seq > latestSeq.current) latestSeq.current = seq;
                }
                setView((current) => {
                  const next = applyChatEvent(current, parsed.event, payload);
                  if (next === null) {
                    void refresh(controller.signal, targetCid).catch(() => undefined);
                    return current;
                  }
                  return next;
                });
              }
            }
          } finally {
            await reader.cancel().catch(() => undefined);
          }
          if (!needsSnapshot && !expired && !controller.signal.aborted) {
            await wait(500);
          }
        } catch (failure) {
          if (controller.signal.aborted) return;
          if (failure instanceof ChatRequestError) {
            if (failure.code === 'conversation_not_found' || failure.status === 401) {
              expired = true;
              setLoadingSnapshot(false);
              onMissingRef.current(targetCid);
              return;
            }
            if (failure.code === 'snapshot_required') {
              forceResetSeq = true;
              await wait(200);
              continue;
            }
          }
          setLoadingSnapshot(false);
          setSyncLost(true);
          await wait(1000);
        }
      }
      /* eslint-enable no-await-in-loop */
    }

    void subscribe();
    return () => {
      controller.abort();
    };
  }, [activeCid, refresh]);

  const scrollToBottom = useCallback((smooth = false) => {
    const list = scrollArea.current;
    if (!list) return;
    stickToBottomRef.current = true;
    setShowScrollBottom(false);
    if (smooth) {
      list.scrollTo({ top: list.scrollHeight, behavior: 'smooth' });
    } else {
      list.scrollTop = list.scrollHeight;
    }
  }, []);

  const handleRequestHandoff = useCallback(
    async (trigger: 'user_button' | 'ai_card', reason = '', contact = '') => {
      if (handoffBusy) return;
      const effectiveStatus = view.agent_status ?? agentStatusInfo?.status ?? 'online';
      if (trigger === 'user_button' && effectiveStatus === 'offline' && !contact && !offlineModalOpen) {
        setOfflineReason(reason);
        setOfflineModalOpen(true);
        return;
      }
      setHandoffBusy(true);
      setError('');
      try {
        const cid = await ensureConversation();
        await requestConversationHandoff(cid, { trigger, reason, contact });
        setOfflineModalOpen(false);
        setOfflineContact('');
        setOfflineReason('');
        await refresh(undefined, cid);
        scrollToBottom(true);
      } catch (failure) {
        setError(failure instanceof ChatRequestError ? failure.message : '转接人工顾问失败，请重试。');
      } finally {
        setHandoffBusy(false);
      }
    },
    [
      agentStatusInfo?.status,
      ensureConversation,
      handoffBusy,
      offlineModalOpen,
      refresh,
      scrollToBottom,
      view.agent_status,
    ]
  );

  const handleCancelHandoff = useCallback(async () => {
    const cid = activeCidRef.current;
    if (!cid || handoffBusy) return;
    setHandoffBusy(true);
    setError('');
    try {
      await cancelConversationHandoff(cid);
      await refresh(undefined, cid);
    } catch (failure) {
      setError(failure instanceof ChatRequestError ? failure.message : '切回智能助手失败，请重试。');
    } finally {
      setHandoffBusy(false);
    }
  }, [handoffBusy, refresh]);

  const handleHistoryScroll = useCallback(() => {
    const list = scrollArea.current;
    if (!list) return;
    const nextScrolled = list.scrollTop > 8;
    const distanceFromBottom = list.scrollHeight - list.scrollTop - list.clientHeight;
    const nearBottom = distanceFromBottom <= 96;
    const shouldShowBtn = distanceFromBottom > 140;

    stickToBottomRef.current = nearBottom;
    setIsScrolled((prev) => (prev === nextScrolled ? prev : nextScrolled));
    setShowScrollBottom((prev) => (prev === shouldShowBtn ? prev : shouldShowBtn));
  }, []);

  useEffect(() => {
    if (!stickToBottomRef.current) return;
    const list = scrollArea.current;
    if (list) list.scrollTop = list.scrollHeight;
  }, [view.last_event_seq, voice.transcript, activeCid, sync.renderTick]);

  async function send(input: TurnSubmission) {
    if (inFlight.current) return;
    inFlight.current = true;
    stickToBottomRef.current = true;
    setSending(true);
    setError('');
    let targetCid: string | null = activeCidRef.current;
    try {
      targetCid = await ensureConversation();
      const body = JSON.stringify(input);
      const id =
        retry.current && retry.current.cid === targetCid && retry.current.body === body
          ? retry.current.id
          : uuid();
      retry.current = { cid: targetCid, body, id };

      const result = await callConversation<{ turn_id?: string }>(targetCid, '/turns', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...input, client_message_id: id }),
      });
      retry.current = undefined;
      if (result?.turn_id && input.images?.length) {
        const attached = input.images;
        setLocalImagesByTurn((prev) => ({
          ...prev,
          [result.turn_id as string]: attached,
        }));
      }
      if (input.content !== undefined || input.images?.length) {
        if (activeCidRef.current === targetCid) {
          setDraft((current) => (current.trim() === (input.content ?? '') ? '' : current));
          if (input.images?.length) {
            setPendingImages([]);
          }
        }
        onDraftChangeRef.current(targetCid, '');
      }
      await refresh(undefined, targetCid);
      scrollToBottom(false);
    } catch (failure) {
      if (activeCidRef.current === targetCid) {
        setError(failure instanceof ChatRequestError ? failure.message : '连接失败，请重试。');
      }
    } finally {
      inFlight.current = false;
      setSending(false);
    }
  }

  const canSendComposer = Boolean(draft.trim() || pendingImages.length > 0);

  const buildComposerSubmission = (replaceTurnId?: string): TurnSubmission => {
    const trimmed = draft.trim();
    const images = pendingImages.length > 0 ? pendingImages.slice() : undefined;
    const fallbackContent =
      images && !trimmed
        ? images.length === 1
          ? '请帮我看看这张图片'
          : `请帮我看看这 ${images.length} 张图片`
        : trimmed;
    return {
      content: fallbackContent,
      ...(images ? { images } : {}),
      ...(replaceTurnId ? { replace_turn_id: replaceTurnId } : {}),
    };
  };

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (canSendComposer && !composing.current && !view.active_turn_id) {
      void send(buildComposerSubmission());
    }
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter') return;
    if (event.shiftKey) return;
    if (event.nativeEvent.isComposing || event.keyCode === 229 || composing.current) {
      event.preventDefault();
      return;
    }
    event.preventDefault();
    if (canSendComposer && !view.active_turn_id && !sending) {
      void send(buildComposerSubmission());
    }
  }

  const serverPlayback = view.voice_sessions.find((item) => item.status === 'active')?.playback;
  const playback = voice.clientPlayback !== 'idle' ? voice.clientPlayback : serverPlayback;
  const voiceConnected = voice.status === 'active' || voice.status === 'reconnecting';
  const microphoneOn = voiceConnected && !voice.muted;
  const liveWelcomeSync = voice.activeSessionId ? sync.getWelcomeView(voice.activeSessionId) : null;
  const baseWelcomes = view.voice_sessions.filter(
    (item) =>
      item.welcome_after_turns !== null &&
      item.welcome_after_turns !== undefined &&
      item.welcome_text
  );
  const rawWelcomes: VoiceSession[] =
    voice.activeSessionId &&
    voice.activeWelcomeText &&
    !baseWelcomes.some((item) => item.id === voice.activeSessionId)
      ? [
          ...baseWelcomes,
          {
            id: voice.activeSessionId,
            status: 'active',
            playback: playback ?? 'idle',
            welcome_after_turns: view.turns.length,
            welcome_text: voice.activeWelcomeText,
          },
        ]
      : baseWelcomes;

  const latestWelcomeBySlot = new Map<number, VoiceSession>();
  rawWelcomes.forEach((item) => {
    const slot = item.welcome_after_turns;
    if (slot === null || slot === undefined) return;
    const existing = latestWelcomeBySlot.get(slot);
    if (!existing || item.id === voice.activeSessionId || existing.id !== voice.activeSessionId) {
      latestWelcomeBySlot.set(slot, item);
    }
  });
  const welcomes = Array.from(latestWelcomeBySlot.values());
  const visibleWelcomes = welcomes.filter((item) => {
    const syncView = sync.getWelcomeView(item.id);
    if (!syncView) return true;
    if (syncView.status === 'waiting_audio') return false;
    if (syncView.status === 'syncing' && !syncView.text) return false;
    return true;
  });

  const renderWelcome = (index: number) =>
    visibleWelcomes
      .filter((item) => item.welcome_after_turns === index)
      .map((item) => {
        const key = welcomeSyncKey(item.id);
        const syncView = sync.getWelcomeView(item.id);
        const expanded = sync.isExpanded(key);
        const isSyncing = syncView?.status === 'syncing';
        const isInterrupted = syncView?.status === 'interrupted';
        const displayedWelcome =
          !syncView || syncView.status === 'settled' || expanded
            ? item.welcome_text
            : syncView.text;
        if (!displayedWelcome) return null;
        return (
          <Fragment key={item.id}>
            <div className={style.sessionDivider} aria-hidden="true">
              <span className={style.sessionDividerLine} />
              <span className={style.sessionDividerChip}>
                <IconVoice className={style.sessionDividerIcon} />
                <span>语音通话已接通</span>
              </span>
              <span className={style.sessionDividerLine} />
            </div>
            <div className={style.turn}>
              <div className={style.assistantRow}>
                <BrandMark size={34} variant="soft" className={style.assistantAvatar} />
                <div className={style.assistantCol}>
                  <div className={style.speakerRow}>
                    <span className={style.assistantName}>产品客服助手</span>
                    <span className={style.voiceChannelTag}>语音通话</span>
                  </div>
                  <div className={style.answer}>
                    <RichMessageText
                      text={displayedWelcome}
                      trailing={
                        isSyncing ? (
                          <span className={style.syncCursor} aria-hidden="true" />
                        ) : undefined
                      }
                    />
                  </div>
                  <div className={style.messageFooter}>
                    {!isSyncing && (
                      <button
                        type="button"
                        className={style.copyBtn}
                        onClick={() => handleCopyText(key, item.welcome_text || displayedWelcome)}
                      >
                        {copiedId === key ? <IconCheck /> : <IconCopy />}
                        <span>{copiedId === key ? '已复制' : '复制'}</span>
                      </button>
                    )}
                    {isInterrupted && !expanded && syncView.hasHiddenTail && (
                      <div className={style.syncMeta}>
                        <span className={style.metaNote}>播报已打断</span>
                        <button
                          type="button"
                          className={style.expandBtn}
                          onClick={() => sync.expand(key)}
                        >
                          展开完整文字
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </Fragment>
        );
      });

  const lastTurn = view.turns.at(-1);
  const canonicalText = lastTurn?.input_type === 'voice' ? lastTurn.user_text : '';
  const showTranscript =
    microphoneOn &&
    voice.transcript &&
    !canonicalText.includes(voice.transcript) &&
    !view.pending_voice.some((item) => item.content.includes(voice.transcript));

  let voiceLabel = '语音未连接';
  let voiceVisualTone: VoiceVisualTone = 'connecting';
  if (voice.status === 'connecting') {
    voiceLabel = '正在连接语音…';
    voiceVisualTone = 'connecting';
  } else if (voice.status === 'closing') {
    voiceLabel = '正在结束语音…';
    voiceVisualTone = 'connecting';
  } else if (voice.status === 'stopFailed') {
    voiceLabel = '等待确认语音已结束';
    voiceVisualTone = 'error';
  } else if (voice.status === 'reconnecting') {
    voiceLabel = '语音重连中…';
    voiceVisualTone = 'connecting';
  } else if (voiceConnected) {
    if (playback === 'error') {
      voiceLabel = '语音服务发生错误';
      voiceVisualTone = 'error';
    } else if (
      liveWelcomeSync &&
      (liveWelcomeSync.status === 'waiting_audio' ||
        (liveWelcomeSync.status === 'syncing' && !liveWelcomeSync.text))
    ) {
      voiceLabel = '顾问正在接入…';
      voiceVisualTone = 'connecting';
    } else if (liveWelcomeSync?.status === 'syncing' || playback === 'speaking') {
      voiceLabel = '顾问正在播报';
      voiceVisualTone = 'speaking';
    } else if (playback === 'thinking') {
      voiceLabel = '正在思考回复…';
      voiceVisualTone = 'connecting';
    } else if (voice.muted) {
      voiceLabel = '麦克风已静音';
      voiceVisualTone = 'muted';
    } else {
      voiceLabel = '正在聆听，请说话';
      voiceVisualTone = 'listening';
    }
  }

  const isVoiceActive = voice.status !== 'idle';
  const serviceMode: ServiceMode = view.service_mode ?? 'ai';
  const isHumanMode = serviceMode === 'human_active';
  const isPendingHuman = serviceMode === 'handoff_pending';
  const agentDisplayName = view.agent_display_name || agentStatusInfo?.display_name || '人工顾问';
  const liveAgentStatus = agentStatusInfo?.status ?? view.agent_status ?? 'online';
  const displayTitle = activeCid ? view.title || activeTitle || '新对话' : '新对话';
  const showExpandControls = isMobile || sidebarCollapsed;
  const showEmptyWelcome =
    !loadingSnapshot && !view.turns.length && !visibleWelcomes.length && !showTranscript;

  return (
    <section
      className={`${style.panel} ${isVoiceActive ? style.panelVoiceLive : ''}`}
      aria-label="聊天工作区"
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <header className={`${style.controls} ${isScrolled ? style.controlsScrolled : ''}`}>
        <div className={style.controlsLeft}>
          {showExpandControls && (
            <>
              <Tooltip content={isMobile ? '打开历史对话' : '展开侧边栏 (Ctrl+B)'}>
                <button
                  type="button"
                  className={style.navIconBtn}
                  aria-label={isMobile ? '打开历史对话' : '展开侧边栏'}
                  onClick={onToggleSidebar}
                >
                  {isMobile ? <IconMenu /> : <IconMenuUnfold />}
                </button>
              </Tooltip>
              <div className={style.compactBrand}>
                <BrandMark size={24} />
                {!isMobile && <span className={style.compactBrandText}>产品客服助手</span>}
              </div>
              <Tooltip content="新建对话 (Ctrl+Shift+O)">
                <button
                  type="button"
                  className={style.navIconBtn}
                  aria-label="新建对话"
                  onClick={onNewChat}
                >
                  <IconPlus />
                </button>
              </Tooltip>
              <span className={style.titleDivider} aria-hidden="true" />
            </>
          )}
          <h1 className={style.chatTitle} title={displayTitle}>
            {displayTitle}
          </h1>
        </div>

        <div className={style.controlsRight}>
          {isHumanMode ? (
            <div className={`${style.headerLiveBadge} ${style.badgeHuman}`}>
              <span className={style.headerLiveDot} aria-hidden="true" />
              <span>{agentDisplayName}服务中</span>
            </div>
          ) : isPendingHuman ? (
            <div className={`${style.headerLiveBadge} ${style.badge_connecting}`}>
              <span className={style.headerLiveDot} aria-hidden="true" />
              <span>呼叫{agentDisplayName}中</span>
            </div>
          ) : (
            <Tooltip
              content={
                liveAgentStatus === 'online'
                  ? `${agentDisplayName}当前实时在线，点击立即连线`
                  : liveAgentStatus === 'busy'
                  ? `${agentDisplayName}正在服务其他顾客，点击可排队连线`
                  : `${agentDisplayName}暂未在线（${agentStatusInfo?.work_hours || '08:30-23:00'}），点击可留言`
              }
            >
              <button
                type="button"
                className={style.handoffBtn}
                disabled={handoffBusy}
                onClick={() => void handleRequestHandoff('user_button')}
              >
                <span
                  className={`${style.handoffDot} ${style[`handoffDot_${liveAgentStatus}`]}`}
                  aria-hidden="true"
                />
                <IconCustomerService className={style.btnIcon} />
                <span>
                  {isMobile
                    ? '转人工'
                    : liveAgentStatus === 'offline'
                    ? '留言人工顾问'
                    : '转人工顾问'}
                </span>
              </button>
            </Tooltip>
          )}

          {isVoiceActive ? (
            <div className={`${style.headerLiveBadge} ${style[`badge_${voiceVisualTone}`]}`}>
              <span className={style.headerLiveDot} aria-hidden="true" />
              <span>{voiceVisualTone === 'error' ? '语音异常' : '语音通话中'}</span>
            </div>
          ) : (
            <Tooltip content={isHumanMode ? `${agentDisplayName}文字服务中，暂不支持开启 AI 语音` : '开启实时语音通话'}>
              <button
                type="button"
                className={style.callBtn}
                disabled={isHumanMode}
                onClick={voice.start}
              >
                <span className={style.callReadyDot} aria-hidden="true" />
                <IconPhone className={style.btnIcon} />
                <span>语音通话</span>
              </button>
            </Tooltip>
          )}
        </div>
      </header>

      {(isPendingHuman || isHumanMode) && (
        <div
          className={`${style.handoffBanner} ${
            isHumanMode ? style.handoffBannerActive : style.handoffBannerPending
          }`}
          role="status"
        >
          <div className={style.handoffBannerLeft}>
            <IconCustomerService className={style.handoffBannerIcon} />
            <span>
              {isHumanMode
                ? `${agentDisplayName}已接入，可直接沟通实时型号、报价或售后需求`
                : `已通过微信提醒${agentDisplayName}接入，请稍候；等待期间可继续补充需求或发图`}
            </span>
          </div>
          <button
            type="button"
            className={style.handoffBannerBtn}
            disabled={handoffBusy}
            onClick={() => void handleCancelHandoff()}
          >
            {isHumanMode ? '结束人工，切回助手' : '取消等待，切回助手'}
          </button>
        </div>
      )}

      <div
        className={`${style.topFadeMask} ${isScrolled ? style.topFadeMaskVisible : ''}`}
        aria-hidden="true"
      />

      <div
        className={style.history}
        ref={scrollArea}
        onScroll={handleHistoryScroll}
        role="log"
        aria-label="聊天记录"
        aria-live="off"
      >
        <div className={style.streamInner}>
          {loadingSnapshot && (
            <div className={style.loadingSkeleton} aria-label="正在加载历史聊天记录">
              <div className={style.skelUser} />
              <div className={style.skelAssistant}>
                <div className={style.skelAvatar} />
                <div className={style.skelLines}>
                  <div className={style.skelLineLong} />
                  <div className={style.skelLineMed} />
                  <div className={style.skelLineShort} />
                </div>
              </div>
              <div className={style.skelUserShort} />
            </div>
          )}

          {showEmptyWelcome && (
            <div className={style.welcomeBox}>
              <div className={style.welcomeHead}>
                <div className={style.welcomeEmblemBezel}>
                  <BrandMark size={58} />
                </div>
                <div className={style.presencePill}>
                  <span className={style.presenceDot} aria-hidden="true" />
                  <span>暴龙官方产品顾问 · 实时在线</span>
                </div>
                <h2 className={style.welcomeTitle}>{greeting}，有什么可以帮您？</h2>
                <p className={style.welcomeSubtitle}>
                  全类目选品推荐、尺码参数、满减优惠、物流查询或退换质保都可以直接问我，也支持上传商品或订单截图咨询，或直接开启实时语音通话。
                </p>
              </div>

              <div className={style.starterGrid}>
                {STARTER_CARDS.map((card) => (
                  <button
                    key={card.prompt}
                    type="button"
                    className={style.starterCard}
                    disabled={sending}
                    onClick={() => {
                      void send({ content: card.prompt });
                    }}
                  >
                    <span className={style.starterIconBadge}>{card.icon}</span>
                    <div className={style.starterBody}>
                      <span className={style.starterLabel}>{card.label}</span>
                      <p className={style.starterPrompt}>{card.prompt}</p>
                    </div>
                    <span className={style.starterArrowWrap} aria-hidden="true">
                      <IconArrowRight className={style.starterArrow} />
                    </span>
                  </button>
                ))}

                <button
                  type="button"
                  className={`${style.starterCard} ${style.starterCardVoice}`}
                  disabled={sending || isVoiceActive}
                  onClick={voice.start}
                >
                  <span className={`${style.starterIconBadge} ${style.starterIconVoice}`}>
                    <IconVoice />
                  </span>
                  <div className={style.starterBody}>
                    <span className={style.starterLabel}>实时语音咨询</span>
                    <p className={style.starterPrompt}>
                      像逛店一样语音聊选品、尺码与售后，支持随时开口打断
                    </p>
                  </div>
                  <span className={`${style.starterArrowWrap} ${style.starterArrowVoice}`}>
                    <IconPhone className={style.starterArrow} />
                  </span>
                </button>
              </div>
            </div>
          )}

          {view.turns.map((turn, index) => {
            const prevTurn = index > 0 ? view.turns[index - 1] : undefined;
            const showDivider = shouldShowTimeDivider(prevTurn?.created_at, turn.created_at);
            const dividerLabel = showDivider ? formatDividerTime(turn.created_at) : '';
            const turnTime = formatClockTime(turn.created_at);
            const turnImages = turn.images?.length ? turn.images : localImagesByTurn[turn.turn_id];
            const userCopyId = `user:${turn.turn_id}`;
            const responderType = turn.responder_type ?? 'ai';
            const isSystemTurn = responderType === 'system';
            const isHumanTurn = responderType === 'human';
            const isUserOnlyTurn = responderType === 'user_only';
            const showUserRow = !isSystemTurn && !isHumanTurn && Boolean(turn.user_text || turnImages?.length);
            const showAssistantRow = !isSystemTurn && !isUserOnlyTurn;

            if (isSystemTurn) {
              return (
                <Fragment key={turn.turn_id}>
                  {renderWelcome(index)}
                  {dividerLabel && (
                    <div className={style.timeDivider} aria-hidden="true">
                      <span>{dividerLabel}</span>
                    </div>
                  )}
                  <div className={style.handoffSystemNotice} role="status">
                    <span className={style.handoffSystemLine} aria-hidden="true" />
                    <span className={style.handoffSystemChip}>
                      <IconCustomerService className={style.sessionDividerIcon} />
                      <span>{turn.assistant_text}</span>
                    </span>
                    <span className={style.handoffSystemLine} aria-hidden="true" />
                  </div>
                </Fragment>
              );
            }

            return (
              <Fragment key={turn.turn_id}>
                {renderWelcome(index)}
                {dividerLabel && (
                  <div className={style.timeDivider} aria-hidden="true">
                    <span>{dividerLabel}</span>
                  </div>
                )}
                <div className={style.turn}>
                  {showUserRow && (
                    <div className={style.userRow}>
                      <div className={style.userCol}>
                        {turn.input_type === 'voice' && (
                          <div className={style.userSpeakerRow}>
                            <span className={style.voiceTagSmall}>
                              <IconVoice />
                              <span>语音输入</span>
                            </span>
                          </div>
                        )}
                        {turnImages && turnImages.length > 0 && (
                          <div className={style.messageImages}>
                            {turnImages.map((img) => (
                              <button
                                key={img.id}
                                type="button"
                                className={style.messageImgBtn}
                                onClick={() => setPreviewImage(img)}
                                title={`点击查看大图：${img.name}`}
                              >
                                <img src={img.data_url} alt={img.name} className={style.messageImg} />
                              </button>
                            ))}
                          </div>
                        )}
                        <div className={style.question}>{turn.user_text}</div>
                        {turn.user_text && (
                          <div className={style.userActions}>
                            {turnTime && <span className={style.msgTime}>{turnTime}</span>}
                            <button
                              type="button"
                              className={style.microActionBtn}
                              aria-label="复制这条消息"
                              onClick={() => handleCopyText(userCopyId, turn.user_text)}
                            >
                              {copiedId === userCopyId ? <IconCheck /> : <IconCopy />}
                              <span>{copiedId === userCopyId ? '已复制' : '复制'}</span>
                            </button>
                          </div>
                        )}
                      </div>
                      <UserAvatar size={34} className={style.userAvatar} />
                    </div>
                  )}

                  {showAssistantRow && (
                    <div className={style.assistantRow}>
                      {isHumanTurn ? (
                        <div className={style.humanAdvisorAvatar} aria-hidden="true">
                          <IconCustomerService />
                        </div>
                      ) : (
                        <BrandMark size={34} variant="soft" className={style.assistantAvatar} />
                      )}
                      <div className={style.assistantCol}>
                        <div className={style.speakerRow}>
                          <span className={style.assistantName}>
                            {isHumanTurn ? turn.sender_name || agentDisplayName : '产品客服助手'}
                          </span>
                          {isHumanTurn && <span className={style.humanTag}>人工顾问</span>}
                          {!isHumanTurn && (turn.route_tier === 'deep' || turn.thinking) && (
                            <span className={style.routeTag}>深度分析</span>
                          )}
                          {turnTime && <span className={style.speakerTime}>{turnTime}</span>}
                        </div>
                        {isHumanTurn && turnImages && turnImages.length > 0 && (
                          <div className={style.assistantImages}>
                            {turnImages.map((img) => (
                              <button
                                key={img.id}
                                type="button"
                                className={style.messageImgBtn}
                                onClick={() => setPreviewImage(img)}
                                title={`点击查看大图：${img.name}`}
                              >
                                <img src={img.data_url} alt={img.name} className={style.messageImg} />
                              </button>
                            ))}
                          </div>
                        )}
                        {(() => {
                          const key = turnSyncKey(turn.turn_id);
                          const syncView = sync.getTurnView(turn.turn_id);
                          const expanded = sync.isExpanded(key);
                          const isWaitingAudio = syncView?.status === 'waiting_audio';
                          const isSyncing = syncView?.status === 'syncing';
                          const isInterrupted = syncView?.status === 'interrupted';
                          const shouldRenderBubble =
                            Boolean(turn.assistant_text) ||
                            turn.status === 'generating' ||
                            Boolean(syncView?.usingSubtitleFallback);
                          if (!shouldRenderBubble) return null;

                          let bodyText: string;
                          let isPendingStatus = false;
                          if (!syncView || syncView.status === 'settled' || expanded) {
                            if (turn.assistant_text) {
                              bodyText = turn.assistant_text;
                            } else {
                              bodyText = turn.thinking ? '正在深度分析…' : '正在回复…';
                              isPendingStatus = true;
                            }
                          } else if (isWaitingAudio) {
                            bodyText = turn.assistant_text
                              ? '正在准备播报…'
                              : turn.thinking
                              ? '正在深度分析…'
                              : '正在回复…';
                            isPendingStatus = true;
                          } else if (isSyncing) {
                            if (syncView.text) {
                              bodyText = syncView.text;
                            } else {
                              bodyText = '正在播报…';
                              isPendingStatus = true;
                            }
                          } else {
                            bodyText = syncView.text || turn.assistant_text;
                          }

                          const canCopy =
                            Boolean(turn.assistant_text) &&
                            !isPendingStatus &&
                            !isSyncing &&
                            turn.status !== 'generating';
                          const isStreamingText =
                            !isPendingStatus && (turn.status === 'generating' || isSyncing);

                          return (
                            <>
                              <div
                                className={`${style.answer} ${
                                  isHumanTurn ? style.answerHuman : ''
                                } ${isPendingStatus ? style.answerPending : ''}`}
                              >
                                {isPendingStatus ? (
                                  <>
                                    <span className={style.thinkingDots} aria-hidden="true">
                                      <i />
                                      <i />
                                      <i />
                                    </span>
                                    <span className={style.thinkingShimmer}>{bodyText}</span>
                                  </>
                                ) : (
                                  <RichMessageText
                                    text={bodyText}
                                    trailing={
                                      isStreamingText ? (
                                        <span className={style.syncCursor} aria-hidden="true" />
                                      ) : undefined
                                    }
                                  />
                                )}
                              </div>
                              {!isHumanTurn &&
                                turn.suggested_action?.type === 'transfer_human' &&
                                serviceMode === 'ai' && (
                                  <div className={style.handoffSuggestCard}>
                                    <div className={style.handoffSuggestInfo}>
                                      <span
                                        className={`${style.handoffDot} ${
                                          style[`handoffDot_${liveAgentStatus}`]
                                        }`}
                                        aria-hidden="true"
                                      />
                                      <span className={style.handoffSuggestText}>
                                        {turn.suggested_action.subtitle ||
                                          `${agentDisplayName}可为您核实实时库存与当天报价`}
                                      </span>
                                    </div>
                                    <button
                                      type="button"
                                      className={style.handoffSuggestBtn}
                                      disabled={handoffBusy}
                                      onClick={() =>
                                        void handleRequestHandoff(
                                          'ai_card',
                                          turn.suggested_action?.reason || turn.user_text
                                        )
                                      }
                                    >
                                      <span>
                                        {liveAgentStatus === 'online'
                                          ? `立即连线${agentDisplayName}`
                                          : liveAgentStatus === 'busy'
                                          ? `排队连线${agentDisplayName}`
                                          : `留言给${agentDisplayName}`}
                                      </span>
                                      <IconArrowRight />
                                    </button>
                                  </div>
                                )}
                              {(canCopy ||
                                (isInterrupted && !expanded && syncView.hasHiddenTail) ||
                                turn.status === 'cancelled') && (
                                <div className={style.messageFooter}>
                                  {canCopy && (
                                    <button
                                      type="button"
                                      className={style.copyBtn}
                                      onClick={() => handleCopyText(key, turn.assistant_text)}
                                    >
                                      {copiedId === key ? <IconCheck /> : <IconCopy />}
                                      <span>{copiedId === key ? '已复制' : '复制'}</span>
                                    </button>
                                  )}
                                  {isInterrupted && !expanded && syncView.hasHiddenTail && (
                                    <div className={style.syncMeta}>
                                      {turn.status !== 'cancelled' && (
                                        <span className={style.metaNote}>播报已打断</span>
                                      )}
                                      <button
                                        type="button"
                                        className={style.expandBtn}
                                        onClick={() => sync.expand(key)}
                                      >
                                        展开完整文字
                                      </button>
                                    </div>
                                  )}
                                  {turn.status === 'cancelled' && (
                                    <span className={style.metaNote}>已打断</span>
                                  )}
                                </div>
                              )}
                            </>
                          );
                        })()}
                        {turn.status === 'failed' && (
                          <div className={style.inlineError}>
                            <IconExclamationCircle className={style.inlineErrorIcon} />
                            <span>
                              {turn.error === 'server_restarted'
                                ? '服务重启导致该轮中断，请重新提问。'
                                : '回复失败，请稍后重试。'}
                            </span>
                            {turn.user_text && (
                              <button
                                type="button"
                                className={style.retryTurnBtn}
                                disabled={sending || Boolean(view.active_turn_id)}
                                onClick={() => {
                                  void send({
                                    content: turn.user_text,
                                    ...(turnImages?.length ? { images: turnImages } : {}),
                                  });
                                }}
                              >
                                <IconRefresh />
                                <span>重试</span>
                              </button>
                            )}
                          </div>
                        )}
                        {turn.error === 'playback_failed' && (
                          <div className={style.inlineError}>
                            <IconExclamationCircle className={style.inlineErrorIcon} />
                            <span>这条回复未能播报。</span>
                          </div>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              </Fragment>
            );
          })}

          {renderWelcome(view.turns.length)}

          {showTranscript && (
            <div className={style.turn}>
              <div className={style.userRow}>
                <div className={style.userCol}>
                  <div className={style.userSpeakerRow}>
                    <span className={style.liveTag}>实时转写</span>
                  </div>
                  <div className={`${style.question} ${style.questionLive}`}>
                    {voice.transcript}
                  </div>
                </div>
                <UserAvatar size={34} className={style.userAvatar} />
              </div>
            </div>
          )}
        </div>
      </div>

      <div className={style.composerDock}>
        {showScrollBottom && (
          <button
            type="button"
            className={style.scrollBottomBtn}
            onClick={() => scrollToBottom(true)}
            aria-label="回到底部"
          >
            {view.active_turn_id && <span className={style.scrollLiveDot} aria-hidden="true" />}
            <IconArrowDown className={style.scrollBottomIcon} />
            <span>{view.active_turn_id ? '查看最新回复' : '回到底部'}</span>
          </button>
        )}

        <div className={style.composerInner}>
          {isVoiceActive && (
            <VoiceIsland
              status={voice.status}
              tone={voiceVisualTone}
              label={voiceLabel}
              transcript={voice.transcript}
              muted={voice.muted}
              playBlocked={voice.playBlocked}
              connectedAt={voice.connectedAt}
              audioLevelsRef={voice.audioLevelsRef}
              onToggleMic={voice.toggleMic}
              onEnablePlayback={voice.enablePlayback}
              onStop={voice.stop}
            />
          )}

          {view.pending_voice.map(({ id, content }) => (
            <div key={id} className={style.pendingBar}>
              <div className={style.pendingText}>
                <IconVoice className={style.pendingIcon} />
                <span>待发送语音：{content}</span>
              </div>
              <button
                type="button"
                className={style.pendingSendBtn}
                disabled={sending || Boolean(view.active_turn_id)}
                onClick={() => send({ pending_voice_id: id })}
              >
                发送
              </button>
            </div>
          ))}

          {(error || syncLost) && (
            <div
              className={`${style.alertBar} ${!error && syncLost ? style.alertWarn : ''}`}
              role="alert"
            >
              <IconExclamationCircle className={style.alertIcon} />
              <span>{error || '聊天记录同步中，请稍候。'}</span>
            </div>
          )}

          <div
            className={`${style.composerBezel} ${isDraggingImage ? style.composerDragging : ''}`}
          >
            <form className={style.composer} onSubmit={submit}>
              {pendingImages.length > 0 && (
                <div className={style.attachmentStrip} aria-label="待发送图片">
                  {pendingImages.map((img) => (
                    <div key={img.id} className={style.attachmentThumbWrap}>
                      <button
                        type="button"
                        className={style.attachmentThumbBtn}
                        title={`预览：${img.name}`}
                        onClick={() => setPreviewImage(img)}
                      >
                        <img
                          src={img.data_url}
                          alt={img.name}
                          className={style.attachmentThumbImg}
                        />
                      </button>
                      <button
                        type="button"
                        className={style.attachmentRemoveBtn}
                        aria-label={`移除图片 ${img.name}`}
                        onClick={() => removePendingImage(img.id)}
                      >
                        <IconClose />
                      </button>
                    </div>
                  ))}
                </div>
              )}

              <textarea
                ref={inputRef}
                rows={1}
                className={style.composerInput}
                aria-label="输入聊天消息"
                placeholder={
                  isDraggingImage
                    ? '松开鼠标即可添加图片…'
                    : isHumanMode
                    ? `正在与${agentDisplayName}对话，可直接补充需求或粘贴图片…`
                    : isPendingHuman
                    ? `正在通知${agentDisplayName}接入，可继续补充预算、型号或上传图片…`
                    : '输入问题与产品客服助手对话，支持粘贴或拖拽图片…'
                }
                maxLength={4000}
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                onPaste={handlePaste}
                onCompositionStart={() => {
                  composing.current = true;
                }}
                onCompositionEnd={() => {
                  composing.current = false;
                }}
                onKeyDown={handleComposerKeyDown}
              />

              <div className={style.composerBar}>
                <div className={style.composerBarLeft}>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept="image/*"
                    multiple
                    className={style.hiddenFileInput}
                    onChange={handleFileInputChange}
                  />
                  <button
                    type="button"
                    className={style.uploadImgBtn}
                    disabled={pendingImages.length >= MAX_UPLOAD_IMAGES}
                    title={
                      pendingImages.length >= MAX_UPLOAD_IMAGES
                        ? `最多上传 ${MAX_UPLOAD_IMAGES} 张图片`
                        : '上传图片（支持粘贴或拖拽）'
                    }
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <IconImage className={style.uploadImgIcon} />
                    <span>上传图片</span>
                    {pendingImages.length > 0 && (
                      <span className={style.uploadCount}>
                        {pendingImages.length}/{MAX_UPLOAD_IMAGES}
                      </span>
                    )}
                  </button>
                  {draft.length > 3000 && (
                    <span className={style.charCounter}>{draft.length}/4000</span>
                  )}
                </div>

                <div className={style.composerActions}>
                  {!isVoiceActive && !view.active_turn_id && !isHumanMode && (
                    <Tooltip content="发起实时语音通话" mini>
                      <button
                        type="button"
                        className={style.quickVoiceBtn}
                        aria-label="发起实时语音通话"
                        onClick={voice.start}
                      >
                        <IconVoice />
                      </button>
                    </Tooltip>
                  )}

                  {view.active_turn_id ? (
                    <button
                      type="button"
                      className={style.interruptSendBtn}
                      disabled={sending || !canSendComposer}
                      onClick={() =>
                        send(buildComposerSubmission(view.active_turn_id ?? undefined))
                      }
                    >
                      <IconArrowUp className={style.sendIcon} />
                      <span>打断并发送</span>
                    </button>
                  ) : (
                    <button
                      type="submit"
                      className={style.sendBtn}
                      aria-label="发送消息"
                      title="发送消息 (Enter)"
                      disabled={sending || !canSendComposer}
                    >
                      <IconArrowUp className={style.sendIcon} />
                      <span>发送</span>
                    </button>
                  )}
                </div>
              </div>
            </form>
          </div>

          {!isMobile && (
            <div className={style.composerFootnote}>
              <span>
                <kbd className={style.hintKbd}>Enter</kbd> 发送 ·{' '}
                <kbd className={style.hintKbd}>Shift + Enter</kbd> 换行 · 支持粘贴或拖拽图片
              </span>
            </div>
          )}
        </div>
      </div>

      <Modal
        title={`离线留言给${agentDisplayName}`}
        visible={offlineModalOpen}
        okText="发送微信提醒并留言"
        cancelText="取消"
        confirmLoading={handoffBusy}
        onOk={() => void handleRequestHandoff('user_button', offlineReason, offlineContact)}
        onCancel={() => setOfflineModalOpen(false)}
      >
        <p className={style.offlineModalDesc}>
          {agentDisplayName}当前暂未在线（常规服务时段 {agentStatusInfo?.work_hours || '08:30-23:00'}
          ）。提交后系统会同步微信提醒顾问，上线后第一时间为您核实并回复。
        </p>
        <div className={style.offlineModalField}>
          <label className={style.offlineModalLabel}>联系方式（选填，手机号或微信号）</label>
          <Input
            placeholder="例如：138****8000 或微信号"
            value={offlineContact}
            onChange={(val) => setOfflineContact(val)}
            maxLength={60}
          />
        </div>
        <div className={style.offlineModalField}>
          <label className={style.offlineModalLabel}>您的核心需求（选填）</label>
          <Input.TextArea
            placeholder="例如：预算 8000 打游戏，想看今天 16 寸独显现货型号和报价"
            value={offlineReason}
            onChange={(val) => setOfflineReason(val)}
            autoSize={{ minRows: 2, maxRows: 4 }}
            maxLength={180}
          />
        </div>
      </Modal>

      {previewImage &&
        createPortal(
          <div
            className={style.lightboxBackdrop}
            role="dialog"
            aria-modal="true"
            aria-label={`图片预览：${previewImage.name}`}
            onClick={() => setPreviewImage(null)}
          >
            <button
              type="button"
              className={style.lightboxClose}
              aria-label="关闭预览"
              onClick={() => setPreviewImage(null)}
            >
              <IconClose />
            </button>
            <div className={style.lightboxBody} onClick={(event) => event.stopPropagation()}>
              <img
                src={previewImage.data_url}
                alt={previewImage.name}
                className={style.lightboxImg}
              />
              <span className={style.lightboxCaption}>{previewImage.name}</span>
            </div>
          </div>,
          document.body
        )}
    </section>
  );
}

export default TextChat;
