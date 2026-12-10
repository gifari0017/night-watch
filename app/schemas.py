"""Validate incoming deliveries before handing them to a session."""

from datetime import date, datetime
import re

OUTGOING = frozenset(("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"))
INCOMING = frozenset(("SALARY_CREDIT", "REMITTANCE_IN"))
MONEY = OUTGOING | INCOMING
CUSTOMER = {
    "id": str, "segment": ("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
    "age_band": ("18-25", "26-35", "36-45", "46-59", "60+"),
    "account_age_days": int, "last_active_days": int, "avg_monthly_out": int,
    "home_geo": str,
}
RULESET = {
    "version": str,
    "default": {
        "decision": ("APPROVE", "HOLD", "DECLINE"),
        "reason": ("NONE", "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
                   "CARD_TESTING", "DORMANT_REACTIVATION"),
    },
    "rules": [{"id": str, "priority": int, "enabled": bool, "text": str}],
}
PAYEE = {"account_id": str, "bank": str, "name": str}
MONEY_FIELDS = {"customer": CUSTOMER, "account_id": str, "amount": int}
FIELDS = {
    "SESSION_START": {"config": {
        "night_start": datetime, "night_end": datetime, "hold_capacity_per_hour": int,
        "gap_timeout_ms": int, "accounts": [{"account_id": str, "customer_id": str, "balance": int}],
        "rules": RULESET,
    }},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": RULESET},
    "LOGIN": {"customer": CUSTOMER, "device_id": str, "geo": str, "success": bool},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": str, "new_device_id": str},
    "SIM_SWAP": {"customer": CUSTOMER},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": str, "method": str},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": PAYEE},
    "ANALYST_VERDICT": {"ref_seq": int, "verdict": ("FRAUD", "LEGIT")},
    "TRANSFER": {**MONEY_FIELDS, "rail": ("NPSB", "BEFTN", "RTGS", "INTERNAL"),
                 "device_id": str, "geo": str, "counterparty": {**PAYEE, "first_seen": date}},
    "MFS_CASHOUT": {**MONEY_FIELDS, "agent_id": str, "geo": str},
    "CARD_TXN": {**MONEY_FIELDS, "card_id": str, "entry_mode": ("ONLINE", "POS"),
                 "merchant": {"id": str, "category": str, "country": str}},
    "BILL_PAY": {**MONEY_FIELDS, "biller_category": str},
    "SALARY_CREDIT": {**MONEY_FIELDS, "source": str},
    "REMITTANCE_IN": {**MONEY_FIELDS, "source_country": str},
}


class InvalidDelivery(ValueError):
    pass


def validate_fields(data, fields):
    if not isinstance(data, dict):
        raise InvalidDelivery("INVALID_FIELD")
    for key, spec in fields.items():
        if key not in data or (data[key] is None and key != "first_seen"):
            raise InvalidDelivery("MISSING_FIELD")
        value = data[key]
        if isinstance(spec, dict):
            validate_fields(value, spec)
        elif isinstance(spec, list):
            if not isinstance(value, list):
                raise InvalidDelivery("INVALID_FIELD")
            for item in value:
                validate_fields(item, spec[0])
        elif isinstance(spec, tuple):
            if value not in spec:
                raise InvalidDelivery("INVALID_FIELD")
        elif spec is datetime or spec is date:
            validate_date(value, spec)
        elif type(value) is not spec:
            raise InvalidDelivery("INVALID_FIELD")
        elif spec is int and key != "priority":
            minimum = 1 if key in {"amount", "seq", "ref_seq"} else 0
            if value < minimum:
                raise InvalidDelivery("INVALID_FIELD")


def validate_date(value, spec):
    if value is None and spec is date:
        return
    pattern = r"\d{4}-\d{2}-\d{2}"
    if spec is datetime:
        pattern += r"T\d{2}:\d{2}:\d{2}\+06:00"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise InvalidDelivery("INVALID_FIELD")
    try:
        spec.fromisoformat(value)
    except ValueError as exc:
        raise InvalidDelivery("INVALID_FIELD") from exc


def validate(event):
    if not isinstance(event, dict):
        raise InvalidDelivery("MALFORMED_JSON")
    validate_fields(event, {"session_id": str, "seq": int, "type": str,
                            "ts": datetime, "received_at": datetime})
    kind = event["type"]
    if kind not in FIELDS:
        raise InvalidDelivery("UNKNOWN_TYPE")
    validate_fields(event, FIELDS[kind])
    if kind in {"TRANSFER", "MFS_CASHOUT"} and event.get("memo") is not None:
        validate_fields(event, {"memo": str})
    if event["received_at"] < event["ts"]:
        raise InvalidDelivery("INVALID_FIELD")
    if kind == "SESSION_START" and event["seq"] != 1:
        raise InvalidDelivery("INVALID_FIELD")
