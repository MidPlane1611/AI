"""Validation helpers for the user-selected Project AI model size."""

import re

MIN_PARAMETER_MILLIONS = 1
MAX_PARAMETER_MILLIONS = 10_000


def parse_parameter_millions(value: str) -> int:
    """Parse a required integer model size expressed in millions of parameters.

    Empty input is deliberately rejected: Project AI must not silently choose a
    model size or insert a default value.
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Укажи количество параметров в миллионах.")
    normalized = re.sub(r"[\s_]+", "", raw)
    if not re.fullmatch(r"[0-9]+", normalized):
        raise ValueError("Введи целое число миллионов параметров без букв и дробной части.")
    amount = int(normalized)
    if not MIN_PARAMETER_MILLIONS <= amount <= MAX_PARAMETER_MILLIONS:
        raise ValueError(
            f"Допустимый диапазон: от {MIN_PARAMETER_MILLIONS:,} до "
            f"{MAX_PARAMETER_MILLIONS:,} млн параметров."
        )
    return amount
