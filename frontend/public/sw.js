// tik's service worker, for notifications only (old#357). It answers no requests and keeps no files,
// so the app loads and updates as it does without it. A message from the server is a code, the
// reader's language and, when it is about one portfolio, its id; the morning's summary also has how
// many things wait. The words are here, and equal to `notifications.words` in the locale files
// (src/push/sw.test.ts checks it). They show on a lock screen: never a name, an email or an amount.

const WORDS = {
  he: {
    approval_waiting: "מישהו ממתין לאישור שלכם ב־tik",
    summary_one: "דבר אחד ממתין לכם ב־tik",
    summary_two: "שני דברים ממתינים לכם ב־tik",
    summary_other: "{{count}} דברים ממתינים לכם ב־tik",
    updates_failing: "העדכונים האוטומטיים של tik נכשלים שוב ושוב",
    invited: "הוזמנתם לתיק ב־tik",
    invitation_accepted: "מישהו הצטרף לתיק ב־tik בעקבות הזמנה ששלחתם",
    other: "יש עדכון חדש ב־tik",
  },
  en: {
    approval_waiting: "Someone is waiting for your approval in tik",
    summary_one: "tik has {{count}} thing waiting for you",
    summary_other: "tik has {{count}} things waiting for you",
    updates_failing: "tik's automatic updates keep failing",
    invited: "You were invited to a portfolio in tik",
    invitation_accepted: "Your invitation in tik was accepted",
    other: "There's something new in tik",
  },
};

/** Where a tap leads. People and the members are in Settings; an invitation is above every page. */
const PAGES = {
  approval_waiting: "/#/settings",
  summary: "/#/data",
  updates_failing: "/#/data",
  invited: "/#/",
  invitation_accepted: "/#/settings",
};

self.addEventListener("install", () => {
  void self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

function read(data) {
  try {
    return data.json() ?? {};
  } catch {
    return {};
  }
}

/** The words for a code, in the form its count takes (as i18next picks it). */
function say(lang, code, count) {
  const words = WORDS[lang];
  if (code !== "summary") return words[code];
  if (!Number.isInteger(count)) return words.other;
  const form = `summary_${new Intl.PluralRules(lang).select(count)}`;
  return (words[form] ?? words.summary_other).replace("{{count}}", count);
}

const windows = () => self.clients.matchAll({ type: "window", includeUncontrolled: true });

// Every message shows a notification, also one this version doesn't know: browsers require it.
self.addEventListener("push", (event) => {
  const { code, lang: asked, portfolio, count } = read(event.data);
  const lang = Object.hasOwn(WORDS, asked) ? asked : "he";
  const known = Object.hasOwn(PAGES, code);
  const shown = self.registration.showNotification(say(lang, known ? code : "other", count), {
    lang,
    dir: lang === "he" ? "rtl" : "ltr",
    icon: "/icon-192.png",
    tag: known ? code : "other", // a newer one replaces it,
    renotify: true, // and alerts again: it is about something else
    data: known ? { page: PAGES[code], portfolio } : { page: "/" },
  });
  // A page that is open reads its lists again.
  const told = windows().then((open) => {
    for (const page of open) page.postMessage({ notification: code });
  });
  event.waitUntil(Promise.all([shown, told]));
});

async function open(page, portfolio) {
  const [tab] = await windows();
  if (tab) {
    try {
      // The page goes there itself (src/push/opened.ts): `navigate` would load it again when it is
      // there already, and lose what is half typed.
      tab.postMessage({ open: page, portfolio });
      await tab.focus();
      return;
    } catch {
      // Just closed: a new one then.
    }
  }
  // After the #, so it isn't sent to the server; the page takes it out of its address.
  await self.clients.openWindow(portfolio ? `${page}?portfolio=${portfolio}` : page);
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const { page, portfolio } = event.notification.data ?? {};
  event.waitUntil(open(page ?? "/", portfolio));
});
