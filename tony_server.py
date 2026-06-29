from flask import Flask, request, jsonify, send_from_directory, Response, redirect, session, stream_with_context
from flask_cors import CORS
import requests, os, re, json, uuid, subprocess, threading, time
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY', 'tony-dev-secret')
CORS(app, supports_credentials=True)

MAX_CONTEXT_TURNS = 20

# ── In-memory response cache ──────────────────────────────────────────────────
_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()

def _cache_get(key):
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry and time.time() < entry['exp']:
            print(f"[Cache] HIT {key}")
            return entry['val']
        return None

def _cache_set(key, val, ttl):
    with _CACHE_LOCK:
        _CACHE[key] = {'val': val, 'exp': time.time() + ttl}
    print(f"[Cache] SET {key} TTL={ttl}s")

def _cache_del(prefix=''):
    with _CACHE_LOCK:
        for k in [k for k in _CACHE if k.startswith(prefix)]:
            del _CACHE[k]
CALENDAR_FILE   = os.path.join(os.path.dirname(__file__), 'calendar.json')
REMINDERS_FILE  = os.path.join(os.path.dirname(__file__), 'reminders.json')
GCAL_CREDS_FILE = os.path.join(os.path.dirname(__file__), 'google_credentials.json')
GCAL_TOKEN_FILE = os.path.join(os.path.dirname(__file__), 'google_token.json')
GCAL_SCOPES     = ['https://www.googleapis.com/auth/calendar', 'https://www.googleapis.com/auth/gmail.modify']
GCAL_REDIRECT   = 'http://localhost:5050/auth/google/callback'
NOTES_FILE      = os.path.join(os.path.dirname(__file__), 'notes.json')
TODOS_FILE      = os.path.join(os.path.dirname(__file__), 'todos.json')
MEMORY_FILE     = os.path.join(os.path.dirname(__file__), 'tony_memory.json')
BRIEFING_FILE   = os.path.join(os.path.dirname(__file__), 'briefing.json')
PUSH_TOKEN_FILE = os.path.join(os.path.dirname(__file__), 'push_token.json')
ALERTED_FILE    = os.path.join(os.path.dirname(__file__), 'tony_alerted.json')
SHORTCUTS_FILE  = os.path.join(os.path.dirname(__file__), 'tony_shortcuts.json')
TIMERS          = {}   # active timers keyed by id
_current_location: dict = {}   # {lat, lon, label} updated via POST /location

# ── Google Calendar helpers ───────────────────────────────────────────────────

def gcal_get_service():
    """Return an authorised Google Calendar service, or None if not set up."""
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build

        if not os.path.exists(GCAL_CREDS_FILE):
            return None
        creds = None
        if os.path.exists(GCAL_TOKEN_FILE):
            creds = Credentials.from_authorized_user_file(GCAL_TOKEN_FILE, GCAL_SCOPES)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(GCAL_TOKEN_FILE, 'w') as f:
                f.write(creds.to_json())
        if not creds or not creds.valid:
            return None
        return build('calendar', 'v3', credentials=creds)
    except Exception as e:
        print(f"[GCal] Service error: {e}")
        return None

def gcal_is_connected():
    return gcal_get_service() is not None

def gcal_fetch_events(days=7):
    """Return upcoming Google Calendar events as a list of dicts."""
    cache_key = f'gcal:events:{days}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    service = gcal_get_service()
    if not service:
        return []
    try:
        now = datetime.now(timezone.utc).isoformat()
        end = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        result = service.events().list(
            calendarId='primary', timeMin=now, timeMax=end,
            maxResults=20, singleEvents=True, orderBy='startTime'
        ).execute()
        items = []
        for e in result.get('items', []):
            start = e['start'].get('dateTime', e['start'].get('date', ''))
            date  = start[:10]
            ttime = start[11:16] if 'T' in start else None
            items.append({
                'id':    'g_' + e['id'][:8],
                'title': e.get('summary', '(No title)'),
                'date':  date,
                'time':  ttime,
                'notes': e.get('description', ''),
                'source': 'google',
            })
        _cache_set(cache_key, items, ttl=600)  # 10 min
        return items
    except Exception as e:
        print(f"[GCal] Fetch error: {e}")
        return []

def gcal_add_event(title, date, time_str=None, notes=''):
    """Add an event to Google Calendar primary. Returns True on success."""
    service = gcal_get_service()
    if not service:
        return False
    try:
        # Default timezone from env; fallback to UTC
        tz = os.getenv('TIMEZONE', 'Asia/Kolkata')
        if time_str:
            body = {
                'summary': title,
                'description': notes,
                'start': {'dateTime': f"{date}T{time_str}:00", 'timeZone': tz},
                'end':   {'dateTime': f"{date}T{time_str}:00", 'timeZone': tz},
            }
        else:
            body = {
                'summary': title,
                'description': notes,
                'start': {'date': date},
                'end':   {'date': date},
            }
        service.events().insert(calendarId='primary', body=body).execute()
        return True
    except Exception as e:
        print(f"[GCal] Add event error: {e}")
        return False

def gcal_context(query_text):
    """Return Google Calendar events as an injectable context string."""
    events = gcal_fetch_events(days=14)
    if not events:
        return None
    today = datetime.now().date()
    t     = query_text.lower()
    if 'today' in t:
        events = [e for e in events if e['date'] == today.strftime('%Y-%m-%d')]
        label  = 'today'
    elif 'tomorrow' in t:
        events = [e for e in events if e['date'] == (today + timedelta(days=1)).strftime('%Y-%m-%d')]
        label  = 'tomorrow'
    elif 'week' in t:
        events = [e for e in events if e['date'] <= (today + timedelta(days=7)).strftime('%Y-%m-%d')]
        label  = 'this week'
    else:
        label = 'upcoming'
    if not events:
        return None
    lines = [f"• {e['title']} on {e['date']}" + (f" at {e['time']}" if e['time'] else '')
             for e in events]
    return f"[GOOGLE CALENDAR — {label.upper()}]\n" + "\n".join(lines)

# ── Google OAuth routes ───────────────────────────────────────────────────────

_gcal_flow = None  # kept in memory between /auth/google and /auth/google/callback

@app.route('/auth/google')
def auth_google():
    global _gcal_flow
    if not os.path.exists(GCAL_CREDS_FILE):
        return jsonify({'error': 'google_credentials.json not found in project folder'}), 404
    try:
        from google_auth_oauthlib.flow import Flow
        os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
        flow = Flow.from_client_secrets_file(GCAL_CREDS_FILE, scopes=GCAL_SCOPES,
                                             redirect_uri=GCAL_REDIRECT)
        auth_url, _ = flow.authorization_url(access_type='offline',
                                             include_granted_scopes='true',
                                             prompt='consent')
        _gcal_flow = flow  # preserve code_verifier for callback
        return redirect(auth_url)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/auth/google/callback')
def auth_google_callback():
    global _gcal_flow
    try:
        os.environ['OAUTHLIB_INSECURE_TRANSPORT'] = '1'
        if not _gcal_flow:
            return "<h2>Error</h2><p>No active auth flow. <a href='/auth/google'>Try again</a></p>", 400
        # oauthlib requires https in the response URL even on localhost
        auth_response = request.url.replace('http://', 'https://', 1)
        _gcal_flow.fetch_token(authorization_response=auth_response)
        with open(GCAL_TOKEN_FILE, 'w') as f:
            f.write(_gcal_flow.credentials.to_json())
        _gcal_flow = None
        print("[GCal] ✅ Connected and token saved.")
        return redirect('/?gcal=connected')
    except Exception as e:
        err = str(e)
        print(f"[GCal] ❌ Callback error: {err}")
        return f"""
        <h2>Google Calendar auth failed</h2>
        <pre style="color:red">{err}</pre>
        <p><a href="/auth/google">← Try again</a></p>
        """, 500

@app.route('/auth/google/status')
def auth_google_status():
    return jsonify({'connected': gcal_is_connected()})

@app.route('/auth/google/disconnect')
def auth_google_disconnect():
    if os.path.exists(GCAL_TOKEN_FILE):
        os.remove(GCAL_TOKEN_FILE)
    return jsonify({'disconnected': True})

# ── Calendar helpers ──────────────────────────────────────────────────────────

def load_calendar():
    if os.path.exists(CALENDAR_FILE):
        with open(CALENDAR_FILE) as f:
            return json.load(f)
    return []

def save_calendar(events):
    with open(CALENDAR_FILE, 'w') as f:
        json.dump(events, f, indent=2)

# Verbs that signal the user wants to ADD something to the calendar
CALENDAR_ADD_PATTERNS = [
    r'\b(add|schedule|remind|book|create|put)\b.{0,40}\b(meeting|appointment|event|reminder|call|task|dentist|doctor|interview|lunch|dinner|class|session)\b',
    r'\b(remind me|set a reminder|add to (my )?calendar|schedule a|book a)\b',
    r'\b(meeting|appointment|call|interview)\b.{0,20}\b(at|on|tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b',
]

# Phrases that signal the user wants to VIEW their calendar
CALENDAR_VIEW_PATTERNS = [
    r'\b(my calendar|my schedule|what.s on|what do i have|any meetings|upcoming events?)\b',
    r'\b(show|check|view|see|list).{0,15}\b(calendar|schedule|events?|meetings?|appointments?)\b',
    r"\b(what('?s| is) (today'?s?|tomorrow'?s?|this week'?s?) (schedule|plan|agenda))\b",
    r'\b(do i have (anything|something|any) (today|tomorrow|this week))\b',
]

# Verbs that signal the user wants to DELETE an event
CALENDAR_DELETE_PATTERNS = [
    r'\b(cancel|remove|delete|clear).{0,30}\b(meeting|appointment|event|reminder|call|task)\b',
]

def detect_calendar_intent(text):
    t = text.lower()
    for p in CALENDAR_ADD_PATTERNS:
        if re.search(p, t): return 'add'
    for p in CALENDAR_DELETE_PATTERNS:
        if re.search(p, t): return 'delete'
    for p in CALENDAR_VIEW_PATTERNS:
        if re.search(p, t): return 'view'
    return None

def extract_event_with_ai(text):
    """Use a fast model to parse natural-language event text into structured JSON."""
    today = datetime.now().strftime('%Y-%m-%d (%A)')
    prompt = (
        f"Today is {today}. Extract a calendar event from this message and return ONLY a JSON object.\n"
        f"Message: \"{text}\"\n"
        f"Return exactly: {{\"title\": \"short event name\", \"date\": \"YYYY-MM-DD\", \"time\": \"HH:MM or null\", \"notes\": \"any extra detail or empty string\"}}\n"
        f"Use 24h time. If date is unclear use today's date. Return ONLY the JSON, no explanation."
    )
    try:
        r = requests.post(
            'https://api.groq.com/openai/v1/chat/completions',
            headers={'Authorization': f'Bearer {os.getenv("GROQ_API_KEY")}', 'Content-Type': 'application/json'},
            json={
                'model': 'llama-3.1-8b-instant',
                'messages': [{'role': 'user', 'content': prompt}],
                'max_tokens': 120, 'temperature': 0
            },
            timeout=6
        )
        content = r.json()['choices'][0]['message']['content'].strip()
        match = re.search(r'\{.*\}', content, re.DOTALL)
        if match:
            return json.loads(match.group())
    except Exception as e:
        print(f"[Calendar] Event extraction failed: {e}")
    return None

# ── Reminder helpers ─────────────────────────────────────────────────────────

def load_reminders():
    if os.path.exists(REMINDERS_FILE):
        with open(REMINDERS_FILE) as f:
            return json.load(f)
    return []

def save_reminders(data):
    with open(REMINDERS_FILE, 'w') as f:
        json.dump(data, f, indent=2)

REMINDER_INTENT_PATTERNS = [
    r'\b(remind me|set a reminder|alert me|notify me|ping me)\b',
    r"\bdon'?t let me forget\b",
    r'\breminder\s+(for|at|in)\b',
]

def detect_reminder_intent(text):
    t = text.lower()
    return any(re.search(p, t) for p in REMINDER_INTENT_PATTERNS)

def extract_reminder_with_ai(text):
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M (%A)')
    prompt = (
        f"Now is {now_str}. Extract a reminder from this message and return ONLY JSON.\n"
        f"Message: \"{text}\"\n"
        f"Return exactly: {{\"message\": \"short reminder text\", \"datetime\": \"YYYY-MM-DDTHH:MM:00\"}}\n"
        f"Use 24h time. If time is relative (e.g. 'in 10 minutes'), calculate the absolute datetime. "
        f"Return ONLY the JSON."
    )
    try:
        r = requests.post(
            'https://api.groq.com/openai/v1/chat/completions',
            headers={'Authorization': f'Bearer {os.getenv("GROQ_API_KEY")}',
                     'Content-Type': 'application/json'},
            json={'model': 'llama-3.1-8b-instant',
                  'messages': [{'role': 'user', 'content': prompt}],
                  'max_tokens': 80, 'temperature': 0},
            timeout=6
        )
        content = r.json()['choices'][0]['message']['content'].strip()
        match = re.search(r'\{.*\}', content, re.DOTALL)
        if match:
            return json.loads(match.group())
    except Exception as e:
        print(f"[Reminder] Extraction failed: {e}")
    return None

def fire_reminder(reminder):
    msg = reminder.get('message', 'Hey Boss!')
    # macOS notification
    safe_msg = msg.replace('"', "'")
    subprocess.run(
        ['osascript', '-e',
         f'display notification "{safe_msg}" with title "T.O.N.Y" subtitle "Reminder" sound name "Glass"'],
        timeout=3
    )
    # Also push to Android if token registered
    send_push_notification('TONY Reminder', msg)
    print(f"[Reminder] Fired: {msg}")

def _reminder_loop():
    first_run = True
    while True:
        try:
            now = datetime.now()
            reminders = load_reminders()
            changed = False
            for r in reminders:
                if r.get('fired') or r.get('acknowledged'):
                    continue
                try:
                    due = datetime.fromisoformat(r['datetime'])
                    overdue_mins = (now - due).total_seconds() / 60
                    if now >= due:
                        # On first run, silently dismiss reminders older than 60 minutes
                        if first_run and overdue_mins > 60:
                            r['fired'] = True
                            r['acknowledged'] = True
                            changed = True
                            print(f"[Reminder] Auto-dismissed stale: {r.get('message','')}")
                        else:
                            r['fired'] = True
                            changed = True
                            fire_reminder(r)
                except Exception:
                    pass
            if changed:
                save_reminders(reminders)
            first_run = False
        except Exception as e:
            print(f"[Reminder loop] Error: {e}")
        time.sleep(10)

