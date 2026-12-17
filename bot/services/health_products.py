"""The owner's meal plan and training program as editable data.

Both lists live in the database. A health_defaults.json next to the database
(never in the repository; format: docs/health_defaults.example.json) is only
the starting point: each list is copied from it while that list is still
empty. Without the file the lists stay empty until typed in the chat. They are
edited as plain text, one line per item:

    Тофу [белок]: тофу
    Лапша с сыром: лапш+сыр
    Рывок гири — 3–4×12–15
    Берпи — 3×макс, свой вес
"""

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from sqlalchemy.engine import make_url

from bot.config import config
from bot.database.dao.health import HealthDAO
from bot.database.models import HealthProduct, HealthProgramExercise, HealthProgramPart
from bot.services.health_parser import title_key

logger = logging.getLogger(__name__)

MAX_LINES = 30
MAX_TITLE = 80
# The list must fit back into one message, with its hint.
MAX_TEXT = 3000

# Problems already logged: the file is looked up again on every use.
_reported: set[tuple] = set()


def defaults_path() -> Optional[Path]:
    """HEALTH_DEFAULTS_FILE, else health_defaults.json beside the database."""
    if config.HEALTH_DEFAULTS_FILE:
        return Path(config.HEALTH_DEFAULTS_FILE)
    database = make_url(config.DATABASE_URL).database
    return Path(database).with_name("health_defaults.json") if database and database != ":memory:" else None


def _report(level: int, message: str, path: Path, *details: Any) -> None:
    key = (message, path, *details)
    if key not in _reported:
        _reported.add(key)
        logger.log(level, message, path, *details)


def _span(value: Any) -> tuple[int, int]:
    low, high = value
    if type(low) is not int or type(high) is not int or not 0 < low <= high:
        raise ValueError
    return low, high


def _text(value: Any, *, limit: int = MAX_TITLE, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or not (empty or value.strip()):
        raise ValueError
    return value.strip()


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError
    return value


def _load_defaults(user_id: int) -> tuple[list[HealthProgramPart], list[HealthProduct]]:
    """Both lists from the file; empty if it is absent or broken anywhere.
    The log names the problem only, never what is in the file."""
    path = defaults_path()
    if path is None:
        return [], []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        parts = []
        for i, part in enumerate(data["parts"]):
            exercises = []
            for n, e in enumerate(part["exercises"]):
                sets, reps = _span(e["sets"]), _span(e["reps"]) if e["reps"] is not None else (None, None)
                exercises.append(HealthProgramExercise(
                    position=n, title=_text(e["title"]), sets_min=sets[0], sets_max=sets[1],
                    reps_min=reps[0], reps_max=reps[1], is_bodyweight=_flag(e["bodyweight"]),
                ))
            parts.append(HealthProgramPart(
                user_id=user_id, position=i, title=_text(part["title"]), note=_text(part["note"], empty=True),
                exercises=exercises,
            ))
        products = [
            HealthProduct(
                user_id=user_id, position=i, title=_text(p["title"]), is_protein=_flag(p["protein"]),
                keywords=_text(p["keywords"], limit=500, empty=True),
            )
            for i, p in enumerate(data["products"])
        ]
        return parts, products
    except FileNotFoundError:
        _report(logging.WARNING, "No health diary defaults at %s: its lists start empty", path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        _report(logging.ERROR, "Health diary defaults at %s cannot be used (%s)", path, type(error).__name__)
    return [], []


async def products_of(dao: HealthDAO, user_id: int) -> Sequence[HealthProduct]:
    products = await dao.products(user_id)
    if not products and (defaults := _load_defaults(user_id)[1]):
        await dao.replace_products(user_id, defaults)
        products = await dao.products(user_id)
    return products


async def program_of(dao: HealthDAO, user_id: int) -> Sequence[HealthProgramPart]:
    parts = await dao.program(user_id)
    if not parts and (defaults := _load_defaults(user_id)[0]):
        dao.session.add_all(defaults)
        await dao.session.flush()
        parts = await dao.program(user_id)
    return parts


# --- products ---------------------------------------------------------------

def _mentions(product: HealthProduct, key: str) -> bool:
    """Any of the product's keywords begins a word of the text; "лапш+сыр" needs both."""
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
