"""The search box: what the owner types, in English or Russian, read as filters and words.

The owner types the way people talk - "красная машина вчера вечером", "who was in the garden last
night", a plate. These tests pin what each phrasing is understood as, and - as much as that -
what is deliberately not understood, because a word that silently empties a search is worse
than one reported as unknown.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from gorgona.ai.query_parse import parse_query

# Tuesday 22 September 2026, half past ten in the morning.
NOW = datetime(2026, 9, 22, 10, 30)
CAMERAS = [
    SimpleNamespace(id="backyard", name="Backyard (pool)"),
    SimpleNamespace(id="sideyard", name="Sideyard"),
    SimpleNamespace(id="driveway", name="Driveway"),
    SimpleNamespace(id="deck", name="The Deck"),
    SimpleNamespace(id="garden", name="Garden"),
]


def parse(text: str):  # type: ignore[no-untyped-def]
    return parse_query(text, CAMERAS, now=NOW)


def at(day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(2026, 9, day, hour, minute).timestamp() * 1000)


# -- what kind of thing ---------------------------------------------------------------------
@pytest.mark.parametrize(("text", "type_", "label"), [
    ("car", "vehicle_detected", None),
    ("cars", "vehicle_detected", None),
    ("truck", "vehicle_detected", "truck"),
    ("buses", "vehicle_detected", "bus"),
    ("person", "person_detected", None),
    ("people", "person_detected", None),
    ("dog", "animal_detected", "dog"),
    ("squirrel", "animal_detected", None),
    ("машина", "vehicle_detected", None),
    ("машину", "vehicle_detected", None),
    ("грузовик", "vehicle_detected", "truck"),
    ("человек", "person_detected", None),
    ("люди", "person_detected", None),
    ("собака", "animal_detected", "dog"),
    ("кота", "animal_detected", "cat"),
    ("белка", "animal_detected", None),
])
def test_kinds_of_thing_in_both_languages(text: str, type_: str, label: str | None) -> None:
    parsed = parse(text)
    assert (parsed.type, parsed.label) == (type_, label)


def test_a_general_word_does_not_ask_for_one_label() -> None:
    """A pickup the detector calls a truck is still "the car" to the owner."""
    assert parse("car").terms == []
    assert parse("truck").terms == [("truck",)]


def test_who_means_a_person_unless_something_else_is_named() -> None:
    assert parse("who came").type == "person_detected"
    assert parse("кто приходил").type == "person_detected"
    assert parse("who parked the truck").type == "vehicle_detected"


def test_which_is_not_a_cat() -> None:
    """"кот" is a cat, "который" is not - whole words, not prefixes."""
    assert parse("который").type is None


# -- colours --------------------------------------------------------------------------------
@pytest.mark.parametrize(("text", "group"), [
    ("red", ("red",)),
    ("красная", ("red",)),
    ("красную", ("red",)),
    ("белый", ("white",)),
    ("черная", ("black",)),
    ("синий", ("blue",)),
    ("gray", ("grey", "silver")),
    ("серый", ("grey", "silver")),
    ("серебристая", ("silver", "grey")),
])
def test_colours_in_both_languages(text: str, group: tuple[str, ...]) -> None:
    assert parse(text).terms == [group]


def test_a_squirrel_is_not_white() -> None:
    """"бел" starts both "белый" and "белка"; only an adjective ending makes it a colour."""
    parsed = parse("белка")
    assert parsed.colours == []
    assert parsed.type == "animal_detected"


# -- cameras --------------------------------------------------------------------------------
def test_a_camera_by_its_name_or_its_russian_name() -> None:
    assert parse("in the driveway").camera_id == "driveway"
    assert parse("pool").camera_id == "backyard"
    assert parse("в саду").camera_id == "garden"
    assert parse("на террасе").camera_id == "deck"
    assert parse("у бассейна").camera_id == "backyard"


def test_a_place_said_in_two_words_is_one_place() -> None:
    parsed = parse("на подъездной дорожке")
    assert parsed.camera_id == "driveway"
    assert parsed.ignored == []


def test_a_stop_word_is_never_a_camera() -> None:
    """The deck is called "The Deck"; "the" must not select it."""
    assert parse("the car").camera_id is None


def test_a_word_two_cameras_share_is_searched_for_instead() -> None:
    """"yard" is in backyard and sideyard: no filter, but the word still finds both."""
    parsed = parse("yard")
    assert parsed.camera_id is None
    assert parsed.words == ["yard"]


def test_only_one_camera_fits_a_filter_the_second_is_reported() -> None:
    parsed = parse("driveway or garden")
    assert parsed.camera_id == "driveway"
    assert parsed.ignored == ["garden"]


# -- time -----------------------------------------------------------------------------------
@pytest.mark.parametrize(("text", "since", "until"), [
    ("today", at(22, 0), at(22, 10, 30)),
    ("yesterday", at(21, 0), at(22, 0)),
    ("вчера", at(21, 0), at(22, 0)),
    ("позавчера", at(20, 0), at(21, 0)),
    ("this morning", at(22, 5), at(22, 10, 30)),
    ("утром", at(22, 5), at(22, 10, 30)),
    ("вчера вечером", at(21, 17), at(22, 0)),
    ("yesterday afternoon", at(21, 12), at(21, 17)),
    ("last night", at(21, 19), at(22, 7)),
    ("ночью", at(21, 19), at(22, 7)),
    ("monday", at(21, 0), at(22, 0)),
    ("в понедельник", at(21, 0), at(22, 0)),
    ("в среду", at(16, 0), at(17, 0)),
    ("last 3 hours", at(22, 7, 30), at(22, 10, 30)),
    ("за 3 часа", at(22, 7, 30), at(22, 10, 30)),
    ("за последние 2 дня", at(20, 10, 30), at(22, 10, 30)),
    ("за час", at(22, 9, 30), at(22, 10, 30)),
    ("last week", at(15, 10, 30), at(22, 10, 30)),
    ("на прошлой неделе", at(15, 10, 30), at(22, 10, 30)),
    ("2 hours ago", at(22, 8, 30), at(22, 10, 30)),
])
def test_when(text: str, since: int, until: int) -> None:
    parsed = parse(text)
    assert (parsed.since_ms, parsed.until_ms) == (since, until), parsed.period
    assert parsed.words == [] and parsed.ignored == []


def test_tonight_asked_in_the_evening_is_the_night_now_beginning() -> None:
    parsed = parse_query("tonight", CAMERAS, now=datetime(2026, 9, 22, 21, 0))
    assert parsed.since_ms == at(22, 19)
    assert parsed.until_ms == at(22, 21)  # not past the moment of asking


def test_no_time_words_means_no_time_filter() -> None:
    parsed = parse("red car")
    assert parsed.since_ms is None and parsed.until_ms is None


# -- everything together, and the leftovers ---------------------------------------------------
def test_a_whole_english_question() -> None:
    parsed = parse("show me the red car in the driveway yesterday")
    assert parsed.camera_id == "driveway"
    assert parsed.type == "vehicle_detected"
    assert parsed.terms == [("red",)]
    assert (parsed.since_ms, parsed.until_ms) == (at(21, 0), at(22, 0))
    assert parsed.words == [] and parsed.ignored == []


def test_a_whole_russian_question() -> None:
    parsed = parse("серебристый грузовик на подъездной дорожке за 3 часа")
    assert parsed.camera_id == "driveway"
    assert (parsed.type, parsed.label) == ("vehicle_detected", "truck")
    assert parsed.terms == [("silver", "grey"), ("truck",)]
    assert parsed.since_ms == at(22, 7, 30)
    assert parsed.ignored == []


def test_a_plate_is_searched_for_as_it_is() -> None:
    parsed = parse("93TGCY")
    assert parsed.words == ["93tgcy"]
    assert parsed.terms == [("93tgcy",)]


def test_unknown_english_words_are_searched_unknown_russian_ones_reported() -> None:
    """Descriptions are English: "umbrella" can match them, "зонтик" never could."""
    english = parse("person with an umbrella")
    assert english.words == ["umbrella"]
    russian = parse("человек с зонтиком")
    assert russian.words == []
    assert russian.ignored == ["зонтиком"]


def test_an_empty_search_asks_for_nothing() -> None:
    parsed = parse("   ")
    assert parsed.to_dict() == {
        "camera_id": None, "camera": None, "type": None, "label": None, "colours": [],
        "since_ms": None, "until_ms": None, "period": None, "words": [], "ignored": [],
    }


def test_the_parse_is_reported_for_the_dashboard() -> None:
    reported = parse("красная машина вчера вечером").to_dict()
    assert reported["type"] == "vehicle_detected"
    assert reported["colours"] == ["red"]
    assert reported["period"] == "вчера вечером"
    assert reported["since_ms"] == at(21, 17)
