import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useDispatch, useSelector } from 'react-redux';
import { useNavigate, useParams } from 'react-router-dom';
import { Drawer, Message } from '@arco-design/web-react';
import { customerConversation, customerHome } from '@/clusterRoutes';
import ConfirmModal from '@/components/ConfirmModal';
import ResizeWrapper from '@/components/ResizeWrapper';
import ChatSidebar from './ChatSidebar';
import MainArea from './MainArea';
import { VoiceGuardHandle } from './MainArea/TextChat';
import { useIsMobile } from '@/utils/utils';
import { useTheme } from '@/utils/theme';
import { RootState } from '@/store';
import {
  NEW_CHAT_DRAFT_KEY,
  removeConversation,
  setActiveCid,
  setConversationsPage,
  setDraftForConversation,
  setListLoading,
  setLoadingMore,
  setMobileDrawerOpen,
  setSearchQuery,
  setSidebarCollapsed,
  toggleSidebarCollapsed,
  upsertConversation,
} from '@/store/slices/chatHistory';
import {
  broadcastHistorySync,
  ChatRequestError,
  ConversationSummary,
  deleteConversation,
  listConversations,
  subscribeHistorySync,
  updateConversation,
} from '@/services/chatApi';
import styles from './index.module.less';

interface ActiveDialogState {
  title: string;
  description: string;
  confirmText: string;
  tone: 'danger' | 'warning';
  onConfirm: () => Promise<void> | void;
  onCancel?: () => void;
}

