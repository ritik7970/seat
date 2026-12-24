-- SeatDrop schema: event seat inventory with timed holds and orders.

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY,
    name       TEXT    NOT NULL,
    venue      TEXT    NOT NULL,
    starts_at  TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'on_sale'
                CHECK (status IN ('on_sale', 'cancelled', 'completed'))
);

CREATE TABLE IF NOT EXISTS seats (
    id          INTEGER PRIMARY KEY,
    event_id    INTEGER NOT NULL REFERENCES events(id),
    section     TEXT    NOT NULL,
    row_label   TEXT    NOT NULL,
    seat_no     INTEGER NOT NULL,
    price_cents INTEGER NOT NULL CHECK (price_cents >= 0),
    status      TEXT    NOT NULL DEFAULT 'available'
                CHECK (status IN ('available', 'held', 'sold')),
    UNIQUE (event_id, section, row_label, seat_no)
);

CREATE INDEX IF NOT EXISTS idx_seats_event_status ON seats(event_id, status);

-- At most one live hold per seat (enforced by UNIQUE seat_id).
CREATE TABLE IF NOT EXISTS holds (
    id         INTEGER PRIMARY KEY,
    seat_id    INTEGER NOT NULL UNIQUE REFERENCES seats(id),
    token      TEXT    NOT NULL,
    expires_at REAL    NOT NULL,
    created_at REAL    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_holds_token    ON holds(token);
CREATE INDEX IF NOT EXISTS idx_holds_expires  ON holds(expires_at);

CREATE TABLE IF NOT EXISTS orders (
    id             INTEGER PRIMARY KEY,
    checkout_token TEXT    NOT NULL UNIQUE,   -- makes checkout idempotent
    customer       TEXT    NOT NULL,
    total_cents    INTEGER NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'paid'
                   CHECK (status IN ('paid', 'refunded')),
    created_at     REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    order_id    INTEGER NOT NULL REFERENCES orders(id),
    seat_id     INTEGER NOT NULL REFERENCES seats(id),
    price_cents INTEGER NOT NULL,
    PRIMARY KEY (order_id, seat_id)
);

-- Integrity guard: a seat can appear in at most one *paid* order.
-- (Enforced transactionally in services; this view makes checks trivial.)
CREATE VIEW IF NOT EXISTS paid_seat_sales AS
SELECT oi.seat_id, oi.order_id, oi.price_cents
FROM order_items oi
JOIN orders o ON o.id = oi.order_id
WHERE o.status = 'paid';
