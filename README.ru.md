<div align="center">
  <img src="./assets/logo.png" alt="telegram-ai-media-bot logo" width="112" />
  <h1>telegram-ai-media-bot</h1>
  <p><strong>Open-source Telegram-бот для генерации AI-видео и фото — для себя или под монетизацию через Telegram Stars.</strong></p>
  <p>
    <code>Kling 4.0</code> · <code>Seedance 2.6 Flash</code> · <code>GPT Image 2.6</code> · <code>Nano Banana 3</code> · <code>Telegram Stars</code>
  </p>

  <p>
    <a href="README.md">English</a> · <a href="README.ru.md"><strong>Русский</strong></a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/aiogram-3.x-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="aiogram 3" />
    <img src="https://img.shields.io/badge/docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker Ready" />
    <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
  </p>

  <p>
    <a href="https://orvado.dev/go/tg-media-bot">
      <img src="./assets/btn-get-key.svg" alt="Получить API-ключ Orvado" height="40" />
    </a>
    <a href="#быстрый-старт-за-2-минуты">
      <img src="./assets/btn-quickstart.svg" alt="Быстрый старт" height="40" />
    </a>
    <a href="https://orvado.dev/go/tg-media-bot-pricing">
      <img src="./assets/btn-pricing.svg" alt="Актуальный прайс" height="40" />
    </a>
  </p>

  <img src="./assets/hero-banner.png" alt="telegram-ai-media-bot hero banner" width="100%" />
</div>

---

## Демо в работе

<div align="center">
  <img src="./assets/demo.gif" alt="Оживление фото через Kling 4.0 и оплата Telegram Stars" width="760" />
  <p><em>Отправьте промпт или любое фото, чтобы оживить или отредактировать его — с показом цены до запуска.</em></p>
</div>

---

## Что внутри

<table>
  <tr>
    <td width="50%">
      <strong>Один контейнер, один ключ</strong><br/>
      Видео- и фото-модели в одном Docker-контейнере на одном <a href="https://orvado.dev/go/tg-media-bot">API-ключе Orvado</a> — без Redis, внешней БД и настройки вебхуков.
    </td>
    <td width="50%">
      <strong>Личный или коммерческий режим</strong><br/>
      Запуск для себя по списку ID за 2 минуты, либо готовая монетизация через <strong>Telegram Stars</strong> с вашей наценкой и панелью <code>/admin</code>.
    </td>
  </tr>
  <tr>
    <td width="50%">
      <strong>Готов к реальному трафику</strong><br/>
      Защита от двойных кликов и двойных списаний, устойчивый опрос видео-задач после рестартов, обработка лимитов Telegram и ссылки на тяжёлые файлы.
    </td>
    <td width="50%">
      <strong>Безопасность и RU / EN</strong><br/>
      Вырезает EXIF из фото и никогда не передаёт токен бота во внешние API. Автоопределение русского и английского + переключение в 1 клик.
    </td>
  </tr>
</table>

---

## Поддерживаемые модели

Цены подтягиваются из Orvado автоматически в реальном времени и умножаются на вашу наценку — ничего не зашито в код и не устаревает.

| Модель | Тип | Режимы | Лучше всего для |
|---|---|---|---|
| **`kling-4.0`** | Видео | Text-to-Video · Image-to-Video (`720p` / `1080p`) | Кинематографичное движение, реклама, оживление фото |
| **`seedance-2.6-flash`** | Видео | Text-to-Video · Image-to-Video (`720p` / `1080p`) | Быстрые итерации, ролики для соцсетей, поток |
| **`gpt-image-2.6-sunburst`** | Фото | Генерация · Редактирование фото | Детализация, текст на картинках, правки |
| **`nano-banana-3`** | Фото | Генерация · Редактирование (`1K` / `2K`) | Фотореализм, быстрые правки, разные стили |

