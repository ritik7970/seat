"""End-to-end API flows: hold → checkout → refund, expiry, idempotency."""

import time


def _first_available(client):
    data = client.get("/api/events/1/seatmap").json()
    return next(s["id"] for s in data["seats"] if s["status"] == "available")


def _seat(client, seat_id):
    data = client.get("/api/events/1/seatmap").json()
    return next(s for s in data["seats"] if s["id"] == seat_id)


def test_health(client):
    assert client.get("/api/health").json()["ok"] is True


def test_events_and_seatmap(client):
    events = client.get("/api/events").json()
    assert len(events) == 1
    assert events[0]["seats_total"] == 2000

    data = client.get("/api/events/1/seatmap").json()
    assert data["counts"] == {"available": 2000, "held": 0, "sold": 0}
    assert len(data["seats"]) == 2000
    sections = {s["section"] for s in data["seats"]}
    assert sections == {"Orchestra", "Parquet", "Mezzanine", "Balcony", "Gallery"}


def test_hold_checkout_refund_flow(client):
    sid = _first_available(client)

    # hold
    r = client.post("/api/events/1/holds", json={"seat_ids": [sid]})
    assert r.status_code == 201
    token = r.json()["token"]
    assert r.json()["expires_at"] > time.time()
    assert _seat(client, sid)["status"] == "held"

    # a second buyer cannot take it
    conflict = client.post("/api/events/1/holds", json={"seat_ids": [sid]})
    assert conflict.status_code == 409

    # checkout
    o = client.post("/api/checkout", json={"token": token, "customer": "Asha"})
    assert o.status_code == 200
    order = o.json()
    assert order["status"] == "paid"
    assert order["total_cents"] > 0
    assert len(order["items"]) == 1
    assert _seat(client, sid)["status"] == "sold"

    # checkout is idempotent — same order, still exactly one sale
    o2 = client.post("/api/checkout", json={"token": token, "customer": "Asha"})
    assert o2.json()["id"] == order["id"]

    stats = client.get("/api/admin/stats").json()
    assert stats["double_sales"] == 0
    assert stats["counts"]["sold"] == 1

    # refund returns the seat to the pool
    rr = client.post(f"/api/orders/{order['id']}/refund")
    assert rr.status_code == 200
    assert rr.json()["status"] == "refunded"
    assert _seat(client, sid)["status"] == "available"

    # refunded order cannot double-refund
    rr2 = client.post(f"/api/orders/{order['id']}/refund")
    assert rr2.json()["status"] == "refunded"

    # and the seat can be sold again
    r2 = client.post("/api/events/1/holds", json={"seat_ids": [sid]})
    assert r2.status_code == 201
    o3 = client.post("/api/checkout", json={"token": r2.json()["token"]})
    assert o3.status_code == 200
    assert client.get("/api/admin/stats").json()["double_sales"] == 0


def test_multi_seat_all_or_nothing(client):
    data = client.get("/api/events/1/seatmap").json()
    seats = [s["id"] for s in data["seats"][:5]]
    ok, taken = seats[0], seats[1]

    # someone else grabs `taken`
    client.post("/api/events/1/holds", json={"seat_ids": [taken]})

    # our5-seat hold must fail entirely — not even `ok` gets held
    r = client.post("/api/events/1/holds", json={"seat_ids": [ok] + seats[1:]})
    assert r.status_code == 409
    assert _seat(client, ok)["status"] == "available"


def test_hold_limit(client):
    data = client.get("/api/events/1/seatmap").json()
    seats = [s["id"] for s in data["seats"][:11]]
    r = client.post("/api/events/1/holds", json={"seat_ids": seats})
    # rejected by request validation before it reaches the service layer
    assert r.status_code == 422


def test_expired_hold_frees_seat_and_checkout_fails(client):
    sid = _first_available(client)
    token = client.post(
        "/api/events/1/holds", json={"seat_ids": [sid], "ttl_seconds": 5}
    ).json()["token"]

    # fast-forward: force the hold into the past
    from app import db

    conn = db.get_conn()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "UPDATE holds SET expires_at = ? WHERE token = ?",
        (time.time() - 1.0, token),
    )
    conn.execute("COMMIT")
    conn.close()

    # any seatmap read releases the expired hold
    assert _seat(client, sid)["status"] == "available"

    # checking out the dead token fails cleanly
    r = client.post("/api/checkout", json={"token": token})
    assert r.status_code == 410
    assert _seat(client, sid)["status"] == "available"


def test_unknown_checkout_token(client):
    r = client.post("/api/checkout", json={"token": "deadbeefdeadbeef"})
    assert r.status_code == 410


def test_unknown_event(client):
    assert client.get("/api/events/999/seatmap").status_code == 404
