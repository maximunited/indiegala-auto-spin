#!/usr/bin/env python3
"""
IndieGala Auto-Spin Bot
Automatically logs in and spins the daily Wheel of Fortune
Uses stealth techniques to avoid CAPTCHA detection
"""

import json
import os
import platform
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

# Ensure UTF-8 output on Windows terminals (handles emoji in print statements)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
import undetected_chromedriver as uc
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# Try to load .env file if it exists
try:
    from dotenv import load_dotenv

    env_path = Path(__file__).parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
except ImportError:
    pass  # python-dotenv not installed, will use environment variables

# Exit codes for schedulers / Docker / monitoring
EXIT_OK = 0  # spun successfully, or already spun today
EXIT_ERROR = 1  # hard failure (login, missing UI, crash)
EXIT_NEEDS_HUMAN = 2  # CAPTCHA / interactive setup required


def get_session_dir() -> Path:
    """Chrome profile + prize log directory. Override with INDIEGALA_SESSION_DIR."""
    override = os.getenv("INDIEGALA_SESSION_DIR")
    if override:
        return Path(override)
    return Path.home() / ".indiegala-session"


def _read_windows_product_version(exe: str) -> str | None:
    """Read ProductVersion from a PE file via Win32 version APIs."""
    try:
        from ctypes import (
            POINTER,
            byref,
            c_void_p,
            cast,
            create_string_buffer,
            windll,
            wintypes,
            wstring_at,
        )
    except ImportError:
        return None

    size = windll.version.GetFileVersionInfoSizeW(exe, None)
    if not size:
        return None
    buf = create_string_buffer(size)
    if not windll.version.GetFileVersionInfoW(exe, 0, size, buf):
        return None

    length = wintypes.UINT()
    ptr = c_void_p()
    if not windll.version.VerQueryValueW(
        buf, r"\VarFileInfo\Translation", byref(ptr), byref(length)
    ):
        return None
    lang, codepage = cast(ptr, POINTER(wintypes.WORD * 2)).contents
    key = rf"\StringFileInfo\{lang:04x}{codepage:04x}\ProductVersion"
    if not windll.version.VerQueryValueW(buf, key, byref(ptr), byref(length)):
        return None
    return wstring_at(ptr)


def _read_chrome_version_string(exe: str) -> str | None:
    """Best-effort Chrome version string for the given executable."""
    if sys.platform == "win32":
        ver = _read_windows_product_version(exe)
        if ver:
            return ver
    try:
        completed = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # e.g. "Google Chrome 154.0.8037.98"
    for token in (completed.stdout or "").split():
        if token[0:1].isdigit() and "." in token:
            return token
    return None


def get_chrome_major_version() -> int | None:
    """Return installed Chrome major version, or None if detection fails.

    undetected-chromedriver defaults to the latest Stable ChromeDriver. That
    breaks when the local browser lags (common mid-update). Callers should pass
    the result as version_main to uc.Chrome().
    """
    exe = uc.find_chrome_executable()
    if not exe:
        return None
    version = _read_chrome_version_string(exe)
    if not version:
        return None
    try:
        return int(version.split(".")[0])
    except (ValueError, IndexError):
        return None


def reset_session_dir(session_dir: Path | None = None) -> bool:
    """Delete the Chrome session directory. Returns True if it existed and was removed.

    No confirmation prompt. Prints only if deletion fails.
    """
    path = get_session_dir() if session_dir is None else session_dir
    if not path.exists():
        return False
    try:
        shutil.rmtree(path)
    except OSError as e:
        print(f"ERROR: could not delete session dir ({path}): {e}")
        return False
    return True


def _display_width(text: str) -> int:
    """Terminal column width (emoji/CJK ≈ 2 cols; ignores ZWJ/variation selectors)."""
    width = 0
    for ch in text:
        o = ord(ch)
        if o in (0x200D,) or 0xFE00 <= o <= 0xFE0F:
            continue
        if o > 0x1100 and (
            o <= 0x115F
            or 0x2600 <= o <= 0x27BF
            or 0x2E80 <= o <= 0xA4CF
            or 0xAC00 <= o <= 0xD7A3
            or 0xF900 <= o <= 0xFAFF
            or 0xFE10 <= o <= 0xFE6F
            or 0xFF00 <= o <= 0xFF60
            or 0xFFE0 <= o <= 0xFFE6
            or 0x1F300 <= o <= 0x1FAFF
        ):
            width += 2
        else:
            width += 1
    return width


def _wrap_display(text: str, max_width: int) -> list[str]:
    """Word-wrap using display width so emoji don't break the box."""
    if _display_width(text) <= max_width:
        return [text]
    words = text.split()
    if not words:
        return [text]
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        if _display_width(candidate) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        # Hard-split an oversized single token
        while _display_width(word) > max_width:
            acc = ""
            for ch in word:
                trial = acc + ch
                if _display_width(trial) > max_width and acc:
                    lines.append(acc)
                    acc = ch
                else:
                    acc = trial
            word = acc
            break
        current = word
    if current:
        lines.append(current)
    return lines


_BANNER_PROMO_HINTS = (
    "feeling lucky",
    "wheel of fortune",
    "don't miss",
    "come back daily",
    "limited-time",
    "logged-in user",
    "here's what you could",
    "guaranteed win",
    "total rewards across",
    "won't be around forever",
)


