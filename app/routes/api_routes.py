from datetime import datetime
import json
from flask import Blueprint, request, jsonify, session, current_app
from app import db
from app.models.parking import ParkingSpace
from app.models.booking import Booking
from app.models.user import User
from app.utils.distance import filter_and_rank_by_distance
from app.services.notification_service import resolve_scoped_user_id
from app.services.booking_service import (
    check_slot_availability,
    validate_multi_day_sessions,
    process_qr_check_in,
    process_qr_check_out,
    auto_cancel_no_shows,
)
from app.services.overtime_service import (
    detect_and_process_overtime,
    get_live_overtime_snapshot,
    get_effective_overtime_config,
)
from app.services.payment_service import (
    initiate_payment_intent,
    generate_upi_payment_details,
    resolve_space_payee,
    is_razorpay_enabled,
    is_razorpay_test_mode,
    create_razorpay_order,
    to_paise,
    _method_key,
    _merge_meta,
)
from app.services.prediction_service import predict_parking_availability
from app.services.analytics_service import get_owner_revenue_analytics, get_admin_system_analytics

api_bp = Blueprint('api', __name__)


@api_bp.route('/parking/nearby')
def api_nearby_parking():
    """Returns ranked nearby parking spaces in JSON format for map rendering."""
    auto_cancel_no_shows()
    detect_and_process_overtime()
    lat = request.args.get('lat', type=float, default=12.9716)
    lng = request.args.get('lng', type=float, default=77.5946)
    radius = request.args.get('radius', type=float, default=25.0)

    spaces = ParkingSpace.query.filter_by(is_active=True, approval_status='APPROVED').all()
    ranked_spaces = filter_and_rank_by_distance(spaces, lat, lng, max_radius_km=radius)

    results = []
    for s in ranked_spaces:
        item = s.to_dict()
        item['distance_km'] = getattr(s, 'distance_km', None)
        item['prediction'] = predict_parking_availability(s.id)
        results.append(item)

    return jsonify({'success': True, 'count': len(results), 'spaces': results})


@api_bp.route('/parking/<int:space_id>/availability')
def api_check_availability(space_id):
    """
    Live asynchronous availability check for a given date/time range.
    Called via AJAX on the booking form as user adjusts hours.
    """
    date_str = request.args.get('date')
    start_time_str = request.args.get('start_time')
    end_time_str = request.args.get('end_time')

    if not date_str or not start_time_str or not end_time_str:
        return jsonify({'success': False, 'message': 'Missing date or time parameters.'}), 400

    try:
        b_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        s_time = datetime.strptime(start_time_str, '%H:%M').time()
        e_time = datetime.strptime(end_time_str, '%H:%M').time()
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date/time format.'}), 400

    if s_time >= e_time:
        return jsonify({'success': False, 'message': 'End time must be after start time.'}), 400

    is_avail, msg = check_slot_availability(space_id, b_date, s_time, e_time)
    prediction = predict_parking_availability(space_id, b_date, s_time)

    return jsonify({
        'success': True,
        'available': is_avail,
        'message': msg,
        'prediction': prediction
    })


@api_bp.route('/parking/<int:space_id>/availability/multi', methods=['POST'])
def api_check_multi_availability(space_id):
    """
    Batch availability & server-side price breakdown for 1..7 selected dates/intervals.
    """
    payload = request.get_json(silent=True) or {}
    sessions = payload.get('sessions', [])
    duration_mode = payload.get('duration_mode', 'CUSTOM')

    result = validate_multi_day_sessions(
        parking_space_id=space_id,
        sessions_payload=sessions,
        duration_mode=duration_mode,
        run_sweep=True,
    )
    # Strip internal datetime/Decimal helper keys before JSON serialization
    result.pop('_parsed_sessions', None)
    result.pop('total_amount_dec', None)
    result['success'] = True
    return jsonify(result)


