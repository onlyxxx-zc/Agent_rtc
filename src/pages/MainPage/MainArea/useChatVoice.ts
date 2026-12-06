import { useCallback, useEffect, useRef, useState } from 'react';
import VERTC, {
  ConnectionState,
  IRTCEngine,
  LocalAudioPropertiesInfo,
  MediaType,
  RemoteAudioPropertiesInfo,
  RoomProfileType,
  StreamIndex,
} from '@volcengine/rtc';
import { tlv2String } from '@/utils/utils';
import { BotStageEvent, BotSubtitlePacket, VoicePlaybackStage } from './voiceTextSync';

type JoinInfo = {
  mode: 'rtc' | 'demo';
  voice_session_id: string;
  app_id: string;
  room_id: string;
  user_id: string;
  bot_user_id?: string;
  token: string;
  welcome_text?: string;
  tts_speech_rate?: number;
};

type VoiceConnection = {
  sessionId: string;
  mode: 'rtc' | 'demo';
  engine?: IRTCEngine;
  stop: () => Promise<unknown>;
  closing?: Promise<void>;
};

export type VoiceStatus =
  | 'idle'
  | 'connecting'
  | 'active'
  | 'reconnecting'
  | 'closing'
  | 'stopFailed';

export interface VoiceAudioLevels {
  local: number;
  remote: number;
}

export interface VoiceSyncCallbacks {
  onVoiceSessionStarted?: (info: {
    voiceSessionId: string;
    mode: 'rtc' | 'demo';
    welcomeText?: string;
    speechRate?: number;
  }) => void;
  onVoiceSessionActive?: (voiceSessionId: string) => void;
  onVoiceSessionEnded?: (voiceSessionId?: string) => void;
  onBotSubtitle?: (packet: BotSubtitlePacket) => void;
  onBotStage?: (event: BotStageEvent) => void;
  onRemoteAudioStart?: (voiceSessionId: string) => void;
  onRemoteAudioActivity?: (voiceSessionId: string, audible: boolean) => void;
}

// Volcengine AGENT_BRIEF enum (see src/utils/handler.ts):
// 0 = UNKNOWN (emitted when bot joins room before first utterance — must NOT be treated as error!)
// 1 = LISTENING, 2 = THINKING, 3 = SPEAKING, 4 = INTERRUPTED, 5 = FINISHED
const STAGE_CODE_MAP: Record<number, VoicePlaybackStage> = {
  1: 'listening',
  2: 'thinking',
  3: 'speaking',
  4: 'interrupted',
  5: 'finished',
};

const REMOTE_AUDIO_VOLUME_THRESHOLD = 5;

function normalizeLinearVolume(raw?: number): number {
  if (typeof raw !== 'number' || !Number.isFinite(raw) || raw <= 0) return 0;
  // linearVolume in Volcengine RTC ranges [0, 255]; boost conversational range gracefully.
  const scaled = Math.min(1, raw / 140);
  return scaled ** 0.72;
}

async function disconnect(connection: VoiceConnection) {
  const { engine } = connection;
  connection.engine = undefined;
  await Promise.allSettled([
    connection.stop(),
    (async () => {
      if (!engine) return;
      try {
        await Promise.allSettled([engine.stopAudioCapture(), engine.leaveRoom()]);
      } finally {
        VERTC.destroyEngine(engine);
      }
    })(),
  ]).then(([server]) => {
    if (server.status === 'rejected') throw server.reason;
  });
}