def print_banner(title: str, body: str | None = None, width: int = 56) -> None:
    """Print a Unicode box so the spin outcome stands out in the console."""
    body_lines: list[str] = []
    if body:
        for ln in body.strip().splitlines():
            text = ln.strip()
            if not text:
                # Blank line usually separates prize text from page promo copy
                break
            low = text.lower()
            if any(hint in low for hint in _BANNER_PROMO_HINTS):
                break
            if len(text) > 120:
                break
            body_lines.append(text)

    content_width = max(width - 4, 20)
    text_width = content_width - 2  # leading/trailing pad spaces inside content

    def _row(text: str) -> str:
        pad = content_width - _display_width(text) - 2
        pad = max(pad, 0)
        return f"║  {text}{' ' * pad}║"

    top = "╔" + "═" * content_width + "╗"
    mid = "╠" + "═" * content_width + "╣"
    bot = "╚" + "═" * content_width + "╝"

    print()
    print(top)
    for part in _wrap_display(title.strip(), text_width):
        print(_row(part))
    if body_lines:
        print(mid)
        for ln in body_lines:
            for part in _wrap_display(ln, text_width):
                print(_row(part))
    print(bot)
    print()


def _normalize_prize_label(text: str) -> str:
    """Collapse whitespace for comparing wheel-slot labels to the won prize."""
    return " ".join(text.split()).casefold()


def print_spin_summary(prize: str | None, options: list[str] | None = None) -> None:
    """Print all wheel options (winner marked) plus a YOU WON / status banner."""
    opts = [o.strip() for o in (options or []) if o and o.strip()]
    won_key = _normalize_prize_label(prize) if prize else ""

    if opts:
        print()
        print(f"Wheel options ({len(opts)}):")
        for opt in opts:
            mark = "★" if won_key and _normalize_prize_label(opt) == won_key else "·"
            print(f"  {mark} {opt}")

    if prize:
        print_banner("YOU WON", prize)
    else:
        print_banner(
            "WHEEL SPUN",
            "Could not read prize text — see debug_result.png",
        )


def log_prize(status: str, result: str | None = None, debug: bool = False) -> None:
    """Append one JSONL record to <session>/prizes.jsonl.

    Never raises — logging must not flip a successful spin into EXIT_ERROR.
    """
    session_dir = get_session_dir()
    path = session_dir / "prizes.jsonl"
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "date": datetime.now().astimezone().date().isoformat(),
        "status": status,
        "result": result,
    }
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"WARNING: could not write prize log ({path}): {e}")
        return
    if debug:
        print(f"Logged prize to {path}: {record}")


def _windows_toast(title: str, message: str) -> bool:
    """Show a balloon tip via PowerShell. Returns True if the process started."""
    # Escape for single-quoted PowerShell strings
    safe_title = title.replace("'", "''")
    safe_msg = message.replace("'", "''")[:200]
    script = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = [System.Drawing.SystemIcons]::Warning
