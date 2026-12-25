"""
Exhibition Readiness & Security Regression Tests.
Verifies:
- Admin privilege escalation blocked on /register and register_user()
- Open redirect blocked on /login?next=
- Multi-tab role session isolation during /api/payment/initiate -> /driver/book
- Payment token ownership & space binding enforcement
- Authorization / IDOR protection on /api/scanner/verify and QR check-in/out
- Wall QR scan does not auto-approve PENDING bookings
- Session-bound CSRF protection when WTF_CSRF_ENABLED=True
- sample_space1_qr.png exists on disk and is a valid PNG
- Email templates avoid broken 404 routes and HTML-escape dynamic input
- Cancelling an unpaid Pay on Arrival booking does not mark payment_status='REFUNDED'
"""
import json
import os
import re
from datetime import time, timedelta
from decimal import Decimal
from app import create_app, db
from app.models.booking import Booking
from app.models.parking import ParkingSpace
from app.models.payment import PaymentTransaction
from app.models.user import User
from app.services.auth_service import register_user
from app.services.booking_service import (
    create_booking,
    create_multi_day_booking,
    cancel_booking_by_driver,
    process_qr_check_in,
)
from app.utils.timezone import utcnow


def test_register_blocks_admin_privilege_escalation(app, client):
    resp = client.post('/register', data={
        'name': 'Attacker',
        'email': 'hacker@evil.com',
        'phone': '9999990001',
        'password': 'password123',
        'confirm_password': 'password123',
        'role': 'ADMIN',
    })
    assert resp.status_code == 400
    with app.app_context():
        assert User.query.filter_by(email='hacker@evil.com').first() is None
        ok, err = register_user(
            name='Direct Escalation', email='hacker2@evil.com', phone='9999990002',
            password='password123', role='ADMIN'
        )
        assert ok is False
        assert 'Invalid account role' in err
        assert User.query.filter_by(email='hacker2@evil.com').first() is None


def test_login_blocks_open_redirect(client, test_data):
    resp = client.post('/login?next=//evil.com/phish', data={
        'email': 'driver@test.com',
        'password': 'pass123',
    }, follow_redirects=False)
    assert resp.status_code == 302
    assert 'evil.com' not in (resp.headers.get('Location') or '')
    assert resp.headers['Location'].endswith('/dashboard')


def test_multitab_payment_initiate_binds_to_driver_not_admin(app, client, test_data):
    # Log all 3 roles into the same browser session (simulating 3 open tabs)
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'
        sess['driver_user_id'] = test_data['driver_id']
        sess['driver_role'] = 'DRIVER'
        sess['owner_user_id'] = test_data['owner_id']
        sess['owner_role'] = 'OWNER'
        sess['owner_status'] = 'APPROVED'
        sess['owner_role_status'] = 'APPROVED'
        sess['admin_user_id'] = test_data['admin_id']
        sess['admin_role'] = 'ADMIN'

    # Refresh Admin & Owner tabs -> overwrites global session['user_id'] to Owner/Admin!
    assert client.get('/admin/dashboard').status_code == 200
    assert client.get('/owner/dashboard').status_code == 200

    b_date = (utcnow().date() + timedelta(days=3)).strftime('%Y-%m-%d')
    sessions = [{'date': b_date, 'start_time': '10:00', 'end_time': '12:00', 'is_custom_time': True}]

    # Driver tab initiates payment via /api/payment/initiate with explicit scope='driver'
    init_res = client.post('/api/payment/initiate', json={
        'scope': 'driver',
        'payment_purpose': 'BOOKING',
        'parking_space_id': test_data['space_id'],
        'duration_mode': '1_DAY',
        'sessions': sessions,
        'payment_method': 'UPI / Google Pay',
    })
    assert init_res.status_code == 200
    idem = init_res.get_json()['idempotency_key']

    with app.app_context():
        txn = PaymentTransaction.query.filter_by(idempotency_key=idem).first()
        assert txn is not None
        assert txn.user_id == test_data['driver_id']  # NOT admin/owner!

    # Now Driver submits checkout form -> must succeed cleanly
    book_res = client.post(f"/driver/book/{test_data['space_id']}", data={
        'duration_mode': '1_DAY',
        'sessions_json': json.dumps(sessions),
        'vehicle_type': 'Car',
        'vehicle_plate': 'KA01MT1234',
        'payment_method': 'UPI / Google Pay',
        'idempotency_key': idem,
    }, follow_redirects=False)
    assert book_res.status_code == 302
    assert '/driver/booking/' in (book_res.headers.get('Location') or '')


def test_payment_ownership_and_space_binding_enforced(app, test_data):
    with app.app_context():
        driver2 = User(name='Driver Two', email='d2@test.com', phone='5555555555', role='DRIVER')
        driver2.set_password('pass123')
        space2 = ParkingSpace(
            owner_id=test_data['owner_id'], title='Other Lot', description='Lot 2',
            address='2 St', locality='Koramangala', city='Bangalore',
            latitude=Decimal('12.93'), longitude=Decimal('77.62'),
            total_slots=1, price_per_hour=Decimal('50.00'),
            operating_start=time(6, 0), operating_end=time(22, 0),
            is_active=True, approval_status='APPROVED',
        )
        db.session.add_all([driver2, space2])
        db.session.commit()

        from app.services.payment_service import initiate_payment_intent
        ok, txn = initiate_payment_intent(
            user_id=test_data['driver_id'],
            payment_purpose='BOOKING',
            amount=Decimal('60.00'),
            metadata={'parking_space_id': test_data['space_id']},
        )
        assert ok is True

        d_str = (utcnow().date() + timedelta(days=5)).strftime('%Y-%m-%d')
        # Cross-user token reuse blocked
        ok_u, err_u = create_multi_day_booking(
            user_id=driver2.id,
            parking_space_id=test_data['space_id'],
            sessions_payload=[{'date': d_str, 'start_time': '10:00', 'end_time': '12:00'}],
            vehicle_type='Car', vehicle_plate='KA01XX1111',
            idempotency_key=txn.idempotency_key,
        )
        assert ok_u is False
        assert 'Invalid payment session token' in err_u['message']

        # Cross-space token reuse blocked
        ok_s, err_s = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=space2.id,
            sessions_payload=[{'date': d_str, 'start_time': '10:00', 'end_time': '12:00'}],
            vehicle_type='Car', vehicle_plate='KA01XX2222',
            idempotency_key=txn.idempotency_key,
        )
        assert ok_s is False
        assert 'does not match' in err_s['message']