export default function MainPage() {
  const dispatch = useDispatch();
  const navigate = useNavigate();
  const { conversationId: routeCid } = useParams<{ conversationId?: string }>();
  const isMobile = useIsMobile();
  const { theme, setTheme } = useTheme();

  const {
    items,
    total,
    nextCursor,
    loading,
    loadingMore,
    searchQuery,
    activeCid,
    sidebarCollapsed,
    mobileDrawerOpen,
    draftByCid,
  } = useSelector((state: RootState) => state.chatHistory);

  const [focusSignal, setFocusSignal] = useState(0);
  const [searchFocusSignal, setSearchFocusSignal] = useState(0);
  const [dialog, setDialog] = useState<ActiveDialogState | null>(null);
  const voiceGuardRef = useRef<VoiceGuardHandle | null>(null);
  const searchAbortRef = useRef<AbortController | null>(null);
  const listVersionRef = useRef(0);

  // Keep Redux activeCid synced one-way from URL (/ or /c/:conversationId).
  useEffect(() => {
    dispatch(setActiveCid(routeCid || null));
  }, [routeCid, dispatch]);

  const fetchConversationList = useCallback(
    async (query: string, cursor?: string) => {
      const append = Boolean(cursor);
      if (!append) {
        searchAbortRef.current?.abort();
        searchAbortRef.current = new AbortController();
        dispatch(setListLoading(true));
      } else {
        dispatch(setLoadingMore(true));
      }

      listVersionRef.current += 1;
      const version = listVersionRef.current;
      const signal = !append ? searchAbortRef.current?.signal : undefined;

      try {
        const res = await listConversations({
          q: query,
          limit: 30,
          cursor,
          signal,
        });
        if (signal?.aborted || (!append && version !== listVersionRef.current)) return;
        dispatch(
          setConversationsPage({
            items: res.items,
            total: res.total,
            nextCursor: res.next_cursor,
            append,
          })
        );
      } catch (failure) {
        if (!signal?.aborted) {
          Message.error(failure instanceof ChatRequestError ? failure.message : '加载历史对话失败');
        }
      } finally {
        if (!signal?.aborted) {
          if (append) dispatch(setLoadingMore(false));
          else dispatch(setListLoading(false));
        }
      }
    },
    [dispatch]
  );

  // Debounced load on mount and search query change.
  useEffect(() => {
    const delay = searchQuery.trim() ? 280 : 0;
    const timer = window.setTimeout(() => {
      void fetchConversationList(searchQuery);
    }, delay);
    return () => window.clearTimeout(timer);
  }, [searchQuery, fetchConversationList]);

  // Cross-tab history synchronization.
  useEffect(() => {
    const unsubscribe = subscribeHistorySync((event) => {
      if (event.type === 'deleted' && event.cid) {
        dispatch(removeConversation(event.cid));
        if (event.cid === activeCid) {
          Message.info('当前对话已在其他标签页删除');
          navigate(customerHome(), { replace: true });
        }
        return;
      }
      void fetchConversationList(searchQuery);
    });
    return unsubscribe;
  }, [activeCid, searchQuery, dispatch, navigate, fetchConversationList]);

  const confirmVoiceInterruption = useCallback(async (actionLabel: string): Promise<boolean> => {
    const guard = voiceGuardRef.current;
    if (!guard || !guard.isActive()) return true;
    return new Promise<boolean>((resolve) => {
      setDialog({
        title: '当前正在语音通话',
        description: `当前对话正在进行实时语音通话，${actionLabel}将先结束本次通话，是否继续？`,
        confirmText: '结束通话并继续',
        tone: 'warning',
        onConfirm: async () => {
          await guard.stop();
          setDialog(null);
          resolve(true);
        },
        onCancel: () => {
          setDialog(null);
          resolve(false);
        },
      });
    });
  }, []);

  const handleSelectConversation = useCallback(
    async (cid: string) => {
      if (cid === activeCid) {
        dispatch(setMobileDrawerOpen(false));
        return;
      }
      if (!(await confirmVoiceInterruption('切换对话'))) return;
      dispatch(setActiveCid(cid));
      dispatch(setMobileDrawerOpen(false));
      navigate(customerConversation(cid));
    },
    [activeCid, confirmVoiceInterruption, dispatch, navigate]
  );

  const handleNewChat = useCallback(async () => {
    if (activeCid === null && !routeCid) {
      dispatch(setMobileDrawerOpen(false));
      setFocusSignal((n) => n + 1);
      return;
    }
    if (!(await confirmVoiceInterruption('新建对话'))) return;
    dispatch(setActiveCid(null));
    dispatch(setMobileDrawerOpen(false));
    navigate(customerHome());
    setFocusSignal((n) => n + 1);
  }, [activeCid, routeCid, confirmVoiceInterruption, dispatch, navigate]);

  // Global keyboard shortcuts: Ctrl/Cmd+Shift+O (new chat), Ctrl/Cmd+B (toggle sidebar), Ctrl/Cmd+K (search).
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const mod = event.ctrlKey || event.metaKey;
      if (!mod) return;
      const key = event.key.toLowerCase();
      if (event.shiftKey && key === 'o') {
        event.preventDefault();
        void handleNewChat();
      } else if (!event.shiftKey && !isMobile && key === 'b') {
        event.preventDefault();
        dispatch(toggleSidebarCollapsed());
      } else if (!event.shiftKey && key === 'k') {
        event.preventDefault();
        if (isMobile) {
          dispatch(setMobileDrawerOpen(true));
        } else if (sidebarCollapsed) {
          dispatch(setSidebarCollapsed(false));
        }
        setSearchFocusSignal((n) => n + 1);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [handleNewChat, isMobile, sidebarCollapsed, dispatch]);

  const handleRenameConversation = useCallback(
    async (cid: string, title: string) => {
      const previous = items.find((item) => item.conversation_id === cid);
      if (previous) {
        dispatch(upsertConversation({ ...previous, title, title_source: 'manual' }));
      }
      try {
        const updated = await updateConversation(cid, { title });
        dispatch(upsertConversation(updated));
        broadcastHistorySync({ type: 'refresh' });
      } catch (failure) {
        if (previous) dispatch(upsertConversation(previous));
        Message.error(failure instanceof ChatRequestError ? failure.message : '重命名失败');
      }
    },
    [items, dispatch]
  );

  const handleTogglePin = useCallback(
    async (cid: string, pinned: boolean) => {
      const previous = items.find((item) => item.conversation_id === cid);
      if (previous) {
        dispatch(upsertConversation({ ...previous, pinned }));
      }
      try {
        const updated = await updateConversation(cid, { pinned });
        dispatch(upsertConversation(updated));
        broadcastHistorySync({ type: 'refresh' });
      } catch (failure) {
        if (previous) dispatch(upsertConversation(previous));
        Message.error(failure instanceof ChatRequestError ? failure.message : '更新置顶状态失败');
      }
    },
    [items, dispatch]
  );

  const handleDeleteConversation = useCallback(
    (cid: string) => {
      const target = items.find((item) => item.conversation_id === cid);
      const deletingActiveVoice = cid === activeCid && Boolean(voiceGuardRef.current?.isActive());
      const titleLabel = target?.title || '该对话';

      setDialog({
        title: '删除对话',
        description: deletingActiveVoice
          ? `「${titleLabel}」正在语音通话中，删除将结束通话并永久移除记录，确定继续吗？`
          : `确定删除「${titleLabel}」吗？删除后聊天记录将无法恢复。`,
        confirmText: '确认删除',
        tone: 'danger',
        onConfirm: async () => {
          if (deletingActiveVoice && voiceGuardRef.current) {
            await voiceGuardRef.current.stop();
          }
          try {
            await deleteConversation(cid);
            const remaining = items.filter((item) => item.conversation_id !== cid);
            dispatch(removeConversation(cid));
            broadcastHistorySync({ type: 'deleted', cid });
            setDialog(null);
            Message.success('已删除对话');
            if (cid === activeCid) {
              const fallback = remaining[0]?.conversation_id ?? null;
              dispatch(setActiveCid(fallback));
              navigate(fallback ? customerConversation(fallback) : customerHome(), { replace: true });
            }
          } catch (failure) {
            setDialog(null);
            Message.error(failure instanceof ChatRequestError ? failure.message : '删除失败');
          }
        },
        onCancel: () => setDialog(null),
      });
    },
    [items, activeCid, dispatch, navigate]
  );

  const handleLoadMore = useCallback(() => {
    if (!nextCursor || loadingMore || loading) return;
    void fetchConversationList(searchQuery, nextCursor);
  }, [nextCursor, loadingMore, loading, searchQuery, fetchConversationList]);

  const handleToggleSidebar = useCallback(() => {
    if (isMobile) {
      dispatch(setMobileDrawerOpen(!mobileDrawerOpen));
    } else {
      dispatch(toggleSidebarCollapsed());
    }
  }, [isMobile, mobileDrawerOpen, dispatch]);

  const handleConversationCreated = useCallback(
    (summary: ConversationSummary) => {
      dispatch(upsertConversation(summary));
      dispatch(setActiveCid(summary.conversation_id));
      navigate(customerConversation(summary.conversation_id), { replace: true });
      broadcastHistorySync({ type: 'refresh' });
    },
    [dispatch, navigate]
  );

  const handleConversationUpdated = useCallback(
    (summary: ConversationSummary) => {
      dispatch(upsertConversation(summary));
    },
    [dispatch]
  );

  const handleConversationMissing = useCallback(
    (cid: string) => {
      dispatch(removeConversation(cid));
      Message.warning('该对话不存在或已被删除');
      if (activeCid === cid) {
        dispatch(setActiveCid(null));
        navigate(customerHome(), { replace: true });
      }
    },
    [activeCid, dispatch, navigate]
  );

  const handleDraftChange = useCallback(
    (cid: string | null, text: string) => {
      dispatch(setDraftForConversation({ cid, text }));
    },
    [dispatch]
  );

  const activeTitle = useMemo(
    () => items.find((item) => item.conversation_id === activeCid)?.title,
    [items, activeCid]
  );
  const currentDraft = draftByCid[activeCid ?? NEW_CHAT_DRAFT_KEY] ?? '';

  const sidebarNode = (
    <ChatSidebar
      items={items}
      total={total}
      activeCid={activeCid}
      loading={loading}
      loadingMore={loadingMore}
      hasMore={Boolean(nextCursor)}
      searchQuery={searchQuery}
      searchFocusSignal={searchFocusSignal}
      isMobile={isMobile}
      theme={theme}
      onThemeChange={setTheme}
      onSearchChange={(value) => dispatch(setSearchQuery(value))}
      onSelect={(cid) => {
        void handleSelectConversation(cid);
      }}
      onNewChat={() => {
        void handleNewChat();
      }}
      onRename={handleRenameConversation}
      onTogglePin={handleTogglePin}
      onDelete={handleDeleteConversation}
      onLoadMore={handleLoadMore}
      onCollapse={handleToggleSidebar}
    />
  );

  return (
    <ResizeWrapper className={styles.container}>
      <div className={`${styles.workspace} ${isMobile ? styles.workspaceMobile : ''}`}>
        {!isMobile && (
          <div className={`${styles.sidebarArea} ${sidebarCollapsed ? styles.collapsed : ''}`}>
            {sidebarNode}
          </div>
        )}
        <main
          className={`${styles.mainArea} ${
            sidebarCollapsed || isMobile ? styles.mainAreaExpanded : ''
          }`}
        >
          <MainArea
            activeCid={activeCid}
            activeTitle={activeTitle}
            initialDraft={currentDraft}
            sidebarCollapsed={sidebarCollapsed}
            isMobile={isMobile}
            focusSignal={focusSignal}
            voiceGuardRef={voiceGuardRef}
            onToggleSidebar={handleToggleSidebar}
            onNewChat={() => {
              void handleNewChat();
            }}
            onDraftChange={handleDraftChange}
            onConversationCreated={handleConversationCreated}
            onConversationUpdated={handleConversationUpdated}
            onConversationMissing={handleConversationMissing}
          />
        </main>
      </div>

      {isMobile && (
        <Drawer
          visible={mobileDrawerOpen}
          placement="left"
          width={292}
          headerStyle={{ display: 'none' }}
          bodyStyle={{ padding: 0, height: '100%' }}
          footer={null}
          onCancel={() => dispatch(setMobileDrawerOpen(false))}
        >
          {sidebarNode}
        </Drawer>
      )}

      <ConfirmModal
        visible={Boolean(dialog)}
        title={dialog?.title ?? ''}
        description={dialog?.description ?? ''}
        confirmText={dialog?.confirmText}
        tone={dialog?.tone}
        onConfirm={() => dialog?.onConfirm()}
        onCancel={() => {
          if (dialog?.onCancel) dialog.onCancel();
          else setDialog(null);
        }}
      />
    </ResizeWrapper>
  );
}
