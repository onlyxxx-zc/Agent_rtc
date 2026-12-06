export type VoicePlaybackStage =
  | 'idle'
  | 'listening'
  | 'thinking'
  | 'speaking'
  | 'interrupted'
  | 'finished'
  | 'error';

export interface BotSubtitlePacket {
  voiceSessionId: string;
  text: string;
  definite: boolean;
  paragraph: boolean;
  roundId?: number;
  sequence?: number;
  receivedAt: number;
}

export interface BotStageEvent {
  voiceSessionId: string;
  stage: VoicePlaybackStage;
  roundId?: number;
  eventTime?: number;
  receivedAt: number;
}

export type SyncItemKind = 'welcome' | 'voice_turn' | 'text_turn';

export type SyncStatus = 'waiting_audio' | 'syncing' | 'interrupted' | 'settled';

export interface SyncEntry {
  key: string;
  kind: SyncItemKind;
  voiceSessionId: string;
  canonicalText: string;
  canonicalComplete: boolean;
  status: SyncStatus;

  activeRoundId: number | null;
  lastSubvSeq: number;
  committedSubv: string;
  currentClauseSubv: string;
  hasSubvAnchor: boolean;

  displayedChars: number;
  targetChars: number;
  floorChars: number;

  createdAt: number;
  welcomeStartedAt: number | null;
  speechSignaledAt: number | null;
  audioStartedAt: number | null;
  remoteAudioStarted: boolean;
  remoteAudioActive: boolean;
  lastRemoteAudioAt: number | null;
  serverFinishedAt: number | null;
  speechRate: number;
  firstSubvAt: number | null;
  lastSubvAt: number | null;
  finishGraceUntil: number | null;
  lastTickAt: number;
}

export interface SyncRenderView {
  text: string;
  status: SyncStatus;
  hasHiddenTail: boolean;
  hiddenTail: string;
  usingSubtitleFallback: boolean;
}

const PUNCT_OR_SPACE_RE = /[\s\u3000,.!?;:，。！？；：、"'“”‘’（）()【】[\]{}《》<>·—\-_~`*#]/;
const TRAILING_PUNCT_RE = /[,.!?;:，。！？；：、”’）)】\]》]/;
const CN_DIGIT_MAP: Record<string, string> = {
  零: '0',
  〇: '0',
  一: '1',
  二: '2',
  两: '2',
  三: '3',
  四: '4',
  五: '5',
  六: '6',
  七: '7',
  八: '8',
  九: '9',
};

const BASE_FALLBACK_CPS = 5.2;
const WELCOME_BASE_UPS = 5.8;
const WELCOME_SUBV_GRACE_MS = 260;
const WELCOME_AUDIO_RENDER_GRACE_MS = 250;
const WELCOME_WAITING_TIMEOUT_MS = 4000;
const INTRA_CLAUSE_CPS = 6.4;
const MAX_CATCHUP_CPS = 24;
const FLOOR_CATCHUP_SECONDS = 0.18;
const SPEAKING_SUBV_GRACE_MS = 140;
const INTER_SEGMENT_GRACE_MS = 950;
const WAITING_AUDIO_TIMEOUT_MS = 4500;
const SUBV_STALL_FALLBACK_MS = 3200;

const CLAUSE_PAUSE_RE = /[，,、；;：:]/;
const SENTENCE_PAUSE_RE = /[。！？!?]/;

function charSpeechWeight(ch: string): number {
  if (!ch) return 1;
  if (/\s/.test(ch)) return 0.35;
  if (SENTENCE_PAUSE_RE.test(ch)) return 2.0;
  if (CLAUSE_PAUSE_RE.test(ch)) return 1.6;
  return 1.0;
}

function welcomeSpeedFactor(speechRate: number): number {
  const clamped = Math.max(-50, Math.min(100, Number.isFinite(speechRate) ? speechRate : 0));
  return 1 + clamped / 100;
}

interface NormalizedMap {
  norm: string;
  endPositions: number[];
}

function normalizeChar(ch: string): string {
  const lower = ch.toLowerCase();
  return CN_DIGIT_MAP[lower] ?? lower;
}

