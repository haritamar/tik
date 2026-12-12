# Third-party material

tik's own code is under the [Apache License 2.0](LICENSE). The repository itself contains no
third-party fonts or icons (the logo and app icons in `frontend/public/` are the project's own).
The built web interface bundles the following, installed from npm at build time:

- **Rubik** (the typeface), through the `@fontsource/rubik` package. Copyright 2015 The Rubik
  Project Authors (https://github.com/googlefonts/rubik). Licensed under the SIL Open Font
  License, Version 1.1 (https://openfontlicense.org). Its licence text is in
  [`frontend/public/rubik-LICENSE.txt`](frontend/public/rubik-LICENSE.txt), so every built copy of
  the page carries it.

Libraries (Python and JavaScript) keep their own licences, which their packages carry. Among
them, `psycopg` is LGPL-3.0, and `certifi` and some frontend packages are MPL-2.0; they are
installed as separate packages and not modified.

The lists of Israeli securities and funds in `backend/src/tik/marketdata/` are compiled from public
listings of the Tel Aviv Stock Exchange and Maya; their own terms apply to that data.
