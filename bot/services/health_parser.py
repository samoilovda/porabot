"""Free-text parsing for the owner's health diary.

`HealthParser` is the seam: handlers and bot/services/health_diary.py only
know that interface, so another implementation can replace the rules later.
`RuleHealthParser` is the only one today — it is local, deterministic and
sends nothing anywhere.

Everything here works in the user's LOCAL naive time; converting to UTC is
the diary service's job.
"""

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Optional, Protocol

KINDS = ("food", "water", "sleep", "workout", "activity", "note")
GLASS_ML = 250


@dataclass(frozen=True)
class SetGroup:
    weight: Optional[float] = None
    sets: Optional[int] = None
    reps: Optional[int] = None


@dataclass(frozen=True)
class ParsedEntry:
    kind: str  # one of KINDS, or "unsorted"
    raw: str
    title: str = ""
    at: Optional[datetime] = None  # None: "now"
    # sleep only: start ("went to bed"), end ("got up"), span (both known)
    sleep: Optional[str] = None
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    glasses: Optional[int] = None
    duration_sec: Optional[int] = None
    sets: tuple[SetGroup, ...] = ()
    weight_kg: Optional[float] = None  # body weight
    looks_like_task: bool = False


@dataclass(frozen=True)
class ClockInput:
    hour: int
    minute: int
    day_offset: Optional[int] = None


class HealthParser(Protocol):
    async def parse(self, text: str, now: datetime) -> list[ParsedEntry]:
        """Split *text* into records. Never drops anything: whatever is not
        understood comes back as kind="unsorted" with the original text."""
        ...

    async def parse_as(self, kind: str, text: str, now: datetime) -> ParsedEntry:
        """Parse *text* knowing its type (the user picked it with a button)."""
        ...


def title_key(title: str) -> str:
    return " ".join(title.lower().replace("ё", "е").split())


# ---------------------------------------------------------------------------
# Vocabulary (matched against lower-cased text with ё→е)
# ---------------------------------------------------------------------------