$n.Visible = $true
$n.BalloonTipTitle = '{safe_title}'
$n.BalloonTipText = '{safe_msg}'
$n.ShowBalloonTip(8000)
Start-Sleep -Seconds 9
$n.Dispose()
"""
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def notify_failure(message: str, exit_code: int, debug: bool = False) -> None:
    """Notify on failure: optional webhook, plus Windows toast on win32."""
    title = f"IndieGala Auto-Spin failed (exit {exit_code})"
    body = message.strip() or title

    webhook = os.getenv("NOTIFY_WEBHOOK", "").strip()
    if webhook:
        # Discord-compatible payload; other webhooks often accept {"text": ...}
        payload = json.dumps(
            {"content": f"**{title}**\n{body}", "text": f"{title}\n{body}"}
        ).encode("utf-8")
        req = urllib.request.Request(
            webhook,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "indiegala-auto-spin",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if debug:
                    print(f"Webhook notified: HTTP {resp.status}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"WARNING: webhook notify failed: {e}")

    if platform.system() == "Windows":
        if _windows_toast(title, body):
            if debug:
                print("Windows toast notification sent")
        elif debug:
            print("Windows toast notification unavailable")


def random_delay(min_sec=0.5, max_sec=2.0):
    time.sleep(random.uniform(min_sec, max_sec))


# Set an input's value the way a framework-aware page expects: native setter
# plus input/change events, so listeners see it as user input.
_SET_INPUT_VALUE_JS = """
const [el, value] = arguments;
const proto = Object.getPrototypeOf(el);
Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
"""


def human_type(element, text, debug=False):
    """Type text with short per-keystroke delays to appear human without wasting time.

    On Windows, ChromeDriver maps characters through the active OS keyboard
    layout, so a non-English layout (e.g. Hebrew) turns '.' into 'ץ'. After
    typing, verify the field and set the exact value via JS if it came out wrong.
    """
    for char in text:
        element.send_keys(char)
        time.sleep(random.uniform(0.01, 0.03))
    if text and element.get_property("value") != text:
        # Never print the value: this also handles the password field.
        print("Typed text didn't match (keyboard layout?) - setting field directly")
        element.parent.execute_script(_SET_INPUT_VALUE_JS, element, text)
    if debug:
        print("Filled field")


CAPTCHA_TIMEOUT_SEC = 180
_RECAPTCHA_ANCHOR = 'iframe[src*="recaptcha/api2/anchor"]'


def click_recaptcha_checkbox(driver, debug=False):
    """Tick the visible reCAPTCHA "I'm not a robot" box so the user doesn't have to.

    Returns True if the checkbox was clicked. Google may still show an image
    challenge, which the user solves in the browser window.
    """
    try:
        frames = [f for f in driver.find_elements(By.CSS_SELECTOR, _RECAPTCHA_ANCHOR)]
        frame = next((f for f in frames if f.is_displayed()), None)
        if frame is None:
            return False
        driver.switch_to.frame(frame)
        try:
            WebDriverWait(driver, 5).until(
                EC.element_to_be_clickable((By.ID, "recaptcha-anchor"))
            ).click()
        finally:
            driver.switch_to.default_content()
        if debug:
            print("Clicked reCAPTCHA checkbox")
        return True
    except (TimeoutException, WebDriverException) as e:
        if debug:
            print(f"Could not click reCAPTCHA checkbox: {e}")
        return False


def wait_for_recaptcha_solved(driver, timeout_sec, poll_sec=0.5):
    """Poll until the reCAPTCHA is solved or the login already went through.

    Replaces "press ENTER when done": the script continues the moment the
    checkbox turns green. IndieGala submits the form itself once the CAPTCHA
    passes and navigates away, taking the token textarea with it, so leaving
    /login (or a profile link appearing) also counts as done.
    Returns False on timeout.
    """
    script = (
        "return Array.from(document.querySelectorAll("
        "'textarea[name=\"g-recaptcha-response\"]'))"
        ".some(t => t.value.length > 0)"
        " || !location.pathname.startsWith('/login')"
        " || !!document.querySelector('a[href=\"/profile\"]');"
    )
    for _ in range(int(timeout_sec / poll_sec)):
        try:
            if driver.execute_script(script) is True:
                return True
        except WebDriverException:
            pass
        time.sleep(poll_sec)
    return False


def first_clickable(selectors, debug=False, label="Found element"):
    """WebDriverWait condition: the first selector (in order) with a clickable match.

    Lets one wait cover a list of fallback selectors instead of spending the
    full timeout on each selector that doesn't match.
    """

    def condition(driver):
        for locator in selectors:
            try:
                element = EC.element_to_be_clickable(locator)(driver)
            except (NoSuchElementException, StaleElementReferenceException):
                # No match (yet) for this selector. Anything else (dead session,
                # closed window) must propagate, not read as "no button".
                continue
            if element:
                if debug:
                    print(f"{label} using selector: {locator[1]}")
                return element
        return False

    return condition


# The site's own user-data call; the homepage only builds the wheel popup when
# fortune_wheel_status == "available" (and skips auto-open if the fwhide cookie
# is set). Anything else ("unavailable") means today's spin is used up.
_WHEEL_STATUS_JS = """
const done = arguments[arguments.length - 1];
// Same request the site's getUserData() makes (POST + CSRF from cookie).
const csrf = (document.cookie.match(/(?:^|; )csrftoken=([^;]*)/) || [])[1] || '';
const load = typeof getUserData === 'function'
  ? getUserData()
  : fetch('/ajax/user/get-data', {
      method: 'POST', cache: 'no-cache', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json',
                'X-CSRF-Token': csrf, 'X-CSRFToken': csrf},
    }).then(r => (r.ok ? r.json() : {}));
Promise.resolve(load)
  .then(u => done(u && u.user_is_logged ? (u.fortune_wheel_status || null) : null))
  .catch(() => done(null));
"""


def get_wheel_status(driver):
    """Return IndieGala's fortune_wheel_status ("available", "unavailable", ...)
    for the logged-in user, or None if it couldn't be determined."""
    try:
        driver.set_script_timeout(10)
        status = driver.execute_async_script(_WHEEL_STATUS_JS)
    except WebDriverException:
        return None
    return status if isinstance(status, str) else None


def report_no_spin_button(driver, debug=False):
    """No spin button found: only call it "already spun" with evidence from the site."""
    status = get_wheel_status(driver)
    if status is not None and status != "available":
        print_banner(
            "ALREADY SPUN",
            f"Wheel status is '{status}' — you've already spun today.",
        )
        log_prize("already_spun", None, debug=debug)
        return EXIT_OK
    driver.save_screenshot("debug_no_spin_button.png")
    if status == "available":
        detail = "The wheel is available but no spin button appeared."
    else:
        detail = "No spin button found and the wheel status couldn't be read."
    print_banner(
        "SPIN NOT CONFIRMED",
        f"{detail} Screenshot saved to debug_no_spin_button.png",
    )
    log_prize("no_button", None, debug=debug)
    return EXIT_ERROR


def _pid_alive(pid):
    """True if a process with this pid is still running (no psutil needed)."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        # Chrome is our child (use_subprocess=True): an exited-but-unreaped child
        # still answers kill(pid, 0), so reap it first.
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass  # not our child; fall back to the signal probe
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def close_browser_gracefully(driver, timeout_sec=10, debug=False):
    """Close every window and let Chrome exit on its own before driver.quit().

    undetected_chromedriver's quit() hard-kills the browser (TerminateProcess on
    Windows), so cookies Chrome hasn't flushed to disk yet are lost. Chrome only
    flushes about every 30s, so a fast login run never saved its session and the
    next headless run hit the CAPTCHA again. A normal shutdown flushes them.
    """
    pid = getattr(driver, "browser_pid", None)
    try:
        # CDP Browser.close = normal Chrome shutdown (flushes cookies, ~0.3s).
        # The connection drops as Chrome exits, so an error here is expected.
        driver.execute_cdp_cmd("Browser.close", {})
    except WebDriverException:
        pass
    except Exception:  # noqa: BLE001 — fall back to closing windows
        # Runs from a finally: block, so it must never raise (a urllib3
        # connection error here would replace the run's real exit code).
        try:
            for handle in list(driver.window_handles):
                driver.switch_to.window(handle)
                driver.close()
        except Exception:  # noqa: BLE001, S110 — best-effort cleanup
            pass
    if not isinstance(pid, int):
        return
    for _ in range(int(timeout_sec / 0.2)):
        if not _pid_alive(pid):
            if debug:
                print("Browser closed cleanly (session saved)")
            return
        time.sleep(0.2)
    if debug:
        print("Browser did not exit in time; forcing quit")


INDIEGALA_HOSTS = {"www.indiegala.com", "indiegala.com"}


def has_profile_link(driver, timeout=5.0, interval=0.25):
    """Poll for the logged-in header's profile link for up to ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            driver.find_element(By.CSS_SELECTOR, 'a[href="/profile"]')
            return True
        except NoSuchElementException:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def is_first_run(user_data_dir):
    """Return True if no Chrome session cookies exist yet (never logged in).
    Chrome 96+ stores cookies in Default/Network/Cookies, not Default/Cookies."""
    network_cookies = user_data_dir / "Default" / "Network" / "Cookies"
    legacy_cookies = user_data_dir / "Default" / "Cookies"
    return not network_cookies.exists() and not legacy_cookies.exists()


