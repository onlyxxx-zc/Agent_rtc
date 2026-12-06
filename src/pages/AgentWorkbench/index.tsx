import {
  ChangeEvent,
  ClipboardEvent,
  FormEvent,
  KeyboardEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { v4 as uuid } from 'uuid';
import { Drawer, Input, Message, Modal, Select, Tooltip } from '@arco-design/web-react';
import {
  IconCheck,
  IconCheckCircle,
  IconClockCircle,
  IconClose,
  IconCustomerService,
  IconEdit,
  IconImage,
  IconLeft,
  IconMute,
  IconNotification,
  IconPoweroff,
  IconRefresh,
  IconRobot,
  IconSend,
  IconSound,
  IconThunderbolt,
  IconUser,
} from '@arco-design/web-react/icon';
import { agentConversation, agentHome } from '@/clusterRoutes';
import RichMessageText from '@/components/RichMessageText';
import { ChatImageAttachment, Turn } from '@/services/chatApi';
import {
  acceptAgentConversation,
  AgentConversationDetail,
  AgentPresence,
  AgentRequestError,
  AgentTicketItem,
  agentExchangeMagicToken,
  agentLogin,
  agentLogout,
  closeAgentHandoff,
  draftAgentReply,
  getAgentConversationDetail,
  getAgentPresence,
  getAgentSoundEnabled,
  getAgentToken,
  listAgentTickets,
  ManualAgentStatus,
  openAgentEvents,
  saveAgentNote,
  saveAgentSoundEnabled,
  sendAgentHeartbeat,
  sendAgentMessage,
  sendAgentTestNotification,
  updateAgentPresence,
} from '@/services/agentApi';
import { formatClockTime } from '@/utils/formatTime';
import style from './index.module.less';

type QueueFilter = 'open' | 'pending' | 'active' | 'closed';

const MAX_UPLOAD_IMAGES = 4;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

const QUICK_REPLIES: string[] = [
  '你好，我是人工顾问，刚看到你的需求，我马上查下今天仓库现货和最新价。',
  '这款今天仓库有现货，16点前下单优先当天发，支持 12 个月官方全国联保。',
  '数码类单笔满 500 元支持 3 到 6 期免息分期，结算页直接选就行。',
  '麻烦发一下订单号和实物/面单照片，我这边第一时间优先给你处理。',
];

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') resolve(reader.result);
      else reject(new Error('读取图片失败'));
    };
    reader.onerror = () => reject(new Error('读取图片失败'));
    reader.readAsDataURL(file);
  });
}

function playNotificationChime(): void {
  try {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    [587.33, 880].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.11, now + idx * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.11 + 0.22);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.24);
    });
    window.setTimeout(() => {
      void ctx.close().catch(() => undefined);
    }, 600);
  } catch {
    // Ignore audio context autoplay restrictions.
  }
}

