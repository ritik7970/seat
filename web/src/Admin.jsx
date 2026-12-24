import React, { useCallback, useEffect, useState } from 'react'
import { getJSON, postJSON, money } from './api.js'

export default function Admin() {
  const [stats, setStats] = useState(null)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    try {
      setStats(await getJSON('/api/admin/stats?event_id=1'))
      setErr('')
    } catch (e) {
      setErr(e.message)
    }
  }, [])

  useEffect(() => {
    load()
    const t = setInterval(load, 2000)
    return () => clearInterval(t)
  }, [load])

  const refund = async (id) => {
    try {
      await postJSON(`/api/orders/${id}/refund`)
      load()
    } catch (e) {
      setErr(e.message)
    }
  }

  if (!stats) return <main className="panel"><p className="muted">Loading box office…</p></main>

  const { counts, recent_orders: orders } = stats
  const total = counts.available + counts.held + counts.sold

  return (
    <main className="layout admin">
      <section className="panel">
        <div className="event-head">
          <div>
            <h1>Box Office</h1>
            <p className="muted">{stats.event.name}</p>
          </div>
          <div className={stats.double_sales === 0 ? 'chip ok' : 'chip bad'}>
            {stats.double_sales === 0 ? '✓ zero double-sales' : `✗ ${stats.double_sales} double-sales!`}
          </div>
        </div>

        {err && <div className="banner error">{err}</div>}

        <div className="stat-grid">
          <div className="stat"><b>{counts.sold}</b><span>sold</span></div>
          <div className="stat"><b>{counts.available}</b><span>available</span></div>
          <div className="stat"><b>{counts.held}</b><span>held now</span></div>
          <div className="stat"><b>{money(stats.revenue_cents)}</b><span>revenue</span></div>
          <div className="stat"><b>{stats.paid_orders}</b><span>paid orders</span></div>
          <div className="stat"><b>{stats.refunded_orders}</b><span>refunded</span></div>
          <div className="stat warn"><b>{stats.expiring_soon}</b><span>holds expiring ≤15s</span></div>
          <div className="stat"><b>{total}</b><span>seats total</span></div>
        </div>

        <div className="bar">
          <div className="bar-sold" style={{ width: `${(counts.sold / total) * 100}%` }} />
          <div className="bar-held" style={{ width: `${(counts.held / total) * 100}%` }} />
        </div>
        <p className="muted small">Sales progress — sold (green), held (amber), remainder available.</p>

        <h2>Recent orders</h2>
        <table className="orders">
          <thead>
            <tr><th>#</th><th>Customer</th><th>Total</th><th>Status</th><th /></tr>
          </thead>
          <tbody>
            {orders.length === 0 && (
              <tr><td colSpan={5} className="muted">No orders yet.</td></tr>
            )}
            {orders.map((o) => (
              <tr key={o.id}>
                <td>{o.id}</td>
                <td>{o.customer}</td>
                <td>{money(o.total_cents)}</td>
                <td>
                  <span className={`chip ${o.status === 'paid' ? 'available' : 'held'}`}>{o.status}</span>
                </td>
                <td>
                  {o.status === 'paid' && (
                    <button className="btn ghost small" onClick={() => refund(o.id)}>
                      Refund
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
    </main>
  )
}