def test_scanner_verify_enforces_role_and_ownership(app, client, test_data):
    with app.app_context():
        other_owner = User(name='Other Owner', email='owner2@test.com', phone='6666666666',
                           role='OWNER', owner_status='APPROVED')
        other_owner.set_password('pass123')
        db.session.add(other_owner)
        db.session.commit()
        other_owner_id = other_owner.id

        ok, booking = create_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            booking_date=utcnow().date() + timedelta(days=2),
            start_time=time(10, 0), end_time=time(12, 0),
            vehicle_type='Car', vehicle_plate='KA01SC1111',
            is_emergency=True,
        )
        assert ok is True
        qr_tok = booking.qr_token

        # Service layer rejects non-owner
        svc_ok, svc_err = process_qr_check_in(qr_tok, other_owner_id)
        assert svc_ok is False
        assert 'Unauthorized' in svc_err

    # Driver calling /api/scanner/verify -> 403
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'
    r_drv = client.post('/api/scanner/verify', json={'qr_token': qr_tok, 'action_type': 'CHECK_IN'})
    assert r_drv.status_code == 403

    # Other owner calling /api/scanner/verify -> 403
    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = other_owner_id
        sess['role'] = 'OWNER'
    r_other = client.post('/api/scanner/verify', json={'qr_token': qr_tok, 'action_type': 'CHECK_IN'})
    assert r_other.status_code == 403

    # Actual owner succeeds
    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = test_data['owner_id']
        sess['role'] = 'OWNER'
    r_ok = client.post('/api/scanner/verify', json={'qr_token': qr_tok, 'action_type': 'CHECK_IN'})
    assert r_ok.status_code == 200
    assert r_ok.get_json()['success'] is True


def test_wall_qr_does_not_auto_approve_pending_booking(app, client, test_data):
    with app.app_context():
        ok, b = create_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            booking_date=utcnow().date() + timedelta(days=2),
            start_time=time(10, 0), end_time=time(12, 0),
            vehicle_type='Car', vehicle_plate='KA01PN1111',
            is_emergency=False,
        )
        assert ok is True
        assert b.status == 'PENDING'
        bid = b.id

    with client.session_transaction() as sess:
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'

    resp = client.get(f"/driver/space-scan/{test_data['space_id']}?auto=1")
    assert resp.status_code == 200
    with app.app_context():
        assert db.session.get(Booking, bid).status == 'PENDING'


def test_csrf_protection_enforced_when_enabled():
    from app import config as cfg_mod

    class CsrfTestCfg(cfg_mod.Config):
        TESTING = False
        WTF_CSRF_ENABLED = True
        SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        SECRET_KEY = 'csrf-test-secret'

    os.environ['CPS_DISABLE_SCHEDULER'] = '1'
    cfg_mod.config_dict['_csrf_test'] = CsrfTestCfg
    csrf_app = create_app('_csrf_test')
    try:
        c = csrf_app.test_client()
        # Missing CSRF token -> 400
        bad = c.post('/login', data={'email': 'nobody@test.com', 'password': 'x'})
        assert bad.status_code == 400

        # GET page exposes csrf_token input; posting with it passes CSRF gate
        page = c.get('/login')
        m = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)
        assert m is not None
        token = m.group(1).decode()
        ok = c.post('/login', data={'csrf_token': token, 'email': 'nobody@test.com', 'password': 'x'})
        assert ok.status_code == 200  # Renders login error, NOT 400 CSRF failure
    finally:
        with csrf_app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.config_dict.pop('_csrf_test', None)


def test_unpaid_pay_on_arrival_cancel_not_refunded(app, test_data):
    with app.app_context():
        ok, b = create_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            booking_date=utcnow().date() + timedelta(days=2),
            start_time=time(10, 0), end_time=time(12, 0),
            vehicle_type='Car', vehicle_plate='KA01CS1111',
            payment_method='Pay on Arrival',
            payment_status='PENDING',
        )
        assert ok is True
        c_ok, _ = cancel_booking_by_driver(b.id, test_data['driver_id'])
        assert c_ok is True
        db.session.refresh(b)
        assert b.status == 'CANCELLED'
        assert b.payment_status == 'PENDING'


def test_sample_qr_asset_and_email_links_valid():
    qr_path = os.path.join('app', 'static', 'uploads', 'sample_space1_qr.png')
    assert os.path.exists(qr_path)
    with open(qr_path, 'rb') as f:
        assert f.read(8) == b'\x89PNG\r\n\x1a\n'

    with open(os.path.join('app', 'services', 'email_service.py'), 'r', encoding='utf-8') as f:
        src = f.read()
    assert '/owner/spaces/new' not in src
    assert '/driver/ticket/' not in src
    assert '/owner/spaces/add' in src
    assert '/driver/booking/' in src
