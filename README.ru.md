<div align="center">
  <img src="./assets/logo.png" alt="telegram-ai-media-bot logo" width="120" />
  <h1>telegram-ai-media-bot</h1>
  <p><strong>Production-ready open-source Telegram-бот для генерации AI-видео и изображений</strong></p>
  <p>
    <code>Kling 4.0</code> · <code>Seedance 2.6 Flash</code> · <code>GPT Image 2.6</code> · <code>Nano Banana 3</code> · <code>Telegram Stars (XTR)</code>
  </p>

  <p>
    <a href="README.md">English</a> · <a href="README.ru.md"><strong>Русский</strong></a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/aiogram-3.x-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="aiogram 3" />
    <img src="https://img.shields.io/badge/SQLite-WAL%20%2B%20BEGIN%20IMMEDIATE-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL" />
    <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
  </p>

  <p>
    <a href="https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot">
      <img src="./assets/btn-get-key.svg" alt="Получить API-ключ Orvado" height="40" />
    </a>
    <a href="#быстрый-старт-за-3-команды">
      <img src="./assets/btn-quickstart.svg" alt="Быстрый старт" height="40" />
    </a>
    <a href="https://orvado.dev/v1/pricing">
      <img src="./assets/btn-pricing.svg" alt="Актуальный прайс" height="40" />
    </a>
  </p>

  <img src="./assets/hero-banner.png" alt="telegram-ai-media-bot hero banner" width="100%" />
</div>

---

## Демо в работе

<div align="center">
  <img src="./assets/demo.gif" alt="Оживление фото через Kling 4.0 и оплата Telegram Stars" width="760" />
</div>

Отправьте текстовый промпт для генерации видео или фото, либо пришлите фотографию, чтобы **оживить её (Image-to-Video)** или **отредактировать** — с точным отображением цены до списания.

---

## Зачем этот шаблон

Большинство любительских Telegram-ботов ломаются на реальном трафике: двойные клики создают дубли задач и списывают деньги дважды, референс-ссылки Telegram утекают `BOT_TOKEN` во внешние API, а `429 RetryAfter` или рестарт контейнера теряют готовое видео.

**`telegram-ai-media-bot` v1.0** спроектирован для реальной эксплуатации в **одном Docker-контейнере** на **одном API-ключе**:

- **Личный режим (`BOT_MODE=personal`, по умолчанию):** доступ по списку `ALLOWED_USER_IDS`, запуск за 2 минуты без настройки платёжек.
- **Коммерческий режим (`BOT_MODE=commercial`):** нативная оплата **Telegram Stars (`XTR`)** по реальной ставке выплаты **$0.013 за Star** (округление вверх + предупреждение на старте при марже `<10%`), атомарный микро-USD журнал проводок и панель `/admin` с выручкой, себестоимостью, маржой и возвратами.
- **Ноль утечек `BOT_TOKEN`:** фото для Image-to-Video очищаются от EXIF и загружаются через `POST /v1/uploads` Orvado (подписанная ссылка на 24 часа). Ссылки `api.telegram.org/file/bot<TOKEN>` **никогда** не отправляются наружу, блокируются в клиенте и вырезаются из всех логов.
- **Надёжность при сбоях и рестартах:** неизменяемый `request_json` сохраняется в БД до отправки в Orvado — повторы уходят с тем же `Idempotency-Key` и побайтово идентичным телом. Доставка медиа (`delivery_status` + `telegram_file_id`) отделена от списания баланса.
- **Два языка (RU / EN):** автоопределение по `language_code` Telegram + переключение в `/settings`.

---

## 4 флагманские модели v1.0 и живой прайс