Актуальный прайс в реальном времени: **[orvado.dev/pricing](https://orvado.dev/go/tg-media-bot-pricing)**.

---

## Быстрый старт за 2 минуты

```bash
git clone https://github.com/orvado-ai/telegram-ai-media-bot.git
cd telegram-ai-media-bot
cp .env.example .env
# Заполните BOT_TOKEN, ORVADO_API_KEY и ALLOWED_USER_IDS в .env
docker compose up -d --build
```

Получить API-ключ: **[orvado.dev/go/tg-media-bot](https://orvado.dev/go/tg-media-bot)**.

<details>
<summary>Локальный запуск без Docker (Python 3.12+ и <code>uv</code>)</summary>

```bash
uv sync --extra dev
cp .env.example .env
uv run alembic upgrade head
uv run media-bot
```

</details>

---

## Два режима из коробки

| | Личный (`BOT_MODE=personal`) | Коммерческий (`BOT_MODE=commercial`) |
|---|---|---|
| **Доступ** | Только ID из `ALLOWED_USER_IDS` | Открытый (встроенные `/terms`, `/privacy`, `/report`) |
| **Оплата** | Выключена (расход с вашего ключа Orvado) | Нативные пополнения **Telegram Stars** через `/balance` |
| **Цены и маржа** | Живой прайс Orvado | Живой прайс + ваша наценка `MARKUP_BPS` (автопауза при устаревании) |
| **Админка** | Статистика, бан / разбан | Выручка, себестоимость, маржа, корректировки, возвраты Stars |

---

## Под капотом

<details>
<summary><strong>Архитектура, надёжность и экономика Telegram Stars</strong> (нажмите, чтобы раскрыть)</summary>

```mermaid
flowchart LR
  TG["Telegram"] <--> BOT["aiogram 3 Бот (i18n, RateLimit, Stars)"]
  BOT <--> CORE["SQLite WAL + Ledger (JobWorker)"]
  CORE <--> ORV["Шлюз Orvado (/v1/uploads, /v1/async/videos, /v1/images)"]
```

- **Защита от двойных кликов и гонок:** `quote_id` (`UNIQUE`) + атомарный резерв баланса в SQLite `BEGIN IMMEDIATE` (WAL, `busy_timeout=5000`, `foreign_keys=ON`).
- **Журнал проводок с двойной дельтой:** каждая операция пишет `balance_delta` и `reserved_delta` в `ledger_entries`.
- **Надёжные повторы и доставка:** неизменяемый `request_json` + `Idempotency-Key` исключают дубли задач после рестарта; статус доставки отделён от списания, обрабатывает `429 RetryAfter` и отдаёт кнопку скачивания (24ч) для файлов `>50 МБ`.
- **Ноль утечек `BOT_TOKEN`:** фото для I2V очищаются от EXIF и загружаются через `POST /v1/uploads` Orvado; ссылки `api.telegram.org/file/bot<TOKEN>` блокируются на уровне клиента и вырезаются из логов.
- **Экономика Telegram Stars:** выплата Telegram составляет **$0.013 за 1 Star** с задержкой вывода до **21 дня**, а API списывается сразу. Оставляйте `STARS_USD_RATE=0.013`, ставьте лимит на API-ключ Orvado и **не включайте Topics** в личных чатах бота (Telegram берёт доп. комиссию 15% в тредах).
- **Расширяемость:** чистые интерфейсы `MediaProvider` и `PaymentProvider` без правок ядра и леджера.

</details>

<details>
<summary><strong>Команды бота и тесты</strong> (нажмите, чтобы раскрыть)</summary>

| Команда | Описание |
|---|---|
| `/start` | Главное меню и выбор режима |
| `/help` | Инструкция и список моделей |
| `/balance` | Баланс, резерв и пакеты Telegram Stars |
| `/settings` | Язык (`RU` / `EN`) и модели по умолчанию |
| `/paysupport` | Поддержка по оплатам Stars и возвратам |
| `/terms` · `/privacy` | Правила использования, удаление EXIF и хранение данных |
| `/report <текст>` | Отправка жалобы оператору |
| `/admin` | Панель оператора (`ban`, `unban`, `adjust`, `refund`, `reconcile_stars`, `ledger_check`) |

```bash
uv sync --extra dev
uv run pytest -v
```

</details>

---

## Поддержка и лицензия

<p>
  <a href="https://orvado.dev/go/tg-media-bot">
    <img src="./assets/orvado-logo.svg" alt="Orvado" height="22" />
  </a>
</p>

Проект поддерживается командой **[Orvado](https://orvado.dev/go/tg-media-bot)**. Orvado подключён как zero-config провайдер по умолчанию; PR сообщества для новых `MediaProvider` приветствуются. Лицензия **MIT** ([LICENSE](LICENSE)).
