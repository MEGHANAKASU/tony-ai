# 🤖 TONY — A JARVIS-Inspired Personal AI Assistant

Tony is a full-stack personal AI assistant inspired by Iron Man's JARVIS. It doesn't just chat — it takes real actions: managing your calendar, reading and sending email, controlling your Mac, checking the weather, and more, all behind an Iron Man HUD interface.

> ⚠️ **Living project:** Tony is under active development. See `docs/` for the full Software Design Document (SDD).

## ✨ Features

- 🧠 **Long-term memory** — remembers personal facts, with automatic extraction from conversation
- 📅 **Calendar & reminders** — local store with two-way Google Calendar sync
- 📧 **Gmail** — reads unread summaries and composes/sends email
- 💬 **Messaging** — iMessage and WhatsApp integration
- 🌤️ **Live info** — weather, news briefings, and web search
- 🖥️ **macOS control** — Spotify, volume, app launching, screenshots, battery
- 👁️ **Vision** — understands and answers questions about images
- 🌍 **Multi-language** — English, Telugu, Hindi, Tamil, Kannada, Malayalam
- 🔔 **Proactive alerts** — heads-up before events and on new email
- 📱 **PWA** — installable on phone and desktop

## 🛠️ Tech Stack

- **Backend:** Python, Flask, Flask-CORS
- **AI:** Groq API (Llama 3.3 70B for chat, Llama 4 Scout for vision)
- **Frontend:** HTML/CSS/JS Iron Man HUD (Progressive Web App)
- **Integrations:** Google Calendar/Gmail/Drive, DuckDuckGo, macOS (AppleScript)

## 🚀 Getting Started

1. Clone the repo
```bash
   git clone https://github.com/MEGHANAKASU/tony-ai.git
   cd tony-ai
```
2. Install dependencies
```bash
   pip install -r requirements.txt
```
3. Create a `.env` file with your keys
4. Run the server
```bash
   python tony_server.py
```
5. Open `http://localhost:5050` (or the network URL on your phone, same WiFi)

## 📄 Documentation

The full Software Design Document is in [`docs/`](./docs) — covering architecture, modules, data design, and the development roadmap.

## 👤 Author

**Meghana Kasu** — Data & AI enthusiast building things end-to-end.

---
*Inspired by JARVIS. Built with Python.* 🦾
