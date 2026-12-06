import { KeyboardEvent, UIEvent, useEffect, useMemo, useRef, useState } from 'react';
import { Dropdown, Menu, Spin, Tooltip } from '@arco-design/web-react';
import {
  IconCheck,
  IconClose,
  IconDelete,
  IconEdit,
  IconMenuFold,
  IconMessage,
  IconMoon,
  IconMore,
  IconPlus,
  IconPushpin,
  IconSearch,
  IconSun,
  IconVoice,
} from '@arco-design/web-react/icon';
import BrandMark from '@/components/BrandMark';
import UserAvatar from '@/components/UserAvatar';
import { ConversationSummary } from '@/services/chatApi';
import { groupConversationsByTime } from '@/store/slices/chatHistory';
import { formatSidebarTime } from '@/utils/formatTime';
import { ThemeMode } from '@/utils/theme';
import styles from './index.module.less';

interface ChatSidebarProps {
  items: ConversationSummary[];
  total: number;
  activeCid: string | null;
  loading: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  searchQuery: string;
  searchFocusSignal: number;
  isMobile: boolean;
  theme: ThemeMode;
  onThemeChange: (mode: ThemeMode) => void;
  onSearchChange: (value: string) => void;
  onSelect: (cid: string) => void;
  onNewChat: () => void;
  onRename: (cid: string, title: string) => Promise<void>;
  onTogglePin: (cid: string, pinned: boolean) => Promise<void>;
  onDelete: (cid: string) => void;
  onLoadMore: () => void;
  onCollapse?: () => void;
}

