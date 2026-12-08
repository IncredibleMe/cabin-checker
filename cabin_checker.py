"""
Ελέγχει κάθε 20 λεπτά αν έγινε διαθέσιμη κάποια 2-κλινη καμπίνα
στη Hellenic Seaways και ειδοποιεί (Mac + email) μόνο όταν βρεθεί κάτι.

Εκτέλεση:   .venv/bin/python cabin_checker.py           (συνεχώς, κάθε 20')
            .venv/bin/python cabin_checker.py --once    (ένας έλεγχος και τέλος,
                                                         για online/cron εκτέλεση)
Διακοπή:    Ctrl+C

Email (Gmail): όρισε τις μεταβλητές περιβάλλοντος
    SMTP_USER      = η διεύθυνση Gmail που στέλνει
    SMTP_PASSWORD  = App Password 16 χαρακτήρων (όχι ο κανονικός κωδικός)
    EMAIL_TO       = σε ποιον πάει (προαιρετικό, default = SMTP_USER)
                     για πολλούς παραλήπτες: χωρισμένοι με κόμμα
Αν δεν οριστούν, απλώς δεν στέλνεται email.

Για να προσθέσεις κι άλλο ταξίδι, βάλε το link του στη λίστα URLS.
"""

import base64
import json
import os
import re
import shutil
import smtplib
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path
from datetime import datetime
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

URLS = [
    "https://www.hellenicseaways.gr/el-gr/booking?br=_RWTx4U6tiFdPHXbr8yZgNGRe_JBOERGNTQ2NDJFNDBEMjFE"
    "fDJ8MXwxfFRydWV8R1I6S0FSfEdSOlBJUnwyMDI2MTIxN3xHUjpQSVJ8R1I6S0FSfDIwMjcwMTA1",
    "https://www.hellenicseaways.gr/el-gr/booking?br=djJKkUSHorDISscbK0z_6yBhEMBBOERGNTQ2NzUzMUMxQjQz"
    "fDJ8MXwxfFRydWV8R1I6S0FSfEdSOlBJUnwyMDI2MTIyMHxHUjpQSVJ8R1I6S0FSfDIwMjcwMTA1",
    # "https://www.hellenicseaways.gr/el-gr/booking?br=...",   <- επόμενο ταξίδι εδώ
]
INTERVAL_SECONDS = 20 * 60
TARGET_TYPE = "2 Κλινη"
UNAVAILABLE_TEXT = "Μη Διαθέσιμες"

# True = ειδοποίηση "Έγινε έλεγχος" σε κάθε έλεγχο (για δοκιμή).
# False = ειδοποίηση μόνο όταν βρεθεί διαθέσιμη 2-κλινη.
TEST_MODE = False

# Εδώ κρατιέται τι έχει ήδη ειδοποιηθεί, ώστε στο --once να μη στέλνει
# το ίδιο email σε κάθε εκτέλεση.
STATE_FILE = Path(__file__).with_name("state.json")


def leg_names(url: str) -> list[str]:
    """Βγάζει από το br= του link τα σκέλη, π.χ. 'KAR→PIR 17/12'."""
    try:
        br = parse_qs(urlparse(url).query)["br"][0]
        raw = base64.urlsafe_b64decode(br + "=" * (-len(br) % 4)).decode("latin-1")
        legs = re.findall(r"GR:(\w+)\|GR:(\w+)\|\d{4}(\d{2})(\d{2})", raw)
        return [f"{a}→{b} {d}/{m}" for a, b, m, d in legs]
    except Exception:
        return []


def notify(title: str, message: str, sound: str | None = None) -> None:
    """Native ειδοποίηση macOS μέσω osascript (αγνοείται εκτός Mac)."""
    if not shutil.which("osascript"):
        return
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    if sound:
        script += f' sound name "{sound}"'
    subprocess.run(["osascript", "-e", script], check=False)


def send_email(subject: str, body: str) -> None:
    """Στέλνει email μέσω Gmail SMTP, αν έχουν οριστεί τα στοιχεία."""
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    if not user or not password:
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    recipients = [a.strip() for a in (os.environ.get("EMAIL_TO") or user).split(",") if a.strip()]
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(user, password.replace(" ", ""))
            smtp.send_message(msg)
        print("   Στάλθηκε email.")
    except Exception as e:
        print(f"   Αποτυχία email: {e!r}")


