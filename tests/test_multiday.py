"""
Comprehensive tests for Feature 2 (Flexible Multi-Day Booking) &
Feature 3 (Integration between Multi-Day Bookings and Overtime Fines).
"""
import threading
from datetime import datetime, date, time, timedelta
from decimal import Decimal
from app import db
from app.models.parking import ParkingSpace
from app.models.booking import Booking
from app.models.parent_booking import ParentBooking
from app.models.payment import PaymentTransaction
from app.models.user import User
from app.services.booking_service import (
    validate_multi_day_sessions,
    create_multi_day_booking,
    process_qr_check_out,
    approve_parent_booking,
)
from app.services.overtime_service import save_overtime_config
from app.services.payment_service import verify_and_pay_overtime_fine
from app.utils.timezone import utcnow


def test_multiday_5day_daily_rate_and_parent_child_records(app, test_data):
    with app.app_context():
        space = db.session.get(ParkingSpace, test_data['space_id'])
        space.price_per_day = Decimal('100.00')
        space.operating_start = time(6, 0)
        space.operating_end = time(22, 0)
        db.session.commit()

        base_d = utcnow().date() + timedelta(days=2)
        sessions = [
            {'date': (base_d + timedelta(days=i)).strftime('%Y-%m-%d'), 'start_time': '06:00', 'end_time': '22:00', 'is_custom_time': False}
            for i in range(5)
        ]

        ok, result = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=space.id,
            sessions_payload=sessions,
            vehicle_type='Car',
            vehicle_plate='KA01MD5555',
            duration_mode='5_DAYS',
            payment_method='UPI / Google Pay',
            idempotency_key='IDEM-MD-5DAY-1',
        )
        assert ok is True
        parent = result['parent_booking']
        child_sessions = result['sessions']
        txn = result['transaction']

        assert parent.selected_dates_count == 5
        assert float(parent.base_booking_amount) == 500.0
        assert float(parent.total_fine_amount) == 0.0
        assert parent.reserved_slot_number == 1
        assert parent.payment_status == 'PAID'
        assert txn.status == 'VERIFIED'
        assert len(child_sessions) == 5
        assert all(s.parent_booking_id == parent.id for s in child_sessions)
        assert all(s.reserved_slot_number == 1 for s in child_sessions)
        assert all(float(s.total_price) == 100.0 for s in child_sessions)


