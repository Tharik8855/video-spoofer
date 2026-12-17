"""PIN lock, login page and rate limiting."""

import time
from functools import wraps
from flask import jsonify, redirect, request, session, url_for
from .config import APP_PIN, PIN_MAX_ATTEMPTS, PIN_WINDOW_SECONDS


# Simple in-memory PIN attempt limiter: {ip: [timestamps]}
_PIN_FAILS: dict[str, list[float]] = {}

LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Unlock Video Spoofer</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
      background: #0b0f17;
      color: #f3f4f6;
    }
    .box {
      width: 100%;
      max-width: 360px;
      background: #131a26;
      border: 1px solid #263248;
      border-radius: 14px;
      padding: 24px 20px;
      text-align: center;
    }
    h1 { font-size: 1.25rem; margin: 0 0 6px; }
    p { color: #9ca3af; font-size: 0.86rem; margin: 0 0 18px; }
    input[type="password"] {
      width: 100%;
      padding: 13px;
      font-size: 1.15rem;
      letter-spacing: 0.25em;
      text-align: center;
      border-radius: 10px;
      border: 1px solid #263248;
      background: #0b0f17;
      color: #f3f4f6;
      margin-bottom: 12px;
    }
    button {
      width: 100%;
      padding: 12px;
      font-size: 0.98rem;
      font-weight: 700;
      border: none;
      border-radius: 10px;
      background: #7c3aed;
      color: #fff;
      cursor: pointer;
    }
    .err {
      margin-top: 12px;
      padding: 10px;
      border-radius: 8px;
      background: #450a0a;
      color: #fecaca;
      font-size: 0.84rem;
    }
  </style>
</head>
<body>
  <div class="box">
    <h1>🔒 Video Spoofer</h1>
    <p>Enter your PIN to continue.</p>
    <form method="post" action="/login">
      <input type="password" name="pin" inputmode="numeric" autocomplete="current-password" placeholder="••••" autofocus required>
      <button type="submit">Unlock</button>
    </form>
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
  </div>
</body>
</html>
"""

def _client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _is_pin_rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _PIN_FAILS.get(ip, []) if (now - t) < PIN_WINDOW_SECONDS]
    _PIN_FAILS[ip] = recent
    return len(recent) >= PIN_MAX_ATTEMPTS


def _record_pin_fail(ip: str) -> None:
    now = time.time()
    recent = [t for t in _PIN_FAILS.get(ip, []) if (now - t) < PIN_WINDOW_SECONDS]
    recent.append(now)
    _PIN_FAILS[ip] = recent


def is_authenticated() -> bool:
    if not APP_PIN:
        return True
    return session.get("unlocked") is True


def require_pin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if is_authenticated():
            return fn(*args, **kwargs)
        if (
            request.path.startswith("/batch/")
            or request.path.startswith("/job/")
            or request.path.startswith("/telegram/")
            or request.path.startswith("/donor/")
        ):
            return jsonify({"error": "Session locked. Refresh the page and enter your PIN."}), 401
        if request.method == "POST":
            return "Session locked. Refresh the page and enter your PIN.", 401
        return redirect(url_for("login"))

    return wrapper
