"""Fiscal-year fixes for python-accounting.

python-accounting labels each Reporting Period by the calendar year in which
the fiscal year *starts* (Oct 2025 - Sep 2026 is period 2025), but several
places in the library use the plain calendar year instead.  That is harmless
for January year-ends and wrong for every other fiscal year start.  This
module patches those places at import time:

* The current Reporting Period is chosen by fiscal year, not calendar year.
* Report/balance date ranges resolve to the fiscal year containing the date.
* Balance sheet accounts carry forward across fiscal years, and unclosed
  prior-year profit rolls into Retained Earnings, so reports stay correct
  after the year turns over (the library only carries balances forward via
  manually entered opening Balance records, which DynaBooks does not use).
* Periods stay OPEN until DynaBooks' Year-End Close marks them CLOSED, so a
  company catching up on prior years can post any transaction type.
* A transaction dated exactly at the start of a period (midnight on the first
  day) is nudged one second later instead of being rejected.

Import this module once, after ``config.configure_database()``.
"""

import contextvars
import functools
from datetime import datetime, timedelta

from sqlalchemy import event, func, select
from sqlalchemy.orm.session import Session

from python_accounting.config import config
from python_accounting.database.accounting_functions import AccountingFunctionsMixin
from python_accounting.database.event_listeners import EventListenersMixin
from python_accounting.exceptions import MissingEntityError
from python_accounting.models import Account, Balance, Entity, Ledger, ReportingPeriod, Transaction

import python_accounting.models.account as _account_mod
import python_accounting.models.category as _category_mod
import python_accounting.reports.aging_schedule as _aging_mod
import python_accounting.reports.balance_sheet as _bs_mod
import python_accounting.reports.cashflow_statement as _cf_mod
import python_accounting.reports.income_statement as _is_mod
import python_accounting.reports.trial_balance as _tb_mod


def fiscal_year(entity, date=None):
    """Return the fiscal year label (year the fiscal year starts) for a date."""
    return ReportingPeriod.date_year(date or datetime.today(), entity)


def fiscal_year_start(entity, year):
    """Return the first moment of the given fiscal year."""
    return datetime(year, entity.year_start, 1)


def _year_period(session, year):
    return session.scalars(
        select(ReportingPeriod)
        .where(ReportingPeriod.calendar_year == year)
        .where(ReportingPeriod.entity_id == session.entity.id)
        .execution_options(ignore_isolation=True)
    ).first()


def ensure_reporting_period(session, year):
    """Return the Reporting Period for a fiscal year, creating it if missing.

    New periods are created OPEN without demoting earlier periods; DynaBooks
    closes years explicitly through Year-End Close.
    """
    existing = _year_period(session, year)
    if existing:
        return existing

    past_periods = (
        session.query(ReportingPeriod)
        .filter(ReportingPeriod.entity_id == session.entity.id)
        .with_entities(func.count())  # pylint: disable=not-callable
        .execution_options(ignore_isolation=True)
        .scalar()
    )
    # The library refuses to insert a second OPEN period, so insert it as
    # ADJUSTING and open it once it has an id.
    period = ReportingPeriod(
        calendar_year=year,
        period_count=past_periods + 1,
        entity_id=session.entity.id,
        status=ReportingPeriod.Status.ADJUSTING,
    )
    session.add(period)
    session.flush()
    period.status = ReportingPeriod.Status.OPEN
    session.flush()
    return period


def _set_reporting_period(self):
    self.entity.reporting_period = ensure_reporting_period(
        self, fiscal_year(self.entity)
    )
    self.commit()


def _set_session_entity(self, object_):
    if not hasattr(self, "entity") or self.entity is None:
        if isinstance(object_, Entity):
            self.entity = object_
        elif object_.entity_id is None:
            raise MissingEntityError
        else:
            self.entity = self.get(Entity, object_.entity_id)

    if (
        self.entity.reporting_period is None
        or self.entity.reporting_period.calendar_year != fiscal_year(self.entity)
    ):
        self._set_reporting_period()


def get_dates(session, start_date=None, end_date=None):
    """Fiscal-year aware replacement for python_accounting.utils.dates.get_dates."""
    end_date = datetime.today() if not end_date else end_date
    period = ReportingPeriod.get_period(session, end_date)
    period_start = period.interval()["start"]
    start_date = period_start if not start_date else start_date

    return (
        start_date,
        end_date.replace(hour=23, minute=59, second=59, microsecond=999999),
        period_start,
        period.id,
    )


# The date the library is currently computing balances as at.  Account methods
# call opening_balance(session, end_date.year), passing the calendar year; this
# lets opening_balance translate that into the correct fiscal year.
_as_of = contextvars.ContextVar("dynabooks_as_of", default=None)


def _with_as_of(method, end_date_index):
    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        end_date = kwargs.get("end_date")
        if end_date is None and len(args) > end_date_index:
            end_date = args[end_date_index]
        token = _as_of.set(end_date or datetime.today())
        try:
            return method(*args, **kwargs)
        finally:
            _as_of.reset(token)

    return wrapper


