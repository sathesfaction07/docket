"""When is a case really due? Office hours, weekends, holidays and clock changes."""

import json
import random
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from case_forge import api, cli, deadlines, desks, examples
from case_forge.config import settings
from case_forge.database.memory import MemoryBackend
from case_forge.desks import Desk, NoCalendarError, find_desk, read_desks
from case_forge.events import ChangeFeed
from case_forge.models import Case, CaseFilters, Due, Status

ALICE, BOB, CAROL = ({"Authorization": f"Bearer {u}"} for u in ("alice", "bob", "carol"))
CASE = {"product_id": "SKU-1", "category": "Toys & Games", "marketplace": ["GB"],
        "description": "No warning about small parts"}


def at(desk: str, text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=find_desk(desk).tz)


def due(desk: str, text: str, hours: float = 8) -> str:
    office = find_desk(desk)
    return office.in_words(office.due(at(desk, text), hours))


class TestTheCalendar:
    @pytest.mark.parametrize(
        ("desk", "came_in", "hours", "is_due"),
        [
            ("London", "2026-03-10 10:00", 4, "Tue 10 Mar 2026, 14:00"),
            ("London", "2026-03-10 15:00", 4, "Wed 11 Mar 2026, 11:00"),
            ("London", "2026-03-10 03:00", 8, "Tue 10 Mar 2026, 17:00"),
            ("London", "2026-03-13 17:00", 4, "Mon 16 Mar 2026, 13:00"),  # a weekend
            ("London", "2026-04-02 17:00", 8, "Tue 7 Apr 2026, 17:00"),  # Easter
            ("London", "2026-12-24 12:00", 8, "Tue 29 Dec 2026, 12:00"),  # 28 December stands in
            ("New York", "2026-07-02 17:00", 8, "Mon 6 Jul 2026, 17:00"),  # 3 July stands in
            ("Cairo", "2026-05-07 17:00", 8, "Sun 10 May 2026, 17:00"),  # works on Sunday
            ("Tokyo", "2026-03-13 18:00", 8, "Mon 16 Mar 2026, 17:00"),  # open until 18:00
            ("London", "2026-12-31 17:00", 8, "Mon 4 Jan 2027, 17:00"),  # 1 January is a holiday
        ],
    )
    def test_known_dates(self, desk, came_in, hours, is_due):
        assert due(desk, came_in, hours) == is_due

    def test_against_counting_every_quarter_of_an_hour(self):
        """The slow and obvious way, for 200 random arrivals in five offices over three years."""
        rng = random.Random(7)
        quarter = timedelta(minutes=15)
        for _ in range(200):
            desk = rng.choice(list(desks.desks().values()))
            start = datetime(2025, 1, 1, tzinfo=UTC) + quarter * rng.randrange(4 * 24 * 365 * 3)
            hours = rng.choice([1, 4, 8, 16, 40])
            now, counted = start, 0.0
            while counted < hours:
                counted += 0.25 if desk.is_open(now) else 0
                now += quarter
            assert desk.due(start, hours) == now, (desk.name, start, hours)
            assert desk.working_hours(start, now) == pytest.approx(hours)

    def test_an_hour_that_the_clocks_skip_is_not_worked(self):
        night = Desk(name="Night", country="GB", region="ENG", zone="Europe/London",
                     opens="00:30", closes="08:00", days="Sun")
        day = datetime(2026, 3, 29, tzinfo=night.tz)
        assert night.working_hours(day, day + timedelta(days=1)) == 6.5
        assert find_desk("London").in_words(night.due(day, 3)) == "Sun 29 Mar 2026, 04:30"

    def test_an_office_can_have_days_off_of_its_own(self):
        desk = Desk(name="X", country="GB", region="ENG", zone="Europe/London",
                    closed_on={"2026-03-16": "stocktaking"})
        start = datetime(2026, 3, 13, 17, tzinfo=desk.tz)
        assert desk.in_words(desk.due(start, 4)) == "Tue 17 Mar 2026, 13:00"
        assert "Mon 16 Mar: stocktaking" in desk.days_off(start, desk.due(start, 4))

    def test_a_year_without_holiday_data_is_refused(self):
        """The library answers "not a holiday" for all of it, which reads as a working day."""
        with pytest.raises(NoCalendarError, match="does not cover 1980"):
            find_desk("Berlin").due(datetime(1980, 5, 1, tzinfo=UTC), 8)

    def test_a_wrong_date_does_not_run_for_ever(self):
        with pytest.raises(NoCalendarError, match="check the date"):
            find_desk("London").working_hours(
                datetime(1990, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC))