export default function useChatVoice(
  call: <T>(path: string, options?: RequestInit) => Promise<T>,
  refresh: () => Promise<unknown>,
  setError: (message: string) => void,
  callbacks?: VoiceSyncCallbacks
) {
  const connection = useRef<VoiceConnection>();
  const busy = useRef(false);
  const mounted = useRef(true);
  const callbacksRef = useRef<VoiceSyncCallbacks | undefined>(callbacks);
  callbacksRef.current = callbacks;

  // High-frequency live audio telemetry kept in a ref so VoiceIsland animates at 60fps without re-rendering TextChat.
  const audioLevelsRef = useRef<VoiceAudioLevels>({ local: 0, remote: 0 });

  const [status, setStatus] = useState<VoiceStatus>('idle');
  const [muted, setMuted] = useState(false);
  const [playBlocked, setPlayBlocked] = useState(false);
  const [transcript, setTranscript] = useState('');
  const [clientPlayback, setClientPlayback] = useState<VoicePlaybackStage>('idle');
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [activeWelcomeText, setActiveWelcomeText] = useState('');
  const [voiceMode, setVoiceMode] = useState<'rtc' | 'demo' | null>(null);
  const [connectedAt, setConnectedAt] = useState<number | null>(null);
  const expiry = useRef<number>();

  const cleanup = useCallback((current: VoiceConnection) => {
    current.closing ??= disconnect(current).finally(() => {
      current.closing = undefined;
    });
    return current.closing;
  }, []);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      window.clearTimeout(expiry.current);
      if (connection.current) void cleanup(connection.current).catch(() => undefined);
    };
  }, [cleanup]);

  const start = useCallback(async () => {
    if (busy.current || connection.current) return;
    busy.current = true;
    setError('');
    setStatus('connecting');
    setClientPlayback('idle');
    setConnectedAt(null);
    audioLevelsRef.current = { local: 0, remote: 0 };
    try {
      if (!(await VERTC.isSupported())) throw new Error('当前浏览器不支持语音通话。');
      const info = await call<JoinInfo>('/voice-sessions', { method: 'POST' });
      const base = `/voice-sessions/${info.voice_session_id}`;
      const current: VoiceConnection = {
        sessionId: info.voice_session_id,
        mode: info.mode,
        stop: () => call(`${base}/stop`, { method: 'POST', keepalive: true }),
      };
      connection.current = current;
      if (!mounted.current) {
        await cleanup(current);
        return;
      }

      let lastConvRound = -1;
      let lastConvTime = -1;
      let remoteAudible = false;

      if (info.mode === 'rtc') {
        const engine = VERTC.createEngine(info.app_id);
        current.engine = engine;
        engine.on(VERTC.events.onRoomBinaryMessageReceived, ({ message }) => {
          if (connection.current !== current || !current.engine || message.byteLength < 8) return;
          try {
            const { type, value } = tlv2String(message);
            if (type === 'conv') {
              const parsed = JSON.parse(value) as {
                RoundID?: number;
                EventTime?: number;
                Stage?: { Code?: number };
              };
              const code = parsed.Stage?.Code;
              const stage = typeof code === 'number' ? STAGE_CODE_MAP[code] : undefined;
              if (!stage) return;
              const roundId = typeof parsed.RoundID === 'number' ? parsed.RoundID : undefined;
              const eventTime = typeof parsed.EventTime === 'number' ? parsed.EventTime : undefined;
              if (
                roundId !== undefined &&
                eventTime !== undefined &&
                (roundId < lastConvRound ||
                  (roundId === lastConvRound && eventTime <= lastConvTime))
              ) {
                return;
              }
              if (roundId !== undefined) lastConvRound = roundId;
              if (eventTime !== undefined) lastConvTime = eventTime;
              setClientPlayback(stage);
              callbacksRef.current?.onBotStage?.({
                voiceSessionId: info.voice_session_id,
                stage,
                roundId,
                eventTime,
                receivedAt: Date.now(),
              });
              return;
            }

            if (type !== 'subv') return;
            const { data } = JSON.parse(value) as {
              data?: Array<{
                userId?: string;
                text?: string;
                definite?: boolean;
                paragraph?: boolean;
                roundId?: number;
                sequence?: number;
              }>;
            };
            if (!Array.isArray(data)) return;
            const now = Date.now();
            data.forEach((line) => {
              if (typeof line.text !== 'string') return;
              if (line.userId === info.user_id) {
                if (!line.text.trim() || line.text.includes('__WELCOME_GREETING__')) return;
                setTranscript(line.text);
                window.clearTimeout(expiry.current);
                expiry.current = window.setTimeout(() => setTranscript(''), 4000);
                return;
              }
              const isBotLine =
                !info.bot_user_id ||
                line.userId === info.bot_user_id ||
                String(line.userId ?? '').includes('voiceChat_') ||
                Boolean(line.userId && line.userId !== info.user_id);
              if (!isBotLine) return;
              if (line.text.includes('__WELCOME_GREETING__')) return;
              if (!line.text.trim() && !line.definite && !line.paragraph) return;
              callbacksRef.current?.onBotSubtitle?.({
                voiceSessionId: info.voice_session_id,
                text: line.text,
                definite: Boolean(line.definite),
                paragraph: Boolean(line.paragraph),
                roundId: typeof line.roundId === 'number' ? line.roundId : undefined,
                sequence: typeof line.sequence === 'number' ? line.sequence : undefined,
                receivedAt: now,
              });
            });
          } catch {
            // Ignore malformed or unrelated SDK messages.
          }
        });

        engine.on(
          VERTC.events.onLocalAudioPropertiesReport,
          (reports: LocalAudioPropertiesInfo[]) => {
            if (connection.current !== current || !Array.isArray(reports)) return;
            let peak = 0;
            reports.forEach((item) => {
              if (
                item.streamIndex !== undefined &&
                item.streamIndex !== StreamIndex.STREAM_INDEX_MAIN
              ) {
                return;
              }
              const vol = item.audioPropertiesInfo?.linearVolume ?? 0;
              if (vol > peak) peak = vol;
            });
            audioLevelsRef.current.local = normalizeLinearVolume(peak);
          }
        );

        engine.on(
          VERTC.events.onRemoteAudioPropertiesReport,
          (reports: RemoteAudioPropertiesInfo[]) => {
            if (connection.current !== current || !Array.isArray(reports)) return;
            let peak = 0;
            const hasBotVoice = reports.some((item) => {
              if (
                item.streamKey?.streamIndex !== undefined &&
                item.streamKey.streamIndex !== StreamIndex.STREAM_INDEX_MAIN
              ) {
                return false;
              }
              if (item.streamKey?.userId === info.user_id) return false;
              const vol = item.audioPropertiesInfo?.linearVolume ?? 0;
              if (vol > peak) peak = vol;
              return vol >= REMOTE_AUDIO_VOLUME_THRESHOLD;
            });
            audioLevelsRef.current.remote = normalizeLinearVolume(peak);
            if (hasBotVoice) {
              const justStarted = !remoteAudible;
              remoteAudible = true;
              callbacksRef.current?.onRemoteAudioActivity?.(info.voice_session_id, true);
              if (justStarted) {
                callbacksRef.current?.onRemoteAudioStart?.(info.voice_session_id);
              }
            } else if (remoteAudible) {
              remoteAudible = false;
              callbacksRef.current?.onRemoteAudioActivity?.(info.voice_session_id, false);
            }
          }
        );

        engine.on(VERTC.events.onAutoplayFailed, ({ kind }) => {
          if (kind === 'audio' && connection.current === current) setPlayBlocked(true);
        });
        engine.on(VERTC.events.onConnectionStateChanged, ({ state }) => {
          if (connection.current !== current || busy.current) return;
          if (
            state === ConnectionState.CONNECTION_STATE_DISCONNECTED ||
            state === ConnectionState.CONNECTION_STATE_RECONNECTING ||
            state === ConnectionState.CONNECTION_STATE_LOST
          ) {
            setStatus('reconnecting');
          } else if (state === ConnectionState.CONNECTION_STATE_RECONNECTED) {
            setStatus('active');
          }
        });
        await Promise.all([
          engine.joinRoom(
            info.token,
            info.room_id,
            { userId: info.user_id },
            {
              isAutoPublish: true,
              isAutoSubscribeAudio: true,
              roomProfileType: RoomProfileType.chat,
            }
          ),
          engine.startAudioCapture(),
        ]);
        if (!mounted.current) return;
        try {
          engine.enableAudioPropertiesReport({ interval: 100 });
        } catch {
          // Audio level reporting is an optional sync enhancement.
        }
      }

      // Arm sync listeners before /start so early native WelcomeMessage subv/conv packets are never missed.
      setActiveSessionId(info.voice_session_id);
      setActiveWelcomeText(info.welcome_text ?? '');
      setVoiceMode(info.mode);
      callbacksRef.current?.onVoiceSessionStarted?.({
        voiceSessionId: info.voice_session_id,
        mode: info.mode,
        welcomeText: info.welcome_text,
        speechRate: info.tts_speech_rate,
      });

      await call(`${base}/start`, { method: 'POST' });
      if (!mounted.current) {
        await cleanup(current);
        return;
      }
      setMuted(false);
      setConnectedAt(Date.now());
      setStatus('active');
      callbacksRef.current?.onVoiceSessionActive?.(info.voice_session_id);
      void refresh().catch(() => undefined);
    } catch (failure) {
      const failedSessionId = connection.current?.sessionId;
      setError(failure instanceof Error ? failure.message : '语音连接失败，请重试。');
      try {
        if (connection.current) await cleanup(connection.current);
        connection.current = undefined;
        setActiveSessionId(null);
        setActiveWelcomeText('');
        setVoiceMode(null);
        setClientPlayback('idle');
        setConnectedAt(null);
        audioLevelsRef.current = { local: 0, remote: 0 };
        callbacksRef.current?.onVoiceSessionEnded?.(failedSessionId);
        setStatus('idle');
      } catch {
        setStatus('stopFailed');
      }
    } finally {
      busy.current = false;
    }
  }, [call, cleanup, refresh, setError]);

  const stop = useCallback(async () => {
    const current = connection.current;
    if (!current || busy.current) return;
    busy.current = true;
    setError('');
    setStatus('closing');
    setTranscript('');
    setClientPlayback('idle');
    audioLevelsRef.current = { local: 0, remote: 0 };
    window.clearTimeout(expiry.current);
    try {
      await cleanup(current);
      connection.current = undefined;
      setActiveSessionId(null);
      setActiveWelcomeText('');
      setVoiceMode(null);
      setPlayBlocked(false);
      setConnectedAt(null);
      callbacksRef.current?.onVoiceSessionEnded?.(current.sessionId);
      setStatus('idle');
      void refresh().catch(() => undefined);
    } catch {
      setStatus('stopFailed');
      setError('结束语音时后台未确认，请重试。');
    } finally {
      busy.current = false;
    }
  }, [cleanup, refresh, setError]);

  const toggleMic = useCallback(async () => {
    if (busy.current || status !== 'active') return;
    const engine = connection.current?.engine;
    busy.current = true;
    setError('');
    try {
      if (muted) await engine?.startAudioCapture();
      else {
        await engine?.stopAudioCapture();
        audioLevelsRef.current.local = 0;
      }
      setMuted(!muted);
    } catch {
      setError('无法切换麦克风，请检查权限后重试。');
    } finally {
      busy.current = false;
    }
  }, [muted, setError, status]);

  const enablePlayback = useCallback(async () => {
    try {
      await connection.current?.engine?.play(undefined, MediaType.AUDIO);
      setPlayBlocked(false);
    } catch {
      setError('无法播放语音，请检查浏览器的声音设置。');
    }
  }, [setError]);

  return {
    status,
    muted,
    playBlocked,
    transcript,
    clientPlayback,
    activeSessionId,
    activeWelcomeText,
    voiceMode,
    connectedAt,
    audioLevelsRef,
    start,
    stop,
    toggleMic,
    enablePlayback,
  };
}