def try_dismiss(driver, selectors, timeout=1.5, debug=False, label="popup"):
    """
    Try each selector in order; click the first visible match within timeout.
    Returns True if dismissed, False if nothing found.
    Short timeout means we don't stall when the popup simply isn't there.
    """
    for selector_type, selector_value in selectors:
        try:
            el = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable((selector_type, selector_value))
            )
            driver.execute_script("arguments[0].click();", el)
            if debug:
                print(f"Dismissed {label} via: {selector_value}")
            return True
        except TimeoutException:
            continue
    if debug:
        print(f"No {label} found")
    return False


def _is_prize_catalog(text: str) -> bool:
    """True if text looks like the full wheel UI / promo, not a single prize."""
    if not text:
        return False
    low = text.lower()
    if any(
        hint in low
        for hint in (
            "feeling lucky",
            "wheel of fortune",
            "logged-in user",
            "here's what you could",
            "guaranteed win",
            "won't be around forever",
        )
    ):
        return True
    markers = ("galasilver", "galacredit", "steam key", "coupon")
    if sum(1 for m in markers if m in low) >= 3:
        return True
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return len(lines) > 6


def _read_indiegala_prize(driver) -> str | None:
    """Read the filled prize from IndieGala's .fortune-wheel-results (may be hidden).

    On spin click the site sets h4 span:last-child to
    `${label_short} ${label}` immediately, then reveals the overlay after the
    animation. Use textContent so we can read it before it becomes visible.
    """
    try:
        text = driver.execute_script(
            """
            const results = document.querySelector('.fortune-wheel-results');
            if (!results) return null;
            const prize = results.querySelector('h4 span:last-child');
            const label = (prize && prize.textContent || '').trim();
            if (label && label.toLowerCase() !== 'you win:') return label;
            const detail = results.querySelector('p');
            const body = (detail && (detail.innerText || detail.textContent) || '')
                .trim();
            return body || null;
            """
        )
    except WebDriverException:
        return None
    if not text or not isinstance(text, str):
        return None
    text = text.strip()
    if len(text) < 2 or _is_prize_catalog(text):
        return None
    return text


def _read_wheel_options(driver) -> list[str]:
    """Snapshot labels from ul.fortune-wheel li before the wheel DOM is removed."""
    try:
        raw = driver.execute_script(
            """
            const items = document.querySelectorAll('ul.fortune-wheel > li');
            if (!items || !items.length) return [];
            return Array.from(items).map((li) => {
                const text = (li.innerText || li.textContent || '')
                    .replace(/\\s+/g, ' ')
                    .trim();
                return text;
            }).filter(Boolean);
            """
        )
    except WebDriverException:
        return []
    if not isinstance(raw, list):
        return []
    options: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            options.append(" ".join(item.split()))
    return options


