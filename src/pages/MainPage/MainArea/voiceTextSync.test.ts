import {
  alignSubtitleToCanonical,
  applyBotStage,
  applyBotSubtitle,
  applyRemoteAudioActivity,
  createSyncEntry,
  getSyncRenderView,
  markVoiceSessionActive,
  tickSyncEntry,
  updateSyncCanonical,
} from './voiceTextSync';

declare function describe(name: string, fn: () => void): void;
declare function it(name: string, fn: () => void): void;
declare function expect<T>(actual: T): {
  toBe(expected: T): void;
  toBeGreaterThan(expected: number): void;
  toBeLessThan(expected: number): void;
  toBeNull(): void;
};

describe('voiceTextSync', () => {
  it('aligns verbatim clauses and Chinese-verbalized numbers onto canonical text', () => {
    const canonical = '暴龙数码充电宝售价199元，新人券码是BL2026，现货48小时内发货。';
    const first = alignSubtitleToCanonical(canonical, '暴龙数码充电宝售价一百九十九元，', 0);
    expect(canonical.slice(0, first)).toBe('暴龙数码充电宝售价199元，');

    const second = alignSubtitleToCanonical(
      canonical,
      '暴龙数码充电宝售价一百九十九元，新人券码是B L 二零二六，',
      first
    );
    expect(canonical.slice(0, second)).toBe('暴龙数码充电宝售价199元，新人券码是BL2026，');

    const third = alignSubtitleToCanonical(
      canonical,
      '暴龙数码充电宝售价一百九十九元，新人券码是B L 二零二六，现货四十八小时内发货。',
      second
    );
    expect(canonical.slice(0, third)).toBe(canonical);
  });

  it('holds full LLM text until audio/subv arrives, then paces and settles on finished', () => {
    const canonical = '你好，我是暴龙产品顾问，请问想了解哪类商品？';
    let entry = createSyncEntry({
      key: 'turn:t1',
      kind: 'voice_turn',
      voiceSessionId: 'v1',
      canonicalText: '',
      canonicalComplete: false,
      now: 1000,
    });

    // Fast LLM completes via SSE before TTS starts speaking.
    entry = updateSyncCanonical(entry, canonical, true);
    expect(getSyncRenderView(entry).status).toBe('waiting_audio');
    expect(getSyncRenderView(entry).text).toBe('');

    // First TTS-aligned subtitle clause arrives at t=1800ms.
    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '你好，我是暴龙产品顾问，',
      definite: true,
      paragraph: false,
      roundId: 1,
      sequence: 1,
      receivedAt: 1800,
    });
    expect(entry.status).toBe('syncing');
    expect(canonical.slice(0, entry.targetChars)).toBe('你好，我是暴龙产品顾问，');

    // Smooth intra-clause pacing reveals gradually rather than dumping instantly.
    entry = tickSyncEntry(entry, 1900);
    const partial = getSyncRenderView(entry).text;
    expect(partial.length).toBeGreaterThan(0);
    expect(partial.length).toBeLessThan(canonical.length);

    // FINISHED settles cleanly to 100% canonical text.
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'finished',
      roundId: 1,
      eventTime: 4500,
      receivedAt: 4500,
    });
    expect(getSyncRenderView(entry).status).toBe('settled');
    expect(getSyncRenderView(entry).text).toBe(canonical);
  });

  it('keeps multi-segment text turns syncing across ExternalTextToSpeech segment boundaries', () => {
    const canonical = '第一句已经介绍完满减优惠，第二句继续讲物流与售后。';
    let entry = createSyncEntry({
      key: 'turn:t2',
      kind: 'text_turn',
      voiceSessionId: 'v1',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });

    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '第一句已经介绍完满减优惠，',
      definite: true,
      paragraph: true,
      roundId: 10,
      sequence: 1,
      receivedAt: 1500,
    });

    // Segment 1 emits FINISHED: should enter grace window instead of dumping segment 2 early.
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'finished',
      roundId: 10,
      eventTime: 2800,
      receivedAt: 2800,
    });
    expect(entry.status).toBe('syncing');
    expect(entry.finishGraceUntil).toBeGreaterThan(2800);

    // Segment 2 arrives with a new roundId before grace expires.
    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '第二句继续讲物流与售后。',
      definite: true,
      paragraph: true,
      roundId: 11,
      sequence: 1,
      receivedAt: 3100,
    });
    expect(entry.finishGraceUntil).toBeNull();
    expect(entry.targetChars).toBe(canonical.length);

    // Final FINISHED settles cleanly.
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'finished',
      roundId: 11,
      eventTime: 4500,
      receivedAt: 4500,
    });
    expect(entry.status).toBe('settled');
    expect(getSyncRenderView(entry).text).toBe(canonical);
  });

  it('freezes reveal on interruption and exposes hidden tail for optional expansion', () => {
    const canonical = '先说第一部分内容，后面还有很长一段未播完的说明。';
    let entry = createSyncEntry({
      key: 'turn:t3',
      kind: 'voice_turn',
      voiceSessionId: 'v1',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });

    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '先说第一部分内容，',
      definite: true,
      paragraph: false,
      roundId: 2,
      sequence: 1,
      receivedAt: 1400,
    });
    entry = tickSyncEntry(entry, 2200);
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'interrupted',
      roundId: 2,
      eventTime: 2250,
      receivedAt: 2250,
    });

    const view = getSyncRenderView(entry);
    expect(view.status).toBe('interrupted');
    expect(view.hasHiddenTail).toBe(true);
    expect(view.text + view.hiddenTail).toBe(canonical);
  });

  it('syncs CustomLLM welcome incrementally via subv just like voice turns without premature dump', () => {
    const canonical =
      '你好，我是暴龙官方产品顾问，数码家电、服饰鞋包、美妆生鲜等全类目选品、活动优惠和物流售后都能帮你解答，想先了解哪块？';
    let entry = createSyncEntry({
      key: 'welcome:v1',
      kind: 'welcome',
      voiceSessionId: 'v1',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });
    entry = markVoiceSessionActive(entry, 1400);

    // SPEAKING arrives before first subv: stays empty until aligned subv arrives.
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'speaking',
      roundId: 1,
      eventTime: 1500,
      receivedAt: 1500,
    });
    expect(getSyncRenderView(entry).text).toBe('');

    // First aligned subv clause arrives on roundId=1.
    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '你好，我是暴龙官方产品顾问，',
      definite: true,
      paragraph: false,
      roundId: 1,
      sequence: 1,
      receivedAt: 1600,
    });
    expect(canonical.slice(0, entry.targetChars)).toBe('你好，我是暴龙官方产品顾问，');

    // Before remote audio waveform arrives (within audio-render grace), welcome stays hidden.
    entry = tickSyncEntry(entry, 1750);
    expect(getSyncRenderView(entry).text).toBe('');

    // Once remote audio waveform starts at t=1800ms, reveal immediately begins in sync with audio.
    entry = applyRemoteAudioActivity(entry, 'v1', true, 1800);
    for (let t = 1900; t <= 2600; t += 100) {
      entry = tickSyncEntry(entry, t);
    }
    const seg1Partial = getSyncRenderView(entry).text;
    expect(seg1Partial.length).toBeGreaterThan(3);
    expect(seg1Partial.length).toBeLessThan(15);

    // Second and third clauses advance target progressively on the same CustomLLM round.
    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '数码家电、服饰鞋包、美妆生鲜等全类目选品、活动优惠和物流售后都能帮你解答，',
      definite: true,
      paragraph: false,
      roundId: 1,
      sequence: 2,
      receivedAt: 3500,
    });
    expect(canonical.slice(0, entry.targetChars)).toBe(
      '你好，我是暴龙官方产品顾问，数码家电、服饰鞋包、美妆生鲜等全类目选品、活动优惠和物流售后都能帮你解答，'
    );

    entry = applyBotSubtitle(entry, {
      voiceSessionId: 'v1',
      text: '想先了解哪块？',
      definite: true,
      paragraph: true,
      roundId: 1,
      sequence: 3,
      receivedAt: 6200,
    });
    expect(entry.targetChars).toBe(canonical.length);
    entry = applyBotStage(entry, {
      voiceSessionId: 'v1',
      stage: 'finished',
      roundId: 1,
      eventTime: 7400,
      receivedAt: 7400,
    });
    expect(entry.status).toBe('settled');
    expect(getSyncRenderView(entry).text).toBe(canonical);
  });

  it('falls back to paced reveal (not instant dump) if audio/subv never arrives', () => {
    const canonical = '你好，我是暴龙产品顾问。';
    let entry = createSyncEntry({
      key: 'welcome:v2',
      kind: 'welcome',
      voiceSessionId: 'v2',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });
    entry = markVoiceSessionActive(entry, 1200);

    // Still waiting before timeout.
    entry = tickSyncEntry(entry, 4800);
    expect(entry.status).toBe('waiting_audio');
    expect(getSyncRenderView(entry).text).toBe('');

    // Timeout enters syncing and paces smoothly without instant dump.
    entry = tickSyncEntry(entry, 5300);
    expect(entry.status).toBe('syncing');
    expect(getSyncRenderView(entry).text).toBe('');

    for (let t = 5400; t <= 11500; t += 100) {
      entry = tickSyncEntry(entry, t);
    }
    expect(entry.status).toBe('settled');
    expect(getSyncRenderView(entry).text).toBe(canonical);
  });

  it('paces native WelcomeMessage promptly once remote audio begins even if subv is absent', () => {
    const canonical = '你好，我是暴龙产品顾问，想先了解哪块？';
    let entry = createSyncEntry({
      key: 'welcome:v4',
      kind: 'welcome',
      voiceSessionId: 'v4',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });
    entry = markVoiceSessionActive(entry, 1200);
    entry = applyBotStage(entry, {
      voiceSessionId: 'v4',
      stage: 'speaking',
      roundId: 1,
      eventTime: 1400,
      receivedAt: 1400,
    });
    entry = applyRemoteAudioActivity(entry, 'v4', true, 1450);

    for (let t = 1550; t <= 2200; t += 100) {
      entry = tickSyncEntry(entry, t);
    }
    const partial = getSyncRenderView(entry).text;
    expect(partial.length).toBeGreaterThan(2);
    expect(partial.length).toBeLessThan(canonical.length);
  });

  it('ignores pre-speech error/unknown stage events so welcome never snaps to full text before audio', () => {
    const canonical = '你好，我是暴龙产品顾问，想先了解哪块？';
    let entry = createSyncEntry({
      key: 'welcome:v3',
      kind: 'welcome',
      voiceSessionId: 'v3',
      canonicalText: canonical,
      canonicalComplete: true,
      now: 1000,
    });
    entry = markVoiceSessionActive(entry, 1200);

    // Pre-speech error/unknown stage must NOT snap welcome to settled.
    entry = applyBotStage(entry, {
      voiceSessionId: 'v3',
      stage: 'error',
      roundId: 0,
      eventTime: 1500,
      receivedAt: 1500,
    });
    expect(entry.status).toBe('waiting_audio');
    expect(getSyncRenderView(entry).text).toBe('');
  });
});