@api_bp.route('/payment/initiate', methods=['POST'])
def api_initiate_payment():
    """
    Creates a server-issued idempotent payment intent for a booking (1..7 days)
    or an overtime fine, recomputing the payable amount strictly on the server.
    Uses role-scoped session resolution so open Admin/Owner tabs never overwrite
    the Driver's payment identity.
    """
    payload = request.get_json(silent=True) or {}
    user_id, _scope = resolve_scoped_user_id(
        session,
        explicit_scope=payload.get('scope'),
        referrer=request.referrer
    )
    if not user_id:
        return jsonify({'success': False, 'message': 'Authentication required.'}), 401

    actor = db.session.get(User, user_id)
    if not actor or actor.status == 'SUSPENDED':
        return jsonify({'success': False, 'message': 'Account is inactive or suspended.'}), 403

    purpose = (payload.get('payment_purpose') or 'BOOKING').upper()
    payment_method = payload.get('payment_method', 'UPI / Google Pay')
    provider = payload.get('provider', 'generic')

    if purpose == 'OVERTIME_FINE':
        booking_id = payload.get('booking_id')
        booking = db.session.get(Booking, booking_id) if booking_id else None
        if not booking or (booking.user_id != user_id and actor.role != 'ADMIN'):
            return jsonify({'success': False, 'message': 'Booking not found or unauthorized.'}), 404
        if not booking.overtime_fine or booking.status != 'FINE_PENDING':
            return jsonify({'success': False, 'message': 'No pending overtime fine payable for this booking.'}), 400
        payee_vpa, payee_name = resolve_space_payee(booking.parking_space)
        ok, txn_or_err = initiate_payment_intent(
            user_id=user_id,
            payment_purpose='OVERTIME_FINE',
            amount=booking.overtime_fine.fine_amount,
            payment_method=payment_method,
            payee_vpa=payee_vpa,
            booking_id=booking.id,
            parent_booking_id=booking.parent_booking_id,
            overtime_fine_id=booking.overtime_fine.id,
            metadata={'booking_reference': booking.booking_reference, 'parking_space_id': booking.parking_space_id}
        )
        if not ok:
            return jsonify({'success': False, 'message': txn_or_err}), 400
        upi = generate_upi_payment_details(
            amount=txn_or_err.amount,
            booking_ref=f"FINE-{booking.booking_reference}",
            payee_vpa=payee_vpa,
            payee_name=payee_name,
            provider=provider,
            note_prefix="Overtime Fine"
        )
        rzp_payload = None
        if is_razorpay_enabled():
            rzp_ok, order_or_err = create_razorpay_order(
                amount_inr=txn_or_err.amount,
                receipt=txn_or_err.transaction_reference,
                notes={
                    'purpose': 'OVERTIME_FINE',
                    'booking_ref': booking.booking_reference,
                    'user_id': user_id,
                }
            )
            if not rzp_ok:
                txn_or_err.status = 'FAILED'
                txn_or_err.failure_reason = str(order_or_err)[:255]
                db.session.commit()
                return jsonify({'success': False, 'message': order_or_err}), 502
            _merge_meta(txn_or_err, {
                'razorpay_order_id': order_or_err['id'],
                'razorpay_amount_paise': int(order_or_err['amount']),
            })
            txn_or_err.payment_method = 'Razorpay (UPI / Card / NetBanking)'
            db.session.commit()
            rzp_payload = {
                'enabled': True,
                'key_id': current_app.config['RAZORPAY_KEY_ID'],
                'order_id': order_or_err['id'],
                'amount': int(order_or_err['amount']),
                'currency': 'INR',
                'name': 'Community Parking System',
                'description': f"Overtime Fine - {booking.booking_reference}",
                'is_test_mode': is_razorpay_test_mode(),
                'prefill': {
                    'name': actor.name or '',
                    'email': actor.email or '',
                    'contact': actor.phone or '',
                },
            }
        return jsonify({
            'success': True,
            'idempotency_key': txn_or_err.idempotency_key,
            'transaction_reference': txn_or_err.transaction_reference,
            'amount': float(txn_or_err.amount),
            'upi': upi,
            'razorpay': rzp_payload,
        })

    # Booking payment intent
    space_id = payload.get('parking_space_id')
    sessions = payload.get('sessions', [])
    duration_mode = payload.get('duration_mode', '1_DAY')
    if not space_id or not sessions:
        return jsonify({'success': False, 'message': 'Missing parking space or sessions.'}), 400

    validation = validate_multi_day_sessions(
        parking_space_id=space_id,
        sessions_payload=sessions,
        duration_mode=duration_mode,
        run_sweep=True,
    )
    if not validation['ok']:
        return jsonify({
            'success': False,
            'message': validation['message'],
            'conflicts': validation['conflicts'],
        }), 409

    space = db.session.get(ParkingSpace, space_id)
    payee_vpa, payee_name = resolve_space_payee(space)
    ok, txn_or_err = initiate_payment_intent(
        user_id=user_id,
        payment_purpose='BOOKING',
        amount=validation['total_amount_dec'],
        payment_method=payment_method,
        payee_vpa=payee_vpa,
        metadata={'parking_space_id': space_id, 'dates': [s['date'] for s in validation['sessions']]}
    )
    if not ok:
        return jsonify({'success': False, 'message': txn_or_err}), 400

    upi = generate_upi_payment_details(
        amount=txn_or_err.amount,
        booking_ref=txn_or_err.transaction_reference,
        payee_vpa=payee_vpa,
        payee_name=payee_name,
        provider=provider
    )
    rzp_payload = None
    if is_razorpay_enabled() and _method_key(payment_method) != 'CASH':
        rzp_ok, order_or_err = create_razorpay_order(
            amount_inr=txn_or_err.amount,
            receipt=txn_or_err.transaction_reference,
            notes={
                'purpose': 'BOOKING',
                'space_id': space_id,
                'user_id': user_id,
                'days': len(validation['sessions']),
            }
        )
        if not rzp_ok:
            txn_or_err.status = 'FAILED'
            txn_or_err.failure_reason = str(order_or_err)[:255]
            db.session.commit()
            return jsonify({'success': False, 'message': order_or_err}), 502
        _merge_meta(txn_or_err, {
            'razorpay_order_id': order_or_err['id'],
            'razorpay_amount_paise': int(order_or_err['amount']),
        })
        txn_or_err.payment_method = 'Razorpay (UPI / Card / NetBanking)'
        db.session.commit()
        rzp_payload = {
            'enabled': True,
            'key_id': current_app.config['RAZORPAY_KEY_ID'],
            'order_id': order_or_err['id'],
            'amount': int(order_or_err['amount']),
            'currency': 'INR',
            'name': 'Community Parking System',
            'description': f"{space.title[:60]} ({len(validation['sessions'])} day(s))" if space else 'Parking Reservation',
            'is_test_mode': is_razorpay_test_mode(),
            'prefill': {
                'name': actor.name or '',
                'email': actor.email or '',
                'contact': actor.phone or '',
            },
        }
    return jsonify({
        'success': True,
        'idempotency_key': txn_or_err.idempotency_key,
        'transaction_reference': txn_or_err.transaction_reference,
        'amount': float(txn_or_err.amount),
        'reserved_slot_number': validation['reserved_slot_number'],
        'upi': upi,
        'razorpay': rzp_payload,
    })