function formatWaitDuration(createdAt: number, nowTs: number): string {
  const sec = Math.max(0, Math.floor((nowTs - createdAt) / 1000));
  if (sec < 60) return `${sec}秒`;
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}分${sec % 60}秒`;
  const hr = Math.floor(min / 60);
  return `${hr}小时${min % 60}分`;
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

function ticketStatusLabel(status: AgentTicketItem['status']): string {
  switch (status) {
    case 'pending':
      return '待接入';
    case 'active':
      return '服务中';
    case 'offline_message':
      return '离线留言';
    case 'resolved':
      return '已结束';
    case 'cancelled':
      return '已取消';
    default:
      return status;
  }
}

function AgentWorkbench() {
  const navigate = useNavigate();
  const { conversationId: routeCid } = useParams<{ conversationId?: string }>();
  const [searchParams] = useSearchParams();

  const [authed, setAuthed] = useState<boolean>(Boolean(getAgentToken()));
  const [authChecking, setAuthChecking] = useState<boolean>(true);
  const [authError, setAuthError] = useState<string>('');
  const [accessKeyInput, setAccessKeyInput] = useState<string>('');
  const [loginBusy, setLoginBusy] = useState<boolean>(false);

  const [presence, setPresence] = useState<AgentPresence | null>(null);
  const [soundEnabled, setSoundEnabled] = useState<boolean>(() => getAgentSoundEnabled());
  const soundEnabledRef = useRef(soundEnabled);
  soundEnabledRef.current = soundEnabled;

  const [queueFilter, setQueueFilter] = useState<QueueFilter>('open');
  const [tickets, setTickets] = useState<AgentTicketItem[]>([]);
  const [counts, setCounts] = useState({
    pending: 0,
    active: 0,
    offline_message: 0,
    resolved: 0,
    cancelled: 0,
  });
  const [loadingTickets, setLoadingTickets] = useState(false);

  const [activeCid, setActiveCid] = useState<string | null>(routeCid ?? null);
  const activeCidRef = useRef<string | null>(activeCid);
  activeCidRef.current = activeCid;

  const [detail, setDetail] = useState<AgentConversationDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const [composerText, setComposerText] = useState('');
  const [pendingImages, setPendingImages] = useState<ChatImageAttachment[]>([]);
  const [sending, setSending] = useState(false);
  const [drafting, setDrafting] = useState(false);
  const [acceptBusy, setAcceptBusy] = useState(false);

  const [noteText, setNoteText] = useState('');
  const [savingNote, setSavingNote] = useState(false);

  const [closeModalOpen, setCloseModalOpen] = useState(false);
  const [closingMsg, setClosingMsg] = useState('');
  const [closingNote, setClosingNote] = useState('');
  const [closeBusy, setCloseBusy] = useState(false);

  const [profileDrawerOpen, setProfileDrawerOpen] = useState(false);
  const [previewImage, setPreviewImage] = useState<ChatImageAttachment | null>(null);
  const [nowTs, setNowTs] = useState<number>(() => Date.now());
  const [isMobileView, setIsMobileView] = useState<boolean>(() => window.innerWidth < 900);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const scrollAreaRef = useRef<HTMLDivElement>(null);
  const composingRef = useRef(false);

  useEffect(() => {
    const onResize = () => setIsMobileView(window.innerWidth < 900);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    const timer = window.setInterval(() => setNowTs(Date.now()), 5000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (routeCid && routeCid !== activeCid) {
      setActiveCid(routeCid);
    } else if (!routeCid && !isMobileView && tickets.length > 0 && !activeCid) {
      setActiveCid(tickets[0].conversation_id);
    }
  }, [activeCid, isMobileView, routeCid, tickets]);

  // 1. 认证初始化：优先处理微信卡片带来的 ?t= 免登短链，其次校验已有 token
  useEffect(() => {
    let cancelled = false;
    const magicToken = searchParams.get('t');

    async function bootstrapAuth() {
      setAuthChecking(true);
      setAuthError('');
      try {
        if (magicToken) {
          const exchanged = await agentExchangeMagicToken(
            magicToken,
            /MicroMessenger/i.test(navigator.userAgent) ? 'wechat_mobile' : 'magic_link'
          );
          if (cancelled) return;
          setAuthed(true);
          setActiveCid(exchanged.conversation_id);
          navigate(agentConversation(exchanged.conversation_id), { replace: true });
          const p = await getAgentPresence();
          if (!cancelled) setPresence(p);
          return;
        }
        if (
          window.location.pathname.startsWith('/service') &&
          !getAgentToken() &&
          !magicToken
        ) {
          try {
            const bridge = await fetch('/api/desk/bridge/service-agent', { credentials: 'include' });
            if (bridge.ok) {
              const payload = (await bridge.json()) as { access_key?: string };
              if (payload.access_key?.trim()) {
                await agentLogin(payload.access_key.trim(), 'shop-cluster');
                if (cancelled) return;
                const p = await getAgentPresence();
                setPresence(p);
                setAuthed(true);
                return;
              }
            }
          } catch {
            /* 未登录店铺或桥接未配置，继续口令登录 */
          }
        }
        if (getAgentToken()) {
          const p = await getAgentPresence();
          if (!cancelled) {
            setPresence(p);
            setAuthed(true);
          }
          return;
        }
        if (!cancelled) setAuthed(false);
      } catch (err) {
        if (!cancelled) {
          setAuthed(false);
          setAuthError(err instanceof AgentRequestError ? err.message : '登录状态验证失败，请使用口令登录。');
        }
      } finally {
        if (!cancelled) setAuthChecking(false);
      }
    }

    void bootstrapAuth();
    return () => {
      cancelled = true;
    };
  }, [navigate, searchParams]);

  const loadTickets = useCallback(
    async (filter: QueueFilter = queueFilter, silent = false) => {
      if (!silent) setLoadingTickets(true);
      try {
        const res = await listAgentTickets(filter, 60);
        setTickets(res.items);
        setCounts(res.counts);
      } catch (err) {
        if (err instanceof AgentRequestError && err.status === 401) {
          setAuthed(false);
        }
      } finally {
        if (!silent) setLoadingTickets(false);
      }
    },
    [queueFilter]
  );

  const loadDetail = useCallback(async (cid: string, silent = false) => {
    if (!silent) setLoadingDetail(true);
    try {
      const res = await getAgentConversationDetail(cid);
      if (activeCidRef.current === cid) {
        setDetail(res);
        setNoteText(res.advisor_note || res.ticket?.agent_note || '');
      }
    } catch (err) {
      if (err instanceof AgentRequestError && err.status === 401) {
        setAuthed(false);
      } else if (!silent) {
        Message.error(err instanceof AgentRequestError ? err.message : '加载会话详情失败');
      }
    } finally {
      if (!silent) setLoadingDetail(false);
    }
  }, []);

  useEffect(() => {
    if (!authed) return;
    void loadTickets(queueFilter);
    void getAgentPresence().then(setPresence).catch(() => undefined);
  }, [authed, loadTickets, queueFilter]);

  useEffect(() => {
    if (!authed || !activeCid) {
      setDetail(null);
      return;
    }
    void loadDetail(activeCid);
  }, [activeCid, authed, loadDetail]);

  // 自动滚动到底部
  useEffect(() => {
    const el = scrollAreaRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [detail?.conversation.turns.length, activeCid]);

  // 2. 工作台活跃心跳（仅在页面可见时上报；切后台/锁屏后自动停止，45秒后恢复微信提醒）
  useEffect(() => {
    if (!authed) return undefined;
    const ping = () => {
      if (document.visibilityState === 'visible') {
        void sendAgentHeartbeat().catch(() => undefined);
      }
    };
    ping();
    const timer = window.setInterval(ping, 15000);
    const onVisibility = () => ping();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [authed]);

  // 3. 全局坐席工作台 SSE 订阅（实时新工单 + 顾客消息 + 状态同步）
  useEffect(() => {
    if (!authed) return undefined;
    const controller = new AbortController();
    let seq = 0;

    const wait = (ms: number) =>
      new Promise<void>((resolve) => {
        const tid = window.setTimeout(resolve, ms);
        controller.signal.addEventListener(
          'abort',
          () => {
            window.clearTimeout(tid);
            resolve();
          },
          { once: true }
        );
      });

    async function subscribeAgentStream() {
      /* eslint-disable no-await-in-loop */
      while (!controller.signal.aborted) {
        try {
          const response = await openAgentEvents(seq, controller.signal);
          if (!response.body) throw new Error('SSE unavailable');
          const reader = response.body.getReader();
          const decoder = new TextDecoder();
          let buffer = '';
          try {
            while (!controller.signal.aborted) {
              const { value, done } = await reader.read();
              if (done) break;
              buffer += decoder.decode(value, { stream: true });
              const blocks = buffer.split(/\r?\n\r?\n/);
              buffer = blocks.pop() ?? '';
              for (const block of blocks) {
                const parsed = parseSseFrame(block);
                if (!parsed) continue;
                let payload: Record<string, unknown>;
                try {
                  payload = JSON.parse(parsed.data) as Record<string, unknown>;
                } catch {
                  continue;
                }
                if (typeof payload.event_seq === 'number' && payload.event_seq > seq) {
                  seq = payload.event_seq;
                }
                if (parsed.event === 'presence.updated' && payload.presence) {
                  setPresence(payload.presence as AgentPresence);
                } else if (
                  parsed.event === 'ticket.created' ||
                  parsed.event === 'ticket.updated' ||
                  parsed.event === 'ticket.closed' ||
                  parsed.event === 'customer.message' ||
                  parsed.event === 'agent.message'
                ) {
                  if (
                    (parsed.event === 'ticket.created' || parsed.event === 'customer.message') &&
                    soundEnabledRef.current
                  ) {
                    playNotificationChime();
                  }
                  void loadTickets(queueFilter, true);
                  const eventCid = typeof payload.conversation_id === 'string' ? payload.conversation_id : '';
                  if (eventCid && eventCid === activeCidRef.current) {
                    void loadDetail(eventCid, true);
                  }
                }
              }
            }
          } finally {
            await reader.cancel().catch(() => undefined);
          }
          await wait(600);
        } catch (err) {
          if (controller.signal.aborted) return;
          if (err instanceof AgentRequestError && err.status === 401) {
            setAuthed(false);
            return;
          }
          await wait(1500);
        }
      }
      /* eslint-enable no-await-in-loop */
    }

    void subscribeAgentStream();
    return () => controller.abort();
  }, [authed, loadDetail, loadTickets, queueFilter]);

  const handleLogin = async (event: FormEvent) => {
    event.preventDefault();
    if (!accessKeyInput.trim() || loginBusy) return;
    setLoginBusy(true);
    setAuthError('');
    try {
      await agentLogin(accessKeyInput.trim());
      setAuthed(true);
      setAccessKeyInput('');
      const p = await getAgentPresence();
      setPresence(p);
      Message.success('已登录人工顾问工作台');
    } catch (err) {
      setAuthError(err instanceof AgentRequestError ? err.message : '登录失败，请检查口令。');
    } finally {
      setLoginBusy(false);
    }
  };

  const handleStatusChange = async (manualStatus: ManualAgentStatus) => {
    try {
      const updated = await updateAgentPresence({ manual_status: manualStatus });
      setPresence(updated);
      Message.success(`状态已切换为：${updated.status === 'online' ? '在线接单' : updated.status === 'busy' ? '忙碌' : '离线'}`);
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '切换状态失败');
    }
  };

  const handleTestWeChat = async () => {
    try {
      const res = await sendAgentTestNotification();
      if (res.ok) {
        if (res.provider === 'mock') {
          Message.info('当前为本地 Mock 模式：提醒链接已打印到后端控制台日志（配置 WxPusher 后即可推送到个人微信）');
        } else {
          Message.success(`测试提醒已通过 ${res.provider} 发送，请查看你的个人微信！`);
        }
      } else {
        Message.warning(`微信提醒发送失败（${res.provider}）：${res.detail}`);
      }
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '发送测试通知失败');
    }
  };

  const handleSelectTicket = (cid: string) => {
    setActiveCid(cid);
    navigate(agentConversation(cid));
  };

  const handleAccept = async (greeting?: string) => {
    if (!activeCid || acceptBusy) return;
    setAcceptBusy(true);
    try {
      await acceptAgentConversation(activeCid, greeting);
      await Promise.all([loadDetail(activeCid, true), loadTickets(queueFilter, true)]);
      Message.success('已接入对话，AI 助手已自动静音');
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '接入对话失败');
    } finally {
      setAcceptBusy(false);
    }
  };

  const handleAddImages = async (files: File[]) => {
    const imgFiles = files.filter((f) => f.type.startsWith('image/'));
    if (!imgFiles.length) return;
    const remain = MAX_UPLOAD_IMAGES - pendingImages.length;
    if (remain <= 0) {
      Message.warning(`单条最多发送 ${MAX_UPLOAD_IMAGES} 张图片`);
      return;
    }
    const chosen = imgFiles.slice(0, remain);
    if (chosen.some((f) => f.size > MAX_IMAGE_BYTES)) {
      Message.warning('单张图片不能超过 10MB');
      return;
    }
    try {
      const items = await Promise.all(
        chosen.map(async (file): Promise<ChatImageAttachment> => ({
          id: uuid(),
          name: file.name || 'quote.png',
          mime_type: file.type || 'image/png',
          size: file.size,
          data_url: await readFileAsDataUrl(file),
        }))
      );
      setPendingImages((prev) => [...prev, ...items].slice(0, MAX_UPLOAD_IMAGES));
    } catch {
      Message.error('读取图片失败');
    }
  };

  const handleFileChange = (e: ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files ? Array.from(e.target.files) : [];
    e.target.value = '';
    if (files.length) void handleAddImages(files);
  };

  const handlePaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (let i = 0; i < items.length; i += 1) {
      if (items[i].kind === 'file' && items[i].type.startsWith('image/')) {
        const f = items[i].getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length) {
      e.preventDefault();
      void handleAddImages(files);
    }
  };

  const handleSendReply = async () => {
    if (!activeCid || sending) return;
    const content = composerText.trim();
    if (!content && pendingImages.length === 0) return;
    setSending(true);
    try {
      await sendAgentMessage(activeCid, {
        client_message_id: uuid(),
        content: content || undefined,
        images: pendingImages.length ? pendingImages : undefined,
      });
      setComposerText('');
      setPendingImages([]);
      await Promise.all([loadDetail(activeCid, true), loadTickets(queueFilter, true)]);
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '发送消息失败');
    } finally {
      setSending(false);
    }
  };

  const handleComposerKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      if (e.nativeEvent.isComposing || e.keyCode === 229 || composingRef.current) return;
      e.preventDefault();
      void handleSendReply();
    }
  };

  const handleDraftReply = async () => {
    if (!activeCid || drafting) return;
    setDrafting(true);
    try {
      const res = await draftAgentReply(activeCid, composerText.trim());
      if (res.draft) {
        setComposerText(res.draft);
        Message.success('AI 已为你起草回复，请核对修改后发送');
      }
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : 'AI 起草回复失败');
    } finally {
      setDrafting(false);
    }
  };

  const handleSaveNote = async () => {
    if (!activeCid || savingNote) return;
    setSavingNote(true);
    try {
      await saveAgentNote(activeCid, noteText);
      Message.success('顾问备注已同步写入顾客长期记忆库');
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '保存备注失败');
    } finally {
      setSavingNote(false);
    }
  };

  const handleCloseHandoff = async () => {
    if (!activeCid || closeBusy) return;
    setCloseBusy(true);
    try {
      await closeAgentHandoff(activeCid, {
        agent_note: closingNote.trim() || noteText.trim(),
        closing_message: closingMsg.trim(),
      });
      setCloseModalOpen(false);
      setClosingMsg('');
      setClosingNote('');
      await Promise.all([loadDetail(activeCid, true), loadTickets(queueFilter, true)]);
      Message.success('已结束本次人工服务并交还智能助手');
    } catch (err) {
      Message.error(err instanceof AgentRequestError ? err.message : '结束人工服务失败');
    } finally {
      setCloseBusy(false);
    }
  };

  const profileEntries = useMemo(() => {
    const p = detail?.owner_profile || {};
    const rows: Array<{ label: string; value: string }> = [];
    if (typeof p.budget === 'string' && p.budget) rows.push({ label: '预算', value: p.budget });
    if (typeof p.size_info === 'string' && p.size_info) rows.push({ label: '尺码/身材', value: p.size_info });
    if (typeof p.skin_or_spec === 'string' && p.skin_or_spec) rows.push({ label: '肤质/规格', value: p.skin_or_spec });
    if (Array.isArray(p.interested_products) && p.interested_products.length) {
      rows.push({ label: '意向品类', value: p.interested_products.join('、') });
    }
    if (Array.isArray(p.shopping_scenes) && p.shopping_scenes.length) {
      rows.push({ label: '购物场景', value: p.shopping_scenes.join('、') });
    }
    if (Array.isArray(p.preferences) && p.preferences.length) {
      rows.push({ label: '偏好', value: p.preferences.join('、') });
    }
    if (p.contact_provided) {
      rows.push({
        label: '留资状态',
        value: `已提供（${typeof p.contact_masked === 'string' ? p.contact_masked : '已登记'}）`,
      });
    } else if (p.contact_declined) {
      rows.push({ label: '留资状态', value: '暂不留资' });
    }
    return rows;
  }, [detail?.owner_profile]);

  const renderContextSidebar = () => {
    if (!detail) {
      return <div className={style.emptyHint}>选择左侧会话查看顾客长期画像与备注</div>;
    }
    return (
      <div className={style.contextInner}>
        <div className={style.contextCard}>
          <div className={style.contextCardTitle}>
            <IconUser />
            <span>顾客长期画像（Memory Store）</span>
          </div>
          {profileEntries.length > 0 ? (
            <div className={style.profileList}>
              {profileEntries.map((row) => (
                <div key={row.label} className={style.profileRow}>
                  <span className={style.profileLabel}>{row.label}</span>
                  <span className={style.profileVal}>{row.value}</span>
                </div>
              ))}
            </div>
          ) : (
            <div className={style.mutedText}>暂未采集到结构化画像，对话后将自动沉淀</div>
          )}
        </div>

        {detail.ticket && (
          <div className={style.contextCard}>
            <div className={style.contextCardTitle}>
              <IconClockCircle />
              <span>当前转人工工单</span>
            </div>
            <div className={style.profileList}>
              <div className={style.profileRow}>
                <span className={style.profileLabel}>状态</span>
                <span className={style.profileVal}>{ticketStatusLabel(detail.ticket.status)}</span>
              </div>
              {detail.ticket.reason && (
                <div className={style.profileRow}>
                  <span className={style.profileLabel}>原因</span>
                  <span className={style.profileVal}>{detail.ticket.reason}</span>
                </div>
              )}
              {detail.ticket.contact_info && (
                <div className={style.profileRow}>
                  <span className={style.profileLabel}>顾客留资</span>
                  <span className={style.profileVal}>{detail.ticket.contact_info}</span>
                </div>
              )}
              <div className={style.profileRow}>
                <span className={style.profileLabel}>微信已提醒</span>
                <span className={style.profileVal}>{detail.ticket.notify_count} 次</span>
              </div>
            </div>
          </div>
        )}

        <div className={style.contextCard}>
          <div className={style.contextCardTitle}>
            <IconEdit />
            <span>顾问跟进备注（同步给 AI）</span>
          </div>
          <Input.TextArea
            value={noteText}
            onChange={setNoteText}
            placeholder="记录已报型号、价格或承诺，保存后将写入顾客长期记忆，交还 AI 后不失忆"
            autoSize={{ minRows: 3, maxRows: 6 }}
            maxLength={1500}
          />
          <button
            type="button"
            className={style.saveNoteBtn}
            disabled={savingNote}
            onClick={() => void handleSaveNote()}
          >
            <IconCheck />
            <span>{savingNote ? '保存中…' : '保存并同步到记忆库'}</span>
          </button>
        </div>

        {detail.recent_episodes.length > 0 && (
          <div className={style.contextCard}>
            <div className={style.contextCardTitle}>
              <IconRobot />
              <span>该顾客历史跨会话记录</span>
            </div>
            <div className={style.episodeList}>
              {detail.recent_episodes.map((ep) => (
                <div key={ep.conversation_id} className={style.episodeItem}>
                  <div className={style.episodeTitle}>{ep.title}</div>
                  {ep.turns.slice(-2).map((t) => (
                    <div key={`${ep.conversation_id}-${t.turn_order}`} className={style.episodeQ}>
                      问：{t.user_text}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    );
  };

  if (authChecking) {
    return (
      <div className={style.loginPage}>
        <div className={style.loginCard}>
          <div className={style.loginIcon}>
            <IconCustomerService />
          </div>
          <h1 className={style.loginTitle}>正在进入人工顾问工作台…</h1>
          <p className={style.loginSubtitle}>正在校验坐席身份与免登凭证，请稍候</p>
        </div>
      </div>
    );
  }

  if (!authed) {
    return (
      <div className={style.loginPage}>
        <form className={style.loginCard} onSubmit={handleLogin}>
          <div className={style.loginIcon}>
            <IconCustomerService />
          </div>
          <h1 className={style.loginTitle}>暴龙人工顾问工作台</h1>
          <p className={style.loginSubtitle}>
            单人专属人工坐席 · 支持手机微信免登直达与桌面双栏接待
          </p>
          {authError && <div className={style.loginError}>{authError}</div>}
          <Input.Password
            size="large"
            placeholder="请输入工作台口令"
            value={accessKeyInput}
            onChange={setAccessKeyInput}
            autoFocus
          />
          <button
            type="submit"
            className={style.loginSubmitBtn}
            disabled={loginBusy || !accessKeyInput.trim()}
          >
            {loginBusy ? '正在登录…' : '进入人工顾问工作台'}
          </button>
        </form>
      </div>
    );
  }

  const showQueuePane = !isMobileView || !activeCid;
  const showChatPane = !isMobileView || Boolean(activeCid);
  const serviceMode = detail?.conversation.service_mode ?? 'ai';
  const totalOpenCount = counts.pending + counts.active + counts.offline_message;

  return (
    <div className={style.page}>
      <header className={style.topBar}>
        <div className={style.topLeft}>
          <div className={style.brandBadge}>
            <IconCustomerService />
          </div>
          <div className={style.brandMeta}>
            <span className={style.brandTitle}>
              {presence?.display_name || '人工顾问'}工作台
            </span>
            {!isMobileView && (
              <span className={style.brandSub}>
                通道：{presence?.notify_provider || 'mock'} · 自动时段 {presence?.work_hours || '08:30-23:00'}
              </span>
            )}
          </div>
        </div>

        <div className={style.topRight}>
          <Select
            size="small"
            className={style.statusSelect}
            value={presence?.manual_status || 'auto'}
            onChange={(val) => void handleStatusChange(val as ManualAgentStatus)}
          >
            <Select.Option value="auto">
              自动时段（当前{presence?.status === 'online' ? '在线' : presence?.status === 'busy' ? '忙碌' : '离线'}）
            </Select.Option>
            <Select.Option value="online">🟢 手动在线接单</Select.Option>
            <Select.Option value="busy">🟡 手动忙碌排队</Select.Option>
            <Select.Option value="offline">⚪ 手动离线留言</Select.Option>
          </Select>

          <Tooltip content="发送一条微信提醒测试消息">
            <button
              type="button"
              className={style.topActionBtn}
              onClick={() => void handleTestWeChat()}
            >
              <IconNotification />
              {!isMobileView && <span>测试微信</span>}
            </button>
          </Tooltip>

          <Tooltip content={soundEnabled ? '关闭新消息提示音' : '开启新消息提示音'}>
            <button
              type="button"
              className={style.topIconBtn}
              onClick={() => {
                const next = !soundEnabled;
                setSoundEnabled(next);
                saveAgentSoundEnabled(next);
              }}
            >
              {soundEnabled ? <IconSound /> : <IconMute />}
            </button>
          </Tooltip>

          <Tooltip content="退出工作台">
            <button
              type="button"
              className={style.topIconBtn}
              onClick={() => {
                void agentLogout().then(() => setAuthed(false));
              }}
            >
              <IconPoweroff />
            </button>
          </Tooltip>
        </div>
      </header>

      <div className={style.body}>
        {showQueuePane && (
          <aside className={style.queuePane}>
            <div className={style.queueTabs}>
              {(
                [
                  { id: 'open', label: '待处理', badge: totalOpenCount },
                  { id: 'pending', label: '待接入', badge: counts.pending },
                  { id: 'active', label: '服务中', badge: counts.active },
                  { id: 'closed', label: '已结束', badge: 0 },
                ] as Array<{ id: QueueFilter; label: string; badge: number }>
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  className={`${style.queueTab} ${queueFilter === tab.id ? style.queueTabActive : ''}`}
                  onClick={() => setQueueFilter(tab.id)}
                >
                  <span>{tab.label}</span>
                  {tab.badge > 0 && <span className={style.tabBadge}>{tab.badge}</span>}
                </button>
              ))}
              <button
                type="button"
                className={style.refreshBtn}
                title="刷新队列"
                onClick={() => void loadTickets(queueFilter)}
              >
                <IconRefresh />
              </button>
            </div>

            <div className={style.queueList}>
              {loadingTickets && tickets.length === 0 ? (
                <div className={style.emptyHint}>正在加载工单队列…</div>
              ) : tickets.length === 0 ? (
                <div className={style.emptyHint}>
                  当前分类暂无顾客排队，有新转人工时将自动推送到你的个人微信
                </div>
              ) : (
                tickets.map((item) => {
                  const selected = item.conversation_id === activeCid;
                  return (
                    <button
                      key={item.ticket_id}
                      type="button"
                      className={`${style.ticketRow} ${selected ? style.ticketRowActive : ''}`}
                      onClick={() => handleSelectTicket(item.conversation_id)}
                    >
                      <div className={style.ticketRowHead}>
                        <span
                          className={`${style.ticketDot} ${style[`ticketDot_${item.status}`]}`}
                          aria-hidden="true"
                        />
                        <span className={style.ticketTitle}>{item.title}</span>
                        {item.unread_for_agent > 0 && (
                          <span className={style.unreadPill}>{item.unread_for_agent}</span>
                        )}
                      </div>
                      <div className={style.ticketPreview}>
                        {item.last_message_preview || item.reason || '顾客发起了转人工请求'}
                      </div>
                      <div className={style.ticketMeta}>
                        <span className={`${style.statusChip} ${style[`statusChip_${item.status}`]}`}>
                          {ticketStatusLabel(item.status)}
                        </span>
                        <span className={style.ticketTime}>
                          {item.status === 'pending'
                            ? `已等 ${formatWaitDuration(item.created_at, nowTs)}`
                            : formatClockTime(item.updated_at)}
                        </span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </aside>
        )}

        {showChatPane && (
          <main className={style.chatPane}>
            {!activeCid ? (
              <div className={style.chatEmpty}>
                <IconCustomerService className={style.chatEmptyIcon} />
                <p>从左侧选择一位顾客开始接待，或直接点击个人微信收到的提醒卡片进入对应对话。</p>
              </div>
            ) : (
              <>
                <div className={style.chatHeader}>
                  <div className={style.chatHeaderLeft}>
                    {isMobileView && (
                      <button
                        type="button"
                        className={style.backBtn}
                        onClick={() => {
                          setActiveCid(null);
                          navigate(agentHome());
                        }}
                      >
                        <IconLeft />
                        <span>队列{totalOpenCount > 0 ? `(${totalOpenCount})` : ''}</span>
                      </button>
                    )}
                    <div className={style.chatHeaderTitleWrap}>
                      <h2 className={style.chatHeaderTitle}>
                        {detail?.conversation.title || '加载中…'}
                      </h2>
                      <span className={style.chatHeaderMode}>
                        {serviceMode === 'human_active'
                          ? '🟢 人工接管中（AI 已静音）'
                          : serviceMode === 'handoff_pending'
                          ? '🟠 等待你接入（发消息可自动接单）'
                          : '⚪ 当前为 AI 自动接待态'}
                      </span>
                    </div>
                  </div>

                  <div className={style.chatHeaderActions}>
                    <button
                      type="button"
                      className={style.drawerTriggerBtn}
                      onClick={() => setProfileDrawerOpen(true)}
                    >
                      <IconUser />
                      <span>画像</span>
                    </button>

                    {serviceMode !== 'human_active' ? (
                      <button
                        type="button"
                        className={style.acceptPrimaryBtn}
                        disabled={acceptBusy}
                        onClick={() => void handleAccept()}
                      >
                        <IconCheckCircle />
                        <span>{acceptBusy ? '接入中…' : '接入对话'}</span>
                      </button>
                    ) : (
                      <button
                        type="button"
                        className={style.closeHandoffBtn}
                        onClick={() => {
                          setClosingNote(noteText);
                          setCloseModalOpen(true);
                        }}
                      >
                        <span>结束并交还 AI</span>
                      </button>
                    )}
                  </div>
                </div>

                <div className={style.messagesArea} ref={scrollAreaRef}>
                  {loadingDetail && !detail ? (
                    <div className={style.emptyHint}>正在加载对话记录…</div>
                  ) : (
                    (detail?.conversation.turns || []).map((turn: Turn) => {
                      const rtype = turn.responder_type ?? 'ai';
                      const tTime = formatClockTime(turn.created_at);
                      if (rtype === 'system') {
                        return (
                          <div key={turn.turn_id} className={style.sysLine}>
                            <span>{turn.assistant_text}</span>
                          </div>
                        );
                      }
                      const isHuman = rtype === 'human';
                      const hasCustomer = !isHuman && Boolean(turn.user_text || turn.images?.length);
                      const hasReply = rtype !== 'user_only' && Boolean(turn.assistant_text || (isHuman && turn.images?.length));
                      return (
                        <div key={turn.turn_id} className={style.turnGroup}>
                          {hasCustomer && (
                            <div className={style.customerMsgRow}>
                              <div className={style.customerAvatar}>客</div>
                              <div className={style.msgCol}>
                                <div className={style.msgMeta}>
                                  <span className={style.msgSender}>顾客</span>
                                  {tTime && <span className={style.msgTime}>{tTime}</span>}
                                </div>
                                {turn.images && turn.images.length > 0 && (
                                  <div className={style.imgGrid}>
                                    {turn.images.map((img) => (
                                      <img
                                        key={img.id}
                                        src={img.data_url}
                                        alt={img.name}
                                        className={style.thumbImg}
                                        onClick={() => setPreviewImage(img)}
                                      />
                                    ))}
                                  </div>
                                )}
                                {turn.user_text && (
                                  <div className={style.customerBubble}>{turn.user_text}</div>
                                )}
                              </div>
                            </div>
                          )}

                          {hasReply && (
                            <div className={isHuman ? style.advisorMsgRow : style.aiMsgRow}>
                              <div className={style.msgColRight}>
                                <div className={style.msgMetaRight}>
                                  {tTime && <span className={style.msgTime}>{tTime}</span>}
                                  <span className={style.msgSender}>
                                    {isHuman ? `${turn.sender_name || '人工顾问'}（我）` : 'AI 智能助手'}
                                  </span>
                                </div>
                                {isHuman && turn.images && turn.images.length > 0 && (
                                  <div className={style.imgGridRight}>
                                    {turn.images.map((img) => (
                                      <img
                                        key={img.id}
                                        src={img.data_url}
                                        alt={img.name}
                                        className={style.thumbImg}
                                        onClick={() => setPreviewImage(img)}
                                      />
                                    ))}
                                  </div>
                                )}
                                {turn.assistant_text && (
                                  <div className={isHuman ? style.advisorBubble : style.aiBubble}>
                                    <RichMessageText text={turn.assistant_text} />
                                  </div>
                                )}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })
                  )}
                </div>

                <div className={style.composerWrap}>
                  <div className={style.quickBar}>
                    <button
                      type="button"
                      className={style.aiDraftChip}
                      disabled={drafting}
                      onClick={() => void handleDraftReply()}
                    >
                      <IconThunderbolt />
                      <span>{drafting ? 'AI 拟稿中…' : 'AI 帮我拟回复'}</span>
                    </button>
                    {QUICK_REPLIES.map((tpl) => (
                      <button
                        key={tpl}
                        type="button"
                        className={style.quickChip}
                        onClick={() => setComposerText((prev) => (prev ? `${prev} ${tpl}` : tpl))}
                      >
                        {tpl.slice(0, 14)}…
                      </button>
                    ))}
                  </div>

                  {pendingImages.length > 0 && (
                    <div className={style.pendingImgRow}>
                      {pendingImages.map((img) => (
                        <div key={img.id} className={style.pendingImgBox}>
                          <img
                            src={img.data_url}
                            alt={img.name}
                            className={style.pendingThumb}
                            onClick={() => setPreviewImage(img)}
                          />
                          <button
                            type="button"
                            className={style.pendingRemove}
                            onClick={() =>
                              setPendingImages((prev) => prev.filter((i) => i.id !== img.id))
                            }
                          >
                            <IconClose />
                          </button>
                        </div>
                      ))}
                    </div>
                  )}

                  <div className={style.composerBox}>
                    <input
                      ref={fileInputRef}
                      type="file"
                      accept="image/*"
                      multiple
                      className={style.hiddenInput}
                      onChange={handleFileChange}
                    />
                    <button
                      type="button"
                      className={style.attachBtn}
                      title="发送配置单/报价单图片"
                      onClick={() => fileInputRef.current?.click()}
                    >
                      <IconImage />
                    </button>
                    <textarea
                      rows={2}
                      className={style.composerTextarea}
                      placeholder={
                        serviceMode === 'human_active'
                          ? '输入回复内容（Enter 发送，Shift+Enter 换行；输入要点后点「AI 帮我拟回复」可自动润色）'
                          : '直接输入并发送将自动接入该对话并回复顾客…'
                      }
                      value={composerText}
                      onChange={(e) => setComposerText(e.target.value)}
                      onPaste={handlePaste}
                      onCompositionStart={() => {
                        composingRef.current = true;
                      }}
                      onCompositionEnd={() => {
                        composingRef.current = false;
                      }}
                      onKeyDown={handleComposerKeyDown}
                    />
                    <button
                      type="button"
                      className={style.sendReplyBtn}
                      disabled={sending || (!composerText.trim() && pendingImages.length === 0)}
                      onClick={() => void handleSendReply()}
                    >
                      <IconSend />
                      <span>{sending ? '发送中' : '发送'}</span>
                    </button>
                  </div>
                </div>
              </>
            )}
          </main>
        )}

        <aside className={style.contextPane}>{renderContextSidebar()}</aside>
      </div>

      <Drawer
        title="顾客画像与顾问备注"
        visible={profileDrawerOpen}
        width={Math.min(340, window.innerWidth - 24)}
        footer={null}
        onCancel={() => setProfileDrawerOpen(false)}
      >
        {renderContextSidebar()}
      </Drawer>

      <Modal
        title="结束本次人工服务并交还智能助手"
        visible={closeModalOpen}
        okText="确认交还 AI"
        cancelText="继续人工对话"
        confirmLoading={closeBusy}
        onOk={() => void handleCloseHandoff()}
        onCancel={() => setCloseModalOpen(false)}
      >
        <div className={style.modalField}>
          <label>结束告别语（选填，将作为最后一条人工消息发给顾客）</label>
          <Input
            placeholder="例如：有需要下单或再对比其他型号随时叫我，先由智能助手继续陪您。"
            value={closingMsg}
            onChange={setClosingMsg}
            maxLength={300}
          />
        </div>
        <div className={style.modalField}>
          <label>顾问总结备注（选填，自动同步写入顾客长期记忆，AI 后续接手不失忆）</label>
          <Input.TextArea
            placeholder="例如：已推荐拯救者 Y7000P 4060 现货 7999 元，支持 6 期免息。"
            value={closingNote}
            onChange={setClosingNote}
            autoSize={{ minRows: 2, maxRows: 4 }}
            maxLength={1000}
          />
        </div>
      </Modal>

      {previewImage &&
        createPortal(
          <div className={style.lightbox} onClick={() => setPreviewImage(null)}>
            <img src={previewImage.data_url} alt={previewImage.name} className={style.lightboxImg} />
          </div>,
          document.body
        )}
    </div>
  );
}

export default AgentWorkbench;