def _wait_for_result(driver, timeout=15, debug=False):
    """
    Poll until a prize/result element appears after the wheel spin.
    Returns the prize text, or None if nothing readable was found within timeout.

    Strategy:
    1. Prefer IndieGala `.fortune-wheel-results` (textContent, works while hidden).
    2. Poll specific CSS selectors — reject full-wheel catalog scrapes.
    3. Fall back to visible modal/dialog text (with the same rejection).
    """
    # Prefer IndieGala's real result node. Avoid `[class*="prize"]` — it matches
    # the outer `.popup-time-prize` and returns the entire wheel UI.
    result_selectors = [
        ".fortune-wheel-results h4 span:last-child",
        ".fortune-wheel-results p",
        ".fortune-wheel-results",
        ".wheel-result",
        ".wheel-prize",
        ".spin-result",
        ".spin-prize",
        ".fortune-result",
        ".fortune-prize",
        ".daily-prize",
        # SweetAlert2
        ".swal2-title",
        ".swal2-html-container",
        ".swal2-content",
        # Bootstrap modal
        ".modal.show .modal-title",
        ".modal.show .modal-body",
        ".modal.fade.show h2",
        ".modal.fade.show h3",
        ".modal.fade.show p",
        # Generic dialog/overlay
        '[role="dialog"] h2',
        '[role="dialog"] h3',
        '[role="dialog"] p',
        '[role="alertdialog"]',
        ".popup-content h2",
        ".popup-content h3",
        ".overlay-content h2",
        ".alert-success",
        ".toast-success",
    ]

    deadline = time.time() + timeout
    while time.time() < deadline:
        prize = _read_indiegala_prize(driver)
        if prize:
            if debug:
                print(f"Result from .fortune-wheel-results: {prize}")
            return prize

        for sel in result_selectors:
            try:
                el = driver.find_element(By.CSS_SELECTOR, sel)
                # Prefer textContent: IndieGala fills the prize before the
                # results overlay becomes visible.
                raw = el.get_attribute("textContent")
                if not isinstance(raw, str) or not raw.strip():
                    raw = el.text if isinstance(getattr(el, "text", None), str) else ""
                text = raw.strip()
                if text and len(text) > 1 and not _is_prize_catalog(text):
                    if "you win:" in text.lower() and "\n" not in text:
                        # Outer h4 may include the "You win:" label — drop it
                        text = text.split(":", 1)[-1].strip()
                    if text and len(text) > 1 and not _is_prize_catalog(text):
                        if debug:
                            print(f"Result found via selector '{sel}': {text}")
                        return text
            except NoSuchElementException:
                continue
            except WebDriverException:
                continue
        time.sleep(0.5)

    # Fallback: scrape text from any visible modal/dialog that appeared
    for container_sel in [
        ".fortune-wheel-results",
        ".modal.show",
        '[role="dialog"]',
        ".swal2-popup",
    ]:
        try:
            container = driver.find_element(By.CSS_SELECTOR, container_sel)
            raw = container.get_attribute("textContent")
            if not isinstance(raw, str) or not raw.strip():
                raw = (
                    container.text
                    if isinstance(getattr(container, "text", None), str)
                    else ""
                )
            text = raw.strip()
            if text and not _is_prize_catalog(text):
                if debug:
                    print(f"Result scraped from container '{container_sel}'")
                return text
        except NoSuchElementException:
            continue
        except WebDriverException:
            continue

    return None


