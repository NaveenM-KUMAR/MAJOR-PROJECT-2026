"""
End-to-end notification tests covering ALL 3 roles (DRIVER, OWNER, ADMIN),
including multi-tab session scoping, clickable links, mark-read, mark-all-read,
and live JSON polling endpoint /api/notifications.
"""
from datetime import datetime, time, timedelta
from app import db
from app.models.notification import Notification
from app.models.booking import Booking
from app.services.auth_service import register_user
from app.services.booking_service import (
    create_multi_day_booking,
    approve_parent_booking,
    process_qr_check_in,
    process_qr_check_out,
    update_booking_status,
)
from app.services.overtime_service import save_overtime_config, detect_and_process_overtime
from app.services.payment_service import verify_and_pay_overtime_fine
from app.utils.timezone import utcnow


def _titles_for(uid):
    return [n.title for n in Notification.query.filter_by(user_id=uid).all()]


def test_notifications_all_three_roles_full_lifecycle(app, client, test_data):
    with app.app_context():
        save_overtime_config(
            grace_period_minutes=0, billing_interval_minutes=30,
            fine_amount_per_interval=50, rounding_policy='CEIL',
            notification_interval_minutes=30,
        )

        # 1. Owner registration notifies Admin & Owner
        ok, new_owner = register_user(
            name='New Host', email='newhost@test.com', phone='8888000001',
            password='password123', role='OWNER', owner_address='MG Road'
        )
        assert ok is True
        assert any('Owner Verification' in t for t in _titles_for(test_data['admin_id']))
        assert any('Application Received' in t for t in _titles_for(new_owner.id))

        # 2. Driver registration notifies new Driver
        ok, new_driver = register_user(
            name='New Motorist', email='newdriver@test.com', phone='8888000002',
            password='password123', role='DRIVER'
        )
        assert ok is True
        assert any('Welcome' in t for t in _titles_for(new_driver.id))

        # 3. Multi-day booking creation notifies Driver, Owner, and Admin
        d0 = utcnow().date() + timedelta(days=1)
        d1 = d0 + timedelta(days=1)
        ok, res = create_multi_day_booking(
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            sessions_payload=[
                {'date': d0.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
                {'date': d1.strftime('%Y-%m-%d'), 'start_time': '10:00', 'end_time': '12:00'},
            ],
            vehicle_type='Car',
            vehicle_plate='KA01NF1111',
            duration_mode='2_DAYS',
            idempotency_key='IDEM-NOTIF-MD-1',
        )
        assert ok is True
        parent = res['parent_booking']
        s1 = res['sessions'][0]

        assert any('Multi-Day Booking Submitted' in t for t in _titles_for(test_data['driver_id']))
        assert any('2-Day Booking Request' in t for t in _titles_for(test_data['owner_id']))
        assert any('2-Day Booking' in t for t in _titles_for(test_data['admin_id']))

        # 4. Owner approves group -> Driver notified with valid link
        approve_parent_booking(parent.id, test_data['owner_id'], action='APPROVE')
        assert any('APPROVED' in t for t in _titles_for(test_data['driver_id']))

        # 5. Check-in notifies Driver AND Owner
        ok_in, s1 = process_qr_check_in(s1.qr_token, test_data['owner_id'])
        assert ok_in is True
        assert any('Check-In Successful' in t for t in _titles_for(test_data['driver_id']))
        assert any('Driver Checked In' in t for t in _titles_for(test_data['owner_id']))

        # 6. Overtime activation notifies Driver, Owner, AND Admin
        t_ot1 = datetime.combine(d0, time(12, 30))
        detect_and_process_overtime(reference_time=t_ot1, booking_id=s1.id, send_emails=False)
        assert any('Booking Expired' in t for t in _titles_for(test_data['driver_id']))
        assert any('Overtime Parking Activated' in t for t in _titles_for(test_data['driver_id']))
        assert any('Vehicle in Overtime' in t for t in _titles_for(test_data['owner_id']))
        assert any('Overtime Parking Activated' in t for t in _titles_for(test_data['admin_id']))

        # 7. Overtime escalation notifies Driver AND Owner
        t_ot2 = datetime.combine(d0, time(13, 15))
        detect_and_process_overtime(reference_time=t_ot2, booking_id=s1.id, send_emails=False)
        assert any('Overtime Fine Updated' in t for t in _titles_for(test_data['driver_id']))
        assert any('Overtime Fine Escalated' in t for t in _titles_for(test_data['owner_id']))

        # 8. Exit with pending fine notifies Driver, Owner, AND Admin
        ok_out, s1 = process_qr_check_out(s1.qr_token, test_data['owner_id'], exit_time=t_ot2)
        assert ok_out is True
        assert any('Fine Pending Payment' in t for t in _titles_for(test_data['driver_id']))
        assert any('Fine Pending' in t for t in _titles_for(test_data['owner_id']))
        assert any('Fine Pending Collection' in t for t in _titles_for(test_data['admin_id']))

        # 9. Failed fine payment notifies Driver AND Admin
        verify_and_pay_overtime_fine(
            booking_id=s1.id, user_id=test_data['driver_id'],
            idempotency_key='IDEM-NF-FAIL', simulated_outcome='FAILED'
        )
        assert any('Fine Payment Failed' in t for t in _titles_for(test_data['driver_id']))
        assert any('Fine Payment Failed' in t for t in _titles_for(test_data['admin_id']))

        # 10. Successful fine payment notifies Driver, Owner, AND Admin
        ok_pay, _, _ = verify_and_pay_overtime_fine(
            booking_id=s1.id, user_id=test_data['driver_id'],
            idempotency_key='IDEM-NF-OK', simulated_outcome='SUCCESS'
        )
        assert ok_pay is True
        assert any('Overtime Fine Paid' in t for t in _titles_for(test_data['driver_id']))
        assert any('Overtime Fine Settled' in t for t in _titles_for(test_data['owner_id']))
        assert any('Overtime Fine Paid' in t for t in _titles_for(test_data['admin_id']))

        # Ensure ZERO stale /driver/my_bookings links exist anywhere
        all_links = [n.link for n in Notification.query.all() if n.link]
        assert not any('my_bookings' in l for l in all_links)

        # Grab one unread notification ID per role
        driver_notif_id = Notification.query.filter_by(user_id=test_data['driver_id'], is_read=False).first().id
        owner_notif_id = Notification.query.filter_by(user_id=test_data['owner_id'], is_read=False).first().id
        admin_notif_id = Notification.query.filter_by(user_id=test_data['admin_id'], is_read=False).first().id

    # 11. Simulate multi-tab session holding ALL 3 roles simultaneously (active default = DRIVER)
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

    # Each role notification center renders HTTP 200 with its own alerts
    assert client.get('/driver/notifications').status_code == 200
    assert client.get('/owner/notifications').status_code == 200
    assert client.get('/admin/notifications').status_code == 200

    # Role-scoped JSON API returns independent counts & items per role
    d_api = client.get('/api/notifications?scope=driver').get_json()
    o_api = client.get('/api/notifications?scope=owner').get_json()
    a_api = client.get('/api/notifications?scope=admin').get_json()
    assert d_api['success'] and d_api['unread_count'] > 0
    assert o_api['success'] and o_api['unread_count'] > 0
    assert a_api['success'] and a_api['unread_count'] > 0
    assert all(n['user_id'] == test_data['driver_id'] for n in d_api['notifications'])
    assert all(n['user_id'] == test_data['owner_id'] for n in o_api['notifications'])
    assert all(n['user_id'] == test_data['admin_id'] for n in a_api['notifications'])

    # Marking Owner notification read with scope=owner works even though session['user_id'] was Driver/Admin
    client.post(f'/notifications/mark-read/{owner_notif_id}', data={'scope': 'owner'})
    with app.app_context():
        assert db.session.get(Notification, owner_notif_id).is_read is True
        assert db.session.get(Notification, driver_notif_id).is_read is False
        assert db.session.get(Notification, admin_notif_id).is_read is False

    # Opening a Driver notification marks it read and redirects to a valid internal route (not 404)
    open_resp = client.get(f'/notifications/open/{driver_notif_id}?scope=driver', follow_redirects=False)
    assert open_resp.status_code == 302
    assert open_resp.headers['Location'].startswith('/')
    follow_resp = client.get(open_resp.headers['Location'])
    assert follow_resp.status_code == 200
    with app.app_context():
        assert db.session.get(Notification, driver_notif_id).is_read is True

    # Mark-all-read for Admin clears ONLY Admin unread notifications
    client.post('/notifications/mark-all-read', data={'scope': 'admin'})
    with app.app_context():
        assert Notification.query.filter_by(user_id=test_data['admin_id'], is_read=False).count() == 0
        assert Notification.query.filter_by(user_id=test_data['driver_id'], is_read=False).count() > 0
        assert Notification.query.filter_by(user_id=test_data['owner_id'], is_read=False).count() > 0


def test_review_and_admin_space_toggle_and_new_space_notifications(app, client, test_data):
    # Owner adds a new space -> Admin notified
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['owner_id']
        sess['role'] = 'OWNER'
        sess['owner_user_id'] = test_data['owner_id']
        sess['owner_role'] = 'OWNER'
        sess['owner_status'] = 'APPROVED'
        sess['owner_role_status'] = 'APPROVED'

    resp = client.post('/owner/spaces/add', data={
        'title': 'Notif Test Garage',
        'description': 'Covered spot',
        'address': '42 Test Ave',
        'locality': 'Jayanagar',
        'city': 'Bangalore',
        'latitude': '12.925',
        'longitude': '77.593',
        'parking_type': 'Covered Garage',
        'total_slots': '2',
        'price_per_hour': '35',
        'operating_start': '06:00',
        'operating_end': '22:00',
    }, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        assert any('New Parking Space Listed' in t for t in _titles_for(test_data['admin_id']))

    # Admin toggles space status -> Owner notified
    with client.session_transaction() as sess:
        sess['user_id'] = test_data['admin_id']
        sess['role'] = 'ADMIN'
        sess['admin_user_id'] = test_data['admin_id']
        sess['admin_role'] = 'ADMIN'

    client.post(f"/admin/spaces/{test_data['space_id']}/toggle", follow_redirects=True)
    with app.app_context():
        assert any('Parking Space Inactive' in t for t in _titles_for(test_data['owner_id']))

    # Driver submits review on completed booking -> Owner notified
    with app.app_context():
        b = Booking(
            booking_reference=Booking.generate_reference(),
            user_id=test_data['driver_id'],
            parking_space_id=test_data['space_id'],
            booking_date=utcnow().date() - timedelta(days=1),
            start_time=time(9, 0),
            end_time=time(11, 0),
            duration_hours=2,
            vehicle_type='Car',
            vehicle_plate='KA01RV1111',
            total_price=60,
            status='COMPLETED',
            qr_token=Booking.generate_qr_token(),
        )
        db.session.add(b)
        db.session.commit()
        bid = b.id

    with client.session_transaction() as sess:
        sess['user_id'] = test_data['driver_id']
        sess['role'] = 'DRIVER'
        sess['driver_user_id'] = test_data['driver_id']
        sess['driver_role'] = 'DRIVER'

    client.post(f'/driver/review/{bid}', data={'rating': '5', 'comment': 'Clean and safe!'}, follow_redirects=True)
    with app.app_context():
        assert any('5-Star Review Received' in t for t in _titles_for(test_data['owner_id']))
