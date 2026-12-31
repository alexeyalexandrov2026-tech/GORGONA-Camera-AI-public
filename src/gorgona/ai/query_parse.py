"""Turn what the owner types into the search box into filters and words to look for.

"red car in the driveway yesterday", "красная машина вчера вечером", "93TGCY". The event list can
filter by camera, type and time, and match words against what was written about each event. This
module does the translation - tables of words in English and Russian, no model, no network - and
reports what it understood, so the dashboard can show it and nobody has to guess why a search
found what it found.

What it searches is English: gorgona.ai.describe writes "a white car, plate 93TGCY". A Russian
word the tables do not know can never match
that, so rather than silently emptying the result it is set aside and reported as not
understood. Latin words and digits - a plate, "umbrella" - are looked for as they are.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from ..core.types import EventType
from .describe import ANIMALS, COLOUR_WORDS, VEHICLES


class _Camera(Protocol):
    id: str
    name: str


# -- colours: the word typed -> the names describe() writes; any one of them will do ---------
# Grey and silver are one colour to most people and two to colour_name().
_COLOURS_EN: dict[str, tuple[str, ...]] = {
    **{c: (c,) for c in COLOUR_WORDS},
    "grey": ("grey", "silver"), "gray": ("grey", "silver"), "silver": ("silver", "grey"),
    "violet": ("purple",), "pink": ("red", "purple"), "beige": ("brown",), "tan": ("brown",),
}
# A Russian adjective changes its ending with gender, number and case (красный, красная,
# красную...), so the stem is matched and must be followed by an adjective ending: "бел" finds
# "белая" but not "белка".
_COLOURS_RU: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("серебрист", ("silver", "grey")), ("красн", ("red",)), ("оранжев", ("orange",)),
    ("рыж", ("orange",)), ("желт", ("yellow",)), ("зелен", ("green",)), ("син", ("blue",)),
    ("голуб", ("blue",)), ("фиолетов", ("purple",)), ("сиренев", ("purple",)),
    ("розов", ("red", "purple")), ("коричнев", ("brown",)), ("бежев", ("brown",)),
    ("черн", ("black",)), ("бел", ("white",)), ("сер", ("grey", "silver")),
)
_ADJECTIVE_ENDING = re.compile(
    r"(ый|ий|ой|ая|яя|ое|ее|ую|юю|ые|ие|ых|их|ого|его|ому|ему|ым|им|ыми|ими)")

# -- what kind of thing: the word typed -> (event type, the detector's label or None) --------
# A general word ("vehicle", "машина") filters by type alone. A specific one also asks for the
# label, so "truck" does not find a car. "Car" counts as general: a pickup the detector calls a
# truck is still what someone asking for "the red car" means.
_PERSON = EventType.PERSON_DETECTED.value
_VEHICLE = EventType.VEHICLE_DETECTED.value
_ANIMAL = EventType.ANIMAL_DETECTED.value
_Kind = tuple[str, str | None]
_KINDS_EN: dict[str, _Kind] = {
    **{v: (_VEHICLE, v) for v in VEHICLES},
    **{a: (_ANIMAL, a) for a in ANIMALS},
    "car": (_VEHICLE, None), "vehicle": (_VEHICLE, None), "auto": (_VEHICLE, None),
    "van": (_VEHICLE, None), "suv": (_VEHICLE, None), "pickup": (_VEHICLE, None),
    "bike": (_VEHICLE, "bicycle"), "motorbike": (_VEHICLE, "motorcycle"),
    "scooter": (_VEHICLE, "motorcycle"),
    "person": (_PERSON, None), "persons": (_PERSON, None), "people": (_PERSON, None),
    "someone": (_PERSON, None), "somebody": (_PERSON, None), "anyone": (_PERSON, None),
    "anybody": (_PERSON, None), "man": (_PERSON, None), "men": (_PERSON, None),
    "woman": (_PERSON, None), "women": (_PERSON, None), "guy": (_PERSON, None),
    "human": (_PERSON, None), "kid": (_PERSON, None), "child": (_PERSON, None),
    "children": (_PERSON, None), "boy": (_PERSON, None), "girl": (_PERSON, None),
    "visitor": (_PERSON, None), "stranger": (_PERSON, None), "intruder": (_PERSON, None),
    "courier": (_PERSON, None), "mailman": (_PERSON, None), "postman": (_PERSON, None),
    "animal": (_ANIMAL, None), "pet": (_ANIMAL, None), "puppy": (_ANIMAL, "dog"),
    "kitten": (_ANIMAL, "cat"),
    # Not among the detector's classes - it calls them a cat, a dog or a bird - so these find
    # animals of any label.
    **{w: (_ANIMAL, None) for w in ("raccoon", "deer", "squirrel", "lizard", "iguana", "snake",
                                    "rabbit", "fox", "coyote", "possum", "opossum")},
}
_KINDS_RU_EXACT: dict[str, _Kind] = {
    **{w: (_ANIMAL, "dog") for w in ("пес", "пса", "псу", "псом", "псы", "псов")},
    **{w: (_ANIMAL, "cat") for w in ("кот", "кота", "коту", "котом", "коты", "котов")},
    **{w: (_ANIMAL, "horse") for w in ("конь", "коня", "коню", "конем", "кони")},
    **{w: (_PERSON, None) for w in ("дети", "детей", "детьми")},
    **{w: (_ANIMAL, None) for w in ("лиса", "лису", "лисы", "лисой", "змея", "змею", "змеи",
                                    "заяц", "зайца", "зайцы")},
}
_KINDS_RU_STEMS: tuple[tuple[str, _Kind], ...] = (
    ("грузовик", (_VEHICLE, "truck")), ("фургон", (_VEHICLE, None)), ("фур", (_VEHICLE, "truck")),
    ("автобус", (_VEHICLE, "bus")), ("мотоцикл", (_VEHICLE, "motorcycle")),
    ("мопед", (_VEHICLE, "motorcycle")), ("скутер", (_VEHICLE, "motorcycle")),
    ("велосипед", (_VEHICLE, "bicycle")), ("велик", (_VEHICLE, "bicycle")),
    ("машин", (_VEHICLE, None)), ("автомобил", (_VEHICLE, None)), ("тачк", (_VEHICLE, None)),
    ("джип", (_VEHICLE, None)), ("пикап", (_VEHICLE, None)), ("транспорт", (_VEHICLE, None)),
    ("авто", (_VEHICLE, None)),
    ("человек", (_PERSON, None)), ("люд", (_PERSON, None)), ("мужчин", (_PERSON, None)),
    ("женщин", (_PERSON, None)), ("парн", (_PERSON, None)), ("парен", (_PERSON, None)),
    ("девушк", (_PERSON, None)), ("девочк", (_PERSON, None)), ("мальчик", (_PERSON, None)),
    ("ребен", (_PERSON, None)), ("курьер", (_PERSON, None)), ("почтальон", (_PERSON, None)),
    ("гост", (_PERSON, None)), ("незнаком", (_PERSON, None)), ("посторонн", (_PERSON, None)),
    ("собак", (_ANIMAL, "dog")), ("щен", (_ANIMAL, "dog")), ("кошк", (_ANIMAL, "cat")),
    ("котик", (_ANIMAL, "cat")), ("котен", (_ANIMAL, "cat")), ("птиц", (_ANIMAL, "bird")),
    ("ворон", (_ANIMAL, "bird")), ("лошад", (_ANIMAL, "horse")), ("коров", (_ANIMAL, "cow")),
    ("медвед", (_ANIMAL, "bear")), ("енот", (_ANIMAL, None)), ("олен", (_ANIMAL, None)),
    ("живот", (_ANIMAL, None)), ("звер", (_ANIMAL, None)), ("питом", (_ANIMAL, None)),
    ("белк", (_ANIMAL, None)), ("ящериц", (_ANIMAL, None)), ("игуан", (_ANIMAL, None)),
    ("кролик", (_ANIMAL, None)), ("койот", (_ANIMAL, None)), ("опоссум", (_ANIMAL, None)),
)
# "Who came?" means a person - unless the question names something else.
_WHO = frozenset({"who", "кто", "кого", "кому"})

# -- places: an English word in a camera's name -> Russian words for it --------------------
_PLACES_RU: dict[str, tuple[str, ...]] = {
    "driveway": ("подъезд", "въезд", "дорожк"), "drive": ("подъезд", "въезд"),
    "garden": ("сад", "огород"), "deck": ("террас", "веранд", "палуб"),
    "patio": ("террас", "патио"), "pool": ("бассейн",), "back": ("задн",),
    "side": ("боков",), "front": ("передн", "фасад", "парадн"), "gate": ("ворот", "калитк"),
    "porch": ("крыльц",), "garage": ("гараж",), "street": ("улиц",), "entrance": ("вход",),
    "door": ("двер",), "parking": ("парковк", "стоянк"), "road": ("дорог",),
}

# -- time --------------------------------------------------------------------------------
_WEEKDAYS: dict[str, int] = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5,
    "sunday": 6, "среда": 2, "среду": 2, "среде": 2,
}
_WEEKDAY_STEMS_RU = (("понедельник", 0), ("вторник", 1), ("четверг", 3), ("пятниц", 4),
                     ("суббот", 5), ("воскресен", 6))
_DAYS_BACK = {"today": 0, "сегодня": 0, "yesterday": 1, "вчера": 1, "позавчера": 2}
_PARTS = {
    "morning": "morning", "утром": "morning", "утро": "morning", "утра": "morning",
    "afternoon": "afternoon", "днем": "afternoon",
    "evening": "evening", "вечером": "evening", "вечер": "evening", "вечера": "evening",
    "night": "night", "tonight": "night", "overnight": "night", "midnight": "night",
    "ночью": "night", "ночь": "night", "ночи": "night",
}
# (from hour, to hour) on the day in question; night runs past midnight into the next morning.
_PART_HOURS = {"morning": (5, 12), "afternoon": (12, 17), "evening": (17, 24),
               "night": (19, 31)}
_UNIT_HOURS = {"minute": 1 / 60, "hour": 1, "day": 24, "week": 24 * 7, "month": 24 * 30}
_ROLLING = (
    # "last 3 hours", "past 2 days"
    (re.compile(r"\b(?:in the |over the )?(?:last|past|previous)\s+(\d{1,3})\s+"
                r"(minute|hour|day|week|month)s?\b"), None),
    # "3 hours ago" - read as "since then"
    (re.compile(r"\b(\d{1,3})\s+(minute|hour|day|week|month)s?\s+ago\b"), None),
    # "last hour", "this week", "past month"
    (re.compile(r"\b(?:last|past|previous|this)\s+(hour|day|week|month)\b"), 1),
    # "за 3 часа", "за последние 2 дня", "5 минут"
    (re.compile(r"(?:\bза\s+)?(?:\bпоследн\w*\s+)?\b(\d{1,3})\s+"
                r"(минут|час|дн|день|сут|недел|месяц)\w*"), None),
    # "за час", "за последний час", "за сутки", "за день"
    (re.compile(r"(?:\bза|\bпоследн\w*)\s+(час|сут|день|недел|месяц)\w*"), 1),
    # "на этой неделе", "на прошлой неделе", "в этом месяце"
    (re.compile(r"(?:\b(?:эт\w*|прошл\w*|текущ\w*|последн\w*|за|на|в)\s+)?\b(недел|месяц)\w*"),
     1),
)
_RU_UNITS = {"минут": "minute", "час": "hour", "дн": "day", "день": "day", "сут": "day",
             "недел": "week", "месяц": "month"}

# -- words that carry no meaning here -----------------------------------------------------
_STOP = frozenset("""
a an the in on at of to for from by near with and or show me find search list give get when where
what was were is are be been there any all some every events event camera cameras cam please did
does do see seen saw detected came come appeared like that this last past ago i my our it its one
something anything alert alerts video clip photo picture recording happened around outside inside
dark light bright recent recently time minute minutes hour hours day days week weeks month
months
в во на у и или по с со к ко о об от до из за для при около возле рядом над под перед покажи
показать найди найти поиск когда где что то был была было были есть все всё весь какой какая какие
какое это эта этот этой эти мне мой моя мои наш наша пожалуйста камера камеры камере камеру камер
события событие событий видео запись записи фото приходил приходила приходили приезжал приезжала
приезжали заходил заходила появился появилась появлялся появлялась видел видели видно проходил
проходила стоял стояла стояли последний последние последнюю прошлой прошлый прошлом прошлую этом
ли же бы не ну там тут здесь сейчас назад темный темная темное темные темно светлый светлая светлое
светлые светло яркий минута минуты минут час часа часов день дня дней сутки суток неделя неделю
недели месяц месяца
""".split())

_TOKEN = re.compile(r"[0-9a-zа-я]+")
_CYRILLIC = re.compile(r"[а-я]")


@dataclass(slots=True)
class ParsedQuery:
    """What a search asked for, as filters and groups of words, and what it could not use."""

    camera_id: str | None = None
    camera_name: str | None = None
    type: str | None = None
    label: str | None = None
    colours: list[str] = field(default_factory=list)
    since_ms: int | None = None
    until_ms: int | None = None
    period: str | None = None
    words: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    _colour_groups: list[tuple[str, ...]] = field(default_factory=list)

    @property
    def terms(self) -> list[tuple[str, ...]]:
        """Groups of alternatives, every group of which must match (EventStore.search)."""
        groups = list(self._colour_groups)
        if self.label:
            groups.append((self.label,))
        groups += [(w,) for w in self.words]
        return groups

    def to_dict(self) -> dict[str, Any]:
        return {"camera_id": self.camera_id, "camera": self.camera_name, "type": self.type,
                "label": self.label, "colours": list(self.colours), "since_ms": self.since_ms,
                "until_ms": self.until_ms, "period": self.period, "words": list(self.words),
                "ignored": list(self.ignored)}


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _russian_colour(word: str) -> tuple[str, ...] | None:
    for stem, names in _COLOURS_RU:
        if word.startswith(stem) and _ADJECTIVE_ENDING.fullmatch(word[len(stem):]):
            return names
    return None


def _kind(word: str) -> _Kind | None:
    if word in _KINDS_EN:
        return _KINDS_EN[word]
    for suffix in ("es", "s"):  # cars, buses
        if word.endswith(suffix) and word[: -len(suffix)] in _KINDS_EN:
            return _KINDS_EN[word[: -len(suffix)]]
    if word in _KINDS_RU_EXACT:
        return _KINDS_RU_EXACT[word]
    for stem, kind in _KINDS_RU_STEMS:
        if word.startswith(stem):
            return kind
    return None


def _weekday(word: str) -> int | None:
    if word in _WEEKDAYS:
        return _WEEKDAYS[word]
    for stem, day in _WEEKDAY_STEMS_RU:
        if word.startswith(stem):
            return day
    return None


def _cameras_for(word: str, cameras: Sequence[_Camera]) -> list[_Camera]:
    found = []
    for cam in cameras:
        text = f"{cam.id} {cam.name}".lower()
        own = set(_TOKEN.findall(text))
        if _CYRILLIC.search(word):
            stems = [s for key, group in _PLACES_RU.items() if key in text for s in group]
            if any(word.startswith(s) for s in stems):
                found.append(cam)
        elif len(word) >= 3 and (word in own or (len(word) >= 4 and word in text)):
            found.append(cam)
    return found


def _rolling(text: str, now: datetime) -> tuple[str, datetime | None, str | None]:
    """Take a rolling window ("last 3 hours", "за неделю") out of the text, if there is one."""
    for pattern, fixed in _ROLLING:
        match = pattern.search(text)
        if not match:
            continue
        if fixed is None:
            count, unit = int(match.group(1)), match.group(2)
        else:
            count, unit = fixed, match.group(1)
        unit = _RU_UNITS.get(unit, unit)
        if unit not in _UNIT_HOURS or count <= 0:
            continue
        since = now - timedelta(hours=_UNIT_HOURS[unit] * count)
        return text[: match.start()] + " " + text[match.end():], since, match.group(0).strip()
    return text, None, None


def parse_query(raw: str, cameras: Sequence[_Camera], *,
                now: datetime | None = None) -> ParsedQuery:
    """Read a search the way a person meant it; see the module docstring."""
    now = now or datetime.now()
    result = ParsedQuery()
    text = (raw or "").lower().replace("ё", "е")[:200]
    text, rolling_since, rolling_words = _rolling(text, now)

    days_back: int | None = None
    weekday: int | None = None
    part: str | None = None
    when_words: list[str] = []
    who = False
    for word in _TOKEN.findall(text):
        if word in _DAYS_BACK:
            days_back = _DAYS_BACK[word]
            when_words.append(word)
            continue
        if (day := _weekday(word)) is not None:
            weekday = day
            when_words.append(word)
            continue
        if word in _PARTS:
            part = _PARTS[word]
            when_words.append(word)
            continue
        names = _COLOURS_EN.get(word) or _russian_colour(word)
        if names:
            if names not in result._colour_groups:
                result._colour_groups.append(names)
                result.colours.append(names[0])
            continue
        if (kind := _kind(word)) is not None:
            if result.type is None:
                result.type, result.label = kind
            continue
        if word in _WHO:
            who = True
            continue
        if word in _STOP:  # before cameras: "the" must never find "The Deck"
            continue
        matches = _cameras_for(word, cameras)
        if len(matches) == 1:
            if result.camera_id is None:
                result.camera_id, result.camera_name = matches[0].id, matches[0].name
            elif matches[0].id != result.camera_id:
                result.ignored.append(word)  # a second camera: one filter can hold only one
            continue  # "подъездной дорожке" is one place in two words
        if _CYRILLIC.search(word):
            result.ignored.append(word)
        elif len(word) >= 2:
            result.words.append(word)
    if who and result.type is None:
        result.type = _PERSON

    if rolling_since is not None:
        result.since_ms, result.until_ms = _ms(rolling_since), _ms(now)
        result.period = rolling_words
    elif days_back is not None or weekday is not None or part is not None:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if weekday is not None:
            date_start = midnight - timedelta(days=(now.weekday() - weekday) % 7)
        else:
            date_start = midnight - timedelta(days=days_back or 0)
        if part == "night" and (days_back in (None, 0)) and weekday is None:
            # "Tonight" before noon is the night just gone.
            date_start = midnight - timedelta(days=1 if now.hour < 12 else 0)
        start_hour, end_hour = _PART_HOURS.get(part, (0, 24)) if part else (0, 24)
        since = date_start + timedelta(hours=start_hour)
        until = min(date_start + timedelta(hours=end_hour), now)
        result.since_ms, result.until_ms = _ms(since), _ms(max(until, since))
        result.period = " ".join(when_words)
    return result
