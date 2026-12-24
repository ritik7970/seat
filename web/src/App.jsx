import React, { useState } from 'react'
import SeatMap from './SeatMap.jsx'
import Admin from './Admin.jsx'

export default function App() {
  const [tab, setTab] = useState('seats')
  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">◉</span> SeatDrop
          <span className="brand-sub">live ticketing · box office</span>
        </div>
        <nav className="tabs">
          <button className={tab === 'seats' ? 'tab active' : 'tab'} onClick={() => setTab('seats')}>
            Seat Map
          </button>
          <button className={tab === 'admin' ? 'tab active' : 'tab'} onClick={() => setTab('admin')}>
            Box Office
          </button>
        </nav>
      </header>
      {tab === 'seats' ? <SeatMap /> : <Admin />}
    </div>
  )
}
