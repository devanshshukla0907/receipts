# Receipts web app: UI design

Run: `receipts serve` → http://127.0.0.1:8000 (API docs at `/docs`).

Code: `irtg/web/` — `app.py` (routes + security), `jobs.py` (queue + pipeline),
`github.py` (REST + clone), `envs.py` (per-repo test envs), `ai.py` (provider chain),
`db.py` (SQLite), `secrets.py` (Fernet), `templates/`, `static/`. Tests: `tests/web/`.

Optional environment variables: `IRTG_GITHUB_TOKEN`, `IRTG_GEMINI_API_KEY`,
`IRTG_BEDROCK_API_KEY`, `IRTG_GROQ_API_KEY`, `IRTG_OPENAI_API_KEY`,
`IRTG_GITHUB_OAUTH_CLIENT_ID` (enables "Sign in with GitHub"), `IRTG_WEB_TOKEN`
(required to bind beyond localhost), `IRTG_WEB_SECRET_KEY` (Fernet key instead of the key file).

Stack: **FastAPI** (REST API + pages) · **Jinja2** (server-rendered shell) · vanilla JS
(no CDN, works offline) · **SQLite** (analyses, settings) · **cryptography/Fernet**
(secrets encrypted at rest) · **httpx** (GitHub + AI providers) · **markdown-it-py**
(safe rendering of AI text, raw HTML disabled) · **uv** or venv+pip (per-repo test envs).

## Layout

Left sidebar: **Analyze** · **My repos** · **History** · **Rules** · **Research** · **Settings**.
Top bar status chips: `GitHub: @user` / `GitHub: not connected`, `AI: Ollama qwen2.5:7b`
(or the first working provider), `Run: local | docker | static`.
Toasts (bottom right) for every action: success (green), warning (amber), error (red).

## Pages

| Page | Shows | Buttons / actions | Messages |
|---|---|---|---|
| **Analyze** `/` | Big input "Paste a GitHub PR or repo URL" (accepts `owner/repo`, `owner/repo#12`, full URLs). Tabs: *GitHub* / *Local repository* (path + base + head, for offline demos). Example chips. Stat cards: total, Verified, Unproven, Contradicted, Inconclusive. Recent analyses. | **Analyze**, **Browse PRs**, example chips | "That's a repo, pick a PR below", "Not found: private? Connect GitHub", rate-limit notice |
| **Repo** `/r/{owner}/{repo}` | Repo header (private badge, language, stars). Warning if not Python. PR list with state filter (open/closed/all), author, branch, updated, previous verdict badge. Pagination. | **Analyze** per PR, **Re-analyze**, **View report**, Open on GitHub | "No open PRs", "Receipts MVP checks Python projects" |
| **My repos** `/repos` | Repos of the connected account incl. private, search box. | **Open** | Empty state with **Connect GitHub** |
| **Analysis** `/a/{id}` | PR title, author, `base → head`. **Live stepper**: Fetch PR → Clone → Diff → Static checks → Environment → C1 Gate → C2 Regression → Verdict → AI explanation. Live log (SSE). Verdict card (colour, Why, What next). Check cards (C1–C4) with findings and per-test tables (head vs reverted). Files changed. **AI explanation** panel labelled "AI-written, does not change the verdict" with the provider chain used (e.g. `bedrock key#1: 429 → ollama: ok 3.1s`). | **Cancel**, **Re-run**, **Re-explain with AI**, **Copy markdown**, **Download JSON**, **Post comment to PR** (confirm dialog), **Delete** | Step errors inline; Inconclusive explained as "says nothing about the PR" |
| **History** `/history` | All analyses, filter by verdict, search. | **Open**, **Delete** | Empty state |
| **Rules** `/rules` | The 7 verdict rules, checks C1–C4 in plain words. | none | none |
| **Research** `/research` | IRTG benchmark runs and per-condition fault-revealing rate. | none | Empty state |
| **Settings** `/settings` | **GitHub**: status, token form, *Use my GitHub CLI login*, *Sign in with GitHub* (device flow, when `IRTG_GITHUB_OAUTH_CLIENT_ID` is set), Disconnect. **AI providers** (ordered fallback chain): Ollama (URL, model picker from local models), Gemini, Bedrock, Groq, OpenAI-compatible; each: enable, model, keys (masked, add/remove, several per provider), **Test**, ↑/↓ order. **Execution**: mode (local / docker / static only), install dependencies (from base = safer / from head), per-run timeout, C2 budget, parallel jobs. **Danger zone**: clear history. | as listed | "Key saved (••••a1b2)", "Bedrock: 429 daily quota, will fall back", "Docker daemon not running" |

## Fallback policy (AI)

Providers are tried in the configured order; inside a provider, each key in turn.
`429`/`5xx`/timeouts put that key on cooldown (1 min, or 1 h for daily-quota
messages) and move on. `401/403` disables the key until it is replaced. Every attempt
is recorded and shown. If nothing works, the analysis still completes: **the verdict
never depends on AI**.

## Safety

* Binds to `127.0.0.1` by default. No login: it is a local single-user tool. If you
  bind to another interface, set `IRTG_WEB_TOKEN`.
* Every state-changing API call needs the `X-Receipts` header (blocks CSRF from
  other websites) and the `Host` must be allowed (blocks DNS rebinding).
* **Analysing a PR in local mode runs that PR's code on this machine.** The Analyze
  page says so. Use docker mode or *static only* for PRs you do not trust.
* Tokens and API keys are encrypted at rest and never sent back to the browser
  (only the last 4 characters).
