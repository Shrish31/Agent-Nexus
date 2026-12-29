import io
import os
import sys
import threading
import time
import mss
import psutil
import win32gui
import win32process
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field
from pynput import keyboard
from PyQt6.QtWidgets import QApplication

from overlay import NexusOverlay, OverlaySignals

load_dotenv()

HOTKEY_ANALYZE = "<ctrl>+<shift>+v"
HOTKEY_QUIT = "<ctrl>+<alt>+v"
FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-helium",
    "gemini-4-hydrogen",
]

_busy_lock = threading.Lock()
_model_cooldowns: dict[str, float] = {}


class NexusInsight(BaseModel):
    app_detected: str = Field(
        description=(
            "Type of item detected, like a Google Lens label "
            "(e.g., 'QR Code', 'Link / URL', 'Image / Object', 'Text / Formula', 'Landmark', 'Logo')."
        )
    )
    activity_summary: str = Field(
        description=(
            "The direct Lens result: decoded QR content, full destination/domain of a link, "
            "name/identity of the image or object, or exact extracted/translated text."
        )
    )
    suggestion: str = Field(
        description=(
            "Brief, factual details about it (1-2 short sentences: what the site/product/object is, "
            "key facts, or a safety note if a link looks suspicious). Never give generic productivity tips."
        )
    )


def get_active_window() -> tuple[str, str, int]:
    hwnd = win32gui.GetForegroundWindow()
    title = win32gui.GetWindowText(hwnd) or "Unknown Window"
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        process_name = psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
        process_name = "Unknown Process"
    return title, process_name, hwnd


def get_monitor_for_window(sct: mss.MSS, hwnd: int) -> dict:
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        cx = (left + right) // 2
        cy = (top + bottom) // 2
        for mon in sct.monitors[1:]:
            if (
                mon["left"] <= cx < mon["left"] + mon["width"]
                and mon["top"] <= cy < mon["top"] + mon["height"]
            ):
                return mon
    except Exception:
        pass
    return sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]


def capture_screen_lens(
    hwnd: int, crop_size: int = 900, max_width: int = 1280, quality: int = 80
) -> tuple[bytes, bytes, dict]:
    with mss.MSS() as sct:
        monitor = get_monitor_for_window(sct, hwnd)
        raw = sct.grab(monitor)
        full_img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    orig_w, orig_h = full_img.size
    try:
        cur_x, cur_y = win32gui.GetCursorPos()
        rel_x = max(0, min(cur_x - monitor["left"], orig_w - 1))
        rel_y = max(0, min(cur_y - monitor["top"], orig_h - 1))
    except Exception:
        rel_x, rel_y = orig_w // 2, orig_h // 2

    # Wide focus region centered on cursor
    half = crop_size // 2
    left = max(0, rel_x - half)
    top = max(0, rel_y - half)
    right = min(orig_w, left + crop_size)
    bottom = min(orig_h, top + crop_size)

    # Image 1: Full screen first (with wide focus zone box + red cursor dot)
    context_img = full_img.copy()
    context_img.thumbnail((max_width, max_width))
    new_w, new_h = context_img.size
    sx, sy = new_w / orig_w, new_h / orig_h
    draw = ImageDraw.Draw(context_img)
    draw.rectangle(
        (int(left * sx), int(top * sy), int(right * sx), int(bottom * sy)),
        outline=(255, 60, 60),
        width=3,
    )
    dx, dy = int(rel_x * sx), int(rel_y * sy)
    draw.ellipse((dx - 14, dy - 14, dx + 14, dy + 14), outline=(255, 0, 0), width=3)
    draw.ellipse((dx - 4, dy - 4, dx + 4, dy + 4), fill=(255, 0, 0))
    ctx_buf = io.BytesIO()
    context_img.save(ctx_buf, format="JPEG", quality=quality)

    # Image 2: Wide high-resolution crop of that exact focus region
    crop_img = full_img.crop((left, top, right, bottom))
    crop_buf = io.BytesIO()
    crop_img.save(crop_buf, format="JPEG", quality=90)

    return ctx_buf.getvalue(), crop_buf.getvalue(), monitor


def _extract_error_action(msg: str) -> tuple[str, float]:
    low = msg.lower()
    if any(k in low for k in ("401", "403", "api_key_invalid", "permission_denied", "invalid api key")):
        return "abort", 0
    if any(k in low for k in ("perday", "per day", "daily limit", "requests per day")):
        return "skip", 3600
    if any(k in low for k in ("429", "resource_exhausted", "quota", "rate limit", "too many requests")):
        return "skip", 60
    if any(k in low for k in ("404", "not_found", "not found", "deprecated")):
        return "skip", 86400
    if any(
        k in low
        for k in ("500", "502", "503", "504", "unavailable", "internal", "deadline_exceeded", "high demand", "overloaded", "timeout")
    ):
        return "retry", 0
    return "abort", 0