# Start background reminder checker (only in the actual app process, not the reloader)
if os.environ.get('WERKZEUG_RUN_MAIN') == 'true' or not os.environ.get('WERKZEUG_RUN_MAIN'):
    _t = threading.Thread(target=_reminder_loop, daemon=True)
    _t.start()

# ── System control helpers ────────────────────────────────────────────────────

APP_NAME_MAP = {
    'chrome': 'Google Chrome', 'browser': 'Google Chrome',
    'safari': 'Safari', 'firefox': 'Firefox',
    'spotify': 'Spotify', 'music': 'Music', 'itunes': 'Music',
    'terminal': 'Terminal', 'iterm': 'iTerm',
    'vscode': 'Visual Studio Code', 'vs code': 'Visual Studio Code', 'code': 'Visual Studio Code',
    'notes': 'Notes', 'mail': 'Mail', 'messages': 'Messages',
    'slack': 'Slack', 'zoom': 'Zoom', 'discord': 'Discord',
    'finder': 'Finder', 'whatsapp': 'WhatsApp',
    'photos': 'Photos', 'facetime': 'FaceTime',
    'xcode': 'Xcode', 'figma': 'Figma', 'notion': 'Notion',
}

SYSTEM_INTENT_PATTERNS = {
    'spotify':     [r'\bspotify\b',
                    r'\b(play|pause|resume|skip|next|previous)\s+(\w+\s+)?(song|track|music)\b',
                    r'\b(next|skip)\s+track\b', r'\bwhat.s\s+playing\b',
                    r'\bplay\s+music\b', r'\b(pause|resume|stop)\s+(the\s+)?music\b',
                    r'\b(next|previous|skip)\s+song\b',
                    # "play aya sher" / "play [any song title]" — broad catch
                    # exclude: "play on/in youtube", "play this/the video", "play it"
                    r'\bplay\s+(?!on\b|this\b|the\b|that\b|it\b)(?!.*\b(?:on|in)\s+youtube\b)[a-zA-Z]\w*\s+\w'],
    'volume':      [r'\bvolume\b', r'\bmute\b', r'\bunmute\b',
                    r'\b(louder|quieter|silent|softer)\b'],
    'open_app':    [r'\b(open|launch|start)\s+\w'],
    'battery':     [r'\bbattery\b', r'\bcharge\b', r'\bpower level\b'],
    'system_info': [r'\b(cpu|ram|memory|disk|storage|system info|performance|specs)\b'],
    'screenshot':  [r'\bscreenshot\b', r'\bscreen(grab|shot|cap)\b'],
}

def detect_system_intent(text):
    t = text.lower()
    for intent, patterns in SYSTEM_INTENT_PATTERNS.items():
        if any(re.search(p, t) for p in patterns):
            return intent
    return None

def _run(cmd, timeout=5):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

def handle_volume(text):
    t = text.lower()
    try:
        cur_raw = _run(['osascript', '-e', 'output volume of (get volume settings)']).stdout.strip()
        current = int(cur_raw) if cur_raw.isdigit() else 50

        if re.search(r'\bunmute\b', t) or ('mute' in t and 'un' in t):
            _run(['osascript', '-e', 'set volume without output muted'])
            return f"Unmuted. Volume is at {current}."

        if re.search(r'\bmute\b', t):
            _run(['osascript', '-e', 'set volume with output muted'])
            return "Muted."

        num = re.search(r'\b(\d{1,3})\b', t)
        if num:
            val = max(0, min(100, int(num.group())))
            _run(['osascript', '-e', f'set volume output volume {val}'])
            return f"Volume set to {val}."

        if any(w in t for w in ['max', 'full', 'blast', '100']):
            _run(['osascript', '-e', 'set volume output volume 100'])
            return "Volume maxed out."

        if any(w in t for w in ['up', 'louder', 'increase', 'raise', 'higher']):
            new = min(100, current + 15)
            _run(['osascript', '-e', f'set volume output volume {new}'])
            return f"Turned up from {current} to {new}."

        if any(w in t for w in ['down', 'lower', 'quieter', 'decrease', 'softer', 'reduce']):
            new = max(0, current - 15)
            _run(['osascript', '-e', f'set volume output volume {new}'])
            return f"Turned down from {current} to {new}."

        return f"Volume is currently at {current}."
    except Exception as e:
        return f"Volume control failed: {e}"

def handle_open_app(text):
    patterns = [
        r'(?:open|launch|start)\s+(?:up\s+)?(.+?)(?:\s*$|\s+for\s|\s+and\s|\?|\.)',
    ]
    app_raw = None
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            app_raw = m.group(1).strip()
            break
    if not app_raw:
        return "Not sure which app to open, Boss — say the name."

    name_lower = app_raw.lower()

    # Web shortcuts
    web_map = {
        'youtube': 'https://youtube.com', 'gmail': 'https://gmail.com',
        'google': 'https://google.com', 'github': 'https://github.com',
        'instagram': 'https://instagram.com', 'twitter': 'https://twitter.com',
        'x': 'https://x.com', 'linkedin': 'https://linkedin.com',
        'whatsapp': 'https://web.whatsapp.com', 'netflix': 'https://netflix.com',
        'amazon': 'https://amazon.com', 'maps': 'https://maps.google.com',
        'reddit': 'https://reddit.com', 'chatgpt': 'https://chat.openai.com',
        'notion': 'https://notion.so', 'figma': 'https://figma.com',
    }
    if name_lower in web_map:
        _open_in_chrome(web_map[name_lower])
        return f"Opening {app_raw} in your browser, Boss."

    app_name = APP_NAME_MAP.get(name_lower, app_raw.title())
    result = _run(['open', '-a', app_name])
    if result.returncode == 0:
        return f"Opening {app_name}."
    return f"Couldn't find '{app_name}'. Double-check the app name?"

def handle_battery():
    try:
        out = _run(['pmset', '-g', 'batt']).stdout
        pct = re.search(r'(\d+)%', out)
        pct_str = pct.group(1) if pct else '?'
        if 'AC Power' in out:
            status = 'fully charged' if 'charged;' in out else 'charging'
        else:
            status = 'on battery'
        time_left = re.search(r'(\d+:\d+) remaining', out)
        time_str = f", {time_left.group(1)} remaining" if time_left else ''
        return f"Battery at {pct_str}%, {status}{time_str}."
    except Exception as e:
        return f"Couldn't read battery: {e}"

def handle_system_info():
    try:
        import psutil
        cpu   = psutil.cpu_percent(interval=0.5)
        ram   = psutil.virtual_memory()
        disk  = psutil.disk_usage('/')
        return (f"CPU: {cpu}% | "
                f"RAM: {round(ram.used/1e9,1)}GB / {round(ram.total/1e9,1)}GB | "
                f"Disk: {round(disk.free/1e9,1)}GB free of {round(disk.total/1e9,1)}GB.")
    except ImportError:
        try:
            out = _run(['top', '-l', '1', '-n', '0'], timeout=6).stdout
            cpu = re.search(r'CPU usage:\s*([\d.]+)%\s*user', out)
            return f"CPU: {cpu.group(1) if cpu else '?'}%. (Install psutil for full stats)"
        except Exception as e:
            return f"System info unavailable: {e}"

def handle_screenshot():
    try:
        ts   = datetime.now().strftime('%Y%m%d_%H%M%S')
        path = os.path.expanduser(f'~/Desktop/tony_{ts}.png')
        _run(['screencapture', '-x', path])
        return f"Screenshot saved to Desktop as tony_{ts}.png."
    except Exception as e:
        return f"Screenshot failed: {e}"

def _spotify(cmd):
    return _run(['osascript', '-e', f'tell application "Spotify" to {cmd}']).stdout.strip()

def handle_spotify(text):
    t = text.lower()
    try:
        # Ensure Spotify is open
        running = _run(['osascript', '-e',
            'tell application "System Events" to (name of processes) contains "Spotify"'
        ]).stdout.strip()
        if running != 'true':
            _run(['open', '-a', 'Spotify'])
            import time as _time; _time.sleep(2)

        if any(w in t for w in ['pause', 'stop']):
            _spotify('pause')
            return "Paused, Boss."

        if any(w in t for w in ['resume', 'unpause']):
            _spotify('play')
            track  = _spotify('name of current track')
            artist = _spotify('artist of current track')
            return f"Resumed — {track} by {artist}, Boss."

        if any(w in t for w in ['next', 'skip', 'forward']):
            _spotify('next track')
            track  = _spotify('name of current track')
            artist = _spotify('artist of current track')
            return f"Skipped. Now playing: {track} by {artist}."

        if any(w in t for w in ['previous', 'back', 'rewind']):
            _spotify('previous track')
            track  = _spotify('name of current track')
            return f"Going back. Now playing: {track}."

        if any(w in t for w in ['what', 'playing', 'current']):
            track  = _spotify('name of current track')
            artist = _spotify('artist of current track')
            return f"Playing: {track} by {artist}, Boss." if track else "Nothing playing on Spotify right now."

        # "play [song/artist]" — search and play
        search_match = re.search(
            r'\bplay\s+(?:some\s+)?(?:songs?\s+by\s+|music\s+by\s+|artist\s+)?(.+)',
            t, re.IGNORECASE
        )
        if search_match:
            query = search_match.group(1).strip().rstrip('.,!?')
            # Strip trailing "on/in spotify/youtube" from query
            query = re.sub(r'\s+(?:on|in)\s+(?:spotify|youtube|music)\s*$', '', query, flags=re.IGNORECASE).strip()
            if query and query not in ('music', 'something', 'spotify'):
                uri = f"spotify:search:{query.replace(' ', '+')}"
                result = _run(['osascript', '-e',
                    f'tell application "Spotify" to play track "{uri}"'
                ])
                if result.returncode == 0:
                    return f"Playing \"{query}\" on Spotify, Boss."
                # Spotify command failed — fall through to YouTube fallback below
                yt_url = f"https://www.youtube.com/results?search_query={requests.utils.quote(query)}"
                _open_in_chrome(yt_url)
                return f"Spotify didn't respond — opening YouTube for \"{query}\", Boss."

        # fallback — just resume
        _spotify('play')
        track  = _spotify('name of current track')
        artist = _spotify('artist of current track')
        return f"Playing: {track} by {artist}, Boss." if track else "Spotify is now playing, Boss."

    except Exception as e:
        # Spotify not installed/available — fall back to YouTube music search
        search_match = re.search(
            r'\bplay\s+(?:some\s+)?(.+?)(?:\s+on\s+spotify)?\s*$', text, re.IGNORECASE
        )
        if search_match:
            query = search_match.group(1).strip().rstrip('.,!?')
            if query and query not in ('music', 'something', 'spotify'):
                yt_url = f"https://www.youtube.com/results?search_query={requests.utils.quote(query)}"
                _open_in_chrome(yt_url)
                return f"Spotify isn't available — opening YouTube for \"{query}\", Boss."
        return f"Couldn't open Spotify, Boss. Say 'play X on YouTube' to play via browser."

# ── News helpers ──────────────────────────────────────────────────────────────
import feedparser

NEWS_FEEDS = {
    'world':   'https://feeds.skynews.com/feeds/rss/world.xml',
    'tech':    'https://feeds.skynews.com/feeds/rss/technology.xml',
    'india':   'https://timesofindia.indiatimes.com/rssfeedstopstories.cms',
    'sports':  'https://feeds.skynews.com/feeds/rss/sports.xml',
    'science': 'https://feeds.skynews.com/feeds/rss/science.xml',
}
_NEWS_HEADERS = {'User-Agent': 'Mozilla/5.0 (compatible; TonyAI/1.0)'}

NEWS_INTENT_PATTERNS = [
    r'\b(news|headlines|briefing|what.s happening|what.s going on)\b',
    r'\b(latest|today.s|current)\s+(news|updates|headlines|events)\b',
    r'\btell me (about )?(the )?(news|world|headlines)\b',
    r'\bwhat.s (going on|new|happening)\b',
]

NEWS_CATEGORY_MAP = {
    'tech':    ['tech', 'technology', 'ai', 'gadget', 'software', 'app'],
    'india':   ['india', 'indian', 'bollywood', 'desi'],
    'sports':  ['sport', 'sports', 'cricket', 'football', 'game', 'ipl'],
    'science': ['science', 'space', 'health', 'climate', 'nasa'],
}

def detect_news_intent(text):
    t = text.lower()
    return any(re.search(p, t) for p in NEWS_INTENT_PATTERNS)

def get_news_category(text):
    t = text.lower()
    for cat, keywords in NEWS_CATEGORY_MAP.items():
        if any(k in t for k in keywords):
            return cat
    return 'world'

def fetch_news(category='world', count=6):
    url = NEWS_FEEDS.get(category, NEWS_FEEDS['world'])
    try:
        r = requests.get(url, headers=_NEWS_HEADERS, timeout=8)
        feed = feedparser.parse(r.text)
        items = feed.entries[:count]
        if not items:
            # fallback to world news
            r = requests.get(NEWS_FEEDS['world'], headers=_NEWS_HEADERS, timeout=8)
            feed = feedparser.parse(r.text)
            items = feed.entries[:count]
        if not items:
            return None
        lines = [f"{i+1}. {e.title}" for i, e in enumerate(items)]
        return f"[LIVE NEWS — {category.upper()}]\n" + "\n".join(lines)
    except Exception as e:
        return f"[NEWS] Could not fetch headlines: {e}"

def get_calendar_context(query_text):
    events = load_calendar()
    if not events:
        return "[CALENDAR] No events saved yet."

    today = datetime.now().date()
    t = query_text.lower()

    if 'today' in t:
        target = today.strftime('%Y-%m-%d')
        label = 'today'
        relevant = [e for e in events if e.get('date') == target]
    elif 'tomorrow' in t:
        target = (today + timedelta(days=1)).strftime('%Y-%m-%d')
        label = 'tomorrow'
        relevant = [e for e in events if e.get('date') == target]
    elif 'week' in t:
        end = (today + timedelta(days=7)).strftime('%Y-%m-%d')
        label = 'this week'
        relevant = [e for e in events if today.strftime('%Y-%m-%d') <= e.get('date', '') <= end]
    else:
        end = (today + timedelta(days=30)).strftime('%Y-%m-%d')
        label = 'upcoming (next 30 days)'
        relevant = [e for e in events if today.strftime('%Y-%m-%d') <= e.get('date', '') <= end]

    relevant.sort(key=lambda e: (e.get('date', ''), e.get('time', '')))

    if not relevant:
        return f"[CALENDAR] No events {label}."

    lines = []
    for e in relevant:
        t_str = f" at {e['time']}" if e.get('time') else ''
        n_str = f" — {e['notes']}" if e.get('notes') else ''
        lines.append(f"• {e['title']} on {e['date']}{t_str}{n_str}")

    return f"[CALENDAR — {label}]\n" + "\n".join(lines)

