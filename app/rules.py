"""Typed rule evaluation and a conservative local compiler for desk English."""

from dataclasses import dataclass
from functools import lru_cache
import json
import operator
import re
import unicodedata

from app.features import REPORTED_FACTS

REASONS = {
    "as an account takeover": "ACCOUNT_TAKEOVER",
    "as mule activity": "MULE_ACTIVITY",
    "as a social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "as card testing": "CARD_TESTING",
    "as a dormant reactivation": "DORMANT_REACTIVATION",
    "with no fraud reason": "NONE",
}
ORDER = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
NUMERIC = {"gte": operator.ge, "lte": operator.le, "gt": operator.gt, "lt": operator.lt}
QUOTE = re.compile(r'"(?:[^"\\]|\\.)*"')


@dataclass(frozen=True)
class Leaf:
    fact: str
    op: str
    value: object = None

    def matches(self, facts):
        actual = facts.get(self.fact)
        if self.op == "is_missing":
            return actual is None
        if actual is None:
            return False
        if self.op in NUMERIC:
            return type(actual) is int and type(self.value) is int and NUMERIC[self.op](actual, self.value)
        if self.op in {"eq", "neq"}:
            return type(actual) is type(self.value) and (actual == self.value) == (self.op == "eq")
        if self.op in {"in", "not_in"}:
            present = any(type(actual) is type(item) and actual == item for item in self.value)
            return present == (self.op == "in")
        if self.op == "contains_any":
            return isinstance(actual, str) and any(normalize(word) in normalize(actual) for word in self.value)
        return False

    def keys(self):
        return {self.fact}


def normalize(value):
    return unicodedata.normalize("NFC", value).lower()


@dataclass(frozen=True)
class Group:
    op: str
    children: tuple["Condition", ...]

    def matches(self, facts):
        matches = (child.matches(facts) for child in self.children)
        if self.op == "not":
            return not next(matches)
        return all(matches) if self.op == "all" else any(matches)

    def keys(self):
        return set().union(*(child.keys() for child in self.children))


Condition = Leaf | Group


@dataclass(frozen=True)
class Outcome:
    decision: str
    reason: str
    freeze: bool = False


@dataclass(frozen=True)
class Rule:
    id: str
    condition: Condition
    outcome: Outcome
    stop: bool


@dataclass(frozen=True)
class Ruleset:
    default: Outcome
    rules: tuple[Rule, ...] = ()

    def keys(self):
        return set().union(*(rule.condition.keys() for rule in self.rules))

    def evaluate(self, facts):
        matched = []
        for rule in self.rules:
            if rule.condition.matches(facts):
                matched.append(rule)
                if rule.stop:
                    break
        if not matched:
            return self.default.decision, [self.default.reason], [], False
        decision = max((r.outcome.decision for r in matched), key=ORDER.__getitem__)
        reasons = list(dict.fromkeys(r.outcome.reason for r in matched if r.outcome.reason != "NONE"))
        freeze = any(r.outcome.decision == "DECLINE" and r.outcome.freeze for r in matched)
        return decision, reasons or ["NONE"], [r.id for r in matched], freeze


class CompilationError(ValueError):
    pass


