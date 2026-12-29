"""Faults found by reading and using Docket while 105 tests passed."""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from case_forge import api
from case_forge.config import settings
from case_forge.database.memory import MemoryBackend
from case_forge.events import ChangeFeed
from case_forge.models import GMS, Case, CaseFilters

from .test_backends import backend, dynamodb_backend, firestore_backend, make_case  # noqa: F401

ROOT = Path(__file__).parents[2]
ALICE = {"Authorization": "Bearer tok-alice"}
BOB = {"Authorization": "Bearer tok-bob"}
ADMIN = {"Authorization": "Bearer tok-root"}
NEW = {
    "product_id": "SKU-1",
    "category": "Toys & Games",
    "marketplace": ["US"],
    "description": "d",
}
HEAD = "product_id,category,marketplace,description,shipped_units,unit_price\n"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "api_tokens", "tok-alice:alice,tok-bob:bob,tok-root:root")
    monkeypatch.setattr(settings, "admin_users", "root")
    monkeypatch.setattr(settings, "local_user", "")
    monkeypatch.setattr(api, "db", MemoryBackend())
    monkeypatch.setattr(api, "feed", ChangeFeed())
    return TestClient(api.app, headers=ALICE, raise_server_exceptions=False)


def create(client, **extra) -> dict:
    response = client.post("/api/cases", json=NEW | extra)
    assert response.status_code == 201, response.text
    return response.json()


def upload(client, content: str | bytes):
    return client.post("/api/import", files={"file": ("cases.csv", content)})


class TestLiveList:
    def test_a_change_during_the_read_is_not_marked_as_already_shown(self, client, monkeypatch):
        """The position was read after the cases, so it covered a change they do not show, and
        the browser ignored that change's event."""
        read = api.db.list_cases

        def slow_read(filters):
            page = read(filters)
            api.feed.publish("case.updated", "bob")
            return page

        monkeypatch.setattr(api.db, "list_cases", slow_read)
        assert client.get("/api/cases").json()["as_of_event"] == 0

    def test_the_list_says_how_many_there_are(self, client):
        for i in range(3):
            create(client, product_id=f"SKU-{i}")
        page = client.get("/api/cases", params={"page_size": 2}).json()
        assert (page["count"], page["total"]) == (2, 3)

    @pytest.mark.parametrize(
        "params",
        [
            {"status": "BOGUS"},
            {"cursor": "abc"},
            {"cursor": "é"},
            {"page_size": 0},
            {"page_size": -5},
            {"created_after": "yesterday"},
        ],
    )
    def test_a_wrong_filter_is_the_callers_error(self, client, params):
        assert client.get("/api/cases", params=params).status_code in (400, 422)

    def test_a_date_means_the_whole_day(self, client):
        create(client)
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        params = {"created_after": today, "created_before": today}
        assert client.get("/api/cases", params=params).json()["count"] == 1


class TestStorage:
    """On every backend."""

    def test_a_case_created_between_two_pages_repeats_nothing(self, backend):  # noqa: F811
        start = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(4):
            when = (start + timedelta(days=i)).isoformat()
            backend.create_case(make_case(product_id=f"SKU-{i}", created_at=when))
        first = backend.list_cases(CaseFilters(page_size=2))
        backend.create_case(make_case(product_id="SKU-new"))
        second = backend.list_cases(CaseFilters(page_size=2, cursor=first.cursor))
        assert [c.product_id for c in first.items + second.items] == [
            "SKU-3", "SKU-2", "SKU-1", "SKU-0",
        ]

    def test_the_product_filter_ignores_upper_and_lower_case(self, backend):  # noqa: F811
        backend.create_case(make_case(product_id="SKU-77"))
        assert len(backend.list_cases(CaseFilters(product_id="sku-7")).items) == 1

    def test_an_escalated_case_is_still_open(self, backend):  # noqa: F811
        backend.create_case(make_case(status="ESCALATED", gms=GMS(shipping_charge=5000)))
        stats = backend.get_stats()
        assert (stats.total_open, stats.high_value_open) == (1, 1)

    def test_a_note_does_not_resolve_an_old_case_again(self, backend):  # noqa: F811
        history = [{"from": "UNDER_REVIEW", "to": "RESOLVED", "timestamp": "2026-01-02T00:00:00"}]
        case = make_case(status="RESOLVED", status_history=history)
        backend.create_case(case)
        backend.update_case(case.case_id, {"notes": [{"text": "n"}]}, expected_version=1)
        assert backend.get_stats().resolved_today == 0


