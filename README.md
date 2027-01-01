<div align="center">
  <img src="./assets/logo.png" alt="telegram-ai-media-bot logo" width="120" />
  <h1>telegram-ai-media-bot</h1>
  <p><strong>Production-grade open-source Telegram bot for AI Video &amp; Image generation</strong></p>
  <p>
    <code>Kling 4.0</code> · <code>Seedance 2.6 Flash</code> · <code>GPT Image 2.6</code> · <code>Nano Banana 3</code> · <code>Telegram Stars (XTR)</code>
  </p>

  <p>
    <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/aiogram-3.x-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="aiogram 3" />
    <img src="https://img.shields.io/badge/SQLite-WAL%20%2B%20BEGIN%20IMMEDIATE-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL" />
    <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
  </p>

  <p>
    <a href="https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot">
      <img src="./assets/btn-get-key.svg" alt="Get Orvado API Key" height="40" />
    </a>
    <a href="#quickstart-3-commands">
      <img src="./assets/btn-quickstart.svg" alt="Quickstart" height="40" />
    </a>
    <a href="https://orvado.dev/v1/pricing">
      <img src="./assets/btn-pricing.svg" alt="Live Pricing" height="40" />
    </a>
  </p>

  <img src="./assets/hero-banner.png" alt="telegram-ai-media-bot hero banner" width="100%" />
</div>

---

## Live Demo

<div align="center">
  <img src="./assets/demo.gif" alt="Photo to Kling 4.0 video + Telegram Stars demo" width="760" />
</div>

Send a text prompt for Text-to-Video or Text-to-Image, or drop any photo to **animate it (Image-to-Video)** or **edit it** — with live price preview before every generation.

---

## Why This Template Exists

Most open-source Telegram AI bot scripts break the moment real users tap buttons twice, upload a 15 MB photo, trigger a Telegram `429 RetryAfter`, or restart mid-render. **`telegram-ai-media-bot` v1.0** is engineered to run safely in production from day one in a **single Docker container** with **one API key**:

- **Zero-config Personal Mode (`BOT_MODE=personal`):** Whitelist your Telegram IDs (`ALLOWED_USER_IDS`) and run in 2 minutes with no payment setup.
- **Turnkey Commercial Mode (`BOT_MODE=commercial`):** Native **Telegram Stars (`XTR`)** billing priced at Telegram's **$0.013 payout rate** (rounding Stars up, startup margin guard if `<10%`), atomic micro-USD double-delta ledger, and `/admin` margin & refund controls.
- **Zero `BOT_TOKEN` Leaks:** Reference photos for Image-to-Video have EXIF stripped and are uploaded via Orvado's `POST /v1/uploads` (24h signed URL). Telegram's `api.telegram.org/file/bot<TOKEN>` URL is **never** forwarded to external APIs and is actively blocked at the client layer and scrubbed from all logs.
- **Crash-Safe Billing & Delivery:** Immutable `request_json` is persisted before submission so video retries send byte-identical bodies with the same `Idempotency-Key`. Delivery state (`delivery_status` + `telegram_file_id`) is separated from billing settlement so restarts never lose or double-send finished media.
- **Bilingual EN / RU:** Auto-detected from Telegram `language_code` with a 1-tap toggle in `/settings`.

---

## Flagship v1.0 Models & Live Pricing