# Expand spoken aliases independently of rule IDs and thresholds.
ALIASES = {
    "the amount": "event.amount",
    "the transfer amount": "event.amount",
    "the available balance": "account.balance",
    "the available account balance": "account.balance",
    "the hour in dhaka": "txn.hour",
    "the dhaka hour": "txn.hour",
    "the memo": "event.memo",
    "the transfer rail": "event.rail",
    "the event type": "event.type",
    "the customer's segment": "event.customer.segment",
    "the customer's age band": "event.customer.age_band",
    "the customer's account age in days": "event.customer.account_age_days",
    "the days since the customer's last activity": "event.customer.last_active_days",
    "the customer's average monthly outgoing amount": "event.customer.avg_monthly_out",
    "the merchant's category": "event.merchant.category",
    "the merchant's country": "event.merchant.country",
    "the biller category": "event.biller_category",
    "the entry mode": "event.entry_mode",
    "whether the payee is new": "counterparty.is_new",
    "whether the payee is confirmed fraud": "counterparty.confirmed_fraud",
    "whether the transaction is in the customer's home geo": "txn.geo_is_home",
    "the amount as a percentage of the customer's monthly average": "txn.amount_pct_of_monthly_avg",
    "the minutes since the customer's last sim swap": "f.mins_since_sim_swap",
    "the minutes since the customer's last password reset": "f.mins_since_reset",
    "the minutes since the customer's last device change": "f.mins_since_device_change",
    "the latest password reset method": "f.last_reset_method",
    "the latest transfer memo": "f.last_memo",
    "the days since the customer first paid this payee": "counterparty.first_seen_days",
    "the minutes since the customer last added this payee as a beneficiary": "counterparty.mins_since_beneficiary_add",
    "the customer's latest new device": "f.new_device",
    "the latest outgoing transfer or mfs cash-out memo": "f.last_out_memo",
    "the minutes since the customer's last failed login": "f.mins_since_fail",
    "the minutes since the customer's last successful login": "f.mins_since_login",
    "the minutes since the account's last outgoing payment": "f.mins_since_out",
    "the risk score": "undefined:risk score",
    "the customer's risk score": "undefined:risk score",
}
ALIASES_BY_LENGTH = sorted(ALIASES, key=len, reverse=True)
EVENT_TYPES = {
    "transfer": "TRANSFER", "mfs cash-out": "MFS_CASHOUT", "card payment": "CARD_TXN",
    "bill payment": "BILL_PAY", "login": "LOGIN", "sim swap": "SIM_SWAP",
    "incoming remittance": "REMITTANCE_IN", "salary credit": "SALARY_CREDIT",
    "password reset": "PASSWORD_RESET", "device change": "DEVICE_CHANGE",
    "beneficiary add": "BENEFICIARY_ADD", "analyst verdict": "ANALYST_VERDICT",
}

TYPE = re.compile(r"(?:it is|it's|this is) an? (" + "|".join(EVENT_TYPES) + r")")
NEW_PAYEE = re.compile(r"(?:it is|it's|this is) a transfer to a payee (?:they|this customer|the customer) (?:have|has) never paid before")
SIM = re.compile(r"(?:the customer's latest sim swap was|(?:the customer's|their) sim was swapped) (.+?) minutes ago (or less|or more)")
FAILED = re.compile(r"the customer has failed to log in (.+?) times? in the (\d+) minutes before this (?:one|event)")
PAYMENT_TYPES = r"\((?:a )?transfer(?:s)?, mfs cash-out(?:s)?, card payment(?:s)?(?:,)? or bill payment(?:s)?\)"
SENT = re.compile(r"(?:the|this) account (?:has )?already (?:sent|made) (.+?) outgoing payments? " + PAYMENT_TYPES +
                  r" in the (\d+) minutes before this (?:one|event)")
WINDOW = r" in the (\d+) minutes before this (?:one|event)"
FEATURE_PHRASES = (
    (r"the number of (?:earlier )?failed logins (?:of|for|by) the same customer" + WINDOW,
     {25: "failed_25m", **{n: f"failed_logins_{n}m" for n in (20, 30, 45, 60)}}),
    (r"the number of (?:earlier )?failed logins (?:on|from) the same device" + WINDOW,
     {30: "dev_fail_30m"}),
    (r"the number of (?:earlier )?card payments (?:on|of|from) the same card" + WINDOW,
     {5: "card_cnt_5m", 10: "card_count_10m", 15: "card_txn_15m", 30: "card_30m"}),
    (r"the number of (?:earlier )?bill payments (?:of|from) the same account" + WINDOW,
     {20: "bills_20m"}),
    (r"the number of (?:earlier )?mfs cash-outs (?:of|from) the same account" + WINDOW,
     {10: "cashouts_10m"}),
    (r"the number of (?:earlier )?mfs cash-outs (?:of|by) the same customer" + WINDOW,
     {60: "cash_count_60m"}),
    (r"the number of (?:earlier )?outgoing payments " + PAYMENT_TYPES + r" (?:of|from) the same account" + WINDOW,
     {60: "out_cnt_60m", **{n: f"out_count_{n}m" for n in (10, 15, 20, 25, 30)}}),
    (r"the (?:sum|total) (?:of the amounts|amount) of (?:earlier )?outgoing payments "
     + PAYMENT_TYPES + r" (?:of|from) the same account" + WINDOW,
     {n: f"out_sum_{n}m" for n in (15, 30, 60, 90)}),
)
COMPARATORS = (
    ("is not equal to ", "neq"), ("is something other than ", "neq"),
    ("is equal to ", "eq"), ("equals ", "eq"), ("is ", "eq"),
)


