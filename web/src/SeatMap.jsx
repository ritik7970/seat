import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getJSON, postJSON, money } from './api.js'

const EVENT_ID = 1
const MAX_PICK = 8

export default function SeatMap() {
  const [data, setData] = useState(null)
  const [selected, setSelected] = useState(new Set()) // available seats picked now
  const [hold, setHold] = useState(null) // {token, expires_at, seat_ids:[]}
  const [order, setOrder] = useState(null)
  const [customer, setCustomer] = useState('')
  const [err, setErr] = useState('')
  const [now, setNow] = useState(() => Date.now())
  const seatsRef = useRef(new Map()) // id -> seat (for live patches)

  const load = useCallback(async () => {
    try {
      const d = await getJSON(`/api/events/${EVENT_ID}/seatmap`)
      seatsRef.current = new Map(d.seats.map((s) => [s.id, s]))
      setData(d)
      setErr('')
    } catch (e) {
      setErr(e.message)
    }
  }, [])

  useEffect(() => { load() }, [load])

  // live updates over WebSocket
  useEffect(() => {
    let ws
    let closed = false
    function connect() {
      ws = new WebSocket(`ws://${location.host}/ws`)
      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data)
        if (msg.type !== 'seats') return
        setData((d) => {
          if (!d) return d
          const seats = d.seats.map((s) => ({ ...s }))
          const index = new Map(seats.map((s, i) => [s.id, i]))
          const counts = { ...d.counts }
          for (const ch of msg.changes) {
            if (ch.event_id !== EVENT_ID) continue
            const i = index.get(ch.id)
            if (i === undefined) continue
            const prev = seats[i].status
            if (prev !== ch.status) {
              counts[prev] -= 1
              counts[ch.status] += 1
              seats[i] = { ...seats[i], status: ch.status, hold_expires_at: ch.status === 'held' ? now / 1000 + 60 : null }
            }
          }
          return { ...d, seats, counts }
        })
      }
      ws.onclose = () => { if (!closed) setTimeout(connect, 1500) }
    }
    connect()
    return () => { closed = true; ws?.close() }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // countdown ticker
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 500)
    return () => clearInterval(t)
  }, [])

  // when our hold expires server-side, drop it
  useEffect(() => {
    if (hold && hold.expires_at * 1000 <= now) {
      setHold(null)
      setSelected(new Set())
      setErr('Your hold expired — those seats were released back to the pool.')
      load()
    }
  }, [hold, now, load])

  const sections = useMemo(() => {
    if (!data) return []
    const map = new Map()
    for (const s of data.seats) {
      if (!map.has(s.section)) map.set(s.section, new Map())
      const rows = map.get(s.section)
      if (!rows.has(s.row)) rows.set(s.row, [])
      rows.get(s.row).push(s)
    }
    return [...map.entries()].map(([name, rows]) => ({
      name,
      rows: [...rows.entries()].map(([label, seats]) => ({ label, seats })),
    }))
  }, [data])

  const toggle = (seat) => {
    if (seat.status !== 'available') return
    setErr('')
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(seat.id)) next.delete(seat.id)
      else if (next.size >= MAX_PICK) return prev
      else next.add(seat.id)
      return next
    })
  }

  const selectedSeats = data ? data.seats.filter((s) => selected.has(s.id)) : []
  const selectedTotal = selectedSeats.reduce((a, s) => a + s.price_cents, 0)

  const placeHold = async () => {
    setErr('')
    try {
      const h = await postJSON(`/api/events/${EVENT_ID}/holds`, {
        seat_ids: [...selected],
        ttl_seconds: 300,
      })
      setHold(h)
      setSelected(new Set())
      load()
    } catch (e) {
      setErr(e.message)
      load()
    }
  }

  const heldSeats = hold && data ? data.seats.filter((s) => hold.seat_ids.includes(s.id)) : []
  const heldTotal = heldSeats.reduce((a, s) => a + s.price_cents, 0)
  const remaining = hold ? Math.max(0, Math.ceil(hold.expires_at - now / 1000)) : 0

  const buy = async () => {
    setErr('')
    try {
      const o = await postJSON('/api/checkout', { token: hold.token, customer: customer || 'Guest' })
      setOrder(o)
      setHold(null)
      load()
    } catch (e) {
      setErr(e.message)
      if (e.status === 410) setHold(null)
      load()
    }
  }

  if (!data) return <main className="panel"><p className="muted">Loading seat map…</p></main>

  return (
    <main className="layout">
      <section className="panel">
        <div className="event-head">
          <div>
            <h1>{data.event.name}</h1>
            <p className="muted">{data.event.venue} · {new Date(data.event.starts_at).toLocaleString()}</p>
          </div>
          <div className="counts">
            <span className="chip available">{data.counts.available} available</span>
            <span className="chip held">{data.counts.held} held</span>
            <span className="chip sold">{data.counts.sold} sold</span>
          </div>
        </div>

        <div className="legend">
          <span><i className="seat available" /> available</span>
          <span><i className="seat held" /> held</span>
          <span><i className="seat sold" /> sold</span>
          <span><i className="seat mine" /> your hold</span>
        </div>

        {err && <div className="banner error">{err}</div>}

        {sections.map((sec) => (
          <div className="section-block" key={sec.name}>
            <h2>{sec.name} <span className="muted">from {money(sec.rows[0].seats[0].price_cents)}</span></h2>
            {sec.rows.map((row) => (
              <div className="row" key={row.label}>
                <span className="row-label">{row.label}</span>
                <div className="seats">
                  {row.seats.map((s) => {
                    const isMine = hold?.seat_ids.includes(s.id)
                    const cls = isMine ? 'mine' : s.status
                    return (
                      <button
                        key={s.id}
                        className={`seat ${cls} ${selected.has(s.id) ? 'picked' : ''}`}
                        title={`${sec.name} ${row.label}-${s.no} · ${money(s.price_cents)} · ${s.status}`}
                        onClick={() => toggle(s)}
                        disabled={s.status !== 'available'}
                      />
                    )
                  })}
                </div>
              </div>
            ))}
          </div>
        ))}
      </section>

      <aside className="side">
        {order ? (
          <div className="panel card ok">
            <h3>✓ You're in!</h3>
            <p className="muted">Order #{order.id} · {order.customer}</p>
            <ul className="order-items">
              {order.items.map((it) => (
                <li key={it.seat_id}>{it.section} {it.row}-{it.seat_no} · {money(it.price_cents)}</li>
              ))}
            </ul>
            <p className="total">Total {money(order.total_cents)}</p>
            <p className="muted small">Confirmation only — no real payment is processed.</p>
            <button className="btn ghost" onClick={() => setOrder(null)}>Back to seat map</button>
          </div>
        ) : hold ? (
          <div className="panel card active-hold">
            <h3>Seats held for you</h3>
            <div className="timer">⏱ {remaining}s</div>
            <ul className="order-items">
              {heldSeats.map((s) => (
                <li key={s.id}>{s.section} {s.row}-{s.no} · {money(s.price_cents)}</li>
              ))}
            </ul>
            <p className="total">Total {money(heldTotal)}</p>
            <input
              className="input"
              placeholder="Your name (fictional)"
              value={customer}
              maxLength={120}
              onChange={(e) => setCustomer(e.target.value)}
            />
            <button className="btn primary" onClick={buy}>Checkout</button>
          </div>
        ) : (
          <div className="panel card">
            <h3>Your selection</h3>
            {selectedSeats.length === 0 ? (
              <p className="muted">Click available seats to select them (max {MAX_PICK}).</p>
            ) : (
              <>
                <ul className="order-items">
                  {selectedSeats.map((s) => (
                    <li key={s.id}>{s.section} {s.row}-{s.no} · {money(s.price_cents)}</li>
                  ))}
                </ul>
                <p className="total">Total {money(selectedTotal)}</p>
                <button className="btn primary" onClick={placeHold}>
                  Hold {selectedSeats.length} seat{selectedSeats.length > 1 ? 's' : ''} · 5 min
                </button>
              </>
            )}
          </div>
        )}
        <div className="panel card muted small">
          Live updates arrive over WebSocket — open a second window and watch
          seats flip as the rush plays out.
        </div>
      </aside>
    </main>
  )
}