function buildNormalizedMap(text: string): NormalizedMap {
  let norm = '';
  const endPositions: number[] = [];
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (PUNCT_OR_SPACE_RE.test(ch)) continue;
    norm += normalizeChar(ch);
    let end = i + 1;
    while (end < text.length && TRAILING_PUNCT_RE.test(text[end])) {
      end += 1;
    }
    endPositions.push(end);
  }
  return { norm, endPositions };
}

function findClosestOccurrence(
  haystack: string,
  needle: string,
  startIdx: number,
  endIdx: number,
  expectedEndIdx: number
): number {
  let bestEnd = -1;
  let bestDist = Infinity;
  let pos = haystack.indexOf(needle, startIdx);
  while (pos !== -1 && pos + needle.length <= endIdx) {
    const candidateEnd = pos + needle.length;
    const dist = Math.abs(candidateEnd - expectedEndIdx);
    if (dist < bestDist) {
      bestDist = dist;
      bestEnd = candidateEnd;
    }
    pos = haystack.indexOf(needle, pos + 1);
  }
  return bestEnd;
}

/**
 * Maps TTS-aligned spoken subtitle progress (`spoken`) onto an exact character
 * offset inside the canonical LLM text (`canonical`). Monotonically advances
 * from `prevTarget` while tolerating TTS number/symbol normalization.
 */
export function alignSubtitleToCanonical(
  canonical: string,
  spoken: string,
  prevTarget: number
): number {
  if (!canonical) return 0;
  const clampedPrev = Math.max(0, Math.min(prevTarget, canonical.length));
  if (!spoken.trim()) return clampedPrev;

  const cMap = buildNormalizedMap(canonical);
  const sMap = buildNormalizedMap(spoken);
  if (!cMap.norm.length || !sMap.norm.length) return clampedPrev;

  // Locate the normalized index corresponding to prevTarget.
  let prevNormIdx = 0;
  while (prevNormIdx < cMap.endPositions.length && cMap.endPositions[prevNormIdx] <= clampedPrev) {
    prevNormIdx += 1;
  }

  const expectedNormEnd = Math.min(cMap.norm.length, Math.max(prevNormIdx + 1, sMap.norm.length));
  const searchStart = Math.max(0, prevNormIdx - 2);
  const deltaNorm = Math.max(1, sMap.norm.length - prevNormIdx);
  const searchEnd = Math.min(
    cMap.norm.length,
    Math.max(expectedNormEnd + 16, prevNormIdx + deltaNorm * 2 + 16)
  );

  // Try progressively shorter tail n-grams from the spoken text to anchor cleanly.
  const maxGram = Math.min(6, sMap.norm.length);
  for (let gramLen = maxGram; gramLen >= 2; gramLen -= 1) {
    const tail = sMap.norm.slice(sMap.norm.length - gramLen);
    const matchedEnd = findClosestOccurrence(
      cMap.norm,
      tail,
      searchStart,
      searchEnd,
      expectedNormEnd
    );
    if (matchedEnd !== -1 && matchedEnd >= prevNormIdx) {
      const mapped = cMap.endPositions[matchedEnd - 1];
      return Math.max(clampedPrev, mapped);
    }
  }

  // Single-character punctuation-anchored match handles TTS number verbalization
  // like "1599元，" -> "一千五百九十九元，".
  const spokenTrimmed = spoken.trimEnd();
  const spokenEndsWithPunct =
    spokenTrimmed.length > 0 && TRAILING_PUNCT_RE.test(spokenTrimmed[spokenTrimmed.length - 1]);
  const lastNormChar = sMap.norm[sMap.norm.length - 1];
  if (spokenEndsWithPunct && lastNormChar && !/[0-9a-z]/.test(lastNormChar)) {
    const tightStart = Math.max(prevNormIdx, expectedNormEnd - 10);
    const tightEnd = Math.min(cMap.norm.length, expectedNormEnd + 10);
    let bestEnd = -1;
    let bestDist = Infinity;
    for (let idx = tightStart; idx < tightEnd; idx += 1) {
      if (cMap.norm[idx] !== lastNormChar) continue;
      const origEnd = cMap.endPositions[idx];
      const hasTrailingPunct = origEnd > 0 && TRAILING_PUNCT_RE.test(canonical[origEnd - 1]);
      if (!hasTrailingPunct) continue;
      const dist = Math.abs(idx + 1 - expectedNormEnd);
      if (dist < bestDist) {
        bestDist = dist;
        bestEnd = idx + 1;
      }
    }
    if (bestEnd !== -1) {
      return Math.max(clampedPrev, cMap.endPositions[bestEnd - 1]);
    }
  }

  // Smooth length-based fallback when TTS significantly rephrased symbols/numbers.
  const fallbackNormEnd = Math.min(cMap.norm.length, Math.max(prevNormIdx, sMap.norm.length));
  if (fallbackNormEnd > 0) {
    return Math.max(clampedPrev, cMap.endPositions[fallbackNormEnd - 1]);
  }
  return clampedPrev;
}

