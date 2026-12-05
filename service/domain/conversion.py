"""Commuter-pass conversion attribution with two-party re-attribution adjustments.

A conversion is attributed to the last purchase recommendation a passenger saw
before paying.  One order is ever booked to a single (market, route); when a late
view changes the winner, an adjustment set debits the old market/route and credits
the new one, and only takes effect once *both* sides confirm.  If attribution moves
again while an adjustment is still pending, the pending adjustment is voided and the
already-confirmed side must confirm the new adjustment before it becomes effective.

Retries are idempotent: view events and orders are keyed by their source numbers,
backfill and confirmation are serialized by commit order, and every ledger entry is
joined in a per-order hash chain so a rewrite is detectable.
"""
from hashlib import sha256

from .registry import encode, integer, key


# Ledger entry lifecycle.
POSTED = "posted"            # Original booking, counts toward its market/route.
PENDING = "pending"          # Adjustment leg awaiting the other party's confirmation.
EFFECTIVE = "effective"      # Confirmed by both parties; its delta now counts.
VOID = "void"                # Superseded adjustment legs that never became effective.


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_conversion_views(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            view_event TEXT NOT NULL, rider_hash TEXT NOT NULL,
            market TEXT NOT NULL, route_plan TEXT NOT NULL,
            seen_at INTEGER NOT NULL, recorded_seq INTEGER NOT NULL,
            PRIMARY KEY(journey, view_event)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS rail_conversion_views_lookup
            ON rail_conversion_views(journey, rider_hash, seen_at)
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_conversion_orders(
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            order_ref TEXT NOT NULL,
            rider_hash TEXT NOT NULL, paid_at INTEGER NOT NULL,
            booked_market TEXT NOT NULL, booked_route TEXT NOT NULL,
            booked_view_event TEXT NOT NULL, status TEXT NOT NULL,
            current_adjustment_id INTEGER,
            PRIMARY KEY(journey, order_ref)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS rail_conversion_ledger(
            entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
            journey TEXT NOT NULL REFERENCES rail_journeys(journey),
            order_ref TEXT NOT NULL,
            adjustment_id INTEGER, kind TEXT NOT NULL, status TEXT NOT NULL,
            market TEXT NOT NULL, route_plan TEXT NOT NULL, delta INTEGER NOT NULL,
            source_view_event TEXT NOT NULL, basis_view_event TEXT,
            old_market TEXT, old_route TEXT, new_market TEXT, new_route TEXT,
            confirmed_by TEXT NOT NULL DEFAULT '',
            confirmed_old INTEGER NOT NULL DEFAULT 0,
            confirmed_new INTEGER NOT NULL DEFAULT 0,
            created_seq INTEGER NOT NULL, previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS rail_conversion_ledger_order
            ON rail_conversion_ledger(journey, order_ref, entry_id)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS rail_conversion_ledger_count
            ON rail_conversion_ledger(journey, market, route_plan, status)
    """)


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #

def _rider_hash(value):
    if not isinstance(value, str) or len(value) != 64 or \
            any(ch not in "0123456789abcdef" for ch in value):
        raise ValueError("rider_hash must be 64 hexadecimal characters")
    return value


def _stamp(value, name):
    return integer(value, name, 0, 10_000_000_000_000)


def _party(value):
    # A confirming party is a market code on a booking/adjustment scope.
    return key(value, "confirming_party")


# --------------------------------------------------------------------------- #
# Hash chain (per order, mirrors the audit module's event chain)
# --------------------------------------------------------------------------- #

def entry_hash(order_ref, payload, previous):
    return sha256(encode((order_ref, payload, previous)).encode()).hexdigest()


def _chain_payload(*, adjustment_id, kind, market, route_plan, delta, source_view_event,
                   basis_view_event, old_market, old_route, new_market, new_route):
    # Only immutable fields participate in the chain. Status and confirmation
    # flags settle later, so they are excluded to keep the link stable.
    return {
        "adjustment_id": adjustment_id, "kind": kind,
        "market": market, "route_plan": route_plan, "delta": delta,
        "source_view_event": source_view_event, "basis_view_event": basis_view_event,
        "old_market": old_market, "old_route": old_route,
        "new_market": new_market, "new_route": new_route,
    }


def _chain_tip(db, journey_id, order_ref):
    row = db.execute("""
        SELECT entry_hash FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? ORDER BY entry_id DESC LIMIT 1
    """, (journey_id, order_ref)).fetchone()
    return row["entry_hash"] if row else "0" * 64


def _next_seq(db):
    # One monotonic write sequence across views and ledger entries, so backfill
    # (late views) and order/confirmation commits share a single commit ordering.
    latest_view = db.execute(
        "SELECT COALESCE(MAX(recorded_seq), 0) AS seq FROM rail_conversion_views"
    ).fetchone()["seq"]
    latest_ledger = db.execute(
        "SELECT COALESCE(MAX(created_seq), 0) AS seq FROM rail_conversion_ledger"
    ).fetchone()["seq"]
    return max(latest_view, latest_ledger) + 1


def _insert_ledger(db, journey_id, order_ref, *, adjustment_id, kind, status, market,
                   route_plan, delta, source_view_event, basis_view_event=None,
                   old_market=None, old_route=None, new_market=None, new_route=None,
                   confirmed_by="", confirmed_old=False, confirmed_new=False):
    payload = _chain_payload(
        adjustment_id=adjustment_id, kind=kind, market=market, route_plan=route_plan,
        delta=delta, source_view_event=source_view_event,
        basis_view_event=basis_view_event, old_market=old_market, old_route=old_route,
        new_market=new_market, new_route=new_route,
    )
    previous = _chain_tip(db, journey_id, order_ref)
    digest = entry_hash(order_ref, payload, previous)
    cursor = db.execute("""
        INSERT INTO rail_conversion_ledger(
            journey, order_ref, adjustment_id, kind, status, market, route_plan, delta,
            source_view_event, basis_view_event, old_market, old_route, new_market,
            new_route, confirmed_by, confirmed_old, confirmed_new, created_seq,
            previous_hash, entry_hash)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        journey_id, order_ref, adjustment_id, kind, status, market, route_plan, delta,
        source_view_event, basis_view_event, old_market, old_route, new_market,
        new_route, confirmed_by, int(confirmed_old), int(confirmed_new),
        _next_seq(db), previous, digest,
    ))
    return cursor.lastrowid, digest


def _ledger_view(row):
    return {
        "entry_id": row["entry_id"], "order_ref": row["order_ref"],
        "adjustment_id": row["adjustment_id"], "kind": row["kind"],
        "status": row["status"], "market": row["market"], "route_plan": row["route_plan"],
        "delta": row["delta"], "source_view_event": row["source_view_event"],
        "basis_view_event": row["basis_view_event"],
        "old_market": row["old_market"], "old_route": row["old_route"],
        "new_market": row["new_market"], "new_route": row["new_route"],
        "confirmed_old": bool(row["confirmed_old"]), "confirmed_new": bool(row["confirmed_new"]),
        "confirmed_by": row["confirmed_by"] or None,
        "entry_hash": row["entry_hash"], "previous_hash": row["previous_hash"],
    }


# --------------------------------------------------------------------------- #
# Views (purchase recommendations)
# --------------------------------------------------------------------------- #

def record_view(db, data):
    journey_id = key(data.get("journey"), "journey")
    # The journey must exist even though views do not depend on active experiments.
    if db.execute("SELECT 1 FROM rail_journeys WHERE journey=?", (journey_id,)).fetchone() is None:
        raise ValueError("Unknown commuter journey")
    view_event = key(data.get("view_event"), "view_event")
    rider = _rider_hash(data.get("rider_hash"))
    market = key(data.get("market"), "market")
    route_plan = key(data.get("route_plan"), "route_plan")
    seen_at = _stamp(data.get("seen_at"), "seen_at")
    args = (journey_id, view_event, rider, market, route_plan, seen_at)
    existing = db.execute("""
        SELECT * FROM rail_conversion_views WHERE journey=? AND view_event=?
    """, (journey_id, view_event)).fetchone()
    if existing is not None:
        # Retry: an event number always reads back its original, immutable record.
        if (existing["rider_hash"], existing["market"], existing["route_plan"],
                existing["seen_at"]) != (rider, market, route_plan, seen_at):
            raise ValueError("A view event number already belongs to a different recommendation")
        return _view_view(existing, replayed=True)
    recorded_seq = _next_seq(db)
    db.execute("""
        INSERT INTO rail_conversion_views
            (journey, view_event, rider_hash, market, route_plan, seen_at, recorded_seq)
        VALUES (?,?,?,?,?,?,?)
    """, (*args, recorded_seq))
    row = db.execute("SELECT * FROM rail_conversion_views WHERE journey=? AND view_event=?",
                     (journey_id, view_event)).fetchone()
    return _view_view(row, replayed=False)


def _view_view(row, replayed):
    return {
        "journey": row["journey"], "view_event": row["view_event"],
        "rider_hash": row["rider_hash"], "market": row["market"],
        "route_plan": row["route_plan"], "seen_at": row["seen_at"],
        "recorded_seq": row["recorded_seq"], "replayed": replayed,
    }


def _last_view_before(db, journey_id, rider, paid_at):
    # Last recommendation seen strictly before payment; ties broken by ingest order.
    return db.execute("""
        SELECT * FROM rail_conversion_views
        WHERE journey=? AND rider_hash=? AND seen_at<?
        ORDER BY seen_at DESC, recorded_seq DESC LIMIT 1
    """, (journey_id, rider, paid_at)).fetchone()


# --------------------------------------------------------------------------- #
# Order booking
# --------------------------------------------------------------------------- #

def record_order(db, data):
    journey_id = key(data.get("journey"), "journey")
    order_ref = key(data.get("order_ref"), "order_ref")
    rider = _rider_hash(data.get("rider_hash"))
    paid_at = _stamp(data.get("paid_at"), "paid_at")

    existing = db.execute("""
        SELECT * FROM rail_conversion_orders WHERE journey=? AND order_ref=?
    """, (journey_id, order_ref)).fetchone()
    if existing is not None:
        # Retry reads the original order back under its own number; never double counts.
        return _order_view(db, existing, replayed=True)

    winner = _last_view_before(db, journey_id, rider, paid_at)
    if winner is None:
        raise ValueError("No purchase recommendation was seen before this payment")

    db.execute("""
        INSERT INTO rail_conversion_orders
            (journey, order_ref, rider_hash, paid_at, booked_market, booked_route,
             booked_view_event, status, current_adjustment_id)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (journey_id, order_ref, rider, paid_at, winner["market"], winner["route_plan"],
          winner["view_event"], "booked", None))
    entry_id, digest = _insert_ledger(
        db, journey_id, order_ref, adjustment_id=None, kind="booking", status=POSTED,
        market=winner["market"], route_plan=winner["route_plan"], delta=1,
        source_view_event=winner["view_event"], basis_view_event=winner["view_event"],
    )
    return _order_view(db, _order_row(db, journey_id, order_ref), replayed=False,
                       booking_entry_id=entry_id, booking_hash=digest)


def _order_row(db, journey_id, order_ref):
    row = db.execute("SELECT * FROM rail_conversion_orders WHERE journey=? AND order_ref=?",
                     (journey_id, order_ref)).fetchone()
    if row is None:
        raise ValueError("Unknown order reference")
    return row


def _order_view(db, row, replayed, booking_entry_id=None, booking_hash=None):
    entries = [_ledger_view(item) for item in db.execute("""
        SELECT * FROM rail_conversion_ledger WHERE journey=? AND order_ref=? ORDER BY entry_id
    """, (row["journey"], row["order_ref"]))]
    return {
        "journey": row["journey"], "order_ref": row["order_ref"],
        "rider_hash": row["rider_hash"], "paid_at": row["paid_at"],
        "booked_market": row["booked_market"], "booked_route": row["booked_route"],
        "booked_view_event": row["booked_view_event"], "status": row["status"],
        "current_adjustment_id": row["current_adjustment_id"],
        "replayed": replayed, "ledger": entries,
        "booking_entry_id": booking_entry_id, "booking_hash": booking_hash,
    }


# --------------------------------------------------------------------------- #
# Re-attribution adjustments (two-party confirmation)
# --------------------------------------------------------------------------- #

def _void_pending(db, journey_id, order_ref, adjustment_id, reason_event):
    legs = db.execute("""
        SELECT * FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND adjustment_id=? AND status=?
    """, (journey_id, order_ref, adjustment_id, PENDING)).fetchall()
    for leg in legs:
        db.execute("UPDATE rail_conversion_ledger SET status=? WHERE entry_id=?",
                   (VOID, leg["entry_id"]))
        # A void is itself chained so the history stays tamper-evident.
        _insert_ledger(
            db, journey_id, order_ref, adjustment_id=adjustment_id, kind="void",
            status=VOID, market=leg["market"], route_plan=leg["route_plan"],
            delta=0, source_view_event=reason_event,
            old_market=leg["old_market"], old_route=leg["old_route"],
            new_market=leg["new_market"], new_route=leg["new_route"],
        )


def request_adjustment(db, data):
    journey_id = key(data.get("journey"), "journey")
    order_ref = key(data.get("order_ref"), "order_ref")
    order = _order_row(db, journey_id, order_ref)
    basis = _last_view_before(db, journey_id, order["rider_hash"], order["paid_at"])
    if basis is None:
        raise ValueError("No pre-payment recommendation is available to attribute to")
    new_market, new_route = basis["market"], basis["route_plan"]

    old_market, old_route = _current_attribution(db, journey_id, order_ref)
    if (new_market, new_route) == (old_market, old_route):
        raise ValueError("The latest recommendation already matches the current attribution")

    # Any in-flight adjustment is superseded: void it; confirmed sides must re-confirm.
    if order["current_adjustment_id"] is not None:
        _void_pending(db, journey_id, order_ref, order["current_adjustment_id"],
                      basis["view_event"])

    adjustment_id = (db.execute("""
        SELECT COALESCE(MAX(adjustment_id), 0) + 1 AS next_id
        FROM rail_conversion_ledger WHERE journey=? AND order_ref=?
    """, (journey_id, order_ref)).fetchone())["next_id"]

    # Debit old market/route, credit new market/route. Both start pending.
    debit_id, _ = _insert_ledger(
        db, journey_id, order_ref, adjustment_id=adjustment_id, kind="debit",
        status=PENDING, market=old_market, route_plan=old_route, delta=-1,
        source_view_event=basis["view_event"], basis_view_event=basis["view_event"],
        old_market=old_market, old_route=old_route,
        new_market=new_market, new_route=new_route,
    )
    credit_id, _ = _insert_ledger(
        db, journey_id, order_ref, adjustment_id=adjustment_id, kind="credit",
        status=PENDING, market=new_market, route_plan=new_route, delta=1,
        source_view_event=basis["view_event"], basis_view_event=basis["view_event"],
        old_market=old_market, old_route=old_route,
        new_market=new_market, new_route=new_route,
    )
    db.execute("""
        UPDATE rail_conversion_orders SET current_adjustment_id=?, status=?
        WHERE journey=? AND order_ref=?
    """, (adjustment_id, "adjustment_pending", journey_id, order_ref))
    return _adjustment_view(db, journey_id, order_ref, adjustment_id,
                            [debit_id, credit_id], basis)


def _current_attribution(db, journey_id, order_ref):
    """The (market, route) that currently counts: effective credit wins over booking."""
    credit = db.execute("""
        SELECT new_market, new_route FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND status=? AND kind='credit'
        ORDER BY entry_id DESC LIMIT 1
    """, (journey_id, order_ref, EFFECTIVE)).fetchone()
    if credit is not None:
        return credit["new_market"], credit["new_route"]
    booking = db.execute("""
        SELECT market, route_plan FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND kind='booking'
    """, (journey_id, order_ref)).fetchone()
    return booking["market"], booking["route_plan"]


def confirm_adjustment(db, data):
    journey_id = key(data.get("journey"), "journey")
    order_ref = key(data.get("order_ref"), "order_ref")
    order = _order_row(db, journey_id, order_ref)
    if order["current_adjustment_id"] is None:
        raise ValueError("The order has no pending adjustment to confirm")
    adjustment_id = order["current_adjustment_id"]
    party = _party(data.get("party"))

    all_legs = db.execute("""
        SELECT * FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND adjustment_id=?
          AND kind IN ('debit','credit') ORDER BY entry_id
    """, (journey_id, order_ref, adjustment_id)).fetchall()
    scope = {(leg["old_market"], leg["new_market"]) for leg in all_legs}
    old_market, new_market = next(iter(scope))
    if party not in (old_market, new_market):
        raise ValueError("Only the old or new market may confirm this adjustment")

    if all(leg["status"] == EFFECTIVE for leg in all_legs):
        # Already settled (or a retried confirmation): read back, never double count.
        return _adjustment_view(db, journey_id, order_ref, adjustment_id,
                                [leg["entry_id"] for leg in all_legs], None, replayed=True)
    if all(leg["status"] == VOID for leg in all_legs):
        raise ValueError("The adjustment was voided before it could be confirmed")

    legs = [leg for leg in all_legs if leg["status"] == PENDING]
    side_old = party == old_market
    already = any((leg["confirmed_old"] if side_old else leg["confirmed_new"]) for leg in legs)
    if already:
        # Idempotent confirmation: re-confirming the same side changes nothing.
        return _adjustment_view(db, journey_id, order_ref, adjustment_id,
                                [leg["entry_id"] for leg in legs], None, replayed=True)

    for leg in legs:
        if side_old:
            db.execute("UPDATE rail_conversion_ledger SET confirmed_old=1, confirmed_by=? "
                       "WHERE entry_id=?", (party, leg["entry_id"]))
        else:
            db.execute("UPDATE rail_conversion_ledger SET confirmed_new=1, confirmed_by=? "
                       "WHERE entry_id=?", (party, leg["entry_id"]))

    refreshed = db.execute("""
        SELECT * FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND adjustment_id=? AND status=?
        ORDER BY entry_id
    """, (journey_id, order_ref, adjustment_id, PENDING)).fetchall()
    both = all(leg["confirmed_old"] and leg["confirmed_new"] for leg in refreshed)
    if both:
        # Atomic settlement: both legs become effective together.
        for leg in refreshed:
            db.execute("UPDATE rail_conversion_ledger SET status=? WHERE entry_id=?",
                       (EFFECTIVE, leg["entry_id"]))
        db.execute("""
            UPDATE rail_conversion_orders SET status=? WHERE journey=? AND order_ref=?
        """, ("re_attributed", journey_id, order_ref))
        settled = True
    else:
        settled = False
    final_legs = db.execute("""
        SELECT * FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND adjustment_id=? ORDER BY entry_id
    """, (journey_id, order_ref, adjustment_id)).fetchall()
    return _adjustment_view(db, journey_id, order_ref, adjustment_id,
                            [leg["entry_id"] for leg in final_legs], None,
                            settled=settled)


def _adjustment_view(db, journey_id, order_ref, adjustment_id, entry_ids, basis,
                     replayed=False, settled=None):
    legs = [_ledger_view(row) for row in db.execute("""
        SELECT * FROM rail_conversion_ledger
        WHERE journey=? AND order_ref=? AND adjustment_id=? ORDER BY entry_id
    """, (journey_id, order_ref, adjustment_id))]
    pending = [leg for leg in legs if leg["status"] == PENDING]
    effective = [leg for leg in legs if leg["status"] == EFFECTIVE]
    # Confirmation flags describe the active debit/credit legs, not void markers.
    active = pending or effective
    representative = legs[0] if legs else None
    if settled is None:
        settled = bool(effective)
    return {
        "journey": journey_id, "order_ref": order_ref, "adjustment_id": adjustment_id,
        "old_market": representative["old_market"] if representative else None,
        "old_route": representative["old_route"] if representative else None,
        "new_market": representative["new_market"] if representative else None,
        "new_route": representative["new_route"] if representative else None,
        "basis_view_event": basis["view_event"] if basis else
            (representative["basis_view_event"] if representative else None),
        "status": "effective" if settled else ("void" if not pending and not effective
                                               else "pending"),
        "confirmed_old": all(leg["confirmed_old"] for leg in active) if active else False,
        "confirmed_new": all(leg["confirmed_new"] for leg in active) if active else False,
        "replayed": replayed, "entry_ids": entry_ids, "legs": legs,
    }


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #

def read_order(db, data):
    journey_id = key(data.get("journey"), "journey")
    order_ref = key(data.get("order_ref"), "order_ref")
    return _order_view(db, _order_row(db, journey_id, order_ref), replayed=False)


def conversion_summary(db, data):
    journey_id = key(data.get("journey"), "journey")
    market = data.get("market")
    if market is not None:
        market = key(market, "market")
    query = """
        SELECT market, route_plan,
               SUM(CASE WHEN kind='booking' THEN 1 ELSE 0 END) AS bookings,
               SUM(CASE WHEN status=? THEN delta ELSE 0 END) AS net_delta
        FROM rail_conversion_ledger WHERE journey=?
    """
    params = [EFFECTIVE, journey_id]
    if market is not None:
        query += " AND market=?"
        params.append(market)
    query += " GROUP BY market, route_plan ORDER BY market, route_plan"
    rows = db.execute(query, params).fetchall()
    cells = {}
    for row in rows:
        # Net conversions = original bookings plus settled adjustment deltas.
        net = row["bookings"] + row["net_delta"]
        cells[f"{row['market']}|{row['route_plan']}"] = {
            "market": row["market"], "route_plan": row["route_plan"],
            "bookings": row["bookings"], "settled_delta": row["net_delta"],
            "net_conversions": net,
        }
    total = sum(item["net_conversions"] for item in cells.values())
    return {"journey": journey_id, "market": market, "cells": list(cells.values()),
            "total_net_conversions": total}


def verify_conversion_chain(db, data):
    journey_id = key(data.get("journey"), "journey")
    order_ref = key(data.get("order_ref"), "order_ref")
    _order_row(db, journey_id, order_ref)
    previous = "0" * 64
    count = 0
    rows = db.execute("""
        SELECT * FROM rail_conversion_ledger WHERE journey=? AND order_ref=? ORDER BY entry_id
    """, (journey_id, order_ref)).fetchall()
    for row in rows:
        payload = _chain_payload(
            adjustment_id=row["adjustment_id"], kind=row["kind"],
            market=row["market"], route_plan=row["route_plan"], delta=row["delta"],
            source_view_event=row["source_view_event"],
            basis_view_event=row["basis_view_event"],
            old_market=row["old_market"], old_route=row["old_route"],
            new_market=row["new_market"], new_route=row["new_route"],
        )
        expected = entry_hash(order_ref, payload, previous)
        if row["previous_hash"] != previous or row["entry_hash"] != expected:
            return {"valid": False, "checked": count, "break_entry_id": row["entry_id"]}
        previous = row["entry_hash"]
        count += 1
    return {"valid": True, "checked": count, "break_entry_id": None}
