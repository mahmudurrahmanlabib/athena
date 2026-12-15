// Voice for chat with the team's ElevenLabs (Athena, round 6). Replies are read aloud in a natural voice, and
// dictation and voice mode are heard by ElevenLabs' speech-to-text, all through Athena (/api/athena/voice/*), so the
// key stays on Athena's server. voice.js asks here first; when this isn't set up, when a person picked one of the
// browser's voices in Settings, or when their day's allowance is used, it keeps the browser's own voices and recognition.
import { html, store, useStore, toast, cx } from './lib.js';
import { ath } from './athena-kit.js';

const config = () => store.get().athenaVoice || null;
const prefs = () => store.get().chatPrefs || {};
export const canRecord = !!(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
const streams = !!(window.MediaSource?.isTypeSupported?.('audio/mpeg'));
const offToday = { speak: false, dictate: false }; // the allowance ran out in this session: the browser takes over

// What the team set up, and today's allowance (GET voice/config). Loaded with the rest of Athena, and again whenever
// the Voice settings open.
export async function loadVoice() {
  try {
    const c = await ath('voice/config');
    store.set({ athenaVoice: c && typeof c === 'object' && !Array.isArray(c) ? c : null });
  } catch {
    store.set({ athenaVoice: null });
  }
}

// ElevenLabs reads aloud unless the person chose one of the browser's voices (Settings › Voice).
export const cloudSpeaks = () => !!config()?.speak && !prefs().voiceName && !offToday.speak;
export const cloudHears = () => !!config()?.dictate && canRecord && !offToday.dictate;
export const useCloudVoice = () => useStore((s) => ({
  speak: !!s.athenaVoice?.speak, dictate: !!s.athenaVoice?.dictate && canRecord, voice: s.athenaVoice?.voice || '',
  today: s.athenaVoice?.today || null, provider: s.athenaVoice?.provider || null,
}));

// A refusal, said once in words; a used-up allowance or a switched-off setting hands over to the browser.
function trouble(error, what) {
  const message = error?.message || 'ElevenLabs didn’t answer.';
  if (error?.status === 429 || error?.status === 409) {
    offToday[what] = true;
    if (error.status === 409) loadVoice();
  }
  toast(error?.status === 429 || error?.status === 409 ? message : `${message} Using the browser’s ${what === 'speak' ? 'voice' : 'dictation'} for now.`, { ms: 7000 });
}

// ----- reading aloud -------------------------------------------------------------------------------------------------

// Sentences grouped into short readings: the first is short so the voice starts quickly; each keeps its place in the
// text, so the page can show what's being read.
export function segments(plain) {
  const sentences = [];
  const re = /[.!?…]+["”’)\]]*\s+/g;
  let last = 0, m;
  while ((m = re.exec(plain))) { sentences.push(plain.slice(last, m.index + m[0].length)); last = m.index + m[0].length; }
  if (last < plain.length) sentences.push(plain.slice(last));
  const out = [];
  let text = '', start = 0, at = 0;
  for (const s of sentences) {
    if (text && text.length + s.length > (out.length ? 600 : 220)) { out.push({ text: text.trim(), start }); text = ''; start = at; }
    text += s;
    at += s.length;
  }
  if (text.trim()) out.push({ text: text.trim(), start });
  return out;
}

// One <audio> for every reading. Some browsers (Safari) only let a page play sound it started from a tap, so the
// first tap anywhere unlocks it with a moment of silence.
let player = null;
const SILENCE = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=';
function audioEl() {
  if (!player) { player = new Audio(); player.preload = 'auto'; }
  return player;
}
if (typeof document !== 'undefined') {
  const unlock = () => {
    const a = audioEl();
    if (!a.src) { a.src = SILENCE; a.play().then(() => a.pause()).catch(() => {}); }
    document.removeEventListener('pointerdown', unlock, true);
    document.removeEventListener('keydown', unlock, true);
  };
  document.addEventListener('pointerdown', unlock, true);
  document.addEventListener('keydown', unlock, true);
}

let reading = null; // the reading in progress: { stop, pause, resume, paused }

async function fetchPart(text, signal) {
  const response = await fetch('/api/athena/voice/speak', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }), signal,
  });
  if (response.ok && (response.headers.get('Content-Type') || '').startsWith('audio/')) return response;
  const data = await response.json().catch(() => null);
  if (response.status === 401) store.set({ signedIn: false });
  const detail = data?.detail ?? data?.error;
  throw Object.assign(new Error(typeof detail === 'string' ? detail : `Athena answered ${response.status}.`), { status: response.status });
}

const appended = (sb, chunk) => new Promise((resolve, reject) => {
  sb.addEventListener('updateend', resolve, { once: true });
  sb.addEventListener('error', reject, { once: true });
  sb.appendBuffer(chunk);
});