export function welcomeSyncKey(voiceSessionId: string): string {
  return `welcome:${voiceSessionId}`;
}

export function turnSyncKey(turnId: string): string {
  return `turn:${turnId}`;
}

export function createSyncEntry(params: {
  key: string;
  kind: SyncItemKind;
  voiceSessionId: string;
  canonicalText: string;
  canonicalComplete: boolean;
  now: number;
  speechRate?: number;
}): SyncEntry {
  return {
    key: params.key,
    kind: params.kind,
    voiceSessionId: params.voiceSessionId,
    canonicalText: params.canonicalText,
    canonicalComplete: params.canonicalComplete,
    status: 'waiting_audio',
    activeRoundId: null,
    lastSubvSeq: -1,
    committedSubv: '',
    currentClauseSubv: '',
    hasSubvAnchor: false,
    displayedChars: 0,
    targetChars: 0,
    floorChars: 0,
    createdAt: params.now,
    welcomeStartedAt: null,
    speechSignaledAt: null,
    audioStartedAt: null,
    remoteAudioStarted: false,
    remoteAudioActive: false,
    lastRemoteAudioAt: null,
    serverFinishedAt: null,
    speechRate: params.speechRate ?? 0,
    firstSubvAt: null,
    lastSubvAt: null,
    finishGraceUntil: null,
    lastTickAt: params.now,
  };
}

export function markVoiceSessionActive(entry: SyncEntry, now: number): SyncEntry {
  if (entry.kind !== 'welcome' || entry.status !== 'waiting_audio') {
    return entry;
  }
  return {
    ...entry,
    welcomeStartedAt: now,
    lastTickAt: now,
  };
}

export function settleEntry(entry: SyncEntry): SyncEntry {
  const fullLen = entry.canonicalText.length;
  return {
    ...entry,
    status: 'settled',
    displayedChars: fullLen,
    targetChars: fullLen,
    floorChars: fullLen,
    finishGraceUntil: null,
  };
}

export function freezeInterrupted(entry: SyncEntry): SyncEntry {
  const frozen = Math.min(
    entry.canonicalText.length,
    Math.max(Math.round(entry.displayedChars), entry.floorChars)
  );
  return {
    ...entry,
    status: 'interrupted',
    displayedChars: frozen,
    targetChars: frozen,
    finishGraceUntil: null,
  };
}

export function updateSyncCanonical(
  entry: SyncEntry,
  canonicalText: string,
  canonicalComplete: boolean,
  options?: { forceSettle?: boolean; cancelled?: boolean }
): SyncEntry {
  const next: SyncEntry = {
    ...entry,
    canonicalText,
    canonicalComplete,
  };

  if (options?.forceSettle) {
    return settleEntry(next);
  }

  if (options?.cancelled) {
    if (next.status === 'syncing' && next.displayedChars > 0) {
      return freezeInterrupted(next);
    }
    return settleEntry(next);
  }

  if (next.status === 'settled') {
    next.displayedChars = canonicalText.length;
    next.targetChars = canonicalText.length;
    next.floorChars = canonicalText.length;
    return next;
  }

  if (next.status === 'interrupted') {
    next.displayedChars = Math.min(next.displayedChars, canonicalText.length);
    next.targetChars = next.displayedChars;
    return next;
  }

  // Re-align subtitle anchor if canonical text grew after subv already arrived.
  const spoken = next.committedSubv + next.currentClauseSubv;
  if (next.hasSubvAnchor && spoken) {
    const aligned = alignSubtitleToCanonical(canonicalText, spoken, next.targetChars);
    next.targetChars = Math.min(canonicalText.length, Math.max(next.targetChars, aligned));
  } else {
    next.targetChars = Math.min(next.targetChars, canonicalText.length);
  }
  next.displayedChars = Math.min(next.displayedChars, canonicalText.length);
  next.floorChars = Math.min(next.floorChars, canonicalText.length);
  return next;
}