class TestWrites:
    def test_a_new_price_does_not_wipe_the_other_figures(self, client):
        case = create(client, gms={"shipped_units": 200, "unit_price": 14.99})
        after = client.patch(f"/api/cases/{case['case_id']}", json={"gms": {"unit_price": 20}})
        assert after.json()["gms"]["t4w_gms"] == 4000
        assert after.json()["gms"]["is_high_value"]

    @pytest.mark.parametrize("sign", [1, -1])
    def test_a_discount_never_raises_the_total(self, sign):
        assert GMS(shipping_charge=100, price_discount=sign * 30).t4w_gms == 70

    @pytest.mark.parametrize(
        "bad",
        [
            {"product_id": "  "},
            {"category": "Toys and Games"},
            {"marketplace": []},
            {"marketplace": [" "]},
            {"description": ""},
            {"gms": {"shipped_units": -1}},
        ],
    )
    def test_an_empty_or_impossible_case_is_refused(self, client, bad):
        assert client.post("/api/cases", json=NEW | bad).status_code == 422

    def test_an_infinite_price_is_refused(self, client):
        body = '{"product_id":"a","category":"Books","marketplace":["US"],"description":"d",'
        response = client.post("/api/cases", content=body + '"gms":{"unit_price":1e999}}',
                               headers={"Content-Type": "application/json"})
        assert 400 <= response.status_code < 500

    def test_a_product_id_change_is_refused_and_not_ignored(self, client):
        url = f"/api/cases/{create(client)['case_id']}"
        assert client.patch(url, json={"product_id": "SKU-2"}).status_code == 422

    def test_a_case_can_be_handed_over(self, client):
        url = f"/api/cases/{create(client)['case_id']}"
        assert client.patch(url, json={"assignee": "bob"}, headers=BOB).status_code == 403
        assert client.patch(url, json={"assignee": "nobody"}).status_code == 400
        after = client.patch(url, json={"assignee": "bob"}).json()
        assert after["edit_history"][-1]["old_value"] == "alice"
        assert client.patch(url, json={"description": "mine"}, headers=BOB).status_code == 200
        assert client.patch(url, json={"description": "mine"}).status_code == 403

    def test_an_admin_can_see_who_deleted_a_case(self, client):
        client.delete(f"/api/cases/{create(client)['case_id']}")
        assert client.get("/api/deleted").status_code == 403
        (gone,) = client.get("/api/deleted", headers=ADMIN).json()["cases"]
        assert gone["deleted_by"] == "alice"
        assert gone["deleted_at"]


class TestImport:
    def test_an_imported_case_has_a_history_like_any_other(self, client):
        assert upload(client, HEAD + "A,Books,\"us, ca\",d,1,2\n").json()["imported"] == 1
        (case,) = client.get("/api/cases").json()["cases"]
        assert case["status_history"][0]["changed_by"] == "alice"
        assert case["marketplace"] == ["US", "CA"]

    @pytest.mark.parametrize("content", [b"\xff\xfe\x00x", "name,price\nA,1\n", ""])
    def test_a_file_that_is_not_a_case_list_is_refused(self, client, content):
        assert upload(client, content).status_code == 400

    @pytest.mark.parametrize(
        "row", [",Books,US,d,1,2", "A,Bookz,US,d,1,2", "A,Books,US,d,nan,2", "A,Books,US,d,1,2,3"]
    )
    def test_a_wrong_row_is_named_by_its_line(self, client, row):
        result = upload(client, HEAD + 'A,Books,US,"two\nlines",1,2\n' + row + "\n").json()
        assert result["imported"] == 1
        assert [e["row"] for e in result["errors"]] == [4]

    def test_a_batch_that_was_not_saved_is_not_counted(self, dynamodb_backend, monkeypatch):  # noqa: F811
        def refuse():
            raise RuntimeError("throttled")

        monkeypatch.setattr(dynamodb_backend.table, "batch_writer", refuse)
        result = dynamodb_backend.batch_import([make_case(), make_case()])
        assert (result.created, len(result.errors)) == (0, 2)


class TestExport:
    def rows(self, client, **params) -> list[dict]:
        text = client.get("/api/export", params=params).content.decode("utf-8-sig")
        return list(csv.DictReader(io.StringIO(text)))

    def test_the_file_holds_what_the_screen_showed(self, client):
        create(client, product_id="SKU-1")
        create(client, product_id="SKU-2", gms={"shipping_charge": 5000})
        assert [r["product_id"] for r in self.rows(client, is_high_value=True)] == ["SKU-2"]
        assert [r["product_id"] for r in self.rows(client, product_id="sku-1")] == ["SKU-1"]

    def test_a_long_description_is_exported_whole(self, client):
        create(client, description="x" * 500)
        assert self.rows(client)[0]["description"] == "x" * 500

    def test_a_formula_stays_text_in_a_spreadsheet(self, client):
        create(client, description='=HYPERLINK("http://example.com")')
        assert self.rows(client)[0]["description"].startswith("'=")


class TestFiles:
    def test_the_categories_are_inside_the_package(self):
        """They were in data/, which an installed copy does not have: no category, no case."""
        assert (Path(api.__file__).parent / "categories.json").exists()

    @pytest.mark.parametrize("file", ["setup.sh", "README.md", "ARCHITECTURE.md"])
    def test_nothing_installs_a_package_called_docket_from_the_internet(self, file):
        text = (ROOT / file).read_text(encoding="utf-8")
        assert not re.search(r"""pip install ["']?docket""", text)

    def test_the_cloud_key_is_kept_out_of_git(self):
        assert "gcp-credentials.json" in (ROOT / ".gitignore").read_text(encoding="utf-8")

    def test_a_case_stored_before_these_rules_still_loads(self):
        assert Case(product_id="", category="old", marketplace=[], description="", assignee="a",
                    gms={"shipped_units": -2})
