"""Apply valid deliveries to one simulated night in sequence order."""

from collections import Counter
from datetime import datetime
import json

from app.features import REPORTED_FACTS, resolve
from app.rules import CompilationError, Outcome, Ruleset, compile_rules
from app.schemas import INCOMING, MONEY


def response(decision="ACK", reasons=None, matched=None, actions=None):
    return {"decision": decision, "reason_codes": reasons or ["NONE"],
            "matched_rules": matched or [], "actions": actions or []}


class Ledger:
    def __init__(self, config):
        self.balances = {row["account_id"]: row["balance"] for row in config["accounts"]}
        self.capacity = config["hold_capacity_per_hour"]
        self.rules = Ruleset(Outcome(**config["rules"]["default"]))
        self.rule_keys = set()
        self.frozen = set()
        self.history = {}
        self.holds = set()
        self.hourly_holds = Counter()
        self.fraud_payees = set()

    def process(self, event):
        kind = event["type"]
        status, body = 200, response()
        if kind in {"SESSION_START", "RULES_UPDATE"}:
            source = event["config"]["rules"] if kind == "SESSION_START" else event["rules"]
            try:
                rules = compile_rules(source)
            except CompilationError:
                status, body = 422, {"error": "COMPILATION_FAILED"}
            else:
                self.rules, self.rule_keys = rules, rules.keys()
        elif kind == "ANALYST_VERDICT":
            self.verdict(event)
        elif kind in MONEY:
            body = self.money(event)
        self.history[event["seq"]] = event
        return status, body

    def verdict(self, event):
        ref = event["ref_seq"]
        prior = self.history.get(ref)
        if prior is None:
            return
        fraud = event["verdict"] == "FRAUD"
        if fraud and prior["type"] == "TRANSFER":
            self.fraud_payees.add(prior["counterparty"]["account_id"])
        if ref in self.holds:
            self.holds.remove(ref)
            if fraud:
                self.balances[prior["account_id"]] += prior["amount"]
            else:
                self.credit_internal(prior)

    def credit_internal(self, event):
        if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
            self.balances[event["counterparty"]["account_id"]] += event["amount"]

    def money(self, event):
        account, amount = event["account_id"], event["amount"]
        balance = self.balances[account]
        if event["type"] in INCOMING:
            self.balances[account] += amount
            body = response("APPROVE")
            explanation = "Incoming funds credited."
        elif account in self.frozen:
            body = response("DECLINE", ["ACCOUNT_FROZEN"])
            explanation = "The source account is frozen."
        elif balance < amount:
            body = response("DECLINE", ["INSUFFICIENT_FUNDS"])
            explanation = "The amount exceeds the available balance."
        else:
            body, explanation = self.apply_rules(event, account, amount, balance)
        return {**body, "balance_after": self.balances[account], "explanation": explanation}

    def apply_rules(self, event, account, amount, balance):
        now = datetime.fromisoformat(event["ts"])
        facts = {name: resolve(name, event, self.history.values(), now, balance, self.fraud_payees)
                 for name in sorted(self.rule_keys)}
        decision, reasons, matched, freeze = self.rules.evaluate(facts)
        hour = (now.date(), now.hour)
        if decision == "HOLD":
            if self.hourly_holds[hour] >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                self.hourly_holds[hour] += 1
                self.holds.add(event["seq"])
        actions = []
        if decision == "DECLINE" and freeze:
            self.frozen.add(account)
            actions.append({"type": "FREEZE", "account_id": account})
        if decision in {"APPROVE", "HOLD"}:
            self.balances[account] -= amount
        if decision == "APPROVE":
            self.credit_internal(event)
        reported = {name: value for name, value in facts.items() if name in REPORTED_FACTS}
        basis = ", ".join(matched) if matched else "the ruleset default"
        explanation = f"{decision} by {basis} ({', '.join(reasons)})."
        if facts:
            explanation += " Facts: " + json.dumps(facts) + "."
        return {**response(decision, reasons, matched, actions), "facts": reported}, explanation
