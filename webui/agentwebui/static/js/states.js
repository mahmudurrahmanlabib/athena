// App states (System states board): not found, page error, offline banner, loading, and sign in.
import { html, useState, useLayoutEffect, store, useStore, api, copyText, toast } from './lib.js';
import { applyPrefs } from './prefs.js';

const brandName = () => document.title || 'AgentWebUI';
import { Icon } from './icons.js';
import { BrandLogo } from './brand.js';
import { newChat, openPalette } from './actions.js';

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

// The sign-in layout: the Athena artwork on the left, the form on the right (on phones the art is a band above the
// form). The art is a mask (athena-login.css), so its ink comes from the theme. Always light, whatever theme this
// browser saved; that theme returns once signed in.
function AuthFrame({ title, sub, children, foot }) {
  useLayoutEffect(() => {
    applyPrefs({ ...store.get().prefs, theme: 'light' });
    return () => applyPrefs(store.get().prefs);
  }, []);
  return html`<div class="signin athena-signin">
    <aside class="brandside athena-side" aria-hidden="true">
      <div class="athena-glow"></div>
      <div class="athena-stage"><div class="athena-art"></div></div>
      <div class="athena-caption">
        <div class="athena-motto">Wisdom on watch.</div>
        <div class="athena-line">One agent that does the work of an entire support crew. Humans approve what goes out.</div>
      </div>
    </aside>
    <main class="signin-main">
      <div class="signin-brand"><${BrandLogo} size=${26} /><span>${brandName()}</span></div>
      <div class="athena-band" aria-hidden="true"><div class="athena-art"></div></div>
      <div class="signin-center">
        <div class="signin-form">
          <div>
            <h1>${title}</h1>
            <p>${sub}</p>
          </div>
          ${children}
          ${foot && html`<p class="athena-forgot">${foot}</p>`}
        </div>
      </div>
      <div class="signin-foot"><span>${location.host}</span><span style="margin-left: auto">Self-hosted · your chats stay on this server</span></div>
    </main>
  </div>`;
}

function Field({ id, label, error, errorId, ...input }) {
  return html`<div class="f"><label for=${id}>${label}</label>
    <input id=${id} class=${error ? 'inp err' : 'inp'} aria-invalid=${!!error} aria-describedby=${error && errorId ? errorId : undefined} ...${input} />
    ${error && errorId && html`<small id=${errorId} role="alert" style="color: var(--bad)">${error}</small>`}</div>`;
}

export function SignIn() {
  const { emailRequired, authMode } = useStore((s) => ({ emailRequired: s.emailRequired, authMode: s.authMode }));
  const athena = authMode === 'athena';  // AUTH_MODE=athena: each person's own Athena account
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [code, setCode] = useState('');
  const [needCode, setNeedCode] = useState(false);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError('');
    try {
      const body = emailRequired ? { email, password } : { password };
      if (needCode) body.otp = code;
      const session = await api('/api/login', { method: 'POST', body });
      store.set({ signedIn: true, mustChange: !!session?.must_change_password, athenaUser: session?.user || null });
      window.dispatchEvent(new Event('awl:signed-in'));
    } catch (err) {
      if (athena && err.code === 'otp_required') { setNeedCode(true); setCode(''); }
      else if (athena) setError(err.message);
      else setError(err.status !== 401 ? err.message
        : emailRequired ? 'That email or password isn’t right. Use the ones your dashboard shows for this server.'
          : 'That password isn’t right. It is the PASSWORD set in the server’s .env file.');
    } finally { setBusy(false); }
  };
  const codeStep = needCode && html`<${Field} id="otp" label="Code from your authenticator app" type="text" inputmode="numeric"
    autocomplete="one-time-code" maxlength="7" value=${code} autofocus onInput=${(e) => setCode(e.target.value)}
    error=${error} errorId="otp-err" />`;
  const foot = athena ? 'Forgot your password? Ask an Admin to reset it. There is no sign-up.'
    : emailRequired ? 'Forgot them? Your dashboard shows the email and password for this server.'
      : 'Forgot it? Whoever runs this server can change PASSWORD in .env.';
  return html`<${AuthFrame} title="Welcome back" sub=${needCode ? 'Enter the 6-digit code your authenticator app shows for this account.'
      : `Sign in to pick up where ${brandName()} left off.`} foot=${foot}>
    <form onSubmit=${submit} style="display: flex; flex-direction: column; gap: 14px">
      ${emailRequired && html`<${Field} id="em" label="Email" type="email" autocomplete="username" value=${email}
        onInput=${(e) => setEmail(e.target.value)} autofocus=${!needCode} readonly=${needCode} error=${error && !needCode} />`}
      <${Field} id="pw" label="Password" type="password" autocomplete="current-password" value=${password}
        onInput=${(e) => setPassword(e.target.value)} autofocus=${!emailRequired && !needCode} readonly=${needCode}
        error=${!needCode && error} errorId="pw-err" />
      ${codeStep}
      <button class="btn btn-p btn-lg" type="submit" disabled=${busy || !password || (emailRequired && !email) || (needCode && code.replace(/\D/g, '').length !== 6)}
        style="margin-top: 4px">${busy ? 'Signing in…' : 'Sign in'}</button>
      ${needCode && html`<button class="btn btn-g" type="button" onClick=${() => { setNeedCode(false); setCode(''); setError(''); }}>Use another account</button>`}
    </form>
  <//>`;
}

// AUTH_MODE=athena: a temporary password (forced) or one the person wants to change, from the account menu.
export function ChangePassword({ forced }) {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [again, setAgain] = useState('');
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
    store.set({ signedIn: false, mustChange: false, changingPassword: false });
  };
  const email = store.get().athenaUser?.email;
  return html`<${AuthFrame} title=${forced ? 'Choose your password' : 'Change password'}
      sub=${forced ? 'The password you signed in with was temporary. Choose your own to continue.'
        : 'Changing it signs out your other sessions.'}>
    <form onSubmit=${submit} style="display: flex; flex-direction: column; gap: 14px">
      ${email && html`<input type="email" autocomplete="username" value=${email} hidden readonly />`}
      <${Field} id="cur" label=${forced ? 'Temporary password' : 'Current password'} type="password" autocomplete="current-password"
        value=${current} onInput=${(e) => setCurrent(e.target.value)} autofocus />
      <${Field} id="new" label="New password" type="password" autocomplete="new-password" value=${next}
        onInput=${(e) => setNext(e.target.value)} />
      <${Field} id="again" label="New password, again" type="password" autocomplete="new-password" value=${again}
        onInput=${(e) => setAgain(e.target.value)} error=${error} errorId="pw-change-err" />
      <button class="btn btn-p btn-lg" type="submit" disabled=${busy || !current || !next || !again} style="margin-top: 4px">
        ${busy ? 'Saving…' : 'Change password'}</button>
      ${forced
        ? html`<button class="btn btn-g" type="button" onClick=${signOut}>Sign out</button>`
        : html`<button class="btn btn-g" type="button" onClick=${() => store.set({ changingPassword: false })}>Cancel</button>`}
    </form>
  <//>`;
}