def call_gemini_with_fallback(
    client: genai.Client,
    primary_model: str,
    context_bytes: bytes,
    crop_bytes: bytes,
    prompt: str,
) -> NexusInsight:
    now = time.time()
    all_models = [primary_model] + [m for m in FALLBACK_MODELS if m != primary_model]
    models_to_try = [m for m in all_models if _model_cooldowns.get(m, 0) <= now]

    if not models_to_try:
        soonest = int(min(_model_cooldowns[m] - now for m in all_models))
        raise RuntimeError(
            f"All Gemini models are rate-limited. Next retry in ~{max(1, soonest)}s."
        )

    last_error = None
    for model_name in models_to_try:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=context_bytes, mime_type="image/jpeg"),
                        types.Part.from_bytes(data=crop_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=NexusInsight,
                    ),
                )
                if model_name != primary_model:
                    print(f"[AGN#2] Used fallback model: {model_name}")
                return NexusInsight.model_validate_json(response.text)
            except Exception as exc:
                last_error = exc
                msg = str(exc)
                action, cooldown = _extract_error_action(msg)
                if action == "abort":
                    if "api_key" in msg.lower() or "401" in msg or "403" in msg:
                        raise RuntimeError("API key error — double-check GEMINI_API_KEY in .env.") from exc
                    raise
                if action == "skip":
                    _model_cooldowns[model_name] = time.time() + cooldown
                    print(f"[AGN#2] {model_name} skipped (cooldown ~{max(1, round(cooldown / 60))} min), trying next model...")
                    break
                if action == "retry":
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    break

    raise RuntimeError(
        "All available Gemini models failed or hit quota limits."
    ) from last_error


def analyze_active_screen(
    client: genai.Client, model: str, signals: OverlaySignals
) -> None:
    if not _busy_lock.acquire(blocking=False):
        print("\n[AGN#2] Already scanning—hang on a sec.")
        return

    monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    try:
        title, process_name, hwnd = get_active_window()
        context_bytes, crop_bytes, monitor = capture_screen_lens(hwnd)

        signals.show_status.emit("AGN#2 scanning screen & cursor zone...", monitor)
        print(
            f"\n[AGN#2 Lens] Scanning: {title} ({process_name}) "
            f"[{monitor['width']}x{monitor['height']} @ ({monitor['left']}, {monitor['top']})]"
        )

        prompt = (
            f"You are Agent Nexus Two (AGN#2), a desktop visual lookup tool that works like Google Lens. "
            f"Active window: '{title}' (process: {process_name}).\n"
            "You are given two images:\n"
            "- Image 1: The ENTIRE screen (analyze this FIRST to understand the full page/app context). "
            "A red rectangle marks the wide focus zone around the cursor, and the red dot marks the exact pointer.\n"
            "- Image 2: High-resolution wide crop of that red focus zone.\n\n"
            "Rules:\n"
            "1. First understand the entire screen from Image 1, then focus closely on the wide region around the cursor in Image 2.\n"
            "2. If there is a QR code, decode its exact content/URL if readable; if too blurry/small, say so clearly instead of guessing.\n"
            "3. If there is a link or URL (or status-bar preview), explain where it points (domain/page) and flag anything suspicious.\n"
            "4. If it is an image, logo, product, icon, chart, or landmark, identify what it contains with concise factual details.\n"
            "5. If it is text, code, or a question, extract/identify it and answer directly like Google Lens.\n"
            "6. Do NOT give generic productivity suggestions or narrate 'the user is...'."
        )

        result = call_gemini_with_fallback(client, model, context_bytes, crop_bytes, prompt)
        signals.show_suggestion.emit(
            result.app_detected,
            result.activity_summary,
            result.suggestion,
            monitor,
        )

        print("--- AGN#2 Lens Result ---")
        print(f"Type:    {result.app_detected}")
        print(f"Result:  {result.activity_summary}")
        print(f"Details: {result.suggestion}")
    except Exception as exc:
        print(f"[AGN#2] Error: {exc}")
        signals.show_error.emit(str(exc), monitor)
    finally:
        _busy_lock.release()


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    overlay = NexusOverlay()
    overlay.badge_label.setText("AGN#2")

    signals = OverlaySignals()
    signals.show_status.connect(overlay.display_status)
    signals.show_suggestion.connect(overlay.display_suggestion)
    signals.show_error.connect(overlay.display_error)
    signals.quit_requested.connect(app.quit)

    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client()

    def on_analyze() -> None:
        threading.Thread(
            target=analyze_active_screen, args=(client, model, signals), daemon=True
        ).start()

    def on_quit() -> None:
        print("\n[AGN#2] Shutting down...")
        signals.quit_requested.emit()

    listener = keyboard.GlobalHotKeys(
        {
            HOTKEY_ANALYZE: on_analyze,
            HOTKEY_QUIT: on_quit,
        }
    )
    listener.start()

    print("Agent Nexus Two (AGN#2 — Desktop Lens) is listening!")
    print("  • Press Ctrl + Shift + V anywhere to scan full screen + wide cursor zone")
    print("  • Press Ctrl + Alt + V to quit\n")

    exit_code = app.exec()
    listener.stop()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()