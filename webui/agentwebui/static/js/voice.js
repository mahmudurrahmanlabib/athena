// Voice (Voice mode board, Settings › Voice, ChatMore dictation and read aloud): the browser's own speech
// recognition and speech synthesis. Nothing is sent to the server but the words; audio never leaves the browser.
// With Athena's ElevenLabs set up (athena-voice.js), replies are read in the team's voice and recordings are heard by
// ElevenLabs instead, through Athena; everything below falls back to the browser's own when it isn't.
import { html, useState, useEffect, useRef, store, useStore, cx, toast } from './lib.js';
import { Icon } from './icons.js';
import { answer, stop as stopReply } from './actions.js';
import * as cloud from './athena-voice.js';

export { LevelMeter, CloudVoiceNote, loadVoice } from './athena-voice.js';

const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
export const canDictate = !!Recognition;
export const canSpeak = 'speechSynthesis' in window;
// What this browser can do, counting the team's ElevenLabs voice (it can record and play where it can't recognise).
export function useVoiceSupport() {
  const c = cloud.useCloudVoice();
  return { dictate: canDictate || c.dictate, speak: canSpeak || c.speak };
}

const prefs = () => store.get().chatPrefs || {};
const language = () => prefs().voiceLang || navigator.language || 'en-US';

// Dictation into the message box: words appear as they are spoken; grey ones may still change.
export function useDictation(onText) {
  const [listening, setListening] = useState(false);
  const [interim, setInterim] = useState('');
  const [transcribing, setTranscribing] = useState(false);
  const [level, setLevel] = useState(0);
  const [opening, setOpening] = useState(false);
  const rec = useRef(null);
  // With ElevenLabs: record until the microphone is tapped again, then the words arrive all at once. "Listening" shows
  // straight away; a tap while the microphone is still opening stops it before anything is recorded.
  const startCloud = async () => {
    let mic = null, r = null, stopped = false;
    rec.current = { stop: () => { stopped = true; r?.stop(); }, abort: () => { stopped = true; r?.cancel(); } };
    setListening(true);
    setOpening(true);
    try {
      mic = await cloud.openMic();
      setOpening(false);
      if (stopped) return;
      r = cloud.record(mic, { maxSeconds: cloud.clipLimit(), onLevel: setLevel });
      const clip = await r.done;
      mic.close();
      mic = null;
      setListening(false);
      if (clip.cancelled) return;
      if (clip.seconds < 0.4) { toast('That was too short to hear. Tap the microphone, speak, then tap it again.'); return; }
      setTranscribing(true);
      const heard = await cloud.transcribe(clip);
      if (heard?.text) onText(heard.text.trim());
      else if (heard) toast('Nothing was heard. Try again a little closer to the microphone.');
    } catch (e) {
      cloud.micTrouble(e);
    } finally {
      mic?.close();
      rec.current = null;
      setOpening(false);
      setListening(false);
      setTranscribing(false);
    }
  };
  const start = () => {
    if (cloud.cloudHears()) { startCloud(); return; }
    if (!Recognition) return;
    const r = new Recognition();
    r.lang = language();
    r.continuous = true;
    r.interimResults = true;
    r.onresult = (e) => {
      let done = '', pending = '';
      for (let i = e.resultIndex; i < e.results.length; i++) {
        if (e.results[i].isFinal) done += e.results[i][0].transcript;
        else pending += e.results[i][0].transcript;
      }
      if (done) onText(done.trim());
      setInterim(pending);
    };
    r.onerror = (e) => {
      if (e.error === 'not-allowed' || e.error === 'service-not-allowed') toast('The microphone is blocked. Allow it in the browser’s address bar, then try again.');
      else if (e.error !== 'no-speech' && e.error !== 'aborted') toast(`Dictation stopped: ${e.error}.`);
    };
    r.onend = () => { setListening(false); setInterim(''); rec.current = null; };
    try { r.start(); rec.current = r; setListening(true); } catch { /* already started */ }
  };
  const stop = () => rec.current?.stop();
  useEffect(() => () => rec.current?.abort(), []);
  const status = transcribing ? 'Transcribing…' : opening ? 'Opening the microphone…'
    : listening && cloud.cloudHears() ? 'Listening… tap the microphone when you’re done.' : '';
  return { listening, interim, transcribing, level, status, start, stop,
    toggle: () => (transcribing ? undefined : listening ? stop() : start()) };
}

