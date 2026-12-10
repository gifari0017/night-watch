"""Regression tests for the HTTP contract and bank mechanics."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import unittest
from uuid import uuid4

import httpx

from app.main import app


FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "Night_Watch_Night_0.json").read_text())
EVENTS = {r["event"]["seq"]: r["event"] for r in FIXTURE["deliveries"]}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
HOLD = 'If the amount is at least 100 Taka, hold it as mule activity, and keep checking the rest.'


class NightWatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def send(self, event, status=200):
        reply = await self.client.post("/decide", json=event)
        self.assertEqual(reply.status_code, status, reply.text)
        return reply.json()

    async def start(self, text=None, gap=100, status=200):
        event = deepcopy(EVENTS[1])
        event["session_id"] = uuid4().hex
        config = event["config"]
        config["gap_timeout_ms"] = gap
        config["accounts"][0]["balance"] = 1000
        config["accounts"].append({"account_id": "A-222", "customer_id": "C-222", "balance": 0})
        config["rules"]["rules"] = [] if text is None else [
            {"id": "R", "priority": 10, "enabled": True, "text": text},
        ]
        await self.send(event, status)
        return event

    def event(self, start, seq, kind="TRANSFER", **fields):
        base = deepcopy(EVENTS[6] if kind == "TRANSFER" else EVENTS[7])
        base.update(session_id=start["session_id"], seq=seq, type=kind,
                    ts=f"2026-12-10T23:01:{seq:02d}+06:00",
                    received_at=f"2026-12-10T23:01:{seq:02d}+06:00")
        if kind == "TRANSFER":
            base["amount"] = 100
        base.update(fields)
        return base

    async def test_concurrent_debits(self):
        start = await self.start()
        results = await asyncio.gather(*(self.send(self.event(start, seq)) for seq in range(31, 1, -1)))
        results.reverse()
        self.assertEqual([r["balance_after"] for r in results], list(range(900, -1, -100)) + [0] * 20)
        self.assertEqual([r["decision"] for r in results], ["APPROVE"] * 10 + ["DECLINE"] * 20)

    async def test_gap_and_late_copy(self):
        start = await self.start(gap=110)
        event = self.event(start, 3)
        before = asyncio.get_running_loop().time()
        result = await self.send(event)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - before, 0.1)
        self.assertEqual(result["balance_after"], 900)
        self.assertEqual(await self.send(self.event(start, 2), 409), {"error": "STALE_SEQ"})
        self.assertEqual(await self.send(event), result)

    async def test_invalid_delivery_can_be_replaced(self):
        start = await self.start()
        self.assertEqual(await self.send(self.event(start, 2, amount=True), 400), {"error": "INVALID_FIELD"})
        self.assertEqual(await self.send(self.event(start, 2, account_id="wrong"), 400), {"error": "UNKNOWN_ACCOUNT"})
        self.assertEqual((await self.send(self.event(start, 2)))["balance_after"], 900)

    async def test_session_isolation(self):
        a, b = await asyncio.gather(self.start(), self.start())
        result = await self.send(self.event(a, 2, amount=1000))
        self.assertEqual(result["balance_after"], 0)
        self.assertEqual((await self.send(self.event(b, 2)))["balance_after"], 900)

    async def test_internal_hold_resolution(self):
        for verdict, sender_balance, recipient_balance in (("FRAUD", 1000, 0), ("LEGIT", 900, 100)):
            with self.subTest(verdict=verdict):
                start = await self.start(HOLD)
                cp = {"account_id": "A-222", "name": "Receiver", "bank": "Byte City", "first_seen": None}
                hold = self.event(start, 2, rail="INTERNAL", counterparty=cp)
                self.assertEqual((await self.send(hold))["decision"], "HOLD")
                for seq in (3, 4):
                    self.assertEqual(await self.send(self.event(start, seq, "ANALYST_VERDICT",
                                                               ref_seq=2, verdict=verdict)), ACK)
                self.assertEqual((await self.send(self.event(start, 5, amount=1)))["balance_after"], sender_balance - 1)
                receiver = self.event(start, 6, "SALARY_CREDIT", amount=1, source="Payroll",
                                      account_id="A-222", customer={**EVENTS[6]["customer"], "id": "C-222"})
                self.assertEqual((await self.send(receiver))["balance_after"], recipient_balance + 1)

    async def test_failed_compilation_consumes_seq_and_preserves_live_rules(self):
        start = await self.start("unsupported", status=422)
        self.assertEqual(await self.send(start, 422), {"error": "COMPILATION_FAILED"})
        self.assertEqual((await self.send(self.event(start, 2)))["decision"], "APPROVE")
        rules = deepcopy(start["config"]["rules"])
        rules["rules"][0]["text"] = HOLD
        await self.send(self.event(start, 3, "RULES_UPDATE", rules=rules))
        bad = self.event(start, 4, "RULES_UPDATE", rules=start["config"]["rules"])
        self.assertEqual(await self.send(bad, 422), await self.send(bad, 422))
        self.assertEqual((await self.send(self.event(start, 5)))["decision"], "HOLD")

    async def test_multi_match_aggregation_and_stop(self):
        start = await self.start(HOLD)
        rules = deepcopy(start["config"]["rules"])
        rules["rules"].extend([
            {"id": "A", "priority": 10, "enabled": True, "text":
             "If the amount is at least 100 Taka, approve it with no fraud reason, and keep checking the rest."},
            {"id": "Z", "priority": 20, "enabled": True, "text":
             "If the amount is at least 100 Taka, decline it as card testing and freeze the account, and don't check any further rules."},
            {"id": "later", "priority": 30, "enabled": True, "text":
             "If the available balance is at least 100 Taka, hold it as a dormant reactivation, and keep checking the rest."},
        ])
        await self.send(self.event(start, 2, "RULES_UPDATE", rules=rules))
        result = await self.send(self.event(start, 3))
        self.assertEqual(result["decision"], "DECLINE")
        self.assertEqual(result["matched_rules"], ["A", "R", "Z"])
        self.assertEqual(result["reason_codes"], ["MULE_ACTIVITY", "CARD_TESTING"])
        self.assertEqual(result["facts"], {"account.balance": 1000})
        self.assertEqual(result["actions"], [{"type": "FREEZE", "account_id": "A-113"}])

    async def test_duplicate_pending_and_conflict(self):
        start = await self.start()
        event = self.event(start, 3)
        first = asyncio.create_task(self.send(event))
        duplicate = asyncio.create_task(self.send(event))
        await asyncio.sleep(.01)
        self.assertEqual(await self.send({**event, "amount": 200}, 409), {"error": "PAYLOAD_MISMATCH"})
        await self.send(self.event(start, 2))
        self.assertEqual(await first, await duplicate)
        await self.send(self.event(start, 4, "SESSION_END"))
        self.assertEqual(await self.send(event), await first)
