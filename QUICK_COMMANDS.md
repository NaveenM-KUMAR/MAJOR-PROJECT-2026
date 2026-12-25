# Quick Commands — Community Parking System

Short cheat sheet for running and testing the project (Windows PowerShell).

## 1. Open Project Folder
```powershell
cd "c:\Users\navee\Desktop\COMMUNITY PARKING SYSTEM FINAL YEAR"
```
Moves PowerShell into the project root.

## 2. Start Database (XAMPP)
Open **XAMPP Control Panel** and click **Start** on:
- **MySQL** — stores app data (`community_parking_db`, port `3306`).
- **Apache** — serves **phpMyAdmin** (port `80`).

> If MySQL fails with port `3306` in use, stop the Windows `MySQL80` service first:
> ```powershell
> Stop-Service MySQL80
> ```

## 3. Start the App
```powershell
python run.py
```
Runs the Flask server on `http://127.0.0.1:5000` (check that the first line prints `Database Backend: MYSQL`).  
Press **`Ctrl + C`** in the terminal to stop the server.

## 4. Open URLs
- **App:** `http://127.0.0.1:5000`
- **Database UI (phpMyAdmin):** `http://127.0.0.1/phpmyadmin/`
- **Login:** `http://127.0.0.1:5000/auth/login`
- **Map & Search:** `http://127.0.0.1:5000/driver/search`
- **Emergency Mode:** `http://127.0.0.1:5000/driver/emergency`
- **Sample QR Image:** `http://127.0.0.1:5000/static/uploads/sample_space1_qr.png`

## 5. Demo Accounts (XAMPP MySQL)
| Role | Email | Password | Status |
| :--- | :--- | :--- | :--- |
| Admin | `admin@cps.com` | `admin123` | `ACTIVE` |
| Owner (Approved) | `owner1@cps.com` | `owner123` | `APPROVED` |
| Owner (Pending) | `pending_owner@cps.com` | `owner123` | `PENDING` |
| Driver | `driver1@cps.com` | `driver123` | `ACTIVE` |

## 6. Run Tests & Checks
```powershell
python -m pytest -q
```
Runs all **48 automated tests** on an isolated in-memory SQLite DB (safe — does not touch MySQL).

```powershell
python migrate_db.py
```
Adds any missing columns to the active database without deleting existing data.

```powershell
python exhibition_reset.py --dry-run
```
Previews what a reset would touch without deleting anything.

```powershell
git status -s
```
Lists modified and untracked files.

## 7. Enable Chrome Remote Debugging (for Automated Browser Audit)
```powershell
Start-Process chrome "chrome://inspect/#remote-debugging"
```
Opens Chrome's remote debugging page — turn the toggle **on**.

```powershell
Test-Path "$env:LOCALAPPDATA\Google\Chrome\User Data\DevToolsActivePort"
```
Prints **`True`** when Chrome is ready for the automated browser audit (click **Allow** when prompted).
