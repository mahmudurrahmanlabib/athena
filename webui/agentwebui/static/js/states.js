// App states (System states board): not found, page error, offline banner, loading, and sign in (with, for Athena
// accounts, Forgot password and Choose your password).
import { html, useState, useEffect, store, useStore, api, copyText, toast } from './lib.js';
import { Icon } from './icons.js';
import { BrandLogo } from './brand.js';
import { OwlMark } from './athena-kit.js';
import { newChat, openPalette, resetSession } from './actions.js';

const brandName = () => document.title || 'AgentWebUI';

export function SystemState({ kind, detail }) {
  if (kind === 'missing') {
    return html`<div class="state-center">
      <span class="mono" style="font-size: 13px; color: var(--tx-3)">404</span>
      <div class="big">This chat doesn’t exist</div>
      <div class="sub">It may have been deleted, or the link is mistyped.</div>
      <div style="display: flex; gap: 8px"><button class="btn btn-p" onClick=${() => newChat()}>New chat</button><button class="btn" onClick=${openPalette}>Search chats</button></div>
    </div>`;
  }
  return html`<div class="state-center">
    <span class="ico" style="width: 44px; height: 44px; border-radius: 12px; background: var(--bad-soft); color: var(--bad)"><${Icon} name="error" size=${20} /></span>
    <div class="big">This page hit an error</div>
    <div class="sub">Your chats are safe. Reload to try again.</div>
    <div style="display: flex; gap: 8px"><button class="btn btn-p" onClick=${() => location.reload()}>Reload</button>
      ${detail && html`<button class="btn" onClick=${() => copyText(String(detail))}>Copy error details</button>`}</div>
  </div>`;
}

export function OfflineBanner() {
  const offline = useStore((s) => s.offline);
  if (!offline) return null;
  return html`<div role="status" class="banner warn"><${Icon} name="offline" /><span>You’re offline or the server stopped. Sending waits until it answers again.</span></div>`;
}

export function Loading() {
  return html`<div class="boot" aria-busy="true"><div class="skeleton" style="max-width: 760px; width: 100%">
    <span style="align-self: flex-end; height: 36px; width: 46%; border-radius: 16px"></span>
    <span></span><span></span><span style="width: 60%"></span><span style="height: 80px; border-radius: 10px"></span>
  </div></div>`;
}

// The sign-in layout: white whatever the theme, the whole Athena splash (brand/athena-splash.webp, shown as is: no
// crop, tint or motion) on the left, the form on the right (on phones the splash sits above the form).
const SPLASH = new URL('../brand/athena-splash.webp', import.meta.url).href;
// With AUTH_MODE=athena the pages are Athena's (Sign in, Forgot password, Choose your password): the owl, and the
// words of someone whose Admin gave them an account. Password mode keeps its own words.
function AuthFrame({ title, sub, children, aside, lead }) {
  const athena = useStore((s) => s.authMode === 'athena');
  return html`<div class="signin athena-signin">
    <aside class="brandside athena-side" aria-hidden="true">
      <div class="athena-stage"><img class="athena-splash" src=${SPLASH} alt="" width="1024" height="1536" decoding="async" /></div>
      <div class="athena-caption">
        <div class="athena-motto">Wishdom on Watch</div>
        <div class="athena-line">One agent that does the work of an entire support crew. Humans approve what goes out.</div>
      </div>
    </aside>
    <main class="signin-main">
      <div class="signin-brand">${athena ? html`<${OwlMark} size=${28} />` : html`<${BrandLogo} size=${26} />`}<span>${brandName()}</span></div>
      <div class="athena-band" aria-hidden="true"><img class="athena-splash" src=${SPLASH} alt="" width="1024" height="1536" decoding="async" /></div>
      <div class="signin-center">
        <div class="signin-form">
          <div>
            ${lead}
            <h1>${title}</h1>
            <p>${sub}</p>
          </div>
          ${children}
        </div>
      </div>
      <div class="signin-foot"><span>Self-hosted · your chats stay on this server</span>
        <span class="signin-aside">${aside || location.host}</span></div>
    </main>
  </div>`;
}

function Field({ id, label, error, errorId, children, ...input }) {
  return html`<div class="f"><label for=${id}>${label}</label>
    <div class="pw-wrap">
      <input id=${id} class=${error ? 'inp err' : 'inp'} aria-invalid=${!!error} aria-describedby=${error && errorId ? errorId : undefined} ...${input} />
      ${children}
    </div>
    ${error && errorId && html`<small id=${errorId} role="alert" style="color: var(--bad)">${error}</small>`}</div>`;
}

