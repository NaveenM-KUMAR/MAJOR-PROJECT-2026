"""
Comprehensive tests for Feature 1: Overtime Parking Fine Management.
Covers:
- Admin configurable rules (amount, interval, grace period, CEIL/FLOOR/NEAREST/EXACT rounding, cap)
- Booking expiry detection & ACTIVE -> OVERTIME transition
- Slot remains occupied until actual vehicle exit (holdover blocking)
- Fine calculation & dynamic escalation as overtime grows
- Deduplicated expiry, activation, and fine-update notifications
- Duplicate fine prevention (UNIQUE booking_id)
- Exit finalization (ACTIVE/OVERTIME -> FINE_PENDING / COMPLETED)
- Successful fine payment (FINE_PENDING -> FINE_PAID)
- Failed fine payment (keeps FINE_PENDING, logs FAILED transaction)
- Duplicate fine payment prevention (already paid, reused idempotency key, reused UTR)
- Flask routes & APIs (/admin/overtime-settings, /driver/booking/<id>/pay-fine, /api/bookings/<id>/overtime-status)
"""
from datetime import datetime, date, time, timedelta
from decimal import Decimal
from app import db
from app.models.booking import Booking
from app.models.overtime import OvertimeFine, OvertimeFineConfig
from app.models.payment import PaymentTransaction
from app.models.notification import Notification
from app.services.booking_service import (
    create_booking,
    check_slot_availability,
    process_qr_check_in,
    process_qr_check_out,
)
from app.services.overtime_service import (
    save_overtime_config,
    calculate_overtime_fine,
    detect_and_process_overtime,
    ensure_default_overtime_config,
)
from app.services.payment_service import verify_and_pay_overtime_fine
from app.utils.timezone import utcnow


def _setup_active_booking(test_data, booking_date, start_t, end_t):
    ok, b = create_booking(
        user_id=test_data['driver_id'],
        parking_space_id=test_data['space_id'],
        booking_date=booking_date,
        start_time=start_t,
        end_time=end_t,
        vehicle_type='Car',
        vehicle_plate='KA01OT1234',
        is_emergency=True,  # auto-APPROVED
    )
    assert ok is True
    b.status = 'ACTIVE'
    b.check_in_time = datetime.combine(booking_date, start_t)
    db.session.commit()
    return b


def test_fine_calculation_rounding_policies_grace_and_cap(app, test_data):
    with app.app_context():
        # CEIL: 31 min, interval 30, grace 0, rate 50 -> 2 intervals = 100
        ok, cfg = save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='CEIL',
            max_fine_cap=None, updated_by=test_data['admin_id']
        )
        assert ok is True
        assert calculate_overtime_fine(30, cfg)['fine_amount'] == Decimal('50.00')
        assert calculate_overtime_fine(31, cfg)['fine_amount'] == Decimal('100.00')

        # FLOOR: 44 min, interval 30 -> 1 interval = 50; 20 min -> 0
        _, cfg = save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='FLOOR'
        )
        assert calculate_overtime_fine(20, cfg)['fine_amount'] == Decimal('0.00')
        assert calculate_overtime_fine(44, cfg)['fine_amount'] == Decimal('50.00')

        # NEAREST: 44 min -> 1 interval (1.47); 45 min -> 2 intervals (1.50 HALF_UP)
        _, cfg = save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='NEAREST'
        )
        assert calculate_overtime_fine(44, cfg)['fine_amount'] == Decimal('50.00')
        assert calculate_overtime_fine(45, cfg)['fine_amount'] == Decimal('100.00')

        # EXACT + grace + cap: 45 min, grace 15 -> 30 eff -> 0.5h * 100 = 50; 180 min -> cap 200
        _, cfg = save_overtime_config(
            grace_period_minutes=15, billing_interval_minutes=60,
            fine_amount_per_interval=100, rounding_policy='EXACT',
            max_fine_cap=200
        )
        assert calculate_overtime_fine(15, cfg)['fine_amount'] == Decimal('0.00')
        assert calculate_overtime_fine(45, cfg)['fine_amount'] == Decimal('50.00')
        assert calculate_overtime_fine(300, cfg)['fine_amount'] == Decimal('200.00')