# Phrases that are plans, not records: never guessed into the diary.
_TASK_RE = re.compile(
    r"напомн|\bзавтра\b|послезавтра|\bчерез\s|\bкупи(?:ть)?\b|позвони|\bзаказать\b|\bзабрать\b|\bоплати|\bзаплати"
    r"|\bзаписаться\b|\bнадо\b|\bнужно\b|\bне забыть\b|\bкажд(?:ый|ую|ое|ые)\b|\bвстреча\b|\bсозвон"
    r"|\bremind|\btomorrow\b|\bbuy\b|\bcall\b|\bevery\b|\bmeeting\b"
)
_MEAL_RE = re.compile(
    r"^(?:на\s+)?(?:завтрак|обед|ужин|полдник|перекус|позавтракал|пообедал|поужинал|перекусил"
    r"|(?:я\s+)?(?:по|съ)?ел[аи]?\b|breakfast|lunch|dinner|snack|ate\b)"
)
_MEAL_ANYWHERE_RE = re.compile(r"\b(?:завтрак|обед|ужин|полдник|перекус|(?:съ|по)ел[аи]?|покушал[аи]?)\b")
_MEAL_HOURS = ((r"завтрак|breakfast", 9), (r"обед|lunch", 14), (r"ужин|dinner", 20))
_FOOD_RE = re.compile(
    r"\b(?:каш[аиуе]|овсян|греч|рис(?:а|ом)?\b|яйц|яиц|яичн|омлет|суп|борщ|щи\b|бульон|куриц|курин|мяс|говядин|свинин"
    r"|индейк|рыб[аыу]|лосос|тун(?:ец|ц)|кревет|салат|овощ|фрукт|яблок|банан|апельсин|ягод|огур|помидор|творог|творож"
    r"|йогурт|кефир|сыр(?:а|ом|ник\w*)?\b|хлеб|бутерброд|тост|пицц|паст[аыу]\b|макарон|картош|картоф|пюре|котлет|сосиск"
    r"|колбас|кофе|капучино|латте|чай|чая|молок|какао|шоколад|печень|торт|пирог|пирож|булоч|круассан|конфет|морожен|орех"
    r"|гранол|мюсли|протеин|смузи|сок(?:а|ом)?\b|плов|шаурм|бургер|пельмен|вареник|блин|суши|ролл|лапш|фасол|чечевиц"
    r"|хумус|авокадо|пив[оа]\b|вин[оа]\b"
    r"|porridge|oat|egg|soup|chicken|beef|fish|salad|rice|bread|cheese|coffee|tea\b|apple|pasta|pizza)"
)
_EXERCISE_RE = re.compile(
    r"\b(?:жим|присед|станов|тяг[аиу]|подтяг|отжим|отжал|планк|выпад|бицепс|трицепс|разгиб|сгиб|мах[иа]\b|пресс\b"
    r"|скручив|гиперэкст|брус|развод|развед|шраг|пуловер|подъем|гантел|штанг|кросовер|кроссовер"
    r"|bench|squat|deadlift|pull-?up|push-?up|plank|curl|press\b|row\b|lunge|dips?\b)"
)
_BODYWEIGHT_RE = re.compile(r"\b(?:подтяг|отжим|отжал|брус|пресс\b|скручив|гиперэкст|pull-?up|push-?up|dips?\b)")
_ACTIVITY_RE = re.compile(
    r"\b(?:прогул|гулял|погулял|бег\b|бегал|пробеж|йог[аиу]|растяж|плава|бассейн|велосипед|велик|велопрог|лыж|коньк"
    r"|футбол|волейбол|баскетбол|теннис|танц|зарядк|ходьб|самокат|поход\b|пилатес|кардио"
    r"|walk|run\b|running|yoga|swim|cycling|bike|stretching)"
)
_BED_RE = re.compile(r"\b(?:при)?лег(?:ла)?\b|\bложусь\b|\b(?:у|за)снул[а]?\b|\bwent to (?:bed|sleep)\b|\bgoing to bed\b")
_UP_RE = re.compile(r"\bвстал[а]?\b|\bпроснул(?:ся|ась)\b|\bподъем\b|\bwoke up\b|\bgot up\b")
_SLEPT_RE = re.compile(r"\b(?:по|про)?спал[а]?\b|\bсон\b|\bподремал[а]?\b|\bslept\b|\bsleep\b|\bnap\b")
_SLEEP_FILLER_RE = re.compile(r"\b(?:спать|поспать|сон|я|и|потом|уже|только|что|в|около|today|at|and|сегодня)\b|[^\w]+")

_UNDO_RE = re.compile(r"^(?:отмен(?:а|и|ить)|удали(?:ть)? последн(?:ее|юю)(?: запись)?|undo)$")

# ---------------------------------------------------------------------------
# Time and duration
# ---------------------------------------------------------------------------

_HALF = r"(?:\s*(утра|дня|вечера|ночи))?"
_CLOCK_RE = re.compile(
    r"(?:\b(?:в|во|к|около|at|around)\s+)?(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])" + _HALF
    + r"|\b(?:в|во|at)\s+([01]?\d|2[0-3])\.([0-5]\d)(?![\d.])(?!\s*(?:кг|kg|км|km|л\b))"
    r"|\b(?:в|во|около|at|around)\s+([01]?\d|2[0-3])(?![\d.:x/])"
    r"(?!\s*(?:кг|kg|x|раз|подход|мин|min|км|km|sets?|reps?))(?:\s*(?:час(?:а|ов)?|ч)\b)?" + _HALF
)
_T = r"([01]?\d|2[0-3])(?::([0-5]\d))?"
_RANGE_RE = re.compile(
    r"\b(?:с|со|from)\s+" + _T + _HALF + r"\s*(?:до|по|to|till|-|–|—)\s*" + _T + _HALF + r"(?![\d:])"
    r"|(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)\s*(?:-|–|—|до)\s*([01]?\d|2[0-3]):([0-5]\d)(?![\d:])"
)
_DAY_RE = re.compile(r"\b(позавчера|вчера|сегодня|yesterday|today)\b")
_DAY_OFFSETS = {"позавчера": -2, "вчера": -1, "yesterday": -1, "сегодня": 0, "today": 0}
_PART_RE = re.compile(r"\b(утром|днем|вечером|ночью)\b")
_PART_HOURS = {"утром": 9, "днем": 14, "вечером": 20, "ночью": 2}
# "в обед", "на завтрак", "за ужином": the usual hour of that meal.
_MEAL_TIME_RE = re.compile(r"\b(?:в|во|на|за|at|for)\s+(завтрак|обед|ужин|breakfast|lunch|dinner)\w*")
_MEAL_TIME_HOURS = {"завтрак": 9, "breakfast": 9, "обед": 14, "lunch": 14, "ужин": 20, "dinner": 20}
_DURATION_RE = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)\s*(?:часов|часа|час|ч|hours?|hrs?|h)\b\.?(?:\s*(?:и\s*)?(\d{1,2})\s*(?:минут\w*|мин|м|min\w*|m)\b\.?)?"
    r"|(?<![\d.])(\d{1,3})\s*(?:минут\w*|мин|min\w*)\b\.?"
    r"|(?<![\d.])(\d{1,4})\s*(?:секунд\w*|сек|sec\w*)\b\.?"
    r"|\b(полчаса|half an hour)\b|\b(полтора часа)\b|\b(час|an hour)\b"
)