// Show / Hide inside a password box; one button can show several boxes (the new password and its repeat).
const ShowButton = ({ shown, onToggle, plural = false }) => html`<button type="button" class="pw-show" aria-pressed=${shown}
  aria-label=${`${shown ? 'Hide' : 'Show'} password${plural ? 's' : ''}`} onClick=${onToggle}>${shown ? 'Hide' : 'Show'}</button>`;

const NO_SIGN_UP = 'No sign-up. An Admin creates each account.';

export function SignIn() {
  const { emailRequired, authMode, consoleUrl, oneSignIn } = useStore((s) => ({ emailRequired: s.emailRequired, authMode: s.authMode,
    consoleUrl: s.consoleUrl, oneSignIn: s.oneSignIn }));
  const athena = authMode === 'athena';  // AUTH_MODE=athena: each person's own Athena account
  const [email, setEmail] = useState(() => store.get().authEmail || '');
  const [password, setPassword] = useState('');
  const [shown, setShown] = useState(false);
  const [code, setCode] = useState('');
  const [needCode, setNeedCode] = useState(false);
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    setExpired(false);
    try {
      const body = emailRequired ? { email, password } : { password };
      if (needCode) body.otp = code;
      const session = await api('/api/login', { method: 'POST', body });
      store.set({ signedIn: true, mustChange: !!session?.must_change_password, athenaUser: session?.user || null });
      window.dispatchEvent(new Event('awl:signed-in'));
    } catch (err) {
      if (athena && err.code === 'otp_required') { setNeedCode(true); setCode(''); }
      else if (athena && err.code === 'temp_expired') { setExpired(true); setPassword(''); }
      else if (athena) setError(err.message);
      else setError(err.status !== 401 ? err.message
        : emailRequired ? 'That email or password isn’t right. Use the ones your dashboard shows for this server.'
          : 'That password isn’t right. It is the PASSWORD set in the server’s .env file.');
    } finally { setBusy(false); }
  };
  const forgot = (e) => { e.preventDefault(); store.set({ authView: 'forgot', authEmail: email.trim() }); };
  const codeStep = needCode && html`<${Field} id="otp" label="Code from your authenticator app" type="text" inputmode="numeric"
    autocomplete="one-time-code" maxlength="7" value=${code} autofocus onInput=${(e) => setCode(e.target.value)}
    error=${error} errorId="otp-err" />`;
  const sub = needCode ? 'Enter the 6-digit code your authenticator app shows for this account.'
    : athena ? 'Use the email and password your admin gave you. First time here? You’ll choose your own password next.'
      : `Sign in to pick up where ${brandName()} left off.`;
  return html`<${AuthFrame} title=${athena ? `Sign in to ${brandName()}` : 'Welcome back'} sub=${sub} aside=${athena ? NO_SIGN_UP : ''}>
    <form onSubmit=${submit} class="signin-fields">
      ${emailRequired && html`<${Field} id="em" label="Email" type="email" autocomplete="username" value=${email} placeholder="name@company.com"
        onInput=${(e) => setEmail(e.target.value)} autofocus=${!needCode && !email} readonly=${needCode} error=${error && !needCode} />`}
      <${Field} id="pw" label="Password" type=${shown ? 'text' : 'password'} autocomplete="current-password" value=${password}
        placeholder="Your password" onInput=${(e) => setPassword(e.target.value)} autofocus=${(!emailRequired || !!email) && !needCode} readonly=${needCode}
        error=${!needCode && error} errorId="pw-err"><${ShowButton} shown=${shown} onToggle=${() => setShown(!shown)} /><//>
      ${codeStep}
      ${expired && html`<div class="nt warn" role="alert"><${Icon} name="locked" />
        <div><b>Your temporary password has expired</b><p>An unused temporary password stops working after a few days. Only an
          Admin can give you a new one. <a href="#" onClick=${forgot}>Who to ask</a></p></div></div>`}
      <button class="btn btn-p btn-lg" type="submit" disabled=${busy || !password || (emailRequired && !email) || (needCode && code.replace(/\D/g, '').length !== 6)}
        style="margin-top: 4px">${busy ? 'Signing in…' : 'Sign in'}</button>
      ${needCode && html`<button class="btn btn-g" type="button" onClick=${() => { setNeedCode(false); setCode(''); setError(''); }}>Use another account</button>`}
    </form>
    ${athena ? html`<p class="athena-forgot"><a href="#" onClick=${forgot}>Forgot your password?</a></p>
      ${(oneSignIn || consoleUrl) && html`<div class="nt info"><${Icon} name="link" />
        <div><b>One account for the chat and the console</b><p>${oneSignIn ? 'The same sign-in opens the console on this server.'
          : 'Use the same email and password in the console.'} You see and approve what your role allows.</p></div></div>`}`
      : html`<p class="athena-forgot">${emailRequired ? 'Forgot them? Your dashboard shows the email and password for this server.'
        : 'Forgot it? Whoever runs this server can change PASSWORD in .env.'}</p>`}
  <//>`;
}

