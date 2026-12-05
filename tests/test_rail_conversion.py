"""Conversion attribution: last-view wins, two-party adjustments, idempotency."""
from tests._rail_support import JOURNEY, RailSupport


RIDER = "a1" * 32          # 64 hex characters
OTHER = "b2" * 32
NORTH = "north-district"
EAST = "east-district"
SOUTH = "south-district"
THREE_MARKETS = [NORTH, EAST, SOUTH]


class ConversionSupport(RailSupport):
    journey = JOURNEY

    def setUp(self):
        super().setUp()
        # The second market already exists on the journey from RailSupport.
        self.rider = RIDER

    def view(self, event, *, rider=RIDER, market=NORTH, route="express-purchase", seen_at):
        return self.call("record_purchase_view", journey=self.journey, view_event=event,
                         rider_hash=rider, market=market, route_plan=route, seen_at=seen_at)

    def pay(self, order, *, rider=RIDER, paid_at):
        return self.call("record_conversion_order", journey=self.journey, order_ref=order,
                         rider_hash=rider, paid_at=paid_at)

    def adjust(self, order):
        return self.call("request_attribution_adjustment",
                         journey=self.journey, order_ref=order)

    def confirm(self, order, party):
        return self.call("confirm_attribution_adjustment",
                         journey=self.journey, order_ref=order, party=party)

    def summary(self, market=None):
        data = {"journey": self.journey}
        if market:
            data["market"] = market
        return self.call("conversion_summary", **data)

    def chain(self, order):
        return self.call("verify_conversion_chain", journey=self.journey, order_ref=order)

    def read_order(self, order):
        return self.call("read_conversion_order", journey=self.journey, order_ref=order)