export default function ChatSidebar({
  items,
  total,
  activeCid,
  loading,
  loadingMore,
  hasMore,
  searchQuery,
  searchFocusSignal,
  isMobile,
  theme,
  onThemeChange,
  onSearchChange,
  onSelect,
  onNewChat,
  onRename,
  onTogglePin,
  onDelete,
  onLoadMore,
  onCollapse,
}: ChatSidebarProps) {
  const [editingCid, setEditingCid] = useState<string | null>(null);
  const [editingTitle, setEditingTitle] = useState('');
  const [savingRename, setSavingRename] = useState(false);
  const [openMenuCid, setOpenMenuCid] = useState<string | null>(null);
  const editInputRef = useRef<HTMLInputElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);

  const groups = useMemo(() => groupConversationsByTime(items), [items]);
  const hasSearch = Boolean(searchQuery.trim());

  useEffect(() => {
    if (editingCid && editInputRef.current) {
      editInputRef.current.focus();
      editInputRef.current.select();
    }
  }, [editingCid]);

  useEffect(() => {
    if (searchFocusSignal > 0) {
      window.setTimeout(() => {
        searchInputRef.current?.focus();
        searchInputRef.current?.select();
      }, 40);
    }
  }, [searchFocusSignal]);

  const startRename = (item: ConversationSummary) => {
    setEditingCid(item.conversation_id);
    setEditingTitle(item.title);
  };

  const cancelRename = () => {
    setEditingCid(null);
    setEditingTitle('');
  };

  const commitRename = async (item: ConversationSummary) => {
    if (savingRename || editingCid !== item.conversation_id) return;
    const trimmed = editingTitle.trim();
    if (!trimmed || trimmed === item.title) {
      cancelRename();
      return;
    }
    setSavingRename(true);
    try {
      await onRename(item.conversation_id, trimmed);
      cancelRename();
    } finally {
      setSavingRename(false);
    }
  };

  const handleEditKeyDown = (event: KeyboardEvent<HTMLInputElement>, item: ConversationSummary) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      void commitRename(item);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      cancelRename();
    }
  };

  const handleSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === 'Escape' && searchQuery) {
      event.preventDefault();
      onSearchChange('');
    }
  };

  const handleListScroll = (event: UIEvent<HTMLDivElement>) => {
    if (!hasMore || loadingMore || loading) return;
    const target = event.currentTarget;
    if (target.scrollHeight - target.scrollTop - target.clientHeight < 72) {
      onLoadMore();
    }
  };

  return (
    <aside className={`${styles.sidebar} ${isMobile ? styles.mobile : ''}`} aria-label="历史对话">
      <div className={styles.brandBar}>
        <div className={styles.brandLockup}>
          <BrandMark size={32} />
          <div className={styles.brandCopy}>
            <span className={styles.brandName}>产品客服助手</span>
            <span className={styles.brandSub}>
              <span className={styles.brandOnlineDot} aria-hidden="true" />
              暴龙产品顾问
            </span>
          </div>
        </div>
        {onCollapse && (
          <Tooltip content={isMobile ? '关闭侧栏' : '收起侧边栏 (Ctrl+B)'}>
            <button
              type="button"
              className={styles.collapseBtn}
              aria-label={isMobile ? '关闭侧栏' : '收起侧边栏'}
              onClick={onCollapse}
            >
              {isMobile ? <IconClose /> : <IconMenuFold />}
            </button>
          </Tooltip>
        )}
      </div>

      <div className={styles.actionArea}>
        <button type="button" className={styles.newChatBtn} onClick={onNewChat}>
          <span className={styles.newChatLeft}>
            <span className={styles.newChatIconWrap}>
              <IconPlus className={styles.newChatIcon} />
            </span>
            <span>新建对话</span>
          </span>
          {!isMobile && <kbd className={styles.shortcutCap}>Ctrl⇧O</kbd>}
        </button>

        <div className={styles.searchBox}>
          <IconSearch className={styles.searchIcon} />
          <input
            ref={searchInputRef}
            type="text"
            className={styles.searchInput}
            placeholder="搜索历史对话…"
            aria-label="搜索历史对话"
            value={searchQuery}
            onChange={(event) => onSearchChange(event.target.value)}
            onKeyDown={handleSearchKeyDown}
          />
          {searchQuery ? (
            <button
              type="button"
              className={styles.clearBtn}
              aria-label="清空搜索"
              onClick={() => onSearchChange('')}
            >
              <IconClose />
            </button>
          ) : (
            !isMobile && <kbd className={styles.searchCap}>Ctrl K</kbd>
          )}
        </div>
      </div>

      <div className={styles.list} onScroll={handleListScroll}>
        {loading && items.length === 0 ? (
          <div className={styles.skeletonList} aria-label="正在加载历史记录">
            <div className={styles.skeletonLabel} />
            <div className={styles.skeletonRow} />
            <div className={styles.skeletonRowShort} />
            <div className={styles.skeletonRow} />
          </div>
        ) : groups.length === 0 ? (
          <div className={styles.stateBox}>
            <div className={styles.emptyIconWrap}>
              <IconMessage className={styles.emptyIcon} />
            </div>
            {hasSearch ? (
              <>
                <span className={styles.emptyText}>未找到匹配的对话</span>
                <button
                  type="button"
                  className={styles.clearSearchBtn}
                  onClick={() => onSearchChange('')}
                >
                  清空搜索
                </button>
              </>
            ) : (
              <span className={styles.emptyText}>暂无历史对话，发送首条消息即可自动保存</span>
            )}
          </div>
        ) : (
          <>
            {groups.map((group) => (
              <div key={group.key} className={styles.group}>
                <div className={styles.groupLabel}>
                  {group.key === 'pinned' && <IconPushpin className={styles.pinLabelIcon} />}
                  <span>{group.label}</span>
                </div>
                {group.items.map((item) => {
                  const isActive = item.conversation_id === activeCid;
                  const isEditing = editingCid === item.conversation_id;
                  const isMenuOpen = openMenuCid === item.conversation_id;
                  const timeLabel = formatSidebarTime(item.updated_at);

                  return (
                    <div
                      key={item.conversation_id}
                      className={`${styles.item} ${isActive ? styles.active : ''} ${
                        isMenuOpen ? styles.itemMenuOpen : ''
                      }`}
                      onClick={() => {
                        if (!isEditing) onSelect(item.conversation_id);
                      }}
                    >
                      {isEditing ? (
                        <div
                          className={styles.editRow}
                          onClick={(event) => event.stopPropagation()}
                        >
                          <input
                            ref={editInputRef}
                            className={styles.editInput}
                            maxLength={60}
                            disabled={savingRename}
                            value={editingTitle}
                            onChange={(event) => setEditingTitle(event.target.value)}
                            onKeyDown={(event) => handleEditKeyDown(event, item)}
                            onBlur={() => {
                              void commitRename(item);
                            }}
                          />
                          <button
                            type="button"
                            className={styles.editAction}
                            aria-label="保存标题"
                            onMouseDown={(event) => event.preventDefault()}
                            onClick={() => {
                              void commitRename(item);
                            }}
                          >
                            <IconCheck />
                          </button>
                          <button
                            type="button"
                            className={styles.editAction}
                            aria-label="取消重命名"
                            onMouseDown={(event) => event.preventDefault()}
                            onClick={cancelRename}
                          >
                            <IconClose />
                          </button>
                        </div>
                      ) : (
                        <>
                          <div className={styles.itemMain}>
                            {item.is_generating && (
                              <span className={styles.generatingDot} title="助手正在回复中" />
                            )}
                            <div className={styles.itemCopy}>
                              <Tooltip content={item.title} mini position="right">
                                <span className={styles.itemTitle}>{item.title}</span>
                              </Tooltip>
                              {hasSearch && item.last_message_preview && (
                                <span className={styles.itemPreview}>
                                  {item.last_message_preview}
                                </span>
                              )}
                            </div>
                          </div>

                          <div
                            className={styles.itemRight}
                            onClick={(event) => event.stopPropagation()}
                          >
                            <div className={styles.itemMeta}>
                              {item.has_voice && (
                                <Tooltip content="包含语音对话" mini>
                                  <span className={styles.voiceBadge} aria-label="包含语音对话">
                                    <IconVoice />
                                  </span>
                                </Tooltip>
                              )}
                              {timeLabel && <span className={styles.itemTime}>{timeLabel}</span>}
                            </div>

                            <Dropdown
                              trigger="click"
                              position="br"
                              onVisibleChange={(visible) => {
                                setOpenMenuCid(visible ? item.conversation_id : null);
                              }}
                              droplist={
                                <Menu
                                  onClickMenuItem={(key) => {
                                    setOpenMenuCid(null);
                                    if (key === 'pin') {
                                      void onTogglePin(item.conversation_id, !item.pinned);
                                    } else if (key === 'rename') {
                                      startRename(item);
                                    } else if (key === 'delete') {
                                      onDelete(item.conversation_id);
                                    }
                                  }}
                                >
                                  <Menu.Item key="pin">
                                    <IconPushpin style={{ marginRight: 8, fontSize: 13 }} />
                                    {item.pinned ? '取消置顶' : '置顶对话'}
                                  </Menu.Item>
                                  <Menu.Item key="rename">
                                    <IconEdit style={{ marginRight: 8, fontSize: 13 }} />
                                    重命名
                                  </Menu.Item>
                                  <Menu.Item key="delete" className={styles.dangerMenuItem}>
                                    <IconDelete style={{ marginRight: 8, fontSize: 13 }} />
                                    删除对话
                                  </Menu.Item>
                                </Menu>
                              }
                            >
                              <button
                                type="button"
                                className={styles.moreBtn}
                                aria-label="更多操作"
                              >
                                <IconMore />
                              </button>
                            </Dropdown>
                          </div>
                        </>
                      )}
                    </div>
                  );
                })}
              </div>
            ))}
            {loadingMore && (
              <div className={styles.loadingMore}>
                <Spin size={14} />
                <span>加载更多…</span>
              </div>
            )}
          </>
        )}
      </div>

      <div className={styles.footer}>
        <div className={styles.footerUser}>
          <UserAvatar size={28} />
          <div className={styles.footerMeta}>
            <span className={styles.footerName}>我</span>
            <span className={styles.footerText}>
              {total > 0 ? `共 ${total} 条历史对话` : '对话自动保存在本地'}
            </span>
          </div>
        </div>

        <div className={styles.themeSwitch} role="group" aria-label="外观主题">
          <Tooltip content="浅瓷白" mini>
            <button
              type="button"
              className={`${styles.themeBtn} ${theme === 'light' ? styles.themeBtnActive : ''}`}
              aria-label="切换浅色主题"
              aria-pressed={theme === 'light'}
              onClick={() => onThemeChange('light')}
            >
              <IconSun />
            </button>
          </Tooltip>
          <Tooltip content="曜石暗黑" mini>
            <button
              type="button"
              className={`${styles.themeBtn} ${theme === 'dark' ? styles.themeBtnActive : ''}`}
              aria-label="切换暗黑主题"
              aria-pressed={theme === 'dark'}
              onClick={() => onThemeChange('dark')}
            >
              <IconMoon />
            </button>
          </Tooltip>
        </div>
      </div>
    </aside>
  );
}