// AUTH_MODE=athena, "Forgot your password?": there is no reset link and no email. Only an Admin can issue a new
// temporary password, so this page says who to ask (when Athena lists its Admins) and gives a message to send them.
export function Forgot() {
  const email = useStore((s) => s.authEmail);
  const [admins, setAdmins] = useState([]);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    let alive = true;
    api('/api/account/admins').then((r) => { if (alive && Array.isArray(r?.admins)) setAdmins(r.admins); }).catch(() => {});
    return () => { alive = false; };
  }, []);
  const message = `Hi, I can’t sign in to ${brandName()}. Could you reset my password in Settings → People and send me the new `
    + `temporary password?${email ? ` My sign-in email is ${email}.` : ''} Thanks.`;
  const copy = async () => {
    try { await navigator.clipboard.writeText(message); setCopied(true); }
    catch { toast('Couldn’t copy. Select the text and copy it yourself.'); }
  };
  const back = () => store.set({ authView: null });
  const who = admins.length === 0 ? '' : admins.length === 1 ? admins[0]
    : `${admins.slice(0, -1).join(', ')} or ${admins[admins.length - 1]}`;
  return html`<${AuthFrame} title="Ask your admin to reset your password"
      sub="Passwords can’t be reset from this page or by email. Only an Admin can reset yours." aside=${NO_SIGN_UP}>
    <ol class="auth-steps" aria-label="How it works">
      <li><span class="n">1</span><span><b>${who ? `Ask ${who}` : 'Ask an Admin on your team'}</b>
        <span>${admins.length === 2 ? 'Either of them can do it. ' : admins.length > 2 ? 'Any of them can do it. ' : ''}In Slack, by phone or in person. The message below says what they need to do.</span></span></li>
      <li><span class="n">2</span><span><b>They give you a new temporary password</b>
        <span>${brandName()} shows it to your admin once. They share it with you personally.</span></span></li>
      <li><span class="n">3</span><span><b>Sign in and choose your own</b>
        <span>Until you do, you can only set a new password or sign out.</span></span></li>
    </ol>
    <section class="auth-message" aria-labelledby="msg-h">
      <h2 id="msg-h">A message you can send your admin</h2>
      <blockquote>${message}</blockquote>
      <button type="button" class=${copied ? 'btn btn-lg auth-copied' : 'btn btn-p btn-lg'} aria-live="polite" onClick=${copy}>
        <${Icon} name=${copied ? 'check' : 'copy'} size=${16} />${copied ? 'Copied. Paste it to your admin' : 'Copy message'}</button>
    </section>
    <div class="nt info"><${Icon} name="shield" />
      <div><p><b class="auth-inline">${brandName()} never emails passwords or reset links.</b>${` If you get one that claims to be from ${brandName()}, don’t open it. Tell your admin.`}</p></div></div>
    <button type="button" class="btn btn-lg" onClick=${back}><${Icon} name="chevron-left" size=${16} />Back to sign in</button>
  <//>`;
}

// How strong a new password looks, in words: length counts most, then a mix of kinds of characters. Athena's own
// rules decide; this only helps while typing.
function strength(pw) {
  if (!pw) return null;
  const kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter((re) => re.test(pw)).length;
  if (pw.length < 12) return { score: 1, word: 'Too short', tone: 'bad' };
  if (pw.length >= 20 || (pw.length >= 16 && kinds >= 3)) return { score: 4, word: 'Strong', tone: 'ok' };
  if (pw.length >= 16 || kinds >= 3) return { score: 3, word: 'Good', tone: 'ok' };
  return { score: 2, word: 'Fair', tone: 'warn' };
}