// Read `plain` (already plain text) with the team's voice. onPart(i, text, start) when a new part starts, onWord(index)
// as it goes, onEnd when it's over or stopped, onFail(rest) when ElevenLabs couldn't read (the caller reads `rest` in the
// browser's voice).
export function cloudSpeak(plain, { onEnd, onWord, onPart, onFail } = {}) {
  stopCloud();
  const parts = segments(plain);
  const audio = audioEl();
  const abort = new AbortController();
  const on = { signal: abort.signal }; // every listener goes when the reading does
  const ends = []; // where each part ends on the audio's clock, as parts finish arriving (streamed)
  let part = -1, finished = false, url = null, source = null, restAfter = null;
  const me = {
    paused: false,
    stop() { finish(true); },
    pause() { me.paused = true; audio.pause(); },
    resume() { me.paused = false; audio.play().catch(() => {}); },
  };
  reading = me;
  function finish(stopped, rest) {
    if (finished) return;
    finished = true;
    abort.abort();
    audio.pause();
    if (url) URL.revokeObjectURL(url);
    audio.removeAttribute('src');
    audio.load();
    if (reading === me) reading = null;
    if (rest && !stopped) onFail?.(rest);
    else if (stopped) setTimeout(() => onEnd?.(), 0); // like the browser's voice: "ended" comes after stop() returns
    else onEnd?.();
  }
  const at = (i) => {
    if (i === part || i >= parts.length) return;
    part = i;
    onPart?.(i, parts[i].text, parts[i].start);
  };
  audio.addEventListener('timeupdate', () => {
    if (!streams) {
      const p = parts[part];
      if (p && audio.duration) onWord?.(p.start + (audio.currentTime / audio.duration) * p.text.length);
      return;
    }
    const t = audio.currentTime;
    let i = ends.findIndex((end) => t < end);
    if (i < 0) i = Math.min(ends.length, parts.length - 1);
    at(i);
    const from = i ? ends[i - 1] : 0, to = ends[i];
    const p = parts[i];
    const frac = to ? (t - from) / Math.max(0.1, to - from) : Math.min(0.95, (t - from) / Math.max(1, p.text.length / 15));
    onWord?.(p.start + Math.max(0, Math.min(1, frac)) * p.text.length);
  }, on);
  const failed = (error, i) => {
    if (finished || abort.signal.aborted) return;
    trouble(error, 'speak');
    const rest = plain.slice(parts[i]?.start ?? 0);
    if (i === 0 || !streams || !source) { finish(false, rest); return; }
    // Part way through a streamed reading: what's buffered plays to its end, then the browser reads the rest.
    restAfter = rest;
    if (source.readyState === 'open') source.endOfStream();
  };
  (streams ? streamed : oneByOne)().catch((e) => { if (!abort.signal.aborted) failed(e, Math.max(0, part)); });

  // Every part into one MediaSource: the voice starts on the first bytes and runs on without gaps.
  async function streamed() {
    source = new MediaSource();
    url = URL.createObjectURL(source);
    audio.src = url;
    audio.playbackRate = prefs().rate || 1;
    await new Promise((resolve) => source.addEventListener('sourceopen', resolve, { once: true }));
    const sb = source.addSourceBuffer('audio/mpeg');
    audio.addEventListener('ended', () => finish(false, restAfter), { once: true, signal: abort.signal });
    let started = false;
    for (let i = 0; i < parts.length; i++) {
      let response;
      try { response = await fetchPart(parts[i].text, abort.signal); } catch (e) { if (!abort.signal.aborted) failed(e, i); return; }
      const reader = response.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done || abort.signal.aborted) break;
        await appended(sb, value);
        if (!started) {
          started = true;
          at(0);
          audio.play().catch((e) => { if (e?.name === 'NotAllowedError') finish(false, plain); });
        }
      }
      if (abort.signal.aborted) return;
      ends[i] = sb.buffered.length ? sb.buffered.end(sb.buffered.length - 1) : 0;
    }
    if (source.readyState === 'open') source.endOfStream();
  }

  // Where MediaSource can't take MP3 (iPhone): each part as one file, the next one fetched while this one plays.
  async function oneByOne() {
    let next = fetchPart(parts[0].text, abort.signal).then((r) => r.blob());
    for (let i = 0; i < parts.length; i++) {
      let blob;
      try { blob = await next; } catch (e) { if (!abort.signal.aborted) failed(e, i); return; }
      if (abort.signal.aborted) return;
      next = i + 1 < parts.length ? fetchPart(parts[i + 1].text, abort.signal).then((r) => r.blob()) : null;
      next?.catch(() => {}); // seen when its turn comes
      if (url) URL.revokeObjectURL(url);
      url = URL.createObjectURL(blob);
      audio.src = url;
      audio.playbackRate = prefs().rate || 1;
      at(i);
      const over = new Promise((resolve) => audio.addEventListener('ended', resolve, { once: true, signal: abort.signal }));
      try { await audio.play(); } catch (e) { if (e?.name === 'NotAllowedError') { finish(false, plain.slice(parts[i].start)); return; } }
      await over;
      if (abort.signal.aborted) return;
    }
    finish(false);
  }
  return me;
}

export function stopCloud() { reading?.stop(); }
export const cloudReading = () => reading;

// ----- listening -----------------------------------------------------------------------------------------------------

