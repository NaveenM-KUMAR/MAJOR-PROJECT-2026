"""
Safe Exhibition-Day Database Reset & Demo Preparation Script.

Features:
- Defaults to --dry-run (NO modifications made unless --apply is passed).
- Requires explicit interactive confirmation ('YES') before modifying data (or --yes).
- Automatically creates a timestamped backup of the target SQLite database before edits.
- Preserves existing ADMIN accounts and their password hashes by default.
- Identifies & removes known leftover test records without blind full wipes, OR
  rebuilds a clean, exhibition-date-safe demo dataset with --mode reset-demo.
- Anchors demo booking dates/times relative to the chosen exhibition date so active/upcoming
  bookings do NOT prematurely expire into OVERTIME or auto-cancelled NO-SHOW states,
  while keeping the overtime & no-show engines 100% enabled.
- Includes one realistic FINE_PENDING booking (already exited late) so fine payment
  can be demonstrated immediately, plus one 3-day ParentBooking.

Examples:
    # 1. Inspect what would change (safe, read-only)
    python exhibition_reset.py --dry-run

    # 2. Remove ONLY leftover test accounts/spaces & junk bookings (preserves real & admin data)
    python exhibition_reset.py --mode clean-test --apply

    # 3. Clean demo rebuild anchored to exhibition day (preserves existing admin password hash!)
    python exhibition_reset.py --mode reset-demo --date 2026-12-26 --clear-sent-emails --apply

    # 4. Safely test against a copy of the database first
    python exhibition_reset.py --db-path path/to/copy.db --mode reset-demo --date 2026-12-26 --apply --yes
"""
import argparse
import os
import shutil
import sqlite3
from datetime import datetime, date, time, timedelta
from decimal import Decimal

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, 'instance', 'community_parking.db')
SENT_EMAILS_DIR = os.path.join(BASE_DIR, 'instance', 'sent_emails')
BACKUP_ROOT = os.path.join(BASE_DIR, 'backups')

KNOWN_TEST_EMAILS = {
    'co@test.com',
    'da@test.com',
    'db@test.com',
    'john@gmail.com',
    'alice@gmail.com',
}
KNOWN_TEST_SPACE_TITLES = {
    'Single Bay Race Test',
    'kolloor bus stand',
}


def inspect_sqlite_summary(db_path):
    """Read-only summary of current database records and detected test junk."""
    if not os.path.exists(db_path):
        return {'exists': False}
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    counts = {t: cur.execute(f"SELECT COUNT(*) FROM `{t}`").fetchone()[0] for t in tables}
    admins = cur.execute("SELECT id, name, email FROM users WHERE role = 'ADMIN'").fetchall() if 'users' in tables else []
    test_users = []
    if 'users' in tables:
        q = ",".join("?" for _ in KNOWN_TEST_EMAILS)
        test_users = cur.execute(
            f"SELECT id, name, email, role FROM users WHERE LOWER(email) IN ({q})",
            tuple(e.lower() for e in KNOWN_TEST_EMAILS)
        ).fetchall()
    test_spaces = []
    if 'parking_spaces' in tables:
        q = ",".join("?" for _ in KNOWN_TEST_SPACE_TITLES)
        test_spaces = cur.execute(
            f"SELECT id, title, locality, owner_id FROM parking_spaces WHERE title IN ({q})",
            tuple(KNOWN_TEST_SPACE_TITLES)
        ).fetchall()
    conn.close()
    return {
        'exists': True,
        'counts': counts,
        'admins': admins,
        'test_users': test_users,
        'test_spaces': test_spaces,
    }


def backup_sqlite_db(db_path):
    """Creates a timestamped backup copy before any destructive change."""
    if not os.path.exists(db_path):
        return None
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    dest_dir = os.path.join(BACKUP_ROOT, f'db_backup_{stamp}')
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, os.path.basename(db_path))
    shutil.copy2(db_path, dest_path)
    return dest_path


