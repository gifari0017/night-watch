#!/usr/bin/env python3
"""Replay the official Night 0 fixture against your own Night Watch API."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import sys
from time import perf_counter, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4


def request(base, route, event=None):
    data = None if event is None else json.dumps(event, ensure_ascii=False).encode()
    headers = {} if data is None else {"Content-Type": "application/json"}
    start = perf_counter()
    req = Request(base + route, data=data, headers=headers)
    try:
        response = urlopen(req, timeout=8)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read()
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"{route} returned non-JSON HTTP {response.code}: {raw[:180]!r}") from exc
        return response.code, body, perf_counter() - start


def same_json(found, wanted):
    return json.dumps(found, sort_keys=True) == json.dumps(wanted, sort_keys=True)


def differences(status, body, expected_status, expected):
    if status != expected_status:
        yield f"HTTP expected {expected_status}, got {status}"
    if not isinstance(body, dict):
        yield f"expected JSON object, got {body!r}"
        return
    for field in ("decision", "reason_codes", "matched_rules", "actions", "error"):
        if field in expected and not same_json(body.get(field), expected[field]):
            yield f"{field}: expected {expected[field]!r}, got {body.get(field)!r}"
    if not same_json(body.get("balance_after"), expected.get("balance_after")):
        yield f"balance_after: expected {expected.get('balance_after')!r}, got {body.get('balance_after')!r}"
    if not same_json(body.get("facts", {}), expected.get("facts", {})):
        yield f"facts: expected {expected.get('facts', {})!r}, got {body.get('facts', {})!r}"
    if "balance_after" in expected and not (
        isinstance(body.get("explanation"), str) and body["explanation"].strip()
    ):
        yield "money response needs a nonempty explanation"


def run_case(base, source, amount=None, reverse_wave=False, duplicate=False):
    entries = deepcopy(source["deliveries"])
    session_id = "S-" + uuid4().hex[:12]
    by_seq = {row["event"]["seq"]: row for row in entries}
    for row in entries:
        row["event"]["session_id"] = session_id
    if amount is not None:
        transfer = by_seq[6]
        transfer["event"]["amount"] = amount
        account = transfer["event"]["account_id"]
        opening = next(
            row["balance"] for row in by_seq[1]["event"]["config"]["accounts"]
            if row["account_id"] == account
        )
        if amount == 49999:
            transfer["body"]["balance_after"] = opening - amount
        elif amount == 50000:
            transfer["body"].update(
                decision="DECLINE",
                matched_rules=["R-ATO-02"],
                actions=[{"type": "FREEZE", "account_id": account}],
                balance_after=opening,
            )

    wave_by_seq = {}
    for wave in source.get("waves", []):
        order = list(wave["order"])
        if reverse_wave:
            order.reverse()
        for seq in order:
            wave_by_seq[seq] = order
    passed = True
    processed = {}
    print(f"\nNight 0 | amount={by_seq[6]['event']['amount']} | session={session_id}")

    def record(seq, result):
        nonlocal passed
        status, body, elapsed = result
        expected = by_seq[seq]
        errors = list(differences(status, body, expected["status"], expected["body"]))
        if elapsed > 8:
            errors.append("exceeded the 8-second request budget")
        print(f"  seq={seq} {elapsed:.3f}s {'FAIL' if errors else 'PASS'}")
        for error in errors:
            print(f"    {error}")
        passed &= not errors
        processed[seq] = (status, body)

    for row in entries:
        seq = row["event"]["seq"]
        if seq in processed:
            continue
        order = wave_by_seq.get(seq)
        if order is None:
            record(seq, request(base, "/decide", row["event"]))
            continue
        print(f"  overlapping delivery order: {order}")
        with ThreadPoolExecutor(max_workers=len(order)) as pool:
            pending = []
            for offset, member in enumerate(order):
                if offset:
                    sleep(0.045)
                pending.append((member, pool.submit(request, base, "/decide", by_seq[member]["event"])))
            for member, future in pending:
                record(member, future.result())
    if duplicate:
        for seq in (2, 6):
            status, body, elapsed = request(base, "/decide", by_seq[seq]["event"])
            ok = elapsed <= 8 and same_json([status, body], list(processed[seq]))
            print(f"  duplicate seq={seq} {elapsed:.3f}s {'PASS' if ok else 'FAIL'}")
            passed &= ok
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_url", help="Your local or deployed service URL")
    parser.add_argument("fixture", type=Path, help="Official Night_Watch_Night_0.json")
    parser.add_argument("--variants", action="store_true", help="Also test swapped arrivals and both threshold values")
    args = parser.parse_args()
    source = json.loads(args.fixture.read_text(encoding="utf-8"))
    base = args.base_url.rstrip("/")
    try:
        status, body, _ = request(base, "/health")
        if status != 200 or not same_json(body, {"status": "ok"}):
            print(f"Health failed: HTTP {status}, {body!r}", file=sys.stderr)
            return 1
        results = [run_case(base, source, duplicate=args.variants)]
        if args.variants:
            results.append(run_case(base, source, reverse_wave=True))
            for amount in (49999, 50000):
                results.append(run_case(base, source, amount=amount))
    except (OSError, ValueError) as exc:
        print(f"Replay stopped: {exc}", file=sys.stderr)
        return 1
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
