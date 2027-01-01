<div align="center">
  <img src="./assets/logo.png" alt="telegram-ai-media-bot logo" width="112" />
  <h1>telegram-ai-media-bot</h1>
  <p><strong>Self-hosted Telegram bot for AI Video &amp; Image generation — ready for personal use or Telegram Stars monetization.</strong></p>
  <p>
    <code>Kling 4.0</code> · <code>Seedance 2.6 Flash</code> · <code>GPT Image 2.6</code> · <code>Nano Banana 3</code> · <code>Telegram Stars</code>
  </p>

  <p>
    <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/aiogram-3.x-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="aiogram 3" />
    <img src="https://img.shields.io/badge/docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker Ready" />
    <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
  </p>

  <p>
    <a href="https://orvado.dev/go/tg-media-bot">
      <img src="./assets/btn-get-key.svg" alt="Get Orvado API Key" height="40" />
    </a>
    <a href="#quickstart-2-minutes">
      <img src="./assets/btn-quickstart.svg" alt="Quickstart" height="40" />
    </a>
    <a href="https://orvado.dev/go/tg-media-bot-pricing">
      <img src="./assets/btn-pricing.svg" alt="Live Pricing" height="40" />
    </a>
  </p>

  <img src="./assets/hero-banner.png" alt="telegram-ai-media-bot hero banner" width="100%" />
</div>

---

## Live Demo

<div align="center">
  <img src="./assets/demo.gif" alt="Photo to Kling 4.0 video + Telegram Stars demo" width="760" />
  <p><em>Send a prompt or drop any photo to animate or edit it — with live price preview before every generation.</em></p>
</div>

---

## Highlights

<table>
  <tr>
    <td width="50%">
      <strong>One Container, One Key</strong><br/>
      Run AI video and image models in a single Docker container powered by one <a href="https://orvado.dev/go/tg-media-bot">Orvado API key</a> — no Redis, no external DB, no webhook setup.
    </td>
    <td width="50%">
      <strong>Personal or Monetized Out of the Box</strong><br/>
      Start private with an allowlist in 2 minutes, or switch to commercial mode with native <strong>Telegram Stars</strong> billing, custom markup, and an <code>/admin</code> dashboard.
    </td>
  </tr>
  <tr>
    <td width="50%">
      <strong>Built for Real Traffic</strong><br/>
      Double-click safe billing, crash-proof video polling, automatic Telegram rate-limit handling, and large-file delivery links — no lost renders or double charges.
    </td>
    <td width="50%">
      <strong>Private &amp; Bilingual</strong><br/>
      Strips photo EXIF metadata and never leaks your Telegram bot token to external APIs. Auto-detects English &amp; Russian with a 1-tap language toggle.
    </td>
  </tr>
</table>

---

## Supported Models

Pricing is fetched automatically from Orvado at runtime and multiplied by your configured markup — never hardcoded, never stale.

| Model | Type | Modes | Best For |
|---|---|---|---|
| **`kling-4.0`** | Video | Text-to-Video · Image-to-Video (`720p` / `1080p`) | Cinematic motion, product ads, photo animation |
| **`seedance-2.6-flash`** | Video | Text-to-Video · Image-to-Video (`720p` / `1080p`) | Fast iterations, social clips, high-volume video |
| **`gpt-image-2.6-sunburst`** | Image | Generate · Photo Edit | High-detail visuals, typography, creative edits |
| **`nano-banana-3`** | Image | Generate · Photo Edit (`1K` / `2K`) | Photorealistic scenes, rapid edits, multi-style art |