// Markdown read as plain sentences: code is skipped, links read as their words.
export function speakable(text) {
  return String(text || '')
    .replace(/```[\s\S]*?```/g, ' (code omitted) ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^#+\s*/gm, '')
    .replace(/[*_~>|]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

export function voices() {
  return canSpeak ? speechSynthesis.getVoices() : [];
}

let speaking = null;
export function speak(text, { onEnd, onWord, onPart } = {}) {
  if (cloud.cloudSpeaks()) {
    if (canSpeak) speechSynthesis.cancel();
    const plain = speakable(text);
    const me = cloud.cloudSpeak(plain, {
      onWord, onPart,
      onEnd: () => { if (speaking === me) speaking = null; onEnd?.(); },
      // ElevenLabs couldn't (today's allowance, a refusal): the browser reads the rest, where it can.
      onFail: (rest) => { if (speaking === me) speaking = null; if (canSpeak) browserSpeak(rest, { onEnd }); else onEnd?.(); },
    });
    speaking = me;
    return;
  }
  browserSpeak(text, { onEnd, onWord });
}

function browserSpeak(text, { onEnd, onWord } = {}) {
  if (!canSpeak) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(speakable(text));
  const chosen = voices().find((v) => v.name === prefs().voiceName);
  if (chosen) u.voice = chosen;
  u.lang = chosen?.lang || language();
  u.rate = prefs().rate || 1;
  u.onend = () => { if (speaking === u) speaking = null; onEnd?.(); };
  u.onerror = () => { if (speaking === u) speaking = null; onEnd?.(); };
  u.onboundary = (e) => onWord?.(e.charIndex);
  speaking = u;
  speechSynthesis.speak(u);
}
export function stopSpeaking() { cloud.stopCloud(); if (canSpeak) speechSynthesis.cancel(); speaking = null; }
export const isSpeaking = () => !!speaking;
// Pause and go on (read aloud's pause button): the team's voice or the browser's.
export function pauseSpeaking(on) {
  const c = cloud.cloudReading();
  if (c) { if (on) c.pause(); else c.resume(); return; }
  if (canSpeak) { if (on) speechSynthesis.pause(); else speechSynthesis.resume(); }
}

// Read aloud for one reply, with a progress line (ChatMore board, "Read aloud").
export function ReadAloud({ text, onClose }) {
  const [at, setAt] = useState(0);
  const [now, setNow] = useState(''); // the part being read (the team's voice reads in parts)
  const [paused, setPaused] = useState(false);
  const plain = speakable(text);
  useEffect(() => { speak(text, { onEnd: onClose, onWord: setAt, onPart: (i, part) => setNow(part) }); return () => stopSpeaking(); }, []);
  const pct = plain.length ? Math.min(100, (at / plain.length) * 100) : 0;
  const pause = () => { pauseSpeaking(!paused); setPaused(!paused); };
  return html`<div class="read-aloud" role="status">
    <button class="ib" aria-label="Stop reading" onClick=${() => { stopSpeaking(); onClose(); }}><span class="stop-sq"></span></button>
    <button class="ib" aria-label=${paused ? 'Go on reading' : 'Pause reading'} aria-pressed=${paused} onClick=${pause}><${Icon} name=${paused ? 'play' : 'pause'} size=${14} /></button>
    <div class="ra-track"><span style=${`width: ${pct}%`}></span></div>
    <span class="meta ra-now" title=${now || undefined}>${paused ? 'Paused' : now ? html`<mark>${now}</mark>` : 'Reading aloud'}</span>
  </div>`;
}

// Hands-free voice mode: listen → send → read the reply → listen. Works with any model or agent; a model that
// isn't realtime simply answers with a short delay.
export function VoiceMode({ onSend, target, onClose }) {
  const chat = useStore((s) => s.chat);
  const live = useStore((s) => (s.chat ? s.live[s.chat.id] : null));
  const [phase, setPhase] = useState('listening'); // listening | transcribing | thinking | speaking | muted | blocked
  const [heard, setHeard] = useState('');
  const [said, setSaid] = useState('');
  const [now, setNow] = useState(''); // the part of the reply being read (the team's voice reads in parts)
  const [level, setLevel] = useState(0);
  const [captions, setCaptions] = useState(true);
  const rec = useRef(null);
  const mic = useRef(null); // with ElevenLabs: the microphone stays open until voice mode ends
  const lastSpoken = useRef(null);
  const phaseRef = useRef(phase);
  phaseRef.current = phase;

  // What was said, from either kind of listening: an answer to a waiting approval, or a message to send.
  const heardText = (text) => {
    if (waitingPart() && /\b(allow|yes|approve|okay|ok)\b/i.test(text)) { approve(true); return; }
    if (waitingPart() && /\b(deny|no|reject|stop)\b/i.test(text)) { approve(false); return; }
    setPhase('thinking');
    setSaid('');
    setNow('');
    onSend(text);
  };
  // With ElevenLabs: record until a pause after speech, send the recording to be heard, then the words.
  const listenCloud = async () => {
    rec.current?.abort();
    try {
      mic.current = mic.current || await cloud.openMic();
    } catch (e) {
      setPhase(e?.name === 'NotAllowedError' || e?.name === 'SecurityError' ? 'blocked' : 'unsupported');
      return;
    }
    if (['ended', 'muted', 'blocked'].includes(phaseRef.current)) return; // ended or muted while the microphone opened
    const r = cloud.record(mic.current, { maxSeconds: 60, endOnSilence: true, waitSeconds: 20, onLevel: setLevel });
    rec.current = { abort: () => r.cancel(), stop: () => r.stop() };
    setHeard('');
    const clip = await r.done;
    if (clip.cancelled || phaseRef.current !== 'listening') return;
    rec.current = null;
    if (!clip.speech) { listenCloud(); return; } // nothing said yet: keep listening, nothing is sent
    phaseRef.current = 'transcribing';
    setPhase('transcribing');
    const words = (await cloud.transcribe(clip))?.text?.trim() || '';
    if (phaseRef.current !== 'transcribing') return;
    phaseRef.current = 'listening';
    setPhase('listening');
    if (!words) { listen(); return; } // ElevenLabs heard nothing, or said no (then the browser listens, where it can)
    setHeard(words);
    heardText(words);
  };

  const listen = () => {
    if (cloud.cloudHears()) { listenCloud(); return; }
    if (!Recognition) { setPhase('unsupported'); return; }
    rec.current?.abort();
    const r = new Recognition();
    r.lang = language();
    r.interimResults = true;
    r.continuous = false;
    let final = '';
    r.onresult = (e) => {
      let text = '';
      for (let i = 0; i < e.results.length; i++) {
        text += e.results[i][0].transcript;
        if (e.results[i].isFinal) final = text;
      }
      setHeard(text);
    };
    r.onerror = (e) => { if (e.error === 'not-allowed' || e.error === 'service-not-allowed') setPhase('blocked'); };
    r.onend = () => {
      rec.current = null;
      const text = final.trim();
      if (phaseRef.current !== 'listening') return;
      if (!text) { setTimeout(() => phaseRef.current === 'listening' && listen(), 250); return; }
      heardText(text);
    };
    try { r.start(); rec.current = r; setHeard(''); } catch { /* already listening */ }
  };
  const waitingPart = () => {
    const l = store.get().chat ? store.get().live[store.get().chat.id] : null;
    return l?.parts?.find((p) => p.type === 'permission' && p.state === 'waiting');
  };
  const approve = (yes) => {
    const part = waitingPart();
    const c = store.get().chat;
    if (!part || !c) return;
    const option = part.options.find((o) => (yes ? o.kind === 'allow_once' : o.kind.startsWith('reject'))) || part.options[yes ? 0 : part.options.length - 1];
    answer(c.id, part.id, option.id);
    setPhase('thinking');
  };

  useEffect(() => {
    listen();
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); end(); } };
    window.addEventListener('keydown', onKey, true);
    return () => { window.removeEventListener('keydown', onKey, true); rec.current?.abort(); stopSpeaking(); mic.current?.close(); };
  }, []);
  const end = () => { phaseRef.current = 'ended'; rec.current?.abort(); stopSpeaking(); mic.current?.close(); mic.current = null; onClose(); };
  // When a reply finishes, read it, then listen again.
  useEffect(() => {
    const reply = live?.lastReply;
    if (!reply || live.running || lastSpoken.current === reply.id) return;
    lastSpoken.current = reply.id;
    setSaid(reply.content || '');
    if (!reply.content) { phaseRef.current = 'listening'; setPhase('listening'); listen(); return; }
    setPhase('speaking');
    setNow('');
    speak(reply.content, { onPart: (i, part) => setNow(part),
      onEnd: () => { if (phaseRef.current === 'speaking') { phaseRef.current = 'listening'; setPhase('listening'); setNow(''); listen(); } } });
  }, [live?.lastReply?.id, live?.running]);
  useEffect(() => { if (live?.waiting && phase === 'thinking') { phaseRef.current = 'listening'; setPhase('listening'); listen(); } }, [live?.waiting]);

  const interrupt = () => {
    stopSpeaking();
    if (live?.running && chat) stopReply(chat.id);
    phaseRef.current = 'listening';
    setPhase('listening');
    listen();
  };
  const mute = () => {
    if (phase === 'muted') { phaseRef.current = 'listening'; setPhase('listening'); listen(); }
    else { phaseRef.current = 'muted'; rec.current?.abort(); stopSpeaking(); setPhase('muted'); }
  };
  const tool = live?.running && [...(live.parts || [])].reverse().find((p) => p.type === 'tool' && (p.status === 'in_progress' || p.status === 'pending'));
  const waiting = live?.parts?.find((p) => p.type === 'permission' && p.state === 'waiting');
  const label = waiting ? 'Needs approval' : phase === 'listening' ? 'Listening' : phase === 'transcribing' ? 'Transcribing' : phase === 'thinking' ? (tool ? 'Using a tool' : 'Thinking') : phase === 'speaking' ? 'Speaking' : phase === 'muted' ? 'Microphone off' : phase === 'blocked' ? 'Microphone blocked' : 'Voice isn’t available';
  const hint = waiting ? `${waiting.title}. Say “allow” or “deny”, or tap.`
    : phase === 'listening' ? 'Talk normally. Pause when you’re done.'
    : phase === 'transcribing' ? 'Working out your words…'
    : phase === 'thinking' ? (tool ? `${tool.title}…` : 'Speaking interrupts it.')
    : phase === 'speaking' ? 'Tap the pause button to interrupt.'
    : phase === 'muted' ? 'Tap the microphone to talk again.'
    : phase === 'blocked' ? 'Allow it in the browser’s address bar, then try again.'
    : 'This browser can’t recognise speech. Chrome, Edge and Safari can.';
  return html`<div class="voice" role="dialog" aria-modal="true" aria-label="Voice mode">
    <div class="voice-top">
      <span class="pill">${target || 'Voice'}</span>
      <span style="flex: 1"></span>
      <span class="voice-note hide-sm">Audio isn’t stored · the transcript saves to this chat</span>
    </div>
    <div class="voice-center">
      <div class=${cx('orb', (phase === 'thinking' || phase === 'transcribing') && 'dim', phase === 'speaking' && 'talk', (phase === 'muted' || phase === 'blocked') && 'off', level > 0 && 'hear')}
        style=${level > 0 ? `--lvl: ${level.toFixed(2)}` : ''} aria-hidden="true"></div>
      <div class="voice-state" aria-live="polite"><span>${label}</span><span class="sub">${hint}</span></div>
      ${waiting && html`<div style="display: flex; gap: 8px"><button class="btn btn-p" onClick=${() => approve(true)}>Allow once</button><button class="btn" onClick=${() => approve(false)}>Deny</button></div>`}
      ${phase === 'blocked' && html`<button class="btn" onClick=${() => { phaseRef.current = 'listening'; setPhase('listening'); listen(); }}>Try again</button>`}
    </div>
    ${captions && html`<div class="voice-captions">
      ${said && html`<div class="said"><b>Reply</b> — ${phase === 'speaking' && now ? html`<mark>${now}</mark>` : html`${speakable(said).slice(0, 280)}${speakable(said).length > 280 ? '…' : ''}`}</div>`}
      ${heard && html`<div class="heard"><b>You</b> — ${heard}</div>`}
    </div>`}
    <div class="voice-controls">
      <button class=${cx('vb', phase === 'muted' && 'on')} aria-label=${phase === 'muted' ? 'Turn the microphone on' : 'Mute microphone'} onClick=${mute}><${Icon} name="mic" /></button>
      <button class=${cx('vb', captions && 'inv')} aria-label=${captions ? 'Hide captions' : 'Show captions'} aria-pressed=${captions} onClick=${() => setCaptions(!captions)}><${Icon} name="file-text" /></button>
      <button class="vb" aria-label="Interrupt" onClick=${interrupt}><${Icon} name="pause" /></button>
      <button class="vb end" aria-label="End voice mode" onClick=${end}><${Icon} name="close" size=${20} /></button>
    </div>
  </div>`;
}
