"""
Toni AI — Mac app launcher.
Starts tony_server.py, then opens the UI in Chrome (full mic + speech recognition support).
Run with:  python3 toni_app.py
"""
import os
import sys
import time
import signal
import threading
import subprocess
import urllib.request

BASE_DIR      = os.path.dirname(os.path.abspath(__file__))
SERVER_SCRIPT = os.path.join(BASE_DIR, "tony_server.py")
PORT          = 5050
URL           = f"http://localhost:{PORT}"

server_proc = None

def start_server():
    global server_proc
    server_proc = subprocess.Popen(
        [sys.executable, SERVER_SCRIPT],
        cwd=BASE_DIR,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

def wait_for_server(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"{URL}/health", timeout=1)
            return True
        except Exception:
            time.sleep(0.5)
    return False

def open_in_chrome():
    """Open Toni in Chrome app mode — looks like a standalone app, not a browser tab."""
    chrome_paths = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Users/meghanakasu/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    chrome = next((p for p in chrome_paths if os.path.exists(p)), None)

    if chrome:
        subprocess.Popen([
            chrome,
            f"--app={URL}",                   # app mode: no address bar, looks native
            "--window-size=1200,800",
            "--disable-features=TranslateUI",
            "--no-first-run",
            "--no-default-browser-check",
        ])
        print(f"[Toni] Opened in Chrome app mode: {URL}")
    else:
        # Fallback: open in default browser
        subprocess.Popen(["open", URL])
        print(f"[Toni] Opened in default browser: {URL}")

def cleanup(sig=None, frame=None):
    if server_proc:
        server_proc.terminate()
    sys.exit(0)

if __name__ == "__main__":
    signal.signal(signal.SIGINT,  cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    print("[Toni] Starting server...")
    threading.Thread(target=start_server, daemon=True).start()

    print("[Toni] Waiting for server to be ready...")
    if wait_for_server():
        print("[Toni] Server ready — opening Toni AI")
        open_in_chrome()
    else:
        print("[Toni] ERROR: Server failed to start")
        sys.exit(1)

    # Keep process alive so server stays running
    try:
        while True:
            time.sleep(1)
            if server_proc and server_proc.poll() is not None:
                print("[Toni] Server stopped unexpectedly — restarting...")
                start_server()
    except KeyboardInterrupt:
        cleanup()
