"""
Kellex's Server Manager — Launcher

Starts the Flask backend (browser_gui.py) and opens the browser to the
manager UI. The manager itself runs entirely in the browser (or on a phone
via Tailscale).
"""
import sys, os, subprocess, threading, time, webbrowser


def resource(name):
    """Return an absolute path to a file next to this script."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def open_browser_after_delay(url, delay=2.5):
    """Wait for Flask to bind to its port, then open the user's browser."""
    time.sleep(delay)
    try:
        webbrowser.open(url)
    except Exception as e:
        print(f"[launcher] Could not auto-open browser: {e}")
        print(f"[launcher] Visit {url} manually.")


def main():
    url = "http://localhost:8765"

    # Spawn the Flask backend in a new console window on Windows so users can
    # see startup logs without those logs being mixed into this launcher's own
    # stdout. On non-Windows we just fork normally.
    backend_args = [sys.executable, resource("browser_gui.py"), "--no-browser"]
    if sys.platform == "win32":
        # CREATE_NEW_CONSOLE = 0x00000010
        proc = subprocess.Popen(backend_args, creationflags=0x00000010)
    else:
        proc = subprocess.Popen(backend_args)

    # Auto-open the browser after a short delay so Flask has time to bind
    threading.Thread(
        target=open_browser_after_delay, args=(url,), daemon=False
    ).start()

    # The launcher exits once it's spawned the backend + browser. The backend
    # has its own console (Windows) or is just a child process (Linux/Mac).
    return 0


if __name__ == "__main__":
    sys.exit(main())