@api_bp.route('/bookings/<int:booking_id>/overtime-status')
def api_booking_overtime_status(booking_id):
    """Returns real-time server-computed overtime duration and fine amount."""
    user_id, _scope = resolve_scoped_user_id(
        session,
        explicit_scope=request.args.get('scope'),
        referrer=request.referrer
    )
    if not user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    actor = db.session.get(User, user_id)
    if not actor or actor.status == 'SUSPENDED':
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    booking = db.session.get(Booking, booking_id)
    if not booking:
        return jsonify({'success': False, 'message': 'Booking not found'}), 404

    is_allowed = (
        booking.user_id == user_id
        or actor.role == 'ADMIN'
        or (booking.parking_space and booking.parking_space.owner_id == user_id)
    )
    if not is_allowed:
        return jsonify({'success': False, 'message': 'Forbidden'}), 403

    detect_and_process_overtime(booking_id=booking.id)
    db.session.refresh(booking)
    snapshot = get_live_overtime_snapshot(booking)
    return jsonify({'success': True, 'overtime': snapshot})


@api_bp.route('/overtime/config')
def api_overtime_config():
    """Returns active overtime fine policy (optionally scoped to space_id)."""
    space_id = request.args.get('space_id', type=int)
    cfg = get_effective_overtime_config(space_id)
    return jsonify({'success': True, 'config': cfg.to_dict()})