def threshold(text):
    text = re.sub(r"\s+(?:taka|minutes?)\b", "", text)
    patterns = (
        (r"at least (-?\d+)|(-?\d+) or more", "gte"),
        (r"no more than (-?\d+)|(-?\d+) or less", "lte"),
        (r"more than (-?\d+)", "gt"), (r"less than (-?\d+)", "lt"),
    )
    for pattern, op in patterns:
        match = re.fullmatch(pattern, text)
        if match:
            return op, int(next(value for value in match.groups() if value is not None))
    raise CompilationError(text)


def literal(text, quoted, fact):
    text = re.sub(r"^the (?:number|string) ", "", text.strip())
    if text in quoted:
        return quoted[text]
    if fact == "event.type" and text in EVENT_TYPES:
        return EVENT_TYPES[text]
    if re.fullmatch(r"-?\d+(?: taka| minutes?)?", text):
        return int(text.split()[0])
    if text in {"true", "false", "null"}:
        return json.loads(text)
    enums = {"elderly customers": "ELDERLY", "aged 60 or more": "60+",
             "online": "ONLINE", "at a point of sale": "POS"}
    if text in enums:
        return enums[text]
    if text in {"npsb", "beftn", "rtgs", "internal", "student", "salaried", "business",
                "elderly", "expat family", "general", "pos", "fraud", "legit"}:
        return text.upper().replace(" ", "_")
    if re.fullmatch(r"(?:18-25|26-35|36-45|46-59|60\+)", text):
        return text
    raise CompilationError(text)


def published_feature(name):
    keyword = f"f.{name}"
    return keyword if keyword in REPORTED_FACTS else f"undefined:{name}"


def comparison(fact, clause, quoted):
    if clause == "is missing or null":
        return Leaf(fact, "is_missing")
    for prefix, op in (("contains any of these, ignoring case", "contains_any"),
                       ("is one of", "in"), ("is none of", "not_in")):
        if clause.startswith(prefix + " ") or clause.startswith(prefix + ":"):
            items = clause[len(prefix):].lstrip(": ").removeprefix("these: ")
            if re.fullmatch(r"an empty list of values, which is (?:never|always) true", items):
                return Leaf(fact, op, ())
            values = tuple(literal(item, quoted, fact) for item in re.split(r",\s*(?:or |and )?| (?:or|and) ", items))
            if op == "contains_any" and any(not isinstance(value, str) for value in values):
                raise CompilationError(clause)
            return Leaf(fact, op, values)
    for prefix, op in COMPARATORS:
        if clause.startswith(prefix):
            try:
                return Leaf(fact, op, literal(clause[len(prefix):], quoted, fact))
            except CompilationError:
                break
    return Leaf(fact, *threshold(clause.removeprefix("is ")))


def atom(text, quoted):
    if NEW_PAYEE.fullmatch(text):
        return Leaf("counterparty.is_new", "eq", True)
    if match := TYPE.fullmatch(text):
        return Leaf("event.type", "eq", EVENT_TYPES[match[1]])
    if match := SIM.fullmatch(text):
        return Leaf("f.mins_since_sim_swap", *threshold(f"{match[1]} {match[2]}"))
    if match := FAILED.fullmatch(text):
        name = "failed_25m" if match[2] == "25" else f"failed_logins_{match[2]}m"
        return Leaf(published_feature(name), *threshold(match[1]))
    if match := SENT.fullmatch(text):
        name = "out_cnt_60m" if match[2] == "60" else f"out_count_{match[2]}m"
        return Leaf(published_feature(name), *threshold(match[1]))
    for pattern, windows in FEATURE_PHRASES:
        if match := re.fullmatch(pattern + r" (.+)", text):
            name = windows.get(int(match[1]))
            fact = published_feature(name) if name else f"undefined:{text[:match.start(2)].strip()}"
            return comparison(fact, match[2], quoted)
    for phrase in ALIASES_BY_LENGTH:
        if text.startswith(phrase + " "):
            return comparison(ALIASES[phrase], text[len(phrase) + 1:], quoted)
    raise CompilationError(text)