export function applyBotSubtitle(entry: SyncEntry, packet: BotSubtitlePacket): SyncEntry {
  if (entry.status === 'settled' || entry.status === 'interrupted') return entry;
  if (entry.voiceSessionId !== packet.voiceSessionId) return entry;

  const next: SyncEntry = { ...entry };
  const isNewSegmentRound =
    next.kind === 'text_turn' &&
    packet.roundId !== undefined &&
    next.activeRoundId !== null &&
    packet.roundId !== next.activeRoundId;

  if (isNewSegmentRound) {
    if (next.currentClauseSubv) {
      next.committedSubv += next.currentClauseSubv;
      next.currentClauseSubv = '';
    }
    next.activeRoundId = packet.roundId ?? null;
    next.lastSubvSeq = -1;
    next.finishGraceUntil = null;
  } else if (next.activeRoundId === null && packet.roundId !== undefined) {
    next.activeRoundId = packet.roundId;
  }

  if (
    !isNewSegmentRound &&
    packet.sequence !== undefined &&
    packet.sequence <= next.lastSubvSeq &&
    !packet.definite &&
    !packet.paragraph
  ) {
    return entry;
  }
  if (packet.sequence !== undefined) {
    next.lastSubvSeq = packet.sequence;
  }

  const text = packet.text || '';
  const prevCommittedLen = next.committedSubv.length;
  const prevTarget = next.targetChars;

  if (packet.definite) {
    if (text) {
      if (next.committedSubv && text.startsWith(next.committedSubv)) {
        next.committedSubv = text;
      } else {
        next.committedSubv += text;
      }
    }
    next.currentClauseSubv = '';
  } else if (text) {
    if (next.committedSubv && text.startsWith(next.committedSubv)) {
      next.currentClauseSubv = text.slice(next.committedSubv.length);
    } else {
      next.currentClauseSubv = text;
    }
  }

  const spoken = next.committedSubv + next.currentClauseSubv;
  if (spoken.trim()) {
    next.hasSubvAnchor = true;
    next.status = 'syncing';
    next.audioStartedAt = next.audioStartedAt ?? packet.receivedAt;
    next.firstSubvAt = next.firstSubvAt ?? packet.receivedAt;
    next.lastSubvAt = packet.receivedAt;
    next.speechSignaledAt = next.speechSignaledAt ?? packet.receivedAt;
    next.finishGraceUntil = null;
    if (next.canonicalText) {
      const aligned = alignSubtitleToCanonical(next.canonicalText, spoken, prevTarget);
      next.targetChars = Math.min(next.canonicalText.length, Math.max(prevTarget, aligned));
      // When a new clause commits/begins, softly catch up to the prior clause boundary.
      if (
        prevTarget > 0 &&
        next.targetChars > prevTarget &&
        (isNewSegmentRound || packet.definite || next.committedSubv.length > prevCommittedLen)
      ) {
        next.floorChars = Math.max(next.floorChars, prevTarget);
      }
    }
  }

  return next;
}

export function applyBotStage(entry: SyncEntry, event: BotStageEvent): SyncEntry {
  if (entry.status === 'settled') return entry;
  if (entry.voiceSessionId !== event.voiceSessionId) return entry;

  if (event.stage === 'speaking') {
    if (entry.status === 'interrupted') return entry;
    return {
      ...entry,
      status: 'syncing',
      activeRoundId: entry.activeRoundId ?? event.roundId ?? null,
      speechSignaledAt: entry.speechSignaledAt ?? event.receivedAt,
      audioStartedAt: entry.audioStartedAt ?? event.receivedAt,
      finishGraceUntil: null,
      lastTickAt: event.receivedAt,
    };
  }

  if (event.stage === 'error') {
    // Never snap-dump a welcome before it has even started speaking; let waiting_audio timeout pace it safely if needed.
    if (entry.kind === 'welcome' && entry.audioStartedAt === null) {
      return entry;
    }
    return settleEntry(entry);
  }

  if (event.stage === 'interrupted') {
    // Ignore stale interrupt from a previous round before this item started playing.
    if (entry.audioStartedAt === null) return entry;
    if (
      event.roundId !== undefined &&
      entry.activeRoundId !== null &&
      event.roundId < entry.activeRoundId
    ) {
      return entry;
    }
    return freezeInterrupted(entry);
  }

  if (event.stage === 'finished') {
    // Guard against a late FINISHED from the previous round before this item begins speaking.
    if (entry.audioStartedAt === null && event.receivedAt - entry.createdAt < 500) {
      return entry;
    }
    if (
      event.roundId !== undefined &&
      entry.activeRoundId !== null &&
      event.roundId < entry.activeRoundId
    ) {
      return entry;
    }
    if (entry.audioStartedAt === null) {
      return entry;
    }

    // Typed turns use multi-segment ExternalTextToSpeech, so each segment emits FINISHED.
    // Wait briefly for the next segment before settling the whole turn.
    if (
      entry.kind === 'text_turn' &&
      (!entry.canonicalComplete || entry.targetChars < Math.max(0, entry.canonicalText.length - 2))
    ) {
      return {
        ...entry,
        floorChars: Math.max(entry.floorChars, entry.targetChars),
        finishGraceUntil: event.receivedAt + INTER_SEGMENT_GRACE_MS,
      };
    }

    return settleEntry(entry);
  }

  return entry;
}

