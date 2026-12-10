"""Buffer out-of-order deliveries and serialize each session's commits."""

import asyncio
from dataclasses import dataclass
import json

from app.ledger import Ledger
from app.schemas import MONEY


def error(status, code):
    return status, {"error": code}


@dataclass
class Delivery:
    event: dict
    payload: str
    result: asyncio.Future


class Session:
    def __init__(self, config):
        self.ledger = Ledger(config)
        self.timeout = config["gap_timeout_ms"] / 1000
        self.next_seq = 1
        self.pending = {}
        self.completed = {}
        self.committer = None
        self.changed = asyncio.Event()

    async def accept(self, event):
        if event["type"] in MONEY:
            required = [event["account_id"]]
            if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
                required.append(event["counterparty"]["account_id"])
            if any(account not in self.ledger.balances for account in required):
                return error(400, "UNKNOWN_ACCOUNT")

        seq = event["seq"]
        payload = json.dumps(event, sort_keys=True, ensure_ascii=True)
        # This block has no await. In one worker, admission and publication
        # are atomic with respect to the committer and other requests.
        existing = self.completed.get(seq) or self.pending.get(seq)
        if existing:
            if existing.payload != payload:
                return error(409, "PAYLOAD_MISMATCH")
            return await asyncio.shield(existing.result)
        if seq < self.next_seq:
            return error(409, "STALE_SEQ")
        delivery = Delivery(event, payload, asyncio.get_running_loop().create_future())
        self.pending[seq] = delivery
        self.changed.set()
        if self.committer is None:
            self.committer = asyncio.create_task(self.commit())
        return await asyncio.shield(delivery.result)

    async def commit(self):
        loop = asyncio.get_running_loop()
        deadline = None
        try:
            while self.pending:
                delivery = self.pending.pop(self.next_seq, None)
                if delivery is not None:
                    result = self.ledger.process(delivery.event)
                    self.completed[self.next_seq] = delivery
                    self.next_seq += 1
                    delivery.result.set_result(result)
                    deadline = None
                    continue
                if deadline is None:
                    deadline = loop.time() + self.timeout
                remaining = deadline - loop.time()
                if remaining <= 0:
                    self.next_seq = min(self.pending)
                    deadline = None
                    continue
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), remaining)
                except TimeoutError:
                    pass
        finally:
            self.committer = None


class Sessions:
    def __init__(self):
        self.sessions = {}

    async def accept(self, event):
        key = event["session_id"]
        session = self.sessions.get(key)
        if session is None:
            if event["type"] != "SESSION_START":
                return error(400, "UNKNOWN_SESSION")
            session = self.sessions[key] = Session(event["config"])
        return await session.accept(event)