def separators(text):
    """Find Boolean separators outside parentheses, leaving quoted values opaque."""
    depth = 0
    for match in re.finditer(r"\(|\)|,?\s+(and|or)\s+|,\s+", text):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif depth == 0:
            yield match


def condition(text, quoted, depth=0):
    if depth > 12:
        raise CompilationError("condition nesting")
    text = text.strip()
    if text.startswith("it is not the case that "):
        return Group("not", (condition(text[24:], quoted, depth + 1),))
    empty = re.fullmatch(r"(all|any) of an empty list of conditions (?:are|is) met, which is (?:always|never) true", text)
    if empty:
        return Group(empty[1], ())
    for prefix, op in (("both ", "all"), ("either ", "any"), ("all of these: ", "all"),
                       ("any one of these: ", "any"), ("the following three things: ", "all")):
        if text.startswith(prefix):
            return compound(text[len(prefix):], quoted, op, depth)
    try:
        return atom(text, quoted)
    except CompilationError:
        return compound(text, quoted, "all", depth)


def compound(text, quoted, op, depth):
    if depth > 12:
        raise CompilationError("condition nesting")
    wanted = "and" if op == "all" else "or"
    for match in separators(text):
        if match[1] not in {wanted, None}:
            continue
        left = text[:match.start()].strip()
        right = text[match.end():].strip()
        try:
            a = condition(left, quoted, depth + 1)
            try:
                b = condition(right, quoted, depth + 1)
            except CompilationError:
                if op != "any":
                    raise
                b = compound(right, quoted, op, depth + 1)
        except CompilationError:
            continue
        return Group(op, (a, b))
    raise CompilationError(text)


OUTCOME = (
    r"(?P<decision>approve|hold|decline) it(?: for the analysts)? "
    r"(?P<reason>" + "|".join(REASONS) + r")(?P<freeze>,? and freeze the account|, freeze the account)?"
)
STOP = r"(?P<stop>don't check any further rules|keep checking the rest)"
IF_RULE = re.compile(r"if (?P<condition>.+?), (?:then )?" + OUTCOME + r",? and " + STOP + r"\.?")
WHEN_RULE = re.compile(OUTCOME + r" when (?:three things come together: )?(?P<condition>.+?)"
                       r"(?:\. once that matches, |,? and )" + STOP + r"\.?")


@lru_cache(maxsize=1024)
def compile_text(source):
    quoted = {}

    def protect(match):
        token = f"§{len(quoted)}§"
        try:
            quoted[token] = json.loads(match[0])
        except ValueError as exc:
            raise CompilationError("invalid quoted value") from exc
        return token

    text = QUOTE.sub(protect, source).lower().replace("’", "'")
    text = " ".join(text.split())
    if '"' in text:
        raise CompilationError("unclosed quote")
    match = IF_RULE.fullmatch(text) or WHEN_RULE.fullmatch(text)
    if not match or (match["freeze"] and match["decision"] != "decline"):
        raise CompilationError(source)
    clause = match["condition"].replace("and on top of both of those either ", "and either ")
    outcome = Outcome(match["decision"].upper(), REASONS[match["reason"]], bool(match["freeze"]))
    return condition(clause, quoted), outcome, match["stop"].startswith("don't")


def compile_rules(source):
    rules = []
    for row in sorted(source["rules"], key=lambda r: (r["priority"], r["id"])):
        if row["enabled"]:
            rules.append(Rule(row["id"], *compile_text(row["text"])))
    return Ruleset(Outcome(**source["default"]), tuple(rules))
