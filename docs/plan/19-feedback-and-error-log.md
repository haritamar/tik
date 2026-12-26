## Feedback and the error log

A user points at part of a screen and writes what is wrong; tik itself records the files it couldn't read and its own unexpected errors. Both go into one inbox in the database, which whoever runs tik works through with `tik feedback` and the `triage-feedback` skill.

**Principles:**

- **Privacy first.** No screenshot. Everything tik captures by itself is masked before it is stored: every name and number is hidden. Only the user's own note is kept as written, and the dialog asks them to leave out what they'd rather not share.
- **Each user sees only their own** feedback, and the errors their actions caused, in Settings, also in a shared portfolio. A closed item shows "Fixed" with its date, or the reply when it won't be fixed. Users may delete their own open items.
- **An error is said in plain words** ("A file couldn't be read"), never as a trace.
- **Looking at a user's file needs that user's consent.** The masked item is made to be enough without the file.
- **What doesn't go here:** a brand-new format (nothing in it is known wording, so only its shape is logged; the `inspect-real-report` skill takes over), and a wrong figure without an error, which only feedback can report.

**Masking (`tik/diagnostics/`).** One reader per file type, not per parser: spreadsheet grid, PDF, XML, JSON.

- `mask_text`: a number becomes its shape (`9,999.99`), a date its format, and any other run of text is kept only when the whole run is known vocabulary (compared after `normalize_text`); otherwise it becomes its length, `‹n›`. A token mixing letters and digits keeps its shape only.
- The vocabulary is what the parsers declare (each module's `VOCABULARY`: headers, sheet names, labels) and the seed action mappings. **Never a user's own mappings**, which can be any text they typed.
- An excerpt is bounded: the failing row with two around it and the header for a grid, the nearby text pieces with their positions for a PDF, the path to the failing element and its neighbours for XML.
- The size of a failed check is kept as a band (`gap_band`: under 1, up to 100, over 100, in its currency), never the amount.
- A stack trace keeps exception types and frames (file, function, line), never messages, arguments or local values (`trace.scrub`).
- A privacy test per reader feeds invented names, account numbers, amounts and dates and checks that none comes out.

**Where a parser failed.** `ParseError` (and the errors of the track, Maya and catalog readers) derive from `LocatedError`: a `location` and a `gap`. The `located(...)` context around a parser's row, line and element loops sets the location; the innermost one wins and the raise sites don't change. Rows, pages and lines are 0-based, as the reader sees them. A failure about the whole file (a missing sheet or header, a sum over a table) has no location. The message itself is never stored, since it may hold a cell's value.

**The error log (`tik/errorlog.py`).**

- `record_error` writes in a session and transaction of its own, after the request's rollback, and never raises: a failed capture changes neither the answer nor its status, and it waits at most half a second for a busy database.
- **Captured:** an upload that isn't recognised, read or parsed; a check that fails when a file is read again; a crash while saving; any other unexpected 500 (with the route's template, never its values); a failed rebuild; a failed fetch (the broker's error codes only); an unreadable price file (Maya's or TASE's); a crash reading a track file; a page that crashed in the browser. **Not captured:** expected refusals, 4xx answers and preview blockers, which are questions on Data.
- **One row per problem:** a fingerprint (kind, code, stage, location, frames, user, portfolio, file hash, broker codes) counts repeats. A repeat of a closed error opens it again.
- **`code`** is the exception's class and the parser's module, never text from a message.
- **Retention:** closed errors are deleted after 180 days; open ones and feedback are kept.
- **The file itself:** a file that fails to read is kept, so it can be read once fixed. Locally it stays in the raw store. Hosted it is kept for 30 days under `unreadable/`; the user is told on the failed file's row and can decline, which deletes it at once, and it is deleted when its error is settled (`DELETE /api/errors/{id}/file`).
- **Browser crashes:** an error boundary around the shell and one around each page show a short message with "Try again" and "Reload". Each crash is sent once per page load as `{type, path, route}` and nothing else: the error's name if it looks like an identifier, the boundaries' names, and the route's pattern. The server refuses any other shape, and a route the app doesn't have. It caps a user's open crash rows (`CRASH_OPEN_CAP`, 50).

**Giving feedback (`frontend/src/feedback/`, `tik/feedback.py`).**

- A Feedback button turns on a picking mode: hover outlines, a click or tap chooses a card, chart, row, message or page part (the nearest pickable ancestor, "Bigger" for the next one up), and the keyboard works too. The page's own elements are never touched and the click does nothing else.
- **Sent with the note:** the portfolio, the route and an allow-list of its parameters (never the search text), language, theme, viewport, pointer, app version, and the element's role, label, text, translation key and `data-fb` path. Label and text are masked in the browser, with the app's own wording as the vocabulary, and again on the server. The dialog shows exactly what will be sent. Feedback and errors from the demo portfolio are marked as such by the server (docs/plan/20-demo-portfolio.md, "Who sees it").
- `data-fb` names are fixed words in the code, never built from data. The server keeps a translation key only if it is a real one and refuses a path with a run of four digits.
- Viewers may send feedback too.

**Working through it.** Items are `F<n>` (feedback) and `E<n>` (errors). `tik feedback list` and `show` print only what is stored, users and portfolios by id. `done` (with its PR), `wontfix` (with a reason), `reopen` and `link` (the same problem reported more than once) change the database and ask first. `file E7` prints where an error's file is, never its contents, and is refused while other users exist. The skill lists, groups, finds the code, and puts a fix, a question or won't fix for each item in one table for approval.
