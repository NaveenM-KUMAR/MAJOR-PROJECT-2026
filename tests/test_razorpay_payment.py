"""
Unit & security tests for Razorpay Test/Live payment integration.
Uses mocked Razorpay API calls so tests remain fast, offline, and deterministic.
"""
import hashlib
import hmac
import json
from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from app import create_app, db
from app.models.booking import Booking
from app.models.overtime import OvertimeFine
from app.models.parking import ParkingSpace
from app.models.payment import PaymentTransaction
from app.models.user import User
from app.utils.timezone import utcnow


def _sign(secret, order_id, payment_id):
    return hmac.new(secret.encode('utf-8'), f"{order_id}|{payment_id}".encode('utf-8'), hashlib.sha256).hexdigest()


def _make_razorpay_app():
    app = create_app('testing')
    app.config['PAYMENT_PROVIDER'] = 'razorpay'
    app.config['RAZORPAY_KEY_ID'] = 'rzp_test_ABC1234567890'
    app.config['RAZORPAY_KEY_SECRET'] = 'test_secret_key_for_unit_tests'
    with app.app_context():
        db.create_all()
        owner = User(name='Owner RZP', email='owner@rzp.test', phone='9800000001', role='OWNER', owner_status='APPROVED', status='ACTIVE')
        owner.set_password('pass123')
        driver = User(name='Driver RZP', email='driver@rzp.test', phone='9800000002', role='DRIVER', status='ACTIVE')
        driver.set_password('pass123')
        db.session.add_all([owner, driver])
        db.session.commit()

        space = ParkingSpace(
            owner_id=owner.id,
            title='Razorpay Test Lot',
            description='Test parking lot for Razorpay verification',
            address='MG Road',
            locality='Kodialbail',
            city='Mangalore',
            latitude=12.876,
            longitude=74.843,
            parking_type='Open Lot',
            vehicle_types='Car',
            total_slots=2,
            price_per_hour=Decimal('50.00'),
            operating_start=time(6, 0),
            operating_end=time(23, 0),
            available_days='Mon,Tue,Wed,Thu,Fri,Sat,Sun',
            is_active=True,
            approval_status='APPROVED',
        )
        db.session.add(space)
        db.session.commit()
        ids = {'owner_id': owner.id, 'driver_id': driver.id, 'space_id': space.id}
    return app, ids


def _login_driver(client, driver_id):
    with client.session_transaction() as sess:
        sess['user_id'] = driver_id
        sess['role'] = 'DRIVER'
        sess['user_name'] = 'Driver RZP'


