"""Application-level concurrency, idempotency and restart for conversion attribution."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from service.application import Application
from service.domain import workflow


JOURNEY = "north-pass"
NORTH = "north-district"
EAST = "east-district"
RIDER = "a1" * 32


class ConversionDurability(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "conversion.sqlite3"
        self.reopen()
        self.call("create_journey", journey=JOURNEY, default_plan="standard",
                  markets=[NORTH, EAST])
        self.call("configure_seed", journey=JOURNEY, allocation_seed="commute-demo-seed-77")

    def reopen(self):
        self.app = Application(
            self.path, workflow.configure, workflow.ACTIONS,
            getattr(workflow, "REPLAY_ACTIONS", ()),
        )

    def call(self, name, *, request_id=None, **data):
        return self.app.dispatch(name, data, request_id)[0]

    def view(self, event, market, seen_at, request_id=None):
        return self.call("record_purchase_view", request_id=request_id,
                         journey=JOURNEY, view_event=event, rider_hash=RIDER,
                         market=market, route_plan="express-purchase", seen_at=seen_at)

    def pay(self, order, paid_at, request_id=None):
        return self.call("record_conversion_order", request_id=request_id,
                         journey=JOURNEY, order_ref=order, rider_hash=RIDER,
                         paid_at=paid_at)
    def test_concurrent_backfill_and_payment_commit_once_each(self):
        self.view("view-1", NORTH, 100)
        barrier = Barrier(2)

        def backfill():
            barrier.wait(timeout=10)
            return self.view("view-late", EAST, 150, request_id="backfill-key")

        def payment():
            barrier.wait(timeout=10)
            return self.pay("order-1", 200, request_id="payment-key")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda fn: fn(), (backfill, payment)))
        self.assertEqual(len(results), 2)

        # Whichever commits first, retries with the same keys never duplicate.
        _, back_replayed = self.app.dispatch(
            "record_purchase_view",
            {"journey": JOURNEY, "view_event": "view-late", "rider_hash": RIDER,
             "market": EAST, "route_plan": "express-purchase", "seen_at": 150},
            "backfill-key")
        _, pay_replayed = self.app.dispatch(
            "record_conversion_order",
            {"journey": JOURNEY, "order_ref": "order-1", "rider_hash": RIDER,
             "paid_at": 200}, "payment-key")
        self.assertTrue(back_replayed)
        self.assertTrue(pay_replayed)
        order = self.call("read_conversion_order", journey=JOURNEY, order_ref="order-1")
        self.assertEqual(len([e for e in order["ledger"] if e["kind"] == "booking"]), 1)
        self.assertEqual(self.call("conversion_summary", journey=JOURNEY)
                         ["total_net_conversions"], 1)

    def test_restart_reconstructs_pending_and_settled_attribution(self):
        self.view("view-1", NORTH, 100)
        self.pay("order-1", 200)
        self.view("view-late", EAST, 150)
        self.call("request_attribution_adjustment", journey=JOURNEY, order_ref="order-1")
        self.call("confirm_attribution_adjustment",
                  journey=JOURNEY, order_ref="order-1", party=NORTH)
        self.reopen()
        # One side confirmed before restart: still pending, booking still counts.
        pending = {cell["market"]: cell["net_conversions"]
                   for cell in self.call("conversion_summary", journey=JOURNEY)["cells"]}
        self.assertEqual(pending[NORTH], 1)
        self.assertEqual(pending.get(EAST, 0), 0)
        self.call("confirm_attribution_adjustment",
                  journey=JOURNEY, order_ref="order-1", party=EAST)
        self.reopen()
        summary = {cell["market"]: cell["net_conversions"]
                   for cell in self.call("conversion_summary", journey=JOURNEY)["cells"]}
        self.assertEqual(summary, {EAST: 1, NORTH: 0})
        self.assertEqual(
            self.call("verify_conversion_chain", journey=JOURNEY, order_ref="order-1"),
            {"valid": True, "checked": 3, "break_entry_id": None})

    def test_parallel_confirmation_retries_settle_a_single_adjustment(self):
        self.view("view-1", NORTH, 100)
        self.pay("order-1", 200)
        self.view("view-late", EAST, 150)
        self.call("request_attribution_adjustment", journey=JOURNEY, order_ref="order-1")
        self.call("confirm_attribution_adjustment",
                  journey=JOURNEY, order_ref="order-1", party=NORTH)

        def confirm_new(_):
            return self.app.dispatch(
                "confirm_attribution_adjustment",
                {"journey": JOURNEY, "order_ref": "order-1", "party": EAST},
                "new-side-key")

        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(confirm_new, range(8)))
        # Exactly one confirmation applied; the rest replayed the same receipt.
        applied = [body for body, replayed in replies if not replayed]
        self.assertEqual(len(applied), 1)
        self.assertTrue(all(body["status"] == "effective" for body, _ in replies))
        # Net conversion count stays exactly one across both markets.
        self.assertEqual(self.call("conversion_summary", journey=JOURNEY)
                         ["total_net_conversions"], 1)
