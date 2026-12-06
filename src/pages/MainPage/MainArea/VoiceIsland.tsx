import { MutableRefObject, useEffect, useRef, useState } from 'react';
import { Tooltip } from '@arco-design/web-react';
import { IconMute, IconPoweroff, IconSound, IconVoice } from '@arco-design/web-react/icon';
import { formatCallDuration } from '@/utils/formatTime';
import { VoiceAudioLevels, VoiceStatus } from './useChatVoice';
import styles from './VoiceIsland.module.less';

export type VoiceVisualTone = 'connecting' | 'listening' | 'speaking' | 'muted' | 'error';

interface VoiceIslandProps {
  status: VoiceStatus;
  tone: VoiceVisualTone;
  label: string;
  transcript: string;
  muted: boolean;
  playBlocked: boolean;
  connectedAt: number | null;
  audioLevelsRef: MutableRefObject<VoiceAudioLevels>;
  onToggleMic: () => void;
  onEnablePlayback: () => void;
  onStop: () => void;
}

const BAR_WEIGHTS = [0.46, 0.78, 1, 0.86, 0.62];

export default function VoiceIsland({
  status,
  tone,
  label,
  transcript,
  muted,
  playBlocked,
  connectedAt,
  audioLevelsRef,
  onToggleMic,
  onEnablePlayback,
  onStop,
}: VoiceIslandProps) {
  const barRefs = useRef<Array<HTMLSpanElement | null>>([]);
  const [elapsedSec, setElapsedSec] = useState(0);

  const isConnected = status === 'active' || status === 'reconnecting';
  const microphoneOn = isConnected && !muted;

  useEffect(() => {
    if (!connectedAt || !isConnected) {
      setElapsedSec(0);
      return undefined;
    }
    const update = () => {
      setElapsedSec(Math.max(0, Math.floor((Date.now() - connectedAt) / 1000)));
    };
    update();
    const timer = window.setInterval(update, 1000);
    return () => window.clearInterval(timer);
  }, [connectedAt, isConnected]);

  useEffect(() => {
    const prefersReduced =
      typeof window !== 'undefined' &&
      window.matchMedia &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    if (prefersReduced) {
      barRefs.current.forEach((bar, idx) => {
        if (bar) {
          bar.style.transform = `scaleY(${0.35 + BAR_WEIGHTS[idx] * 0.25})`;
        }
      });
      return undefined;
    }

    let rafId = 0;
    const smoothed = BAR_WEIGHTS.map(() => 0.24);

    const tick = (now: number) => {
      if (document.visibilityState === 'visible') {
        const levels = audioLevelsRef.current;
        const primaryLevel =
          tone === 'speaking'
            ? Math.max(levels.remote, 0.16)
            : tone === 'listening'
            ? Math.max(levels.local, levels.remote * 0.6)
            : 0;
        const phase = now * 0.0052;

        BAR_WEIGHTS.forEach((weight, idx) => {
          const el = barRefs.current[idx];
          if (!el) return;

          let target = 0.2;
          if (tone === 'muted' || tone === 'error') {
            target = 0.22;
          } else if (tone === 'connecting') {
            target = 0.26 + Math.abs(Math.sin(phase + idx * 0.68)) * 0.34 * weight;
          } else {
            const organic = 0.55 + 0.45 * Math.sin(phase * 1.45 + idx * 1.15);
            const floor = tone === 'speaking' ? 0.32 : 0.22;
            const idleRipple = Math.abs(Math.sin(phase * 0.72 + idx * 0.9)) * 0.14;
            target = Math.min(1, floor + idleRipple + primaryLevel * 0.88 * weight * organic);
          }

          smoothed[idx] += (target - smoothed[idx]) * 0.24;
          el.style.transform = `scaleY(${smoothed[idx].toFixed(3)})`;
        });
      }
      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [audioLevelsRef, tone]);

  let subtitle = '文字与语音实时同步，可随时打断';
  if (transcript && microphoneOn) {
    subtitle = `“${transcript}”`;
  } else if (tone === 'connecting') {
    subtitle = '正在建立实时音频通道，请稍候…';
  } else if (tone === 'muted') {
    subtitle = '麦克风已静音，点击右侧图标恢复通话';
  } else if (tone === 'error') {
    subtitle = '语音通道异常，可点击右侧按钮结束或重试';
  } else if (tone === 'speaking') {
    subtitle = '顾问正在语音答复，随时开口即可打断';
  }

  return (
    <div className={`${styles.island} ${styles[`tone_${tone}`]}`} role="status" aria-live="polite">
      <div className={styles.left}>
        <div className={styles.orb} aria-hidden="true">
          <div className={styles.spectrum}>
            {BAR_WEIGHTS.map((_, idx) => (
              <span
                key={idx}
                ref={(node) => {
                  barRefs.current[idx] = node;
                }}
                className={styles.bar}
              />
            ))}
          </div>
        </div>

        <div className={styles.meta}>
          <div className={styles.headline}>
            <span className={styles.statusText}>{label}</span>
            {isConnected && connectedAt !== null && (
              <span className={styles.duration}>{formatCallDuration(elapsedSec)}</span>
            )}
          </div>
          <p className={styles.subtitle} title={subtitle}>
            {subtitle}
          </p>
        </div>
      </div>

      <div className={styles.actions}>
        {isConnected && playBlocked && (
          <button type="button" className={styles.warnBtn} onClick={onEnablePlayback}>
            <IconSound className={styles.btnIcon} />
            <span>开启声音</span>
          </button>
        )}

        {isConnected && (
          <Tooltip content={microphoneOn ? '关闭麦克风' : '打开麦克风'} mini>
            <button
              type="button"
              className={`${styles.circleBtn} ${!microphoneOn ? styles.circleBtnMuted : ''}`}
              aria-label={microphoneOn ? '关闭麦克风' : '打开麦克风'}
              disabled={status === 'reconnecting'}
              onClick={onToggleMic}
            >
              {microphoneOn ? <IconVoice /> : <IconMute />}
            </button>
          </Tooltip>
        )}

        {(isConnected || status === 'stopFailed') && (
          <button type="button" className={styles.hangupBtn} onClick={onStop}>
            <IconPoweroff className={styles.btnIcon} />
            <span>结束</span>
          </button>
        )}
      </div>
    </div>
  );
}