Цены автоматически загружаются из [`GET https://orvado.dev/v1/pricing`](https://orvado.dev/v1/pricing) и умножаются на `MARKUP_BPS` (по умолчанию `15000` = `1.5x`). В коммерческом режиме, если кэш прайса устарел больше чем на `PRICING_MAX_AGE_SECONDS` (6 часов), запуски автоматически приостанавливаются с алертом админу — бот никогда не торгует в минус по старым ценам.

| Модель (`ID в Orvado`) | Тип | Возможности в v1.0 | Базовая цена Orvado | Пример цены клиента (1.5x) |
|---|---|---|---:|---:|
| **`kling-4.0`** | Видео | T2V + I2V · `5с` / `10с` · `720p` / `1080p` | `$0.107/с` (720p) · `$0.150/с` (1080p) | 5с 720p: `$0.803` (`62 ⭐`) |
| **`seedance-2.6-flash`** | Видео | T2V + I2V · `5с` / `10с` · `720p` / `1080p` | `$0.079/с` (720p) · `$0.157/с` (1080p) | 5с 720p: `$0.593` (`46 ⭐`) |
| **`gpt-image-2.6-sunburst`** | Фото | T2I + Правка · 1K (`1024x1024`, `1024x1536`, `1536x1024`) | `$0.020 / фото` | `$0.030` (`3 ⭐`) |
| **`nano-banana-3`** | Фото | T2I + Правка · 1K (`1024x1024`), 2K (`1536x1536`) | `$0.025` (1K) · `$0.030` (2K) | 1K: `$0.038` (`3 ⭐`) |

> **Лимиты Telegram в v1.0:** длительность видео ограничена `10с` ради стабильной отправки до 50 МБ. Файлы тяжелее 50 МБ (или при ответе `413`) автоматически отправляются кнопкой скачивания с **предупреждением о сроке жизни ссылки 24 часа**. Изображения всегда запрашиваются с `n=1`, таймаутом 600с в фоновом воркере и без автоповтора при обрыве связи, чтобы исключить двойное списание.

---

## Важно про экономику Telegram Stars

- Telegram выплачивает разработчику **$0.013 за 1 Star**, вывод доступен с задержкой до **21 дня**, а API Orvado списывается сразу — заложите оборотный запас на балансе Orvado.
- Оставляйте `STARS_USD_RATE=0.013` (не ставьте `$0.020`, иначе наценка `1.5x` уйдёт в ноль или минус).
- **Не включайте Topics в личных чатах бота:** Telegram удерживает за них дополнительные 15% с покупок за Stars.
- Создайте для бота отдельный API-ключ Orvado с лимитом расходов.

---

## Быстрый старт за 3 команды

### Вариант A: Docker Compose (рекомендуется)

```bash
git clone https://github.com/orvado-ai/telegram-ai-media-bot.git
cd telegram-ai-media-bot
cp .env.example .env
# Заполните BOT_TOKEN, ORVADO_API_KEY и ALLOWED_USER_IDS / ADMIN_USER_IDS в .env
docker compose up -d --build
```

Получить API-ключ Orvado: **[orvado.dev/dashboard](https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot)**.

### Вариант B: Локально на Python 3.12+ через `uv`

```bash
uv sync --extra dev
cp .env.example .env
uv run alembic upgrade head
uv run media-bot
```

---

## Архитектура

```mermaid
flowchart TB
  TG["Пользователи Telegram"] -->|Long Polling| BOT["aiogram 3 Бот (Python 3.12+)"]
  BOT --> MW["Middleware: Whitelist / Ban / RateLimit / i18n"]
  MW --> H["Хендлеры: Common, Quote Cards, Stars Billing, Admin"]

  H --> PR["PricingService<br/>(кэш /v1/pricing + контроль свежести)"]
  H --> LED["LedgerService<br/>(BEGIN IMMEDIATE, double-delta micro-USD)"]
  H --> PAY["PaymentProvider Protocol<br/>(Telegram Stars в v1.0)"]

  LED --> DB[("SQLite WAL<br/>busy_timeout=5000 · FK=ON")]
  PAY --> DB

  WK["Фоновый JobWorker<br/>(Видео Submit/Poll + 600s Image Worker)"] --> DB
  WK --> ORV["MediaProvider Protocol<br/>(OrvadoProvider по умолчанию)"]
  WK --> RELAY["MediaRelay<br/>(удаление EXIF, /v1/uploads, стрим до 50 МБ)"]
  RELAY --> Q["TelegramSendQueue<br/>(1 msg/s на чат + 429 RetryAfter)"]
  Q --> TG
  ORV --> API["Шлюз Orvado<br/>https://orvado.dev/v1"]
```

### Команды бота

- `/start` — главное меню и быстрый выбор режима
- `/help` — инструкция и список моделей
- `/balance` — баланс, резерв и пополнение через Telegram Stars
- `/settings` — переключение языка (`RU`/`EN`) и моделей по умолчанию
- `/paysupport` — поддержка по платежам Stars и возвратам
- `/terms` — правила использования и политика безопасности контента
- `/privacy` — хранение данных и удаление EXIF
- `/report <текст>` — отправка жалобы оператору
- `/admin` — статистика выручки/маржи, `ban`, `unban`, `adjust`, `refund`, `reconcile_stars`, `ledger_check`

---

## Запуск тестов

```bash
uv sync --extra dev
uv run pytest -v
```

---

## Поддержка и атрибуция

<p>
  <img src="./assets/orvado-logo.svg" alt="Orvado" height="22" />
</p>

Проект поддерживается командой **[Orvado](https://orvado.dev/dashboard?utm_source=github&utm_medium=oss&utm_campaign=telegram-ai-media-bot)**. Orvado подключён как zero-config провайдер по умолчанию (`OrvadoProvider`), а другие провайдеры легко подключаются через интерфейс `MediaProvider` (PR от сообщества приветствуются). Бот отправляет честный заголовок `User-Agent: telegram-ai-media-bot/1.0.0` без скрытой телеметрии.

## Лицензия

MIT — см. [LICENSE](LICENSE).
