"""The owner's meal plan and training program as editable data.

Both lists live in the database. health_defaults.json is only the starting
point, copied in on first use; afterwards the bot never looks at it again for
that user. They are edited as plain text, one line per item:

    Рыба [белок]: рыб, лосос
    Гречка с молоком: греч+молок
    Тяга вертикального блока — 3×20
    Подтягивания — 3×макс, свой вес
"""

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Sequence

from bot.database.dao.health import HealthDAO
from bot.database.models import HealthProduct, HealthProgramExercise, HealthProgramPart
from bot.services.health_parser import title_key

MAX_LINES = 30
MAX_TITLE = 80
# The list must fit back into one message, with its hint.
MAX_TEXT = 3000


@lru_cache(maxsize=1)
def _defaults() -> dict[str, Any]:
    return json.loads(Path(__file__).with_name("health_defaults.json").read_text(encoding="utf-8"))


async def products_of(dao: HealthDAO, user_id: int) -> Sequence[HealthProduct]:
    products = await dao.products(user_id)
    if not products:
        await dao.replace_products(user_id, [
            HealthProduct(
                user_id=user_id, position=i, title=p["title"], is_protein=p["protein"], keywords=p["keywords"]
            )
            for i, p in enumerate(_defaults()["products"])
        ])
        products = await dao.products(user_id)
    return products


async def program_of(dao: HealthDAO, user_id: int) -> Sequence[HealthProgramPart]:
    parts = await dao.program(user_id)
    if not parts:
        for i, part in enumerate(_defaults()["parts"]):
            dao.session.add(HealthProgramPart(
                user_id=user_id, position=i, title=part["title"], note=part["note"],
                exercises=[
                    HealthProgramExercise(
                        position=n, title=e["title"], sets_min=e["sets"][0], sets_max=e["sets"][1],
                        reps_min=e["reps"][0] if e["reps"] else None, reps_max=e["reps"][1] if e["reps"] else None,
                        is_bodyweight=e["bodyweight"],
                    )
                    for n, e in enumerate(part["exercises"])
                ],
            ))
        await dao.session.flush()
        parts = await dao.program(user_id)
    return parts


# --- products ---------------------------------------------------------------

def _mentions(product: HealthProduct, key: str) -> bool:
    """Any of the product's keywords begins a word of the text; "греч+молок" needs both."""
    options = [[title_key(w) for w in option.split("+") if w.strip()] for option in product.keywords.split(",")]
    options = [words for words in options if words]
    if options:
        return any(all(re.search(rf"\b{re.escape(w)}", key) for w in words) for words in options)
    # No words given: the title's own, minus a case ending.
    words = re.findall(r"[^\W\d_]{3,}", title_key(product.title))
    return any(re.search(rf"\b{w if len(w) <= 3 else w[:-1]}", key) for w in words)


def mentioned_products(text: str, products: Sequence[HealthProduct]) -> list[HealthProduct]:
    key = title_key(text)
    return [p for p in products if _mentions(p, key)]


def products_text(products: Sequence[HealthProduct], l10n: dict[str, Any]) -> str:
    return "\n".join(
        p.title + (f" [{l10n['health_protein']}]" if p.is_protein else "") + (f": {p.keywords}" if p.keywords else "")
        for p in products
    )


_PRODUCT_RE = re.compile(r"([^\[\]:]+?)\s*(\[[^\[\]]+\])?\s*(?::\s*(.*))?")


def parse_products(text: str, user_id: int) -> Optional[list[HealthProduct]]:
    """None if any line is not understood: a half-applied list is worse."""
    products = []
    for line in (line.strip() for line in text.splitlines()):
        if not line:
            continue
        match = _PRODUCT_RE.fullmatch(line)
        if not match or len(match.group(1)) > MAX_TITLE:
            return None
        products.append(HealthProduct(
            user_id=user_id, position=len(products), title=match.group(1), is_protein=bool(match.group(2)),
            keywords=(match.group(3) or "").strip(),
        ))
    return products if 0 < len(products) <= MAX_LINES and len(text) <= MAX_TEXT else None


# --- program ----------------------------------------------------------------

def plan_text(exercise: Any, l10n: dict[str, Any]) -> str:
    """"3–4×15–25", "3×макс" for a program exercise or a workout item."""
    def span(low: int, high: Optional[int]) -> str:
        return f"{low}–{high}" if high and high != low else str(low)

    reps = span(exercise.reps_min, exercise.reps_max) if exercise.reps_min else l10n["health_plan_max"]
    return f"{span(exercise.sets_min, exercise.sets_max)}×{reps}"


def part_text(part: HealthProgramPart, l10n: dict[str, Any]) -> str:
    return "\n".join(
        f"{e.title} — {plan_text(e, l10n)}" + (f", {l10n['health_plan_bodyweight']}" if e.is_bodyweight else "")
        for e in part.exercises
    )


_PLAN_RE = re.compile(
    r"(?:\d{1,2}[.)]\s*)?(.+?)\s*[—–-]\s*(\d{1,2})(?:\s*[–—-]\s*(\d{1,2}))?\s*[xXхХ×*]\s*"
    r"(?:(\d{1,3})(?:\s*[–—-]\s*(\d{1,3}))?|м[аa][кx]\w*|max\w*|m[aá]x\w*)\s*(,\s*\S.*)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProgramError:
    line: str


def parse_part(text: str) -> list[HealthProgramExercise] | ProgramError:
    exercises: list[HealthProgramExercise] = []
    for line in (line.strip() for line in text.splitlines()):
        if not line:
            continue
        match = _PLAN_RE.fullmatch(line)
        if not match or len(match.group(1)) > MAX_TITLE or len(exercises) == MAX_LINES:
            return ProgramError(line)
        title, sets, sets_to, reps, reps_to, mark = match.groups()
        low, high = int(sets), int(sets_to or sets)
        reps_low = int(reps) if reps else None
        reps_high = int(reps_to or reps) if reps else None
        if not 0 < low <= high or (reps_low is not None and not 0 < reps_low <= reps_high):
            return ProgramError(line)
        exercises.append(HealthProgramExercise(
            position=len(exercises), title=title, sets_min=low, sets_max=high,
            reps_min=reps_low, reps_max=reps_high, is_bodyweight=bool(mark),
        ))
    return exercises if exercises and len(text) <= MAX_TEXT else ProgramError(text[:100])
