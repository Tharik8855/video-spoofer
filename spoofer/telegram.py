"""Sending exports to Telegram."""

import http.client
import json
import os
import urllib.parse
import uuid
from .config import ENV_TG_CHAT_ID, ENV_TG_TOKEN, TELEGRAM_MAX_BYTES


def resolve_telegram_creds(form_or_dict: dict | None = None) -> tuple[str, str]:
    src = form_or_dict or {}
    token = (src.get("tg_token") or "").strip() or ENV_TG_TOKEN
    chat_id = (src.get("tg_chat_id") or "").strip() or ENV_TG_CHAT_ID
    return token, chat_id


def telegram_send_message(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    if not token or not chat_id:
        return False, "Telegram Bot Token or Chat ID is missing."
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    conn = None
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=30)
        conn.request(
            "POST",
            f"/bot{token}/sendMessage",
            body=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False, f"HTTP {resp.status}: {raw[:160]}"
        if resp.status == 200 and data.get("ok"):
            return True, "Test message sent!"
        return False, data.get("description") or f"Telegram error (HTTP {resp.status})"
    except Exception as exc:
        return False, f"Telegram connection error: {exc}"
    finally:
        if conn:
            conn.close()


def telegram_send_document(
    token: str, chat_id: str, file_path: str, filename: str, caption: str = ""
) -> tuple[bool, str]:
    """Stream an uncompressed file to Telegram via sendDocument without loading it into RAM."""
    if not token or not chat_id:
        return False, "Telegram credentials not configured."
    if not os.path.isfile(file_path):
        return False, "Rendered file missing on server."

    file_size = os.path.getsize(file_path)
    if file_size > TELEGRAM_MAX_BYTES:
        mb = round(file_size / (1024 * 1024), 1)
        return False, f"Skipped Telegram ({mb} MB exceeds Bot API 50 MB limit)."

    safe_filename = filename.replace('"', "").replace("\r", "").replace("\n", "")
    boundary = f"----SpooferTG{uuid.uuid4().hex}"
    fields = [
        ("chat_id", str(chat_id)),
        ("disable_content_type_detection", "true"),
    ]
    if caption:
        fields.append(("caption", caption[:1000]))

    prefix_parts = []
    for name, val in fields:
        prefix_parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    prefix_parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{safe_filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
    )
    prefix = b"".join(prefix_parts)
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    total_len = len(prefix) + file_size + len(suffix)

    conn = None
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=180)
        conn.putrequest("POST", f"/bot{token}/sendDocument")
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(total_len))
        conn.endheaders()

        conn.send(prefix)
        with open(file_path, "rb") as fh:
            while chunk := fh.read(64 * 1024):
                conn.send(chunk)
        conn.send(suffix)

        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False, f"HTTP {resp.status}: {raw[:160]}"
        if resp.status == 200 and data.get("ok"):
            return True, "Sent to Telegram"
        return False, data.get("description") or f"Telegram error (HTTP {resp.status})"
    except Exception as exc:
        return False, f"Telegram upload failed: {exc}"
    finally:
        if conn:
            conn.close()


def format_tg_caption(summary: dict, prefix: str = "") -> str:
    orient = "Mirrored" if summary.get("mirrored") else "Normal"
    head = f"{prefix}{summary.get('filename', 'video')} ({orient})"
    leaks = summary.get("leaks")
    leak_str = f" | Metadata findings: {leaks}" if leaks is not None else ""
    if summary.get("audit_complete") is False:
        leak_str += " | Metadata check incomplete"
    details = (
        f"Grain: {summary.get('grain', '-')} | {summary.get('fps_speed', '-')}\n"
        f"Physics: {summary.get('physics', '-')}\n"
        f"Device: {summary.get('device', '-')}\n"
        f"Time: {summary.get('recorded', '-')}"
    )
    loc = summary.get("location")
    if loc and loc != "Off":
        details += f"\nGPS: {loc}"
    details += f"\nSize: {summary.get('size_mb', '?')} MB • {summary.get('container', '')}{leak_str}"
    return f"{head}\n{details}"[:1000]