def _make_app_for_db(db_path):
    os.environ['DATABASE_URL'] = f"sqlite:///{os.path.abspath(db_path)}"
    os.environ['CPS_DISABLE_SCHEDULER'] = '1'
    os.environ['CPS_DISABLE_EMAIL_FILES'] = '1'
    from app import create_app
    return create_app('development')


def clean_test_records(db_path):
    """Removes only known leftover test users/spaces and their dependent rows."""
    app = _make_app_for_db(db_path)
    with app.app_context():
        from app import db
        from app.models import (
            User, ParkingSpace, ParkingImage, ParentBooking, Booking,
            OvertimeFine, OvertimeFineConfig, PaymentTransaction, Review, Notification, AuditLog
        )

        test_users = User.query.filter(db.func.lower(User.email).in_([e.lower() for e in KNOWN_TEST_EMAILS])).all()
        test_user_ids = {u.id for u in test_users if u.role != 'ADMIN'}

        test_spaces = ParkingSpace.query.filter(
            db.or_(
                ParkingSpace.title.in_(list(KNOWN_TEST_SPACE_TITLES)),
                ParkingSpace.owner_id.in_(list(test_user_ids)) if test_user_ids else False,
            )
        ).all()
        test_space_ids = {s.id for s in test_spaces}

        target_bookings = Booking.query.filter(
            db.or_(
                Booking.user_id.in_(list(test_user_ids)) if test_user_ids else False,
                Booking.parking_space_id.in_(list(test_space_ids)) if test_space_ids else False,
            )
        ).all()
        target_booking_ids = {b.id for b in target_bookings}

        target_parents = ParentBooking.query.filter(
            db.or_(
                ParentBooking.user_id.in_(list(test_user_ids)) if test_user_ids else False,
                ParentBooking.parking_space_id.in_(list(test_space_ids)) if test_space_ids else False,
            )
        ).all()
        target_parent_ids = {p.id for p in target_parents}

        # Delete strictly in FK-safe order
        if target_booking_ids or target_user_ids or target_parent_ids:
            PaymentTransaction.query.filter(
                db.or_(
                    PaymentTransaction.booking_id.in_(list(target_booking_ids)) if target_booking_ids else False,
                    PaymentTransaction.parent_booking_id.in_(list(target_parent_ids)) if target_parent_ids else False,
                    PaymentTransaction.user_id.in_(list(test_user_ids)) if test_user_ids else False,
                )
            ).delete(synchronize_session=False)

        if target_booking_ids or test_space_ids or test_user_ids:
            OvertimeFine.query.filter(
                db.or_(
                    OvertimeFine.booking_id.in_(list(target_booking_ids)) if target_booking_ids else False,
                    OvertimeFine.parking_space_id.in_(list(test_space_ids)) if test_space_ids else False,
                    OvertimeFine.user_id.in_(list(test_user_ids)) if test_user_ids else False,
                )
            ).delete(synchronize_session=False)
            Review.query.filter(
                db.or_(
                    Review.booking_id.in_(list(target_booking_ids)) if target_booking_ids else False,
                    Review.parking_space_id.in_(list(test_space_ids)) if test_space_ids else False,
                    Review.user_id.in_(list(test_user_ids)) if test_user_ids else False,
                )
            ).delete(synchronize_session=False)

        if target_booking_ids:
            Booking.query.filter(Booking.id.in_(list(target_booking_ids))).delete(synchronize_session=False)
        if target_parent_ids:
            ParentBooking.query.filter(ParentBooking.id.in_(list(target_parent_ids))).delete(synchronize_session=False)
        if test_space_ids:
            OvertimeFineConfig.query.filter(OvertimeFineConfig.parking_space_id.in_(list(test_space_ids))).delete(synchronize_session=False)
            ParkingImage.query.filter(ParkingImage.parking_space_id.in_(list(test_space_ids))).delete(synchronize_session=False)
            ParkingSpace.query.filter(ParkingSpace.id.in_(list(test_space_ids))).delete(synchronize_session=False)
        if test_user_ids:
            Notification.query.filter(Notification.user_id.in_(list(test_user_ids))).delete(synchronize_session=False)
            AuditLog.query.filter(AuditLog.actor_id.in_(list(test_user_ids))).delete(synchronize_session=False)
            User.query.filter(User.id.in_(list(test_user_ids))).delete(synchronize_session=False)

        db.session.commit()
        print(
            f"[clean-test] Removed {len(test_user_ids)} test user(s), "
            f"{len(test_space_ids)} test space(s), {len(target_booking_ids)} booking(s), "
            f"{len(target_parent_ids)} parent booking(s)."
        )


