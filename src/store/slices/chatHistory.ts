import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import {
  ConversationSummary,
  getSavedSidebarCollapsed,
  saveSidebarCollapsed,
} from '@/services/chatApi';

export const NEW_CHAT_DRAFT_KEY = '__new__';

export interface ChatHistoryState {
  items: ConversationSummary[];
  total: number;
  nextCursor: string | null;
  initialized: boolean;
  loading: boolean;
  loadingMore: boolean;
  searchQuery: string;
  activeCid: string | null;
  sidebarCollapsed: boolean;
  mobileDrawerOpen: boolean;
  draftByCid: Record<string, string>;
}

export interface ConversationGroup {
  key: 'pinned' | 'today' | 'yesterday' | 'week' | 'month' | 'older';
  label: string;
  items: ConversationSummary[];
}

function sortConversations(items: ConversationSummary[]): ConversationSummary[] {
  return items.slice().sort((a, b) => {
    if (a.pinned !== b.pinned) return a.pinned ? -1 : 1;
    if (a.updated_at !== b.updated_at) return b.updated_at - a.updated_at;
    return b.conversation_id.localeCompare(a.conversation_id);
  });
}

export function groupConversationsByTime(items: ConversationSummary[]): ConversationGroup[] {
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const dayMs = 24 * 60 * 60 * 1000;
  const startOfYesterday = startOfToday - dayMs;
  const startOfWeek = startOfToday - 6 * dayMs;
  const startOfMonth = startOfToday - 29 * dayMs;

  const buckets: Record<ConversationGroup['key'], ConversationSummary[]> = {
    pinned: [],
    today: [],
    yesterday: [],
    week: [],
    month: [],
    older: [],
  };

  sortConversations(items).forEach((item) => {
    if (item.pinned) {
      buckets.pinned.push(item);
    } else if (item.updated_at >= startOfToday) {
      buckets.today.push(item);
    } else if (item.updated_at >= startOfYesterday) {
      buckets.yesterday.push(item);
    } else if (item.updated_at >= startOfWeek) {
      buckets.week.push(item);
    } else if (item.updated_at >= startOfMonth) {
      buckets.month.push(item);
    } else {
      buckets.older.push(item);
    }
  });

  const definitions: Array<{ key: ConversationGroup['key']; label: string }> = [
    { key: 'pinned', label: '置顶' },
    { key: 'today', label: '今天' },
    { key: 'yesterday', label: '昨天' },
    { key: 'week', label: '最近 7 天' },
    { key: 'month', label: '最近 30 天' },
    { key: 'older', label: '更早' },
  ];

  return definitions
    .filter((def) => buckets[def.key].length > 0)
    .map((def) => ({
      key: def.key,
      label: def.label,
      items: buckets[def.key],
    }));
}

const initialState: ChatHistoryState = {
  items: [],
  total: 0,
  nextCursor: null,
  initialized: false,
  loading: false,
  loadingMore: false,
  searchQuery: '',
  activeCid: null,
  sidebarCollapsed: getSavedSidebarCollapsed(),
  mobileDrawerOpen: false,
  draftByCid: {},
};

const chatHistorySlice = createSlice({
  name: 'chatHistory',
  initialState,
  reducers: {
    setConversationsPage: (
      state,
      {
        payload,
      }: PayloadAction<{
        items: ConversationSummary[];
        total: number;
        nextCursor: string | null;
        append?: boolean;
      }>
    ) => {
      if (payload.append) {
        const seen = new Set(state.items.map((item) => item.conversation_id));
        const merged = [...state.items];
        payload.items.forEach((item) => {
          if (!seen.has(item.conversation_id)) {
            merged.push(item);
          }
        });
        state.items = sortConversations(merged);
      } else {
        state.items = sortConversations(payload.items);
      }
      state.total = payload.total;
      state.nextCursor = payload.nextCursor;
      state.initialized = true;
    },
    setListLoading: (state, { payload }: PayloadAction<boolean>) => {
      state.loading = payload;
    },
    setLoadingMore: (state, { payload }: PayloadAction<boolean>) => {
      state.loadingMore = payload;
    },
    setSearchQuery: (state, { payload }: PayloadAction<string>) => {
      state.searchQuery = payload;
    },
    setActiveCid: (state, { payload }: PayloadAction<string | null>) => {
      state.activeCid = payload;
    },
    upsertConversation: (state, { payload }: PayloadAction<ConversationSummary>) => {
      const idx = state.items.findIndex((item) => item.conversation_id === payload.conversation_id);
      if (idx === -1) {
        if (!state.searchQuery.trim()) {
          state.items = sortConversations([payload, ...state.items]);
          state.total += 1;
        }
      } else {
        const next = state.items.slice();
        next[idx] = { ...next[idx], ...payload };
        state.items = sortConversations(next);
      }
    },
    removeConversation: (state, { payload }: PayloadAction<string>) => {
      const before = state.items.length;
      state.items = state.items.filter((item) => item.conversation_id !== payload);
      if (state.items.length < before && state.total > 0) {
        state.total -= 1;
      }
      delete state.draftByCid[payload];
    },
    setSidebarCollapsed: (state, { payload }: PayloadAction<boolean>) => {
      state.sidebarCollapsed = payload;
      saveSidebarCollapsed(payload);
    },
    toggleSidebarCollapsed: (state) => {
      state.sidebarCollapsed = !state.sidebarCollapsed;
      saveSidebarCollapsed(state.sidebarCollapsed);
    },
    setMobileDrawerOpen: (state, { payload }: PayloadAction<boolean>) => {
      state.mobileDrawerOpen = payload;
    },
    setDraftForConversation: (
      state,
      { payload }: PayloadAction<{ cid: string | null; text: string }>
    ) => {
      const key = payload.cid ?? NEW_CHAT_DRAFT_KEY;
      if (payload.text) {
        state.draftByCid[key] = payload.text;
      } else {
        delete state.draftByCid[key];
      }
    },
    resetChatHistory: (state) => {
      state.items = [];
      state.total = 0;
      state.nextCursor = null;
      state.initialized = true;
      state.activeCid = null;
      state.draftByCid = {};
    },
  },
});

export const {
  setConversationsPage,
  setListLoading,
  setLoadingMore,
  setSearchQuery,
  setActiveCid,
  upsertConversation,
  removeConversation,
  setSidebarCollapsed,
  toggleSidebarCollapsed,
  setMobileDrawerOpen,
  setDraftForConversation,
  resetChatHistory,
} = chatHistorySlice.actions;

export default chatHistorySlice.reducer;