export function applyRemoteAudioActivity(
  entry: SyncEntry,
  voiceSessionId: string,
  audible: boolean,
  now: number
): SyncEntry {
  if (entry.status === 'settled' || entry.status === 'interrupted') {
    return entry;
  }
  if (entry.voiceSessionId !== voiceSessionId) {
    return entry;
  }

  if (!audible) {
    if (!entry.remoteAudioActive) {
      return entry;
    }
    return {
      ...entry,
      remoteAudioActive: false,
      lastTickAt: now,
    };
  }

  // Avoid false onset from residual tail audio before this item has any canonical text.
  if (!entry.canonicalText.length) {
    return entry;
  }

  if (entry.status === 'waiting_audio') {
    return {
      ...entry,
      status: 'syncing',
      remoteAudioStarted: true,
      remoteAudioActive: true,
      lastRemoteAudioAt: now,
      audioStartedAt: entry.audioStartedAt ?? now,
      lastTickAt: now,
    };
  }

  return {
    ...entry,
    remoteAudioStarted: true,
    remoteAudioActive: true,
    lastRemoteAudioAt: now,
  };
}

export function applyRemoteAudioStart(
  entry: SyncEntry,
  voiceSessionId: string,
  now: number
): SyncEntry {
  return applyRemoteAudioActivity(entry, voiceSessionId, true, now);
}