class TestTheListOfOffices:
    def read(self, tmp_path, **office):
        path = tmp_path / "desks.json"
        path.write_text(json.dumps({"Here": {"country": "JP", "zone": "Asia/Tokyo", **office}}))
        return read_desks(path)["Here"]

    def test_a_good_one(self, tmp_path):
        desk = self.read(tmp_path, days="Mon Wed", opens="10:00", closes="12:30")
        assert desk.hours == "Mon Wed 10:00-12:30, Asia/Tokyo"

    @pytest.mark.parametrize(
        ("office", "says"),
        [
            ({"country": "GB", "zone": "Europe/London"}, "Name one of ENG, NIR, SCT, WLS"),
            ({"country": "XX"}, "Here: no holiday data"),
            ({"zone": "Asia/Atlantis"}, "no time zone is called 'Asia/Atlantis'"),
            ({"opens": "22:00", "closes": "06:00"}, "closes before it opens"),
            ({"days": "Mon Someday"}, "days must look like"),
            ({"days": ""}, "days must look like"),
            ({"holydays": []}, "holydays Extra inputs"),
        ],
    )
    def test_a_wrong_one_is_named(self, tmp_path, office, says):
        with pytest.raises(SystemExit) as e:
            self.read(tmp_path, **office)
        assert says in str(e.value)

    def test_national_holidays_only_has_to_be_said(self, tmp_path):
        assert self.read(tmp_path, country="GB", region="", zone="Europe/London").region == ""

    def test_not_a_file_or_not_a_list(self, tmp_path):
        with pytest.raises(SystemExit, match="Cannot read"):
            read_desks(tmp_path / "missing.json")
        (tmp_path / "x.json").write_text("[1]")
        with pytest.raises(SystemExit, match="not a list of offices"):
            read_desks(tmp_path / "x.json")


def a_case(came_in: datetime, *moves: tuple[Status, datetime], desk="London", hours=8) -> Case:
    path = [(Status.NEW, came_in), *moves]
    return Case(
        product_id="P", category="C", marketplace=["GB"], description="d", assignee="alice",
        status=path[-1][0], received_at=came_in.isoformat(), created_at=came_in.isoformat(),
        status_history=[{"to": s, "timestamp": t.isoformat()} for s, t in path],
        **(deadlines.promise(desk, hours, came_in) if desk else {}),
    )


class TestHowACaseStands:
    friday = "2026-03-13 "  # an ordinary Friday: 8 hours from 10:00 end on Monday at 10:00

    @pytest.mark.parametrize(
        ("now", "state", "left"),
        [
            ("2026-03-13 11:00", Due.ON_TIME, 7),
            ("2026-03-13 14:00", Due.SOON, 4),
            # 65 hours to go by the clock, and one hour of work.
            ("2026-03-13 17:00", Due.SOON, 1),
            ("2026-03-15 12:00", Due.SOON, 1),
            ("2026-03-16 10:00", Due.SOON, 0),
            ("2026-03-16 10:01", Due.LATE, 0),
        ],
    )
    def test_open(self, now, state, left):
        case = a_case(at("London", self.friday + "10:00"))
        shown = deadlines.view(case, at("London", now))["deadline"]
        assert (shown["state"], shown["hours_left"]) == (state, left)

    @pytest.mark.parametrize("status", [Status.RESOLVED, Status.CLOSED])
    def test_finished(self, status):
        start = at("London", "2026-04-02 17:00")
        kept = a_case(start, (status, at("London", "2026-04-07 16:30")))
        late = a_case(start, (status, at("London", "2026-04-07 17:01")))
        assert deadlines.state(kept) is Due.KEPT
        assert deadlines.state(late) is Due.MISSED
        assert deadlines.view(kept)["deadline"]["waited_hours"] == 119.5

    def test_an_escalated_case_is_still_waiting(self):
        start = at("London", "2026-03-10 10:00")
        case = a_case(start, (Status.ESCALATED, at("London", "2026-03-10 11:00")))
        assert deadlines.state(case) is Due.LATE

    def test_no_office_no_deadline(self):
        assert deadlines.state(a_case(at("London", "2026-03-10 10:00"), desk=None)) is Due.NONE

    def test_the_deadline_outlives_its_office(self):
        case = a_case(at("London", "2026-03-10 10:00")).model_copy(update={"desk": "Atlantis"})
        assert deadlines.state(case, at("London", "2026-03-10 11:00")) is Due.ON_TIME
        shown = deadlines.view(case, at("London", "2026-03-10 11:00"))["deadline"]
        assert shown["hours_left"] is None and shown["local"] is None
        assert deadlines.state(case) is Due.LATE

    def test_what_to_do_first(self):
        """Everything that comes in over a weekend is due at the same moment."""
        friday, sunday = at("London", "2026-03-13 18:00"), at("London", "2026-03-15 20:00")
        monday = at("London", "2026-03-16 09:30")
        cases = {
            "finished": a_case(friday, (Status.CLOSED, monday)),
            "no office": a_case(friday, desk=None),
            "monday": a_case(monday),
            "sunday": a_case(sunday),
            "friday": a_case(friday),
        }
        assert cases["friday"].due_at == cases["sunday"].due_at
        order = sorted(cases, key=lambda n: deadlines.waiting_order(cases[n]))
        assert order == ["friday", "sunday", "monday", "no office", "finished"]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_tokens", "alice:alice,bob:bob,carol:carol")
    monkeypatch.setattr(settings, "admin_users", "carol")
    monkeypatch.setattr(settings, "local_user", "")
    monkeypatch.setattr(api, "db", MemoryBackend())
    monkeypatch.setattr(api, "feed", ChangeFeed())
    return TestClient(api.app)