def reset_exhibition_demo(db_path, demo_date, preserve_admin=True):
    """
    Rebuilds a clean, predictable exhibition demo dataset anchored to `demo_date`.
    Preserves existing ADMIN credentials (name, email, phone, password_hash) by default.
    """
    preserved_admins = []
    if preserve_admin and os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        if cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
            preserved_admins = cur.execute(
                "SELECT name, email, phone, password_hash, status FROM users WHERE role='ADMIN'"
            ).fetchall()
        conn.close()

    app = _make_app_for_db(db_path)
    with app.app_context():
        from app import db
        from app.models import (
            User, ParkingSpace, ParkingImage, ParentBooking, Booking,
            OvertimeFine, OvertimeFineConfig, PaymentTransaction, Review, Notification, AuditLog
        )

        # Dispose engine tables cleanly and recreate schema matching current models
        db.session.remove()
        db.drop_all()
        db.create_all()

        # 1. Restore preserved admin(s), or create default admin if none existed
        admin_user = None
        if preserved_admins:
            for name, email, phone, pw_hash, status in preserved_admins:
                adm = User(name=name, email=email, phone=phone, role='ADMIN', status=status or 'ACTIVE', password_hash=pw_hash)
                db.session.add(adm)
                if admin_user is None:
                    admin_user = adm
            db.session.flush()
            print(f"[reset-demo] Preserved {len(preserved_admins)} existing ADMIN account(s).")
        else:
            admin_user = User(name="System Administrator", email="admin@cps.com", phone="9000000001", role="ADMIN", status="ACTIVE")
            admin_user.set_password("admin123")
            db.session.add(admin_user)
            db.session.flush()
            print("[reset-demo] Created default admin: admin@cps.com / admin123")

        # 2. Seed global overtime config (₹50 / 30 min, CEIL, 0 grace)
        global_cfg = OvertimeFineConfig(
            parking_space_id=None,
            grace_period_minutes=0,
            billing_interval_minutes=30,
            fine_amount_per_interval=Decimal('50.00'),
            rounding_policy='CEIL',
            max_fine_cap=Decimal('500.00'),
            notification_interval_minutes=30,
            is_active=True,
            updated_by=admin_user.id,
        )
        db.session.add(global_cfg)

        # 3. Owners & Drivers
        def mk_user(name, email, phone, role, pwd, **kwargs):
            u = User(name=name, email=email, phone=phone, role=role, status='ACTIVE', **kwargs)
            u.set_password(pwd)
            db.session.add(u)
            return u

        owner1 = mk_user("Rajesh Sharma", "owner1@cps.com", "9876543210", "OWNER", "owner123",
                         owner_status="APPROVED", owner_address="#45, 4th Cross, 5th Block, Koramangala, Bangalore",
                         upi_id="rajesh.parking@okhdfcbank")
        owner2 = mk_user("Priya Venkat", "owner2@cps.com", "9876543211", "OWNER", "owner123",
                         owner_status="APPROVED", owner_address="#12, 100 Feet Road, Indiranagar, Bangalore",
                         upi_id="priya.parking@ybl")
        mk_user("Vikram Mehta", "pending_owner@cps.com", "9876543212", "OWNER", "owner123",
                owner_status="PENDING", owner_address="#88, Outer Ring Road, Bellandur, Bangalore")
        driver1 = mk_user("Ananya Rao", "driver1@cps.com", "9123456780", "DRIVER", "driver123")
        driver2 = mk_user("Karthik Kumar", "driver2@cps.com", "9123456781", "DRIVER", "driver123")
        driver3 = mk_user("Sneha Patel", "driver3@cps.com", "9123456782", "DRIVER", "driver123")
        db.session.flush()

        # 4. Spaces (4 realistic Bangalore spaces)
        s1 = ParkingSpace(
            owner_id=owner1.id,
            title="Secure Covered Driveway near Sony World Signal",
            description="Spacious gated residential driveway with automated gate and CCTV. 3 min walk to Sony World Signal.",
            address="#45, 4th Cross, 5th Block, Koramangala", locality="Koramangala", city="Bangalore",
            latitude=Decimal('12.935200'), longitude=Decimal('77.624500'),
            parking_type="Private Driveway", vehicle_types="Car, Two Wheeler, SUV",
            total_slots=2, price_per_hour=Decimal('35.00'), price_per_day=Decimal('250.00'),
            operating_start=time(6, 0), operating_end=time(23, 0),
            available_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
            rules="Please reverse park. Keep speeds under 10 km/h.",
            amenities="CCTV, Gated Security, Well Lit, Covered Roof",
            image_url="default_parking.jpg", upi_id="rajesh.parking@okhdfcbank",
            is_active=True, approval_status="APPROVED"
        )
        s2 = ParkingSpace(
            owner_id=owner1.id,
            title="Koramangala 4th Block Wide Driveway",
            description="Wide private parking bay in a serene gated colony. EV 15A charging plug available.",
            address="#110, 80 Feet Road, 4th Block, Koramangala", locality="Koramangala", city="Bangalore",
            latitude=Decimal('12.931800'), longitude=Decimal('77.622900'),
            parking_type="Private Driveway", vehicle_types="Car, Two Wheeler, EV",
            total_slots=3, price_per_hour=Decimal('40.00'), price_per_day=Decimal('300.00'),
            operating_start=time(7, 0), operating_end=time(22, 0),
            available_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
            rules="EV 15A charging plug available upon request.",
            amenities="CCTV, EV Charging, Security Guard",
            image_url="default_parking.jpg", upi_id="rajesh.parking@okhdfcbank",
            is_active=True, approval_status="APPROVED"
        )
        s3 = ParkingSpace(
            owner_id=owner2.id,
            title="100ft Road Prime Commercial Frontage Lot",
            description="Paved community lot directly off 100 Feet Road Indiranagar near metro access.",
            address="#12, 100 Feet Road, HAL 2nd Stage, Indiranagar", locality="Indiranagar", city="Bangalore",
            latitude=Decimal('12.978400'), longitude=Decimal('77.640800'),
            parking_type="Commercial", vehicle_types="Car, Two Wheeler, SUV, EV",
            total_slots=4, price_per_hour=Decimal('50.00'), price_per_day=Decimal('400.00'),
            operating_start=time(6, 0), operating_end=time(23, 30),
            available_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
            rules="No commercial transport goods loading.",
            amenities="24/7 Guard, High-Res CCTV, Wide Entry",
            image_url="default_parking.jpg", upi_id="priya.parking@ybl",
            is_active=True, approval_status="APPROVED"
        )
        s4 = ParkingSpace(
            owner_id=owner2.id,
            title="Indiranagar 12th Main Gated Garage",
            description="Enclosed private garage with keyless lockbox and CCTV monitoring.",
            address="#77, 12th Main Road, Indiranagar", locality="Indiranagar", city="Bangalore",
            latitude=Decimal('12.971900'), longitude=Decimal('77.641200'),
            parking_type="Covered Garage", vehicle_types="Car, SUV",
            total_slots=2, price_per_hour=Decimal('45.00'), price_per_day=Decimal('350.00'),
            operating_start=time(6, 0), operating_end=time(22, 0),
            available_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
            rules="Keep garage shutter pulled down when leaving.",
            amenities="Fully Covered, Keyless Entry, CCTV",
            image_url="default_parking.jpg", upi_id="priya.parking@ybl",
            is_active=True, approval_status="APPROVED"
        )
        db.session.add_all([s1, s2, s3, s4])
        db.session.flush()

        # 5. Historical COMPLETED bookings (revenue + prediction baseline)
        b_hist1 = Booking(
            booking_reference="CPS-2026-DEMO01", user_id=driver1.id, parking_space_id=s1.id,
            booking_date=demo_date - timedelta(days=2), start_time=time(10, 0), end_time=time(14, 0),
            duration_hours=Decimal('4.00'), vehicle_type="Car", vehicle_plate="KA01MJ4521",
            total_price=Decimal('140.00'), status="COMPLETED", payment_status="PAID",
            payment_method="UPI / Google Pay", payment_transaction_id="TXN-UPI-2026-DEMO0001",
            qr_token="CPS-QR-DEMO001",
            check_in_time=datetime.combine(demo_date - timedelta(days=2), time(10, 2)),
            check_out_time=datetime.combine(demo_date - timedelta(days=2), time(13, 58)),
            actual_exit_time=datetime.combine(demo_date - timedelta(days=2), time(13, 58)),
            reserved_slot_number=1,
        )
        b_hist2 = Booking(
            booking_reference="CPS-2026-DEMO02", user_id=driver2.id, parking_space_id=s3.id,
            booking_date=demo_date - timedelta(days=1), start_time=time(17, 0), end_time=time(20, 0),
            duration_hours=Decimal('3.00'), vehicle_type="SUV", vehicle_plate="KA05NB8899",
            total_price=Decimal('150.00'), status="COMPLETED", payment_status="PAID",
            payment_method="Credit / Debit Card", payment_transaction_id="TXN-CARD-2026-DEMO0002",
            qr_token="CPS-QR-DEMO002",
            check_in_time=datetime.combine(demo_date - timedelta(days=1), time(17, 5)),
            check_out_time=datetime.combine(demo_date - timedelta(days=1), time(19, 55)),
            actual_exit_time=datetime.combine(demo_date - timedelta(days=1), time(19, 55)),
            reserved_slot_number=1,
        )

        # 6. Controlled FINE_PENDING booking (yesterday, exited 45 min late -> ₹100.00 fine ready to demo!)
        fine_date = demo_date - timedelta(days=1)
        b_fine = Booking(
            booking_reference="CPS-2026-DEMO03", user_id=driver1.id, parking_space_id=s2.id,
            booking_date=fine_date, start_time=time(11, 0), end_time=time(13, 0),
            duration_hours=Decimal('2.00'), vehicle_type="Car", vehicle_plate="KA01MJ4521",
            total_price=Decimal('80.00'), status="FINE_PENDING", payment_status="PAID",
            payment_method="UPI / Google Pay", payment_transaction_id="TXN-UPI-2026-DEMO0003",
            qr_token="CPS-QR-DEMO003",
            check_in_time=datetime.combine(fine_date, time(11, 4)),
            check_out_time=datetime.combine(fine_date, time(13, 45)),
            actual_exit_time=datetime.combine(fine_date, time(13, 45)),
            overtime_minutes=45, fine_amount=Decimal('100.00'), fine_payment_status='PENDING',
            overtime_activated_at=datetime.combine(fine_date, time(13, 1)),
            expiry_notified_at=datetime.combine(fine_date, time(13, 1)),
            reserved_slot_number=1,
        )

        # 7. Exhibition-safe ACTIVE stay (runs all day on demo_date, won't turn overtime mid-exhibition!)
        b_active = Booking(
            booking_reference="CPS-2026-B81A04", user_id=driver1.id, parking_space_id=s3.id,
            booking_date=demo_date, start_time=time(9, 0), end_time=time(22, 0),
            duration_hours=Decimal('13.00'), vehicle_type="Car", vehicle_plate="KA01MJ4521",
            total_price=Decimal('400.00'), status="ACTIVE", payment_status="PAID",
            payment_method="UPI / Google Pay", payment_transaction_id="TXN-UPI-2026-DEMO0004",
            qr_token="CPS-QR-ACTIVE001",
            check_in_time=datetime.combine(demo_date, time(9, 5)),
            reserved_slot_number=2,
        )

        # 8. Exhibition-safe APPROVED upcoming booking (demo_date + 1 day -> won't auto-cancel as no-show!)
        b_upcoming = Booking(
            booking_reference="CPS-2026-B81A05", user_id=driver2.id, parking_space_id=s1.id,
            booking_date=demo_date + timedelta(days=1), start_time=time(10, 0), end_time=time(13, 0),
            duration_hours=Decimal('3.00'), vehicle_type="Car", vehicle_plate="KA05NB8899",
            total_price=Decimal('105.00'), status="APPROVED", payment_status="PAID",
            payment_method="UPI / Google Pay", payment_transaction_id="TXN-UPI-2026-DEMO0005",
            qr_token="CPS-QR-UPCOMING001",
            reserved_slot_number=1,
        )

        # 9. Pending approval booking (demo_date + 2 days -> ready for Owner approval demo!)
        b_pending = Booking(
            booking_reference="CPS-2026-B81A06", user_id=driver3.id, parking_space_id=s1.id,
            booking_date=demo_date + timedelta(days=2), start_time=time(15, 0), end_time=time(18, 0),
            duration_hours=Decimal('3.00'), vehicle_type="Two Wheeler", vehicle_plate="KA03EK7112",
            total_price=Decimal('105.00'), status="PENDING", payment_status="PAID",
            payment_method="UPI / Google Pay", payment_transaction_id="TXN-UPI-2026-DEMO0006",
            qr_token="CPS-QR-PENDING001",
            reserved_slot_number=2,
        )

        db.session.add_all([b_hist1, b_hist2, b_fine, b_active, b_upcoming, b_pending])
        db.session.flush()

        # Linked OvertimeFine record for b_fine
        ot_fine = OvertimeFine(
            booking_id=b_fine.id, user_id=driver1.id, parking_space_id=s2.id,
            scheduled_end_at=datetime.combine(fine_date, time(13, 0)),
            actual_exit_at=datetime.combine(fine_date, time(13, 45)),
            overtime_minutes=45, billable_intervals=Decimal('2.00'),
            applied_grace_minutes=0, applied_interval_minutes=30,
            applied_rate_per_interval=Decimal('50.00'), applied_rounding_policy='CEIL',
            applied_max_fine_cap=Decimal('500.00'), fine_amount=Decimal('100.00'),
            fine_status='FINE_PENDING', fine_payment_status='PENDING',
            expiry_notified_at=datetime.combine(fine_date, time(13, 1)),
            overtime_notified_at=datetime.combine(fine_date, time(13, 1)),
        )
        db.session.add(ot_fine)

        # 10. Sample 3-day ParentBooking (demo_date + 3..5 days)
        p_group = ParentBooking(
            parent_reference="CPS-GRP-2026-DEMO01", user_id=driver2.id, parking_space_id=s4.id,
            reserved_slot_number=1, duration_mode='3_DAYS', selected_dates_count=3,
            vehicle_type='SUV', vehicle_plate='KA05NB8899',
            base_booking_amount=Decimal('1050.00'), total_fine_amount=Decimal('0.00'),
            payment_status='PAID', payment_method='UPI / Google Pay',
            payment_transaction_id='TXN-UPI-2026-DEMOGRP1', booking_status='APPROVED',
        )
        db.session.add(p_group)
        db.session.flush()

        for offset in range(3):
            dd = demo_date + timedelta(days=3 + offset)
            db.session.add(Booking(
                booking_reference=f"CPS-2026-GRP{offset + 1:03d}", parent_booking_id=p_group.id,
                session_index=offset + 1, reserved_slot_number=1,
                user_id=driver2.id, parking_space_id=s4.id, booking_date=dd,
                start_time=time(6, 0), end_time=time(22, 0), duration_hours=Decimal('16.00'),
                vehicle_type='SUV', vehicle_plate='KA05NB8899', total_price=Decimal('350.00'),
                status='APPROVED', payment_status='PAID', payment_method='UPI / Google Pay',
                payment_transaction_id='TXN-UPI-2026-DEMOGRP1',
                qr_token=f"CPS-QR-DEMOGRP{offset + 1:03d}",
            ))

        # Payment ledger entries
        for ref, uid, bid, pid, amt, meth in [
            ("TXN-UPI-2026-DEMO0001", driver1.id, b_hist1.id, None, Decimal('140.00'), "UPI / Google Pay"),
            ("TXN-CARD-2026-DEMO0002", driver2.id, b_hist2.id, None, Decimal('150.00'), "Credit / Debit Card"),
            ("TXN-UPI-2026-DEMO0003", driver1.id, b_fine.id, None, Decimal('80.00'), "UPI / Google Pay"),
            ("TXN-UPI-2026-DEMO0004", driver1.id, b_active.id, None, Decimal('400.00'), "UPI / Google Pay"),
            ("TXN-UPI-2026-DEMO0005", driver2.id, b_upcoming.id, None, Decimal('105.00'), "UPI / Google Pay"),
            ("TXN-UPI-2026-DEMO0006", driver3.id, b_pending.id, None, Decimal('105.00'), "UPI / Google Pay"),
            ("TXN-UPI-2026-DEMOGRP1", driver2.id, None, p_group.id, Decimal('1050.00'), "UPI / Google Pay"),
        ]:
            db.session.add(PaymentTransaction(
                transaction_reference=ref, idempotency_key=f"IDEM-{ref}",
                user_id=uid, payment_purpose='BOOKING',
                booking_id=bid, parent_booking_id=pid,
                amount=amt, currency='INR', payment_method=meth,
                status='VERIFIED', verified_at=datetime.now().replace(microsecond=0),
            ))

        # Reviews, Notifications & Audit Logs
        db.session.add_all([
            Review(booking_id=b_hist1.id, parking_space_id=s1.id, user_id=driver1.id, rating=5,
                   comment="Outstanding private driveway in Koramangala! Automated gate and seamless QR check-in."),
            Review(booking_id=b_hist2.id, parking_space_id=s3.id, user_id=driver2.id, rating=5,
                   comment="Prime spot right off 100ft road Indiranagar. Saved 20 minutes searching."),
            Notification(user_id=admin_user.id, title="Owner Verification Pending",
                         message="Vikram Mehta (pending_owner@cps.com) is awaiting KYC approval.",
                         link="/admin/owners?status=PENDING"),
            Notification(user_id=driver1.id, title="Overtime Fine Pending Payment",
                         message="Booking CPS-2026-DEMO03 exited 45m late. Fine due: ₹100.00.",
                         link=f"/driver/booking/{b_fine.id}/pay-fine"),
            Notification(user_id=owner1.id, title="New Booking Request",
                         message="Sneha Patel requested a booking at Secure Covered Driveway (CPS-2026-B81A06).",
                         link="/owner/bookings"),
            AuditLog(actor_id=admin_user.id, action="SYSTEM_INIT", target_entity="System", target_id=1,
                     details=f"Exhibition demo baseline prepared for {demo_date.isoformat()}"),
            AuditLog(actor_id=admin_user.id, action="OWNER_APPROVE", target_entity="User", target_id=owner1.id,
                     details="Approved owner Rajesh Sharma"),
            AuditLog(actor_id=admin_user.id, action="OWNER_APPROVE", target_entity="User", target_id=owner2.id,
                     details="Approved owner Priya Venkat"),
        ])

        db.session.commit()
        print(f"[reset-demo] Exhibition dataset ready for date {demo_date.isoformat()}.")
        print("  Demo Accounts (password unchanged for preserved admins):")
        print("    Owner 1: owner1@cps.com / owner123 (2 spaces, 1 pending booking)")
        print("    Owner 2: owner2@cps.com / owner123 (2 spaces, 1 active stay)")
        print("    Pending: pending_owner@cps.com / owner123 (awaiting KYC)")
        print("    Driver1: driver1@cps.com / driver123 (1 active stay, 1 ₹100 FINE_PENDING)")
        print("    Driver2: driver2@cps.com / driver123 (1 approved upcoming, 1 3-day group)")
        print("    Driver3: driver3@cps.com / driver123 (1 pending request)")


