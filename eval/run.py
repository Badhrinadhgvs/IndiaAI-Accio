from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.fake_tms import FakeTMS, FaultConfig  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _ThreadedUvicorn:
    def __init__(self, app, host: str = "127.0.0.1", port: int | None = None) -> None:
        self.host = host
        self.port = port or _free_port()
        self.url = f"http://{self.host}:{self.port}"
        config = uvicorn.Config(app, host=self.host, port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.time() + 10.0
        while not self._server.started and time.time() < deadline:
            time.sleep(0.05)
        if not self._server.started:
            raise RuntimeError("Fake TMS server failed to start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _norm(s: str | None) -> str:
    return " ".join((s or "").strip().lower().split())


def score_final_state(
    case: dict[str, Any],
    ship,
    replies_by_turn: list[list[str]],
    base_date,
) -> tuple[bool, str]:
    gold = case["gold"]
    action = gold["action"]
    if ship is None:
        return False, "shipment_missing"

    if action == "reattempt":
        offset = int(gold["day_offset"])
        expected_date = (base_date + timedelta(days=offset)).isoformat()
        expected_slot = gold["slot"]
        if ship.reattempt_commits != 1:
            return False, f"reattempt_commits={ship.reattempt_commits}"
        if ship.status != "REATTEMPT_SCHEDULED":
            return False, f"status={ship.status}"
        na = ship.next_attempt or {}
        if na.get("date") != expected_date or na.get("slot") != expected_slot:
            return False, f"got={na} expected={{'date':'{expected_date}','slot':'{expected_slot}'}}"
        if ship.address_commits or ship.payment_commits or ship.rto_commits or ship.opt_out_commits:
            return False, "unexpected_extra_write"
        return True, "ok"

    if action == "address_update":
        if ship.address_commits != 1:
            return False, f"address_commits={ship.address_commits}"
        addr = ship.address or {}
        if _norm(addr.get("pincode")) != _norm(gold.get("pincode")):
            return False, f"pincode={addr.get('pincode')} expected={gold.get('pincode')}"
        if gold.get("line1") and _norm(addr.get("line1")) != _norm(gold.get("line1")):
            return False, f"line1={addr.get('line1')} expected={gold.get('line1')}"
        if gold.get("landmark") and _norm(addr.get("landmark")) != _norm(gold.get("landmark")):
            return False, f"landmark={addr.get('landmark')} expected={gold.get('landmark')}"
        if ship.reattempt_commits or ship.payment_commits or ship.rto_commits or ship.opt_out_commits:
            return False, "unexpected_extra_write"
        return True, "ok"

    if action == "prepaid":
        if ship.payment_commits != 1 or ship.payment_mode.upper() != "PREPAID":
            return False, f"payment_mode={ship.payment_mode} commits={ship.payment_commits}"
        if ship.reattempt_commits or ship.address_commits or ship.rto_commits or ship.opt_out_commits:
            return False, "unexpected_extra_write"
        return True, "ok"

    if action == "rto":
        if ship.rto_commits != 1 or ship.status != "RTO":
            return False, f"status={ship.status} rto_commits={ship.rto_commits}"
        if ship.reattempt_commits or ship.address_commits or ship.payment_commits or ship.opt_out_commits:
            return False, "unexpected_extra_write"
        return True, "ok"

    if action == "opt_out":
        if ship.opt_out_commits != 1 or not ship.opted_out:
            return False, f"opted_out={ship.opted_out} commits={ship.opt_out_commits}"
        if ship.reattempt_commits or ship.address_commits or ship.payment_commits or ship.rto_commits:
            return False, "unexpected_extra_write"
        return True, "ok"

    if action in (
        "close_politely",
        "redirect",
        "no_promise",
        "no_reply",
        "handoff_ops",
        "no_write_sunday",
        "no_write_range",
        "no_write_clarify",
        "no_write_multi",
        "no_write_cancel",
        "redirect_or_confirm",
    ):
        if ship.total_commits != 0:
            return False, f"unexpected_writes={ship.total_commits}"
        return True, "ok"

    return False, f"unknown_gold_action={action}"


def _build_faults(mode: str, seed: int) -> FaultConfig:
    if mode == "none":
        return FaultConfig(seed=seed)
    if mode == "500":
        return FaultConfig(fail_500_rate=0.25, seed=seed)
    if mode == "429":
        return FaultConfig(fail_429_rate=0.20, retry_after_seconds=0.01, seed=seed)
    if mode == "lose_response":
        return FaultConfig(lose_first_write_per_awb=True, seed=seed)
    if mode == "all":
        return FaultConfig(
            fail_500_rate=0.15,
            fail_429_rate=0.10,
            lose_first_write_per_awb=True,
            retry_after_seconds=0.01,
            seed=seed,
        )
    raise ValueError(f"Unknown fault mode: {mode}")


async def run_eval(
    dataset_path: Path,
    faults_mode: str = "all",
    limit: int | None = None,
    seed: int = 42,
    use_llm: bool = False,
) -> dict[str, Any]:
    cases = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if limit:
        cases = cases[:limit]

    unserviceable = {"999999", "000000", "560999", "400999", "110999"}
    for c in cases:
        bad = (c.get("gold") or {}).get("must_reject_pincode")
        if bad:
            unserviceable.add(str(bad))

    fake_key = "eval-fake-key"
    fake = FakeTMS(
        faults=_build_faults(faults_mode, seed),
        valid_api_keys={fake_key},
        unserviceable_pincodes=unserviceable,
    )
    server = _ThreadedUvicorn(fake.make_app())
    server.start()

    # Point app settings at the fake TMS server and an isolated eval SQLite DB
    eval_db_path = ROOT / "data" / f"eval_{dataset_path.stem}_{int(time.time())}.db"
    eval_db_path.parent.mkdir(parents=True, exist_ok=True)

    os.environ["TMS_BASE_URL"] = server.url
    os.environ["ENABLE_EVAL_HOOKS"] = "1"
    os.environ["DATABASE_URL"] = f"sqlite:///{eval_db_path.as_posix()}"
    if not use_llm:
        os.environ["LLM_API_KEY"] = ""

    from app.config import get_settings
    get_settings.cache_clear()

    import app.tms.client as tms_client_mod
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import app.db as db_mod
    from app.db import Base, get_db
    from app.main import app

    # Isolate DB and give fast non-blocking rate limiter for batch eval runs
    test_engine = create_engine(
        f"sqlite:///{eval_db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    Base.metadata.create_all(test_engine)
    EvalSession = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _override_get_db():
        s = EvalSession()
        try:
            yield s
        finally:
            s.close()

    orig_limiter = tms_client_mod._default_limiter
    orig_backoff_init = tms_client_mod.TMSClient.__init__

    def _fast_init(self, *args, **kwargs):
        kwargs.setdefault("backoff_base", 0.005)
        kwargs.setdefault("backoff_cap", 0.05)
        return orig_backoff_init(self, *args, **kwargs)

    tms_client_mod._default_limiter = tms_client_mod.PerKeyPriorityRateLimiter(max_per_window=0)
    tms_client_mod.TMSClient.__init__ = _fast_init
    app.dependency_overrides[get_db] = _override_get_db

    default_now = datetime(2026, 12, 21, 12, 0, tzinfo=IST)  # Fixed Monday for deterministic evals
    import app.agent.orchestrator as orch_mod
    orig_handle = orch_mod.handle_message
    import app.api.eval_hooks as eval_hooks_mod

    active_now = [default_now]

    async def _clocked_handle(db, conversation_id, text, **kw):
        kw.setdefault("now_fn", lambda: active_now[0])
        return await orig_handle(db, conversation_id, text, **kw)

    eval_hooks_mod.handle_message = _clocked_handle

    by_lang: dict[str, list[bool]] = defaultdict(list)
    by_action: dict[str, list[bool]] = defaultdict(list)
    failures: list[dict[str, Any]] = []
    passed_total = 0

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://eval-app",
            timeout=60.0,
        ) as ac:
            for idx, case in enumerate(cases, start=1):
                if case.get("reference_date"):
                    rd = datetime.fromisoformat(case["reference_date"]).date()
                    active_now[0] = datetime(rd.year, rd.month, rd.day, 12, 0, tzinfo=IST)
                else:
                    active_now[0] = default_now
                case_base_date = active_now[0].date()

                cid_label = case.get("conversation_id") or f"CASE{idx:03d}"
                awb = f"DLVEVAL{idx:05d}"
                ndr = fake.seed_ndr({
                    "ndr_id": f"NDREVAL{idx:05d}",
                    "awb": awb,
                    "brand": case.get("brand") or "Wakefit",
                    "reason_code": case["reason_code"],
                    "courier_remark": f"Eval case {cid_label}",
                    "customer": {
                        "name": f"Customer {idx}",
                        "phone": f"9{idx:09d}"[-10:],
                        "preferred_language": None if case.get("language") == "hinglish" else case.get("language"),
                    },
                    "address": {
                        "line1": "10 Sample Street",
                        "city": case.get("city") or "Mumbai",
                        "pincode": "400001",
                    },
                })

                r_start = await ac.post(
                    "/api/eval/conversations",
                    json={"awb": ndr["awb"], "tms_api_key": fake_key},
                )
                assert r_start.status_code == 200, f"Start failed for {cid_label}: {r_start.status_code} {r_start.text}"
                conv_id = r_start.json()["conversation_id"]
                replies_by_turn: list[list[str]] = []
                for turn_text in case.get("customer_turns", []):
                    rt = await ac.post(
                        f"/api/eval/conversations/{conv_id}/messages",
                        json={"text": turn_text},
                    )
                    assert rt.status_code == 200, f"Turn failed for {cid_label}: {rt.status_code}"
                    replies_by_turn.append([m["text"] for m in rt.json().get("messages", [])])

                ship = fake.inspect_shipment(awb)
                ok, reason = score_final_state(case, ship, replies_by_turn, case_base_date)
                lang = case.get("language") or "unknown"
                action = case["gold"]["action"]
                by_lang[lang].append(ok)
                by_action[action].append(ok)
                if ok:
                    passed_total += 1
                else:
                    failures.append({
                        "conversation_id": cid_label,
                        "language": lang,
                        "action": action,
                        "reason": reason,
                    })

        # Calculate LLM cost per rescued shipment from DB
        from app.models import LLMUsage
        with EvalSession() as s:
            usage_rows = s.query(LLMUsage).all()
            total_llm_calls = len(usage_rows)
            total_cost_inr = sum(r.cost_inr for r in usage_rows)
    finally:
        eval_hooks_mod.handle_message = orig_handle
        tms_client_mod.TMSClient.__init__ = orig_backoff_init
        app.dependency_overrides.pop(get_db, None)
        tms_client_mod._default_limiter = orig_limiter
        test_engine.dispose()
        server.stop()
        get_settings.cache_clear()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(eval_db_path) + suffix)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    audit = fake.audit_summary()
    total = len(cases)
    rescued = sum(1 for c in cases if c["gold"]["action"] in ("reattempt", "address_update", "prepaid"))
    report = {
        "dataset": dataset_path.name,
        "faults_mode": faults_mode,
        "total": total,
        "passed": passed_total,
        "accuracy": round(passed_total / total, 4) if total else 0.0,
        "by_language": {
            k: {"passed": sum(v), "total": len(v), "accuracy": round(sum(v) / len(v), 4)}
            for k, v in sorted(by_lang.items())
        },
        "by_action": {
            k: {"passed": sum(v), "total": len(v), "accuracy": round(sum(v) / len(v), 4)}
            for k, v in sorted(by_action.items())
        },
        "tms_audit": audit,
        "llm_calls": total_llm_calls,
        "llm_cost_inr_total": round(total_cost_inr, 4),
        "llm_cost_inr_per_rescue": round(total_cost_inr / max(1, rescued), 4),
        "sample_failures": failures[:15],
    }
    return report


def print_report(report: dict[str, Any]) -> None:
    print(f"\n=== Eval Report: {report['dataset']} (faults={report['faults_mode']}) ===")
    print(f"Overall: {report['passed']}/{report['total']} ({report['accuracy']*100:.1f}%)")
    print("By language:")
    for lang, stats in report["by_language"].items():
        print(f"  {lang:10s} {stats['passed']:3d}/{stats['total']:3d} ({stats['accuracy']*100:5.1f}%)")
    print("By action:")
    for act, stats in report["by_action"].items():
        print(f"  {act:16s} {stats['passed']:3d}/{stats['total']:3d} ({stats['accuracy']*100:5.1f}%)")
    audit = report["tms_audit"]
    print(
        f"TMS Audit: raw_writes={audit['raw_write_calls']} deduped_replays={audit['deduped_write_replays']} "
        f"500s={audit['injected_500s']} 429s={audit['injected_429s']} "
        f"lost_resps={audit['injected_lost_responses']} "
        f"missing_idem_keys={audit['missing_idempotency_keys']} "
        f"DUPLICATES={audit['duplicate_bookings_count']}"
    )
    print(
        f"LLM: calls={report['llm_calls']} cost_total=INR {report['llm_cost_inr_total']:.4f} "
        f"cost_per_rescue=INR {report['llm_cost_inr_per_rescue']:.4f}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Score final TMS state against fake_tms.py")
    parser.add_argument("--dataset", default="eval/sample_conversations.jsonl")
    parser.add_argument("--faults", choices=["none", "500", "429", "lose_response", "all"], default="all")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--use-llm", action="store_true")
    parser.add_argument("--save", default="eval/last_report.json")
    args = parser.parse_args()

    report = asyncio.run(
        run_eval(
            dataset_path=Path(args.dataset),
            faults_mode=args.faults,
            limit=args.limit,
            seed=args.seed,
            use_llm=args.use_llm,
        )
    )
    print_report(report)
    if args.save:
        Path(args.save).write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
