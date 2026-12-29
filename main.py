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

HOTKEY_ANALYZE = "<ctrl>+<shift>+x"
HOTKEY_QUIT = "<ctrl>+<alt>+x"
FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-helium",
    "gemini-4-hydrogen",
]

_busy_lock = threading.Lock()
_model_cooldowns: dict[str, float] = {}


class NexusSuggestion(BaseModel):
    app_detected: str = Field(
        description=(
            "The question number or a very short snippet of the full question being answered "
            "(e.g., 'Q4: Time complexity of binary search'). Do NOT just write the app name."
        )
    )
    activity_summary: str = Field(
        description=(
            "The direct answer only: for MCQs give the option letter and exact choice "
            "(e.g., 'B) O(log n)'); for fill-in-the-blanks or code output give the exact word or value."
        )
    )
    suggestion: str = Field(
        description="One concise sentence explaining why that answer is correct."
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


def capture_screen_jpeg(
    hwnd: int, max_width: int = 1600, quality: int = 85
) -> tuple[bytes, dict]:
    with mss.MSS() as sct:
        monitor = get_monitor_for_window(sct, hwnd)
        raw = sct.grab(monitor)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    orig_w, orig_h = img.size
    try:
        cur_x, cur_y = win32gui.GetCursorPos()
        rel_x = cur_x - monitor["left"]
        rel_y = cur_y - monitor["top"]
    except Exception:
        rel_x, rel_y = -1, -1

    img.thumbnail((max_width, max_width))

    # Draw a bright red ring at the cursor so Gemini knows which question to focus on
    if 0 <= rel_x < orig_w and 0 <= rel_y < orig_h:
        new_w, new_h = img.size
        dx = int(rel_x * (new_w / orig_w))
        dy = int(rel_y * (new_h / orig_h))
        r = 16
        draw = ImageDraw.Draw(img)
        draw.ellipse((dx - r, dy - r, dx + r, dy + r), outline=(255, 0, 0), width=4)
        draw.ellipse((dx - 4, dy - 4, dx + 4, dy + 4), fill=(255, 0, 0))

    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue(), monitor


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
    client: genai.Client, primary_model: str, image_bytes: bytes, prompt: str
) -> NexusSuggestion:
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
                        types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=NexusSuggestion,
                    ),
                )
                if model_name != primary_model:
                    print(f"[AGN#1] Used fallback model: {model_name}")
                return NexusSuggestion.model_validate_json(response.text)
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
                    mins = max(1, round(cooldown / 60))
                    print(f"[AGN#1] {model_name} skipped (cooldown ~{mins} min), trying next model...")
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
        print("\n[AGN#1] Already analyzing the previous capture—hang on a sec.")
        return

    monitor = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    try:
        title, process_name, hwnd = get_active_window()
        image_bytes, monitor = capture_screen_jpeg(hwnd)

        signals.show_status.emit("Analyzing question...", monitor)
        print(
            f"\n[AGN#1] Analyzing: {title} ({process_name}) "
            f"[{monitor['width']}x{monitor['height']} @ ({monitor['left']}, {monitor['top']})]"
        )

        prompt = (
            f"You are Agent Nexus One (AGN#1), a concise study and practice-quiz assistant. "
            f"Active window: '{title}' ({process_name}).\n\n"
            "Rules:\n"
            "1. A bright red circle/dot on the screenshot marks the user's cursor. "
            "Read the ENTIRE question block (including any code snippet, table, or answer choices) "
            "surrounding or closest to that red marker — do not ignore lines above or below the dot.\n"
            "2. Put a short label of the question in app_detected.\n"
            "3. Put the exact direct answer in activity_summary (for MCQs, include both letter and text; "
            "for fill-in-the-blanks or code output, give the exact value).\n"
            "4. Put a clear, concise explanation of why it's correct in suggestion.\n"
            "5. If the question requires math or code tracing, verify every step before answering. "
            "If part of the question is cut off or unreadable, say so instead of guessing."
        )

        result = call_gemini_with_fallback(client, model, image_bytes, prompt)
        signals.show_suggestion.emit(
            result.app_detected,
            result.activity_summary,
            result.suggestion,
            monitor,
        )

        print("--- AGN#1 Answer ---")
        print(f"Question:    {result.app_detected}")
        print(f"Answer:      {result.activity_summary}")
        print(f"Explanation: {result.suggestion}")
    except Exception as exc:
        print(f"[AGN#1] Error: {exc}")
        signals.show_error.emit(str(exc), monitor)
    finally:
        _busy_lock.release()


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    overlay = NexusOverlay()
    overlay.badge_label.setText("AGN#1")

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
        print("\n[AGN#1] Shutting down...")
        signals.quit_requested.emit()

    listener = keyboard.GlobalHotKeys(
        {
            HOTKEY_ANALYZE: on_analyze,
            HOTKEY_QUIT: on_quit,
        }
    )
    listener.start()

    print("Agent Nexus One (AGN#1) is listening!")
    print("  • Press Ctrl + Shift + X anywhere to answer the question near your cursor")
    print("  • Press Ctrl + Alt + X to quit\n")

    exit_code = app.exec()
    listener.stop()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()