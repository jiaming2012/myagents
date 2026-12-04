"""Load and validate toast_mapping.yaml.

The mapping config is the single source of truth for which ledger account
code each Toast category posts to, and what sign convention applies on the
deposit line item.
"""
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml

from toast import CONFIG_PATH


class Sign(str, Enum):
    POSITIVE = "positive"
    NEGATIVE = "negative"


@dataclass(frozen=True)
class CategoryMapping:
    category: str
    account_code: str
    sign: Sign


class MappingError(Exception):
    """Raised when the mapping config is invalid or incomplete."""


@dataclass
class Mapping:
    categories: dict[str, CategoryMapping]
    expected_unmapped: set[str]

    def get(self, category: str) -> CategoryMapping | None:
        return self.categories.get(category)

    def is_expected_unmapped(self, category: str) -> bool:
        return category in self.expected_unmapped

    def all_account_codes(self) -> set[str]:
        """Every line-item account code referenced by the mapping."""
        return {m.account_code for m in self.categories.values()}

    def has_placeholders(self) -> bool:
        return any(code == "TODO" for code in self.all_account_codes())


def _parse_sign(value: str, category: str) -> Sign:
    try:
        return Sign(value)
    except ValueError as exc:
        raise MappingError(
            f"category {category!r}: sign must be 'positive' or 'negative', got {value!r}"
        ) from exc


def load(path: Path = CONFIG_PATH) -> Mapping:
    if not path.exists():
        raise MappingError(f"mapping config not found at {path}")

    raw = yaml.safe_load(path.read_text())
    if not isinstance(raw, dict):
        raise MappingError(f"mapping config root must be a mapping, got {type(raw).__name__}")

    cat_section = raw.get("mappings")
    if not cat_section:
        raise MappingError("mapping config: at least one entry under `mappings` is required")

    categories: dict[str, CategoryMapping] = {}
    for name, entry in cat_section.items():
        if not isinstance(entry, dict):
            raise MappingError(f"category {name!r}: entry must be a mapping")
        if "account_code" not in entry or "sign" not in entry:
            raise MappingError(f"category {name!r}: account_code and sign are required")
        categories[name] = CategoryMapping(
            category=name,
            account_code=str(entry["account_code"]),
            sign=_parse_sign(entry["sign"], name),
        )

    return Mapping(
        categories=categories,
        expected_unmapped=set(raw.get("expected_unmapped", []) or []),
    )