def clear_sent_email_previews():
    if not os.path.isdir(SENT_EMAILS_DIR):
        return 0
    removed = 0
    for name in os.listdir(SENT_EMAILS_DIR):
        if name.endswith('.html'):
            os.remove(os.path.join(SENT_EMAILS_DIR, name))
            removed += 1
    return removed


def main():
    parser = argparse.ArgumentParser(description="Safe Exhibition Database Reset Script for Community Parking System")
    parser.add_argument('--db-path', default=DEFAULT_DB_PATH, help="Target SQLite database file path")
    parser.add_argument('--mode', choices=('clean-test', 'reset-demo'), default='clean-test',
                        help="clean-test: remove only known test records; reset-demo: clean demo rebuild preserving admins")
    parser.add_argument('--date', default=date.today().isoformat(),
                        help="Exhibition anchor date YYYY-MM-DD (default: today)")
    parser.add_argument('--clear-sent-emails', action='store_true',
                        help="Remove simulation HTML files from instance/sent_emails/")
    parser.add_argument('--apply', action='store_true',
                        help="Execute changes (default is --dry-run)")
    parser.add_argument('--dry-run', action='store_true',
                        help="Preview only; do not modify database")
    parser.add_argument('--yes', action='store_true',
                        help="Skip interactive YES confirmation prompt")
    args = parser.parse_args()

    try:
        demo_date = datetime.strptime(args.date, '%Y-%m-%d').date()
    except ValueError:
        raise SystemExit(f"Invalid --date format: {args.date}. Use YYYY-MM-DD.")

    do_apply = args.apply and not args.dry_run
    summary = inspect_sqlite_summary(args.db_path)

    print("=" * 72)
    print("  COMMUNITY PARKING SYSTEM — EXHIBITION DATABASE TOOL")
    print("=" * 72)
    print(f"Target DB:       {os.path.abspath(args.db_path)}")
    print(f"Mode:            {args.mode}")
    print(f"Exhibition Date: {demo_date.isoformat()}")
    print(f"Execution:       {'APPLY (writes after backup)' if do_apply else 'DRY-RUN (read-only preview)'}")
    print("-" * 72)

    if not summary['exists']:
        print("Database file does not exist yet.")
    else:
        print("Current table counts:")
        for t, cnt in summary['counts'].items():
            print(f"  - {t:<24}: {cnt}")
        print(f"Admin accounts to preserve ({len(summary['admins'])}): {summary['admins']}")
        print(f"Detected test users ({len(summary['test_users'])}): {summary['test_users']}")
        print(f"Detected test spaces ({len(summary['test_spaces'])}): {summary['test_spaces']}")

    email_count = len([f for f in os.listdir(SENT_EMAILS_DIR) if f.endswith('.html')]) if os.path.isdir(SENT_EMAILS_DIR) else 0
    if args.clear_sent_emails:
        print(f"Simulation email HTML files queued for removal: {email_count}")

    if not do_apply:
        print("\n[DRY-RUN] No changes were made. Re-run with --apply to execute after backup.")
        return

    if not args.yes:
        reply = input(f"\nType 'YES' to back up and run '{args.mode}' on {args.db_path}: ").strip()
        if reply != 'YES':
            print("[ABORTED] Confirmation not received. Database left untouched.")
            return

    backup_path = backup_sqlite_db(args.db_path)
    if backup_path:
        print(f"\n[BACKUP] Saved pre-reset backup to: {backup_path}")

    if args.mode == 'clean-test':
        clean_test_records(args.db_path)
    else:
        reset_exhibition_demo(args.db_path, demo_date=demo_date, preserve_admin=True)

    if args.clear_sent_emails:
        removed = clear_sent_email_previews()
        print(f"[CLEANUP] Removed {removed} simulation email HTML preview(s).")

    print("\n[DONE] Exhibition database preparation complete.")


if __name__ == '__main__':
    main()
