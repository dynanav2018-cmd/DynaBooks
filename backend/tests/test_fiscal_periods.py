"""Fiscal-year tests: non-January year starts and books starting in a prior year."""

from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine

import backend.config  # noqa: F401  (applies backend.fiscal_periods)
from backend.company_manager import _create_reporting_periods
from backend.fiscal_periods import fiscal_year
from backend.models import CustomBase
from backend.services.closing import perform_closing, preview_closing
from backend.services.seeder import CHART_OF_ACCOUNTS

from python_accounting.database.session import get_session
from python_accounting.models import Account, Base, Currency, Entity, LineItem, Tax
from python_accounting.models.reporting_period import ReportingPeriod
from python_accounting.reports import BalanceSheet, IncomeStatement, TrialBalance
from python_accounting.transactions import ClientInvoice, JournalEntry


YEAR_START = 10  # October


@pytest.fixture(scope="module")
def session():
    eng = create_engine("sqlite://", echo=False).execution_options(
        include_deleted=False, ignore_isolation=False,
    )
    Base.metadata.create_all(eng)
    CustomBase.metadata.create_all(eng)
    s = get_session(eng)

    entity = Entity(name="Fiscal Test Ltd", year_start=YEAR_START, locale="en_CA")
    s.add(entity)
    s.flush()
    cad = Currency(name="Canadian Dollar", code="CAD", entity_id=entity.id)
    s.add(cad)
    s.flush()
    entity.currency_id = cad.id
    s.commit()

    for name, account_type, spec_code in CHART_OF_ACCOUNTS:
        s.add(Account(
            name=name, account_type=account_type, currency_id=cad.id,
            entity_id=entity.id, description=f"Spec #{spec_code}",
        ))
        s.flush()
    s.commit()

    gst = s.query(Account).filter(Account.account_type == Account.AccountType.CONTROL).first()
    s.add(Tax(name="GST", code="GST", rate=5, account_id=gst.id, entity_id=entity.id))
    s.commit()

    _create_reporting_periods(s, fiscal_year(entity) - 1)
    yield s
    s.close()


def _first_year(session):
    return fiscal_year(session.entity) - 1


def test_fiscal_year_labels():
    entity = Entity(name="x", year_start=YEAR_START)
    assert fiscal_year(entity, datetime(2025, 10, 1)) == 2025
    assert fiscal_year(entity, datetime(2026, 9, 30)) == 2025
    # The library used to roll Oct-start companies into the next year on Jan 1
    assert fiscal_year(entity, datetime(2027, 1, 15)) == 2026


def test_prior_year_periods_created(session):
    first = _first_year(session)
    periods = (
        session.query(ReportingPeriod).order_by(ReportingPeriod.calendar_year).all()
    )
    assert [(p.calendar_year, p.period_count) for p in periods] == [
        (first, 1), (first + 1, 2),
    ]
    assert all(p.status == ReportingPeriod.Status.OPEN for p in periods)
    assert session.entity.reporting_period.calendar_year == first + 1


def test_opening_journal_on_first_day(session):
    """An opening balance journal dated the first day of the year posts."""
    first = _first_year(session)
    bank = session.query(Account).filter(
        Account.account_type == Account.AccountType.BANK).first()
    capital = session.query(Account).filter(
        Account.account_type == Account.AccountType.EQUITY,
        ~Account.name.ilike("%retained%"),
    ).first()

    je = JournalEntry(
        narration="Opening balances",
        transaction_date=datetime(first, YEAR_START, 1),
        account_id=bank.id, entity_id=session.entity.id, credited=False,
    )
    session.add(je)
    session.flush()
    line = LineItem(narration="Opening", account_id=capital.id,
                    amount=Decimal("1000"), entity_id=session.entity.id)
    session.add(line)
    session.flush()
    je.line_items.add(line)
    session.flush()
    je.post(session)
    session.commit()

    assert je.transaction_date.date() == datetime(first, YEAR_START, 1).date()
    assert je.transaction_no.startswith("JN01/")


def test_prior_year_invoice_and_reports(session):
    """Prior-year activity posts and carries into the current year's reports."""
    first = _first_year(session)
    receivable = session.query(Account).filter(
        Account.account_type == Account.AccountType.RECEIVABLE).first()
    revenue = session.query(Account).filter(
        Account.account_type == Account.AccountType.OPERATING_REVENUE).first()

    invoice = ClientInvoice(
        narration="Prior year sale", transaction_date=datetime(first + 1, 3, 15),
        account_id=receivable.id, entity_id=session.entity.id,
    )
    session.add(invoice)
    session.flush()
    line = LineItem(narration="Service", account_id=revenue.id,
                    amount=Decimal("500"), entity_id=session.entity.id)
    session.add(line)
    session.flush()
    invoice.line_items.add(line)
    session.flush()
    invoice.post(session)
    session.commit()

    # Mid first year (a date in January-September)
    mid = datetime(first + 1, 3, 31)
    bs = BalanceSheet(session, mid)
    assert bs.start_date == datetime(first, YEAR_START, 1)
    assert bs.result_amounts["NET_ASSETS"] == Decimal("1500")

    year_end = datetime(first + 1, YEAR_START - 1, 30)
    income = IncomeStatement(session, datetime(first, YEAR_START, 1, 0, 0, 1), year_end)
    assert income.result_amounts["NET_PROFIT"] == Decimal("500")

    # Current (second) fiscal year: balances carry forward, profit in RE
    today_bs = BalanceSheet(session)
    assert today_bs.result_amounts["NET_ASSETS"] == Decimal("1500")
    assert today_bs.result_amounts["TOTAL_EQUITY"] == Decimal("1500")
    tb = TrialBalance(session)
    assert tb.result_amounts["DEBIT"] == tb.result_amounts["CREDIT"]
    re_account = session.query(Account).filter(Account.name.ilike("%retained%")).first()
    assert re_account.closing_balance(session) == Decimal("-500")


def test_close_oldest_year_first(session):
    first = _first_year(session)
    preview = preview_closing(session)
    assert preview["period"]["calendar_year"] == first
    assert preview["net_income"] == 500.0

    perform_closing(session)
    periods = {p.calendar_year: p.status for p in session.query(ReportingPeriod).all()}
    assert periods[first] == ReportingPeriod.Status.CLOSED
    assert periods[first + 1] == ReportingPeriod.Status.OPEN

    # Closing entries move the profit into RE without double counting
    re_account = session.query(Account).filter(Account.name.ilike("%retained%")).first()
    assert re_account.closing_balance(session) == Decimal("-500")
    bs = BalanceSheet(session)
    assert bs.result_amounts["TOTAL_EQUITY"] == Decimal("1500")
    tb = TrialBalance(session)
    assert tb.result_amounts["DEBIT"] == tb.result_amounts["CREDIT"]