@api_bp.route('/parking/<int:space_id>/predict')
def api_predict_availability(space_id):
    """Returns explainable Smart Availability Prediction."""
    prediction = predict_parking_availability(space_id)
    response_data = {'success': True, 'prediction': prediction}
    if isinstance(prediction, dict):
        response_data.update(prediction)
    return jsonify(response_data)


@api_bp.route('/scanner/verify', methods=['POST'])
def api_verify_qr():
    """Asynchronous endpoint for QR token scanning and verification (OWNER/ADMIN only)."""
    data = request.get_json(silent=True) or {}
    user_id, _scope = resolve_scoped_user_id(
        session,
        explicit_scope=data.get('scope'),
        referrer=request.referrer
    )
    if not user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    actor = db.session.get(User, user_id)
    if not actor or actor.status == 'SUSPENDED':
        return jsonify({'success': False, 'message': 'Account inactive or suspended.'}), 403
    if actor.role not in ('OWNER', 'ADMIN'):
        return jsonify({'success': False, 'message': 'Forbidden: Only parking owners or admins can verify gate QR passes.'}), 403

    token = (data.get('qr_token') or '').strip()
    action_type = (data.get('action_type') or 'CHECK_IN').strip().upper()

    if not token:
        return jsonify({'success': False, 'message': 'Token missing'}), 400
    if action_type not in ('CHECK_IN', 'CHECK_OUT'):
        return jsonify({'success': False, 'message': 'Invalid action type'}), 400

    if action_type == 'CHECK_IN':
        success, res = process_qr_check_in(token, actor.id)
    else:
        success, res = process_qr_check_out(token, actor.id)

    if success:
        msg = f"{'Check-In' if action_type == 'CHECK_IN' else 'Check-Out'} successful!"
        if action_type != 'CHECK_IN' and res.status == 'FINE_PENDING':
            msg += f" Overtime fine pending: ₹{float(res.fine_amount):.2f}."
        return jsonify({
            'success': True,
            'message': msg,
            'booking': res.to_dict()
        })
    status_code = 403 if 'Unauthorized' in str(res) else 400
    return jsonify({'success': False, 'message': str(res)}), status_code


@api_bp.route('/notifications')
def api_notifications():
    """Returns role-scoped unread count and recent notifications for live bell updates across all 3 roles."""
    from app.services.notification_service import resolve_scoped_user_id, get_notifications_payload
    user_id, scope = resolve_scoped_user_id(
        session,
        explicit_scope=request.args.get('scope'),
        referrer=request.referrer
    )
    if not user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    limit = min(50, max(1, request.args.get('limit', type=int, default=8)))
    unread_count, items = get_notifications_payload(user_id, limit=limit)
    return jsonify({
        'success': True,
        'scope': scope,
        'unread_count': unread_count,
        'notifications': [n.to_dict() for n in items]
    })


@api_bp.route('/analytics/owner')
def api_owner_analytics():
    """JSON analytics for dynamic Chart.js rendering."""
    if 'user_id' not in session or session.get('role') != 'OWNER':
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = get_owner_revenue_analytics(session['user_id'])
    return jsonify({'success': True, 'analytics': data})
