# Toni AI — JARVIS-Inspired Personal AI Assistant

Toni is a full-stack personal AI assistant inspired by Iron Man's JARVIS. It doesn't just chat — it takes real actions on your Mac, all behind a JARVIS-style HUD interface built with cyan neon, Orbitron font, and arc reactor animations.

> Built by **Meghana Kasu** — Data & AI enthusiast

---

## Features

- **Wake word activation** — say "Tony" or "Toni" from anywhere, mic activates instantly
- **Long-term memory** — remembers personal facts across sessions with smart deduplication
- **Live weather** — real-time weather by city via OpenWeatherMap
- **Calendar & reminders** — local reminders with Google Calendar two-way sync
- **Gmail** — reads unread summaries, composes and sends email
- **iMessage & WhatsApp** — send messages by contact name
- **macOS control** — Spotify, volume, app launching, screenshots, battery status
- **Web search** — DuckDuckGo-powered, opens results in Chrome
- **YouTube & Spotify** — plays music by name, falls back gracefully
- **Vision** — understands images attached to messages
- **Multi-language** — English, Telugu, Hindi, Tamil, Kannada, Malayalam
- **Proactive alerts** — heads-up before calendar events and on new email
- **PWA** — installable on phone and desktop (offline shell)
- **JARVIS UI** — dark navy `#000d15`, cyan `#00c8ff` accent, Orbitron font, arc reactor animation

---

## Tech Stack

| Layer | Technology |
|---|---|
| Backend | Python, Flask, Flask-CORS |
| AI / LLM | Groq API — Llama 3.3 70B (chat), Llama 4 Scout (vision) |
| TTS | Edge TTS (neural voices, free) |
| Frontend | Vanilla HTML/CSS/JS — Progressive Web App |
| Integrations | Google Calendar, Gmail, macOS AppleScript, OpenWeatherMap, DuckDuckGo |

---

## Getting Started

**1. Clone the repo**
```bash
git clone https://github.com/MEGHANAKASU/tony-ai.git
cd tony-ai
```

**2. Install dependencies**
```bash
pip install -r requirements.txt
```

**3. Create a `.env` file**
```
GROQ_API_KEY=your_groq_key_here
OPENWEATHER_API_KEY=your_openweather_key_here
DEFAULT_CITY=YourCity
FLASK_SECRET_KEY=any_random_string
```

**4. Run**
```bash
python tony_server.py
```

**5. Open in Chrome**
```
http://localhost:5050
```

> For the best experience (mic access, app mode), open in Chrome — not Safari.

---

## Project Structure

```
tony-ai/
├── tony_server.py     # Flask backend — all AI, integrations, TTS
├── toni.html          # JARVIS-style frontend (single-file PWA)
├── toni_app.py        # Mac launcher — starts server + opens Chrome app mode
├── sw.js              # Service worker for PWA offline support
├── requirements.txt
└── docs/              # Full Software Design Document (SDD)
```

---

## Documentation

Full Software Design Document in [`docs/`](./docs) — architecture, modules, data design, and roadmap.

---

*Inspired by JARVIS. Built with Python.* 🦾
