"""Lightweight bilingual EN / RU JSON localization loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_LOCALES_DIR = Path(__file__).parent / "locales"


class I18n:
    """Loads en.json and ru.json locale tables and formats translated strings safely."""

    def __init__(self, default_lang: str = "en") -> None:
        self._default_lang = "ru" if default_lang.lower().startswith("ru") else "en"
        self._catalogs: dict[str, dict[str, str]] = {}
        for lang in ("en", "ru"):
            path = _LOCALES_DIR / f"{lang}.json"
            self._catalogs[lang] = json.loads(path.read_text(encoding="utf-8"))

    def normalize(self, lang: str | None) -> str:
        if not lang:
            return self._default_lang
        return "ru" if lang.lower().startswith("ru") else "en"

    def t(self, lang: str | None, key: str, **kwargs: Any) -> str:
        code = self.normalize(lang)
        template = (
            self._catalogs.get(code, {}).get(key)
            or self._catalogs["en"].get(key)
            or key
        )
        if kwargs:
            try:
                return template.format(**kwargs)
            except KeyError:
                return template
        return template