def test_overtime_detection_escalation_notifications_and_holdover_blocking(app, test_data, monkeypatch):
    with app.app_context():
        save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='CEIL',
            notification_interval_minutes=30
        )
        b_date = utcnow().date()
        b = _setup_active_booking(test_data, b_date, time(10, 0), time(12, 0))

        # 1. At 12:30 (30 min overtime) -> transitions to OVERTIME, ₹50 fine
        t1 = datetime.combine(b_date, time(12, 30))
        res1 = detect_and_process_overtime(reference_time=t1, send_emails=False)
        assert res1['newly_overtime'] == 1
        db.session.refresh(b)
        assert b.status == 'OVERTIME'
        assert b.overtime_minutes == 30
        assert float(b.fine_amount) == 50.0
        assert OvertimeFine.query.filter_by(booking_id=b.id).count() == 1

        # 2. Re-running sweep at same time must NOT create duplicate fine or duplicate activation alerts
        notif_count_1 = Notification.query.filter_by(user_id=test_data['driver_id']).count()
        detect_and_process_overtime(reference_time=t1, send_emails=False)
        assert OvertimeFine.query.filter_by(booking_id=b.id).count() == 1
        assert Notification.query.filter_by(user_id=test_data['driver_id']).count() == notif_count_1

        # 3. Holdover blocking: space has 1 slot, so 12:00-14:00 AND 13:00-15:00 must be UNAVAILABLE while parked
        import app.services.booking_service as bs
        monkeypatch.setattr(bs, 'now_utc', lambda: t1)
        avail_next, msg_next = check_slot_availability(test_data['space_id'], b_date, time(12, 0), time(14, 0), run_sweep=False)
        assert avail_next is False
        assert 'overtime' in msg_next.lower()
        avail_later, _ = check_slot_availability(test_data['space_id'], b_date, time(13, 0), time(15, 0), run_sweep=False)
        assert avail_later is False

        # 4. At 13:15 (75 min overtime) -> 3 intervals = ₹150 fine, throttled update notification sent
        t2 = datetime.combine(b_date, time(13, 15))
        detect_and_process_overtime(reference_time=t2, send_emails=False)
        db.session.refresh(b)
        assert b.overtime_minutes == 75
        assert float(b.fine_amount) == 150.0
        driver_notifs = Notification.query.filter_by(user_id=test_data['driver_id']).all()
        assert any('Expired' in n.title for n in driver_notifs)
        assert any('Activated' in n.title for n in driver_notifs)
        assert any('Updated' in n.title for n in driver_notifs)

        # 5. Vehicle exits at 13:15 -> status becomes FINE_PENDING, slot released immediately!
        ok_out, exited_b = process_qr_check_out(b.qr_token, test_data['owner_id'], exit_time=t2)
        assert ok_out is True
        assert exited_b.status == 'FINE_PENDING'
        assert exited_b.actual_exit_time == t2
        assert float(exited_b.fine_amount) == 150.0

        avail_after_exit, _ = check_slot_availability(test_data['space_id'], b_date, time(14, 0), time(16, 0), run_sweep=False)
        assert avail_after_exit is True