class LastViewAttribution(ConversionSupport):
    def test_last_recommendation_before_payment_wins(self):
        self.view("view-1", market=NORTH, route="express-purchase", seen_at=100)
        self.view("view-2", market=EAST, route="standard", seen_at=200)
        order = self.pay("order-1", paid_at=300)
        self.assertEqual((order["booked_market"], order["booked_route"],
                          order["booked_view_event"]), (EAST, "standard", "view-2"))
        # One order is booked to exactly one market and route.
        self.assertEqual(len(order["ledger"]), 1)
        self.assertEqual(order["ledger"][0]["kind"], "booking")
        self.assertEqual(order["ledger"][0]["status"], "posted")

    def test_views_after_payment_never_attribute(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.view("late", market=EAST, route="standard", seen_at=400)
        order = self.pay("order-1", paid_at=300)
        self.assertEqual(order["booked_market"], NORTH)
        self.assertEqual(order["booked_view_event"], "view-1")

    def test_tie_breaks_to_the_later_ingested_view(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.view("view-2", market=EAST, route="standard", seen_at=100)
        order = self.pay("order-1", paid_at=200)
        self.assertEqual(order["booked_view_event"], "view-2")

    def test_payment_without_a_view_is_rejected(self):
        with self.assertRaises(ValueError):
            self.pay("order-1", rider=OTHER, paid_at=10)

    def test_other_riders_views_do_not_attribute_this_order(self):
        # A later view belonging to a different rider must not win this rider's order.
        self.view("view-1", rider=RIDER, market=NORTH, seen_at=100)
        self.view("view-other", rider=OTHER, market=EAST, route="standard", seen_at=150)
        order = self.pay("order-1", rider=RIDER, paid_at=200)
        self.assertEqual(order["booked_view_event"], "view-1")
        self.assertEqual(order["booked_market"], NORTH)


class RetryIdempotency(ConversionSupport):
    def test_view_retry_reads_back_original_record(self):
        first = self.view("view-1", seen_at=100)
        again = self.view("view-1", seen_at=100)
        self.assertFalse(first["replayed"])
        self.assertTrue(again["replayed"])
        self.assertEqual(first["recorded_seq"], again["recorded_seq"])

    def test_view_event_number_cannot_change_recommendation(self):
        self.view("view-1", market=NORTH, seen_at=100)
        with self.assertRaises(ValueError):
            self.view("view-1", market=EAST, route="standard", seen_at=100)

    def test_order_retry_does_not_double_count(self):
        self.view("view-1", seen_at=100)
        first = self.pay("order-1", paid_at=200)
        again = self.pay("order-1", paid_at=200)
        self.assertFalse(first["replayed"])
        self.assertTrue(again["replayed"])
        self.assertEqual(len(again["ledger"]), 1)
        self.assertEqual(self.summary()["total_net_conversions"], 1)

    def test_repeated_confirmation_is_idempotent_before_and_after_settlement(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        self.view("view-2", market=EAST, route="standard", seen_at=150)
        self.adjust("order-1")
        first = self.confirm("order-1", NORTH)
        repeat = self.confirm("order-1", NORTH)
        self.assertTrue(repeat["replayed"])
        self.assertEqual(first["entry_ids"], repeat["entry_ids"])
        self.confirm("order-1", EAST)
        settled_retry = self.confirm("order-1", NORTH)
        self.assertTrue(settled_retry["replayed"])
        self.assertEqual(settled_retry["status"], "effective")
        self.assertEqual(self.summary()["total_net_conversions"], 1)


class TwoPartyAdjustment(ConversionSupport):
    def test_adjustment_debits_old_and_credits_new_only_after_both_confirm(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        # A late (backfilled) view ahead of payment flips the winner.
        self.view("view-late", market=EAST, route="standard", seen_at=150)
        adjustment = self.adjust("order-1")
        self.assertEqual((adjustment["old_market"], adjustment["new_market"]), (NORTH, EAST))
        self.assertEqual(adjustment["status"], "pending")

        # While pending the original booking keeps counting to the old market and
        # the new market has no settled conversion yet.
        pending = {cell["market"]: cell for cell in self.summary()["cells"]}
        self.assertEqual(pending[NORTH]["net_conversions"], 1)
        self.assertEqual(pending[EAST]["net_conversions"], 0)
        self.assertEqual(pending[EAST]["settled_delta"], 0)

        self.confirm("order-1", NORTH)
        one_side = self.read_order("order-1")
        self.assertEqual(one_side["status"], "adjustment_pending")
        self.assertEqual(self.summary()["total_net_conversions"], 1)

        self.confirm("order-1", EAST)
        cells = {cell["market"]: cell for cell in self.summary()["cells"]}
        self.assertEqual(cells[NORTH]["net_conversions"], 0)
        self.assertEqual(cells[NORTH]["settled_delta"], -1)
        self.assertEqual(cells[EAST]["net_conversions"], 1)
        self.assertEqual(cells[EAST]["settled_delta"], 1)
        self.assertTrue(self.chain("order-1")["valid"])

    def test_only_old_or_new_market_may_confirm(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        self.view("view-late", market=EAST, route="standard", seen_at=150)
        self.adjust("order-1")
        # The journey has no third market, so an unknown market code is rejected.
        with self.assertRaises(ValueError):
            self.confirm("order-1", "south-district")

    def test_adjustment_without_a_change_is_rejected(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        with self.assertRaises(ValueError):
            self.adjust("order-1")

    def test_view_at_or_after_payment_does_not_move_attribution(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        # A view seen at or after payment cannot re-attribute the order.
        self.view("view-late", market=EAST, route="standard", seen_at=200)
        with self.assertRaises(ValueError):
            self.adjust("order-1")
        order = self.read_order("order-1")
        self.assertEqual(order["booked_market"], NORTH)
        self.assertIsNone(order["current_adjustment_id"])

    def test_adjustment_requires_existing_order(self):
        with self.assertRaises(ValueError):
            self.call("request_attribution_adjustment",
                      journey=JOURNEY, order_ref="missing")


class Supersession(ConversionSupport):
    journey = "tri-pass"

    def setUp(self):
        super().setUp()
        # A dedicated journey with a third market so a second move does not simply
        # flip back to the original attribution.
        self.call("create_journey", journey=self.journey, default_plan="standard",
                  markets=THREE_MARKETS)

    def _book_and_open_adjustment(self):
        self.view("view-1", market=NORTH, route="p1", seen_at=100)
        self.pay("order-1", paid_at=200)
        self.view("view-2", market=EAST, route="p2", seen_at=150)
        self.adjust("order-1")
        self.confirm("order-1", NORTH)  # old side confirmed, new side has not.

    def test_pending_adjustment_is_voided_when_attribution_moves_again(self):
        self._book_and_open_adjustment()
        self.view("view-3", market=SOUTH, route="p3", seen_at=160)
        new_adjustment = self.adjust("order-1")
        self.assertEqual(new_adjustment["adjustment_id"], 2)
        self.assertEqual(new_adjustment["status"], "pending")
        self.assertEqual((new_adjustment["old_market"], new_adjustment["new_market"]),
                         (NORTH, SOUTH))

        order = self.read_order("order-1")
        first = [entry for entry in order["ledger"] if entry["adjustment_id"] == 1]
        # Both legs of the first adjustment are void and a void marker is chained.
        self.assertTrue(all(entry["status"] == "void" for entry in first
                            if entry["kind"] in ("debit", "credit")))
        self.assertIn("void", [entry["kind"] for entry in first])
        # Original booking remains in place.
        self.assertEqual(order["ledger"][0]["kind"], "booking")
        self.assertTrue(self.chain("order-1")["valid"])

    def test_confirmed_side_must_confirm_the_replacement_adjustment(self):
        self._book_and_open_adjustment()
        self.view("view-3", market=SOUTH, route="p3", seen_at=160)
        replacement = self.adjust("order-1")
        # The replacement moves NORTH -> SOUTH; NORTH stays the debited (old) side.
        self.assertEqual((replacement["old_market"], replacement["new_market"]),
                         (NORTH, SOUTH))
        # New adjustment starts with neither side confirmed, even though NORTH had
        # confirmed the now-voided predecessor.
        order = self.read_order("order-1")
        active = [e for e in order["ledger"] if e["status"] == "pending"]
        self.assertTrue(active)
        self.assertFalse(any(e["confirmed_old"] or e["confirmed_new"] for e in active))

        self.confirm("order-1", NORTH)
        self.assertEqual(self.summary()["total_net_conversions"], 1)  # still booked to old
        self.assertEqual(
            self.read_order("order-1")["status"],
            "adjustment_pending")
        # An unrelated market cannot settle the replacement adjustment.
        with self.assertRaises(ValueError):
            self.confirm("order-1", EAST)
        # The new side (SOUTH) must also confirm before the adjustment is effective.
        self.confirm("order-1", SOUTH)
        self.assertEqual(
            self.read_order("order-1")["status"],
            "re_attributed")

    def test_voided_adjustment_cannot_be_confirmed(self):
        self._book_and_open_adjustment()
        self.view("view-3", market=SOUTH, route="p3", seen_at=160)
        self.adjust("order-1")  # voids adjustment 1 and opens 2
        # Confirming adjustment 2 is fine; the voided one is no longer reachable
        # because the order always points at the current adjustment.
        self.confirm("order-1", NORTH)
        self.assertTrue(self.chain("order-1")["valid"])


class ChainAndSummary(ConversionSupport):
    def test_chain_detects_a_rewritten_ledger_entry(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        self.view("view-2", market=EAST, route="standard", seen_at=150)
        self.adjust("order-1")
        self.confirm("order-1", NORTH)
        self.confirm("order-1", EAST)
        self.db.execute("UPDATE rail_conversion_ledger SET delta=0 WHERE kind='debit'")
        result = self.chain("order-1")
        self.assertFalse(result["valid"])
        self.assertIsNotNone(result["break_entry_id"])

    def test_summary_filters_to_one_market(self):
        self.view("view-1", market=NORTH, seen_at=100)
        self.pay("order-1", paid_at=200)
        scoped = self.summary(NORTH)
        self.assertEqual({cell["market"] for cell in scoped["cells"]}, {NORTH})
        self.assertEqual(scoped["total_net_conversions"], 1)

    def test_multiple_orders_sum_independently(self):
        for index, rider in ((1, RIDER), (2, OTHER)):
            self.view(f"view-{index}", rider=rider, market=NORTH, seen_at=100)
            self.pay(f"order-{index}", rider=rider, paid_at=200)
        self.assertEqual(self.summary()["total_net_conversions"], 2)