def read_cabins(page, icon_index: int) -> list[dict]:
    """Πατάει το icon-cabin του σκέλους και διαβάζει τις γραμμές του παραθύρου."""
    page.locator("div.icon-cabin:visible").nth(icon_index).click()
    dialog = page.locator(".v-dialog--active .b-booking-available-options")
    dialog.wait_for(state="visible", timeout=15000)

    rows = []
    for li in dialog.locator(".b-booking-available-options__body > ul > li").all():
        rows.append({
            "type": li.locator(".column-1 > span").first.inner_text().strip(),
            "status": li.locator(".column-2").inner_text().strip(),
            "price": li.locator(".column-3").inner_text().strip(),
        })

    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden", timeout=5000)
    return rows


def check(page, url: str) -> dict[str, list[dict]]:
    """Επιστρέφει, ανά σκέλος, τις διαθέσιμες 2-κλινες γραμμές ενός link."""
    names = leg_names(url)
    page.goto(url, wait_until="networkidle", timeout=60000)
    icons = page.locator("div.icon-cabin:visible")
    icons.first.wait_for(state="visible", timeout=30000)

    found = {}
    for i in range(icons.count()):
        leg = names[i] if i < len(names) else f"Σκέλος {i + 1}"
        try:
            rows = read_cabins(page, i)
        except PWTimeout:
            # Αν δεν κλείσει το παράθυρο, ξαναφορτώνουμε για το επόμενο σκέλος
            page.goto(url, wait_until="networkidle", timeout=60000)
            rows = read_cabins(page, i)
        doubles = [r for r in rows if r["type"] == TARGET_TYPE]
        available = [r for r in doubles if UNAVAILABLE_TEXT not in r["status"]]
        print(f"   {leg}: {len(doubles)} 2-κλινες, διαθέσιμες: {len(available)}")
        found[leg] = available
    return found


def run_once(page, previously_available: set[tuple]) -> set[tuple]:
    """Ένας πλήρης έλεγχος όλων των URLS. Επιστρέφει τα τρέχοντα ευρήματα."""
    now = datetime.now().strftime("%H:%M:%S")
    print(f"[{now}] Έλεγχος...")
    current: set[tuple] = set()
    errors = 0
    for url in URLS:
        try:
            found = check(page, url)
            current |= {
                (leg, r["status"], r["price"])
                for leg, rows in found.items() for r in rows
            }
        except Exception as e:
            errors += 1
            print(f"   Σφάλμα: {e!r}")
            # Κράτα τα προηγούμενα ευρήματα αυτού του link, για να μη
            # ξαναειδοποιήσει για τα ίδια στον επόμενο επιτυχή έλεγχο
            names = set(leg_names(url))
            current |= {t for t in previously_available if t[0] in names}

    new = current - previously_available
    if new:
        lines = [f"{leg}: {price} ({status})" for leg, status, price in sorted(new)]
        print("   >>> ΒΡΕΘΗΚΕ ΔΙΑΘΕΣΙΜΗ 2-ΚΛΙΝΗ:\n   " + "\n   ".join(lines))
        notify("🛳 Διαθέσιμη 2-κλινη καμπίνα!", " | ".join(lines), sound="Glass")
        send_email(
            "🛳 Διαθέσιμη 2-κλινη καμπίνα!",
            "\n".join(lines) + "\n\nΚλείσε εδώ:\n" + "\n\n".join(URLS),
        )

    if TEST_MODE:
        msg = f"Έγινε έλεγχος ({now}) – διαθέσιμες 2-κλινες: {len(current)}"
        if errors:
            msg += f", σφάλματα: {errors}"
        notify("Hellenic Seaways", msg)
    return current


def load_state() -> set[tuple]:
    try:
        return {tuple(t) for t in json.loads(STATE_FILE.read_text(encoding="utf-8"))}
    except (FileNotFoundError, ValueError):
        return set()


def save_state(state: set[tuple]) -> None:
    STATE_FILE.write_text(
        json.dumps(sorted(state), ensure_ascii=False, indent=1), encoding="utf-8"
    )


def main() -> None:
    once = "--once" in sys.argv
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(locale="el-GR")

        if once:
            save_state(run_once(page, load_state()))
            return

        print(f"Ξεκινάει ο έλεγχος {len(URLS)} link κάθε {INTERVAL_SECONDS // 60} λεπτά (Ctrl+C για διακοπή)")
        previously_available: set[tuple] = set()
        while True:
            started = time.monotonic()
            previously_available = run_once(page, previously_available)
            elapsed = time.monotonic() - started
            time.sleep(max(0, INTERVAL_SECONDS - elapsed))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nΤέλος.")