# ── Reminder API endpoints ───────────────────────────────────────────────────

@app.route("/reminders", methods=["GET"])
def get_reminders():
    reminders = load_reminders()
    today = datetime.now().strftime('%Y-%m-%d')
    upcoming = [r for r in reminders
                if not r.get('acknowledged')
                and r.get('datetime', '')[:10] >= today]
    upcoming.sort(key=lambda r: r.get('datetime', ''))
    return jsonify(upcoming)

@app.route("/reminders/pending", methods=["GET"])
def get_pending_reminders():
    reminders = load_reminders()
    pending = [r for r in reminders if r.get('fired') and not r.get('acknowledged')]
    return jsonify(pending)

@app.route("/reminders/<rid>/ack", methods=["POST"])
def ack_reminder(rid):
    reminders = load_reminders()
    for r in reminders:
        if r.get('id') == rid:
            r['acknowledged'] = True
    save_reminders(reminders)
    return jsonify({'acked': rid})

@app.route("/reminders/<rid>", methods=["DELETE"])
def delete_reminder(rid):
    reminders = load_reminders()
    updated = [r for r in reminders if r.get('id') != rid]
    save_reminders(updated)
    return jsonify({'deleted': rid})

# ── Browser helpers ──────────────────────────────────────────────────────────

_CHROME_PATHS = [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Users/meghanakasu/Downloads/Visual Studio Code.app/../../../Google Chrome.app/Contents/MacOS/Google Chrome',
]

def _open_in_chrome(url: str):
    """Open URL in a new Chrome tab. Falls back to system default browser."""
    chrome = next((p for p in _CHROME_PATHS if os.path.exists(p)), None)
    if chrome:
        _run([chrome, url])
    else:
        _run(['open', url])

# ── Browser control ──────────────────────────────────────────────────────────

def detect_browser_intent(text):
    t = text.lower()
    return bool(re.search(
        r'\b(open|go to|navigate to|take me to|search (on |for |youtube|google)|play (on|in) youtube|youtube search|google search)\b', t
    ))

def handle_browser(text):
    t = text.lower()

    # Redirect folder requests to file handler
    if re.search(r'\b(downloads|desktop|documents|pictures|music)\s*(folder)?\b', t):
        return handle_file(text)

    # YouTube search
    yt = re.search(r'\bsearch\s+youtube\s+for\s+(.+)', t)
    if not yt: yt = re.search(r'\byoutube\s+search\s+(.+)', t)
    if not yt: yt = re.search(r'(?:search for|find)\s+(.+?)\s+on youtube', t)
    if not yt: yt = re.search(r'\bplay\s+(.+?)\s+(?:on|in) youtube', t)
    if yt:
        query = yt.group(1).strip()
        url = f"https://www.youtube.com/results?search_query={requests.utils.quote(query)}"
        _open_in_chrome(url)
        return f"Searching YouTube for '{query}', Boss."

    # Google search: "search google for X" / "google X"
    gs = re.search(r'(?:search (?:google )?for|google|search)\s+(.+?)(?:\s+on google)?$', t)
    if gs and 'youtube' not in t:
        query = gs.group(1).strip()
        url = f"https://www.google.com/search?q={requests.utils.quote(query)}"
        _open_in_chrome(url)
        return f"Searching Google for '{query}', Boss."

    # Direct URL or site: "open youtube" / "go to github"
    site = re.search(r'(?:open|go to|navigate to|take me to)\s+(.+)', t)
    if site:
        target = site.group(1).strip()
        if '.' in target and ' ' not in target:
            url = target if target.startswith('http') else f"https://{target}"
            _open_in_chrome(url)
            return f"Opening {target}, Boss."
        return handle_open_app(text)

    return "Where should I take you, Boss?"

# ── File management ───────────────────────────────────────────────────────────

def detect_file_intent(text):
    t = text.lower()
    return bool(re.search(
        r'\b(find file|find my|open file|open my|show my|locate|where is my|search for file|open downloads|open desktop|open documents|summarize (the |this |my )?pdf|read (the |this |my )?pdf)\b', t
    ))

def handle_file(text):
    t = text.lower()

    # Open common folders
    folder_map = {
        'downloads': os.path.expanduser('~/Downloads'),
        'desktop':   os.path.expanduser('~/Desktop'),
        'documents': os.path.expanduser('~/Documents'),
        'pictures':  os.path.expanduser('~/Pictures'),
        'music':     os.path.expanduser('~/Music'),
    }
    for name, path in folder_map.items():
        if name in t:
            _run(['open', path])
            return f"Opening {name.title()} folder, Boss."

    # Summarize PDF
    if re.search(r'\b(summarize|read|explain)\b.*(pdf|document|file)', t):
        # Find most recent PDF in Downloads or Desktop
        for folder in ['~/Downloads', '~/Desktop', '~/Documents']:
            folder_path = os.path.expanduser(folder)
            pdfs = sorted(
                [f for f in os.listdir(folder_path) if f.endswith('.pdf')],
                key=lambda f: os.path.getmtime(os.path.join(folder_path, f)),
                reverse=True
            )
            if pdfs:
                pdf_path = os.path.join(folder_path, pdfs[0])
                try:
                    import subprocess as sp
                    text_out = sp.run(['pdftotext', pdf_path, '-'], capture_output=True, text=True)
                    if text_out.returncode == 0 and text_out.stdout.strip():
                        content = text_out.stdout[:3000]
                        return f"[PDF CONTENT from {pdfs[0]}]:\n{content}\n\nSummarize this PDF for the Boss in 3-4 sentences."
                except Exception:
                    pass
                _run(['open', pdf_path])
                return f"Opened {pdfs[0]} for you, Boss. I couldn't extract text to summarize it directly."
        return "No PDFs found in Downloads, Desktop, or Documents, Boss."

    # Spotlight search for a file
    query = re.sub(r'\b(find|open|show|locate|where is|my|file|the)\b', '', text, flags=re.IGNORECASE).strip()
    if query:
        result = subprocess.run(['mdfind', '-name', query], capture_output=True, text=True, timeout=5)
        files = [f for f in result.stdout.strip().split('\n') if f and not f.startswith('/System')][:5]
        if files:
            _run(['open', files[0]])
            names = [os.path.basename(f) for f in files]
            return f"Found and opened '{names[0]}', Boss. Other matches: {', '.join(names[1:]) if len(names) > 1 else 'none'}."
        return f"Couldn't find '{query}' on your Mac, Boss."

    return "What file should I find, Boss?"

# ── Push notifications (Expo) ─────────────────────────────────────────────────

def send_push(title, body, data=None):
    """Send a push notification using the existing push system."""
    send_push_notification(title, body)

# ── Google Drive ──────────────────────────────────────────────────────────────

def detect_drive_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(google drive|drive|my drive|drive files?|find on drive|open on drive)\b', t))

def get_drive_service():
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        if not os.path.exists(GCAL_TOKEN_FILE): return None
        creds = Credentials.from_authorized_user_file(GCAL_TOKEN_FILE, GCAL_SCOPES)
        return build('drive', 'v3', credentials=creds)
    except Exception as e:
        print(f"[Drive] Service error: {e}")
        return None

def handle_drive(text):
    t = text.lower()
    service = get_drive_service()
    if not service:
        return "Google Drive isn't connected yet, Boss. Connect Google Calendar first and it'll work."

    try:
        query = re.sub(r'\b(google drive|drive|find|open|show|my|files?|on|the)\b', '', t).strip()
        if not query or re.search(r'\b(list|show|what|all)\b', t):
            results = service.files().list(
                pageSize=6, orderBy='modifiedTime desc',
                fields="files(id,name,mimeType,webViewLink)"
            ).execute()
        else:
            results = service.files().list(
                q=f"name contains '{query}'", pageSize=5,
                fields="files(id,name,mimeType,webViewLink)"
            ).execute()

        files = results.get('files', [])
        if not files: return "No files found on your Drive, Boss."

        lines = []
        for f in files:
            icon = '📁' if 'folder' in f['mimeType'] else '📄'
            lines.append(f"{icon} {f['name']}")

        # Open first result if it was a specific search
        if query and not re.search(r'\b(list|show|all)\b', t):
            _run(['open', files[0]['webViewLink']])
            return f"Opening '{files[0]['name']}' from your Drive, Boss."

        return f"Recent Drive files, Boss:\n" + "\n".join(lines)
    except Exception as e:
        print(f"[Drive] Error: {e}")
        return f"Couldn't access Drive right now, Boss: {str(e)}"

# ── Language detection helper ─────────────────────────────────────────────────

def detect_language(text):
    """Detect if text contains Indian language characters or is English."""
    # Telugu unicode range: 0C00–0C7F
    if any('ఀ' <= c <= '౿' for c in text):
        return 'te'
    # Hindi/Devanagari: 0900–097F
    if any('ऀ' <= c <= 'ॿ' for c in text):
        return 'hi'
    # Tamil: 0B80–0BFF
    if any('஀' <= c <= '௿' for c in text):
        return 'ta'
    # Kannada: 0C80–0CFF
    if any('ಀ' <= c <= '೿' for c in text):
        return 'kn'
    # Malayalam: 0D00–0D7F
    if any('ഀ' <= c <= 'ൿ' for c in text):
        return 'ml'
    return 'en'

import asyncio as _asyncio

# Persistent event loop for Edge TTS — avoids creating a new loop per request
_tts_loop = _asyncio.new_event_loop()
_tts_thread = None

def _start_tts_loop():
    _tts_loop.run_forever()

def _ensure_tts_loop():
    global _tts_thread
    if _tts_thread is None or not _tts_thread.is_alive():
        _tts_thread = threading.Thread(target=_start_tts_loop, daemon=True)
        _tts_thread.start()

async def _edge_tts_async(text, voice):
    import edge_tts, io
    communicate = edge_tts.Communicate(text, voice)
    buf = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    buf.seek(0)
    return buf.read()

def edge_tts_speak(text, voice):
    """Run Edge TTS on the persistent event loop — fast, no new loop overhead."""
    _ensure_tts_loop()
    future = _asyncio.run_coroutine_threadsafe(_edge_tts_async(text, voice), _tts_loop)
    return future.result(timeout=15)

def gtts_speak(text, lang='en'):
    """Generate audio using Google TTS, return MP3 bytes."""
    from gtts import gTTS
    import io
    tts = gTTS(text=text, lang=lang, slow=False)
    buf = io.BytesIO()
    tts.write_to_fp(buf)
    buf.seek(0)
    return buf.read()

# Edge TTS voice map per language
EDGE_VOICES = {
    'en':  'en-IN-PrabhatNeural',   # Indian English male
    'hi':  'hi-IN-MadhurNeural',    # Hindi male
    'te':  'te-IN-MohanNeural',     # Telugu male
    'ta':  'ta-IN-ValluvarNeural',  # Tamil male
    'kn':  'kn-IN-GaganNeural',     # Kannada male
    'ml':  'ml-IN-MidhunNeural',    # Malayalam male
    'bn':  'bn-IN-BashkarNeural',   # Bengali male
}

# ── TTS endpoint (ElevenLabs → Edge TTS → gTTS fallback) ─────────────────────