_INCOME_TYPES = {
    Account.AccountType[t]
    for t in config.reports["trial_balance"]["sections"]["INCOME_STATEMENT"]["account_types"]
}


def _ledger_total(session, account_ids, currency_id, before, since=None):
    """Net debit balance of ledger postings to the accounts in [since, before)."""
    query = (
        session.query(func.sum(Ledger.amount))  # pylint: disable=not-callable
        .filter(Ledger.currency_id == currency_id)
        .filter(Ledger.transaction_date < before)
    )
    if since is not None:
        query = query.filter(Ledger.transaction_date >= since)
    query = (
        query
        .filter(Ledger.post_account_id.in_(account_ids))
        .filter(Ledger.entity_id == session.entity.id)
    )
    return (
        query.filter(Ledger.entry_type == Balance.BalanceType.DEBIT).scalar() or 0
    ) - (
        query.filter(Ledger.entry_type == Balance.BalanceType.CREDIT).scalar() or 0
    )


def retained_earnings_account(session):
    """Find the Retained Earnings equity account."""
    return (
        session.query(Account)
        .filter(
            Account.entity_id == session.entity.id,
            Account.account_type == Account.AccountType.EQUITY,
        )
        .filter(Account.name.ilike("%retained%"))
        .order_by(Account.id)
        .first()
    )


_original_opening_balance = Account.opening_balance


def _opening_balance(self, session, year=None):
    as_of = _as_of.get()
    if year is not None and as_of is not None and year == as_of.year:
        year = fiscal_year(session.entity, as_of)

    # Opening Balance records entered for the period itself
    amount = _original_opening_balance(self, session, year)
    if self.account_type in _INCOME_TYPES:
        return amount

    period = (
        _year_period(session, year) if year else session.entity.reporting_period
    )
    if period is None:
        return amount
    start = period.interval()["start"]

    # Balance sheet accounts carry everything posted in earlier fiscal years
    amount += _ledger_total(session, [self.id], self.currency_id, start)

    # Prior-year profit not yet closed by Year-End Close rolls into Retained
    # Earnings (closed years net to zero, so nothing is counted twice).
    re_account = retained_earnings_account(session)
    if re_account is not None and re_account.id == self.id:
        income_ids = session.scalars(
            select(Account.id).filter(Account.account_type.in_(_INCOME_TYPES))
        ).all()
        if income_ids:
            amount += _ledger_total(session, income_ids, self.currency_id, start)
    return amount


def section_balances(
    session, account_types, start_date=None, end_date=None, full_balance=True,
):
    """Replacement for Account.section_balances.

    The library computes the part of the opening balance between the period
    start and the report start with balance_movement(), which runs to the end
    of the start *day*, so transactions on the report's first day were counted
    in both the opening balance and the movement.  Split at the exact moment.
    """
    balances = dict(opening=0, movement=0, closing=0, categories={})

    start_date, end_date, period_start, _ = get_dates(session, start_date, end_date)

    for account in session.scalars(
        select(Account).filter(Account.account_type.in_(account_types))
    ).all():
        account.opening = account.opening_balance(session, end_date.year)
        if start_date > period_start:
            account.opening += _ledger_total(
                session, [account.id], account.currency_id, start_date, period_start,
            )
        movement = account.balance_movement(session, start_date, end_date)
        account.closing = account.opening + movement if full_balance else movement
        account.movement = movement * -1  # cashflow statement display
        if account.closing != 0 or account.movement != 0:
            category_id, category_name = (
                (0, Account.AccountType[account.account_type.name].value)
                if account.category is None
                else (account.category_id, account.category.name)
            )
            if category_name in balances["categories"]:
                balances["categories"][category_name]["total"] += account.closing
                balances["categories"][category_name]["accounts"].append(account)
            else:
                balances["categories"][category_name] = dict(
                    id=category_id, total=account.closing, accounts=[account],
                )
            balances["opening"] += account.opening
            balances["movement"] += account.movement
            balances["closing"] += account.closing
    return balances


_original_validate = Transaction.validate


def _validate(self, session):
    if self.transaction_date is not None and session.entity is not None:
        try:
            period = ReportingPeriod.get_period(session, self.transaction_date)
        except Exception:  # pylint: disable=broad-except
            period = None
        if period is not None and self.transaction_date == period.interval()["start"]:
            self.transaction_date = self.transaction_date + timedelta(seconds=1)
    return _original_validate(self, session)


def _apply():
    event.remove(Session, "transient_to_pending", EventListenersMixin._set_session_entity)
    EventListenersMixin._set_session_entity = _set_session_entity
    event.listen(Session, "transient_to_pending", _set_session_entity)
    AccountingFunctionsMixin._set_reporting_period = _set_reporting_period

    for module in (_account_mod, _category_mod, _aging_mod, _bs_mod, _cf_mod, _is_mod, _tb_mod):
        module.get_dates = get_dates

    Account.opening_balance = _opening_balance
    Account.closing_balance = _with_as_of(Account.closing_balance, 2)
    Account.statement = _with_as_of(Account.statement, 3)
    Account.section_balances = staticmethod(_with_as_of(section_balances, 3))
    Transaction.validate = _validate


_apply()