Prices are fetched dynamically from [`GET https://orvado.dev/v1/pricing`](https://orvado.dev/v1/pricing) and multiplied by `MARKUP_BPS` (default `15000` = `1.5x`). Commercial launches automatically pause with an admin alert if cached pricing becomes older than `PRICING_MAX_AGE_SECONDS` (default 6 hours).

| Model (`Orvado ID`) | Modality | Capabilities (v1.0) | Orvado Base Price | Example 1.5x Client Price |
|---|---|---|---:|---:|
| **`kling-4.0`** | Video | T2V + I2V · `5s` / `10s` · `720p` / `1080p` | `$0.107/s` (720p) · `$0.150/s` (1080p) | 5s 720p: `$0.803` (`62 ⭐`) |
| **`seedance-2.6-flash`** | Video | T2V + I2V · `5s` / `10s` · `720p` / `1080p` | `$0.079/s` (720p) · `$0.157/s` (1080p) | 5s 720p: `$0.593` (`46 ⭐`) |
| **`gpt-image-2.6-sunburst`** | Image | T2I + Edit · 1K (`1024x1024`, `1024x1536`, `1536x1024`) | `$0.020 / image` | `$0.030` (`3 ⭐`) |
| **`nano-banana-3`** | Image | T2I + Edit · 1K (`1024x1024`), 2K (`1536x1536`) | `$0.025` (1K) · `$0.030` (2K) | 1K: `$0.038` (`3 ⭐`) |

> **v1.0 Safety & Telegram Limit Guardrails:** Video duration is capped at `10s` to stay within Telegram's 50 MB upload limit. Files `>50 MB` (or HTTP 413) automatically deliver a download button with a **24-hour link expiry warning**. Images are always requested with `n=1` and a 600s background worker timeout without unsafe auto-retries.

---

## Two Modes Out of the Box

| Feature | `BOT_MODE=personal` (default) | `BOT_MODE=commercial` |
|---|---|---|
| Access | Whitelist via `ALLOWED_USER_IDS` | Open registration + `/terms`, `/privacy`, `/report` |
| Billing | Disabled (direct Orvado key usage) | Native **Telegram Stars (`XTR`)** via `/balance` |
| Pricing Guard | Live `/v1/pricing` with offline fallback | Live `/v1/pricing` required (pauses if stale >6h) |
| Spend Protection | Concurrency cap + rate limit | Atomic reserve, new-user daily cap (`$5/day`), moderation auto-pause |
| Admin Ops | `/admin` stats, ban/unban | Revenue, Orvado cost, gross margin, manual adjust, 2-phase Stars refund |

> **Note on Telegram Stars Economics:** Telegram pays out **$0.013 per Star** after a settlement delay of up to **21 days**, while upstream AI API costs are billed immediately. Keep `STARS_USD_RATE=0.013` (do not set `$0.020` or you will sell at a loss), keep working capital on your Orvado account, and do **not** enable Topics in private bot chats (Telegram takes an extra 15% fee on Stars purchases in threaded private chats). Always use a dedicated Orvado API key with a spend cap.

---

## Quickstart (3 Commands)

### Option A: Docker Compose (Recommended)

```bash
git clone https://github.com/orvado-ai/telegram-ai-media-bot.git
cd telegram-ai-media-bot
cp .env.example .env
# Edit .env: set BOT_TOKEN, ORVADO_API_KEY, and ALLOWED_USER_IDS / ADMIN_USER_IDS
docker compose up -d --build
```

Get your Orvado API key at **[orvado.dev/dashboard](https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot)**.

### Option B: Local Python 3.12+ with `uv`

```bash
uv sync --extra dev
cp .env.example .env
uv run alembic upgrade head
uv run media-bot
```

---

## Architecture

```mermaid
flowchart TB
  TG["Telegram Users"] -->|Long Polling| BOT["aiogram 3 Bot (Python 3.12+)"]
  BOT --> MW["Middleware: Whitelist / Ban / RateLimit / i18n"]
  MW --> H["Handlers: Common, Media Quotes, Stars Billing, Admin"]

  H --> PR["PricingService<br/>(cached /v1/pricing + staleness guard)"]
  H --> LED["LedgerService<br/>(BEGIN IMMEDIATE, double-delta micro-USD)"]
  H --> PAY["PaymentProvider Protocol<br/>(StarsPaymentProvider in v1.0)"]

  LED --> DB[("SQLite WAL<br/>busy_timeout=5000 · FK=ON")]
  PAY --> DB

  WK["Background JobWorker<br/>(Video Submit/Poll + 600s Image Worker)"] --> DB
  WK --> ORV["MediaProvider Protocol<br/>(OrvadoProvider default)"]
  WK --> RELAY["MediaRelay<br/>(EXIF strip, /v1/uploads, 50MB streaming)"]
  RELAY --> Q["TelegramSendQueue<br/>(1 msg/s/chat + 429 RetryAfter)"]
  Q --> TG
  ORV --> API["Orvado Gateway<br/>https://orvado.dev/v1"]
```

### Engineering Guarantees Verified by Automated Tests

1. **Double-click & race immunity:** Every confirm button embeds a `quote_id` backed by `UNIQUE(quote_id)` and an atomic `UPDATE users SET reserved_micro_usd = reserved_micro_usd + :price WHERE (balance_micro_usd - reserved_micro_usd) >= :price` inside `BEGIN IMMEDIATE`.
2. **Double-delta ledger invariant:** Every balance mutation writes both `balance_delta` and `reserved_delta` to `ledger_entries` so `SUM(balance_delta) == users.balance_micro_usd` and `SUM(reserved_delta) == users.reserved_micro_usd` at all times.
3. **Strict Orvado status & refund semantics:** Maps `queued`, `running`, `completed`, `failed`, `cancelled`, `submission_unknown`, and `reconciliation_required`. HTTP `5xx`, timeouts, and unknown statuses **never** prematurely release a user's reserve; reserves release only on pre-submission 4xx validation rejection or confirmed `billing_status == "refunded"`.
4. **2-phase Stars refunds:** `/admin refund <charge_id>` locks the user's balance *before* calling `refundStarPayment`, obeys `REFUND_SPENT_POLICY` (`reject` by default, `allow_negative` when explicitly overridden), and rolls back the hold if Telegram returns an error.
5. **Pluggable interfaces:** Clean `MediaProvider` and `PaymentProvider` Python Protocols let you add alternative model providers or external v1.1 payment adapters without touching the core ledger or worker.

---

## Commands

| Command | Description |
|---|---|
| `/start` | Welcome screen & 1-tap mode menu |
| `/help` | Quick usage guide & supported models |
| `/balance` | Balance, reserved funds & Telegram Stars packs |
| `/settings` | Language (`EN`/`RU`) & default video/image models |
| `/paysupport` | Telegram Stars support & refund instructions |
| `/terms` | Terms of Use & prohibited content policy |
| `/privacy` | Privacy, EXIF stripping & retention policy |
| `/report <details>` | Log an abuse or bad-output report for admins |
| `/admin` | Operator dashboard (`ban`, `unban`, `adjust`, `refund`, `reconcile_stars`, `ledger_check`) |

---

## Running Tests

```bash
uv sync --extra dev
uv run pytest -v
```

---

## Maintainer & Attribution

<p>
  <img src="./assets/orvado-logo.svg" alt="Orvado" height="22" />
</p>

Maintained by the **[Orvado](https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot)** team. Orvado is the default zero-config provider via `OrvadoProvider`, while other providers can be plugged in through the `MediaProvider` Protocol (community PRs welcome). Outgoing HTTP requests send an honest `User-Agent: telegram-ai-media-bot/1.0.0` header with zero hidden telemetry.

## License

MIT — see [LICENSE](LICENSE).
