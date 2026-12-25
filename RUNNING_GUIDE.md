# Community Parking System — Manual Developer Run Guide

Complete step-by-step instructions to set up, run, test, and manually walk through the **Community Parking System (CPS)** from scratch on **Windows PowerShell** (with notes for Linux/macOS where applicable).

---

## 1. Prerequisites

- **Python 3.10+** (verified on Python 3.14.3)
- **Git** (optional, for version control / backups)
- **Internet connection** (for Bootstrap 5, Leaflet, Chart.js, Google Fonts, OpenStreetMap tiles, and OSRM road routing; bring a mobile hotspot as backup during exhibitions)
- **MySQL 8+ / XAMPP** *(optional — default backend is local SQLite at `instance/community_parking.db`)*

Check your Python installation:

```powershell
python --version
```

---

## 2. Navigate to the Project Directory

```powershell
cd "C:\Users\navee\Desktop\COMMUNITY PARKING SYSTEM FINAL YEAR"
```

---

## 3. Set Up Virtual Environment & Install Dependencies

Creating a virtual environment is recommended so packages stay isolated:

```powershell
# Create virtual environment (first time only)
python -m venv .venv

# Activate virtual environment (PowerShell)
.\.venv\Scripts\Activate.ps1

# If PowerShell blocks activation, run this once for the current session:
# Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass

# Upgrade pip and install project requirements
python -m pip install --upgrade pip
pip install -r requirements.txt
```

*(If you prefer not to use a virtual environment, skip the `.venv` lines and run `pip install -r requirements.txt` directly.)*

---

## 4. Environment Configuration (`.env`)

The app works **out of the box with SQLite** even without a `.env` file. If you want explicit configuration (or want to switch to MySQL / live SMTP email), copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Key environment variables in `.env`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `FLASK_ENV` | `development` | `development` (shows Demo Mode admin shortcut) or `production` |
| `SECRET_KEY` | dev fallback | Set a strong random key before any production deployment |
| `APP_BASE_URL` | `http://127.0.0.1:5000` | Base URL used inside email receipt links |
| `DB_BACKEND` | `sqlite` | `sqlite` (recommended for local/exhibition) or `mysql` |
| `ALLOW_SQLITE_FALLBACK` | `false` | If `DB_BACKEND=mysql` fails, fail loudly unless set `true` |
| `AUTO_SEED_DEMO` | `false` | Keep `false` so empty databases stay empty after restart |
| `SESSION_COOKIE_SECURE` | `false` | Set `true` only when serving strictly over HTTPS |
| `MAIL_USERNAME` / `MAIL_PASSWORD` | blank | Blank = saves HTML previews locally in `instance/sent_emails/` |

> **Using MySQL instead of SQLite (optional):**
> 1. Set `DB_BACKEND=mysql` and your **actual** `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_HOST`, `MYSQL_PORT`, and `MYSQL_DATABASE` in `.env` (or set `DATABASE_URL`).
> 2. Run `python migrate_db.py` to create/upgrade tables cleanly.
> 3. If credentials are wrong, startup stops with an explicit `RuntimeError` (e.g., `1045 Access denied`) instead of silently switching databases.

---

## 5. Database Setup (Choose One Mode)

### Option A — Clean Start (Create Your Own Users, Spaces & Bookings)
This is the current state of your workspace database:
- Only the existing **Admin** account (`admin@cps.com`) and the default global overtime rule (`₹50 / 30 min`, `CEIL`, `0 min` grace) exist.
- Because `AUTO_SEED_DEMO=false`, restarting `python run.py` will **never** recreate deleted demo records.

If you ever start from a brand-new folder with no `instance/community_parking.db`:
- Run `python run.py` once (tables + default overtime config are created automatically).
- If no admin account exists yet, create one using Python:

```powershell
@'
from app import create_app, db
from app.services.auth_service import register_user
app = create_app('development')
with app.app_context():
    ok, res = register_user(
        name='System Administrator',
        email='admin@cps.com',
        phone='9000000001',
        password='ChangeMe123!',
        role='ADMIN',
        allow_admin=True,
    )
    print(ok, res)
'@ | python -
```

### Option B — Optional Pre-Filled Demo Dataset
To inspect or load sample demo records anytime (with automatic backup + confirmation):

```powershell
# Preview first (read-only)
python exhibition_reset.py --dry-run --mode reset-demo --date 2026-12-26

# Apply after review (preserves your existing admin password hash!)
python exhibition_reset.py --mode reset-demo --date 2026-12-26 --clear-sent-emails --apply
```

*(Alternatively, on a completely empty database, `python seed_data.py` loads baseline sample data.)*

---

## 6. Start the Application

```powershell
python run.py
```

Look for these confirmation lines in the terminal:

```text
[*] Database Backend: SQLITE (sqlite:///...\instance\community_parking.db)
[*] Starting Community Parking System on http://127.0.0.1:5000
```

Open your browser at: **`http://127.0.0.1:5000`**

Stop the server anytime with **`Ctrl + C`**.

> **Note:** On Linux/cloud deployments (as defined in `Procfile`), run with `gunicorn run:app`. On Windows, use `python run.py`.

---

## 7. Manual End-to-End Developer Walkthrough (Fresh DB)

You can keep **Admin**, **Owner**, and **Driver** logged in simultaneously in **separate browser tabs** (the app isolates role sessions per portal prefix `/admin`, `/owner`, `/driver`, and binds `/api/payment/initiate` to the calling role scope).