See current live rates on **[orvado.dev/pricing](https://orvado.dev/go/tg-media-bot-pricing)**.

---

## Quickstart (2 Minutes)

```bash
git clone https://github.com/orvado-ai/telegram-ai-media-bot.git
cd telegram-ai-media-bot
cp .env.example .env
# Set BOT_TOKEN, ORVADO_API_KEY, and ALLOWED_USER_IDS in .env
docker compose up -d --build
```

Need an API key? Create one at **[orvado.dev/go/tg-media-bot](https://orvado.dev/go/tg-media-bot)**.

<details>
<summary>Run locally without Docker (Python 3.12+ &amp; <code>uv</code>)</summary>

```bash
uv sync --extra dev
cp .env.example .env
uv run alembic upgrade head
uv run media-bot
```

</details>

---

## Personal vs. Commercial Mode

| | Personal (`BOT_MODE=personal`) | Commercial (`BOT_MODE=commercial`) |
|---|---|---|
| **Who can use it** | Whitelisted Telegram IDs | Anyone (includes `/terms`, `/privacy`, `/report`) |
| **Payments** | Off (uses your Orvado balance directly) | Native **Telegram Stars** top-ups via `/balance` |
| **Pricing & Margin** | Live Orvado catalog | Live catalog + your `MARKUP_BPS` (pauses automatically if stale) |
| **Admin Tools** | Usage stats, ban / unban | Revenue, cost, margin, balance adjustments, Stars refunds |

---

## Under the Hood

<details>
<summary><strong>Architecture, Reliability &amp; Stars Economics</strong> (click to expand)</summary>

```mermaid
flowchart LR
  TG["Telegram"] <--> BOT["aiogram 3 Bot (i18n, RateLimit, Stars)"]
  BOT <--> CORE["SQLite WAL + Ledger (JobWorker)"]
  CORE <--> ORV["Orvado Gateway (/v1/uploads, /v1/async/videos, /v1/images)"]
```

- **Double-click & race immunity:** Every confirm button carries a unique `quote_id` backed by `UNIQUE(quote_id)` and an atomic balance reserve inside SQLite `BEGIN IMMEDIATE` (WAL mode, `busy_timeout=5000`, `foreign_keys=ON`).
- **Double-delta audit ledger:** Every balance change writes both `balance_delta` and `reserved_delta` to `ledger_entries` so `SUM(balance_delta) == users.balance_micro_usd` at all times.
- **Crash-safe retries & delivery:** Immutable `request_json` + `Idempotency-Key` prevents duplicate paid jobs on restarts. Delivery state (`delivery_status` + `telegram_file_id`) is tracked separately from billing, handles `429 RetryAfter`, and falls back to a 24h download button for files `>50 MB`.
- **Zero `BOT_TOKEN` leaks:** Reference images for Image-to-Video have EXIF stripped and upload through Orvado `POST /v1/uploads` (24h signed URL). `api.telegram.org/file/bot<TOKEN>` URLs are blocked pre-network and scrubbed from logs.
- **Telegram Stars economics:** Telegram pays out **$0.013 per Star** with up to a **21-day settlement hold**, while API costs bill immediately. Keep `STARS_USD_RATE=0.013`, set a spend cap on your Orvado API key, and do **not** enable Topics in private bot chats (Telegram charges an extra 15% fee on Stars in threaded private chats).
- **Pluggable interfaces:** Clean `MediaProvider` and `PaymentProvider` Python Protocols let you add other model providers or payment adapters without touching the ledger or worker.

</details>

<details>
<summary><strong>Bot Commands &amp; Tests</strong> (click to expand)</summary>

| Command | Description |
|---|---|
| `/start` | Welcome screen &amp; 1-tap mode menu |
| `/help` | Quick usage guide &amp; supported models |
| `/balance` | Balance, reserved funds &amp; Telegram Stars packs |
| `/settings` | Language (`EN` / `RU`) &amp; default video/image models |
| `/paysupport` | Telegram Stars support &amp; refund instructions |
| `/terms` · `/privacy` | Terms of Use, EXIF stripping &amp; retention policy |
| `/report <details>` | Send an abuse or bad-output report to admins |
| `/admin` | Operator dashboard (`ban`, `unban`, `adjust`, `refund`, `reconcile_stars`, `ledger_check`) |

```bash
uv sync --extra dev
uv run pytest -v
```

</details>

---

## Maintainer &amp; License

<p>
  <a href="https://orvado.dev/go/tg-media-bot">
    <img src="./assets/orvado-logo.svg" alt="Orvado" height="22" />
  </a>
</p>

Maintained by the **[Orvado](https://orvado.dev/go/tg-media-bot)** team. Orvado is the default zero-config provider, and community PRs for additional `MediaProvider` adapters are welcome. Licensed under **MIT** ([LICENSE](LICENSE)).