def test_custom_non_consecutive_dates_max7_duplicates_and_varied_times(app, test_data):
    with app.app_context():
        d0 = utcnow().date() + timedelta(days=1)

        # 1. Reject > 7 dates
        too_many = [
            {'date': (d0 + timedelta(days=i)).strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00'}
            for i in range(8)
        ]
        res8 = validate_multi_day_sessions(test_data['space_id'], too_many, duration_mode='CUSTOM')
        assert res8['ok'] is False
        assert '7' in res8['message']

        # 2. Reject duplicate dates
        dup = [
            {'date': d0.strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00'},
            {'date': d0.strftime('%Y-%m-%d'), 'start_time': '12:00', 'end_time': '14:00'},
        ]
        res_dup = validate_multi_day_sessions(test_data['space_id'], dup, duration_mode='CUSTOM')
        assert res_dup['ok'] is False
        assert 'duplicate' in res_dup['message'].lower()

        # 3. Allow non-consecutive dates with different per-date intervals
        custom_ok = [
            {'date': d0.strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00', 'is_custom_time': True},   # 2h * 30 = 60
            {'date': (d0 + timedelta(days=3)).strftime('%Y-%m-%d'), 'start_time': '14:00', 'end_time': '18:00', 'is_custom_time': True},  # 4h * 30 = 120
            {'date': (d0 + timedelta(days=6)).strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '13:00', 'is_custom_time': True},  # 3h * 30 = 90
        ]
        ok, result = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=custom_ok,
            vehicle_type='SUV',
            vehicle_plate='KA02CU3333',
            duration_mode='CUSTOM',
            payment_method='Credit / Debit Card',
            idempotency_key='IDEM-CUSTOM-3',
        )
        assert ok is True
        assert float(result['parent_booking'].base_booking_amount) == 270.0
        assert len(result['sessions']) == 3

        # Duplicate Pay on Arrival rejected for multi-day
        d_next = d0 + timedelta(days=10)
        ok_cash, err_cash = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[
                {'date': d_next.strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00'},
                {'date': (d_next + timedelta(days=1)).strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00'},
            ],
            vehicle_type='Car',
            vehicle_plate='KA02CASH1',
            duration_mode='2_DAYS',
            payment_method='Pay on Arrival',
        )
        assert ok_cash is False
        assert 'online payment' in err_cash['message'].lower()


def test_multiday_atomic_rollback_on_partial_conflict_and_failed_payment(app, test_data):
    with app.app_context():
        d0 = utcnow().date() + timedelta(days=2)
        d1 = d0 + timedelta(days=1)
        d2 = d0 + timedelta(days=2)

        # Book day 2 first so day 2 conflicts
        ok1, _ = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[{'date': d1.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'}],
            vehicle_type='Car', vehicle_plate='KA01BLK1',
            duration_mode='1_DAY', idempotency_key='IDEM-BLK-1',
        )
        assert ok1 is True

        before_parents = ParentBooking.query.count()
        before_bookings = Booking.query.count()

        # Attempt 3-day booking spanning d0, d1 (conflict!), d2 -> MUST roll back ALL 3
        ok2, err2 = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[
                {'date': d0.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
                {'date': d1.strftime('%Y-%m-%d'), 'start_time': '10:30', 'end_time': '11:30'},
                {'date': d2.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
            ],
            vehicle_type='Car', vehicle_plate='KA01MDFAIL',
            duration_mode='3_DAYS', idempotency_key='IDEM-MD-CONFLICT',
        )
        assert ok2 is False
        assert len(err2['conflicts']) == 1
        assert err2['conflicts'][0]['date'] == d1.strftime('%Y-%m-%d')
        assert ParentBooking.query.count() == before_parents
        assert Booking.query.count() == before_bookings

        # Failed payment on valid future dates must create ZERO booking records
        d5 = d0 + timedelta(days=5)
        d6 = d0 + timedelta(days=6)
        ok_payfail, err_payfail = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[
                {'date': d5.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
                {'date': d6.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
            ],
            vehicle_type='Car', vehicle_plate='KA01PAYFAIL',
            duration_mode='2_DAYS',
            idempotency_key='IDEM-MD-PAYFAIL',
            simulated_outcome='FAILED',
        )
        assert ok_payfail is False
        assert ParentBooking.query.count() == before_parents
        assert Booking.query.count() == before_bookings
        assert PaymentTransaction.query.filter_by(idempotency_key='IDEM-MD-PAYFAIL', status='FAILED').count() == 1


def test_simultaneous_reservation_race_condition_only_one_wins(tmp_path):
    """Spawns 2 concurrent threads competing for the same single slot using a file SQLite DB."""
    from app import create_app, config as cfg_mod

    db_file = tmp_path / "concurrent_test.db"
    class ConcCfg(cfg_mod.Config):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{db_file}"
        PAYMENT_PROVIDER = 'local'
        RAZORPAY_KEY_ID = ''
        RAZORPAY_KEY_SECRET = ''

    cfg_mod.config_dict['_conc_test'] = ConcCfg
    conc_app = create_app('_conc_test')
    try:
        with conc_app.app_context():
            owner = User(name='C Owner', email='co@test.com', phone='7000000001', role='OWNER', owner_status='APPROVED')
            owner.set_password('pass123')
            d1 = User(name='Driver A', email='da@test.com', phone='7000000002', role='DRIVER')
            d1.set_password('pass123')
            d2 = User(name='Driver B', email='db@test.com', phone='7000000003', role='DRIVER')
            d2.set_password('pass123')
            db.session.add_all([owner, d1, d2])
            db.session.commit()
            space = ParkingSpace(
                owner_id=owner.id, title='Single Bay Race Test', description='One slot only',
                address='1 St', locality='Koramangala', city='Bangalore',
                latitude=Decimal('12.93'), longitude=Decimal('77.62'),
                total_slots=1, price_per_hour=Decimal('40.00'),
                operating_start=time(6, 0), operating_end=time(22, 0),
                is_active=True, approval_status='APPROVED',
            )
            db.session.add(space)
            db.session.commit()
            space_id, d1_id, d2_id = space.id, d1.id, d2.id

        target_date = (utcnow().date() + timedelta(days=3)).strftime('%Y-%m-%d')
        barrier = threading.Barrier(2)
        outcomes = []

        def worker(uid, plate, idem):
            with conc_app.app_context():
                barrier.wait()
                ok, res = create_multi_day_booking(
                    user_id=uid,
                    parking_space_id=space_id,
                    sessions_payload=[{'date': target_date, 'start_time': '10:00', 'end_time': '12:00'}],
                    vehicle_type='Car',
                    vehicle_plate=plate,
                    duration_mode='1_DAY',
                    idempotency_key=idem,
                )
                outcomes.append((ok, res))

        t1 = threading.Thread(target=worker, args=(d1_id, 'KA01WIN1', 'IDEM-RACE-1'))
        t2 = threading.Thread(target=worker, args=(d2_id, 'KA01WIN2', 'IDEM-RACE-2'))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        winners = [o for o in outcomes if o[0] is True]
        losers = [o for o in outcomes if o[0] is False]
        assert len(winners) == 1
        assert len(losers) == 1
    finally:
        with conc_app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.config_dict.pop('_conc_test', None)


def test_integration_multiday_with_per_session_overtime_and_parent_rollup(app, test_data):
    with app.app_context():
        save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='CEIL'
        )
        d0 = utcnow().date() + timedelta(days=1)
        d1 = d0 + timedelta(days=1)

        ok, res = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[
                {'date': d0.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
                {'date': d1.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
            ],
            vehicle_type='Car', vehicle_plate='KA05INT99',
            duration_mode='2_DAYS', idempotency_key='IDEM-INT-2DAY',
        )
        assert ok is True
        parent = res['parent_booking']
        s1, s2 = res['sessions'][0], res['sessions'][1]

        # Owner approves entire multi-day group
        ok_app, _ = approve_parent_booking(parent.id, test_data['owner_id'], action='APPROVE')
        assert ok_app is True

        # Day 1 checks in and exits 40 min late (2 intervals -> ₹100 fine)
        s1.status = 'ACTIVE'
        s1.check_in_time = datetime.combine(d0, time(10, 0))
        db.session.commit()
        ok_out1, s1 = process_qr_check_out(s1.qr_token, test_data['owner_id'], exit_time=datetime.combine(d0, time(12, 40)))
        assert ok_out1 is True
        assert s1.status == 'FINE_PENDING'
        assert float(s1.fine_amount) == 100.0

        # Parent booking keeps base amount separate and reflects total_fine_amount & FINE_PENDING
        db.session.refresh(parent)
        assert float(parent.base_booking_amount) == 120.0  # 2 days * 2h * 30
        assert float(parent.total_fine_amount) == 100.0
        assert parent.booking_status == 'FINE_PENDING'

        # Day 2 checks in and exits on time -> COMPLETED with ₹0 fine
        s2.status = 'ACTIVE'
        s2.check_in_time = datetime.combine(d1, time(10, 0))
        db.session.commit()
        ok_out2, s2 = process_qr_check_out(s2.qr_token, test_data['owner_id'], exit_time=datetime.combine(d1, time(12, 0)))
        assert ok_out2 is True
        assert s2.status == 'COMPLETED'
        assert float(s2.fine_amount) == 0.0

        # Day 1 fine still pending -> parent still FINE_PENDING
        db.session.refresh(parent)
        assert parent.booking_status == 'FINE_PENDING'

        # Pay Day 1 fine -> Day 1 becomes FINE_PAID, Parent becomes FINE_PAID
        ok_pay, _, _ = verify_and_pay_overtime_fine(
            booking_id=s1.id, user_id=test_data['driver_id'],
            payment_method='UPI / Google Pay', idempotency_key='IDEM-INT-FINE-1'
        )
        assert ok_pay is True
        db.session.refresh(parent)
        assert parent.booking_status == 'FINE_PAID'
        assert float(parent.base_booking_amount) == 120.0
        assert float(parent.total_fine_amount) == 100.0
        assert parent.paid_fine_amount == 100.0
        assert parent.unpaid_fine_amount == 0.0


def test_multiday_booking_route_and_api_endpoints(client, test_data):
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'
        sess['driver_user_id'] = test_data['driver_id']
        sess['driver_role'] = 'DRIVER'

    d0 = utcnow().date() + timedelta(days=4)
    d1 = d0 + timedelta(days=2)
    sessions = [
        {'date': d0.strftime('%Y-%m-%d'), 'start_time': '09:00', 'end_time': '11:00', 'is_custom_time': True},
        {'date': d1.strftime('%Y-%m-%d'), 'start_time': '13:00', 'end_time': '16:00', 'is_custom_time': True},
    ]

    # Batch availability endpoint
    av = client.post(
        f"/api/parking/{test_data['space_id']}/availability/multi",
        json={'duration_mode': 'CUSTOM', 'sessions': sessions},
    )
    assert av.status_code == 200
    data = av.get_json()
    assert data['ok'] is True
    assert data['total_amount'] == 150.0  # (2h + 3h) * 30

    # Payment initiate endpoint
    init_res = client.post('/api/payment/initiate', json={
        'payment_purpose': 'BOOKING',
        'parking_space_id': test_data['space_id'],
        'duration_mode': 'CUSTOM',
        'sessions': sessions,
        'payment_method': 'UPI / Google Pay',
    })
    assert init_res.status_code == 200
    idem = init_res.get_json()['idempotency_key']

    # Book form submit
    import json
    book_res = client.post(f"/driver/book/{test_data['space_id']}", data={
        'duration_mode': 'CUSTOM',
        'sessions_json': json.dumps(sessions),
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA09RT1234',
        'payment_method': 'UPI / Google Pay',
        'idempotency_key': idem,
    }, follow_redirects=True)
    assert book_res.status_code == 200
    assert b'MULTI-DAY PARENT BOOKING' in book_res.data
    assert b'150.00' in book_res.data

    # Duplicate submit with same idempotency key must be blocked!
    dup_res = client.post(f"/driver/book/{test_data['space_id']}", data={
        'duration_mode': 'CUSTOM',
        'sessions_json': json.dumps(sessions),
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA09RT1234',
        'payment_method': 'UPI / Google Pay',
        'idempotency_key': idem,
    }, follow_redirects=True)
    assert b'Conflict' in dup_res.data or b'Duplicate' in dup_res.data or b'already' in dup_res.data

    # My Bookings page renders multi-day section
    hist = client.get('/driver/bookings')
    assert hist.status_code == 200
    assert b'Multi-Day Bookings' in hist.data

    # Booking page renders all new multi-day controls cleanly
    book_get = client.get(f"/driver/book/{test_data['space_id']}")
    assert book_get.status_code == 200
    for marker in [b'One Day', b'2 Days', b'7 Days', b'Custom Dates', b'Overtime Policy']:
        assert marker in book_get.data

    # Owner & Admin pages render cleanly with HTTP 200
    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = test_data['owner_id']
        sess['role'] = 'OWNER'
        sess['owner_user_id'] = test_data['owner_id']
        sess['owner_role'] = 'OWNER'
        sess['owner_status'] = 'APPROVED'
        sess['owner_role_status'] = 'APPROVED'

    assert client.get('/owner/dashboard').status_code == 200
    assert client.get('/owner/bookings').status_code == 200
    assert client.get('/owner/revenue').status_code == 200

    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = test_data['admin_id']
        sess['role'] = 'ADMIN'
        sess['admin_user_id'] = test_data['admin_id']
        sess['admin_role'] = 'ADMIN'

    assert client.get('/admin/dashboard').status_code == 200
    assert client.get('/admin/bookings').status_code == 200
    assert client.get('/admin/overtime-settings').status_code == 200