1. **Admin Login (`/login`)**
   - Log in with `admin@cps.com` (and your admin password; `admin123` if seeded fresh).
   - Visit `/admin/dashboard`, `/admin/overtime-settings` (verify/tune grace period, interval, rate, rounding `CEIL|FLOOR|NEAREST|EXACT`, cap).
2. **Register a Space Owner (`/login?switch=1` → `/register`)**
   - Select **Space Owner**, fill name/email/phone/address/password (optional ID image upload: PNG/JPG/JPEG/WEBP/GIF).
   - Public registration strictly accepts only `DRIVER` or `OWNER` (attempts to send `role=ADMIN` return HTTP `400`).
3. **Approve the Owner (Admin Tab)**
   - Open `/admin/owners?status=PENDING` → click **Approve**.
   - Check `instance/sent_emails/latest_email.html` for the approval email preview.
4. **Add a Parking Space (Owner Tab)**
   - Open `/owner/spaces/add` → enter title, address, locality, GPS coordinates (or click **Detect My Location**), slots, hourly rate, optional daily rate, operating hours, and optional UPI ID / QR.
   - Click **Wall Sign** on `/owner/spaces` (or `/owner/spaces/<id>/print-sign`) to view/print the bay's self-service QR signboard.
5. **Register a Driver (`/login?switch=1` → `/register`)**
   - Select **Driver / User** and create an account.
6. **Search & Emergency Mode (Driver Tab)**
   - Open `/driver/search` (map pins, locality/vehicle filters, explainable statistical availability prediction).
   - Open `/driver/emergency` (Haversine nearest-bay ranking + in-app OSRM road route).
7. **Book 1-Day or Multi-Day Parking (`/driver/book/<space_id>`)**
   - Test **One Day**, **2–7 Days**, or **Custom Dates** (up to 7 non-consecutive dates with different times per date).
   - Verify live availability & consistent slot assignment, then complete checkout (`UPI & QR`, `Card`, `Net Banking`, or `Pay at Gate` for 1-day only).
8. **Approve & Check-In / Check-Out**
   - **Owner approval:** Owner tab → `/owner/bookings` → click **Approve** (or **Approve All** for multi-day groups).
   - **Owner gate scanner:** `/owner/scanner` → scan Driver's QR ticket image or paste `CPS-QR-...` token.
   - **Driver self-service scanner:** `/driver/scanner` → upload QR photo (e.g., `app/static/uploads/sample_space1_qr.png` for Space #1 or downloaded sign) or enter Space ID.
   - Note: Scanning a wall QR with a **`PENDING`** booking does **not** bypass owner approval.
9. **Overtime Detection & Fine Payment**
   - The background scheduler sweeps every 60s automatically (`scheduler_service.py`).
   - Trigger a sweep manually anytime:
     - Via Admin UI: `/admin/overtime-settings` → **Run Expiry & Overtime Sweep Now**
     - Via CLI:
       ```powershell
       $env:FLASK_APP = "run.py"
       flask overtime-sweep
       ```
   - After an expired `ACTIVE` booking exits late (`FINE_PENDING`), open `/driver/bookings` → **Fine Pending** → **Pay Fine** (`/driver/booking/<id>/pay-fine`).
10. **Verify Analytics, Notifications & Audit Logs**
    - Check Owner `/owner/revenue` (Base Revenue, Fines Collected, Total Realized).
    - Check Admin `/admin/analytics` (all 8 booking statuses) and `/admin/audit-logs`.
    - Check role-scoped notification bells in all 3 tabs.

---

## 8. Running Automated Tests

```powershell
# Run full test suite (48 tests, uses isolated in-memory SQLite — does not touch your live DB)
python -m pytest -v

# Run a single test file
python -m pytest tests/test_exhibition_security.py -v
```

*(Automated tests automatically disable demo auto-seeding, the background scheduler, and email preview file writes.)*

---

## 9. Quick Troubleshooting

| Issue | Fix |
| :--- | :--- |
| **`Port 5000 is already in use`** | Close the previous `python run.py` terminal, or run with `$env:PORT=5001; python run.py`. |
| **HTTP `400` CSRF token error** | Refresh the page (`F5`) and submit the form again (happens if a tab stayed open across a server restart). |
| **Phone camera blocked on LAN (`http://192.168.x.x:5000`)** | Browsers require HTTPS or `localhost` for `getUserMedia`. Use laptop webcam on `127.0.0.1`, **"Upload QR Photo"**, or an HTTPS tunnel (`ngrok` / Cloudflare Tunnel). |
| **Printed wall QR points to `127.0.0.1`** | Generate/print `/owner/spaces/<id>/print-sign` while accessing the app via your LAN IP or HTTPS tunnel URL so phones can reach it. |
| **MySQL `1045 Access denied`** | Keep `DB_BACKEND=sqlite` for local demos, or set the exact MySQL `root` password in `.env` (`MYSQL_PASSWORD=...`). |
| **Maps/icons look unstyled or blank** | Verify internet access (CDNs/OSM/OSRM) or switch to a mobile hotspot. |
| **Restore a previous DB backup** | Copy `backups/<backup_folder>/community_parking.db` back to `instance/community_parking.db` while the server is stopped. |

---

## 10. Quick Command Cheat Sheet

```powershell
python run.py                                  # Start server (http://127.0.0.1:5000)
python -m pytest -v                            # Run all 48 automated tests
$env:FLASK_APP="run.py"; flask overtime-sweep  # Manually run no-show + overtime sweep
python exhibition_reset.py --dry-run           # Inspect DB counts & detected test rows
python migrate_db.py                           # Apply additive schema updates (MySQL/SQLite)
```
