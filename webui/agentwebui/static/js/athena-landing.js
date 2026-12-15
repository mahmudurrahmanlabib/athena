// Where the page lands after someone signs in to Athena (ATHENA_URL): the chat's home (#/), never the Athena tab or the
// page they were on before, unless they opened the page with a deep link (an address with a route, from a notification,
// Slack or the console) and signed in from there. A reload while signed in stays where it is. No imports, so the
// server's tests can run it with node. Athena-specific (this fork).

// The route part of an address's hash: '#/athena/inbox?kind=tickets' → 'athena/inbox'; '', '#', '#/' → ''.
export const routeOf = (hash) => String(hash || '').replace(/^#\/?/, '').split('?')[0].replace(/\/+$/, '');

// A deep link: any route, or the home with a question to ask (#/?ask=…).
export const isDeepLink = (hash) => !!routeOf(hash) || /[?&]ask=/.test(String(hash || ''));

// One per page. `opened` is the hash the page was opened with.
export function createLanding(opened) {
  let ready = false; // the app has been shown signed in at least once
  let pending = false; // someone is signing in (or choosing their first password): land once they're in
  let deep = null; // the deep link the page was opened with, kept through the sign-in
  return {
    // The sign-in page or the first-password page is showing.
    signingIn() {
      if (!ready && !pending && isDeepLink(opened)) deep = opened;
      pending = true;
    },
    // The app is ready for a signed-in person. The hash to land on, or null to stay where the address says.
    arrive({ athena }) {
      ready = true;
      if (!pending) return null;
      pending = false;
      const to = deep;
      deep = null;
      return athena ? to || '#/' : null;
    },
  };
}
