from datetime import date

import pytest
from rest_framework.test import APIClient

from ledger import services
from ledger.models import AuditEvent, JournalEntry

from .conftest import cr, dr

ENTRY = {
    "entry_date": "2025-03-01",
    "memo": "March rent",
    "reference": "L-3",
    "lines": [
        {"account": "6100", "debit": "3800.00", "memo": "rent"},
        {"account": "1000", "credit": "3800.00"},
    ],
}


def post_entry(api, body=None, key="k1"):
    return api.post("/api/entries/", body or ENTRY, format="json", HTTP_IDEMPOTENCY_KEY=key)


def test_requires_auth(db):
    assert APIClient().get("/api/accounts/").status_code == 401


def test_basic_auth_works(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Basic YWxpY2U6cHc=")  # alice:pw
    assert client.get("/api/accounts/").status_code == 200


class TestAccounts:
    def test_list(self, api, accounts):
        data = api.get("/api/accounts/").json()
        assert [a["code"] for a in data][:2] == ["1000", "1100"]
        contra = next(a for a in data if a["code"] == "1510")
        assert contra["normal_balance"] == "credit" and contra["is_contra"]

    def test_create_is_audited(self, api, db):
        r = api.post(
            "/api/accounts/",
            {"code": "6900", "name": "Bank fees", "type": "expense"},
            format="json",
        )
        assert r.status_code == 201, r.json()
        assert r.json()["normal_balance"] == "debit"
        assert AuditEvent.objects.filter(action="account.created", actor="alice").exists()

    def test_create_validates(self, api, accounts):
        r = api.post(
            "/api/accounts/", {"code": "1000", "name": "dup", "type": "asset"}, format="json"
        )
        assert r.status_code == 400
        r = api.post("/api/accounts/", {"code": "7", "name": "x", "type": "nope"}, format="json")
        assert r.status_code == 400

    def test_patch_only_changes_name_and_active(self, api, accounts):
        pk = accounts["6100"].pk
        r = api.patch(f"/api/accounts/{pk}/", {"name": "Shop rent", "type": "asset"}, format="json")
        assert r.status_code == 200
        assert r.json()["name"] == "Shop rent" and r.json()["type"] == "expense"
        r = api.patch(f"/api/accounts/{pk}/", {"is_active": False}, format="json")
        assert r.json()["is_active"] is False

    def test_no_delete(self, api, accounts):
        assert api.delete(f"/api/accounts/{accounts['6100'].pk}/").status_code == 405

    def test_ledger(self, api, post, accounts):
        post(date(2025, 1, 1), dr("1000", 500_00), cr("3000", 500_00))
        post(date(2025, 2, 1), dr("6100", 120_00), cr("1000", 120_00))
        r = api.get(
            f"/api/accounts/{accounts['1000'].pk}/ledger/",
            {"start": "2025-02-01", "end": "2025-02-28"},
        )
        body = r.json()
        assert body["opening_balance"] == "500.00"
        assert body["closing_balance"] == "380.00"
        assert body["postings"][0]["credit"] == "120.00"
        assert body["postings"][0]["debit"] is None
        bad = api.get(f"/api/accounts/{accounts['1000'].pk}/ledger/", {"start": "nope"})
        assert bad.status_code == 400


class TestEntries:
    def test_create(self, api, accounts):
        r = post_entry(api)
        assert r.status_code == 201, r.json()
        body = r.json()
        assert body["lines"][0] == {
            "account": "6100",
            "account_name": "Rent",
            "debit": "3800.00",
            "credit": None,
            "memo": "rent",
        }
        assert body["posted_by"] == "alice" and body["idempotency_key"] == "k1"
        assert body["reversed_by"] is None

    def test_replay_returns_200_and_same_entry(self, api, accounts):
        first = post_entry(api)
        second = post_entry(api)
        assert second.status_code == 200
        assert second["Idempotent-Replayed"] == "true"
        assert first.json()["id"] == second.json()["id"]
        assert JournalEntry.objects.count() == 1

    def test_key_reuse_with_different_body_is_409(self, api, accounts):
        post_entry(api)
        other = {**ENTRY, "memo": "different"}
        r = post_entry(api, other)
        assert r.status_code == 409 and r.json()["error"] == "idempotency_key_reused"

    def test_missing_key_is_400(self, api, accounts):
        r = api.post("/api/entries/", ENTRY, format="json")
        assert r.status_code == 400 and r.json()["error"] == "invalid_entry"

    def test_unbalanced_is_400(self, api, accounts):
        body = {
            **ENTRY,
            "lines": [{"account": "6100", "debit": "10.00"}, {"account": "1000", "credit": "9.99"}],
        }
        r = post_entry(api, body)
        assert r.status_code == 400 and r.json()["error"] == "unbalanced_entry"

    @pytest.mark.parametrize(
        "line",
        [
            {"account": "6100", "debit": 10.5},  # float
            {"account": "6100", "debit": "10.005"},  # sub-cent
            {"account": "6100", "debit": "-1.00"},
            {"account": "6100"},  # neither side
            {"account": "6100", "debit": "1.00", "credit": "1.00"},  # both
        ],
    )
    def test_bad_lines_are_400(self, api, accounts, line):
        body = {**ENTRY, "lines": [line, {"account": "1000", "credit": "10.50"}]}
        assert post_entry(api, body).status_code == 400

    def test_closed_period_is_409(self, api, accounts):
        services.close_period(date(2025, 3, 31), actor="t")
        r = post_entry(api)
        assert r.status_code == 409 and r.json()["error"] == "period_closed"

    def test_no_update_or_delete(self, api, accounts):
        pk = post_entry(api).json()["id"]
        assert api.put(f"/api/entries/{pk}/", ENTRY, format="json").status_code == 405
        assert api.patch(f"/api/entries/{pk}/", {"memo": "x"}, format="json").status_code == 405
        assert api.delete(f"/api/entries/{pk}/").status_code == 405

    def test_list_and_filters(self, api, post):
        post(date(2025, 1, 1), dr("1000", 1), cr("3000", 1))
        post(date(2025, 2, 1), dr("6100", 1), cr("1000", 1))
        post(date(2025, 3, 1), dr("6100", 1), cr("2000", 1))
        assert api.get("/api/entries/").json()["count"] == 3
        r = api.get("/api/entries/", {"start": "2025-02-01", "end": "2025-02-28"}).json()
        assert r["count"] == 1
        assert api.get("/api/entries/", {"account": "6100"}).json()["count"] == 2
        newest_first = [e["entry_date"] for e in api.get("/api/entries/").json()["results"]]
        assert newest_first == ["2025-03-01", "2025-02-01", "2025-01-01"]

    def test_reverse(self, api, accounts):
        pk = post_entry(api).json()["id"]
        r = api.post(f"/api/entries/{pk}/reverse/", {"entry_date": "2025-03-02"}, format="json")
        assert r.status_code == 201, r.json()
        assert r.json()["reverses"] == pk
        assert r.json()["lines"][0]["credit"] == "3800.00"
        assert api.get(f"/api/entries/{pk}/").json()["reversed_by"] == r.json()["id"]
        again = api.post(f"/api/entries/{pk}/reverse/", {"entry_date": "2025-03-02"}, format="json")
        assert again.status_code == 200  # default key replays
        other = api.post(
            f"/api/entries/{pk}/reverse/", {}, format="json", HTTP_IDEMPOTENCY_KEY="another"
        )
        assert other.status_code == 409 and other.json()["error"] == "already_reversed"


class TestPeriodsAndAudit:
    def test_close_and_list(self, api, accounts):
        r = api.post(
            "/api/periods/", {"closed_through": "2025-01-31", "note": "Jan"}, format="json"
        )
        assert r.status_code == 201 and r.json()["closed_by"] == "alice"
        r = api.post("/api/periods/", {"closed_through": "2025-01-15"}, format="json")
        assert r.status_code == 409
        assert [p["closed_through"] for p in api.get("/api/periods/").json()] == ["2025-01-31"]

    def test_audit_events(self, api, accounts):
        post_entry(api)
        events = api.get("/api/audit-events/").json()["results"]
        assert events[0]["action"] == "entry.posted" and events[0]["actor"] == "alice"


class TestReports:
    @pytest.fixture
    def books(self, post):
        post(date(2025, 1, 1), dr("1000", 1000_00), cr("3000", 1000_00))
        post(date(2025, 1, 2), dr("1000", 250_50), cr("4000", 250_50))
        post(date(2025, 1, 3), dr("6100", 100_25), cr("2000", 100_25))

    def test_trial_balance(self, api, books):
        r = api.get("/api/reports/trial-balance/", {"as_of": "2025-12-31"}).json()
        assert r["balanced"] and r["total_debits"] == r["total_credits"] == "1350.75"
        assert r["rows"][0] == {
            "code": "1000",
            "name": "Cash",
            "type": "asset",
            "debit": "1250.50",
            "credit": None,
        }

    def test_income_statement(self, api, books):
        r = api.get(
            "/api/reports/income-statement/", {"start": "2025-01-01", "end": "2025-01-31"}
        ).json()
        assert r["income"]["total"] == "250.50"
        assert r["expenses"]["rows"] == [{"code": "6100", "name": "Rent", "amount": "100.25"}]
        assert r["net_income"] == "150.25"

    def test_income_statement_bad_range(self, api, books):
        r = api.get("/api/reports/income-statement/", {"start": "2025-02-01", "end": "2025-01-01"})
        assert r.status_code == 400

    def test_balance_sheet(self, api, books):
        r = api.get("/api/reports/balance-sheet/", {"as_of": "2025-12-31"}).json()
        assert r["balanced"]
        assert r["assets"]["total"] == r["total_liabilities_and_equity"] == "1250.50"

    def test_bad_date(self, api, db):
        assert api.get("/api/reports/balance-sheet/", {"as_of": "31/12/2025"}).status_code == 400

    def test_defaults_to_today(self, api, db):
        for url in ("trial-balance", "income-statement", "balance-sheet"):
            assert api.get(f"/api/reports/{url}/").status_code == 200


def test_money_field_round_trip():
    from ledger.api import MoneyField

    field = MoneyField()
    assert field.to_internal_value("12.34") == 1234
    assert field.to_representation(1234) == "12.34"
