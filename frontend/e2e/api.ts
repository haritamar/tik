/**
 * The header the app's own pages send with every change (the local server refuses a change
 * without it, old#633). The specs' direct `page.request` calls to the API send it by hand, so the
 * pages themselves are held to sending it: a page that stops would fail its test.
 */
export const CSRF = { "X-Tik-Csrf": "1" };