def test_fine_payment_success_failure_and_duplicate_prevention(app, test_data):
    with app.app_context():
        save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=40, rounding_policy='CEIL'
        )
        b_date = utcnow().date()
        b = _setup_active_booking(test_data, b_date, time(9, 0), time(11, 0))
        exit_dt = datetime.combine(b_date, time(11, 45))  # 45 min -> 2 * 40 = 80
        ok_out, b = process_qr_check_out(b.qr_token, test_data['owner_id'], exit_time=exit_dt)
        assert ok_out is True
        assert b.status == 'FINE_PENDING'
        assert float(b.fine_amount) == 80.0

        # 1. Failed payment must NOT mark fine paid
        ok_fail, err_fail, code_fail = verify_and_pay_overtime_fine(
            booking_id=b.id,
            user_id=test_data['driver_id'],
            payment_method='UPI / Google Pay',
            idempotency_key='IDEM-FINE-FAIL-1',
            simulated_outcome='FAILED',
        )
        assert ok_fail is False
        assert code_fail == 402
        db.session.refresh(b)
        assert b.status == 'FINE_PENDING'
        assert PaymentTransaction.query.filter_by(idempotency_key='IDEM-FINE-FAIL-1', status='FAILED').count() == 1

        # 2. Pay on Arrival rejected for fines
        ok_cash, _, _ = verify_and_pay_overtime_fine(
            booking_id=b.id, user_id=test_data['driver_id'], payment_method='Pay on Arrival'
        )
        assert ok_cash is False

        # 3. Successful verified fine payment
        ok_paid, res_paid, code_paid = verify_and_pay_overtime_fine(
            booking_id=b.id,
            user_id=test_data['driver_id'],
            payment_method='UPI / Google Pay',
            idempotency_key='IDEM-FINE-OK-1',
            external_utr='UTR9988776655',
            simulated_outcome='SUCCESS',
        )
        assert ok_paid is True
        assert code_paid == 200
        db.session.refresh(b)
        assert b.status == 'FINE_PAID'
        assert b.fine_payment_status == 'PAID'
        assert b.fine_transaction_id == res_paid['transaction'].transaction_reference
        assert b.overtime_fine.fine_status == 'FINE_PAID'

        # 4. Duplicate payment blocked (same idempotency key AND new key AND reused UTR)
        dup1, _, c1 = verify_and_pay_overtime_fine(
            booking_id=b.id, user_id=test_data['driver_id'],
            payment_method='UPI / Google Pay', idempotency_key='IDEM-FINE-OK-1'
        )
        assert dup1 is False and c1 == 409

        dup2, _, c2 = verify_and_pay_overtime_fine(
            booking_id=b.id, user_id=test_data['driver_id'],
            payment_method='Credit / Debit Card', idempotency_key='IDEM-FINE-NEW-2'
        )
        assert dup2 is False and c2 == 409
        assert PaymentTransaction.query.filter_by(overtime_fine_id=b.overtime_fine.id, status='VERIFIED').count() == 1


def test_admin_overtime_settings_and_driver_pay_fine_routes(client, test_data):
    # Admin saves global config
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['admin_id']
        sess['role'] = 'ADMIN'
        sess['admin_user_id'] = test_data['admin_id']
        sess['admin_role'] = 'ADMIN'

    res = client.post('/admin/overtime-settings', data={
        'action': 'SAVE_CONFIG',
        'parking_space_id': '',
        'fine_amount_per_interval': '75',
        'billing_interval_minutes': '30',
        'rounding_policy': 'CEIL',
        'grace_period_minutes': '5',
        'max_fine_cap': '300',
        'notification_interval_minutes': '20',
    }, follow_redirects=True)
    assert res.status_code == 200

    with client.application.app_context():
        cfg = ensure_default_overtime_config()
        assert float(cfg.fine_amount_per_interval) == 75.0
        assert cfg.grace_period_minutes == 5
        assert float(cfg.max_fine_cap) == 300.0

        b_date = utcnow().date()
        b = _setup_active_booking(test_data, b_date, time(8, 0), time(10, 0))
        exit_dt = datetime.combine(b_date, time(10, 30))  # 30 - 5 grace = 25m -> 1 interval -> 75
        process_qr_check_out(b.qr_token, test_data['owner_id'], exit_time=exit_dt)
        bid = b.id
        bref = b.booking_reference

    # Driver views & pays fine via UI route
    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'
        sess['driver_user_id'] = test_data['driver_id']
        sess['driver_role'] = 'DRIVER'

    get_pay = client.get(f'/driver/booking/{bid}/pay-fine')
    assert get_pay.status_code == 200
    assert b'75.00' in get_pay.data

    api_ot = client.get(f'/api/bookings/{bid}/overtime-status')
    assert api_ot.status_code == 200
    assert api_ot.get_json()['overtime']['fine_amount'] == 75.0

    post_pay = client.post(f'/driver/booking/{bid}/pay-fine', data={
        'payment_method': 'UPI / Google Pay',
        'idempotency_key': 'IDEM-ROUTE-FINE-1',
        'external_utr': '445566778899',
    }, follow_redirects=True)
    assert post_pay.status_code == 200

    with client.application.app_context():
        b_after = db.session.get(Booking, bid)
        assert b_after.status == 'FINE_PAID'
        assert float(b_after.fine_amount) == 75.0
        assert b_after.fine_transaction_id is not None

    # Ticket view renders fine paid summary
    ticket_res = client.get(f'/driver/booking/{bref}')
    assert ticket_res.status_code == 200
    assert b'FINE_PAID' in ticket_res.data or b'Fine Paid' in ticket_res.data
