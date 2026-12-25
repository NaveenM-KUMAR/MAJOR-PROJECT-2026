"""
Email Notification Service for Community Parking System
Handles asynchronous dispatch of HTML receipts, payment confirmations,
and owner KYC verification alerts.
"""
import html
import os
import requests
import smtplib
import ssl
import threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

# Local preview directory for testing and seminar presentation
SENT_EMAILS_DIR = os.path.join(os.path.abspath(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), 'instance', 'sent_emails')
os.makedirs(SENT_EMAILS_DIR, exist_ok=True)


def _get_base_url():
    """Returns configured external base URL for links inside email templates."""
    return os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5000').rstrip('/')


def _esc(val):
    """HTML-escapes dynamic values interpolated into email markup."""
    return html.escape(str(val if val is not None else ''), quote=True)


def _dispatch_email_thread(to_email, subject, html_content, text_content=None):
    """Background thread worker to dispatch emails without blocking web requests."""
    server_host = os.environ.get('MAIL_SERVER', 'smtp.gmail.com').strip()
    server_port = int(os.environ.get('MAIL_PORT', 587))
    use_tls = os.environ.get('MAIL_USE_TLS', 'true').lower() == 'true'
    username = os.environ.get('MAIL_USERNAME', '').strip()
    # Strip spaces so 16-char Google App Passwords pasted as "xxxx xxxx xxxx xxxx" work cleanly
    password = os.environ.get('MAIL_PASSWORD', '').strip().replace(' ', '')
    sender = os.environ.get('MAIL_DEFAULT_SENDER', '').strip()
    if username and (not sender or 'noreply@cps.com' in sender.lower()):
        sender = f"Community Parking System <{username}>"
    elif not sender:
        sender = 'Community Parking System <noreply@cps.com>'

    # Suppress preview file spam during automated pytest runs
    if os.environ.get('CPS_DISABLE_EMAIL_FILES') == '1':
        return True

    filepath = None
    # 1. Save local HTML copy for offline presentation / inspection
    try:
        os.makedirs(SENT_EMAILS_DIR, exist_ok=True)
        timestamp_str = datetime.now().strftime('%Y%m%d_%H%M%S')
        safe_subject = "".join([c if c.isalnum() else "_" for c in subject])[:30]
        filename = f"{timestamp_str}_{safe_subject}.html"
        filepath = os.path.join(SENT_EMAILS_DIR, filename)
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(f"<!-- To: {_esc(to_email)} | Subject: {_esc(subject)} | Date: {datetime.now()} -->\n")
            f.write(html_content)
        # Also maintain latest_email.html for quick viewing
        latest_path = os.path.join(SENT_EMAILS_DIR, 'latest_email.html')
        with open(latest_path, 'w', encoding='utf-8') as f:
            f.write(html_content)
    except Exception as e:
        print(f"[!] Warning: Could not save email preview file: {e}")

    # 2. Optional HTTPS email bridge (e.g. Google Apps Script Web App) — works on port 443
    # even when ISP/college Wi-Fi/antivirus blocks outbound SMTP ports 587 and 465.
    webhook_url = os.environ.get('MAIL_WEBHOOK_URL', '').strip()
    webhook_secret = os.environ.get('MAIL_WEBHOOK_SECRET', '').strip()
    if webhook_url:
        try:
            payload = {
                'to': to_email,
                'subject': subject,
                'html': html_content,
                'text': text_content or '',
                'sender_name': 'Community Parking System',
            }
            if webhook_secret:
                payload['secret'] = webhook_secret
            resp = requests.post(webhook_url, json=payload, timeout=15)
            body_text = (resp.text or '').strip()
            if resp.status_code == 200 and '"ok":true' in body_text.replace(' ', '').lower():
                print(f"[EMAIL LIVE SENT via HTTPS] To: {to_email} | Subject: {subject}")
                return True
            print(f"[EMAIL ERROR] HTTPS webhook failed (HTTP {resp.status_code}): {body_text[:200]}")
        except Exception as e:
            print(f"[EMAIL ERROR] Failed sending to {to_email} via HTTPS webhook: {e}")
        # Fall through to SMTP if configured

    # 3. If SMTP credentials exist, send live email over the internet
    if username and password:
        try:
            msg = MIMEMultipart('alternative')
            msg['Subject'] = subject
            msg['From'] = sender
            msg['To'] = to_email

            if text_content:
                msg.attach(MIMEText(text_content, 'plain'))
            msg.attach(MIMEText(html_content, 'html'))

            if server_port == 465:
                server = smtplib.SMTP_SSL(server_host, server_port, timeout=15, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(server_host, server_port, timeout=15)
                server.ehlo()
                if use_tls:
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
            server.login(username, password)
            server.sendmail(username, [to_email], msg.as_string())
            server.quit()
            print(f"[EMAIL LIVE SENT] To: {to_email} | Subject: {subject}")
            return True
        except Exception as e:
            print(f"[EMAIL ERROR] Failed sending to {to_email} via SMTP: {e}")
            return False
    else:
        # Simulation / Local Demo Mode
        clean_subject = subject.encode('ascii', errors='ignore').decode('ascii')
        print(f"\n========================================================")
        print(f"[EMAIL NOTIFICATION DISPATCHED (Simulation Mode)]")
        print(f"   To:      {to_email}")
        print(f"   Subject: {clean_subject}")
        print(f"   Preview: {filepath}")
        print(f"========================================================\n")
        return True

def send_async_email(to_email, subject, html_content, text_content=None):
    """Fires non-blocking background thread for sending email."""
    t = threading.Thread(
        target=_dispatch_email_thread,
        args=(to_email, subject, html_content, text_content),
        daemon=True
    )
    t.start()


# ==========================================
# PRE-STYLED EMAIL TEMPLATES
# ==========================================

def send_owner_approval_email(owner):
    """Triggered when Admin approves space owner KYC."""
    base_url = _get_base_url()
    subject = "Your Space Owner Account is Approved! — Community Parking System"
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: linear-gradient(135deg, #10b981 0%, #059669 100%); padding: 30px; text-align: center; color: #ffffff;">
                <h1 style="margin: 0; font-size: 24px; font-weight: bold;">Account Approved!</h1>
                <p style="margin: 8px 0 0; font-size: 15px; opacity: 0.9;">Welcome to the Community Parking Network</p>
            </div>
            <div style="padding: 30px;">
                <p style="font-size: 16px;">Hello <strong>{_esc(owner.name)}</strong>,</p>
                <p style="color: #475569; line-height: 1.6;">
                    Great news! The administrator has reviewed your property documents and <strong>approved your Space Owner account</strong>.
                </p>
                <div style="background: #ecfdf5; border-left: 4px solid #10b981; padding: 15px; border-radius: 4px; margin: 20px 0;">
                    <strong style="color: #065f46;">You can now:</strong>
                    <ul style="margin: 8px 0 0; padding-left: 20px; color: #047857;">
                        <li>List your private driveway, garage, or commercial space</li>
                        <li>Set your own hourly & daily parking rates</li>
                        <li>Scan driver QR passes upon check-in and check-out</li>
                        <li>Earn income from your unused parking space</li>
                    </ul>
                </div>
                <div style="text-align: center; margin: 30px 0;">
                    <a href="{_esc(base_url)}/owner/spaces/add" style="background: #10b981; color: #ffffff; padding: 12px 28px; text-decoration: none; border-radius: 30px; font-weight: bold; display: inline-block;">
                        + List Your First Parking Space
                    </a>
                </div>
                <p style="font-size: 13px; color: #94a3b8; text-align: center; margin-top: 30px; border-top: 1px solid #e2e8f0; padding-top: 15px;">
                    Community Parking System — Peer-to-Peer Smart Urban Mobility
                </p>
            </div>
        </div>
    </body>
    </html>
    """
    send_async_email(owner.email, subject, html_content)


def send_owner_rejection_email(owner, reason):
    """Triggered when Admin rejects space owner KYC."""
    effective_reason = (reason or '').strip() or (owner.rejection_reason or 'Verification criteria not met.')
    subject = "Notice Regarding Your Space Owner Application — Community Parking System"
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <body style="font-family: Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: #ef4444; padding: 25px; text-align: center; color: #ffffff;">
                <h2 style="margin: 0;">Verification Update</h2>
            </div>
            <div style="padding: 30px;">
                <p>Hello <strong>{_esc(owner.name)}</strong>,</p>
                <p style="color: #475569; line-height: 1.6;">
                    Thank you for applying to list spaces on Community Parking System. Following verification, our administration team was unable to approve your application at this time.
                </p>
                <div style="background: #fef2f2; border-left: 4px solid #ef4444; padding: 15px; margin: 20px 0;">
                    <strong>Reason for rejection:</strong>
                    <p style="color: #b91c1c; margin: 5px 0 0;">{_esc(effective_reason)}</p>
                </div>
                <p style="color: #475569;">Please re-upload a clear government ID proof or update your property address to request re-verification.</p>
            </div>
        </div>
    </body>
    </html>
    """
    send_async_email(owner.email, subject, html_content)


def send_booking_payment_receipt_email(booking, driver, space, owner):
    """Triggered when a booking is created and payment confirmed."""
    base_url = _get_base_url()
    subject = f"Payment Receipt & Booking Confirmation [{booking.booking_reference}]"
    b_date_str = booking.booking_date.strftime('%d %B %Y') if hasattr(booking.booking_date, 'strftime') else str(booking.booking_date)
    start_str = booking.start_time.strftime('%H:%M') if hasattr(booking.start_time, 'strftime') else str(booking.start_time)
    end_str = booking.end_time.strftime('%H:%M') if hasattr(booking.end_time, 'strftime') else str(booking.end_time)
    
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <!-- Header -->
            <div style="background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%); padding: 30px; text-align: center; color: #ffffff;">
                <h2 style="margin: 0; font-size: 22px;">Booking & Payment Receipt</h2>
                <p style="margin: 5px 0 0; font-size: 14px; opacity: 0.85;">Ref: {_esc(booking.booking_reference)}</p>
            </div>

            <!-- Content -->
            <div style="padding: 30px;">
                <p style="font-size: 15px;">Hello <strong>{_esc(driver.name)}</strong>,</p>
                <p style="color: #475569; font-size: 14px;">Your parking spot reservation has been confirmed. Below is your official receipt and ticket details:</p>

                <!-- Receipt Table -->
                <table style="width: 100%; border-collapse: collapse; margin: 20px 0; font-size: 14px;">
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Parking Space:</td>
                        <td style="padding: 10px 0; text-align: right; font-weight: bold;">{_esc(space.title)}</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Location:</td>
                        <td style="padding: 10px 0; text-align: right;">{_esc(space.address)}, {_esc(space.locality)}</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Date of Booking:</td>
                        <td style="padding: 10px 0; text-align: right; font-weight: bold;">{_esc(b_date_str)}</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Scheduled Time:</td>
                        <td style="padding: 10px 0; text-align: right;">{_esc(start_str)} - {_esc(end_str)} ({float(booking.duration_hours):.1f} hrs)</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Vehicle Plate:</td>
                        <td style="padding: 10px 0; text-align: right; font-weight: bold;">{_esc(booking.vehicle_plate)} ({_esc(booking.vehicle_type)})</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td style="padding: 10px 0; color: #64748b;">Host / Space Owner:</td>
                        <td style="padding: 10px 0; text-align: right;">{_esc(owner.name)} ({_esc(owner.phone)})</td>
                    </tr>
                    <tr style="background: #f1f5f9;">
                        <td style="padding: 12px 10px; font-size: 16px; font-weight: bold; color: #0f172a;">Amount Paid:</td>
                        <td style="padding: 12px 10px; text-align: right; font-size: 18px; font-weight: bold; color: #10b981;">₹{float(booking.total_price):.2f}</td>
                    </tr>
                </table>

                <!-- QR Ticket & Navigation Links -->
                <div style="background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 8px; padding: 20px; text-align: center; margin: 25px 0;">
                    <h3 style="margin: 0 0 8px; color: #1e40af; font-size: 16px;">Your Digital QR Gate Pass</h3>
                    <p style="margin: 0 0 15px; font-size: 13px; color: #3b82f6;">Present your QR pass to the owner upon arrival to check in seamlessly.</p>
                    <div style="display: flex; justify-content: center; gap: 10px; flex-wrap: wrap;">
                        <a href="{_esc(base_url)}/driver/booking/{_esc(booking.booking_reference)}" style="background: #2563eb; color: #ffffff; text-decoration: none; padding: 10px 22px; border-radius: 25px; font-weight: bold; font-size: 14px; display: inline-block; margin: 4px;">
                            View QR Ticket Pass
                        </a>
                        <a href="https://www.google.com/maps/dir/?api=1&destination={space.latitude},{space.longitude}" target="_blank" style="background: #059669; color: #ffffff; text-decoration: none; padding: 10px 22px; border-radius: 25px; font-weight: bold; font-size: 14px; display: inline-block; margin: 4px;">
                            Start GPS Navigation
                        </a>
                    </div>
                </div>

                <p style="font-size: 12px; color: #94a3b8; text-align: center; margin-top: 20px;">
                    Thank you for choosing Community Parking System. Safe travels!
                </p>
            </div>
        </div>
    </body>
    </html>
    """
    send_async_email(driver.email, subject, html_content)


def send_owner_new_booking_alert_email(booking, owner, space, driver):
    """Notifies the space owner that a driver has booked their spot."""
    base_url = _get_base_url()
    subject = f"New Booking Alert: {space.title} on {booking.booking_date}"
    b_date_str = booking.booking_date.strftime('%d %B %Y') if hasattr(booking.booking_date, 'strftime') else str(booking.booking_date)
    start_str = booking.start_time.strftime('%H:%M') if hasattr(booking.start_time, 'strftime') else str(booking.start_time)
    end_str = booking.end_time.strftime('%H:%M') if hasattr(booking.end_time, 'strftime') else str(booking.end_time)

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <body style="font-family: Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: #0f172a; padding: 25px; text-align: center; color: #ffffff;">
                <h2 style="margin: 0;">New Reservation Received</h2>
                <p style="margin: 5px 0 0; color: #94a3b8; font-size: 14px;">Booking #{_esc(booking.booking_reference)}</p>
            </div>
            <div style="padding: 30px;">
                <p>Hello <strong>{_esc(owner.name)}</strong>,</p>
                <p style="color: #475569;">A driver has just booked a parking slot at your listing: <strong>{_esc(space.title)}</strong>.</p>
                <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 15px; margin: 20px 0; font-size: 14px;">
                    <p style="margin: 5px 0;"><strong>Driver Name:</strong> {_esc(driver.name)}</p>
                    <p style="margin: 5px 0;"><strong>Vehicle:</strong> {_esc(booking.vehicle_plate)} ({_esc(booking.vehicle_type)})</p>
                    <p style="margin: 5px 0;"><strong>Schedule:</strong> {_esc(b_date_str)} from {_esc(start_str)} to {_esc(end_str)}</p>
                    <p style="margin: 5px 0;"><strong>Your Payout:</strong> <span style="color: #10b981; font-weight: bold;">₹{float(booking.total_price):.2f}</span></p>
                </div>
                <div style="text-align: center; margin-top: 25px;">
                    <a href="{_esc(base_url)}/owner/scanner" style="background: #0f172a; color: #ffffff; text-decoration: none; padding: 10px 24px; border-radius: 20px; font-weight: bold; font-size: 14px; display: inline-block;">
                        Open QR Check-In Scanner
                    </a>
                </div>
            </div>
        </div>
    </body>
    </html>
    """
    send_async_email(owner.email, subject, html_content)


def send_multiday_booking_receipt_email(parent_booking, sessions, driver, space, owner):
    """Sends consolidated receipt email listing all daily sessions of a multi-day booking."""
    subject = f"Multi-Day Booking Confirmed [{parent_booking.parent_reference}] ({len(sessions)} Days)"
    rows_html = ""
    for s in sessions:
        d_str = s.booking_date.strftime('%d %b %Y (%a)')
        st_str = s.start_time.strftime('%H:%M')
        et_str = s.end_time.strftime('%H:%M')
        rows_html += (
            f"<tr style='border-bottom: 1px solid #e2e8f0;'>"
            f"<td style='padding: 8px 6px;'>Day {s.session_index}: <strong>{_esc(d_str)}</strong></td>"
            f"<td style='padding: 8px 6px; text-align: center;'>{_esc(st_str)} - {_esc(et_str)}</td>"
            f"<td style='padding: 8px 6px; text-align: right; font-family: monospace;'>{_esc(s.booking_reference)}</td>"
            f"<td style='padding: 8px 6px; text-align: right; font-weight: bold;'>₹{float(s.total_price):.2f}</td>"
            f"</tr>"
        )
    html_content = f"""
    <!DOCTYPE html>
    <html><body style="font-family: Arial, sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
        <div style="max-width: 640px; margin: 0 auto; background: #fff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%); padding: 28px; text-align: center; color: #fff;">
                <h2 style="margin: 0;">Multi-Day Parking Confirmation</h2>
                <p style="margin: 6px 0 0; opacity: 0.9;">Parent Ref: {_esc(parent_booking.parent_reference)} &bull; {len(sessions)} Daily Session(s)</p>
            </div>
            <div style="padding: 28px;">
                <p>Hello <strong>{_esc(driver.name)}</strong>,</p>
                <p style="color: #475569;">Your multi-day booking at <strong>{_esc(space.title)}</strong> ({_esc(space.address)}) is recorded with Slot #{parent_booking.reserved_slot_number or 1}.</p>
                <table style="width: 100%; border-collapse: collapse; margin: 18px 0; font-size: 13px;">
                    <thead><tr style="background: #f1f5f9;">
                        <th style="padding: 8px 6px; text-align: left;">Date</th>
                        <th style="padding: 8px 6px; text-align: center;">Time</th>
                        <th style="padding: 8px 6px; text-align: right;">Session Ref</th>
                        <th style="padding: 8px 6px; text-align: right;">Fee</th>
                    </tr></thead>
                    <tbody>{rows_html}</tbody>
                    <tfoot><tr style="background: #eff6ff;">
                        <td colspan="3" style="padding: 12px 6px; font-weight: bold;">Total Booking Amount Paid:</td>
                        <td style="padding: 12px 6px; text-align: right; font-weight: bold; color: #10b981; font-size: 16px;">₹{float(parent_booking.base_booking_amount):.2f}</td>
                    </tr></tfoot>
                </table>
                <p style="font-size: 12px; color: #64748b;">Payment Ref: {_esc(parent_booking.payment_transaction_id or 'N/A')} | Host: {_esc(owner.name if owner else 'Owner')}</p>
            </div>
        </div>
    </body></html>
    """
    send_async_email(driver.email, subject, html_content)


def send_overtime_alert_email(booking, fine, driver, space, event_type='ACTIVATED'):
    """Dispatches overtime activation or periodic fine update alert email."""
    hrs, mins = divmod(int(fine.overtime_minutes or 0), 60)
    dur_str = f"{hrs}h {mins}m" if hrs else f"{mins}m"
    if event_type == 'ACTIVATED':
        subject = f"Overtime Parking Activated [{booking.booking_reference}]"
        headline = "Overtime Parking Activated"
        bg = "#dc2626"
        intro = f"Your parking session at <strong>{_esc(space.title)}</strong> expired at <strong>{_esc(fine.scheduled_end_at.strftime('%I:%M %p, %d %b %Y'))}</strong> and your vehicle has not exited yet."
    else:
        subject = f"Overtime Fine Update [{booking.booking_reference}] — ₹{float(fine.fine_amount):.2f}"
        headline = "Overtime Fine Amount Updated"
        bg = "#d97706"
        intro = f"Your vehicle is still parked beyond the booked window at <strong>{_esc(space.title)}</strong>."

    html_content = f"""
    <!DOCTYPE html>
    <html><body style="font-family: Arial, sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #fff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: {bg}; padding: 24px; text-align: center; color: #fff;">
                <h2 style="margin: 0;">{headline}</h2>
                <p style="margin: 4px 0 0; opacity: 0.9;">Booking {_esc(booking.booking_reference)}</p>
            </div>
            <div style="padding: 24px;">
                <p>Hello <strong>{_esc(driver.name)}</strong>,</p>
                <p style="color: #475569;">{intro}</p>
                <div style="background: #fef2f2; border-left: 4px solid {bg}; padding: 14px; border-radius: 6px; margin: 18px 0;">
                    <p style="margin: 4px 0;"><strong>Overtime Duration:</strong> {_esc(dur_str)}</p>
                    <p style="margin: 4px 0;"><strong>Current Fine Amount:</strong> <span style="color: #b91c1c; font-weight: bold;">₹{float(fine.fine_amount):.2f}</span></p>
                    <p style="margin: 4px 0;"><strong>Policy Applied:</strong> ₹{float(fine.applied_rate_per_interval):.2f} per {fine.applied_interval_minutes} min ({_esc(fine.applied_rounding_policy)})</p>
                </div>
                <p style="font-size: 13px; color: #64748b;">Your parking slot remains marked occupied until actual vehicle exit. Please check out promptly to avoid further overtime charges.</p>
            </div>
        </div>
    </body></html>
    """
    send_async_email(driver.email, subject, html_content)


def send_fine_payment_receipt_email(booking, fine, txn, driver, space):
    """Dispatches confirmation receipt email after overtime fine payment verification."""
    subject = f"Overtime Fine Paid Receipt [{txn.transaction_reference}]"
    html_content = f"""
    <!DOCTYPE html>
    <html><body style="font-family: Arial, sans-serif; background: #f8fafc; padding: 20px; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #fff; border-radius: 12px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
            <div style="background: linear-gradient(135deg, #10b981 0%, #059669 100%); padding: 24px; text-align: center; color: #fff;">
                <h2 style="margin: 0;">Overtime Fine Payment Receipt</h2>
                <p style="margin: 4px 0 0; opacity: 0.9;">Txn Ref: {_esc(txn.transaction_reference)}</p>
            </div>
            <div style="padding: 24px;">
                <p>Hello <strong>{_esc(driver.name)}</strong>,</p>
                <p style="color: #475569;">Your overtime fine payment has been verified and settled.</p>
                <table style="width: 100%; border-collapse: collapse; margin: 16px 0; font-size: 14px;">
                    <tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 8px 0; color: #64748b;">Booking Ref</td><td style="text-align: right; font-weight: bold;">{_esc(booking.booking_reference)}</td></tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 8px 0; color: #64748b;">Parking Space</td><td style="text-align: right;">{_esc(space.title)}</td></tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 8px 0; color: #64748b;">Original Booking Fee</td><td style="text-align: right;">₹{float(booking.total_price):.2f}</td></tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 8px 0; color: #64748b;">Overtime Duration</td><td style="text-align: right;">{fine.overtime_minutes} min</td></tr>
                    <tr style="background: #ecfdf5;"><td style="padding: 10px 6px; font-weight: bold;">Fine Amount Paid</td><td style="padding: 10px 6px; text-align: right; font-weight: bold; color: #059669;">₹{float(fine.fine_amount):.2f}</td></tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;"><td style="padding: 8px 0; color: #64748b;">Payment Method</td><td style="text-align: right;">{_esc(txn.payment_method)}</td></tr>
                </table>
            </div>
        </div>
    </body></html>
    """
    send_async_email(driver.email, subject, html_content)