def _hour(raw: str, half: Optional[str]) -> int:
    hour = int(raw)
    if half in ("дня", "вечера") and hour < 12:
        return hour + 12
    if half in ("ночи", "утра") and hour == 12:
        return 0
    return hour


class _Phrase:
    """Original and normalized text of equal length, so a fragment found in
    the normalized one can be cut out of both."""

    def __init__(self, raw: str) -> None:
        self.orig = raw.strip()
        norm = self.orig.lower().replace("ё", "е").replace("\xa0", " ")
        if len(norm) != len(self.orig):  # exotic letters whose lower() grows
            self.orig = norm
        norm = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", norm)
        norm = re.sub(
            r"(\d\s*(?:кг|kg)?\s*)[xх×*](?=\s*\d)", lambda m: m.group(1) + "x", norm
        )
        # "в час ночи" is a clock time, "час" alone is a duration.
        self.norm = re.sub(r"\bчас(?=\s+(?:ночи|дня)\b)", "1  ", norm)

    def cut(self, match: re.Match) -> None:
        start, end = match.span()
        gap = " " * (end - start)
        self.norm = self.norm[:start] + gap + self.norm[end:]
        self.orig = self.orig[:start] + gap + self.orig[end:]

    def text(self) -> str:
        return " ".join(self.orig.split()).strip(" ,;:.-–—+")


class _FutureTime(Exception):
    """The phrase names a moment that has not come yet: a plan, not a record."""


def _latest_clock(hour: int, minute: int, before: datetime) -> datetime:
    """The most recent HH:MM not later than *before*."""
    candidate = before.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate <= before else candidate - timedelta(days=1)


def _first_clock_after(hour: int, minute: int, start: datetime) -> datetime:
    candidate = start.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return candidate if candidate > start else candidate + timedelta(days=1)


_TOLERANCE = timedelta(minutes=5)


def _take_day(phrase: _Phrase) -> Optional[int]:
    match = _DAY_RE.search(phrase.norm)
    if not match:
        return None
    phrase.cut(match)
    return _DAY_OFFSETS[match.group(1)]


def _take_clock(phrase: _Phrase) -> Optional[tuple[int, int]]:
    match = _CLOCK_RE.search(phrase.norm)
    if not match:
        return None
    phrase.cut(match)
    h1, m1, half1, h2, m2, h3, half3 = match.groups()
    if h1 is not None:
        return _hour(h1, half1), int(m1)
    if h2 is not None:
        return int(h2), int(m2)
    return _hour(h3, half3), 0


def _take_range(phrase: _Phrase) -> Optional[tuple[int, int, int, int]]:
    match = _RANGE_RE.search(phrase.norm)
    if not match:
        return None
    phrase.cut(match)
    h1, m1, half1, h2, m2, half2, h3, m3, h4, m4 = match.groups()
    if h1 is not None:
        return _hour(h1, half1), int(m1 or 0), _hour(h2, half2), int(m2 or 0)
    return int(h3), int(m3), int(h4), int(m4)


