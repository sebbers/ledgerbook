from datetime import date

import pytest

from ledger import services
from ledger.models import JournalEntry, PeriodClose
from ledger.templatetags.ledger_tags import money, pct

from .conftest import cr, dr


@pytest.fixture
def browser(client, user):
    client.force_login(user)
    return client


@pytest.fixture
def books(post):
    post(date(2025, 1, 1), dr("1000", 1000_00), cr("3000", 1000_00), memo="Capital")
    post(date(2025, 2, 1), dr("6100", 300_00), cr("1000", 300_00), memo="Rent Feb")
    return post(date(2025, 3, 1), dr("1100", 50_00), cr("4000", 50_00), memo="Invoice")


def test_login_required(client, db):
    r = client.get("/")
    assert r.status_code == 302 and r["Location"].startswith("/login/")


@pytest.mark.parametrize(
    "url",
    [
        "/",
        "/accounts/",
        "/accounts/1000/",
        "/entries/",
        "/entries/?q=rent&page=1",
        "/reports/trial-balance/",
        "/reports/income-statement/",
        "/reports/balance-sheet/",
        "/periods/",
        "/audit/",
        "/accounts/?as_of=bad",
        "/entries/?start=2025-02-01&end=2025-02-28",
    ],
)
def test_pages_render(browser, books, url):
    assert browser.get(url).status_code == 200


def test_dashboard_on_empty_ledger(browser, accounts):
    r = browser.get("/")
    assert r.status_code == 200 and b"No entries yet" in r.content


def test_entry_detail_and_404s(browser, books):
    assert b"Invoice" in browser.get(f"/entries/{books.pk}/").content
    assert browser.get("/entries/999999/").status_code == 404
    assert browser.get("/accounts/9999/").status_code == 404


def test_htmx_returns_fragment(browser, books):
    full = browser.get("/reports/balance-sheet/?as_of=2025-12-31")
    frag = browser.get("/reports/balance-sheet/?as_of=2025-12-31", HTTP_HX_REQUEST="true")
    assert b"<html" in full.content and b"<html" not in frag.content
    assert b"Assets = Liabilities + Equity" in frag.content


def test_entries_search(browser, books):
    r = browser.get("/entries/?start=2025-01-01&end=2025-12-31&q=rent", HTTP_HX_REQUEST="true")
    assert b"Rent Feb" in r.content and b"Capital" not in r.content


def test_reverse_from_ui(browser, books):
    r = browser.post(f"/entries/{books.pk}/reverse/", {"entry_date": "2025-03-05", "memo": ""})
    assert r.status_code == 204
    rev = JournalEntry.objects.get(reverses=books)
    assert r["HX-Redirect"] == f"/entries/{rev.pk}/"
    again = browser.post(f"/entries/{books.pk}/reverse/", {"entry_date": "bad"})
    assert again.status_code == 200 and b"already been reversed" in again.content


def test_close_period_from_ui(browser, books):
    r = browser.post("/periods/", {"closed_through": "2025-01-31", "note": "Jan"}, follow=True)
    assert b"Books closed through 2025-01-31" in r.content
    r = browser.post("/periods/", {"closed_through": "2025-01-15"}, follow=True)
    assert b"a new close must be later" in r.content
    r = browser.post("/periods/", {"closed_through": ""}, follow=True)
    assert b"Pick a date" in r.content
    assert PeriodClose.objects.count() == 1
    assert services.closed_through() == date(2025, 1, 31)


def test_template_filters():
    assert money(None) == "" and money(-150) == "(1.50)"
    assert pct(50, 200) == 25 and pct(-50, 200) == 25 and pct(5, 0) == 0 and pct(500, 100) == 100
