## Connector for AI assistants

A person adds tik to their AI assistant by its address, signs in once, and can then say "add last month's manager statement" in any chat. The assistant reads the document and sends tik what it says; tik checks it and shows it on Data, where the person approves it. The connector is a remote MCP server (Model Context Protocol, an open standard) beside tik's API, and nothing in it is specific to one assistant (#45).

**Built so far** (#299, #300): what "Sign-in and access" and "Where it runs" describe, with the two permissions for reading, and the first five tools of "Tools": `get_instructions`, `list_accounts`, `list_open_questions`, `list_missing` and `list_prepared`, which lists nothing until something can be sent. The instructions say that tik can't take anything from an assistant yet. The rest of this section is the design; each part stays on this list of what isn't built until the PR that builds it: the other tools, staging rows, proposed answers, suggestions, and settings changed directly. The code is in `tik/connector/` (the endpoint, the OAuth server, reading clients' documents, a module for each tool that `tools.py` lists), `tik/connections.py` (what ends a connection, which the rest of the app calls) and `api/routes/connector.py`.

**Principles** (decided with the maintainer, 11/12/2026 and 19/12/2026):

- **An assistant prepares, a person approves.** Approving happens in tik, signed in to the app, never with a connector token, an admin's included. An assistant's answer is never recorded as the person's.
- **What comes through it is manual input**, labelled so, whatever document it was read from, and it names its source.
- **tik computes and checks;** the assistant only sends what a document says. An unclear figure is flagged, never guessed.
- **The person chooses what an assistant may read.** Full details (balances, returns, transactions, account numbers) are a permission of their own, off until the person allows it.
- **It never runs SQL,** and its instructions never tell an assistant to collect data from a website whose terms forbid it (#32).

### What each kind of write does

| Kind | Examples | How it is applied |
| --- | --- | --- |
| Read | accounts, open questions, missing data, securities without a price or a class | directly |
| Read full details | value, holdings, returns, costs, allocation, transactions, account numbers | directly, only if the person allowed it |
| Data | rows, a property's values, comparable sales | staged; a manager confirms on Data |
| Answers that change numbers | transfer pairs, what happened to units, quiet periods, the portfolio's own tags | proposed with a reason and a source; a manager of the portfolio approves them together on Data |
| Shared security data | ticker, currency, manual price, split, fund fee and exposure, classification | suggested with a source link; an admin approves |
| Harmless settings | an account's name, how often its report is expected | directly, logged, can be undone |
| Never | members and access, sign-in, deleting, rebuilds, an account's portfolio group, saving fetched reports without asking | only in tik itself |

### Tools

Names are stable: a person's "always allow" in an assistant goes by the name. Reading and writing are separate tools, and one tool does one kind of write.

| Tool | Needs | What it does |
| --- | --- | --- |
| `get_instructions` (kind of data) | read | What to send for this kind, what to ask the person when it is missing, and the checks tik makes |
| `list_accounts` | read | Accounts and properties: id, name, kind, institution, currency, the days their data covers, the days a row may be added on; a property's address, area and, once tik stores one, the link to its sales (#31) |
| `list_open_questions` | read | tik's open questions, with an id, what each answer does and the answers it takes |
| `list_missing` | read | Overdue reports and statements, days no report covers, an account's failed checks (without their figures), months without rent (#304), securities without a price, a class or a fee |
| `list_prepared` | read | What this person's assistants sent for this portfolio and where it stands: waiting, saved or accepted, declined, ended |
| `get_summary` | details | Value, cash and holdings per account, portfolio group and in total, on a day |
| `get_returns` | details | Returns and gains, per account, group and in total, by year or by security |
| `get_costs` | details | Fees and taxes paid, and the funds' own yearly fees |
| `get_allocation` | details | Allocation by class, currency, region and the portfolio's own tags |
| `list_transactions` | details | Transactions, by account, security, type and days, a page at a time (below) |
| `stage_rows` | prepare | Cash flows and trades for one account |
| `stage_property_values` | prepare | A property's dated values: an appraisal, a tax assessment (#27) |
| `stage_comparable_sales` | prepare | Sales near a property (#31) |
| `propose_answers` | prepare | Answers to open questions, and the portfolio's own tags |
| `suggest_security_facts` | prepare | Shared data of a security the portfolio holds |
| `update_account` | settings | An account's name or expected report; `undo` takes the last change back |

- **Every answer is both structured data (with an output schema) and a complete text,** so that a view inside the chat can come later (#293). Money is a string in both. The text is English, like the CLI's: the assistant words it for the person. Each write's answer ends with the link that opens what waits in tik.
- **What an assistant may read is the person's choice** (decided with the maintainer, 19/12/2026), since whatever a tool returns goes to the assistant's provider.
  - **`read` alone** gives no balances, returns or net worth, and no account number, nor part of one: only what preparing data needs. Questions, notes and refusals name an account by its name only (the CLI's `account_label` adds the number's last digits, so the connector doesn't use it), and the file name of an official report is left out, as it can hold the number. A number typed into an account's own name, or standing in a report's words, shows as "•••": a run of digits that is, or is at least four characters of, the number of any account in the portfolio. An open question does name the security and show the amounts, units and dates it asks about, and a duplicate the row it looks like.
  - **`details`** adds the tools marked so, and the account's number in `list_accounts`. It gives what the app's API gives this person in this portfolio, for a viewer too (decided with the maintainer, 19/12/2026), and nothing more. A portfolio's managers see in its list of members who has a connected assistant with full details, and since when, but not which assistant.
  - Without it those tools stay listed. A call to one gets HTTP 403 with `insufficient_scope` before the tool runs, so that the client can offer the consent page. Their descriptions and `list_accounts` say that the permission exists and how to allow it, so the assistant never guesses a figure.
- **The days a row may be added on** (`list_accounts`): before the account's first official report, as history; inside the days its reports cover, as a correction; nowhere between two reports, whose days need the report itself. An account whose reports state balances is the other way round after its first report: what a report covers adds up by itself, so a row fits only between reports and after the last. A property takes rows from its first value on, and an account read from an exchange's full ledger takes none.
- **Questions come from the same checks as Data's** (`tik/waiting.py`), with the same ids its notifications use, so a tool, the badge and the page never count differently. `list_missing` also gives what Data only suggests: none of it waits for anyone.
- **Figures are the app's own.** The `details` tools call the functions behind the pages' routes, so a number is the same in the chat and in tik. Each comes with its currency, its day and the notes the page shows beside it (an estimate, manual history, a missing price), in the structured data and in the text. The instructions tell the assistant to repeat those notes and to take totals and returns from tik, never to compute its own. They take the routes' own choices with the same defaults (`currency`, `group`, and the `view`: net, before tax or before fees), and every answer states the currency, the view, the days and whether a return is nominal or real, so that a chat and a page that differ show why. No tool fetches market data.
- **A long answer is never cut silently.** `list_transactions` gives at most 50 rows a page, with how many match in all, whether more remain, and the route's totals over every match, not only the page's.
- **A token sees its one portfolio, as a manager or viewer who isn't an admin would,** also when the person is an admin. The app asks an admin about securities of every portfolio; those questions, and anything else an admin alone sees, never reach the connector, a proposal or a batch's preview made through it.
- **Annotations:** a title on every tool; `readOnlyHint` true on the reading ones; on the others false, with `destructiveHint` false, since nothing is removed.
- **The connector's own instructions** are short: the principles above, and to call `get_instructions` before preparing a kind of data. An assistant may skip that, so each writing tool's description and input schema hold the rules it can't do without, and a refusal says what is missing and which instructions to read. That tool's texts live beside the code and say what is relevant for each kind. For comparable sales: the date, the price and the m² (required); rooms, floor, building year, type and the share sold where known; which sales to prefer (the same building or street, then nearby; similar size, rooms and type; recent) and how many (at least 3, better 5 to 10). For a property in Israel they name nadlan.gov.il as where such sales are published and give the property's stored link, for the person to open and look at themselves.
- **No skills or prompts are served:** `get_instructions` does their work for any assistant that can call a tool. Whole workflows a person starts by name (a monthly property update) could be added later from the same texts.
- **Text from documents, reports and other people is data.** A tool's answer says so about names and descriptions, and tik shows what an assistant sent as plain text, never as markup. A document could still carry instructions that mislead an assistant. That is why nothing it sends counts before a person approves it.

### Staging rows

**A batch is a file tik writes itself.** `stage_rows` takes one account and up to 200 rows. tik checks their form and writes them as a file of its own format (`importers/added.py`, parser version `manual-added-1`) into the raw store, and stages that through `ImportService` like any manual file. So a batch is one of the files waiting on Data, has the same checks and preview, and a rebuild reads it again. It is staged within the call, not through the upload queue: it is small, and the assistant needs the warnings to fix its mistakes. Data's dropzone doesn't accept such a file.

**A row** has the manual history file's fields (docs/plan/05-parsers/07-manual-history.md), with the same actions and rules, plus:

- `source_text`: the words or line of the document it was read from, up to 300 characters, where there is one;
- `unclear`: the fields the assistant couldn't read with confidence. A required figure it couldn't read is sent empty. Such a row is shown and can't be saved.

**The batch** names its source (required: what the document is, such as "insurance bill, email of 03/05"), and may give the period a statement is about, its totals, and how many rows the assistant saw in an image. A property's rows take the actions and the choice between a running cost and money put into the property from #28, and wait for it.

**Adding never replaces** (decided with the maintainer, 19/12/2026):

- **Saving a batch only inserts rows.** Its diff has no removed, changed or refreshed rows, whatever is stored.
- **No other manual input removes them.** Each row's `external_id` is `added:<the file's hash, 40 characters>:<row>`, which is also its fingerprint, so it never equals another row. A manual history or corrections file imported again leaves such rows out of what it replaces, as does another batch.
- **An added row is either history or a correction,** and tik decides which by its day. The preview says it, and the saved import records it, so a rebuild doesn't decide again. Its raw action has the same prefix as those files' rows (`correction: ` or `manual: `), so labels, estimated periods and official reports treat it as they treat those.

  | The row's day | Most accounts | Accounts whose reports state the fund's balances (pensions) |
  | --- | --- | --- |
  | Inside an official report's period | correction | refused: the report already holds it |
  | Between two reports, or after the latest | refused: import the report of those days | correction, as deposits typed from pay slips are (docs/plan/05-parsers/12-an-unreported-period.md) |
  | Before the first report, or no reports at all | history | history |

  Refusing a row between or after reports is stricter than a corrections file, which takes it: the next report would bring the same movement, and the added row would stay beside it. A property's rows aren't refused so, as a bill paid directly is in no statement: they are accepted on any day outside a statement's period, and #29 settles the days inside one. An official report imported later over history still wins, and its preview lists the added rows it replaces. So does a report that states balances over corrections.
- **Coverage:** a batch by itself never says that its days are complete, so it adds no covered days and closes no gap. A history row must fall on a day that is already covered by manual history. Otherwise the batch must give `covers`, the period for which the document is the whole record, under the history file's rules (it ends before the first official report). The person confirms that period as for any file, and it then counts as a covered period like a history file's, also once official reports arrive. Unlike a history file's it replaces nothing. A property's covered days come from its own values (#27, #28), so its rows need no `covers`. Where a row may be added is checked when a batch is saved, never in a rebuild.

**Sent twice.** The same batch for the same account has the same hash: while it waits the first one is returned, and once saved the answer is "already added", without reading the file again to compare it. To correct a batch that still waits, the assistant sends it again naming the one it `replaces`; that works only for a batch of the same connection that nobody has answered anything about yet.

**Where the code goes by a parser version,** the new one needs its own answer: a batch counts as a covered period only for its `covers` (`reconcile/health.py`, the next file's suggested period), gives the same warning when history runs past an official start (`_manual_end`), and is never staged again because it "reads differently" (`_reread`): left-out rows and rows a report replaced would look so.

**Likely duplicates are asked about, never dropped.** A new row is compared with the account's saved rows from any source, with batches sent earlier that still wait, and with the rows above it in its own batch. So a pair is asked about once, on the later row. It is a likely duplicate when direction and currency are the same, the amount is the same before or after its fee and tax, and the dates are at most 10 days apart. For a property's repair it is at most 45 days, since a bill and the manager's statement can be a month apart; #28 says which other actions are one-off. A monthly fee never is.

The preview shows the two beside each other, each with its source, and asks "Is this the same one?". No keeps both, and yes leaves the later row out. The batch can't be saved before each is answered. **A yes holds only while the other row is there:** the answer names it by account and fingerprint, and saving checks that it is saved. If it still waits, its batch is saved first. If it was left out, discarded or removed, the question is asked again, so that no movement is lost from both.

**Totals are checked by tik.** The assistant sends the totals a document states, each with its currency, from a fixed list: the total of each action, all money in, all money out other than the payout, the payout to the owner, and cash held at the start and at the end. tik compares each with the rows, and checks for each currency that cash at the start, plus money in, less money out, less the payout, gives cash at the end. A difference above one cent is shown with both figures, and saving then takes a confirmation of its own.

**The preview,** besides what every file shows: the source; each row with its `source_text` beside it; the unclear fields marked; "The assistant saw N rows and sent M" when they differ or for an image; duplicates; totals. A person can leave any row out. They can't edit one: they ask the assistant to send the batch again. Rows left out and answers are kept on the import. A manager who opens the batch on Data sees a preview made with their own rights, as an admin's can say more than the connector's. "Approve all" never includes a batch with an open question, an unclear row or a total that doesn't agree.

**A rebuild repeats what was decided.** It reads a saved batch again with its stored answers: the rows left out, the kind of each row and the confirmed totals. It asks nothing new. A duplicate or a difference that shows only now, as another file reads differently since, never stops it and drops no row, and batches that wait aren't compared.

**After saving,** a manager can remove a batch on Data ("Remove these rows", in the app only), as a single wrong row can't be replaced by importing a better file. It deletes that import's rows, after a backup like a commit, and a rebuild no longer reads it. What hung on them goes as when a commit removes a row: a confirmed pair's other side is free again and a derived arrival is removed. Proposals about them end. If the batch gave `covers` and other added rows need that period, the page names them and the period stays. If another batch left a row out as the same one, the page says so before removing and offers to add that row. The same batch may then be sent again.

**Waiting:** a batch is discarded after 30 days without an answer, not 7, since the person has no file to upload again. At most 20 wait per portfolio.

**A property's values and comparable sales** are staged in the same way and shown on Data with the same source, unclear marks and duplicates. Saving writes them through the functions behind the forms of #27 and #31, with those forms' checks; tik computes the estimate. A value of the same kind and day as a stored one is asked about and never overwrites it, and a second purchase is refused. Such a batch is an `imports` row too, with a parser version of its own. A rebuild leaves it out, waiting or saved, as it keeps values typed in the app; the saved values are changed or removed in the property's own form.

### Proposed answers

**What can be proposed:** what Data asks a manager, with the same answers: quiet periods, transfer pairs, arrivals, cash pairs and what happened to units, closed accounts, pension tracks, splits in old statements, whether two entries are one fund, what a security is, and an unknown action in a waiting file. And the portfolio's own tags. The questions are those the app asks a manager of this portfolio who isn't an admin, so one that went to an admin because others hold the security isn't among them, and nothing says why. If that happens while a proposal waits, the proposal ends like any whose question is gone.

**Storage:** `proposals`: portfolio, sender, connection, kind, the subject, the answer, a reason (up to 500 characters), a source (up to 300), status (waiting, approved, declined, ended), when, and who decided. The subject is named by what survives a rebuild (an account and a fingerprint, an account and a day), as a question's notification is. One proposal waits per question; a later one from the same person replaces it, and one from another person is refused while it waits. At most 50 wait per portfolio.

**On Data** the question's own card shows it: "Your assistant suggests: yes" (or whose it is), the reason, the source and what the answer does. A question with a proposal counts once. The card's buttons work as always, so a person can pick another answer. "Approve suggested answers" lists every one with a checkbox and applies those chosen.

**Approving** (`POST /proposals/approve`, a manager, with the app's session) sends each proposal with a token of what was shown. tik locks the portfolio and, for each, checks that the question is still open and reads the same, then records the answer through the function its own route uses, with the approver's rights. One that no longer fits is left unapplied and listed. "Change answer" undoes it as any other. A proposal ends when its question is answered or goes away, and after 30 days.

**Declining** one leaves the question open. The assistant sees that it was declined.

### Suggestions for shared security data

A security is shared by every portfolio, so only an admin changes it (old#150; docs/plan/13-storage-backup-and-hosting-readiness.md, "Isolation between users"). Through the connector, or with "Suggest a change" in the security's details, anyone who manages a portfolio may suggest a value for a security it holds. An admin's own suggestions go the same way. No number changes until one is accepted.

**Storage:** `security_suggestions` (security, field, value, the value stored when sent, status, when answered, what accepting replaced), unique per security, field and value; `security_suggestion_links` (suggestion, link, when first sent, whether it was there when a value was declined), which keeps every link; and `security_suggestion_senders` (suggestion, user, portfolio, link, reason, when). They are tables of their own beside `security_claims`: a claim is what a committed report says and is open while that import has rows, which a suggestion has none of. What fits is shared: the admin's card and its place in Questions for you, `AdminOnly` and `NotInDemo`, locking the security, refusing an answer to something that changed since it was shown (`question_changed`), and changing an answer back. A claim and a suggestion of the same value are one card, and answering it settles both.

**Fields:** ticker, currency, a price on a day, a split, a fund's fee, equity, currency and bond exposure, and each part of the classification. Each value is an amount, a date, a code or a choice from a list, checked as the admin's own form checks it. A currency that a report states can't be suggested away (`currency_known`), as it can't be picked by hand.

**What the admin sees:** the security, the field, the value now, the suggested value, each link not yet declined with its domain, and that it applies to every portfolio. Never who sent it, how many did, from which portfolio, or any amount of theirs. A test reads the route's whole answer for this. No free text from someone else reaches the admin: the reason is shown only to its sender. A link must be https with a public host name, without a user name or password in it, and up to 500 characters. tik never opens it; it opens in a new tab, without saying where from.

**Asked once:** the same suggestion from several people is one question. A declined value isn't asked again without a source link that wasn't there when it was declined. When the stored value changed meanwhile, the card shows the new one and the admin is asked again. A suggestion ends when the value is stored in another way, or none of its senders' portfolios holds the security any more. Each person may have 20 open.

**What the sender sees:** waiting, accepted or declined, for what they sent. **A decline shows at a random time between 24 and 48 hours after they sent it, or when the admin declines if that is later,** because an immediate one would tell them that somebody else holds the security and asked before. Until it shows, it counts among their 20 open ones. An accepted value is stored as a manual one. While it is the one stored, the security's details show its source: an admin sees every link, a sender their own, and anyone else that an administrator approved it.

### Settings changed directly

`update_account` changes an account's name or its expected report at once, for a manager. `connector_changes` keeps each change: the connection, the account, the field, the old and the new value, when, and whether it was undone. Settings lists them with "Undo", which is refused when the value has changed since.

### Sign-in and access

**OAuth only, with no API keys** (decided with the maintainer, 19/12/2026). The person adds `<TIK_PUBLIC_URL>/api/connector/mcp` to their assistant and is sent to tik. They sign in as usual if they aren't, and agree on a consent page. They never see or copy a token. The sign-in provider still says who they are; tik issues the connector's own tokens, which are never the app's session.

**The authorization address** (`GET /api/connector/authorize`) first asks for the app's sign-in, with itself as the page to come back to (`next`, up to 2,000 characters), and reads nothing a client sent until the person is signed in. Then it checks the request, keeps it for 10 minutes for that person only, to be answered once (20 wait at most, the oldest goes first), and opens the consent page. A request it must refuse goes back to the assistant with the error only when the person is already connected to it; for anyone else tik's own page says so, as otherwise a link to tik would lead wherever a stranger's document says. Anyone else who opens that page's address gets the answer of a missing request. Agreeing is a change made by the app's own page, with its session and cross-site check.

**The consent page** (a page of the app) names the assistant and, prominently, the host it will send the person back to, since a name can be anyone's. It asks which portfolio (one per connection, never the demo) and what the assistant may do, each a checkbox of its own: read what preparing data needs (always on), **read full details**, prepare, change harmless settings (the last two once there are tools for them). Full details is never ticked beforehand, whatever the client asked for, and its wording is below. A viewer can only allow the two kinds of reading. The page offers every permission the person's role has, also one the client didn't ask for, and the token's answer names those granted (RFC 6749, 3.3). Above the checkboxes it says once that whatever the assistant sees is sent to the company that runs it, and that nothing it prepares counts before it is approved in tik. An address on the person's own computer (`localhost`) gets a warning, as any program there can claim it.

**The wording says what is shared, never only the permission's name** ("full details" is this plan's term, not the page's). Each checkbox has a label and a line under it, in both languages, and Settings uses the same ones. For the two kinds of reading, in English:

- **See what it needs to prepare data** (always on). "Your accounts' names and institutions, property addresses, what's missing, and tik's open questions. These can name some of your investments and show the amounts, units and dates they ask about."
- **See this portfolio's balances, returns and transactions.** "Also its holdings, costs, allocation and full account numbers. Allow this to ask things like “How much did I earn this year?”. The assistant can look whenever you use it, including at data added later, until you turn this off in Settings." A manager also reads "Without it, the assistant can still prepare data for you." In a portfolio with other members everyone also reads "The portfolio's managers can see that you allowed this."

The PR that builds each of the other two, preparing and changing settings, words it in the same way.

**When the person agrees again,** full details still starts unticked, with a line beside it: "Allowed now. Tick to keep it." when the connection has it, or "The assistant asked for this." when the request names it. So it is neither lost nor allowed without noticing.

**The libraries:**

- **[Authlib](https://docs.authlib.org/)** for the authorization server: its framework-independent core checks the authorization request and redirect address, PKCE, the code exchange, refreshing and revoking, and adds the issuer to its answers (RFC 6749, 7636, 7009, 8414, 9207). It is released often, marked production-stable, supports Python 3.14 and is BSD-licensed. Security advisories for it do appear, so its updates are taken promptly (Dependabot). It has no adapter for Starlette, so tik writes a small one, and the storage. Three defaults are changed, each with a test: only the `S256` challenge, always required (its default also takes `plain`); a new refresh token at each use (its default keeps the old one); and a code or a refresh token is read again under a lock, in the transaction that uses it, so of two requests at once the second sees what the first did. The lock is on the person's row in `users`: whatever makes, renews, changes or ends a connection takes it first (exchanging, refreshing, revoking, turning a permission off, removing a member), so none of them can overtake another.
- **The official MCP Python SDK** (`mcp`) for the protocol and for checking the token on each request. It can also embed an authorization server, which isn't used: its own documentation advises new servers against that, and it doesn't support the way clients register below.
- Not chosen: FastMCP (it leaves codes, storage and consent to the app, and calls running a full OAuth server a pattern most should avoid); oauthlib (no Starlette support either, and fewer of the standards above); a hosted identity service (another company and account for each deployment, and the choice of a portfolio would still be tik's).

**How a client registers: by a Client ID Metadata Document only.** Its client id is an https address, where a small JSON document gives its name and redirect addresses. The MCP specification (2026-07-28) recommends this and deprecates dynamic registration, which would also let strangers write to tik's database. Both assistants checked below support it. A document may list other ways to sign in beside `none` (ChatGPT's does). Reading a document is the only request tik makes to an address a stranger chose, so: only for a signed-in person allowed to use tik; https on port 443; the host's addresses looked up once, all public, and the one checked is the one connected to; no redirects; 5 seconds and 10 KB; kept as its cache headers say, for at most a day. The document's own `client_id` must be exactly the address it was read from, so that no other JSON on that host can act as a client. The redirect address must be in the document exactly, and https, or http on `localhost`, where only the port may differ. Its host must be a plain host name, since the consent page shows it for the person to judge. Clients are public (`none` at the token endpoint), protected by PKCE.

**Tokens** are random and opaque, and only their SHA-256 is stored. An access token lasts an hour and works only at the connector's address: the `resource` a client names must be exactly that address (RFC 8707), at the authorization and at the token address, and a request without it is refused (`invalid_target`). A refresh token is replaced at each use, and a connection has one live successor at a time. The old one used again within 60 seconds, for an answer lost on the way, gets a new pair only if the first successor was never used, and that one stops working. In every other case, an old or replaced token of the current consent ends the connection, as someone else may have it. So a copied refresh token can't live beside the real one. An access token of a pair that was replaced in the ordinary way works until its own hour ends, as a call may be on its way while the assistant refreshes; one of a pair that was given up (the first successor above) ends the connection too. A code lasts 60 seconds and works once; used twice, it ends the connection it made. A connection ends after 90 days without use, and a year after the person agreed. `offline_access` is announced in the authorization server's document only, since assistants ask for it there to get a refresh token; every connection gets one, and it is no permission, so the consent page doesn't show it.

**Each request is checked again,** as for the app (`identify`, `role_in`): the connection is open, the person may still sign in and is still a member, the connection has the permission the tool needs, and their role now allows it. **What is allowed is read from the connection, never from the token:** a refresh never adds to it, and its answer names what is left. So removing someone from a portfolio or from People ends their access at the next call. Both delete the connection, so it doesn't come back if the person does. "Sign out on all devices" and `tik members unlink` end their connections too. A missing permission answers 403 `insufficient_scope`, with which is needed. Where the person's role could never allow it (a viewer's assistant calling `stage_rows`), the tool answers an ordinary error instead, as the consent page would have nothing to offer.

**Settings lists the person's connections:** the assistant, its host, the portfolio, what it may do, when it was allowed and last used, with "Disconnect", which takes effect at the next request. Full details, preparing and changing settings can each be turned off there, also from the next request, and a code that waits for the same connection ends with it; turning one on goes through the consent page again. What an assistant has already read stays with its provider, and the page says so. At most 10 per person. **Agreeing again** for the same assistant and portfolio, as when it signs in anew or asks for more, keeps the connection and replaces its tokens and permissions, so the list doesn't fill up and batches still belong to it. The old tokens stop working when the new code is exchanged, not before, and are then only refused. The consent page offers to add a second connection instead, for the same assistant on another computer.

**A token opens nothing else.** Only the connector's endpoint reads it; every other route goes by the session cookie, and the connector never reads that cookie. So approving, declining and undoing can't be reached with one. Known limit: tik can't tell a person from an assistant that drives the person's own signed-in browser.

**Tables:** `connector_clients` (the documents read; only a signed-in person's request adds one, and one that nothing refers to is deleted), `connector_requests` (a consent being asked, 10 minutes), `connector_codes`, `connections` (user, portfolio, client, what is allowed, session version, when) and `connector_tokens`. With the tools that prepare data, `imports` gets a nullable `connection_id`. `tik copy-db` leaves them all out, since a connection belongs to one address. Deleting a portfolio deletes its connections, proposals and changes.

### Where it runs

- **In the API's own process,** as routes under `/api/connector/`, on a server only and only when `TIK_CONNECTOR=1`. Without it every one of its addresses answers 404. A local tik has no sign-in and no address an assistant's service could reach.
- **Stateless:** each request stands alone and gets one JSON answer, with no sessions or streams, so any instance or worker can serve it. The SDK also serves clients of the specification before (2025-11-25), which assistants still use. Tools run in a thread, as the database code is synchronous.
- **Addresses outside `/api`:** clients look for `/.well-known/oauth-authorization-server` and `/.well-known/oauth-protected-resource/api/connector/mcp`. The app serves them, and a deployment with a CDN in front sends them to the app (`firebase.json` gets both rewrites). Nothing of the connector may be cached on the way. That the `Authorization` header arrives through the CDN is the first thing to check on a deployment.
- **The app's cross-site check** goes by a header that assistants don't send, so exactly three addresses are left out of it: the MCP endpoint, the token endpoint and revocation. None reads a cookie. The MCP endpoint refuses a foreign `Origin`, and no cross-origin headers are sent.
- **Limits:** 1 MB per request, 60 calls a minute per connection. Writes are refused during a rebuild, like the app's.
- **Logs** have the tool's name, the connection's id and the result code: never a token, an argument or an answer. An unexpected error goes to the error log, masked as any other.
- **Releases** (AGENTS.md, "Migrations"): reading the new file format and values ships a release before anything writes them, so that going back one release can still rebuild.

### Tests that bind it

- **Isolation:** every tool, called with a token of one portfolio and the ids of another (accounts, questions, batches), answers as for ids that don't exist. Every tool that takes no id answers only about the token's portfolio, for a person with connections to two and for an admin, with a security that only another portfolio holds.
- **Full details only when allowed:** every tool is run with a token without `details`, on a portfolio whose balances, returns and account numbers are known, with open questions of every kind, a duplicate, refused input and a report whose file name holds the number. None of them is in an answer, nor an account number's last four characters (beyond the amounts an open question or a duplicate shows); the `details` tools answer 403. With it, each figure, its notes and its view equal the page's route. Turning it off in Settings works at the next call, with the same token and with one refreshed later. The members list shows a manager who allowed it, and shows a viewer nothing of it. The consent page never has it ticked beforehand.
- **Nothing is saved by itself:** every tool is run with valid input and only the tables listed as prepared data change (and, for `update_account`, its two fields). Transactions, prices, securities, answers and tags stay as they were.
- **No token approves:** every route of the app but those open to signed-out callers (the list `tests/api/test_auth.py` already keeps), called with a connector token, no cookie and the cross-site header, answers 401, an admin's token included. Without that header a change would answer 403 and prove nothing. A new route is covered without being named.
- **Adding never removes:** random sequences of batches, history files and corrections, with a rebuild, leave every added row in place unless an official report or a person removed it. A saved batch whose row comes to look like another, or whose totals stop agreeing, doesn't stop a rebuild. Of a movement sent in two batches, whatever the order of answers, saving and discarding, one is saved.
- **An admin's view** of a suggestion holds no person, portfolio, amount of theirs or reason.
- **OAuth:** a used or expired code, a wrong verifier, `plain` or no challenge, a redirect address not in the document, another `resource`, a missing one, a request of another person, a document that names another `client_id`, an old refresh token within and after the 60 seconds, two refreshes with one token at once (on Postgres: one live pair is left, and using the replaced one ends the connection), a removed member, and a document address that leads to a private network (`tests/api/test_connector.py`, `tests/test_connector_clients.py`).
- **Coverage stays complete:** a test lists every route that changes something and every question Data asks. Each has a connector tool or an exemption that says why, and an entry that is no longer true fails too, as with the demo's (docs/plan/20-demo-portfolio.md).
- **Two assistants:** before a release that changes sign-in or tools, adding the connector and staging a batch is tried in at least two. Claude Code can be tried against a tik on one's own computer (`claude mcp add --transport http`, then `claude mcp login`), over https with a certificate it is told to trust; the assistants on the web need a deployed one.

### What assistants require

Checked on 20/12/2026 in their own documentation; it changes, so look again before changing sign-in or tools.

| | Claude | ChatGPT |
| --- | --- | --- |
| Who can add a custom connector | Every plan (one on Free); on Team an owner adds it, on Enterprise an owner or a role allowed to | Business, Enterprise and Edu; the pages name no other plan |
| On a phone | Yes | No, web only |
| A developer setting for tools that write | None mentioned | Not needed |
| Registration | Metadata document (only when the server announces it and `none`), dynamic, or one's own client | Metadata document preferred, dynamic, or one's own client |
| What the server's documents must say | `resource` equal to the address the person typed; a 401 that names the document | `S256`; the issuer in answers (RFC 9207) |
| Refresh tokens | Asks for `offline_access` when it is announced; needs `invalid_grant` for a refused one | Advises announcing `offline_access` |
| Where it sends the person back | claude.ai; Claude Code to `localhost`, any port | chatgpt.com |
| Confirming a write | Asks, with "always allow" | Asks by default; a tool without `readOnlyHint` counts as writing |
| Limits | 10 seconds for signing in, 30 for a refresh; 240 seconds and about 150,000 characters per call; https on port 443 | None found |

Sources: [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization), [Claude: custom connectors](https://support.claude.com/en/articles/11175166), [Claude: authentication](https://claude.com/docs/connectors/building/authentication), [ChatGPT: custom MCP servers](https://help.openai.com/en/articles/12584461), [ChatGPT: authentication](https://developers.openai.com/apps-sdk/build/auth), [MCP Python SDK: authorization](https://py.sdk.modelcontextprotocol.io/run/authorization/).