def spin_wheel(headless=True, debug=False):
    """
    Login to IndieGala and spin the daily wheel.

    Returns:
        EXIT_OK, EXIT_ERROR, or EXIT_NEEDS_HUMAN
    """
    # Get credentials from environment variables
    email = os.getenv("INDIEGALA_EMAIL")
    password = os.getenv("INDIEGALA_PASSWORD")

    if not email or not password:
        print(
            "ERROR: Please set INDIEGALA_EMAIL and INDIEGALA_PASSWORD environment variables"
        )
        return EXIT_ERROR

    # Path to store persistent browser session
    user_data_dir = get_session_dir()
    user_data_dir.mkdir(parents=True, exist_ok=True)
    # No cookies yet → certainly logged out; go straight to /login (saves a page load).
    fresh_session = is_first_run(user_data_dir)

    # Configure undetected Chrome options
    options = uc.ChromeOptions()
    options.add_argument(f"--user-data-dir={user_data_dir}")

    # Additional stealth arguments
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-setuid-sandbox")

    if headless:
        options.add_argument("--headless=new")

    # Initialize undetected chromedriver, pinned to the installed Chrome major
    # so we don't download a newer ChromeDriver during a mid-update lag.
    version_main = get_chrome_major_version()
    if debug:
        print("Initializing stealth browser...")
        if version_main is not None:
            print(f"Pinning ChromeDriver to Chrome major {version_main}")

    try:
        chrome_kwargs = {"options": options, "use_subprocess": True}
        if version_main is not None:
            chrome_kwargs["version_main"] = version_main
        driver = uc.Chrome(**chrome_kwargs)
    except Exception as e:  # noqa: BLE001 — driver startup is a hard failure boundary
        print(f"ERROR: failed to start Chrome: {e}")
        return EXIT_ERROR

    # Set realistic viewport
    driver.set_window_size(1920, 1080)

    try:
        # Navigate to IndieGala homepage first (more natural). A fresh profile has
        # no session to check, so skip straight to the login page.
        if not fresh_session:
            if debug:
                print("Navigating to IndieGala...")
            driver.get("https://www.indiegala.com/")
            random_delay(1, 2)  # Human-like delay

        # Check if we're already logged in. The header renders after page load,
        # so poll briefly rather than checking once (a single early check missed
        # a valid session and sent us to /login).
        # A fresh profile hasn't loaded a page, so one instant check is enough.
        logged_in = has_profile_link(driver, timeout=0 if fresh_session else 5)
        if logged_in and debug:
            print("Already logged in!")

        if not logged_in:
            if debug:
                print("Not logged in, attempting login...")

            try:
                # Navigate directly to login page
                if debug:
                    print("Navigating to login page...")
                driver.get("https://www.indiegala.com/login")
                random_delay(0.5, 1)

                # A valid session is redirected away from /login (e.g. to /library).
                # Only trust that if we're still on IndieGala and the logged-in
                # header shows up; anything else falls through to the login form.
                url = driver.current_url
                if (
                    "/login" not in url
                    and urlparse(url).hostname in INDIEGALA_HOSTS
                    and has_profile_link(driver, timeout=5)
                ):
                    logged_in = True
                    if debug:
                        print(f"Login page redirected to {url} - already logged in")

            except Exception as e:  # noqa: BLE001 — login boundary; screenshot and return
                driver.save_screenshot("debug_exception.png")
                print(f"ERROR during login: {e}")
                print("Screenshot saved to debug_exception.png")
                return EXIT_ERROR

        if not logged_in:
            try:
                # Dismiss any popups quickly; only sleep if something was actually dismissed
                cookie_dismissed = try_dismiss(
                    driver,
                    [
                        (By.XPATH, "//button[contains(text(), 'I agree')]"),
                        (By.XPATH, "//button[contains(text(), 'Accept')]"),
                    ],
                    timeout=2,
                    debug=debug,
                    label="cookie popup",
                )
                if cookie_dismissed:
                    random_delay(0.3, 0.6)

                notif_dismissed = try_dismiss(
                    driver,
                    [
                        (
                            By.XPATH,
                            "//button[contains(@class, 'close') or @aria-label='Close']",
                        ),
                        (By.CSS_SELECTOR, "button.close"),
                        (By.XPATH, "//button[text()='×']"),
                        (By.XPATH, '//button[contains(text(), "Don\'t allow")]'),
                        (
                            By.XPATH,
                            "//*[contains(text(), 'Subscribe to IndieGala')]/ancestor::div[1]//button",
                        ),
                    ],
                    timeout=1,
                    debug=debug,
                    label="notification popup",
                )
                if notif_dismissed:
                    random_delay(0.3, 0.6)

                # Wait for login form to appear
                wait = WebDriverWait(driver, 10)
                if debug:
                    print("Waiting for login form...")

                # Make sure we're on the LOGIN tab, not REGISTER
                try:
                    login_tab = driver.find_element(
                        By.XPATH, "//a[contains(text(), 'LOGIN') or @href='#login']"
                    )
                    # The XPath also matches hidden nav links; only click a visible tab.
                    if login_tab.is_displayed():
                        driver.execute_script("arguments[0].click();", login_tab)
                        if debug:
                            print("Clicked LOGIN tab")
                        random_delay(0.2, 0.4)
                except NoSuchElementException:
                    if debug:
                        print("LOGIN tab not found or already selected")

                # Find all input fields to debug
                if debug:
                    all_inputs = driver.find_elements(By.TAG_NAME, "input")
                    print(f"Found {len(all_inputs)} input fields")
                    for idx, inp in enumerate(all_inputs[:10]):  # Show first 10
                        visible = inp.is_displayed()
                        print(
                            f"  Input {idx}: type={inp.get_attribute('type')}, name={inp.get_attribute('name')}, id={inp.get_attribute('id')}, class={inp.get_attribute('class')}, visible={visible}"
                        )

                # Try multiple selectors for the email field - specifically for login form
                email_selectors = [
                    (By.CSS_SELECTOR, "input.login-form-email"),
                    (By.CSS_SELECTOR, ".login-form-login-email"),
                    (By.CSS_SELECTOR, "input.login-form-login-email"),
                    (By.CSS_SELECTOR, '#login input[type="text"]'),
                    (By.CSS_SELECTOR, '.tab-pane.active input[type="text"]'),
                    (By.CSS_SELECTOR, 'input[type="text"]'),
                    (By.CSS_SELECTOR, 'input[placeholder*="mail" i]'),
                    (By.CSS_SELECTOR, 'input[placeholder*="username" i]'),
                    (By.NAME, "login_email"),
                    (By.NAME, "email"),
                    (By.NAME, "username"),
                    (By.ID, "login_email"),
                    (By.ID, "email"),
                    (By.CSS_SELECTOR, 'input[type="email"]'),
                ]

                # Poll all selectors together in one wait. Waiting on each selector in
                # turn cost the full timeout per miss (10s each) before the right one.
                def _first_visible_email(drv):
                    for selector_type, selector_value in email_selectors:
                        try:
                            element = drv.find_element(selector_type, selector_value)
                        except NoSuchElementException:
                            continue
                        if element.is_displayed():
                            if debug:
                                print(
                                    f"Found visible email field with selector: {selector_value}"
                                )
                            return element
                    return False

                try:
                    email_input = wait.until(_first_visible_email)
                except TimeoutException:
                    email_input = None

                if not email_input:
                    driver.save_screenshot("debug_no_email_field.png")
                    print(
                        "ERROR: Could not find email field. Screenshot saved to debug_no_email_field.png"
                    )
                    return EXIT_ERROR

                # Find password field - specifically for login form
                password_selectors = [
                    (By.CSS_SELECTOR, "input.login-form-password"),
                    (By.CSS_SELECTOR, ".login-form-login-password"),
                    (By.CSS_SELECTOR, "input.login-form-login-password"),
                    (By.CSS_SELECTOR, '#login input[type="password"]'),
                    (By.CSS_SELECTOR, '.tab-pane.active input[type="password"]'),
                    (By.CSS_SELECTOR, 'input[type="password"]'),
                    (By.NAME, "login_password"),
                    (By.NAME, "password"),
                    (By.ID, "login_password"),
                    (By.ID, "password"),
                ]

                password_input = None
                for selector_type, selector_value in password_selectors:
                    try:
                        element = driver.find_element(selector_type, selector_value)
                        if element.is_displayed():
                            password_input = element
                            if debug:
                                print(
                                    f"Found visible password field with selector: {selector_value}"
                                )
                            break
                        elif debug:
                            print(f"Found but not visible: {selector_value}")
                    except NoSuchElementException:
                        continue

                if not password_input:
                    driver.save_screenshot("debug_no_password_field.png")
                    print(
                        "ERROR: Could not find password field. Screenshot saved to debug_no_password_field.png"
                    )
                    return EXIT_ERROR

                if debug:
                    print("Filling in credentials...")

                email_input.click()
                human_type(email_input, email, debug)
                random_delay(0.1, 0.2)

                password_input.click()
                human_type(password_input, password, debug)
                random_delay(0.1, 0.2)

                if debug:
                    print("Checking for CAPTCHA...")

                try:
                    recaptcha = driver.find_element(
                        By.CSS_SELECTOR, '.g-recaptcha, iframe[src*="recaptcha"]'
                    )
                    # The page carries several widgets (login, register, reset);
                    # the first DOM match may be a hidden one, so also check
                    # every anchor frame for a visible one.
                    if recaptcha.is_displayed() or any(
                        f.is_displayed()
                        for f in driver.find_elements(
                            By.CSS_SELECTOR, _RECAPTCHA_ANCHOR
                        )
                    ):
                        if headless:
                            driver.save_screenshot("debug_captcha_headless.png")
                            session = get_session_dir()
                            print("ERROR: CAPTCHA required but running headless.")
                            print(f"Session dir: {session}")
                            print(
                                "Delete that directory and run again, or re-run with "
                                "--reset-session — it will open visibly for first-time setup."
                            )
                            return EXIT_NEEDS_HUMAN
                        print("\n" + "=" * 70)
                        print(
                            "CAPTCHA DETECTED - Please solve it in the browser window!"
                        )
                        print("=" * 70)
                        click_recaptcha_checkbox(driver, debug)
                        print(
                            "Ticked 'I'm not a robot'. If an image challenge appears, "
                            "solve it; the script continues automatically."
                        )
                        print("=" * 70)
                        if wait_for_recaptcha_solved(driver, CAPTCHA_TIMEOUT_SEC):
                            if debug:
                                print("CAPTCHA solved")
                        else:
                            print(
                                f"CAPTCHA not solved within {CAPTCHA_TIMEOUT_SEC}s; "
                                "trying to submit anyway."
                            )
                        if debug:
                            print("Continuing after CAPTCHA...")
                except NoSuchElementException:
                    if debug:
                        print("No CAPTCHA detected")

                # The CAPTCHA solve (or the user clicking LOGIN) may have already
                # submitted the form; if so there's no submit button left to click.
                already_logged_in = False
                try:
                    driver.find_element(By.CSS_SELECTOR, 'a[href="/profile"]')
                    already_logged_in = True
                    if debug:
                        print("Already logged in after CAPTCHA - skipping submit")
                except NoSuchElementException:
                    pass

                if not already_logged_in:
                    # Find and click submit button
                    submit_selectors = [
                        (By.CSS_SELECTOR, ".login-form-submit-btn"),
                        (By.CSS_SELECTOR, "button.login-form-submit-btn"),
                        (By.CSS_SELECTOR, ".login-btn"),
                        (
                            By.XPATH,
                            "//button[contains(@class, 'login-form-submit-btn')]",
                        ),
                        (By.XPATH, "//button[contains(text(), 'LOGIN')]"),
                        (By.CSS_SELECTOR, 'button[type="submit"]'),
                        (By.XPATH, "//button[@type='submit']"),
                        (By.XPATH, "//input[@type='submit']"),
                    ]

                    submit_btn = None
                    for selector_type, selector_value in submit_selectors:
                        try:
                            element = driver.find_element(selector_type, selector_value)
                            if element.is_displayed():
                                submit_btn = element
                                if debug:
                                    print(
                                        f"Found visible submit button with selector: {selector_value}"
                                    )
                                break
                            elif debug:
                                print(f"Found but not visible: {selector_value}")
                        except NoSuchElementException:
                            continue

                    if not submit_btn:
                        driver.save_screenshot("debug_no_submit_button.png")
                        print(
                            "ERROR: Could not find submit button. Screenshot saved to debug_no_submit_button.png"
                        )
                        return EXIT_ERROR

                    if debug:
                        print("Submitting login form...")

                    # Human delay before clicking submit
                    random_delay(0.5, 1.0)
                    submit_btn.click()

                    # Wait for login to process
                    if debug:
                        print("Waiting for login to complete...")
                    random_delay(3, 5)

                    # Check if there's an error message
                    try:
                        error_msg = driver.find_element(
                            By.CSS_SELECTOR,
                            '.alert-danger, .error-message, [class*="error"]',
                        )
                        if error_msg.is_displayed():
                            print(f"Login error: {error_msg.text}")
                    except NoSuchElementException:
                        pass

                    # Verify login succeeded - wait up to 10 seconds
                    login_wait = WebDriverWait(driver, 10)
                    try:
                        # Try multiple ways to verify login
                        login_success = False

                        # Check if we're redirected away from login page
                        if "/login" not in driver.current_url:
                            login_success = True
                            if debug:
                                print(f"Redirected to: {driver.current_url}")

                        # Check for profile link
                        try:
                            login_wait.until(
                                EC.presence_of_element_located(
                                    (By.CSS_SELECTOR, 'a[href="/profile"]')
                                )
                            )
                            login_success = True
                        except TimeoutException:
                            pass

                        # Check if login form disappeared
                        try:
                            driver.find_element(
                                By.CSS_SELECTOR, ".login-form-submit-btn"
                            )
                            # Still on login page
                            if "/login" in driver.current_url:
                                login_success = False
                        except NoSuchElementException:
                            # Login form gone, probably logged in
                            login_success = True

                        if login_success:
                            if debug:
                                print("Login successful!")
                        else:
                            driver.save_screenshot("debug_login_failed.png")
                            print(
                                "ERROR: Login failed. Check your credentials or solve CAPTCHA. Screenshot saved to debug_login_failed.png"
                            )
                            return EXIT_ERROR

                    except WebDriverException as e:
                        driver.save_screenshot("debug_login_exception.png")
                        print(f"ERROR during login verification: {e}")
                        print("Screenshot saved to debug_login_exception.png")
                        return EXIT_ERROR

            except Exception as e:  # noqa: BLE001 — login boundary; screenshot and return
                driver.save_screenshot("debug_exception.png")
                print(f"ERROR during login: {e}")
                print("Screenshot saved to debug_exception.png")
                return EXIT_ERROR

        # Wait for and handle the Wheel of Fortune popup
        if debug:
            print("Waiting for Wheel of Fortune popup...")

        # Add human delay before looking for wheel
        random_delay(2, 3)

        try:
            # Wait for the spin button to appear (try multiple selectors)
            wait = WebDriverWait(driver, 15)

            # Try to find the spin button - adjust selector as needed
            spin_button = None
            selectors_to_try = [
                (By.XPATH, "//button[contains(text(), 'Spin')]"),
                (By.XPATH, "//*[contains(text(), 'Spin')]"),
                (By.CLASS_NAME, "spin-button"),
                (By.CSS_SELECTOR, ".wheel-spin-btn"),
                (By.CSS_SELECTOR, "button.spin"),
                (By.XPATH, "//div[contains(@class, 'wheel')]//button"),
            ]

            # One wait polling every selector (in priority order). Waiting on each
            # in turn cost 15s per miss, ~90s total when already spun today.
            try:
                spin_button = wait.until(
                    first_clickable(selectors_to_try, debug, "Found spin button")
                )
            except TimeoutException:
                spin_button = None
                if get_wheel_status(driver) == "available":
                    # Spin is due but the popup didn't show (slow render, or the
                    # site's fwhide cookie suppressed auto-open): open it, retry.
                    if debug:
                        print("Wheel available but popup not shown; opening it")
                    try:
                        driver.execute_script(
                            "if (typeof popupTimePrizeOpen === 'function')"
                            " popupTimePrizeOpen();"
                        )
                    except WebDriverException:
                        pass
                    try:
                        spin_button = wait.until(
                            first_clickable(
                                selectors_to_try, debug, "Found spin button"
                            )
                        )
                    except TimeoutException:
                        pass

            if spin_button:
                # Dismiss any popups that might be blocking the spin button
                # Scope selectors to notification popup container to avoid closing the wheel modal
                notification_selectors = [
                    (
                        By.XPATH,
                        "//div[contains(@class, 'sp-prompt-message')]//button[contains(@class, 'close') or @aria-label='Close']",
                    ),
                    (By.CSS_SELECTOR, ".sp-prompt-message button.close"),
                    (
                        By.XPATH,
                        "//div[contains(@class, 'sp-prompt-message')]//button[text()='×']",
                    ),
                ]
                try_dismiss(
                    driver,
                    notification_selectors,
                    timeout=1,
                    debug=debug,
                    label="blocking popup",
                )

                # Re-locate spin button after dismissing popups to avoid stale element reference
                try:
                    spin_button = wait.until(
                        first_clickable(
                            selectors_to_try, debug, "Re-located spin button"
                        )
                    )
                except TimeoutException:
                    spin_button = None

                if not spin_button:
                    print("Could not re-locate spin button after dismissing popups.")
                    return EXIT_ERROR

                random_delay(0.5, 1.5)
                # Snapshot slots before click — the wheel node is removed after spin
                wheel_options = _read_wheel_options(driver)
                if debug:
                    print("Clicking spin button...")
                    if wheel_options:
                        print(f"Wheel options before spin: {wheel_options}")

                # Use JavaScript click to bypass any overlay issues
                try:
                    driver.execute_script("arguments[0].click();", spin_button)
                except WebDriverException:
                    # Fallback to regular click
                    spin_button.click()

                result = _wait_for_result(driver, debug=debug)
                print_spin_summary(result, wheel_options)
                if result:
                    log_prize("won", result, debug=debug)
                else:
                    driver.save_screenshot("debug_result.png")
                    log_prize("spun_unknown", None, debug=debug)
                return EXIT_OK
            else:
                return report_no_spin_button(driver, debug=debug)

        except TimeoutException:
            return report_no_spin_button(driver, debug=debug)

    except Exception as e:  # noqa: BLE001 — CLI boundary; report and exit
        print(f"ERROR: {e}")
        if debug:
            import traceback

            traceback.print_exc()
        return EXIT_ERROR
    finally:
        close_browser_gracefully(driver, debug=debug)
        driver.quit()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns an exit code (also used by tests)."""
    import argparse

    parser = argparse.ArgumentParser(description="IndieGala Auto-Spin Bot")
    parser.add_argument(
        "--visible",
        action="store_true",
        help="Force visible browser (overrides auto-detect)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Force headless browser (overrides auto-detect)",
    )
    parser.add_argument(
        "--debug", action="store_true", help="Enable verbose debug output"
    )
    parser.add_argument(
        "--reset-session",
        action="store_true",
        help="Delete the session dir with no prompt, then continue (first-run visible login)",
    )

    args = parser.parse_args(argv)

    # Auto-detect: first run (no saved session) → visible so user can solve CAPTCHA.
    # Explicit --visible / --headless always wins.
    session_dir = get_session_dir()
    if args.reset_session:
        reset_session_dir(session_dir)
    first = is_first_run(session_dir)
    if args.visible:
        headless = False
    elif args.headless:
        headless = True
    else:
        headless = not first
        if first:
            print(
                "First run detected — opening browser visibly for login/CAPTCHA setup."
            )
            print("Future runs will be fully headless and automated.")

    code = spin_wheel(headless=headless, debug=args.debug)
    if code != EXIT_OK:
        notify_failure(
            f"spin_wheel exited with code {code}. Check console / debug_*.png.",
            code,
            debug=args.debug,
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