def _take_duration(phrase: _Phrase) -> Optional[int]:
    match = _DURATION_RE.search(phrase.norm)
    if not match:
        return None
    phrase.cut(match)
    hours, minutes, only_minutes, seconds, half, one_and_half, one = match.groups()
    if hours is not None:
        return round(float(hours) * 3600) + int(minutes or 0) * 60
    if only_minutes is not None:
        return int(only_minutes) * 60
    if seconds is not None:
        return int(seconds)
    return 1800 if half else 5400 if one_and_half else 3600


def _take_moment(phrase: _Phrase, now: datetime) -> Optional[datetime]:
    """When a (non-sleep) record happened; None means "now"."""
    offset = _take_day(phrase)
    clock = _take_clock(phrase)
    part = _PART_RE.search(phrase.norm)
    if clock is not None:
        moment = (now + timedelta(days=offset or 0)).replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        if moment <= now:
            return moment
        if moment <= now + _TOLERANCE:
            return now
        # Writing down last evening just after midnight: "ужин в 20:00".
        if offset is None and now.hour < 5:
            return moment - timedelta(days=1)
        raise _FutureTime
    if part is not None:
        phrase.cut(part)
        moment = (now + timedelta(days=offset or 0)).replace(
            hour=_PART_HOURS[part.group(1)], minute=0, second=0, microsecond=0
        )
        if moment <= now:
            return moment
        if moment - now <= timedelta(hours=3):
            return None
        raise _FutureTime
    # The meal word stays in the title: "на ужин рыба".
    if meal := _MEAL_TIME_RE.search(phrase.norm):
        moment = (now + timedelta(days=offset or 0)).replace(
            hour=_MEAL_TIME_HOURS[meal.group(1)], minute=0, second=0, microsecond=0
        )
        # "на ужин" said before dinner time is a meal eaten now.
        return moment if moment <= now else None
    if offset:
        hour = next((h for words, h in _MEAL_HOURS if re.search(words, phrase.norm)), 12)
        return (now + timedelta(days=offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return None


def parse_clock_input(text: str) -> Optional[ClockInput]:
    """A bare time typed into the "fix the time" prompt: "23:30", "7",
    "23.30", "вчера 14:30"."""
    phrase = _Phrase(text)
    offset = _take_day(phrase)
    match = re.fullmatch(r"(?:в\s+|at\s+)?([01]?\d|2[0-3])(?:[:. ]([0-5]\d))?" + _HALF, phrase.norm.strip())
    if not match:
        return None
    return ClockInput(_hour(match.group(1), match.group(3)), int(match.group(2) or 0), offset)


def is_undo(text: str) -> bool:
    return bool(_UNDO_RE.match(title_key(text).strip(" .!")))


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

_NUM = r"(\d{1,3}(?:\.\d{1,2})?)"
_SETS_RE = re.compile(
    _NUM + r"\s*(?:кг|kg)?\s*x\s*(\d{1,2})\s*x\s*(\d{1,3})(?![\d.])"  # 60x3x8
    r"|" + _NUM + r"\s*(кг|kg)?\s*x\s*(\d{1,3})(?![\d.])"  # 3x8, 60x8, 60кг x 8
    r"|(\d{1,2})\s*(?:подход\w*\s*)?по\s*(\d{1,3})(?![\d.])"  # 3 по 8, 3 подхода по 8
    r"|(\d{1,3}(?:/\d{1,3})+)"  # 8/8/6
    r"|" + _NUM + r"\s*(кг|kg)?(?![\d.])"  # 60, 62.5кг
)
_SET_WORDS_RE = re.compile(r"\b(?:кг|kg|по|подход\w*|раз|раза|повтор\w*|sets?|reps?|with|с|на|в)\b")
# "3x8" is sets×reps, "60x8" is weight×reps: nobody does more than this many sets.
_MAX_SETS = 10


def _take_sets(phrase: _Phrase, *, bodyweight: bool) -> tuple[SetGroup, ...]:
    groups: list[SetGroup] = []
    pending: Optional[float] = None
    pending_kg = False
    while True:
        match = _SETS_RE.search(phrase.norm)
        if not match:
            break
        phrase.cut(match)
        w3, s3, r3, a, kg, b, s4, r4, slashed, lone, lone_kg = match.groups()
        if lone is not None:
            if groups and groups[-1].weight is None and pending is None:
                groups[-1] = replace(groups[-1], weight=float(lone))  # "3x8 60"
            else:
                if pending is not None:
                    groups.append(SetGroup(weight=pending))
                pending, pending_kg = float(lone), bool(lone_kg)
            continue
        if w3 is not None:
            groups.append(SetGroup(float(w3), int(s3), int(r3)))
        elif a is not None:
            if pending is None and (kg or "." in a or int(a) > _MAX_SETS):
                groups.append(SetGroup(float(a), 1, int(b)))
            else:
                groups.append(SetGroup(pending, int(float(a)), int(b)))
        elif s4 is not None:
            groups.append(SetGroup(pending, int(s4), int(r4)))
        else:
            groups.extend(SetGroup(pending, 1, int(reps)) for reps in slashed.split("/"))
        pending = None
    if pending is not None:
        if bodyweight and not pending_kg and not groups and pending.is_integer():
            groups.append(SetGroup(None, 1, int(pending)))  # "отжимания 30"
        else:
            groups.append(SetGroup(weight=pending))
    return tuple(groups)


def _exercise_title(phrase: _Phrase) -> str:
    title = phrase.text()
    while True:  # only at the ends: "жим на наклонной" keeps its preposition
        norm = title.lower()
        match = re.search(r"(?:^|\s)(\w+)$", norm)
        if match and _SET_WORDS_RE.fullmatch(match.group(1)):
            title = title[: match.start(1)].strip(" ,;:.-–—+")
            continue
        match = re.match(r"(\w+)(?:\s|$)", norm)
        if match and _SET_WORDS_RE.fullmatch(match.group(1)):
            title = title[match.end(1):].strip(" ,;:.-–—+")
            continue
        return title


_HELP_RE = re.compile(r"\b(?:с\s+)?помощь\w*\b|\bassist\w*\b")
_MINUS_RE = re.compile(r"(?<=\s)[-−–](?=\d)")


def _take_help(phrase: _Phrase) -> bool:
    """True if the weight named is an assisted machine's help ("помощь 20",
    "гравитрон 20", "-20"), stored as a negative weight."""
    found = "гравитрон" in phrase.norm
    for pattern in (_HELP_RE, _MINUS_RE) if _BODYWEIGHT_RE.search(phrase.norm) or found else (_HELP_RE,):
        if match := pattern.search(phrase.norm):
            phrase.cut(match)
            found = True
    return found


def _as_help(groups: tuple[SetGroup, ...]) -> tuple[SetGroup, ...]:
    return tuple(replace(g, weight=-g.weight) if g.weight else g for g in groups)


_SETS_ONLY_RE = re.compile(r"[\d\s.,;x/+\-−]*")


def parse_sets(text: str, *, bodyweight: bool, last_weight: Optional[float] = None) -> Optional[tuple[SetGroup, ...]]:
    """Bare sets for an exercise already known: "50 12 12 10" is a weight and
    the reps of each set, "50 12, 55 10" changes the weight, "50 3х12" works
    too. For bodyweight exercises every number is reps ("12 10 8") unless the
    weight is marked: "помощь 20 10 8" or "-20 10 8" (help), "+10 8 8" (extra).
    A lone number after earlier sets repeats their weight (*last_weight*).
    None if the text is anything else."""
    groups: list[SetGroup] = []
    for part in re.split(r",(?!\d)|[;\n]", text):
        if not part.strip():
            continue
        phrase = _Phrase(part)
        sign = 0
        if match := _HELP_RE.search(phrase.norm) or re.search(r"\bгравитрон\w*", phrase.norm):
            phrase.cut(match)
            sign = -1
        if match := re.match(r"\s*([-−+])\s*(?=\d)", phrase.norm):
            phrase.cut(match)
            sign = 1 if match.group(1) == "+" and not sign else -1
        has_unit = bool(re.search(r"\d\s*(?:кг|kg)\b", phrase.norm))
        phrase.norm = re.sub(r"(?<=\d)(\s*)(?:кг|kg)\b", r"\1  ", phrase.norm)
        phrase.norm = re.sub(r"(?<=\d)-(?=\d)", "/", phrase.norm)  # "10-8-6"
        if not _SETS_ONLY_RE.fullmatch(_SET_WORDS_RE.sub(" ", phrase.norm)):
            return None
        weighted = not bodyweight or bool(sign) or has_unit
        if re.search(r"x|/|\bпо\b", phrase.norm):
            found = _take_sets(phrase, bodyweight=not weighted)
        else:
            numbers = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", phrase.norm)]
            weight = None
            if weighted and (len(numbers) > 1 or sign or has_unit):
                weight = numbers.pop(0)
            elif weighted:
                if last_weight is None:
                    return None
                weight, sign = abs(last_weight), -1 if last_weight < 0 else 1
            if any(not n.is_integer() for n in numbers):
                return None
            found = tuple(SetGroup(weight, 1, int(n)) for n in numbers)
        if not found or any(not g.reps or g.reps > 999 or (g.weight or 0) > 999 for g in found):
            return None
        groups += _as_help(found) if sign < 0 else found
    return tuple(groups) or None


_WEIGHT_RE = re.compile(
    r"(?:(?:мой\s+)?вес(?:\s+тела)?|взвесил(?:ся|ась)|вешу|(?:my\s+)?(?:body\s*)?weight)\s*[:=—-]?\s*"
    r"(\d{2,3}(?:\.\d{1,2})?)\s*(?:кг|kg)?"
)


def _weight(raw: str, now: datetime, *, forced: bool = False) -> Optional[ParsedEntry]:
    phrase = _Phrase(raw)
    at = _take_moment(phrase, now)
    norm = " ".join(phrase.norm.split()).strip(" .,!")
    match = _WEIGHT_RE.fullmatch(f"вес {norm}" if forced and norm[:1].isdigit() else norm)
    if not match or not 20 <= float(match.group(1)) <= 400:
        return None
    return ParsedEntry("weight", raw, at=at, weight_kg=float(match.group(1)))


def _workout(raw: str, now: datetime, *, forced: bool = False) -> Optional[ParsedEntry]:
    phrase = _Phrase(raw)
    at = _take_moment(phrase, now)
    known = bool(_EXERCISE_RE.search(phrase.norm))
    if not known and not forced and _FOOD_RE.search(phrase.norm):
        return None
    duration = _take_duration(phrase)
    if duration is not None and not known and not forced:
        return None
    bodyweight = bool(_BODYWEIGHT_RE.search(phrase.norm))
    helped = _take_help(phrase)
    groups = _take_sets(phrase, bodyweight=bodyweight and not helped)
    if helped:
        groups = _as_help(groups)
    title = _exercise_title(phrase)
    if not re.search(r"[^\W\d_]{2}", title):
        if not forced:
            return None
        title = " ".join(raw.split())
    if not forced and not known and not any(g.reps for g in groups):
        return None
    return ParsedEntry("workout", raw, title, at, duration_sec=duration, sets=groups)


_WATER_RE = re.compile(
    r"(?:я\s+)?(?:выпил[аи]?|попил[аи]?|пил[аи]?|drank|\+)?\s*"
    r"(?:(\d{1,2})\s*)?(стакан\w*|круж\w*|бутыл\w*|glass(?:es)?(?:\s+of)?)?\s*(вод[аыу]|водичк[аиу]|water)?\s*(\d{1,2})?"
)
_WATER_ML_RE = re.compile(
    r"(?:я\s+)?(?:выпил[аи]?|попил[аи]?|пил[аи]?|drank|\+)?\s*(?:вод[аыу]|water)?\s*"
    r"(\d{1,4}(?:\.\d{1,2})?)\s*(мл|ml|л|l|литр\w*)\s*(?:вод[аыу]|water)?"
)


def _water(raw: str, now: datetime, *, forced: bool = False) -> Optional[ParsedEntry]:
    phrase = _Phrase(raw)
    at = _take_moment(phrase, now)
    norm = " ".join(phrase.norm.split()).strip(" .,!")
    glasses: Optional[int] = None
    match = _WATER_ML_RE.fullmatch(norm)
    if match and (forced or re.search(r"вод|water", norm)):
        amount = float(match.group(1)) * (1 if match.group(2) in ("мл", "ml") else 1000)
        glasses = round(amount / GLASS_ML)
    else:
        match = _WATER_RE.fullmatch(norm)
        if match and (match.group(3) or (match.group(2) or "").startswith(("стакан", "glass"))):
            glasses = int(match.group(1) or match.group(4) or 1)
            if (match.group(2) or "").startswith("бутыл"):
                glasses *= 2
    if glasses is None:
        if not forced:
            return None
        glasses = 1
    return ParsedEntry("water", raw, at=at, glasses=min(max(glasses, 1), 20))


def _sleep(raw: str, now: datetime) -> Optional[ParsedEntry]:
    phrase = _Phrase(raw)
    bed, up = _BED_RE.search(phrase.norm), _UP_RE.search(phrase.norm)
    slept = _SLEPT_RE.search(phrase.norm)
    if not (bed or up or slept):
        return None
    offset = _take_day(phrase)
    clocks = _take_range(phrase)
    if clocks is None and bed and up:
        first, second = _take_clock(phrase), _take_clock(phrase)
        if first and second:
            clocks = (*first, *second) if bed.start() < up.start() else (*second, *first)
    if clocks is not None:
        if offset:
            start = (now + timedelta(days=offset)).replace(hour=clocks[0], minute=clocks[1], second=0, microsecond=0)
            end = _first_clock_after(clocks[2], clocks[3], start)
            if end > now:
                start, end = start - timedelta(days=1), end - timedelta(days=1)
        else:
            end = _latest_clock(clocks[2], clocks[3], now + _TOLERANCE)
            start = _latest_clock(clocks[0], clocks[1], end - timedelta(minutes=1))
        return ParsedEntry("sleep", raw, sleep="span", start=start, end=end)

    clock = _take_clock(phrase)
    duration = _take_duration(phrase)
    moment: Optional[datetime] = None
    if clock is not None:
        if offset:
            moment = (now + timedelta(days=offset)).replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
            # "вчера лёг в час ночи" means the night that has just passed.
            if bed and clock[0] < 5 and moment + timedelta(days=1) <= now:
                moment += timedelta(days=1)
        else:
            moment = min(_latest_clock(clock[0], clock[1], now + _TOLERANCE), now)
    if duration and not (bed or up):
        end = moment or now
        return ParsedEntry("sleep", raw, sleep="span", start=end - timedelta(seconds=duration), end=end)
    if bool(bed) == bool(up):
        return None
    # "встал на весы", "лёг на массаж": only a bare phrase is a sleep mark.
    rest = _PART_RE.sub(" ", _UP_RE.sub(" ", _BED_RE.sub(" ", phrase.norm)))
    if _SLEEP_FILLER_RE.sub("", rest):
        return None
    if offset and moment is None:
        return None
    return ParsedEntry("sleep", raw, at=moment, sleep="start" if bed else "end")


def _activity(raw: str, now: datetime, *, forced: bool = False) -> Optional[ParsedEntry]:
    phrase = _Phrase(raw)
    span = _take_range(phrase)
    if span is not None:
        offset = _take_day(phrase)
        day = now + timedelta(days=offset or 0)
        at = day.replace(hour=span[0], minute=span[1], second=0, microsecond=0)
        end = _first_clock_after(span[2], span[3], at)
        if end > now + _TOLERANCE:
            if offset is not None or now.hour >= 5:
                raise _FutureTime
            at, end = at - timedelta(days=1), end - timedelta(days=1)
        duration = int((end - at).total_seconds())
    else:
        at = _take_moment(phrase, now)
        duration = _take_duration(phrase)
    title = phrase.text()
    if not re.search(r"[^\W\d_]{2}", title):
        if not forced:
            return None
        title = " ".join(raw.split())
    if not forced and duration is None and not _ACTIVITY_RE.search(phrase.norm):
        return None
    return ParsedEntry("activity", raw, title, at, duration_sec=duration)


def _plain(kind: str, raw: str, now: datetime) -> ParsedEntry:
    phrase = _Phrase(raw)
    at = _take_moment(phrase, now)
    return ParsedEntry(kind, raw, phrase.text() or " ".join(raw.split()), at)


def _parse_one(raw: str, now: datetime) -> ParsedEntry:
    phrase = _Phrase(raw)
    unsorted = ParsedEntry("unsorted", raw, " ".join(raw.split()))
    if _TASK_RE.search(phrase.norm):
        return replace(unsorted, looks_like_task=True)
    try:
        # Sleep first: "лёг в 23:30" is last night, not a moment still ahead.
        if found := _sleep(raw, now) or _water(raw, now) or _weight(raw, now):
            return found
        if _MEAL_RE.search(phrase.norm):
            return _plain("food", raw, now)
        if found := _workout(raw, now) or _activity(raw, now):
            return found
        if _FOOD_RE.search(phrase.norm) or _MEAL_ANYWHERE_RE.search(phrase.norm):
            return _plain("food", raw, now)
        return replace(unsorted, at=_plain("note", raw, now).at)
    except _FutureTime:
        return replace(unsorted, looks_like_task=True)


_SEGMENT_RE = re.compile(r",(?!\d)|[;+]|(?<=\D),")


def _parse_line(line: str, now: datetime) -> list[ParsedEntry]:
    """One line is one record, except several exercises listed in a row:
    "жим 60 3х8, присед 80 5х5"."""
    whole = _parse_one(line, now)
    if whole.looks_like_task or whole.kind in ("food", "water", "sleep"):
        return [whole]
    segments: list[str] = []
    for part in _SEGMENT_RE.split(line):
        if not part or not part.strip():
            continue
        words = _SET_WORDS_RE.sub(" ", _Phrase(part).norm)
        if segments and not re.search(r"[^\W\d_]{2}", words):
            segments[-1] += " " + part.strip()  # "жим 60, 3х8"
        else:
            segments.append(part.strip())
    if len(segments) < 2:
        return [whole]
    parsed = [_parse_one(segment, now) for segment in segments]
    if parsed[0].kind != "workout" or sum(p.kind == "workout" for p in parsed) == 0:
        return [whole]
    result: list[ParsedEntry] = []
    for item in parsed:
        if item.kind == "unsorted":  # a remark: "жим 60 3х8, тяжело"
            result[-1] = replace(result[-1], raw=f"{result[-1].raw}, {item.raw}")
        else:
            result.append(item)
    return result


class RuleHealthParser:
    """Deterministic rules; Russian first, basic English."""

    async def parse(self, text: str, now: datetime) -> list[ParsedEntry]:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return [entry for line in lines for entry in _parse_line(line, now)]

    async def parse_as(self, kind: str, text: str, now: datetime) -> ParsedEntry:
        raw = text.strip()
        try:
            if kind == "sleep":
                found = _sleep(raw, now) or _sleep(f"спал {raw}", now)  # "23:30-7:10"
                if found is not None:
                    return replace(found, raw=raw)
                return ParsedEntry("sleep", raw, sleep="end", at=_plain("note", raw, now).at)
            if kind == "weight":
                found = _weight(raw, now, forced=True) or _plain("note", raw, now)
            elif kind == "water":
                found = _water(raw, now, forced=True)
            elif kind == "workout":
                found = _workout(raw, now, forced=True)
            elif kind == "activity":
                found = _activity(raw, now, forced=True)
            else:
                found = _plain(kind, raw, now)
        except _FutureTime:
            found = ParsedEntry(kind, raw, " ".join(raw.split()), glasses=1 if kind == "water" else None)
        assert found is not None  # forced parsing always yields a record
        return found
