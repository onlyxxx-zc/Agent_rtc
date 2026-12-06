import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ConversationSnapshot } from '@/services/chatApi';
import {
  applyBotStage,
  applyBotSubtitle,
  applyRemoteAudioActivity,
  BotStageEvent,
  BotSubtitlePacket,
  createSyncEntry,
  freezeInterrupted,
  getSyncRenderView,
  markVoiceSessionActive,
  settleEntry,
  SyncEntry,
  SyncRenderView,
  tickSyncEntry,
  turnSyncKey,
  updateSyncCanonical,
  welcomeSyncKey,
} from './voiceTextSync';
import { VoiceSyncCallbacks } from './useChatVoice';

export interface VoiceTextSyncHandle {
  callbacks: VoiceSyncCallbacks;
  renderTick: number;
  getWelcomeView: (voiceSessionId: string) => SyncRenderView | null;
  getTurnView: (turnId: string) => SyncRenderView | null;
  isExpanded: (key: string) => boolean;
  expand: (key: string) => void;
}

export default function useVoiceTextSync(
  activeCid: string | null,
  view: ConversationSnapshot
): VoiceTextSyncHandle {
  const entriesRef = useRef<Map<string, SyncEntry>>(new Map());
  const activeKeyRef = useRef<string | null>(null);
  const liveSessionRef = useRef<string | null>(null);
  const knownTurnIdsRef = useRef<Set<string>>(new Set());
  const latestTurnsRef = useRef(view.turns);
  latestTurnsRef.current = view.turns;

  const prevCidRef = useRef<string | null>(activeCid);
  const rafRef = useRef<number | null>(null);
  const [renderTick, setRenderTick] = useState(0);
  const [expandedKeys, setExpandedKeys] = useState<Record<string, boolean>>({});

  const bumpRender = useCallback(() => {
    setRenderTick((tick) => tick + 1);
  }, []);

  const stopLoop = useCallback(() => {
    if (rafRef.current !== null) {
      window.cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
  }, []);

  const hasAnimatedEntry = useCallback(() => {
    let active = false;
    entriesRef.current.forEach((entry) => {
      if (entry.status === 'waiting_audio' || entry.status === 'syncing') {
        active = true;
      }
    });
    return active;
  }, []);

  const ensureLoop = useCallback(() => {
    if (rafRef.current !== null || !hasAnimatedEntry()) return;

    const step = () => {
      rafRef.current = null;
      const now = Date.now();
      let changedVisual = false;
      let stillActive = false;

      entriesRef.current.forEach((prev, key) => {
        if (prev.status !== 'waiting_audio' && prev.status !== 'syncing') {
          return;
        }
        const next = tickSyncEntry(prev, now);
        entriesRef.current.set(key, next);
        if (
          next.status !== prev.status ||
          Math.round(next.displayedChars) !== Math.round(prev.displayedChars)
        ) {
          changedVisual = true;
        }
        if (next.status === 'waiting_audio' || next.status === 'syncing') {
          stillActive = true;
        }
      });

      if (changedVisual) {
        bumpRender();
      }
      if (stillActive) {
        rafRef.current = window.requestAnimationFrame(step);
      }
    };

    rafRef.current = window.requestAnimationFrame(step);
  }, [bumpRender, hasAnimatedEntry]);

  // Reset sync state when switching away from an existing conversation (preserve lazy null -> cid creation).
  useEffect(() => {
    const previousCid = prevCidRef.current;
    prevCidRef.current = activeCid;
    if (previousCid === null || previousCid === activeCid) {
      return;
    }
    stopLoop();
    entriesRef.current.clear();
    activeKeyRef.current = null;
    liveSessionRef.current = null;
    knownTurnIdsRef.current.clear();
    setExpandedKeys({});
    bumpRender();
  }, [activeCid, bumpRender, stopLoop]);

  useEffect(() => {
    return () => {
      stopLoop();
    };
  }, [stopLoop]);

  // Keep sync entries aligned with SSE snapshot / deltas.
  useEffect(() => {
    const liveSessionId = liveSessionRef.current;
    const now = Date.now();
    let changed = false;

    if (liveSessionId) {
      const liveWelcomeKey = welcomeSyncKey(liveSessionId);
      const liveVoice = view.voice_sessions.find((item) => item.id === liveSessionId);
      if (liveVoice?.welcome_text && entriesRef.current.has(liveWelcomeKey)) {
        const prev = entriesRef.current.get(liveWelcomeKey)!;
        if (prev.canonicalText !== liveVoice.welcome_text) {
          entriesRef.current.set(
            liveWelcomeKey,
            updateSyncCanonical(prev, liveVoice.welcome_text, true)
          );
          changed = true;
        }
      }
    }

    view.turns.forEach((turn) => {
      const key = turnSyncKey(turn.turn_id);
      const isNewTurn = !knownTurnIdsRef.current.has(turn.turn_id);
      if (isNewTurn) {
        knownTurnIdsRef.current.add(turn.turn_id);
        if (liveSessionId) {
          // Finalize prior active item (e.g. welcome or earlier turn) before starting the new turn.
          const prevKey = activeKeyRef.current;
          if (prevKey && prevKey !== key) {
            const prevEntry = entriesRef.current.get(prevKey);
            if (prevEntry && prevEntry.status !== 'settled' && prevEntry.status !== 'interrupted') {
              const settledOrFrozen =
                prevEntry.kind === 'welcome' || prevEntry.status === 'waiting_audio'
                  ? settleEntry(prevEntry)
                  : freezeInterrupted(prevEntry);
              entriesRef.current.set(prevKey, settledOrFrozen);
            }
          }

          const created = createSyncEntry({
            key,
            kind: turn.input_type === 'voice' ? 'voice_turn' : 'text_turn',
            voiceSessionId: liveSessionId,
            canonicalText: turn.assistant_text,
            canonicalComplete: turn.status !== 'generating',
            now,
          });
          const initialized = updateSyncCanonical(
            created,
            turn.assistant_text,
            turn.status !== 'generating',
            {
              forceSettle: turn.status === 'failed' || turn.error === 'playback_failed',
              cancelled: turn.status === 'cancelled',
            }
          );
          entriesRef.current.set(key, initialized);
          activeKeyRef.current = key;
          changed = true;
        }
        return;
      }

      const existing = entriesRef.current.get(key);
      if (!existing) return;
      const next = updateSyncCanonical(
        existing,
        turn.assistant_text,
        turn.status !== 'generating',
        {
          forceSettle: turn.status === 'failed' || turn.error === 'playback_failed',
          cancelled: turn.status === 'cancelled',
        }
      );
      if (
        next.canonicalText !== existing.canonicalText ||
        next.canonicalComplete !== existing.canonicalComplete ||
        next.status !== existing.status ||
        next.targetChars !== existing.targetChars
      ) {
        entriesRef.current.set(key, next);
        changed = true;
      }
    });

    if (changed) {
      bumpRender();
      ensureLoop();
    }
  }, [bumpRender, ensureLoop, view.turns, view.voice_sessions]);

  const callbacks = useMemo<VoiceSyncCallbacks>(
    () => ({
      onVoiceSessionStarted: ({ voiceSessionId, mode, welcomeText, speechRate }) => {
        if (mode !== 'rtc') {
          liveSessionRef.current = null;
          return;
        }
        const now = Date.now();
        liveSessionRef.current = voiceSessionId;
        knownTurnIdsRef.current = new Set(latestTurnsRef.current.map((turn) => turn.turn_id));
        const key = welcomeSyncKey(voiceSessionId);
        entriesRef.current.set(
          key,
          createSyncEntry({
            key,
            kind: 'welcome',
            voiceSessionId,
            canonicalText: welcomeText || '',
            canonicalComplete: true,
            now,
            speechRate: speechRate ?? 0,
          })
        );
        activeKeyRef.current = key;
        bumpRender();
        ensureLoop();
      },

      onVoiceSessionActive: (voiceSessionId) => {
        const key = welcomeSyncKey(voiceSessionId);
        const prev = entriesRef.current.get(key);
        if (!prev) return;
        const next = markVoiceSessionActive(prev, Date.now());
        if (next === prev) return;
        entriesRef.current.set(key, next);
        ensureLoop();
      },

      onVoiceSessionEnded: (voiceSessionId) => {
        const targetId = voiceSessionId ?? liveSessionRef.current;
        if (liveSessionRef.current === targetId) {
          liveSessionRef.current = null;
        }
        let changed = false;
        entriesRef.current.forEach((entry, key) => {
          if (
            (!targetId || entry.voiceSessionId === targetId) &&
            (entry.status === 'waiting_audio' || entry.status === 'syncing')
          ) {
            entriesRef.current.set(key, settleEntry(entry));
            changed = true;
          }
        });
        activeKeyRef.current = null;
        if (!hasAnimatedEntry()) {
          stopLoop();
        }
        if (changed) bumpRender();
      },

      onBotSubtitle: (packet: BotSubtitlePacket) => {
        const key = activeKeyRef.current;
        if (!key) return;
        const prev = entriesRef.current.get(key);
        if (!prev) return;
        const next = applyBotSubtitle(prev, packet);
        if (next === prev) return;
        entriesRef.current.set(key, next);
        if (
          next.status !== prev.status ||
          Math.round(next.displayedChars) !== Math.round(prev.displayedChars) ||
          next.targetChars !== prev.targetChars
        ) {
          bumpRender();
        }
        ensureLoop();
      },

      onBotStage: (event: BotStageEvent) => {
        const key = activeKeyRef.current;
        if (!key) return;
        const prev = entriesRef.current.get(key);
        if (!prev) return;
        const next = applyBotStage(prev, event);
        if (next === prev) return;
        entriesRef.current.set(key, next);
        if (
          next.status !== prev.status ||
          Math.round(next.displayedChars) !== Math.round(prev.displayedChars)
        ) {
          bumpRender();
        }
        ensureLoop();
      },

      onRemoteAudioActivity: (voiceSessionId: string, audible: boolean) => {
        const key = activeKeyRef.current;
        if (!key) return;
        const prev = entriesRef.current.get(key);
        if (!prev) return;
        const next = applyRemoteAudioActivity(prev, voiceSessionId, audible, Date.now());
        if (next === prev) return;
        entriesRef.current.set(key, next);
        if (
          next.status !== prev.status ||
          Math.round(next.displayedChars) !== Math.round(prev.displayedChars)
        ) {
          bumpRender();
        }
        ensureLoop();
      },
    }),
    [bumpRender, ensureLoop, hasAnimatedEntry, stopLoop]
  );

  const getWelcomeView = useCallback((voiceSessionId: string): SyncRenderView | null => {
    const entry = entriesRef.current.get(welcomeSyncKey(voiceSessionId));
    return entry ? getSyncRenderView(entry) : null;
  }, []);

  const getTurnView = useCallback((turnId: string): SyncRenderView | null => {
    const entry = entriesRef.current.get(turnSyncKey(turnId));
    return entry ? getSyncRenderView(entry) : null;
  }, []);

  const isExpanded = useCallback((key: string) => Boolean(expandedKeys[key]), [expandedKeys]);

  const expand = useCallback((key: string) => {
    setExpandedKeys((prev) => (prev[key] ? prev : { ...prev, [key]: true }));
  }, []);

  return {
    callbacks,
    renderTick,
    getWelcomeView,
    getTurnView,
    isExpanded,
    expand,
  };
}