def test_razorpay_checkout_ui_and_no_secret_leak():
    app, ids = _make_razorpay_app()
    client = app.test_client()
    _login_driver(client, ids['driver_id'])

    page = client.get(f"/driver/book/{ids['space_id']}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'checkout.razorpay.com/v1/checkout.js' in html
    assert 'TEST MODE' in html
    assert 'success@razorpay' in html
    assert 'Test 1-Click Verification' not in html
    assert app.config['RAZORPAY_KEY_SECRET'] not in html

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    fake_order = {'id': 'order_TestOrder00001', 'amount': 10000, 'currency': 'INR'}
    with patch('app.services.payment_service.get_razorpay_client') as mock_client:
        mock_client.return_value.order.create.return_value = fake_order
        resp = client.post('/api/payment/initiate', json={
            'scope': 'driver',
            'payment_purpose': 'BOOKING',
            'parking_space_id': ids['space_id'],
            'duration_mode': '1_DAY',
            'sessions': [{'date': tomorrow, 'start_time': '10:00', 'end_time': '12:00', 'is_custom_time': True}],
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        })
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['success'] is True
    assert body['razorpay']['enabled'] is True
    assert body['razorpay']['key_id'] == 'rzp_test_ABC1234567890'
    assert body['razorpay']['order_id'] == 'order_TestOrder00001'
    assert body['razorpay']['amount'] == 10000
    assert app.config['RAZORPAY_KEY_SECRET'] not in json.dumps(body)


def test_razorpay_booking_verification_and_tamper_guards():
    app, ids = _make_razorpay_app()
    client = app.test_client()
    _login_driver(client, ids['driver_id'])
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    # 1. Bypassing Razorpay on online booking must fail and create no booking
    bypass = client.post(f"/driver/book/{ids['space_id']}", data={
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA19AB1111',
        'payment_method': 'UPI / Google Pay',
        'booking_date': tomorrow,
        'start_time': '10:00',
        'end_time': '12:00',
    }, follow_redirects=False)
    assert bypass.status_code == 200
    with app.app_context():
        assert Booking.query.count() == 0
        assert PaymentTransaction.query.filter_by(status='FAILED').count() == 1

    # 2. Create real-shaped server order
    order_id = 'order_TestOrder00002'
    payment_id = 'pay_TestPay0000002'
    with patch('app.services.payment_service.get_razorpay_client') as mock_client:
        mock_client.return_value.order.create.return_value = {'id': order_id, 'amount': 10000, 'currency': 'INR'}
        init_resp = client.post('/api/payment/initiate', json={
            'scope': 'driver',
            'payment_purpose': 'BOOKING',
            'parking_space_id': ids['space_id'],
            'duration_mode': '1_DAY',
            'sessions': [{'date': tomorrow, 'start_time': '10:00', 'end_time': '12:00', 'is_custom_time': True}],
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        }).get_json()

    idem_key = init_resp['idempotency_key']

    # 3. Bad signature must fail and create no booking
    bad_sig_resp = client.post(f"/driver/book/{ids['space_id']}", data={
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA19AB1111',
        'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        'idempotency_key': idem_key,
        'booking_date': tomorrow,
        'start_time': '10:00',
        'end_time': '12:00',
        'razorpay_order_id': order_id,
        'razorpay_payment_id': payment_id,
        'razorpay_signature': 'deadbeef_invalid_sig',
    }, follow_redirects=False)
    assert bad_sig_resp.status_code == 200
    with app.app_context():
        assert Booking.query.count() == 0

    # 4. Valid order + valid HMAC signature + matching API payment succeeds
    order_id_ok = 'order_TestOrder00003'
    payment_id_ok = 'pay_TestPay0000003'
    sig_ok = _sign(app.config['RAZORPAY_KEY_SECRET'], order_id_ok, payment_id_ok)
    with patch('app.services.payment_service.get_razorpay_client') as mock_client:
        mock_client.return_value.order.create.return_value = {'id': order_id_ok, 'amount': 10000, 'currency': 'INR'}
        init_ok = client.post('/api/payment/initiate', json={
            'scope': 'driver',
            'payment_purpose': 'BOOKING',
            'parking_space_id': ids['space_id'],
            'duration_mode': '1_DAY',
            'sessions': [{'date': tomorrow, 'start_time': '10:00', 'end_time': '12:00', 'is_custom_time': True}],
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        }).get_json()

        mock_client.return_value.payment.fetch.return_value = {
            'id': payment_id_ok,
            'order_id': order_id_ok,
            'amount': 10000,
            'currency': 'INR',
            'status': 'captured',
            'method': 'upi',
        }
        ok_resp = client.post(f"/driver/book/{ids['space_id']}", data={
            'vehicle_type': 'Car',
            'vehicle_plate': 'KA19AB2222',
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
            'idempotency_key': init_ok['idempotency_key'],
            'booking_date': tomorrow,
            'start_time': '10:00',
            'end_time': '12:00',
            'razorpay_order_id': order_id_ok,
            'razorpay_payment_id': payment_id_ok,
            'razorpay_signature': sig_ok,
        }, follow_redirects=False)
    assert ok_resp.status_code == 302
    with app.app_context():
        b = Booking.query.first()
        assert b is not None
        assert b.payment_status == 'PAID'
        assert b.payment_transaction_id == payment_id_ok
        txn = PaymentTransaction.query.filter_by(transaction_reference=payment_id_ok).first()
        assert txn is not None and txn.status == 'VERIFIED' and txn.external_utr == payment_id_ok

    # 5. Replaying the same payment_id on a new order must be rejected
    order_id_replay = 'order_TestOrder00004'
    sig_replay = _sign(app.config['RAZORPAY_KEY_SECRET'], order_id_replay, payment_id_ok)
    with patch('app.services.payment_service.get_razorpay_client') as mock_client:
        mock_client.return_value.order.create.return_value = {'id': order_id_replay, 'amount': 10000, 'currency': 'INR'}
        init_replay = client.post('/api/payment/initiate', json={
            'scope': 'driver',
            'payment_purpose': 'BOOKING',
            'parking_space_id': ids['space_id'],
            'duration_mode': '1_DAY',
            'sessions': [{'date': tomorrow, 'start_time': '14:00', 'end_time': '16:00', 'is_custom_time': True}],
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        }).get_json()
        replay_resp = client.post(f"/driver/book/{ids['space_id']}", data={
            'vehicle_type': 'Car',
            'vehicle_plate': 'KA19AB3333',
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
            'idempotency_key': init_replay['idempotency_key'],
            'booking_date': tomorrow,
            'start_time': '14:00',
            'end_time': '16:00',
            'razorpay_order_id': order_id_replay,
            'razorpay_payment_id': payment_id_ok,
            'razorpay_signature': sig_replay,
        }, follow_redirects=False)
    assert replay_resp.status_code == 200
    with app.app_context():
        assert Booking.query.count() == 1


def test_razorpay_pay_at_gate_still_works_single_day():
    app, ids = _make_razorpay_app()
    client = app.test_client()
    _login_driver(client, ids['driver_id'])
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    resp = client.post(f"/driver/book/{ids['space_id']}", data={
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA19CD4444',
        'payment_method': 'Pay on Arrival',
        'booking_date': tomorrow,
        'start_time': '09:00',
        'end_time': '10:00',
    }, follow_redirects=False)
    assert resp.status_code == 302
    with app.app_context():
        b = Booking.query.first()
        assert b is not None and b.payment_status == 'PENDING'


def test_razorpay_overtime_fine_settlement():
    app, ids = _make_razorpay_app()
    client = app.test_client()
    _login_driver(client, ids['driver_id'])

    with app.app_context():
        now = utcnow()
        b = Booking(
            booking_reference='CPS-2026-RZP001',
            user_id=ids['driver_id'],
            parking_space_id=ids['space_id'],
            booking_date=date.today(),
            start_time=time(9, 0),
            end_time=time(10, 0),
            duration_hours=1.0,
            vehicle_type='Car',
            vehicle_plate='KA19EF5555',
            total_price=Decimal('50.00'),
            payment_status='PAID',
            payment_method='Razorpay (UPI)',
            qr_token='QR-TEST-RZP001',
            status='FINE_PENDING',
            overtime_minutes=30,
            fine_amount=Decimal('40.00'),
            fine_payment_status='UNPAID',
        )
        db.session.add(b)
        db.session.flush()
        fine = OvertimeFine(
            booking_id=b.id,
            user_id=ids['driver_id'],
            parking_space_id=ids['space_id'],
            scheduled_end_at=now - timedelta(minutes=30),
            actual_exit_at=now,
            overtime_minutes=30,
            billable_intervals=1,
            applied_interval_minutes=30,
            applied_rate_per_interval=Decimal('40.00'),
            applied_grace_minutes=0,
            applied_rounding_policy='CEIL',
            fine_amount=Decimal('40.00'),
            fine_status='FINE_PENDING',
            fine_payment_status='UNPAID',
        )
        db.session.add(fine)
        db.session.commit()
        booking_id = b.id

    fine_page = client.get(f"/driver/booking/{booking_id}/pay-fine")
    assert fine_page.status_code == 200
    assert 'Razorpay Secure Checkout' in fine_page.get_data(as_text=True)
    assert app.config['RAZORPAY_KEY_SECRET'] not in fine_page.get_data(as_text=True)

    order_id = 'order_FineOrder00001'
    payment_id = 'pay_FinePay0000001'
    sig = _sign(app.config['RAZORPAY_KEY_SECRET'], order_id, payment_id)

    with patch('app.services.payment_service.get_razorpay_client') as mock_client:
        mock_client.return_value.order.create.return_value = {'id': order_id, 'amount': 4000, 'currency': 'INR'}
        init_fine = client.post('/api/payment/initiate', json={
            'scope': 'driver',
            'payment_purpose': 'OVERTIME_FINE',
            'booking_id': booking_id,
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
        }).get_json()
        assert init_fine['success'] is True and init_fine['razorpay']['amount'] == 4000

        mock_client.return_value.payment.fetch.return_value = {
            'id': payment_id,
            'order_id': order_id,
            'amount': 4000,
            'currency': 'INR',
            'status': 'captured',
            'method': 'upi',
        }
        pay_resp = client.post(f"/driver/booking/{booking_id}/pay-fine", data={
            'payment_method': 'Razorpay (UPI / Card / NetBanking)',
            'idempotency_key': init_fine['idempotency_key'],
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': sig,
        }, follow_redirects=False)

    assert pay_resp.status_code == 302
    with app.app_context():
        b = db.session.get(Booking, booking_id)
        assert b.status == 'FINE_PAID'
        assert b.fine_payment_status == 'PAID'
        assert b.fine_transaction_id == payment_id