const initials = (name) => String(name || '?').split(/[\s@._-]+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join('') || '?';

// AUTH_MODE=athena: a temporary password (forced) or one the person wants to change, from the account menu.
export function ChangePassword({ forced }) {
  const user = useStore((s) => s.athenaUser);
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [again, setAgain] = useState('');
  const [shown, setShown] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    if (next !== again) { setError('The two new passwords don’t match.'); return; }
    setBusy(true);
    setError('');
    try {
      await api('/api/account/password', { method: 'POST', body: { current_password: current, new_password: next } });
      store.set({ mustChange: false, changingPassword: false });
      toast('Password changed. Your other sessions were signed out.');
      window.dispatchEvent(new Event('awl:signed-in'));
    } catch (err) {
      setError(err.message);
    } finally { setBusy(false); }
  };
  const signOut = async () => {
    await api('/api/logout', { method: 'POST' }).catch(() => {});
    resetSession(); // nothing of this person stays for the next one (it also clears mustChange and changingPassword)
    store.set({ signedIn: false });
  };
  const email = user?.email || '';
  const local = email.split('@')[0].toLowerCase();
  const lower = next.toLowerCase();
  const rules = [
    ['At least 12 characters', next.length >= 12],
    ['Not your email address', !!next && (!email || (lower !== email.toLowerCase() && lower !== local))],
    [forced ? 'Not the temporary one' : 'Not the current one', !!next && next !== current],
    ['Both entries match', !!next && next === again],
  ];
  const s = strength(next);
  const lead = user && html`<span class="auth-who"><span class="auth-avatar" aria-hidden="true">${initials(user.name || email)}</span>
    Signed in as <b>${user.name || email}</b></span>`;
  return html`<${AuthFrame} title=${forced ? 'Choose your own password' : 'Change password'} lead=${lead}
      sub=${forced ? 'The password your admin gave you was temporary. Until you choose your own, you can only change it or sign out.'
        : 'Changing it signs out your other sessions.'} aside="Forgot it later? Only your admin can reset it.">
    <form onSubmit=${submit} class="signin-fields">
      ${email && html`<input type="email" autocomplete="username" value=${email} hidden readonly />`}
      <${Field} id="cur" label=${forced ? 'Temporary password' : 'Current password'} type="password" autocomplete="current-password"
        value=${current} onInput=${(e) => setCurrent(e.target.value)} autofocus />
      <${Field} id="new" label="New password" type=${shown ? 'text' : 'password'} autocomplete="new-password" value=${next}
        aria-describedby="pw-strength" onInput=${(e) => setNext(e.target.value)}><${ShowButton} shown=${shown} plural onToggle=${() => setShown(!shown)} /><//>
      ${s && html`<div class="pw-meter" id="pw-strength">
        <div class="bars" aria-hidden="true">${[1, 2, 3, 4].map((i) => html`<span key=${i} class=${i <= s.score ? s.tone : ''}></span>`)}</div>
        <div class="line"><span class="m">Strength</span><b class=${s.tone}>${s.word}</b><span class="m right">${next.length} characters</span></div>
      </div>`}
      <${Field} id="again" label="New password, again" type=${shown ? 'text' : 'password'} autocomplete="new-password" value=${again}
        onInput=${(e) => setAgain(e.target.value)} error=${error} errorId="pw-change-err" />
      <ul class="pw-rules" aria-label="Password rules">${rules.map(([text, ok]) => html`<li key=${text} class=${ok ? 'ok' : ''}>
        <span class="tick" aria-hidden="true">${ok && html`<${Icon} name="check" size=${11} />`}</span>${text}<span class="sr">${ok ? ' (done)' : ' (not yet)'}</span></li>`)}</ul>
      <button class="btn btn-p btn-lg" type="submit" disabled=${busy || !current || !next || !again} style="margin-top: 4px">
        ${busy ? 'Saving…' : forced ? 'Save and continue' : 'Change password'}</button>
      ${forced
        ? html`<button class="btn btn-g" type="button" onClick=${signOut}><${Icon} name="signout" size=${16} />Sign out</button>`
        : html`<button class="btn btn-g" type="button" onClick=${() => store.set({ changingPassword: false })}>Cancel</button>`}
    </form>
    <p class="athena-forgot">Saving signs you out on other devices. Your admin never sees the password you choose.</p>
  <//>`;
}