// The microphone, open for as long as it's needed, with its loudness (0–1) for the meter and for hearing silence.
export async function openMic() {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  const AC = window.AudioContext || window.webkitAudioContext;
  let ctx = null, analyser = null, buf = null;
  if (AC) {
    ctx = new AC();
    analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    ctx.createMediaStreamSource(stream).connect(analyser);
    buf = new Float32Array(analyser.fftSize);
  }
  return {
    stream,
    metered: !!analyser,
    level() {
      if (!analyser) return 0;
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      return Math.sqrt(sum / buf.length);
    },
    close() { stream.getTracks().forEach((t) => t.stop()); ctx?.close().catch(() => {}); },
  };
}

function recordingType() {
  for (const t of ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4', 'audio/webm']) {
    if (window.MediaRecorder?.isTypeSupported?.(t)) return t;
  }
  return '';
}

// Record until stop(), the clip's limit, or (endOnSilence) a pause after speech. waitSeconds: with nothing said by
// then, it stops with speech: false (voice mode starts again without sending silence anywhere).
export function record(mic, { maxSeconds = 120, endOnSilence = false, waitSeconds = 0, onLevel } = {}) {
  const type = recordingType();
  const rec = new MediaRecorder(mic.stream, type ? { mimeType: type } : undefined);
  const chunks = [];
  const began = performance.now();
  let speech = !mic.metered, quietSince = 0, floor = 0, samples = 0, cancelled = false, timer = null;
  const done = new Promise((resolve) => {
    rec.ondataavailable = (e) => { if (e.data?.size) chunks.push(e.data); };
    rec.onstop = () => {
      clearInterval(timer);
      onLevel?.(0);
      const mime = (rec.mimeType || type || 'audio/webm');
      resolve({ blob: new Blob(chunks, { type: mime }), mime, seconds: (performance.now() - began) / 1000, speech, cancelled });
    };
  });
  const stop = () => { if (rec.state !== 'inactive') rec.stop(); return done; };
  rec.start(250);
  timer = setInterval(() => {
    const level = mic.level();
    onLevel?.(Math.min(1, level * 9));
    const ms = performance.now() - began;
    if (ms < 350) { floor += level; samples++; return; } // the room's own noise, before anyone speaks
    const loud = level > Math.max(0.012, Math.min(0.05, (floor / Math.max(1, samples)) * 2.5));
    if (loud) { speech = true; quietSince = 0; } else if (speech && !quietSince) quietSince = performance.now();
    if (endOnSilence && speech && quietSince && performance.now() - quietSince > 1300) stop();
    else if (waitSeconds && !speech && ms > waitSeconds * 1000) stop();
    else if (ms > maxSeconds * 1000) stop();
  }, 60);
  return { stop, done, cancel() { cancelled = true; stop(); } };
}

function base64(blob) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(',')[1] || '');
    r.onerror = () => reject(r.error);
    r.readAsDataURL(blob);
  });
}

// A recording's words ({text}); null when ElevenLabs couldn't (said in a toast).
export async function transcribe(clip) {
  try {
    const audio = await base64(clip.blob);
    return await ath('voice/transcribe', { method: 'POST', body: {
      audio, mime: clip.mime, seconds: Math.round(clip.seconds * 10) / 10, language: prefs().voiceLang || navigator.language || '',
    } });
  } catch (e) {
    trouble(e, 'dictate');
    return null;
  }
}

export const clipLimit = () => config()?.max_clip_seconds || 120;

export function micTrouble(e) {
  if (e?.name === 'NotAllowedError' || e?.name === 'SecurityError') toast('The microphone is blocked. Allow it in the browser’s address bar, then try again.');
  else if (e?.name === 'NotFoundError') toast('No microphone was found.');
  else toast(`The microphone didn’t start: ${e?.message || e}.`);
}

// A few bars that move with your voice while it records, and pulse while ElevenLabs works out the words.
export function LevelMeter({ level = 0, busy = false }) {
  const bars = [0.55, 0.85, 1, 0.75, 0.5];
  return html`<span class=${cx('ath-meter', busy && 'busy')} aria-hidden="true">${bars.map((k, i) => html`<i key=${i}
    style=${busy ? '' : `transform: scaleY(${Math.max(0.15, Math.min(1, level * k * 1.6))})`}></i>`)}</span>`;
}

// Settings › Voice, with the team's voice: where the words go, and what's left of today's allowance.
export function CloudVoiceNote() {
  const c = useCloudVoice();
  if (!c.speak && !c.dictate) return null;
  const t = c.today;
  const minutes = (s) => Math.round(s / 6) / 10;
  return html`<div class="srow"><div class="lab"><div class="t">Your team’s ElevenLabs voice</div>
    <div class="sub">${[c.speak && `Replies are read by ${c.voice || 'the team’s voice'}`, c.dictate && 'dictation and voice mode are heard by ElevenLabs'].filter(Boolean).join('; ')}.
      Words and recordings go through Athena to ElevenLabs and aren’t kept.${t ? ` Today: ${t.chars.toLocaleString()} of ${t.chars_cap.toLocaleString()} characters read, ${minutes(t.seconds)} of ${minutes(t.seconds_cap)} minutes dictated.` : ''}</div></div>
    <span class="pill ok">ElevenLabs</span></div>`;
}