def create(client, **fields) -> dict:
    resp = client.post("/api/cases", json={**CASE, **fields}, headers=ALICE)
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestThroughTheApi:
    def test_the_clock_starts_when_the_case_came_in(self, client):
        # A time without a zone is the office's own: 17:00 in Tokyo, not in London.
        case = create(client, desk="tokyo", received_at="2026-04-02T17:00", due_hours=4)
        assert case["desk"] == "Tokyo"
        assert case["received_at"] == "2026-04-02T08:00:00+00:00"
        assert case["deadline"]["local"] == "Fri 3 Apr 2026, 12:00"
        assert case["deadline"]["state"] == "late"

    def test_the_usual_promise(self, client):
        assert create(client, desk="London")["due_hours"] == settings.due_hours

    @pytest.mark.parametrize(
        ("fields", "code", "says"),
        [
            ({"desk": "Mars"}, 400, "Known: London"),
            ({"due_hours": 4}, 400, "needs a desk"),
            ({"desk": "London", "due_hours": 0}, 422, "greater than 0"),
            ({"desk": "London", "received_at": "2999-01-01T00:00"}, 400, "in the future"),
            ({"desk": "London", "received_at": "1700-01-01T00:00"}, 400, "does not cover 1700"),
            ({"received_at": "2026-04-02T17:00"}, 400, "needs a time zone"),
        ],
    )
    def test_no_deadline_is_made_up(self, client, fields, code, says):
        resp = client.post("/api/cases", json={**CASE, **fields}, headers=ALICE)
        assert resp.status_code == code and says in resp.text
        assert client.get("/api/cases", headers=ALICE).json()["total"] == 0

    def test_handing_a_case_over_does_not_buy_time(self, client):
        case = create(client, desk="London")
        url = f"/api/cases/{case['case_id']}"
        moved = client.patch(url, json={"desk": "Tokyo"}, headers=ALICE).json()
        assert (moved["desk"], moved["due_at"]) == ("Tokyo", case["due_at"])

    def test_a_first_office_sets_the_deadline_from_when_the_case_came_in(self, client):
        case = create(client, received_at="2026-04-02T16:00:00Z")
        url = f"/api/cases/{case['case_id']}"
        got = client.patch(url, json={"desk": "London"}, headers=ALICE).json()
        assert got["deadline"]["local"] == "Tue 7 Apr 2026, 17:00"
        assert [e["field"] for e in got["edit_history"]] == ["desk", "due_hours", "due_at"]

    def test_only_an_admin_changes_the_promise(self, client):
        case = create(client, desk="London", received_at="2026-03-10T10:00")
        url = f"/api/cases/{case['case_id']}"
        assert client.patch(url, json={"due_hours": 40}, headers=ALICE).status_code == 403
        got = client.patch(url, json={"due_hours": 16}, headers=CAROL).json()
        assert got["deadline"]["local"] == "Thu 12 Mar 2026, 10:00"
        assert got["edit_history"][-1]["changed_by"] == "carol"

    def finish(self, client, case):
        url = f"/api/cases/{case['case_id']}/status"
        for to in ("IN_PROGRESS", "UNDER_REVIEW", "RESOLVED"):
            resp = client.post(url, json={"new_status": to}, headers=ALICE)
        return resp.json()

    def test_a_missed_deadline_stays_missed(self, client):
        done = self.finish(client, create(client, desk="London", received_at="2026-03-10T10:00"))
        assert done["deadline"]["state"] == "missed"
        url = f"/api/cases/{done['case_id']}"
        resp = client.patch(url, json={"due_hours": 2000}, headers=CAROL)
        assert resp.status_code == 400 and "finished" in resp.text

        again = client.post(f"{url}/status", json={"new_status": "REOPENED"}, headers=ALICE).json()
        assert again["deadline"]["state"] in ("soon", "on_time")
        assert again["deadline"]["waited_hours"] == 0
        assert again["edit_history"][-1]["old_value"].endswith("(missed)")

    def test_the_list_by_deadline(self, client):
        for product, fields in {
            "none": {}, "new": {"desk": "London"},
            "old": {"desk": "London", "received_at": "2026-03-10T10:00"},
            "older": {"desk": "Tokyo", "received_at": "2026-03-10T10:00"},
        }.items():
            create(client, product_id=product, **fields)

        def names(**params):
            page = client.get("/api/cases", params=params, headers=ALICE).json()
            return [c["product_id"] for c in page["cases"]], page["cursor"]

        first, cursor = names(sort="due", page_size=3)
        assert first == ["older", "old", "new"]
        assert names(sort="due", page_size=3, cursor=cursor) == (["none"], None)
        assert names()[0] == ["older", "old", "new", "none"]
        assert names(due="late", desk="tokyo")[0] == ["older"]
        assert names(due="none")[0] == ["none"]
        # A place in one order means nothing in the other.
        for params in ({"cursor": cursor}, {"cursor": "bnVsbA==", "sort": "due"}):
            assert client.get("/api/cases", params=params, headers=ALICE).status_code == 400
        bad = client.get("/api/cases", params={"due": "tomorrow"}, headers=ALICE)
        assert bad.status_code == 400 and "late" in bad.text

    def test_the_numbers_show_what_on_time_hides(self, client):
        api.db.create_case(a_case(at("London", "2026-04-02 17:00"),
                                  (Status.CLOSED, at("London", "2026-04-07 16:30"))))
        create(client)
        create(client, desk="London", received_at="2026-03-10T10:00")
        got = client.get("/api/stats", headers=ALICE).json()
        assert (got["kept"], got["missed"], got["late"], got["no_deadline"]) == (1, 0, 1, 1)
        assert got["longest_kept_wait_hours"] == 119.5

    def test_import_and_export(self, client):
        text = (
            "product_id,category,marketplace,description,desk,due_hours,received_at\n"
            "A,Electronics,GB,x,London,4,2026-04-02 17:00\n"
            "B,Electronics,GB,x,,,\n"
            "C,Electronics,GB,x,Mars,,\n"
            "D,Electronics,GB,x,London,soon,\n"
        )
        got = client.post("/api/import", files={"file": ("c.csv", text)}, headers=ALICE).json()
        assert got["imported"] == 2
        assert [(e["row"], e["error"][:9]) for e in got["errors"]] == [
            (4, "No office"), (5, "due_hours")]
        lines = client.get("/api/export?sort=due", headers=ALICE).text.splitlines()
        assert "2026-04-07T12:00:00+00:00,late,0.0," in lines[1]
        assert ",none,," in lines[2]

    def test_before_creating(self, client):
        params = {"desk": "London", "hours": 8, "received_at": "2026-04-02T17:00"}
        got = client.get("/api/deadline", params=params, headers=ALICE).json()
        assert (got["local"], got["wait_hours"]) == ("Tue 7 Apr 2026, 17:00", 120)
        assert "Mon 6 Apr: Easter Monday" in got["closed"]
        assert client.get("/api/deadline?desk=Mars", headers=ALICE).status_code == 400
        assert client.get("/api/deadline?desk=London").status_code == 401
        assert client.get("/api/desks", headers=ALICE).json()[0]["name"] == "London"


