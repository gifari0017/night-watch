"""Published built-ins and history queries from Rule Language section 2."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from app.schemas import FIELDS, OUTGOING


def path(event, name):
    value = event
    for part in name.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def event_paths(fields, prefix="event."):
    for key, spec in fields.items():
        yield prefix + key
        if isinstance(spec, dict):
            yield from event_paths(spec, prefix + key + ".")


EVENT_FACTS = frozenset(
    name for fields in FIELDS.values() for name in event_paths(fields)
) | {"event.session_id", "event.seq", "event.type", "event.ts", "event.received_at", "event.memo"}

ACCOUNT = "account_id"
CUSTOMER = "customer.id"
PAYEE = "counterparty.account_id"
CARD = "card_id"
DEVICE = "device_id"


@dataclass(frozen=True)
class Query:
    types: str | frozenset
    key: str
    minutes: int | None = None
    aggregate: str = "count"
    field: str = "amount"
    include_current: bool = False
    where: Callable = lambda event: True

    def value(self, event, history, now):
        key = path(event, self.key)
        if key is None:
            return None
        types = {self.types} if isinstance(self.types, str) else self.types
        candidates = (*history, event) if self.include_current else history
        rows = []
        for row in candidates:
            if row["type"] not in types or path(row, self.key) != key or not self.where(row):
                continue
            elapsed = (now - datetime.fromisoformat(row["ts"])).total_seconds()
            if elapsed >= 0 and (self.minutes is None or elapsed <= self.minutes * 60):
                rows.append((row, int(elapsed // 60)))
        if self.aggregate == "count":
            return len(rows)
        if self.aggregate == "since":
            return rows[-1][1] if rows else None
        if self.aggregate == "latest":
            return path(rows[-1][0], self.field) if rows else None
        values = [path(row, self.field) for row, _ in rows]
        if self.aggregate == "distinct":
            return len({(type(value), value) for value in values if value is not None})
        numbers = [value for value in values if type(value) is int]
        if self.aggregate == "sum":
            return sum(numbers)
        return max(numbers, default=None)


def failed(event):
    return event["success"] is False


FEATURES = {
    "agents_90m": Query("MFS_CASHOUT", ACCOUNT, 90, "distinct", "agent_id", True),
    "bills_20m": Query("BILL_PAY", ACCOUNT, 20),
    "card_30m": Query("CARD_TXN", CARD, 30),
    "card_cnt_5m": Query("CARD_TXN", CARD, 5),
    "card_count_10m": Query("CARD_TXN", CARD, 10),
    "card_max_120m": Query("CARD_TXN", CARD, 120, "max", include_current=True),
    "card_max_30m": Query("CARD_TXN", CARD, 30, "max"),
    "card_txn_15m": Query("CARD_TXN", CARD, 15),
    "cash_count_60m": Query("MFS_CASHOUT", CUSTOMER, 60),
    "cash_max_45m": Query("MFS_CASHOUT", ACCOUNT, 45, "max"),
    "cashouts_10m": Query("MFS_CASHOUT", ACCOUNT, 10),
    "cp_senders_30m": Query("TRANSFER", PAYEE, 30, "distinct", ACCOUNT, True),
    "cust_amt_60m": Query(frozenset(("TRANSFER", "LOGIN")), CUSTOMER, 60, "sum"),
    "dev_big_60m": Query(frozenset(("TRANSFER", "MFS_CASHOUT")), DEVICE, 60,
                        where=lambda e: e["amount"] >= 10000),
    "dev_fail_30m": Query("LOGIN", DEVICE, 30, where=failed),
    "dev_people_60m": Query(frozenset(("LOGIN", "TRANSFER")), DEVICE, 60, "distinct", CUSTOMER),
    "devices_60m": Query("LOGIN", CUSTOMER, 60, "distinct", DEVICE),
    "failed_25m": Query("LOGIN", CUSTOMER, 25, where=failed),
    "last_memo": Query("TRANSFER", ACCOUNT, aggregate="latest", field="memo"),
    "last_out_memo": Query(frozenset(("TRANSFER", "MFS_CASHOUT")), ACCOUNT, aggregate="latest", field="memo"),
    "last_reset_method": Query("PASSWORD_RESET", CUSTOMER, aggregate="latest", field="method"),
    "mins_since_device_change": Query("DEVICE_CHANGE", CUSTOMER, aggregate="since"),
    "mins_since_fail": Query("LOGIN", CUSTOMER, aggregate="since", where=failed),
    "mins_since_login": Query("LOGIN", CUSTOMER, aggregate="since", where=lambda e: e["success"] is True),
    "mins_since_out": Query(OUTGOING, ACCOUNT, aggregate="since"),
    "mins_since_reset": Query("PASSWORD_RESET", CUSTOMER, aggregate="since"),
    "mins_since_sim_swap": Query("SIM_SWAP", CUSTOMER, aggregate="since"),
    "new_device": Query("DEVICE_CHANGE", CUSTOMER, aggregate="latest", field="new_device_id"),
    "out_cnt_60m": Query(OUTGOING, ACCOUNT, 60),
    "out_new_sum_90m": Query("TRANSFER", ACCOUNT, 90, "sum", where=lambda e: path(e, "counterparty.first_seen") is None),
    "out_sum_30m_inc": Query(OUTGOING, ACCOUNT, 30, "sum", include_current=True),
    "payers_60m": Query("TRANSFER", PAYEE, 60, "distinct", ACCOUNT),
    "senders_15m": Query("TRANSFER", PAYEE, 15, "distinct", ACCOUNT, True),
    "senders_to_cp_60m": Query("TRANSFER", PAYEE, 60, "distinct", ACCOUNT, True),
    "small_card_10m": Query("CARD_TXN", CARD, 10, where=lambda e: e["amount"] <= 100),
    "tr_max_60m": Query("TRANSFER", ACCOUNT, 60, "max"),
}
FEATURES.update({f"failed_logins_{n}m": Query("LOGIN", CUSTOMER, n, where=failed) for n in (20, 30, 45, 60)})
FEATURES.update({f"out_count_{n}m": Query(OUTGOING, ACCOUNT, n) for n in (10, 15, 20, 25, 30)})
FEATURES.update({f"out_sum_{n}m": Query(OUTGOING, ACCOUNT, n, "sum") for n in (15, 30, 60, 90)})


def beneficiary_age(event, history, now):
    for row in reversed(history):
        if (row["type"] == "BENEFICIARY_ADD"
                and path(row, CUSTOMER) == path(event, CUSTOMER)
                and path(row, "beneficiary.account_id") == path(event, PAYEE)):
            return int((now - datetime.fromisoformat(row["ts"])).total_seconds() // 60)
    return None


BUILTINS = {
    "account.balance": lambda e, h, t, b, p: b,
    "txn.hour": lambda e, h, t, b, p: t.hour,
    "txn.geo_is_home": lambda e, h, t, b, p: e["geo"] == path(e, "customer.home_geo") if "geo" in e else None,
    "txn.amount_pct_of_monthly_avg": lambda e, h, t, b, p: e["amount"] * 100 // max(1, path(e, "customer.avg_monthly_out")),
    "counterparty.is_new": lambda e, h, t, b, p: path(e, "counterparty.first_seen") is None,
    "counterparty.first_seen_days": lambda e, h, t, b, p: (
        (t.date() - date.fromisoformat(e["counterparty"]["first_seen"])).days
        if e["counterparty"]["first_seen"] is not None else None
    ),
    "counterparty.confirmed_fraud": lambda e, h, t, b, p: path(e, PAYEE) in p,
    "counterparty.mins_since_beneficiary_add": lambda e, h, t, b, p: beneficiary_age(e, h, t),
}
REPORTED_FACTS = frozenset(BUILTINS) | {f"f.{name}" for name in FEATURES}


def resolve(name, event, history, now, balance, fraud_payees):
    if name in EVENT_FACTS:
        return path(event, name.removeprefix("event."))
    if name in BUILTINS:
        if name.startswith("counterparty.") and event["type"] != "TRANSFER":
            return None
        return BUILTINS[name](event, history, now, balance, fraud_payees)
    if name.startswith("f.") and name[2:] in FEATURES:
        return FEATURES[name[2:]].value(event, history, now)
    return None
