"""Dynamic JSON locale loading with user overrides and English fallback."""

from __future__ import annotations

import json
import re
from pathlib import Path
from string import Formatter
from typing import Any

from .config import config_directory

_CODE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$")


def _normalized_code(code: str) -> str:
    return code.replace("_", "-").lower()


def _read_locale(path: Path) -> dict[str, Any]:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc
    if not isinstance(content, dict):
        raise ValueError(f"{path}: locale root must be a JSON object")
    meta = content.get("_meta")
    if not isinstance(meta, dict):
        raise ValueError(f"{path}: missing _meta object")
    code = meta.get("code")
    name = meta.get("name")
    direction = meta.get("direction")
    author = meta.get("author")
    if not isinstance(code, str) or not _CODE_PATTERN.fullmatch(code):
        raise ValueError(f"{path}: _meta.code must be a valid language code")
    if path.stem.lower() != code.lower():
        raise ValueError(f"{path}: filename must match _meta.code '{code}'")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{path}: _meta.name must be a non-empty string")
    if direction not in {"ltr", "rtl"}:
        raise ValueError(f"{path}: _meta.direction must be 'ltr' or 'rtl'")
    if not isinstance(author, str) or not author.strip():
        raise ValueError(f"{path}: _meta.author must be a non-empty string")
    return content


def _lookup(data: dict[str, Any], key: str) -> Any:
    value: Any = data
    for component in key.split("."):
        if not isinstance(value, dict) or component not in value:
            return None
        value = value[component]
    return value


def _leaf_paths(data: dict[str, Any], prefix: str = "") -> list[str]:
    paths = []
    for key, value in data.items():
        if key == "_meta":
            continue
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            paths.extend(_leaf_paths(value, path))
        else:
            paths.append(path)
    return paths


class I18nManager:
    """Loads bundled locales and lets per-user locale files override them."""

    def __init__(
        self,
        language: str = "en",
        *,
        bundled_directory: Path | None = None,
        user_directory: Path | None = None,
    ) -> None:
        self.bundled_directory = bundled_directory or Path(__file__).resolve().parents[1] / "locales"
        self.user_directory = user_directory or config_directory() / "locales"
        self._catalogs: dict[str, dict[str, Any]] = {}
        self._english: dict[str, Any] = {}
        self._language = "en"
        self.load_errors: list[str] = []
        self.reload()
        self.set_language(language)

    @property
    def language(self) -> str:
        return self._language

    def reload(self) -> None:
        previous_language = self._language
        self.load_errors = []
        self._catalogs = {}
        self._english = {}
        for directory in (self.bundled_directory, self.user_directory):
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                try:
                    catalog = _read_locale(path)
                except (OSError, ValueError) as exc:
                    self.load_errors.append(str(exc))
                    continue
                code = _normalized_code(catalog["_meta"]["code"])
                if directory == self.bundled_directory and code == "en":
                    self._english = catalog
                self._catalogs[code] = catalog
        if not self._english:
            raise FileNotFoundError(f"English master locale not found in {self.bundled_directory}")
        self._catalogs.setdefault("en", self._english)
        self.set_language(previous_language)

    def available_languages(self) -> list[dict[str, str]]:
        return [
            {
                "code": code,
                "name": catalog["_meta"]["name"],
                "direction": catalog["_meta"]["direction"],
                "author": catalog["_meta"]["author"],
            }
            for code, catalog in sorted(
                self._catalogs.items(),
                key=lambda entry: (entry[1]["_meta"]["name"].casefold(), entry[0]),
            )
        ]

    def set_language(self, code: str) -> None:
        normalized = _normalized_code(code)
        self._language = normalized if normalized in self._catalogs else "en"

    def get_direction(self) -> str:
        catalog = self._catalogs.get(self._language, self._english)
        return catalog["_meta"]["direction"]

    def t(self, key: str, **kwargs: Any) -> str:
        if not isinstance(key, str) or not key:
            raise ValueError("Translation keys must be non-empty strings")
        selected = self._catalogs.get(self._language, self._english)
        value = _lookup(selected, key)
        if not isinstance(value, str):
            value = _lookup(self._english, key)
        if not isinstance(value, str):
            return key
        return value.format(**kwargs) if kwargs else value

    @staticmethod
    def validate_bundled_locales(directory: Path | None = None) -> tuple[list[str], int]:
        locale_directory = directory or Path(__file__).resolve().parents[1] / "locales"
        master_path = locale_directory / "en.json"
        try:
            master = _read_locale(master_path)
        except (OSError, ValueError) as exc:
            return [str(exc)], 0

        errors: list[str] = []
        files_checked = 0
        for path in sorted(locale_directory.glob("*.json")):
            files_checked += 1
            try:
                locale = _read_locale(path)
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
                continue
            for key in _leaf_paths(master):
                localized_value = _lookup(locale, key)
                if localized_value is None:
                    errors.append(f"{path}: missing key '{key}'")
                elif not isinstance(localized_value, str):
                    errors.append(f"{path}: value for '{key}' must be a string")
                else:
                    source_value = _lookup(master, key)
                    if isinstance(source_value, str):
                        try:
                            source_fields = {
                                field for _, field, _, _ in Formatter().parse(source_value) if field
                            }
                            translated_fields = {
                                field for _, field, _, _ in Formatter().parse(localized_value) if field
                            }
                        except ValueError as exc:
                            errors.append(f"{path}: invalid format string for '{key}': {exc}")
                        else:
                            if source_fields != translated_fields:
                                errors.append(
                                    f"{path}: formatting fields for '{key}' differ "
                                    f"(expected {sorted(source_fields)}, found {sorted(translated_fields)})"
                                )
            for key in _leaf_paths(locale):
                if _lookup(master, key) is None:
                    errors.append(f"{path}: unknown key '{key}'")
        return errors, files_checked