class TestTheCommandLine:
    def test_due(self, capsys):
        assert cli.main(["due", "London", "8", "--from", "2026-04-02 17:00"]) == 0
        out = capsys.readouterr().out
        assert "It is due   Tue 7 Apr 2026, 17:00" in out
        assert "8 working hours, 120 hours by the clock" in out
        assert "closed Fri 3 Apr: Good Friday" in out

    @pytest.mark.parametrize("args", [["Mars", "8"], ["London", "8", "--from", "soon"]])
    def test_a_wrong_question(self, capsys, args):
        assert cli.main(["due", *args]) == 2
        assert capsys.readouterr().err

    def test_desks(self, capsys):
        assert cli.main(["desks"]) == 0
        assert "Sun-Thu 09:00-17:00, Africa/Cairo" in capsys.readouterr().out

    @pytest.mark.parametrize("day", [date(2026, 1, 1) + timedelta(days=17 * n) for n in range(20)])
    def test_the_examples_show_every_kind_on_any_day(self, day):
        db, now = MemoryBackend(), datetime(day.year, day.month, day.day, 11, 20, tzinfo=UTC)
        examples.load(db, now)
        cases = db.list_cases(CaseFilters()).items
        shown = {c.product_id: deadlines.view(c, now)["deadline"] for c in cases}
        assert shown["SKU-90001"]["state"] == "late"
        assert shown["SKU-90002"]["state"] == "soon"
        assert shown["SKU-90003"]["state"] == "on_time"
        assert shown["SKU-90005"]["state"] == "none"
        assert shown["SKU-90006"]["state"] == "kept"
        assert shown["SKU-90006"]["waited_hours"] >= 63
