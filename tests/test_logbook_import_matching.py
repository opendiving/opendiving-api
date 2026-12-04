"""An import matches what the logbook already holds by what a record says, not by its identifier.

Another account's export, or another instance's, carries identifiers that mean nothing here, so
every record of it is created under a new one - and without these rules the same document
imported twice would be two of everything. A certification, a course and a service record are
recognised by their description; a dive nothing else placed, by its time; and a dive that lands
on one the logbook has, by any of these or by its recordings, fills what that dive left empty.

Postgres-backed: what is matched is decided against real rows, deleted ones among them.
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from uuid6 import uuid7

from src.app.models.certification import Certification
from src.app.models.course import Course
from src.app.models.dive import Dive
from src.app.models.dive_dive_site import DiveDiveSite
from src.app.models.dive_mixture import DiveMixture
from src.app.models.dive_person import DivePerson
from src.app.models.dive_recording import DiveRecording
from src.app.models.gear_item import GearItem
from src.app.models.gear_service_record import GearServiceRecord
from src.app.schemas.logbook_import import ImportDiveOutcome, ImportNoteCode
from tests.conftest import db_available
from tests.helpers.generators import create_dive_recording, create_dive_site, create_user
from tests.test_logbook_import import _apply, _codes, _counts, _review
from tests.test_logbook_import_batch import _import

pytestmark = pytest.mark.skipif(not db_available(), reason="Postgres is not reachable")

START = datetime(2026, 9, 8, 12, 17, 38, tzinfo=UTC)


def _document(**collections: list[dict[str, Any]]) -> bytes:
    """A DiveJSON document of these collections, each record under a fresh identifier unless it
    names one."""
    body: dict[str, Any] = {"format": "divejson", "version": "1.0", "exported_at": "2026-09-09T10:00:00+00:00"}
    for name, records in collections.items():
        body[name] = [{"uuid": str(uuid7()), **record} for record in records]
    return json.dumps(body).encode()


async def _rows(db: AsyncSession, model: Any, user: Any) -> list[Any]:
    return list((await db.execute(select(model).where(model.user_id == user.id).order_by(model.id))).scalars())


def _linked_note(plan: Any) -> list[str]:
    return [note.message for note in plan.notes if note.code is ImportNoteCode.RECORD_LINKED]


# ----------------------------------------------------------- certifications


def _card(db: Session, user: Any, **members: Any) -> Certification:
    card = Certification(
        user_id=user.id,
        agency=members.pop("agency", "padi"),
        name=members.pop("name", "Advanced Open Water Diver"),
        notes="",
        **members,
    )
    db.add(card)
    db.commit()
    return card


class TestACertificationByWhatItSays:
    @pytest.mark.asyncio
    async def test_the_card_the_logbook_has_is_linked_and_nothing_is_written(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        card = _card(db, user, certified_on=date(2020, 5, 1))
        document = _document(
            certifications=[
                {
                    "agency": "padi",
                    "name": "  advanced open water DIVER ",
                    "certified_on": "2020-05-01",
                    "number": "12345",
                    "notes": "From the other logbook.",
                }
            ]
        )

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["certifications"] == (0, 1, 0, 0)
        assert _linked_note(plan) == [
            "Your logbook already has this certification, so this record was linked to it rather than added again."
        ]
        [stored] = await _rows(async_db, Certification, user)
        assert stored.id == card.id
        # A member the stored card leaves out contradicts nothing, and a link writes nothing.
        assert (stored.certification_number, stored.notes) == (None, "")

    @pytest.mark.parametrize(
        "member",
        [
            {"certified_on": "2024-05-01"},
            {"expires_on": "2027-01-01"},
            {"number": "99999"},
            {"agency": "ssi"},
            {"name": "Rescue Diver"},
        ],
        ids=["renewed", "another expiry", "another number", "another agency", "another name"],
    )
    @pytest.mark.asyncio
    async def test_a_card_stated_differently_is_a_card_of_its_own(
        self, db: Session, async_db: AsyncSession, member: dict[str, str]
    ) -> None:
        """A renewed card is two cards: the table keeps no unique rule, and the import adds the
        second beside the first."""
        user = create_user(db)
        _card(db, user, certified_on=date(2020, 5, 1), expires_on=date(2025, 1, 1), certification_number="12345")
        record = {
            "agency": "padi",
            "name": "Advanced Open Water Diver",
            "certified_on": "2020-05-01",
            "expires_on": "2025-01-01",
            "number": "12345",
            **member,
        }

        plan = await _apply(async_db, user.id, _document(certifications=[record]))

        assert _counts(plan)["certifications"] == (1, 0, 0, 0)
        assert len(await _rows(async_db, Certification, user)) == 2

    @pytest.mark.asyncio
    async def test_another_agencys_own_name_is_compared_too(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)
        _card(db, user, agency="other", agency_other="Scuba Schools of the Pacific")

        same = await _review(
            async_db,
            user.id,
            _document(
                certifications=[
                    {
                        "agency": "other",
                        "agency_other": "scuba schools of the pacific ",
                        "name": "Advanced Open Water Diver",
                    }
                ]
            ),
        )
        other = await _review(
            async_db,
            user.id,
            _document(
                certifications=[
                    {"agency": "other", "agency_other": "Pacific Divers", "name": "Advanced Open Water Diver"}
                ]
            ),
        )

        assert _counts(same)["certifications"] == (0, 1, 0, 0)
        assert _counts(other)["certifications"] == (1, 0, 0, 0)

    @pytest.mark.asyncio
    async def test_of_two_alike_the_one_agreeing_on_more_and_then_the_first_is_taken(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        _card(db, user)
        dated = _card(db, user, certified_on=date(2020, 5, 1))
        undated_later = _card(db, user)

        more = await _review(
            async_db,
            user.id,
            _document(
                certifications=[{"agency": "padi", "name": "Advanced Open Water Diver", "certified_on": "2020-05-01"}]
            ),
        )
        first = await _review(
            async_db, user.id, _document(certifications=[{"agency": "padi", "name": "Advanced Open Water Diver"}])
        )

        assert [record.row_id for record in more.records["certifications"].values()] == [dated.id]
        [taken] = [record.row_id for record in first.records["certifications"].values()]
        assert taken not in (dated.id, undated_later.id)

    @pytest.mark.parametrize("named_first", [True, False], ids=["named first", "named second"])
    @pytest.mark.asyncio
    async def test_a_card_the_document_names_by_its_identifier_is_no_other_records(
        self, db: Session, async_db: AsyncSession, named_first: bool
    ) -> None:
        user = create_user(db)
        card = _card(db, user)
        named = {"uuid": str(card.uuid), "agency": "padi", "name": "Advanced Open Water Diver"}
        alike = {"agency": "padi", "name": "Advanced Open Water Diver"}

        plan = await _review(
            async_db, user.id, _document(certifications=[named, alike] if named_first else [alike, named])
        )

        assert _counts(plan)["certifications"] == (1, 1, 0, 0)

    @pytest.mark.asyncio
    async def test_a_stored_card_takes_one_record_of_a_document_and_two_alike_there_stay_two(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        card = _card(db, user)
        alike = {"agency": "padi", "name": "Advanced Open Water Diver"}

        plan = await _apply(async_db, user.id, _document(certifications=[alike, alike]))
        fresh = create_user(db)
        into_none = await _apply(async_db, fresh.id, _document(certifications=[alike, alike]))

        assert _counts(plan)["certifications"] == (1, 1, 0, 0)
        assert [row.id for row in await _rows(async_db, Certification, user)][0] == card.id
        assert _counts(into_none)["certifications"] == (2, 0, 0, 0)


# ----------------------------------------------------------------- courses


def _course(db: Session, user: Any, **members: Any) -> Course:
    course = Course(
        user_id=user.id,
        name=members.pop("name", "Advanced Nitrox"),
        status=members.pop("status", "completed"),
        notes="",
        **members,
    )
    db.add(course)
    db.commit()
    return course


class TestACourseByWhatItSays:
    @pytest.mark.asyncio
    async def test_the_course_the_logbook_has_is_linked(self, db: Session, async_db: AsyncSession) -> None:
        """Both agencies absent count as equal, and a date one side leaves out contradicts nothing."""
        user = create_user(db)
        course = _course(db, user, start_date=date(2026, 3, 2))
        document = _document(courses=[{"name": "advanced nitrox", "status": "completed", "ends_on": "2026-03-04"}])

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["courses"] == (0, 1, 0, 0)
        [stored] = await _rows(async_db, Course, user)
        assert (stored.id, stored.end_date) == (course.id, None)

    @pytest.mark.asyncio
    async def test_a_course_failed_and_one_passed_under_one_name_stay_two(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        _course(db, user, status="not_passed", agency="tdi")

        plan = await _apply(
            async_db, user.id, _document(courses=[{"name": "Advanced Nitrox", "agency": "tdi", "status": "completed"}])
        )

        assert _counts(plan)["courses"] == (1, 0, 0, 0)
        assert len(await _rows(async_db, Course, user)) == 2

    @pytest.mark.parametrize(
        "member",
        [{"agency": "tdi"}, {"starts_on": "2026-04-01"}],
        ids=["an agency against none", "another start"],
    )
    @pytest.mark.asyncio
    async def test_a_course_stated_differently_is_a_course_of_its_own(
        self, db: Session, async_db: AsyncSession, member: dict[str, str]
    ) -> None:
        user = create_user(db)
        _course(db, user, start_date=date(2026, 3, 2))

        plan = await _review(
            async_db, user.id, _document(courses=[{"name": "Advanced Nitrox", "status": "completed", **member}])
        )

        assert _counts(plan)["courses"] == (1, 0, 0, 0)


# ---------------------------------------------------------- service records


def _gear_with_a_service(db: Session, user: Any, **members: Any) -> tuple[GearItem, GearServiceRecord]:
    item = GearItem(user_id=user.id, name="MK25", brand="Scubapro", type="regulator", notes="")
    db.add(item)
    db.commit()
    record = GearServiceRecord(
        user_id=user.id,
        gear_item_id=item.id,
        kind=members.pop("kind", "service"),
        serviced_on=members.pop("serviced_on", date(2026, 2, 1)),
        dive_count_at_service=40,
        notes="",
        **members,
    )
    db.add(record)
    db.commit()
    return item, record


def _service_document(service: dict[str, Any] | None = None, *, gear: dict[str, Any] | None = None) -> bytes:
    gear_uuid = str(uuid7())
    item = {"uuid": gear_uuid, "name": "MK25", "brand": "Scubapro", **(gear or {})}
    record = {"gear_uuid": gear_uuid, "type": "service", "serviced_on": "2026-02-01", "dive_count_at_service": 40}
    return _document(gear=[item], gear_service_records=[{**record, **(service or {})}])


class TestAServiceRecordByWhatItSays:
    @pytest.mark.asyncio
    async def test_the_service_on_the_item_the_logbook_has_is_linked(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)
        _, record = _gear_with_a_service(db, user, label="First stage")

        plan = await _apply(async_db, user.id, _service_document({"label": " first STAGE"}))

        assert _counts(plan)["gear_service_records"] == (0, 1, 0, 0)
        assert [row.id for row in await _rows(async_db, GearServiceRecord, user)] == [record.id]

    @pytest.mark.parametrize(
        "service",
        [{"type": "visual_inspection"}, {"serviced_on": "2026-02-02"}, {"label": "Second stage"}],
        ids=["another kind", "another day", "another label"],
    )
    @pytest.mark.asyncio
    async def test_a_service_stated_differently_is_a_record_of_its_own(
        self, db: Session, async_db: AsyncSession, service: dict[str, str]
    ) -> None:
        user = create_user(db)
        _gear_with_a_service(db, user, label="First stage")

        plan = await _apply(async_db, user.id, _service_document(service))

        assert _counts(plan)["gear_service_records"] == (1, 0, 0, 0)
        assert len(await _rows(async_db, GearServiceRecord, user)) == 2

    @pytest.mark.asyncio
    async def test_a_service_on_an_item_the_import_creates_is_never_the_logbooks(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        _gear_with_a_service(db, user)

        plan = await _review(async_db, user.id, _service_document(gear={"name": "Mk17"}))

        assert _counts(plan)["gear_service_records"] == (1, 0, 0, 0)


# -------------------------------------------------------------- dives, by time


def _stored_dive(
    db: Session,
    user: Any,
    *,
    start: datetime = START,
    offset: int | None = 180,
    date_only: bool = False,
    **members: Any,
) -> Dive:
    dive = Dive(
        user_id=user.id,
        dive_number=members.pop("dive_number", 7),
        start_time=start,
        submerged_time=members.pop("submerged_time", 3000),
        notes=members.pop("notes", ""),
        **members,
    )
    db.add(dive)
    db.commit()
    # Written apart from the insert, whose defaults would take an explicit `None` for `0`.
    db.execute(update(Dive).where(Dive.id == dive.id).values(utc_offset_minutes=offset, start_date_only=date_only))
    db.commit()
    db.refresh(dive)
    return dive


def _recorded(db: Session, user: Any, dive: Dive, *, ordinal: int = 0) -> Any:
    recording = create_dive_recording(db, user, dive, ordinal=ordinal)
    recording.start_time, recording.utc_offset_minutes = dive.start_time, dive.utc_offset_minutes
    recording.duration, recording.max_depth = dive.submerged_time, 19.0
    recording.device_brand, recording.device_serial = "Suunto", "253810000400"
    db.commit()
    return recording


def _dive(**members: Any) -> dict[str, Any]:
    return {"started_at": "2026-09-08T15:17:38+03:00", "submerged_time": 3000, **members}


# Another computer's record of fifty minutes.
PERDIX: dict[str, Any] = {
    "device": {"brand": "Shearwater Research, Inc", "model": "Perdix 3", "serial": "D9772626"},
    "started_at": "2026-09-08T15:17:38+03:00",
    "profile": {"duration": 3_000_000, "depth": {"times": [0, 1_500_000, 3_000_000], "values": [0, 1900, 0]}},
}
# The same, reading temperatures too: a profile a bottom temperature can be worked out from.
WARMED = PERDIX | {
    "profile": {
        **PERDIX["profile"],
        "temperature": {"times": [0, 1_500_000, 3_000_000], "values": [2620, 2140, 2300]},
    }
}


async def _dives(db: AsyncSession, user: Any) -> list[Dive]:
    rows = await db.execute(select(Dive).where(Dive.user_id == user.id).order_by(Dive.start_time, Dive.id))
    return list(rows.scalars())


class TestADiveByItsTime:
    @pytest.mark.asyncio
    async def test_a_document_dive_with_no_recording_fills_the_dive_it_overlaps(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The logbook entry of a dive the computer already gave the logbook: one dive, now
        with the entry's notes, site and buddy."""
        user = create_user(db)
        stored = _stored_dive(db, user)
        _recorded(db, user, stored)
        site, person = str(uuid7()), str(uuid7())
        document = _document(
            sites=[{"uuid": site, "name": "Ras Mohammed"}],
            people=[{"uuid": person, "name": "Mira"}],
            dives=[
                _dive(
                    started_at="2026-09-08T15:20:00+03:00",
                    notes="Napoleon at the drop-off.",
                    site_uuids=[site],
                    people=[{"person_uuid": person, "role": "buddy"}],
                )
            ],
        )

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        assert _linked_note(plan) == [
            "Your logbook already has dive 7 at this time, so this one was not added again. That dive kept everything "
            "it already recorded and took what it left empty from this one."
        ]
        [dive] = await _dives(async_db, user)
        assert (dive.id, dive.notes) == (stored.id, "Napoleon at the drop-off.")
        assert await async_db.scalar(select(DiveDiveSite.dive_site_id).where(DiveDiveSite.dive_id == dive.id))
        assert await async_db.scalar(select(DivePerson.person_id).where(DivePerson.dive_id == dive.id))

    @pytest.mark.asyncio
    async def test_a_computers_recording_lands_on_a_dive_logged_by_hand(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The dive typed in the form, then downloaded: the recording joins it, shown by default,
        and the dive keeps the time, the dive time, the number and the note that were typed."""
        user = create_user(db)
        typed = _stored_dive(db, user, start=START + timedelta(minutes=2), submerged_time=3000, notes="Typed.")

        plan = await _apply(
            async_db, user.id, _document(dives=[_dive(recordings=[WARMED], notes="From the computer.")])
        )

        assert _counts(plan)["dives"] == (0, 0, 0, 1)
        [dive] = await _dives(async_db, user)
        assert (dive.id, dive.start_time, dive.submerged_time, dive.dive_number, dive.notes) == (
            typed.id,
            START + timedelta(minutes=2),
            3000,
            7,
            "Typed.",
        )
        [recording] = (await async_db.execute(select(DiveRecording).where(DiveRecording.dive_id == dive.id))).scalars()
        assert (recording.ordinal, recording.device_serial) == (0, "D9772626")
        # Worked out from the profile where the document states nothing, and taken where the dive
        # has none, each with the note that says how.
        assert dive.avg_depth is not None and dive.bottom_temperature == 21.4
        derived = [note.message for note in plan.notes if note.code is ImportNoteCode.VALUE_DERIVED]
        assert derived == [
            "This dive had no average depth, so it took the mean depth of the imported recording's profile over "
            "the time it spends deeper than 1.2 m.",
            "This dive had no bottom temperature, so it took the coldest reading of the imported recording's profile.",
        ]

    @pytest.mark.asyncio
    async def test_a_dive_logged_by_hand_with_its_own_figures_takes_no_worked_out_one(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        typed = _stored_dive(
            db, user, start=START + timedelta(minutes=2), max_depth=19.0, avg_depth=11.0, bottom_temperature=24.0
        )

        plan = await _apply(async_db, user.id, _document(dives=[_dive(recordings=[WARMED])]))

        [dive] = await _dives(async_db, user)
        assert (dive.id, dive.avg_depth, dive.bottom_temperature) == (typed.id, 11.0, 24.0)
        assert ImportNoteCode.VALUE_DERIVED not in _codes(plan)

    @pytest.mark.asyncio
    async def test_two_recorded_dives_are_never_one_by_time(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)
        _recorded(db, user, _stored_dive(db, user))

        # Ten minutes against the stored recording's fifty, so the strict gate does not attach it.
        short = PERDIX | {"profile": {"duration": 600_000, "depth": {"times": [0, 600_000], "values": [0, 1900]}}}

        plan = await _review(async_db, user.id, _document(dives=[_dive(recordings=[short], submerged_time=3000)]))

        assert _counts(plan)["dives"] == (1, 0, 0, 0)

    @pytest.mark.parametrize(
        ("started_at", "submerged_time", "one"),
        [
            ("2026-09-08T15:42:38+03:00", 3000, True),
            ("2026-09-08T15:43:38+03:00", 3000, False),
            ("2026-09-08T12:17:38Z", 3000, True),
            ("2026-09-08T15:17:38", 3000, True),
            ("2026-09-08T16:17:38", 3000, False),
        ],
        ids=["half shared", "less than half", "the same instant", "the same wall clock", "an hour later"],
    )
    @pytest.mark.asyncio
    async def test_two_timed_dives_are_one_when_they_share_half_the_shorter_on_one_clock(
        self, db: Session, async_db: AsyncSession, started_at: str, submerged_time: int, one: bool
    ) -> None:
        user = create_user(db)
        _stored_dive(db, user)

        plan = await _review(
            async_db, user.id, _document(dives=[_dive(started_at=started_at, submerged_time=submerged_time)])
        )

        assert _counts(plan)["dives"] == ((0, 0, 0, 1) if one else (1, 0, 0, 0))

    @pytest.mark.parametrize(
        ("document", "one"),
        [
            ({"started_at": "2026-09-08", "max_depth": 19.0}, True),
            ({"started_at": "2026-09-08"}, True),
            ({"started_at": "2026-09-08", "max_depth": 21.0}, False),
            ({"started_at": "2026-09-08", "submerged_time": 3060}, False),
            ({"started_at": "2026-09-09"}, False),
        ],
        ids=["all agree", "no depth on one side", "another depth", "another dive time", "another day"],
    )
    @pytest.mark.asyncio
    async def test_two_dated_dives_are_one_on_the_same_day_dive_time_and_depth(
        self, db: Session, async_db: AsyncSession, document: dict[str, Any], one: bool
    ) -> None:
        user = create_user(db)
        _stored_dive(db, user, start=datetime(2026, 9, 8, tzinfo=UTC), offset=None, date_only=True, max_depth=19.0)

        plan = await _review(async_db, user.id, _document(dives=[_dive(**document)]))

        assert _counts(plan)["dives"] == ((0, 0, 0, 1) if one else (1, 0, 0, 0))

    @pytest.mark.asyncio
    async def test_a_dated_dive_and_a_timed_one_are_never_one(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)
        _stored_dive(db, user, start=datetime(2026, 9, 8, tzinfo=UTC), offset=None, date_only=True)

        plan = await _review(async_db, user.id, _document(dives=[_dive(started_at="2026-09-08T00:10:00+00:00")]))

        assert _counts(plan)["dives"] == (1, 0, 0, 0)

    @pytest.mark.parametrize("named_first", [True, False], ids=["named first", "named second"])
    @pytest.mark.asyncio
    async def test_a_dive_the_document_names_by_its_identifier_is_no_other_dives(
        self, db: Session, async_db: AsyncSession, named_first: bool
    ) -> None:
        user = create_user(db)
        stored = _stored_dive(db, user)
        named, alike = {"uuid": str(stored.uuid), **_dive()}, _dive()

        plan = await _review(async_db, user.id, _document(dives=[named, alike] if named_first else [alike, named]))

        assert _counts(plan)["dives"] == (1, 1, 0, 0)

    @pytest.mark.asyncio
    async def test_the_earliest_is_taken_and_takes_one_dive_of_a_document(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        later = _stored_dive(db, user, start=START + timedelta(minutes=10), dive_number=8)
        earlier = _stored_dive(db, user, dive_number=7)

        plan = await _apply(async_db, user.id, _document(dives=[_dive(notes="One."), _dive(notes="Two.")]))

        assert _counts(plan)["dives"] == (0, 0, 0, 2)
        notes = {dive.id: dive.notes for dive in await _dives(async_db, user)}
        assert notes == {earlier.id: "One.", later.id: "Two."}


# ----------------------------------------------------------------- filling


class TestAMatchedDiveFillsWhatItLeavesEmpty:
    @pytest.mark.asyncio
    async def test_nothing_the_dive_holds_is_overwritten_and_a_list_is_taken_whole_or_not_at_all(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        stored = _stored_dive(db, user, notes="Mine.", max_depth=18.0, water_type="salt")
        site = create_dive_site(db, user)
        db.add(DiveDiveSite(dive_id=stored.id, dive_site_id=site.id, position=0))
        db.commit()
        first, second = str(uuid7()), str(uuid7())
        document = _document(
            sites=[{"uuid": first, "name": "Ras Mohammed"}, {"uuid": second, "name": "Shark Reef"}],
            dives=[
                _dive(
                    notes="Theirs.",
                    max_depth=21.0,
                    avg_depth=19.5,
                    water_type="fresh",
                    visibility=20,
                    boat_name="Blue Pearl",
                    site_uuids=[first, second],
                )
            ],
        )

        await _apply(async_db, user.id, document)

        [dive] = await _dives(async_db, user)
        assert (dive.notes, dive.max_depth, dive.water_type) == ("Mine.", 18.0, "salt")
        assert (dive.visibility, dive.boat_name) == (20, "Blue Pearl")
        # An average deeper than the dive's own maximum is not taken.
        assert dive.avg_depth is None
        assert (dive.dive_number, dive.start_time, dive.submerged_time) == (7, START, 3000)
        sites = (await async_db.execute(select(DiveDiveSite.dive_site_id).where(DiveDiveSite.dive_id == dive.id))).all()
        assert [row.dive_site_id for row in sites] == [site.id]

    @pytest.mark.asyncio
    async def test_the_same_document_again_writes_nothing_and_the_review_says_so(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        stored = _stored_dive(db, user)
        document = _document(dives=[_dive(notes="Napoleon.", visibility=20, tags=["wreck"])])

        first = await _import(async_db, user, [("logbook.divejson", document)])
        second = await _import(async_db, user, [("logbook.divejson", document)])

        [row] = first.dives
        assert (row.outcome, row.uuid) == (ImportDiveOutcome.MODIFIED, stored.uuid)
        assert {change["member"] for change in row.changes} >= {"notes", "visibility"}
        [row] = second.dives
        assert (row.outcome, row.uuid) == (ImportDiveOutcome.UNCHANGED, stored.uuid)

    @pytest.mark.parametrize("primary", [True, False], ids=["a reading of the primary", "of a recording past it"])
    @pytest.mark.asyncio
    async def test_a_cylinder_paired_by_position_fills_only_from_a_reading_of_the_primary(
        self, db: Session, async_db: AsyncSession, primary: bool
    ) -> None:
        """The primary's own rows came from its file, so its second reading's cylinders pair with
        them by position; any other recording's pair by position is a guess."""
        user = create_user(db)
        stored = _stored_dive(db, user)
        if not primary:
            other = create_dive_recording(db, user, stored)
            other.device_brand, other.device_serial = "Shearwater", "D9772626"
            db.commit()
        _recorded(db, user, stored, ordinal=0 if primary else 1)
        db.add_all(
            [
                DiveMixture(dive_id=stored.id, gas_number=1, oxygen=32.0, helium=0.0),
                DiveMixture(dive_id=stored.id, gas_number=2, oxygen=50.0, helium=0.0),
            ]
        )
        db.commit()
        suunto = {"device": {"brand": "suunto"}, "started_at": "2026-09-08T15:17:38+03:00"}
        cylinders = [{"start_pressure": 200.0, "end_pressure": 60.0}, {"start_pressure": 190.0, "end_pressure": 100.0}]

        plan = await _apply(async_db, user.id, _document(dives=[_dive(recordings=[suunto], cylinders=cylinders)]))

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        first = (
            await async_db.execute(
                select(DiveMixture.start_pressure, DiveMixture.end_pressure)
                .where(DiveMixture.dive_id == stored.id)
                .order_by(DiveMixture.id)
            )
        ).first()
        assert first is not None
        assert tuple(first) == ((200.0, 60.0) if primary else (None, None))

    @pytest.mark.asyncio
    async def test_a_value_cleared_since_fills_again_from_the_same_document(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """The accepted cost of a matched dive taking what it leaves empty: an import cannot tell
        a value the diver cleared from one never recorded."""
        user = create_user(db)
        stored = _stored_dive(db, user)
        document = _document(dives=[_dive(visibility=20)])
        await _apply(async_db, user.id, document)
        await async_db.execute(update(Dive).where(Dive.id == stored.id).values(visibility=None))
        await async_db.commit()

        await _apply(async_db, user.id, document)

        [dive] = await _dives(async_db, user)
        assert dive.visibility == 20

    @pytest.mark.asyncio
    async def test_of_the_dives_a_documents_recordings_reach_the_earliest_takes_its_members(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        """Each recording a second reading of a record a different stored dive holds: both fill
        their recordings, and the dive's own notes go to the dive that began first."""
        user = create_user(db)
        earlier = _stored_dive(db, user, dive_number=7)
        later = _stored_dive(db, user, start=START + timedelta(minutes=30), dive_number=8)
        _recorded(db, user, earlier)
        second = _recorded(db, user, later)
        second.device_brand, second.device_serial = "Shearwater", "D9772626"
        db.commit()
        suunto = {"device": {"brand": "suunto"}, "started_at": "2026-09-08T15:17:38+03:00"}
        shearwater = {"device": {"brand": "shearwater"}, "started_at": "2026-09-08T15:47:38+03:00"}
        document = _document(dives=[_dive(notes="Both.", recordings=[shearwater, suunto])])

        plan = await _apply(async_db, user.id, document)

        assert ImportNoteCode.RECORDING_FILLED in _codes(plan)
        notes = {dive.id: dive.notes for dive in await _dives(async_db, user)}
        assert notes == {earlier.id: "Both.", later.id: ""}

    @pytest.mark.asyncio
    async def test_a_dive_created_with_a_recording_nothing_placed_fills_nothing(
        self, db: Session, async_db: AsyncSession
    ) -> None:
        user = create_user(db)
        stored = _stored_dive(db, user)
        _recorded(db, user, stored)
        suunto = {"device": {"brand": "suunto"}, "started_at": "2026-09-08T15:17:38+03:00"}
        document = _document(
            dives=[_dive(notes="Mine.", recordings=[suunto, PERDIX | {"started_at": "2026-09-08T18:00:00+03:00"}])]
        )

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["dives"] == (1, 0, 0, 0)
        notes = {dive.id: dive.notes for dive in await _dives(async_db, user)}
        assert notes[stored.id] == ""

    @pytest.mark.asyncio
    async def test_a_dive_linked_by_its_identifier_writes_nothing(self, db: Session, async_db: AsyncSession) -> None:
        user = create_user(db)
        stored = _stored_dive(db, user)
        document = _document(dives=[{"uuid": str(stored.uuid), **_dive(notes="Theirs.")}])

        plan = await _apply(async_db, user.id, document)

        assert _counts(plan)["dives"] == (0, 1, 0, 0)
        [dive] = await _dives(async_db, user)
        assert dive.notes == ""