export function tickSyncEntry(entry: SyncEntry, now: number): SyncEntry {
  if (entry.status === 'settled' || entry.status === 'interrupted') {
    return entry;
  }

  const dtSec = Math.max(0, Math.min(0.12, (now - entry.lastTickAt) / 1000));

  if (entry.status === 'waiting_audio') {
    const baseline =
      entry.kind === 'welcome' ? entry.welcomeStartedAt ?? entry.createdAt : entry.createdAt;
    const timeoutMs =
      entry.kind === 'welcome' ? WELCOME_WAITING_TIMEOUT_MS : WAITING_AUDIO_TIMEOUT_MS;
    // Safety fallback: never keep completed text hidden forever if audio/subv fails to arrive.
    if (
      entry.canonicalComplete &&
      entry.canonicalText.length > 0 &&
      now - baseline >= timeoutMs
    ) {
      return {
        ...entry,
        status: 'syncing',
        audioStartedAt: now,
        lastTickAt: now,
      };
    }
    return { ...entry, lastTickAt: now };
  }

  // status === 'syncing'
  if (entry.finishGraceUntil !== null && now >= entry.finishGraceUntil && entry.canonicalComplete) {
    return settleEntry(entry);
  }

  const next: SyncEntry = { ...entry, lastTickAt: now };
  const maxLen = next.canonicalText.length;
  if (maxLen === 0) {
    return next;
  }

  // Compute dynamic target only when subv hasn't arrived yet or stalled near the end.
  const subvGraceMs =
    next.kind === 'welcome'
      ? next.remoteAudioStarted
        ? 120
        : WELCOME_SUBV_GRACE_MS
      : SPEAKING_SUBV_GRACE_MS;
  if (!next.hasSubvAnchor) {
    const startedAt = next.audioStartedAt ?? now;
    if (now - startedAt >= subvGraceMs) {
      const fallbackCps =
        next.kind === 'welcome'
          ? Math.max(BASE_FALLBACK_CPS, WELCOME_BASE_UPS * welcomeSpeedFactor(next.speechRate))
          : BASE_FALLBACK_CPS;
      next.targetChars = Math.min(maxLen, next.targetChars + fallbackCps * dtSec);
    }
  } else if (
    next.canonicalComplete &&
    next.lastSubvAt !== null &&
    now - next.lastSubvAt >= SUBV_STALL_FALLBACK_MS &&
    next.displayedChars >= next.targetChars - 0.5 &&
    next.targetChars < maxLen
  ) {
    next.targetChars = Math.min(maxLen, next.targetChars + BASE_FALLBACK_CPS * dtSec);
  }

  // For welcome, subv on the RTC DataChannel can lead the browser's first WebRTC audio frame
  // by ~100-300ms; briefly hold reveal until remote audio waveform arrives (or grace expires).
  if (
    next.kind === 'welcome' &&
    next.hasSubvAnchor &&
    !next.remoteAudioStarted &&
    next.displayedChars === 0 &&
    next.firstSubvAt !== null &&
    now - next.firstSubvAt < WELCOME_AUDIO_RENDER_GRACE_MS
  ) {
    return next;
  }

  const target = Math.min(maxLen, next.targetChars);
  if (next.displayedChars < target) {
    let rate = INTRA_CLAUSE_CPS;
    if (next.displayedChars < next.floorChars) {
      const floorGap = next.floorChars - next.displayedChars;
      rate = Math.min(MAX_CATCHUP_CPS, Math.max(16, floorGap / FLOOR_CATCHUP_SECONDS));
    } else if (next.kind === 'welcome') {
      const currentIdx = Math.min(maxLen - 1, Math.floor(next.displayedChars));
      const weight = charSpeechWeight(next.canonicalText[currentIdx]);
      rate = (WELCOME_BASE_UPS * welcomeSpeedFactor(next.speechRate)) / weight;
    } else {
      const gap = target - next.displayedChars;
      if (gap > 14) {
        rate = Math.min(MAX_CATCHUP_CPS, Math.max(INTRA_CLAUSE_CPS, gap / 1.4));
      }
    }
    next.displayedChars = Math.min(target, next.displayedChars + rate * dtSec);
  }

  // Auto-settle once fully revealed and no longer expecting more segments.
  if (
    next.canonicalComplete &&
    next.displayedChars >= maxLen &&
    next.finishGraceUntil === null &&
    (next.lastSubvAt === null || now - next.lastSubvAt >= 600)
  ) {
    // Keep syncing state if still close to active speech; settle cleanly if fallback finished.
    if (!next.hasSubvAnchor && next.audioStartedAt !== null && now - next.audioStartedAt >= 500) {
      return settleEntry(next);
    }
  }

  return next;
}

export function getSyncRenderView(entry: SyncEntry): SyncRenderView {
  if (entry.status === 'settled') {
    return {
      text: entry.canonicalText,
      status: 'settled',
      hasHiddenTail: false,
      hiddenTail: '',
      usingSubtitleFallback: false,
    };
  }

  if (entry.status === 'waiting_audio') {
    return {
      text: '',
      status: 'waiting_audio',
      hasHiddenTail: entry.canonicalText.length > 0,
      hiddenTail: entry.canonicalText,
      usingSubtitleFallback: false,
    };
  }

  // Rare SSE lag fallback: RTC subv arrived before canonical SSE text.
  if (!entry.canonicalText && entry.hasSubvAnchor) {
    const spoken = (entry.committedSubv + entry.currentClauseSubv).trim();
    return {
      text: spoken,
      status: entry.status,
      hasHiddenTail: false,
      hiddenTail: '',
      usingSubtitleFallback: true,
    };
  }

  const visibleCount = Math.min(
    entry.canonicalText.length,
    Math.max(0, Math.round(entry.displayedChars))
  );
  const text = entry.canonicalText.slice(0, visibleCount);
  const hiddenTail = entry.canonicalText.slice(visibleCount);

  return {
    text,
    status: entry.status,
    hasHiddenTail: hiddenTail.length > 0,
    hiddenTail,
    usingSubtitleFallback: false,
  };
}