@app.route("/tts", methods=["GET"])
def tts_get():
    text = request.args.get("text", "").strip()
    if not text:
        return jsonify({"error": "No text"}), 400
    lang  = detect_language(text)
    voice = EDGE_VOICES.get(lang, EDGE_VOICES['en'])
    api_key  = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", "")
    if api_key and api_key not in ("your_elevenlabs_key_here", ""):
        try:
            r = requests.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
                headers={"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                json={"text": text, "model_id": "eleven_turbo_v2_5",
                      "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}},
                timeout=10
            )
            if r.status_code == 200:
                return Response(r.content, mimetype="audio/mpeg")
        except Exception:
            pass
    try:
        return Response(edge_tts_speak(text, voice), mimetype="audio/mpeg")
    except Exception:
        pass
    try:
        return Response(gtts_speak(text, lang=lang), mimetype="audio/mpeg")
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/tts", methods=["POST"])
def tts():
    text = request.json.get("text", "").strip()
    if not text:
        return jsonify({"error": "No text provided"}), 400

    lang     = detect_language(text)
    api_key  = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", "")

    # Try ElevenLabs for English when key is configured
    if api_key and api_key not in ("your_elevenlabs_key_here", ""):
        try:
            r = requests.post(
                f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
                headers={"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                json={"text": text, "model_id": "eleven_turbo_v2_5",
                      "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}},
                timeout=10
            )
            if r.status_code == 200:
                print(f"[TTS] ElevenLabs — lang:{lang}")
                return Response(r.content, mimetype="audio/mpeg")
            print(f"[TTS] ElevenLabs {r.status_code}, using Edge TTS")
        except Exception as e:
            print(f"[TTS] ElevenLabs error: {e}, using Edge TTS")

    # Edge TTS — high quality neural voices, free
    voice = EDGE_VOICES.get(lang, EDGE_VOICES['en'])
    try:
        audio = edge_tts_speak(text, voice)
        print(f"[TTS] Edge TTS — lang:{lang} voice:{voice}")
        return Response(audio, mimetype="audio/mpeg")
    except Exception as e:
        print(f"[TTS] Edge TTS failed: {e}, trying gTTS")

    # gTTS last resort
    try:
        audio = gtts_speak(text, lang=lang)
        print(f"[TTS] gTTS fallback — lang:{lang}")
        return Response(audio, mimetype="audio/mpeg")
    except Exception as e:
        print(f"[TTS] All TTS failed: {e}")
        return jsonify({"error": str(e)}), 500

# ── Serve frontend ───────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(os.path.dirname(__file__), 'toni.html')

@app.route("/classic")
def index_classic():
    return send_from_directory(os.path.dirname(__file__), 'tony.html')

@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": "2.0"})

@app.route("/manifest.json")
def manifest():
    return send_from_directory(os.path.dirname(__file__), 'manifest.json')

@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(os.path.dirname(__file__), 'sw.js')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.route("/icon-<int:size>.png")
def icon(size):
    return send_from_directory(os.path.dirname(__file__), f'icon-{size}.png')

@app.route("/toni-avatar.png")
def toni_avatar():
    path = os.path.join(os.path.dirname(__file__), 'toni-avatar.png')
    if os.path.exists(path):
        return send_from_directory(os.path.dirname(__file__), 'toni-avatar.png')
    return '', 404

@app.route("/toni-logo.png")
def toni_logo():
    path = os.path.join(os.path.dirname(__file__), 'toni-logo.png')
    if os.path.exists(path):
        return send_from_directory(os.path.dirname(__file__), 'toni-logo.png')
    return '', 404

@app.route("/network")
def network_info():
    import socket
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except Exception:
        local_ip = "unknown"
    return jsonify({"ip": local_ip, "port": 5050, "url": f"http://{local_ip}:5050"})

# ── Calendar API endpoints ────────────────────────────────────────────────────

@app.route("/calendar", methods=["GET"])
def get_calendar():
    events = load_calendar()
    today = datetime.now().date().strftime('%Y-%m-%d')
    upcoming = sorted(
        [e for e in events if e.get('date', '') >= today],
        key=lambda e: (e.get('date', ''), e.get('time', ''))
    )
    return jsonify(upcoming)

@app.route("/calendar", methods=["POST"])
def add_calendar_event():
    data = request.json
    events = load_calendar()
    event = {
        'id':    str(uuid.uuid4())[:8],
        'title': data.get('title', 'Untitled'),
        'date':  data.get('date', datetime.now().strftime('%Y-%m-%d')),
        'time':  data.get('time') or None,
        'notes': data.get('notes', ''),
    }
    events.append(event)
    save_calendar(events)
    return jsonify(event), 201

@app.route("/calendar/<event_id>", methods=["DELETE"])
def delete_calendar_event(event_id):
    events = load_calendar()
    updated = [e for e in events if e.get('id') != event_id]
    if len(updated) == len(events):
        return jsonify({'error': 'Event not found'}), 404
    save_calendar(updated)
    return jsonify({'deleted': event_id})

# ── Weather helpers ───────────────────────────────────────────────────────────

WEATHER_KEYWORDS = ['weather', 'temperature', 'forecast', 'raining', 'sunny',
                    'cold', 'hot', 'humid', 'wind', 'snow', 'storm', 'climate']

CITY_PATTERNS = [
    r'weather\s+(?:in|for|at|near)\s+([a-zA-Z\s,]+?)(?:\?|$|\.|\s*today|\s*now|\s*tomorrow)',
    r'temperature\s+(?:in|at|for)\s+([a-zA-Z\s,]+?)(?:\?|$|\.|\s*today|\s*now)',
    r'(?:raining|snowing|hot|cold|sunny|humid|windy)\s+in\s+([a-zA-Z\s,]+?)(?:\?|$|\.|\s*today|\s*now)',
    r'forecast\s+(?:for|in)\s+([a-zA-Z\s,]+?)(?:\?|$|\.)',
    r'\bin\s+([A-Z][a-zA-Z\s,]+?)(?:\?|$|\.|\s*today|\s*now)',
]

STOP_WORDS = {'the', 'current', 'local', 'outside', 'here', 'my', 'this', 'a', 'an', 's', 'it'}

def detect_weather_intent(text):
    return any(kw in text.lower() for kw in WEATHER_KEYWORDS)

def extract_city(text):
    for pattern in CITY_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            city = match.group(1).strip().rstrip(',')
            words = [w for w in city.split() if len(w) > 1 and w.lower() not in STOP_WORDS]
            if words:
                return ' '.join(words)
    return None

def get_weather(city):
    cache_key = f'weather:{city.lower()}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached[0], cached[1]

    key = os.getenv('OPENWEATHER_API_KEY')
    if not key:
        return None, "OPENWEATHER_API_KEY not set in .env"
    try:
        r = requests.get(
            'https://api.openweathermap.org/data/2.5/weather',
            params={'q': city, 'appid': key, 'units': 'metric'},
            timeout=5
        )
        d = r.json()
        if r.status_code == 404:
            return None, f"City '{city}' not found"
        if r.status_code != 200:
            return None, d.get('message', 'Weather API error')
        result = ({
            'city':        d['name'],
            'country':     d['sys']['country'],
            'temp_c':      round(d['main']['temp']),
            'feels_like':  round(d['main']['feels_like']),
            'humidity':    d['main']['humidity'],
            'description': d['weather'][0]['description'],
            'wind_kph':    round(d['wind']['speed'] * 3.6),
            'visibility':  round(d.get('visibility', 0) / 1000, 1),
        }, None)
        _cache_set(cache_key, result, ttl=1800)  # 30 min
        return result
    except Exception as e:
        return None, str(e)

# ── iMessage intent detection ────────────────────────────────────────────────

IMESSAGE_PATTERNS = [
    r'\b(read|show|check|get|any)\s+(my\s+)?(messages?|texts?|imessages?|chats?)\b',
    r'\b(what(\'s| is)\s+(in\s+)?my\s+messages?)\b',
    r'\b(messages?\s+from|texts?\s+from)\b',
    r'\b(did\s+\w+\s+text|did\s+\w+\s+message)\b',
    r'\b(new\s+messages?|unread\s+messages?)\b',
]

def detect_imessage_intent(text):
    t = text.lower()
    return any(re.search(p, t) for p in IMESSAGE_PATTERNS)

def extract_message_contact(text):
    """Extract a contact name/number from the message, e.g. 'messages from Mom'."""
    match = re.search(
        r'\b(?:messages?|texts?|chats?)\s+(?:from|with|by)\s+([A-Za-z0-9 ]+)',
        text, re.IGNORECASE
    )
    if match:
        return match.group(1).strip()
    match = re.search(r'\bdid\s+(\w+)\s+(?:text|message)\b', text, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return None

# ── iMessage reading ──────────────────────────────────────────────────────────

MESSAGES_DB = os.path.expanduser('~/Library/Messages/chat.db')

def read_imessages(contact_filter=None, limit=10):
    """Read recent iMessages. Returns list of dicts or raises PermissionError."""
    import sqlite3
    if not os.path.exists(MESSAGES_DB):
        raise FileNotFoundError("Messages database not found.")
    try:
        conn = sqlite3.connect(f'file:{MESSAGES_DB}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.OperationalError as e:
        raise PermissionError(
            "Tony can't read Messages. Please grant Full Disk Access: "
            "System Settings → Privacy & Security → Full Disk Access → enable Terminal (or your IDE)."
        ) from e

    where = ""
    params = [limit]
    if contact_filter:
        where = "AND (h.id LIKE ? OR h.id LIKE ?)"
        params = [f"%{contact_filter}%", f"%{contact_filter}%", limit]

    sql = f"""
        SELECT
            m.text,
            m.is_from_me,
            datetime(m.date/1000000000 + strftime('%s','2001-01-01'), 'unixepoch', 'localtime') AS sent_at,
            h.id AS handle
        FROM message m
        LEFT JOIN handle h ON m.handle_id = h.rowid
        WHERE m.text IS NOT NULL
        {where}
        ORDER BY m.date DESC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    messages = []
    for r in reversed(rows):
        messages.append({
            "from": "Me" if r["is_from_me"] else (r["handle"] or "Unknown"),
            "text": r["text"],
            "time": r["sent_at"],
        })
    return messages

@app.route("/messages", methods=["GET"])
def get_messages():
    contact = request.args.get("contact", "").strip()
    limit   = min(int(request.args.get("limit", 10)), 50)
    try:
        msgs = read_imessages(contact or None, limit)
        return jsonify({"messages": msgs, "count": len(msgs)})
    except PermissionError as e:
        return jsonify({"error": str(e), "needs_permission": True}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ── iMessage / SMS send ───────────────────────────────────────────────────────

def detect_imessage_send_intent(text):
    t = text.lower()
    return bool(
        re.search(r'\b(send|text|message)\s+(?!my\b|me\b)(\w[\w\s]*?)\s+(?:saying|say|that|telling|tell them)\b', t) or
        re.search(r'\b(send|text|message)\s+(?:a\s+)?(?:message|text|imessage)\s+to\s+\w', t) or
        re.search(r'\btell\s+(?!me\b|toni\b)(\w[\w\s]+?)\s+(?:that\s+)?(?:i\'m|i am|im\b|to\b|about\b)', t)
    )

def _extract_send_parts(text):
    """Return (contact, message_body) or (None, None)."""
    patterns = [
        r'\b(?:send|text|message)\s+(?:a\s+)?(?:message|text|imessage)\s+to\s+([\w\s]+?)\s+(?:saying|say|that|:)\s+(.+)',
        r'\b(?:send|text|message)\s+([\w][\w\s]*?)\s+(?:saying|say|that|telling|tell them)\s+(.+)',
        r'\btell\s+([\w][\w\s]+?)\s+(?:that\s+)?(.+)',
        r'\b(?:send|text|message)\s+([\w][\w\s]*?)\s*[:\-]\s*(.+)',
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            contact = m.group(1).strip().rstrip('.,')
            body    = m.group(2).strip()
            if contact.lower() not in ('me', 'myself', 'toni', 'tony', 'a', 'an', 'the'):
                return contact, body
    return None, None

def _sanitize_applescript(s: str) -> str:
    """Escape a string for safe embedding in an AppleScript double-quoted string."""
    return s.replace('\\', '\\\\').replace('"', '\\"')

def _lookup_phone(name):
    """Try to get phone number from Mac Contacts via osascript."""
    try:
        safe_name = _sanitize_applescript(name)
        script = f'''
        tell application "Contacts"
            set ps to (every person whose name contains "{safe_name}")
            if (count of ps) > 0 then
                set p to item 1 of ps
                set ph to (every phone of p)
                if (count of ph) > 0 then
                    return value of item 1 of ph
                end if
            end if
            return ""
        end tell
        '''
        r = subprocess.run(['osascript', '-e', script], capture_output=True, text=True, timeout=5)
        num = r.stdout.strip().replace(' ', '').replace('-', '').replace('(', '').replace(')', '')
        return num if num and len(num) >= 10 else None
    except Exception:
        return None

def send_imessage(contact, body):
    """Send iMessage/SMS via Messages.app on Mac."""
    # Sanitize body for AppleScript
    safe_body = body.replace('"', '\\"').replace('\\', '\\\\')
    safe_contact = contact.replace('"', '\\"')

    # Try by display name first, then phone lookup
    for target in [safe_contact, _lookup_phone(contact) or '']:
        if not target:
            continue
        script = f'''
        tell application "Messages"
            set targetBuddy to buddy "{target}"
            send "{safe_body}" to targetBuddy
        end tell
        '''
        r = subprocess.run(['osascript', '-e', script], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return True, target
    raise Exception(f"Couldn't find '{contact}' in Messages. Make sure they've messaged you before.")

def handle_imessage_send(text):
    contact, body = _extract_send_parts(text)
    if not contact:
        return "Who should I message and what should I say, Boss?"
    if not body:
        return f"What should I tell {contact}, Boss?"
    try:
        _, target = send_imessage(contact, body)
        return f"Sent to {contact}: \"{body}\""
    except Exception as e:
        return f"Couldn't send that message, Boss — {e}"

# ── Gmail compose + send ──────────────────────────────────────────────────────

def detect_gmail_send_intent(text):
    t = text.lower()
    return bool(
        re.search(r'\b(send|compose|write|draft)\s+(an?\s+)?(email|mail|gmail)\b', t) or
        re.search(r'\b(email|mail)\s+(?!my\b|me\b)([\w][\w\s]*?)\s+(?:saying|about|regarding|that|to say)\b', t) or
        re.search(r'\breply\s+(?:to\s+)?(?:the\s+)?(?:last\s+)?(?:email|mail)\b', t)
    )

def _get_gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    if not os.path.exists(GCAL_TOKEN_FILE):
        return None
    creds = Credentials.from_authorized_user_file(GCAL_TOKEN_FILE, GCAL_SCOPES)
    return build('gmail', 'v1', credentials=creds)

def _parse_email_command(text):
    """Extract (to_name, subject_hint, body) from voice command."""
    import re as _re
    t = text.strip()

    # "reply to the last email saying ..."
    reply_m = _re.search(r'\breply\s+(?:to\s+)?(?:the\s+)?(?:last\s+)?(?:email|mail)\s+(?:saying|and say|:)?\s+(.+)', t, _re.I)
    if reply_m:
        return None, None, reply_m.group(1).strip(), True

    # "email john about the meeting saying I'll be there"
    m = _re.search(
        r'\b(?:email|send\s+(?:an?\s+)?(?:email|mail)\s+to?)\s+([\w\s]+?)\s+'
        r'(?:about|regarding)\s+([\w\s,]+?)\s+(?:saying|say|that|:)\s+(.+)',
        t, _re.I
    )
    if m:
        return m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), False

    # "email john saying hello"
    m2 = _re.search(
        r'\b(?:email|send\s+(?:an?\s+)?(?:email|mail)\s+to?)\s+([\w\s]+?)\s+(?:saying|say|that|:)\s+(.+)',
        t, _re.I
    )
    if m2:
        return m2.group(1).strip(), None, m2.group(2).strip(), False

    return None, None, None, False

def handle_gmail_send(text):
    import base64, email as _email_mod
    from email.mime.text import MIMEText

    to_name, subject_hint, body, is_reply = _parse_email_command(text)
    if not body:
        return "Who should I email and what should I say, Boss?"

    try:
        service = _get_gmail_service()
        if not service:
            return "Gmail isn't connected, Boss. Connect via the Google Calendar button first."

        if is_reply:
            # Get last received email to reply to
            results = service.users().messages().list(userId='me', maxResults=1, q='in:inbox').execute()
            msgs    = results.get('messages', [])
            if not msgs:
                return "No emails to reply to, Boss."
            msg_data = service.users().messages().get(userId='me', id=msgs[0]['id'], format='metadata',
                                                       metadataHeaders=['From','Subject','Message-ID']).execute()
            headers = {h['name']: h['value'] for h in msg_data['payload']['headers']}
            to_addr  = headers.get('From', '')
            subject  = 'Re: ' + headers.get('Subject', '').replace('Re: ', '')
            thread_id = msg_data.get('threadId')
            msg_id    = headers.get('Message-ID', '')
        else:
            # Look up email from Mac Contacts or use as-is
            to_addr   = _lookup_email(to_name) if to_name else ''
            if not to_addr:
                return f"Couldn't find an email for '{to_name}', Boss. What's their address?"
            subject   = subject_hint or 'Message from Boss'
            thread_id = None
            msg_id    = None

        mime = MIMEText(body)
        mime['to']      = to_addr
        mime['subject'] = subject
        if msg_id:
            mime['In-Reply-To'] = msg_id
            mime['References']  = msg_id

        raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
        body_payload = {'raw': raw}
        if thread_id:
            body_payload['threadId'] = thread_id

        service.users().messages().send(userId='me', body=body_payload).execute()

        display_to = to_name or to_addr
        return f"Email sent to {display_to}, Boss. Subject: \"{subject}\""

    except Exception as e:
        print(f"[Gmail send] Error: {e}")
        return f"Couldn't send that email, Boss — {str(e)}"

def _lookup_email(name):
    """Get email from Mac Contacts."""
    try:
        script = f'''
        tell application "Contacts"
            set ps to (every person whose name contains "{name}")
            if (count of ps) > 0 then
                set p to item 1 of ps
                set em to (every email of p)
                if (count of em) > 0 then
                    return value of item 1 of em
                end if
            end if
            return ""
        end tell
        '''
        r = subprocess.run(['osascript', '-e', script], capture_output=True, text=True, timeout=5)
        addr = r.stdout.strip()
        return addr if '@' in addr else None
    except Exception:
        return None

# ── WhatsApp send ─────────────────────────────────────────────────────────────

def detect_whatsapp_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(whatsapp|whats\s*app|wa)\b', t))

def _wa_open(phone_digits, body):
    """Open WhatsApp with pre-filled message — tries desktop app first, then web."""
    safe_msg = requests.utils.quote(body)
    # WhatsApp desktop URL scheme (works if WhatsApp app is installed on Mac)
    r = _run(['open', f'whatsapp://send?phone={phone_digits}&text={safe_msg}'])
    if r.returncode != 0:
        # Fallback to wa.me deep link
        _run(['open', f'https://wa.me/{phone_digits}?text={safe_msg}'])

def _wa_digits(phone, contact_name=''):
    """Normalise phone to digits with country code."""
    digits = re.sub(r'\D', '', phone)
    # Detect US number from contact name hint
    name_lower = contact_name.lower()
    if 'usa' in name_lower or 'us' in name_lower or 'america' in name_lower:
        if len(digits) == 10:
            return '1' + digits
    # Default India country code for 10-digit numbers
    if len(digits) == 10:
        return '91' + digits
    return digits

def handle_whatsapp(text):
    t = text.lower()

    # Patterns (most specific first):
    # 1. "whatsapp [contact] saying/say/: [message]"
    # 2. "send [message] to [contact] on/via whatsapp"
    # 3. "whatsapp [contact] [message]" (no keyword)
    patterns = [
        r'\bwhats?\s*app\s+([\w][\w\s]*?)\s+(?:saying|say|message|msg|that|:)\s+(.+)',
        r'\bsend\s+(?:a\s+)?whats?\s*app\s+(?:to\s+)?([\w][\w\s]*?)\s+(?:saying|say|that|:)\s+(.+)',
        r'\bsend\s+"?(.+?)"?\s+(?:to\s+)([\w][\w\s]*?)\s+(?:on|via|through)\s+whats?\s*app',
        r'\bwhats?\s*app\s+([\w][\w\s]{2,30}?)\s+(?:with\s+)?["\'](.+)["\']',
    ]
    contact, body = None, None
    for i, pat in enumerate(patterns):
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            if i == 2:   # "send [msg] to [contact]" — groups reversed
                body, contact = m.group(1).strip(), m.group(2).strip()
            else:
                contact, body = m.group(1).strip(), m.group(2).strip()
            break

    if contact and body:
        # Strip trailing location hints from contact name (e.g. "Vishal Bharadwaj USA")
        clean_contact = re.sub(r'\s+(?:usa|us|india|uk|australia|canada)\s*$', '', contact, flags=re.IGNORECASE).strip()
        phone = _lookup_phone(clean_contact) or _lookup_phone(contact)
        if phone:
            digits = _wa_digits(phone, contact)
            _wa_open(digits, body)
            return f"WhatsApp opened for {clean_contact} — message pre-filled. Tap Send to deliver it, Boss."
        else:
            # No phone found — open WhatsApp and tell user
            _run(['open', 'https://web.whatsapp.com'])
            return (f"Couldn't find {clean_contact}'s number in your contacts, Boss. "
                    f"WhatsApp is open — search for them and paste: \"{body}\"")

    # Open WhatsApp
    if re.search(r'\bopen\s+whats?\s*app\b', t):
        _run(['open', 'https://web.whatsapp.com'])
        return "Opening WhatsApp, Boss."

    # Read messages
    if re.search(r'\b(messages?|chats?)\s+(?:from|with)\b', t):
        _run(['open', 'https://web.whatsapp.com'])
        return "Opening WhatsApp — check your messages there, Boss."

    return "Who should I WhatsApp and what's the message, Boss? Say: 'WhatsApp [name] saying [message]'"

# ── Custom shortcuts ──────────────────────────────────────────────────────────

_BUILTIN_SHORTCUTS = {
    'morning':   lambda: compile_briefing() or "Good morning, Boss! No briefing data available yet.",
    'goodnight': lambda: (
        f"Good night, Boss! Here's your day summary:\n" +
        (f"Tasks pending: {len([t for t in load_todos() if not t.get('done')])}\n" if load_todos() else "") +
        "Rest well — I'll be here in the morning."
    ),
    'status':    lambda: (
        f"Status check, Boss:\n"
        f"• Tasks: {len([t for t in load_todos() if not t.get('done')])} pending\n"
        f"• Notes: {len(load_notes())} saved\n"
        f"• Timers: {len(TIMERS)} active"
    ),
    'focus':     lambda: "Focus mode, Boss. I'll keep responses brief and to the point. What do you need?",
    'relax':     lambda: "Taking it easy, Boss. What's on your mind?",
}

def load_shortcuts() -> dict:
    if os.path.exists(SHORTCUTS_FILE):
        try:
            with open(SHORTCUTS_FILE) as f: return json.load(f)
        except Exception: pass
    return {}

def save_shortcuts(data: dict):
    with open(SHORTCUTS_FILE, 'w') as f: json.dump(data, f, indent=2)

def detect_shortcut_intent(text: str) -> bool:
    t = text.strip().lower().rstrip('.,!?')
    if t in _BUILTIN_SHORTCUTS: return True
    return t in load_shortcuts()

def handle_shortcut(text: str) -> str:
    t = text.strip().lower().rstrip('.,!?')
    # Check built-ins first
    if t in _BUILTIN_SHORTCUTS:
        return _BUILTIN_SHORTCUTS[t]()
    # User-defined shortcuts
    user_shortcuts = load_shortcuts()
    if t in user_shortcuts:
        return user_shortcuts[t]
    return ""

def detect_shortcut_create_intent(text: str) -> bool:
    return bool(re.search(
        r'\b(when i say|shortcut|create shortcut|add shortcut|set shortcut)\b',
        text, re.IGNORECASE
    ))

def handle_shortcut_create(text: str) -> str:
    # "when I say [word], [response]"  or  "shortcut [word] = [response]"
    m = re.search(
        r'(?:when i say|shortcut)\s+["\']?(\w+)["\']?\s*[,=:]\s*(.+)',
        text, re.IGNORECASE
    )
    if not m:
        return "Sure, Boss! Tell me the shortcut keyword and what Toni should do. Example: 'when I say commute, play my playlist and read my notifications.'"
    keyword  = m.group(1).lower()
    response = m.group(2).strip()
    shortcuts = load_shortcuts()
    shortcuts[keyword] = response
    save_shortcuts(shortcuts)
    return f"Got it, Boss! From now on, say \"{keyword}\" and I'll respond with that."

# ── Mood detection ────────────────────────────────────────────────────────────

_MOOD_STRESSED  = re.compile(r'\b(stress|stressed|overwhelm|panic|anxious|worried|freaking|deadline|can\'t|cant|stuck|help me|urgent|emergency)\b', re.I)
_MOOD_TIRED     = re.compile(r'\b(tired|exhausted|sleepy|drowsy|can\'t focus|barely|drained|burnt out|burnout)\b', re.I)
_MOOD_SAD       = re.compile(r'\b(sad|upset|depressed|crying|heartbroken|miserable|terrible|horrible|awful)\b', re.I)
_MOOD_HAPPY     = re.compile(r'\b(happy|great|amazing|awesome|excited|love|perfect|fantastic|wonderful|good news)\b', re.I)

def detect_mood(text: str) -> str:
    if _MOOD_STRESSED.search(text): return 'stressed'
    if _MOOD_TIRED.search(text):    return 'tired'
    if _MOOD_SAD.search(text):      return 'sad'
    if _MOOD_HAPPY.search(text):    return 'happy'
    return 'neutral'

_MOOD_HINTS = {
    'stressed': "Boss seems stressed or overwhelmed right now. Be calm, reassuring, and concise — don't add to the pressure.",
    'tired':    "Boss seems tired or drained. Be gentle, low-energy, and keep responses very short.",
    'sad':      "Boss seems upset or sad. Be warm, empathetic, and supportive. Don't be overly cheerful.",
    'happy':    "Boss is in a great mood! Match that energy — be upbeat and enthusiastic.",
    'neutral':  "",
}

# ── Location endpoint ─────────────────────────────────────────────────────────

@app.route("/location", methods=["POST"])
def update_location():
    global _current_location
    data = request.json or {}
    lat   = data.get('lat')
    lon   = data.get('lon')
    label = data.get('label', '')   # optional human-readable label from client
    if lat is None or lon is None:
        return jsonify({"error": "lat/lon required"}), 400
    _current_location = {"lat": lat, "lon": lon, "label": label, "updated": datetime.now().isoformat()}
    print(f"[Location] Updated: {_current_location}")
    return jsonify({"ok": True})

def get_location_context() -> str:
    if not _current_location:
        return ""
    label = _current_location.get('label', '')
    if label:
        return f"Boss's current location: {label}."
    lat = _current_location.get('lat', '')
    lon = _current_location.get('lon', '')
    return f"Boss's current coordinates: {lat}, {lon}."

# ── Long-term memory ─────────────────────────────────────────────────────────

def load_memory_store():
    if os.path.exists(MEMORY_FILE):
        with open(MEMORY_FILE) as f: return json.load(f)
    return {"facts": [], "preferences": {}}

def save_memory_store(data):
    with open(MEMORY_FILE, 'w') as f: json.dump(data, f, indent=2)

def detect_memory_intent(text):
    t = text.lower()
    return bool(re.search(
        r'\b(remember (that|this|my|i)|don\'t forget|note that|keep in mind|forget that|what do you know about me|what do you remember|my name is|i like |i hate |i prefer |i work at|i live in|i am called|i\'m called)\b', t
    ))

def handle_memory(text):
    t = text.lower()
    store = load_memory_store()

    if re.search(r'\b(what do you (know|remember)|tell me what you know)\b', t):
        facts = store.get("facts", [])
        if not facts: return "I don't have anything saved about you yet, Boss. Tell me something!"
        lines = [f"• {f['fact']}" for f in facts[-15:]]
        return "Here's what I remember about you, Boss:\n" + "\n".join(lines)

    if re.search(r'\bforget\b', t):
        keyword = re.sub(r'\b(forget|about|that|the)\b', '', t).strip()
        before = len(store["facts"])
        store["facts"] = [f for f in store["facts"] if keyword not in f["fact"].lower()]
        save_memory_store(store)
        removed = before - len(store["facts"])
        return f"Done, Boss. Forgot {removed} thing{'s' if removed != 1 else ''} about '{keyword}'."

    # Save a new fact
    fact = re.sub(r'\b(remember that|don\'t forget|note that|keep in mind|remember)\b', '', text, flags=re.IGNORECASE).strip(' :,')
    if len(fact) < 3: return "What should I remember, Boss?"
    store["facts"].append({"fact": fact, "created": datetime.now().isoformat()})
    # Keep last 100 facts
    store["facts"] = store["facts"][-100:]
    save_memory_store(store)
    return f"Got it, Boss. I'll remember: \"{fact}\""

def get_memory_context():
    """Return recent memory facts to inject into every chat."""
    store = load_memory_store()
    facts = store.get("facts", [])
    if not facts: return ""
    lines = [f["fact"] for f in facts[-20:]]
    return "THINGS YOU KNOW ABOUT THE BOSS (use this context naturally):\n" + "\n".join(f"- {l}" for l in lines)

# ── Daily briefing ────────────────────────────────────────────────────────────

def compile_briefing():
    """Build a morning briefing string: weather + calendar + tasks + news."""
    parts = []

    # Weather
    try:
        city    = os.getenv("DEFAULT_CITY", "London")
        api_key = os.getenv("OPENWEATHER_API_KEY", "")
        if api_key and api_key != "your_key_here":
            r = requests.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params={"q": city, "appid": api_key, "units": "metric"}, timeout=5
            )
            if r.status_code == 200:
                d = r.json()
                parts.append(f"Weather in {city}: {d['weather'][0]['description'].capitalize()}, {d['main']['temp']:.0f}°C.")
    except Exception: pass

    # Today's calendar events
    try:
        events = []
        today = datetime.now().date().isoformat()
        if os.path.exists(CALENDAR_FILE):
            with open(CALENDAR_FILE) as f:
                all_events = json.load(f)
            events = [e for e in all_events if e.get("date", "").startswith(today)]
        if events:
            ev_lines = ", ".join(f"{e.get('time','?')} {e.get('title','')}" for e in events[:5])
            parts.append(f"Today's events: {ev_lines}.")
        else:
            parts.append("No events on the calendar today.")
    except Exception: pass

    # Pending tasks
    try:
        todos = load_todos() if os.path.exists(TODOS_FILE) else []
        pending = [t for t in todos if not t.get("done")]
        if pending:
            parts.append(f"You have {len(pending)} pending task{'s' if len(pending) != 1 else ''}: " +
                         ", ".join(t["task"] for t in pending[:4]) + ("..." if len(pending) > 4 else "") + ".")
    except Exception: pass

    # Top news headline
    try:
        from ddgs import DDGS
        results = DDGS().text("top news today", max_results=1)
        if results:
            parts.append(f"Top news: {results[0]['title']}.")
    except Exception: pass

    return " ".join(parts) if parts else "All clear today, Boss. Nothing urgent on the radar."

def _briefing_loop():
    """Background thread — compiles briefing once per day at the configured hour."""
    briefing_hour = int(os.getenv("BRIEFING_HOUR", "8"))
    last_date = None
    while True:
        now = datetime.now()
        if now.hour == briefing_hour and now.date() != last_date:
            last_date = now.date()
            try:
                briefing = compile_briefing()
                with open(BRIEFING_FILE, 'w') as f:
                    json.dump({"text": briefing, "date": now.isoformat(), "read": False}, f)
                print(f"[Briefing] Compiled for {now.date()}")
            except Exception as e:
                print(f"[Briefing] Error: {e}")
        time.sleep(60)

threading.Thread(target=_briefing_loop, daemon=True).start()

@app.route("/briefing", methods=["GET"])
def get_briefing():
    if not os.path.exists(BRIEFING_FILE):
        return jsonify({"pending": False})
    with open(BRIEFING_FILE) as f:
        data = json.load(f)
    if data.get("read"):
        return jsonify({"pending": False})
    # Mark as read
    data["read"] = True
    with open(BRIEFING_FILE, 'w') as f:
        json.dump(data, f)
    return jsonify({"pending": True, "text": data["text"]})

@app.route("/briefing/now", methods=["GET"])
def briefing_now():
    """Manually trigger a briefing on demand."""
    text = compile_briefing()
    return jsonify({"text": text})

def spotlight_search(query, limit=5):
    """Use macOS Spotlight (mdfind) to search for files."""
    try:
        result = subprocess.run(
            ['mdfind', '-name', query],
            capture_output=True, text=True, timeout=5
        )
        paths = [p for p in result.stdout.strip().split('\n') if p and not p.startswith('/System')]
        return paths[:limit]
    except Exception as e:
        print(f"[Files] Spotlight error: {e}")
        return []

def read_file_content(path, max_chars=3000):
    """Read text content from a file (txt, pdf, py, etc.)."""
    try:
        if path.lower().endswith('.pdf'):
            import fitz
            doc = fitz.open(path)
            text = ""
            for page in doc[:5]:
                text += page.get_text()
            return text[:max_chars]
        else:
            with open(path, 'r', errors='ignore') as f:
                return f.read(max_chars)
    except Exception as e:
        return f"Could not read file: {e}"

def handle_files(text):
    t = text.lower()

    # Summarize / read file
    summarize = re.search(r'\b(summarize|read|show|explain)\b.*?\b(file|pdf|document|report|the)\b\s+(.+)', t)
    if summarize:
        query = summarize.group(3).strip()
        paths = spotlight_search(query)
        if not paths:
            return f"Couldn't find any file matching '{query}', Boss."
        path = paths[0]
        content = read_file_content(path)
        if len(content) < 50:
            return f"Found '{path}' but couldn't read its content, Boss."
        # Return content as context — will be summarized by Groq
        return f"__FILE_CONTENT__:{path}::{content}"

    # Open file
    open_match = re.search(r'\b(open|launch)\b.*?(?:file|my)?\s+(.+)', t)
    if open_match:
        query = open_match.group(2).strip()
        paths = spotlight_search(query)
        if paths:
            subprocess.Popen(['open', paths[0]])
            return f"Opening '{paths[0].split('/')[-1]}', Boss."
        return f"Couldn't find '{query}' on your Mac, Boss."

    # Find file
    find_match = re.search(r'\b(find|where is|locate)\b.*?(?:my|the)?\s+(.+)', t)
    if find_match:
        query = find_match.group(2).strip()
        paths = spotlight_search(query)
        if not paths:
            return f"No files found matching '{query}', Boss."
        lines = [f"• {p}" for p in paths[:5]]
        return f"Found {len(paths)} file(s) matching '{query}', Boss:\n" + "\n".join(lines)

    return "What file are you looking for, Boss?"

# ── Push notifications (Expo) ──────────────────────────────────────────────────

def load_push_token():
    if os.path.exists(PUSH_TOKEN_FILE):
        with open(PUSH_TOKEN_FILE) as f:
            return json.load(f).get('token')
    return None

def send_push_notification(title, body):
    token = load_push_token()
    if not token: return False
    try:
        r = requests.post('https://exp.host/--/api/v2/push/send',
            json={'to': token, 'title': title, 'body': body, 'sound': 'default'},
            headers={'Content-Type': 'application/json'}, timeout=5)
        return r.status_code == 200
    except Exception as e:
        print(f"[Push] Error: {e}")
        return False

@app.route('/push/register', methods=['POST'])
def register_push():
    token = request.json.get('token')
    if token:
        with open(PUSH_TOKEN_FILE, 'w') as f:
            json.dump({'token': token}, f)
        print(f"[Push] Token registered: {token[:20]}...")
        return jsonify({'ok': True})
    return jsonify({'error': 'No token'}), 400

@app.route('/push/test', methods=['GET'])
def test_push():
    ok = send_push_notification('TONY', 'Hey Boss! Push notifications are working.')
    return jsonify({'sent': ok, 'token_exists': load_push_token() is not None})

# ── Notes helpers ────────────────────────────────────────────────────────────

def load_notes():
    if os.path.exists(NOTES_FILE):
        with open(NOTES_FILE) as f: return json.load(f)
    return []

def save_notes(data):
    with open(NOTES_FILE, 'w') as f: json.dump(data, f, indent=2)

def detect_notes_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(note|notes|write down|jot|remember this|save this)\b', t))

def handle_notes(text):
    t = text.lower()
    notes = load_notes()

    if re.search(r'\b(show|list|read|what are my|get)\b.*\bnotes?\b', t) or re.search(r'\bnotes?\b.*\b(show|list|read)\b', t):
        if not notes: return "You have no saved notes yet, Boss."
        lines = []
        for i, n in enumerate(notes[-10:]):
            created = n.get('created', '')
            date_label = ''
            if created:
                try:
                    dt = datetime.fromisoformat(created)
                    date_label = f" (added {dt.strftime('%d %b %Y')})"
                except Exception:
                    pass
            lines.append(f"{i+1}. {n['title']}: {n['content']}{date_label}")
        return "Your recent notes, Boss:\n" + "\n".join(lines)

    if re.search(r'\b(delete|remove|clear)\b.*\bnotes?\b', t):
        save_notes([])
        return "All notes cleared, Boss."

    # Save a new note
    content = re.sub(r'\b(note|write down|jot down|remember this|save this|that)\b', '', text, flags=re.IGNORECASE).strip(' :,')
    if len(content) < 3: return "What should I note down, Boss?"
    note = {'id': str(uuid.uuid4()), 'title': content[:40], 'content': content, 'created': datetime.now().isoformat()}
    notes.append(note)
    save_notes(notes)
    return f"Noted, Boss: \"{content}\""

# ── To-do helpers ─────────────────────────────────────────────────────────────

def load_todos():
    if os.path.exists(TODOS_FILE):
        with open(TODOS_FILE) as f: return json.load(f)
    return []

def save_todos(data):
    with open(TODOS_FILE, 'w') as f: json.dump(data, f, indent=2)

def detect_todo_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(todo|to-do|to do|task|tasks|add task|complete task|mark done|finish task|my tasks|show tasks|pending tasks)\b', t))

def handle_todos(text):
    t = text.lower()
    todos = load_todos()

    if re.search(r'\b(show|list|what are|pending|my)\b.*\b(tasks?|todos?|to-?dos?)\b', t):
        pending = [td for td in todos if not td.get('done')]
        done    = [td for td in todos if td.get('done')]
        if not pending and not done: return "No tasks yet, Boss. All clear!"
        lines = []
        for i, td in enumerate(pending):
            created = td.get('created', '')
            date_label = ''
            if created:
                try:
                    dt = datetime.fromisoformat(created)
                    date_label = f" (added {dt.strftime('%d %b %Y')})"
                except Exception:
                    pass
            lines.append(f"[ ] {i+1}. {td['task']}{date_label}")
        for td in done[:3]:
            lines.append(f"[✓] {td['task']}")
        return "Your tasks, Boss:\n" + "\n".join(lines)

    if re.search(r'\b(delete|remove|clear)\b.*\b(all)?\b.*\b(tasks?|todos?)\b', t):
        save_todos([])
        return "All tasks cleared, Boss."

    if re.search(r'\b(mark|mark.*done|mark.*complete|task.*done|task.*complete)\b', t) or \
       re.search(r'\b(done|complete)\b.*\btask\b', t):
        num = re.search(r'\b(\d+)\b', t)
        pending = [td for td in todos if not td.get('done')]
        if num:
            idx = int(num.group(1)) - 1
            if 0 <= idx < len(pending):
                pending[idx]['done'] = True
                save_todos(todos)
                return f"Marked done: \"{pending[idx]['task']}\". Nice work, Boss!"
        return "Which task number should I mark done, Boss?"

    # Add new task
    task_text = re.sub(r'\b(add|create|new|task|todo|to-?do|remind me to|i need to)\b', '', text, flags=re.IGNORECASE).strip(' :,')
    if len(task_text) < 2: return "What task should I add, Boss?"
    todos.append({'id': str(uuid.uuid4()), 'task': task_text, 'done': False, 'created': datetime.now().isoformat()})
    save_todos(todos)
    return f"Added to your tasks, Boss: \"{task_text}\""

# ── Timer helpers ─────────────────────────────────────────────────────────────

def detect_timer_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(timer|stopwatch|countdown|set a|set an|alarm in|remind me in)\b', t) and
                re.search(r'\d+', t) or
                re.search(r'\b(cancel timer|stop timer|check timer|my timer)\b', t))

def extract_timer_duration(text):
    t = text.lower()
    total = 0
    h = re.search(r'(\d+)\s*(hour|hr)s?', t)
    m = re.search(r'(\d+)\s*(minute|min)s?', t)
    s = re.search(r'(\d+)\s*(second|sec)s?', t)
    if h: total += int(h.group(1)) * 3600
    if m: total += int(m.group(1)) * 60
    if s: total += int(s.group(1))
    return total

_timers_lock = threading.Lock()

def start_timer(seconds, label="Timer"):
    timer_id = str(uuid.uuid4())[:8]
    end_time = time.time() + seconds
    safe_label = _sanitize_applescript(label)
    def _fire():
        time.sleep(seconds)
        subprocess.run(['osascript', '-e',
            f'display notification "{safe_label} is done, Boss!" with title "⏱ TONY Timer" sound name "Glass"'])
        subprocess.run(['osascript', '-e',
            f'say "{safe_label} is done Boss"'])
        send_push("⏱ TONY Timer", f"{label} is done, Boss!")
        with _timers_lock:
            TIMERS.pop(timer_id, None)
    t = threading.Thread(target=_fire, daemon=True)
    t.start()
    with _timers_lock:
        TIMERS[timer_id] = {'thread': t, 'label': label, 'end': end_time}
    return timer_id

def handle_timer(text):
    t = text.lower()

    # Check / cancel active timers
    if re.search(r'\b(check|my|status|cancel|stop)\b.*\btimer\b', t) or re.search(r'\btimer\b.*\b(status|done|left|remaining)\b', t):
        with _timers_lock:
            active = {k: v for k, v in TIMERS.items() if isinstance(v, dict)}
        if not active:
            return "No active timers, Boss."
        lines = []
        for tid, info in active.items():
            remaining = max(0, int(info['end'] - time.time()))
            mins, secs = divmod(remaining, 60)
            lines.append(f"{info['label']}: {mins}m {secs}s remaining")
        return "Active timers, Boss:\n" + "\n".join(lines)

    secs = extract_timer_duration(text)
    if secs <= 0: return "How long should I set the timer for, Boss? Try '10 minutes'."
    label_match = re.search(r'for\s+(.+?)(?:\s+timer|\s+alarm|$)', text, re.IGNORECASE)
    label = label_match.group(1).strip() if label_match else "Timer"
    # Strip duration words from label
    label = re.sub(r'\d+\s*(minute|min|second|sec|hour|hr)s?', '', label, flags=re.IGNORECASE).strip(' ,') or "Timer"
    start_timer(secs, label)
    if secs >= 3600:
        display = f"{secs//3600}h {(secs%3600)//60}m"
    elif secs >= 60:
        display = f"{secs//60} minute{'s' if secs//60 != 1 else ''}"
    else:
        display = f"{secs} second{'s' if secs != 1 else ''}"
    return f"Timer set for {display}, Boss. I'll notify you and say it out loud when it's done."

# ── Web search helpers ────────────────────────────────────────────────────────

def detect_search_intent(text):
    t = text.lower()
    # Only trigger for explicit search/lookup requests or clearly factual queries
    # NOT for conversational phrases like "what's up", "how do you feel", "what do you think"
    if re.search(r'\b(search for|look up|google|find out|news about|price of|stock price|weather in|who invented|who created|who founded|when was|where is|latest news|current score|live score)\b', t):
        return True
    # "what is X" / "who is X" only when X looks like a proper noun or specific thing (capitalized or after "the")
    if re.search(r'\bwhat is (the |a |an )?\b[A-Z]', text):
        return True
    if re.search(r'\bwho is [A-Z]', text):
        return True
    return False

def web_search(query, max_results=4):
    cache_key = f'search:{query.lower().strip()}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        from ddgs import DDGS
        results = DDGS().text(query, max_results=max_results)
        if not results: return None
        snippets = [f"- {r['title']}: {r['body'][:200]}" for r in results]
        text = "\n".join(snippets)
        _cache_set(cache_key, text, ttl=1800)  # 30 min
        return text
    except Exception as e:
        print(f"[Search] Error: {e}")
        return None

# ── Gmail helpers ─────────────────────────────────────────────────────────────

def detect_gmail_intent(text):
    t = text.lower()
    return bool(re.search(r'\b(email|gmail|mail|inbox|unread|send email|read email|check email|any emails?)\b', t))

def get_gmail_service():
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        if not os.path.exists(GCAL_TOKEN_FILE): return None
        creds = Credentials.from_authorized_user_file(GCAL_TOKEN_FILE, GCAL_SCOPES)
        return build('gmail', 'v1', credentials=creds)
    except Exception as e:
        print(f"[Gmail] Service error: {e}")
        return None

def handle_gmail(text):
    t = text.lower()
    service = get_gmail_service()
    if not service:
        return "Gmail isn't connected yet, Boss. Click the Google Calendar connect button to link your Google account."

    # Invalidate cache when user explicitly asks to refresh
    if re.search(r'\b(refresh|reload|latest|new)\b', t):
        _cache_del('gmail:')

    try:
        if re.search(r'\b(send|write|compose)\b', t):
            return "To send an email, Boss, tell me: who to send to, the subject, and the message."

        # Read / list emails — cached 5 min
        cached_gmail = _cache_get('gmail:inbox')
        if cached_gmail:
            return cached_gmail

        results = service.users().messages().list(userId='me', labelIds=['INBOX', 'UNREAD'], maxResults=5).execute()
        messages = results.get('messages', [])
        if not messages:
            reply = "No unread emails, Boss. Inbox is clear!"
            _cache_set('gmail:inbox', reply, ttl=300)
            return reply

        summaries = []
        for msg in messages[:5]:
            m = service.users().messages().get(userId='me', id=msg['id'], format='metadata',
                metadataHeaders=['From', 'Subject']).execute()
            headers = {h['name']: h['value'] for h in m['payload']['headers']}
            sender  = headers.get('From', 'Unknown').split('<')[0].strip()
            subject = headers.get('Subject', '(no subject)')
            summaries.append(f"• From {sender}: {subject}")

        reply = f"You have {len(messages)} unread email{'s' if len(messages) > 1 else ''}, Boss:\n" + "\n".join(summaries)
        _cache_set('gmail:inbox', reply, ttl=300)  # 5 min
        return reply

    except Exception as e:
        print(f"[Gmail] Error: {e}")
        return f"Couldn't fetch emails right now, Boss: {str(e)}"

# ── API routes for notes and todos ────────────────────────────────────────────

@app.route("/notes", methods=["GET"])
def get_notes():
    return jsonify(load_notes())

@app.route("/todos", methods=["GET"])
def get_todos():
    return jsonify(load_todos())

@app.route("/todos/<todo_id>/done", methods=["POST"])
def mark_todo_done(todo_id):
    todos = load_todos()
    for td in todos:
        if td['id'] == todo_id:
            td['done'] = True
            break
    save_todos(todos)
    return jsonify({"ok": True})

# ── Chat route ────────────────────────────────────────────────────────────────

@app.route("/chat", methods=["POST"])
def chat():
    try:
        messages = request.json.get("messages", [])
        system   = request.json.get("system", "")

        if len(messages) > MAX_CONTEXT_TURNS * 2:
            messages = messages[-(MAX_CONTEXT_TURNS * 2):]

        last_user = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')

        lang = detect_language(last_user)
        lang_instructions = {
            'en': "IMPORTANT: The user just wrote in English. Your reply MUST be in English only. No Telugu, Hindi, or any other language.",
            'te': "IMPORTANT: The user just wrote in Telugu. Your reply MUST be entirely in Telugu script only. No English.",
            'hi': "IMPORTANT: The user just wrote in Hindi. Your reply MUST be entirely in Hindi only. No English.",
            'ta': "IMPORTANT: The user just wrote in Tamil. Your reply MUST be entirely in Tamil only. No English.",
            'kn': "IMPORTANT: The user just wrote in Kannada. Your reply MUST be entirely in Kannada only. No English.",
            'ml': "IMPORTANT: The user just wrote in Malayalam. Your reply MUST be entirely in Malayalam only. No English.",
        }.get(lang, "IMPORTANT: Respond in English only.")

        # Inject long-term memory into system prompt
        memory_ctx = get_memory_context()
        full_system = system + ("\n\n" + memory_ctx if memory_ctx else "")

        # Build messages with language reminder injected just before the last user message
        groq_messages = [{"role": "system", "content": full_system}] + messages
        for i in range(len(groq_messages) - 1, -1, -1):
            if groq_messages[i].get("role") == "user":
                groq_messages.insert(i, {"role": "system", "content": lang_instructions})
                break

        # ── Memory intent ──────────────────────────────────────────────────────
        if detect_memory_intent(last_user):
            reply = handle_memory(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── Reminder intent (checked before calendar to own "remind me" phrases) ─
        reminder_saved = None
        if detect_reminder_intent(last_user):
            data = extract_reminder_with_ai(last_user)
            if data and data.get('datetime'):
                reminders = load_reminders()
                data['id']           = str(uuid.uuid4())[:8]
                data['fired']        = False
                data['acknowledged'] = False
                data['created']      = datetime.now().isoformat()
                reminders.append(data)
                save_reminders(reminders)
                reminder_saved = data
                ctx = (
                    f"[REMINDER SAVED] \"{data['message']}\" set for {data['datetime']}. "
                    f"Tell Boss warmly and briefly that it's set."
                )
                groq_messages.insert(1, {"role": "system", "content": ctx})
                print(f"[Reminder] Saved: {data}")

        # ── Calendar intent ───────────────────────────────────────────────────
        calendar_intent = None if reminder_saved else detect_calendar_intent(last_user)
        saved_event = None

        if calendar_intent == 'add':
            event_data = extract_event_with_ai(last_user)
            if event_data and event_data.get('title'):
                # Save to local calendar
                events = load_calendar()
                event_data['id'] = str(uuid.uuid4())[:8]
                events.append(event_data)
                save_calendar(events)
                saved_event = event_data
                # Also sync to Google Calendar if connected
                gcal_synced = gcal_add_event(
                    event_data['title'], event_data['date'],
                    event_data.get('time'), event_data.get('notes', '')
                )
                t_str = f" at {event_data['time']}" if event_data.get('time') else ''
                g_str = " (synced to Google Calendar)" if gcal_synced else ""
                ctx = (
                    f"[CALENDAR ACTION] Event saved: \"{event_data['title']}\" "
                    f"on {event_data['date']}{t_str}{g_str}. "
                    f"Confirm warmly and briefly."
                )
                groq_messages.insert(1, {"role": "system", "content": ctx})
                print(f"[Calendar] Saved locally{', GCal synced' if gcal_synced else ''}: {event_data}")

        elif calendar_intent == 'view':
            # Merge local + Google Calendar events
            local_ctx  = get_calendar_context(last_user)
            google_ctx = gcal_context(last_user)
            ctx = local_ctx
            if google_ctx:
                ctx += "\n\n" + google_ctx
            groq_messages.insert(1, {"role": "system", "content": ctx})
            print(f"[Calendar] View injected (Google: {'yes' if google_ctx else 'no'})")

        elif calendar_intent == 'delete':
            events = load_calendar()
            ctx = (
                f"[CALENDAR] Current events: {json.dumps(events)}. "
                f"The Boss wants to delete an event. Help identify which one from their message "
                f"and tell them to click the X on the calendar panel, or say the event ID."
            )
            groq_messages.insert(1, {"role": "system", "content": ctx})

        # ── System controls intent ────────────────────────────────────────────
        system_intent = None
        if not calendar_intent:
            system_intent = detect_system_intent(last_user)

        if system_intent:
            handlers = {
                'spotify':     lambda: handle_spotify(last_user),
                'volume':      lambda: handle_volume(last_user),
                'open_app':    lambda: handle_open_app(last_user),
                'battery':     handle_battery,
                'system_info': handle_system_info,
                'screenshot':  handle_screenshot,
            }
            result = handlers[system_intent]()
            ctx = f"[SYSTEM ACTION COMPLETED] {result} Tell the Boss what just happened, naturally and briefly."
            groq_messages.insert(1, {"role": "system", "content": ctx})
            print(f"[System/{system_intent}] {result}")

        # ── News intent ───────────────────────────────────────────────────────
        if not calendar_intent and not system_intent and detect_news_intent(last_user):
            category = get_news_category(last_user)
            news_ctx = fetch_news(category)
            if news_ctx:
                groq_messages.insert(1, {"role": "system", "content":
                    news_ctx + "\nRead these headlines to the Boss in a natural, engaging way — "
                    "like a friend giving a quick briefing. Add a short punchy comment on 1-2 stories."
                })
                print(f"[News] Injected {category} headlines")

        # ── Weather intent ────────────────────────────────────────────────────
        if not calendar_intent and not system_intent and detect_weather_intent(last_user):
            city = extract_city(last_user) or os.getenv('DEFAULT_CITY', 'London')
            weather, weather_err = get_weather(city)
            if weather_err:
                print(f"[Weather] {weather_err}")
            if weather:
                ctx = (
                    f"[LIVE WEATHER DATA — use this to answer] "
                    f"{weather['city']}, {weather['country']}: "
                    f"{weather['temp_c']}°C (feels like {weather['feels_like']}°C), "
                    f"{weather['description']}, humidity {weather['humidity']}%, "
                    f"wind {weather['wind_kph']} km/h, visibility {weather['visibility']} km."
                )
                groq_messages.insert(1, {"role": "system", "content": ctx})
                print(f"[Weather] Injected for {city}")

        # ── iMessage intent ───────────────────────────────────────────────────
        if not calendar_intent and not system_intent and detect_imessage_intent(last_user):
            contact = extract_message_contact(last_user)
            try:
                msgs = read_imessages(contact, limit=10)
                if msgs:
                    lines = [
                        f"[{m['time']}] {m['from']}: {m['text']}"
                        for m in msgs
                    ]
                    ctx = (
                        f"[iMESSAGE DATA] Recent messages"
                        f"{f' with {contact}' if contact else ''}:\n"
                        + "\n".join(lines)
                        + "\nSummarise these messages for the Boss naturally and helpfully."
                    )
                else:
                    ctx = (
                        f"[iMESSAGE] No messages found"
                        f"{f' from {contact}' if contact else ''}. "
                        f"Tell the Boss there are no recent messages to show."
                    )
                groq_messages.insert(1, {"role": "system", "content": ctx})
                print(f"[iMessage] Injected {len(msgs) if msgs else 0} messages")
            except PermissionError as e:
                ctx = f"[iMESSAGE ERROR] {str(e)} Tell the Boss exactly this message."
                groq_messages.insert(1, {"role": "system", "content": ctx})
            except Exception as e:
                print(f"[iMessage] Error: {e}")

        # ── Browser intent ────────────────────────────────────────────────────
        if detect_browser_intent(last_user):
            reply = handle_browser(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── File management intent ─────────────────────────────────────────────
        if detect_file_intent(last_user):
            result = handle_files(last_user)
            if result.startswith('__FILE_CONTENT__:'):
                _, path, content = result.split('::', 2)
                fname = path.split('/')[-1]
                ctx = f"[FILE CONTENT — '{fname}']\n{content}\n\nSummarise this file for the Boss in 3-4 sentences. Be concise."
                groq_messages.insert(-1, {"role": "system", "content": ctx})
            else:
                return jsonify({"content": [{"type": "text", "text": result}]})

        # ── Google Drive intent ────────────────────────────────────────────────
        if detect_drive_intent(last_user):
            reply = handle_drive(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── Timer intent ──────────────────────────────────────────────────────
        if detect_timer_intent(last_user):
            reply = handle_timer(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── Notes intent ──────────────────────────────────────────────────────
        if detect_notes_intent(last_user):
            reply = handle_notes(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── To-do intent ──────────────────────────────────────────────────────
        if detect_todo_intent(last_user):
            reply = handle_todos(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── Gmail intent ──────────────────────────────────────────────────────
        if detect_gmail_intent(last_user):
            reply = handle_gmail(last_user)
            return jsonify({"content": [{"type": "text", "text": reply}]})

        # ── Web search intent ─────────────────────────────────────────────────
        if detect_search_intent(last_user):
            results = web_search(last_user)
            if results:
                ctx = f"[WEB SEARCH RESULTS for '{last_user}']:\n{results}\n\nUsing these results, answer the Boss's question naturally and concisely. Don't mention that you searched."
                groq_messages.insert(-1, {"role": "system", "content": ctx})
                print(f"[Search] Injected results for: {last_user[:50]}")

        # ── Groq call ─────────────────────────────────────────────────────────
        response = requests.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}",
                "Content-Type": "application/json"
            },
            json={
                "model": "llama-3.3-70b-versatile",
                "messages": groq_messages,
                "max_tokens": 300
            },
            timeout=20
        )

        data = response.json()
        if response.status_code != 200:
            raise Exception(data.get("error", {}).get("message", "Unknown Groq error"))

        reply = data["choices"][0]["message"]["content"]
        return jsonify({
            "content": [{"type": "text", "text": reply}],
            "calendar_updated": saved_event is not None
        })

    except Exception as e:
        print("Error:", str(e))
        return jsonify({
            "content": [{"type": "text", "text": "Something went wrong, Boss. Please try again."}]
        }), 500

# ── Streaming chat endpoint ───────────────────────────────────────────────────

@app.route("/chat/stream", methods=["POST"])
def chat_stream():
    try:
        messages  = request.json.get("messages", [])
        system    = request.json.get("system", "")
        last_user = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')

        # Auto-extract personal facts from every message (async, doesn't slow response)
        if last_user and len(last_user) > 8:
            auto_extract_memory(last_user)

        # ── Intent detection — return as single SSE chunk if matched ──────────
        def quick(text):
            return Response(
                stream_with_context(iter([f"data: {json.dumps({'token': text})}\n\n", "data: [DONE]\n\n"])),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
            )

        # Custom shortcuts (checked first — single-word triggers)
        if detect_shortcut_intent(last_user):
            return quick(handle_shortcut(last_user))

        # Create shortcut
        if detect_shortcut_create_intent(last_user):
            return quick(handle_shortcut_create(last_user))

        # Briefing
        if re.search(r'\b(briefing|morning briefing|daily briefing|give me my briefing|today.s briefing)\b', last_user.lower()):
            return quick(compile_briefing())

        # Google Drive (check before file — drive queries match file regex too)
        if detect_drive_intent(last_user):
            return quick(handle_drive(last_user))

        # Browser control first — catches "play X on YouTube", "open youtube", etc.
        if detect_browser_intent(last_user):
            return quick(handle_browser(last_user))

        # System control (Spotify, volume, open app, battery, screenshot, etc.)
        system_intent = detect_system_intent(last_user)
        if system_intent:
            handlers = {
                'spotify':     lambda: handle_spotify(last_user),
                'volume':      lambda: handle_volume(last_user),
                'open_app':    lambda: handle_open_app(last_user),
                'battery':     lambda: handle_battery(),
                'system_info': lambda: handle_system_info(),
                'screenshot':  lambda: handle_screenshot(),
            }
            if system_intent in handlers:
                return quick(handlers[system_intent]())

        # File management
        if detect_file_intent(last_user):
            return quick(handle_file(last_user))

        # Timer
        if detect_timer_intent(last_user):
            return quick(handle_timer(last_user))

        # iMessage send (before memory — "tell mum..." triggers memory otherwise)
        if detect_imessage_send_intent(last_user):
            return quick(handle_imessage_send(last_user))

        # WhatsApp
        if detect_whatsapp_intent(last_user):
            return quick(handle_whatsapp(last_user))

        # Gmail send (before read — "send email" matches read regex too)
        if detect_gmail_send_intent(last_user):
            return quick(handle_gmail_send(last_user))

        # Gmail read
        if detect_gmail_intent(last_user):
            return quick(handle_gmail(last_user))

        # Memory
        if detect_memory_intent(last_user):
            return quick(handle_memory(last_user))

        # Notes
        if detect_notes_intent(last_user):
            return quick(handle_notes(last_user))

        # To-do
        if detect_todo_intent(last_user):
            return quick(handle_todos(last_user))

        # Reminder
        if detect_reminder_intent(last_user):
            data = extract_reminder_with_ai(last_user)
            if data:
                reminders = load_reminders()
                reminders.append({**data, 'id': str(uuid.uuid4())[:8], 'fired': False, 'acknowledged': False})
                save_reminders(reminders)
                when = data.get('datetime', 'later')
                msg  = data.get('message', '')
                return quick(f"Reminder set for {when}: {msg}, Boss.")

        # ── Context injections (weather, news, iMessage read) ────────────────
        _extra_ctx = []

        if detect_weather_intent(last_user):
            city = extract_city(last_user) or os.getenv('DEFAULT_CITY', 'London')
            weather, weather_err = get_weather(city)
            if weather:
                _extra_ctx.append(
                    f"[LIVE WEATHER — use this to answer] "
                    f"{weather['city']}, {weather['country']}: "
                    f"{weather['temp_c']}°C (feels {weather['feels_like']}°C), "
                    f"{weather['description']}, humidity {weather['humidity']}%, "
                    f"wind {weather['wind_kph']} km/h."
                )

        if detect_news_intent(last_user):
            news_ctx = fetch_news(get_news_category(last_user))
            if news_ctx:
                _extra_ctx.append(news_ctx + "\nPresent these headlines naturally to the Boss.")

        if detect_imessage_intent(last_user):
            contact = extract_message_contact(last_user)
            try:
                msgs = read_imessages(contact, limit=10)
                if msgs:
                    lines = [f"[{m['time']}] {m['from']}: {m['text']}" for m in msgs]
                    _extra_ctx.append(
                        f"[iMESSAGE DATA] Recent messages"
                        f"{f' with {contact}' if contact else ''}:\n" + "\n".join(lines) +
                        "\nSummarise for the Boss naturally."
                    )
            except Exception:
                pass

        # ── Build Groq messages ───────────────────────────────────────────────
        lang = detect_language(last_user)
        lang_note = {
            'en': "IMPORTANT: Reply in English only.",
            'te': "IMPORTANT: Reply in Telugu only.",
            'hi': "IMPORTANT: Reply in Hindi only.",
            'ta': "IMPORTANT: Reply in Tamil only.",
            'kn': "IMPORTANT: Reply in Kannada only.",
            'ml': "IMPORTANT: Reply in Malayalam only.",
        }.get(lang, "IMPORTANT: Reply in English only.")

        memory_ctx  = get_memory_context()
        loc_ctx     = get_location_context()
        full_system = system + ("\n\n" + memory_ctx if memory_ctx else "") + ("\n\n" + loc_ctx if loc_ctx else "")

        # Web search injection
        search_ctx = None
        if detect_search_intent(last_user):
            results = web_search(last_user)
            if results:
                search_ctx = f"[WEB SEARCH RESULTS for '{last_user}']:\n{results}\nAnswer using these results naturally."

        groq_msgs = [{"role": "system", "content": full_system}] + messages

        # Inject weather / news / iMessage context
        for ctx in _extra_ctx:
            groq_msgs.insert(1, {"role": "system", "content": ctx})

        # Mood context — adjust tone based on detected emotion
        mood = detect_mood(last_user)
        if mood != 'neutral':
            groq_msgs.insert(1, {"role": "system", "content": _MOOD_HINTS[mood]})

        # Always inject current date/time so Toni knows when "now" is
        now_str = datetime.now().strftime("%A, %d %B %Y at %I:%M %p")
        date_ctx = (
            f"Current date and time: {now_str}. "
            "When referencing events or items from conversation history that happened on a different day, "
            "always mention the approximate date (e.g. 'last week you set a timer', 'on Tuesday you noted...'). "
            "Never treat old conversation history as if it is happening right now today."
        )
        groq_msgs.insert(1, {"role": "system", "content": date_ctx})

        for i in range(len(groq_msgs) - 1, -1, -1):
            if groq_msgs[i].get("role") == "user":
                groq_msgs.insert(i, {"role": "system", "content": lang_note})
                if search_ctx:
                    groq_msgs.insert(i, {"role": "system", "content": search_ctx})
                break

        def generate():
            with requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}", "Content-Type": "application/json"},
                json={"model": "llama-3.3-70b-versatile", "messages": groq_msgs, "max_tokens": 300, "stream": True},
                stream=True, timeout=20
            ) as r:
                for line in r.iter_lines():
                    if not line: continue
                    line = line.decode('utf-8')
                    if line.startswith("data: "):
                        payload = line[6:]
                        if payload == "[DONE]":
                            yield "data: [DONE]\n\n"
                            break
                        try:
                            chunk = json.loads(payload)
                            token = chunk["choices"][0]["delta"].get("content", "")
                            if token:
                                yield f"data: {json.dumps({'token': token})}\n\n"
                        except Exception:
                            pass

        return Response(stream_with_context(generate()), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    except Exception as e:
        return Response(
            stream_with_context(iter([f"data: {json.dumps({'error': str(e)})}\n\n", "data: [DONE]\n\n"])),
            mimetype="text/event-stream"
        )

# ── Auto-memory extractor ─────────────────────────────────────────────────────

def auto_extract_memory(user_msg: str):
    """Run async after each user turn — silently extracts memorable facts."""
    def _run():
        try:
            store = load_memory_store()
            existing = [f.get("fact", "") for f in store.get("facts", [])]
            existing_str = "\n".join(f"- {f}" for f in existing) if existing else "None yet."
            prompt = (
                "You are a memory manager. The user just said something. Decide if it contains "
                "a NEW personal fact worth saving long-term.\n\n"
                "Rules:\n"
                "- Only save EXPLICIT personal facts the user states about themselves (name, job, location, family, hobbies, preferences).\n"
                "- NEVER save questions, commands, weather requests, search queries, or anything Toni said.\n"
                "- NEVER save if a similar fact already exists in memory.\n"
                "- NEVER save vague, unclear, or uncertain facts.\n"
                "- If user corrects existing info (e.g. new name, new job), return: UPDATE: <new fact>\n"
                "- If nothing new to save, return: NONE\n\n"
                f"Existing memory:\n{existing_str}\n\n"
                f'User said: "{user_msg}"\n\n'
                "Return ONLY one of:\n"
                "  - A short fact starting with 'User' (e.g. 'User works at Google in NYC')\n"
                "  - UPDATE: <corrected fact>\n"
                "  - NONE"
            )
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}", "Content-Type": "application/json"},
                json={"model": "llama-3.3-70b-versatile", "messages": [{"role": "user", "content": prompt}], "max_tokens": 80},
                timeout=6
            )
            fact = r.json()["choices"][0]["message"]["content"].strip()
            if not fact or fact.upper() == "NONE" or len(fact) < 6:
                return

            facts = store.get("facts", [])

            # Handle updates — replace the old conflicting fact
            if fact.upper().startswith("UPDATE:"):
                new_fact = fact[7:].strip()
                # Remove any fact that shares the same topic keyword
                topic_words = set(new_fact.lower().split()) - {"user", "is", "a", "the", "at", "in", "on", "and", "or", "not"}
                facts = [f for f in facts if not any(w in f.get("fact","").lower() for w in topic_words)]
                facts.append({"fact": new_fact, "source": "auto", "time": datetime.now().isoformat()})
                store["facts"] = facts[-50:]
                save_memory_store(store)
                print(f"[AutoMemory] Updated: {new_fact}")
                return

            # Skip near-duplicates
            fact_lower = fact.lower()
            for existing_fact in facts:
                ef = existing_fact.get("fact", "").lower()
                # Simple overlap check: if 60%+ words match, it's a duplicate
                fact_words = set(fact_lower.split())
                ef_words = set(ef.split())
                if fact_words and len(fact_words & ef_words) / len(fact_words) > 0.6:
                    return

            facts.append({"fact": fact, "source": "auto", "time": datetime.now().isoformat()})
            store["facts"] = facts[-50:]
            save_memory_store(store)
            print(f"[AutoMemory] Saved: {fact}")
        except Exception as e:
            print(f"[AutoMemory] Error: {e}")
    threading.Thread(target=_run, daemon=True).start()

# ── Proactive alert watcher ───────────────────────────────────────────────────

def _load_alerted() -> dict:
    """Load persisted alerted-event timestamps and email count from disk."""
    if os.path.exists(ALERTED_FILE):
        try:
            with open(ALERTED_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _save_alerted(store: dict):
    try:
        with open(ALERTED_FILE, 'w') as f:
            json.dump(store, f, indent=2)
    except Exception:
        pass

def _mark_alerted(ev_id: str):
    """Record that this event has been alerted; prune entries older than 7 days."""
    store = _load_alerted()
    store[ev_id] = datetime.now().isoformat()
    cutoff = (datetime.now() - timedelta(days=7)).isoformat()
    store = {k: v for k, v in store.items() if v >= cutoff}
    _save_alerted(store)

def _already_alerted(ev_id: str) -> bool:
    """Return True if this event was already alerted (ever, persisted across restarts)."""
    store = _load_alerted()
    return ev_id in store

def _proactive_watcher():
    """Background thread — sends proactive push alerts for upcoming events."""
    last_email_count = _load_alerted().get('__email_count__', 0)
    while True:
        time.sleep(60)
        try:
            now = datetime.now()

            # ── Calendar: alert 30 min before events ──────────────────────
            all_events = load_calendar()
            try:
                all_events += gcal_fetch_events(days=1)
            except Exception:
                pass
            for ev in all_events:
                if not ev.get('time') or not ev.get('date'):
                    continue
                ev_id = ev.get('id', ev.get('title', ''))
                if _already_alerted(ev_id):
                    continue
                try:
                    ev_dt = datetime.strptime(f"{ev['date']} {ev['time']}", "%Y-%m-%d %H:%M")
                    mins = (ev_dt - now).total_seconds() / 60
                    if 28 <= mins <= 33:
                        _mark_alerted(ev_id)
                        send_push("📅 Upcoming", f"{ev['title']} starts in 30 minutes, Boss!")
                        print(f"[Proactive] Event alert: {ev['title']}")
                except Exception:
                    pass

            # ── Gmail: alert on new unread emails (check every 5 min) ─────
            if now.minute % 5 == 0:
                try:
                    svc = get_gmail_service()
                    if svc:
                        res = svc.users().messages().list(
                            userId='me', labelIds=['INBOX', 'UNREAD'], maxResults=1
                        ).execute()
                        count = res.get('resultSizeEstimate', 0)
                        if last_email_count > 0 and count > last_email_count:
                            new = count - last_email_count
                            send_push("📧 New Email", f"You have {new} new email{'s' if new > 1 else ''}, Boss!")
                            _cache_del('gmail:')  # invalidate so next read is fresh
                        last_email_count = count
                        # Persist so server restart doesn't re-alert
                        store = _load_alerted()
                        store['__email_count__'] = count
                        _save_alerted(store)
                except Exception:
                    pass

        except Exception as e:
            print(f"[Proactive] Watcher error: {e}")

threading.Thread(target=_proactive_watcher, daemon=True, name="proactive-watcher").start()
print("[Proactive] Watcher started")

# ── Vision endpoint (image + text → Groq vision model) ────────────────────────

@app.route("/chat/vision", methods=["POST"])
def chat_vision():
    """Accept a base64 image + question. Returns a streaming response."""
    data      = request.json or {}
    question  = data.get("text", "What's in this image?")
    image_b64 = data.get("image")       # base64 string
    image_url = data.get("image_url")   # OR a URL
    system    = data.get("system", "You are Toni, a personal AI assistant. Always address the user as Boss.")
    history   = data.get("messages", [])

    if not image_b64 and not image_url:
        return jsonify({"error": "No image provided"}), 400

    # Build vision message
    image_content = {
        "type": "image_url",
        "image_url": {
            "url": image_url if image_url else f"data:image/jpeg;base64,{image_b64}"
        }
    }
    user_content = [{"type": "text", "text": question}, image_content]

    msgs = [{"role": "system", "content": system}]
    # Include recent text history for context
    for m in history[-6:]:
        if isinstance(m.get("content"), str):
            msgs.append({"role": m["role"], "content": m["content"]})
    msgs.append({"role": "user", "content": user_content})

    def generate():
        try:
            with requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.getenv('GROQ_API_KEY')}", "Content-Type": "application/json"},
                json={
                    "model": "meta-llama/llama-4-scout-17b-16e-instruct",
                    "messages": msgs, "max_tokens": 500, "stream": True
                },
                stream=True, timeout=25
            ) as r:
                for line in r.iter_lines():
                    if not line: continue
                    line = line.decode('utf-8')
                    if not line.startswith("data: "): continue
                    payload = line[6:]
                    if payload == "[DONE]": yield "data: [DONE]\n\n"; break
                    try:
                        token = json.loads(payload)["choices"][0]["delta"].get("content", "")
                        if token: yield f"data: {json.dumps({'token': token})}\n\n"
                    except Exception: pass
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"
            yield "data: [DONE]\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

if __name__ == "__main__":
    import socket
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except Exception:
        local_ip = "unknown"
    print(f"\n{'='*50}")
    print(f"  TONY is online")
    print(f"  Local:   http://localhost:5050")
    print(f"  Network: http://{local_ip}:5050")
    print(f"  Open the Network URL on your phone (same WiFi)")
    print(f"{'='*50}\n")
    app.run(host='0.0.0.0', port=5050, debug=True, use_reloader=False)
