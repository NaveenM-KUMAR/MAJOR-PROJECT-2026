import json
from datetime import datetime, date, time
from app.utils.timezone import utcnow
from decimal import Decimal
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify, abort, current_app
from app import db
from app.models.parking import ParkingSpace
from app.models.booking import Booking
from app.models.parent_booking import ParentBooking
from app.models.review import Review
from app.models.user import User
from app.utils.decorators import login_required, role_required
from app.utils.distance import filter_and_rank_by_distance, haversine_distance
from app.services.booking_service import (
    create_booking,
    create_multi_day_booking,
    update_booking_status,
    check_slot_availability,
    process_qr_check_in,
    process_qr_check_out,
    auto_cancel_no_shows,
    cancel_booking_by_driver,
)
from app.services.overtime_service import (
    detect_and_process_overtime,
    get_live_overtime_snapshot,
    get_effective_overtime_config,
)
from app.services.payment_service import (
    generate_upi_payment_details,
    generate_idempotency_key,
    resolve_space_payee,
    verify_and_pay_overtime_fine,
    is_razorpay_enabled,
    is_razorpay_test_mode,
)
from app.services.prediction_service import predict_parking_availability
from app.services.qr_service import generate_qr_base64
from app.services.audit_service import log_audit_event

driver_bp = Blueprint('driver', __name__)


@driver_bp.route('/dashboard')
@login_required
@role_required('DRIVER', 'ADMIN')
def dashboard():
    """Driver Dashboard overview."""
    user_id = session['user_id']
    auto_cancel_no_shows()
    detect_and_process_overtime()

    # Active / Overtime checked-in booking
    active_booking = Booking.query.filter(
        Booking.user_id == user_id,
        Booking.status.in_(('ACTIVE', 'OVERTIME'))
    ).order_by(Booking.status.desc()).first()

    # Any pending overtime fines requiring payment
    pending_fines = Booking.query.filter_by(
        user_id=user_id,
        status='FINE_PENDING'
    ).order_by(Booking.check_out_time.desc()).all()

    # Upcoming confirmed/pending bookings
    upcoming_bookings = Booking.query.filter(
        Booking.user_id == user_id,
        Booking.status.in_(['PENDING', 'UPCOMING', 'APPROVED']),
        Booking.booking_date >= utcnow().date()
    ).order_by(Booking.booking_date.asc(), Booking.start_time.asc()).limit(3).all()

    # Recent completed / fine-paid bookings
    recent_completed = Booking.query.filter(
        Booking.user_id == user_id,
        Booking.status.in_(('COMPLETED', 'FINE_PAID'))
    ).order_by(Booking.created_at.desc()).limit(3).all()

    # Nearby recommended spaces
    recommended_spaces = ParkingSpace.query.filter_by(
        is_active=True,
        approval_status='APPROVED'
    ).limit(4).all()

    # Pre-calculate predictions for recommended spaces
    space_predictions = {}
    for s in recommended_spaces:
        space_predictions[s.id] = predict_parking_availability(s.id)

    # Dynamic active localities from approved spaces
    popular_localities = [
        loc[0] for loc in db.session.query(ParkingSpace.locality)
        .filter(ParkingSpace.is_active == True, ParkingSpace.approval_status == 'APPROVED')
        .distinct().limit(8).all() if loc[0]
    ]

    return render_template(
        'driver/dashboard.html',
        active_booking=active_booking,
        pending_fines=pending_fines,
        upcoming_bookings=upcoming_bookings,
        recent_completed=recent_completed,
        recommended_spaces=recommended_spaces,
        space_predictions=space_predictions,
        popular_localities=popular_localities
    )


@driver_bp.route('/search')
def search():
    """Search parking spaces with location, vehicle type, price, and smart prediction."""
    auto_cancel_no_shows()
    query_locality = request.args.get('locality', '').strip()
    parking_type = request.args.get('parking_type', '')
    vehicle_type = request.args.get('vehicle_type', '')
    max_price = request.args.get('max_price', type=float)
    sort_by = request.args.get('sort_by', 'rating') # rating, price_asc, distance
    
    # User coordinates (if provided via browser geolocation)
    user_lat = request.args.get('lat', type=float)
    user_lng = request.args.get('lng', type=float)

    query = ParkingSpace.query.filter(
        ParkingSpace.is_active == True,
        ParkingSpace.approval_status == 'APPROVED'
    )

    if query_locality:
        query = query.filter(
            (ParkingSpace.locality.ilike(f"%{query_locality}%")) |
            (ParkingSpace.address.ilike(f"%{query_locality}%")) |
            (ParkingSpace.city.ilike(f"%{query_locality}%")) |
            (ParkingSpace.title.ilike(f"%{query_locality}%"))
        )

    if parking_type:
        query = query.filter(ParkingSpace.parking_type == parking_type)

    if vehicle_type:
        query = query.filter(ParkingSpace.vehicle_types.ilike(f"%{vehicle_type}%"))

    if max_price:
        query = query.filter(ParkingSpace.price_per_hour <= max_price)

    spaces = query.all()

    # Proximity sorting if GPS coords available
    if user_lat is not None and user_lng is not None:
        nearby_spaces = filter_and_rank_by_distance(spaces, user_lat, user_lng, max_radius_km=50.0)
        if nearby_spaces:
            spaces = nearby_spaces
        else:
            # If no space is within 50km, still show available spaces ranked by distance so the map is never empty
            spaces = filter_and_rank_by_distance(spaces, user_lat, user_lng, max_radius_km=None)
    else:
        # Default sort
        if sort_by == 'price_asc':
            spaces.sort(key=lambda s: s.price_per_hour)
        elif sort_by == 'price_desc':
            spaces.sort(key=lambda s: s.price_per_hour, reverse=True)
        else: # rating
            spaces.sort(key=lambda s: s.average_rating, reverse=True)

    # Attach smart prediction data for each space
    predictions = {s.id: predict_parking_availability(s.id) for s in spaces}

    return render_template(
        'driver/search.html',
        spaces=spaces,
        predictions=predictions,
        query_locality=query_locality,
        parking_type=parking_type,
        vehicle_type=vehicle_type,
        max_price=max_price,
        sort_by=sort_by,
        user_lat=user_lat,
        user_lng=user_lng
    )


@driver_bp.route('/emergency')
def emergency():
    """
    EMERGENCY PARKING MODE:
    Immediate 1-click GPS-assisted discovery prioritizing the closest available spaces.
    """
    raw_lat = request.args.get('lat', type=float)
    raw_lng = request.args.get('lng', type=float)
    has_user_coords = raw_lat is not None and raw_lng is not None and (-90 <= raw_lat <= 90) and (-180 <= raw_lng <= 180)
    user_lat = raw_lat if has_user_coords else 12.9716  # Default Bangalore center if no GPS
    user_lng = raw_lng if has_user_coords else 77.5946

    # Fetch all active and approved spaces
    spaces = ParkingSpace.query.filter_by(
        is_active=True,
        approval_status='APPROVED'
    ).all()

    # If no explicit GPS provided yet, rank all approved spaces around the first space's city center
    # so users outside Bangalore still see nearby spaces instead of hiding them.
    if not has_user_coords and spaces:
        user_lat = float(spaces[0].latitude)
        user_lng = float(spaces[0].longitude)

    # Rank strictly by distance within 15 km
    nearby_spaces = filter_and_rank_by_distance(spaces, user_lat, user_lng, max_radius_km=15.0)
    if not nearby_spaces and spaces:
        # Fallback to closest available spaces ranked by distance so driver is never stranded
        nearby_spaces = filter_and_rank_by_distance(spaces, user_lat, user_lng, max_radius_km=None)

    # Calculate real-time predictions & immediate availability
    emergency_predictions = {}
    spaces_data = []
    for s in nearby_spaces:
        emergency_predictions[s.id] = predict_parking_availability(s.id)
        d = s.to_dict()
        d['distance_km'] = round(float(getattr(s, 'distance_km', 0.0)), 2)
        spaces_data.append(d)

    return render_template(
        'driver/emergency.html',
        spaces=nearby_spaces,
        spaces_json=spaces_data,
        predictions=emergency_predictions,
        user_lat=user_lat,
        user_lng=user_lng,
        has_user_coords=has_user_coords
    )


@driver_bp.route('/parking/<int:space_id>')
def details(space_id):
    """View full parking space details, rules, live prediction, and reviews."""
    space = db.session.get(ParkingSpace, space_id)
    if not space:
        abort(404)
    prediction = predict_parking_availability(space.id)
    reviews = Review.query.filter_by(parking_space_id=space.id, is_moderated=False).order_by(Review.created_at.desc()).all()

    return render_template(
        'driver/details.html',
        space=space,
        prediction=prediction,
        reviews=reviews
    )


@driver_bp.route('/book/<int:space_id>', methods=['GET', 'POST'])
@login_required
def book(space_id):
    """
    Unified Booking page supporting both single-day and flexible multi-day bookings (max 7 dates),
    custom consecutive/non-consecutive dates, per-date intervals, live conflict detection,
    and server-verified idempotent payment.
    """
    space = db.session.get(ParkingSpace, space_id)
    if not space:
        abort(404)
    is_emergency = request.args.get('emergency', '0') == '1'
    prediction = predict_parking_availability(space.id)
    overtime_cfg = get_effective_overtime_config(space.id)

    payee_vpa, payee_name = resolve_space_payee(space)
    initial_upi = generate_upi_payment_details(space.price_per_hour, payee_vpa=payee_vpa, payee_name=payee_name)
    form_idempotency_key = generate_idempotency_key('BKG')

    def _render_book(**extra):
        return render_template(
            'driver/book.html',
            space=space,
            prediction=prediction,
            overtime_cfg=overtime_cfg,
            is_emergency=is_emergency,
            upi_data=initial_upi,
            idempotency_key=form_idempotency_key,
            razorpay_enabled=is_razorpay_enabled(),
            razorpay_is_test_mode=is_razorpay_test_mode(),
            **extra
        )

    if request.method == 'POST':
        vehicle_type = request.form.get('vehicle_type', 'Car')
        vehicle_plate = request.form.get('vehicle_plate', '').strip()
        payment_method = request.form.get('payment_method', 'UPI / Google Pay')
        idempotency_key = (request.form.get('idempotency_key') or '').strip() or None
        external_utr = (request.form.get('external_utr') or request.form.get('payment_transaction_id') or '').strip() or None
        razorpay_order_id = (request.form.get('razorpay_order_id') or '').strip() or None
        razorpay_payment_id = (request.form.get('razorpay_payment_id') or '').strip() or None
        razorpay_signature = (request.form.get('razorpay_signature') or '').strip() or None
        simulated_outcome = (
            (request.form.get('simulated_payment_outcome') or 'SUCCESS').strip().upper()
            if current_app.config.get('ALLOW_SIMULATED_PAYMENT_OUTCOME', False)
            else 'SUCCESS'
        )
        duration_mode = (request.form.get('duration_mode') or '1_DAY').strip().upper()
        sessions_json = (request.form.get('sessions_json') or '').strip()

        if not vehicle_plate:
            flash('Please enter your vehicle registration number.', 'warning')
            return _render_book()

        sessions_payload = []
        if sessions_json:
            try:
                parsed = json.loads(sessions_json)
                if isinstance(parsed, list):
                    sessions_payload = parsed
            except ValueError:
                flash('Invalid booking schedule data submitted.', 'danger')
                return _render_book()

        if not sessions_payload:
            booking_date_str = request.form.get('booking_date')
            start_time_str = request.form.get('start_time')
            end_time_str = request.form.get('end_time')
            if not booking_date_str or not start_time_str or not end_time_str:
                flash('Please complete all booking fields including date and time.', 'warning')
                return _render_book()
            sessions_payload = [{
                'date': booking_date_str,
                'start_time': start_time_str,
                'end_time': end_time_str,
                'is_custom_time': True,
            }]
            duration_mode = '1_DAY'

        # Note: external_utr from UI only passed if user actually entered a UTR (never fake client-generated TXN ID)
        if external_utr and external_utr.startswith('TXN-'):
            external_utr = None

        success, result = create_multi_day_booking(
            user_id=session['user_id'],
            parking_space_id=space.id,
            sessions_payload=sessions_payload,
            vehicle_type=vehicle_type,
            vehicle_plate=vehicle_plate,
            duration_mode=duration_mode,
            is_emergency=is_emergency,
            payment_method=payment_method,
            idempotency_key=idempotency_key,
            external_utr=external_utr,
            simulated_outcome=simulated_outcome,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )

        if not success:
            conflict_list = result.get('conflicts', [])
            if conflict_list:
                details = "; ".join(f"{c.get('date', '')}: {c.get('reason', '')}" for c in conflict_list[:5])
                flash(f"Booking Conflict: {result['message']} ({details})", 'danger')
            else:
                flash(f"Booking Error: {result['message']}", 'danger')
            return _render_book(booking_conflicts=conflict_list)

        parent = result['parent_booking']
        sessions = result['sessions']
        if len(sessions) > 1:
            flash(
                f"Multi-day booking confirmed! {len(sessions)} daily sessions reserved on Slot #{parent.reserved_slot_number} "
                f"(Parent Ref: {parent.parent_reference}).",
                'success'
            )
            return redirect(url_for('driver.parent_booking_detail', parent_ref=parent.parent_reference))

        flash('Booking and payment confirmed successfully!', 'success')
        return redirect(url_for('driver.booking_ticket', booking_ref=sessions[0].booking_reference))

    return _render_book()


@driver_bp.route('/api/payment/upi-qr')
@login_required
def api_get_upi_qr():
    """Generates dynamic UPI QR code for exact fee calculation and selected provider."""
    space_id = request.args.get('space_id', type=int)
    amount = request.args.get('amount', type=float, default=20.0)
    provider = request.args.get('provider', default='generic')
    
    payee_vpa = "communityparking@cps"
    payee_name = "Community Parking System"
    custom_qr_url = None
    
    if space_id:
        space = db.session.get(ParkingSpace, space_id)
        if space:
            owner = space.owner
            payee_vpa = space.upi_id or (owner.upi_id if owner else None) or payee_vpa
            payee_name = (owner.name if owner and owner.name else None) or space.title[:25]
            if space.upi_qr_image:
                custom_qr_url = url_for('static', filename='uploads/' + space.upi_qr_image)

    from app.services.payment_service import generate_upi_payment_details
    details = generate_upi_payment_details(
        amount=amount,
        payee_vpa=payee_vpa,
        payee_name=payee_name,
        provider=provider
    )
    if custom_qr_url:
        details['custom_qr_url'] = custom_qr_url
    return jsonify(details)



@driver_bp.route('/booking/<string:booking_ref>')
@login_required
def booking_ticket(booking_ref):
    """View digital booking receipt with QR Check-In Ticket, overtime fine details, and GPS directions."""
    booking = Booking.query.filter_by(booking_reference=booking_ref).first_or_404()

    # Ensure current user owns this booking or is admin/owner
    if booking.user_id != session['user_id'] and session.get('role') != 'ADMIN' and booking.parking_space.owner_id != session['user_id']:
        flash('Unauthorized to view this booking ticket.', 'danger')
        return redirect(url_for('driver.my_bookings'))

    detect_and_process_overtime(booking_id=booking.id)
    db.session.refresh(booking)

    qr_image = generate_qr_base64(booking.qr_token)
    overtime_snapshot = get_live_overtime_snapshot(booking)
    parent_booking = booking.parent_booking if booking.parent_booking_id else None

    return render_template(
        'driver/qr_ticket.html',
        booking=booking,
        qr_image=qr_image,
        overtime_snapshot=overtime_snapshot,
        parent_booking=parent_booking
    )


@driver_bp.route('/bookings/group/<string:parent_ref>')
@login_required
def parent_booking_detail(parent_ref):
    """View a multi-day parent booking and all individual daily parking sessions + separate fines."""
    parent = ParentBooking.query.filter_by(parent_reference=parent_ref).first_or_404()
    if parent.user_id != session['user_id'] and session.get('role') != 'ADMIN' and parent.parking_space.owner_id != session['user_id']:
        flash('Unauthorized to view this booking group.', 'danger')
        return redirect(url_for('driver.my_bookings'))

    detect_and_process_overtime()
    db.session.refresh(parent)
    sessions = parent.sessions
    return render_template('driver/parent_booking.html', parent=parent, sessions=sessions)


@driver_bp.route('/booking/<int:booking_id>/pay-fine', methods=['GET', 'POST'])
@login_required
def pay_fine(booking_id):
    """Overtime fine payment checkout reusing the existing UPI QR / Card / Net Banking gateway."""
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)
    if booking.user_id != session['user_id'] and session.get('role') != 'ADMIN':
        flash('Unauthorized to pay this fine.', 'danger')
        return redirect(url_for('driver.my_bookings'))

    detect_and_process_overtime(booking_id=booking.id)
    db.session.refresh(booking)

    fine = booking.overtime_fine
    if not fine:
        flash('No overtime fine is associated with this booking.', 'info')
        return redirect(url_for('driver.booking_ticket', booking_ref=booking.booking_reference))

    if booking.status == 'OVERTIME':
        flash('Please exit / check out from the parking slot first so the final overtime fine can be calculated.', 'warning')
        return redirect(url_for('driver.booking_ticket', booking_ref=booking.booking_reference))

    if fine.fine_payment_status == 'PAID' or booking.status == 'FINE_PAID':
        flash('This overtime fine has already been paid.', 'info')
        return redirect(url_for('driver.booking_ticket', booking_ref=booking.booking_reference))

    payee_vpa, payee_name = resolve_space_payee(booking.parking_space)
    upi_data = generate_upi_payment_details(
        amount=fine.fine_amount,
        booking_ref=f"FINE-{booking.booking_reference}",
        payee_vpa=payee_vpa,
        payee_name=payee_name,
        note_prefix="Overtime Fine"
    )
    idempotency_key = generate_idempotency_key('FINE')

    if request.method == 'POST':
        payment_method = request.form.get('payment_method', 'UPI / Google Pay')
        submitted_idem = (request.form.get('idempotency_key') or '').strip() or None
        external_utr = (request.form.get('external_utr') or '').strip() or None
        razorpay_order_id = (request.form.get('razorpay_order_id') or '').strip() or None
        razorpay_payment_id = (request.form.get('razorpay_payment_id') or '').strip() or None
        razorpay_signature = (request.form.get('razorpay_signature') or '').strip() or None
        simulated_outcome = (
            (request.form.get('simulated_payment_outcome') or 'SUCCESS').strip().upper()
            if current_app.config.get('ALLOW_SIMULATED_PAYMENT_OUTCOME', False)
            else 'SUCCESS'
        )

        ok, res, _code = verify_and_pay_overtime_fine(
            booking_id=booking.id,
            user_id=booking.user_id if session.get('role') == 'ADMIN' else session['user_id'],
            payment_method=payment_method,
            idempotency_key=submitted_idem,
            external_utr=external_utr,
            simulated_outcome=simulated_outcome,
            metadata={'ip': request.remote_addr},
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not ok:
            flash(f"Fine Payment Error: {res}", 'danger')
            return render_template(
                'driver/pay_fine.html',
                booking=booking,
                fine=fine,
                upi_data=upi_data,
                idempotency_key=generate_idempotency_key('FINE'),
                razorpay_enabled=is_razorpay_enabled(),
                razorpay_is_test_mode=is_razorpay_test_mode(),
            )

        txn = res['transaction']
        flash(
            f"Overtime fine of ₹{float(fine.fine_amount):.2f} paid and verified! "
            f"Transaction Ref: {txn.transaction_reference}.",
            'success'
        )
        return redirect(url_for('driver.booking_ticket', booking_ref=booking.booking_reference))

    return render_template(
        'driver/pay_fine.html',
        booking=booking,
        fine=fine,
        upi_data=upi_data,
        idempotency_key=idempotency_key,
        razorpay_enabled=is_razorpay_enabled(),
        razorpay_is_test_mode=is_razorpay_test_mode(),
    )


@driver_bp.route('/bookings')
@login_required
def my_bookings():
    """Driver's comprehensive booking history & status management (single + multi-day + overtime/fines)."""
    user_id = session['user_id']
    auto_cancel_no_shows()
    detect_and_process_overtime()

    bookings = Booking.query.filter_by(user_id=user_id).order_by(Booking.created_at.desc()).all()
    multi_day_groups = ParentBooking.query.filter(
        ParentBooking.user_id == user_id,
        ParentBooking.selected_dates_count > 1
    ).order_by(ParentBooking.created_at.desc()).all()

    active_bookings = [b for b in bookings if b.status in ('ACTIVE', 'OVERTIME')]
    overtime_bookings = [b for b in bookings if b.status == 'OVERTIME']
    upcoming_bookings = [b for b in bookings if b.status in ('PENDING', 'UPCOMING', 'APPROVED')]
    fine_pending_bookings = [b for b in bookings if b.status == 'FINE_PENDING']
    completed_bookings = [b for b in bookings if b.status in ('COMPLETED', 'FINE_PAID')]
    cancelled_bookings = [b for b in bookings if b.status in ('CANCELLED', 'REJECTED')]

    return render_template(
        'driver/my_bookings.html',
        multi_day_groups=multi_day_groups,
        active_bookings=active_bookings,
        overtime_bookings=overtime_bookings,
        upcoming_bookings=upcoming_bookings,
        fine_pending_bookings=fine_pending_bookings,
        completed_bookings=completed_bookings,
        cancelled_bookings=cancelled_bookings
    )


@driver_bp.route('/booking/<int:booking_id>/cancel', methods=['POST'])
@login_required
def cancel_booking(booking_id):
    """Cancels a pending or approved booking before check-in."""
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)
    if booking.user_id != session['user_id'] and session.get('role') != 'ADMIN':
        flash('Unauthorized action.', 'danger')
        return redirect(url_for('driver.my_bookings'))

    reason = request.form.get('cancellation_reason', 'Cancelled by driver').strip()
    if not reason:
        reason = 'Cancelled by driver'

    success, msg = cancel_booking_by_driver(booking_id, session['user_id'], reason=reason)

    if success:
        flash(f"Booking {booking.booking_reference} cancelled successfully. The bay has been released and any prepaid fee has been refunded.", 'success')
    else:
        flash(msg, 'danger')

    return redirect(url_for('driver.my_bookings'))


@driver_bp.route('/review/<int:booking_id>', methods=['POST'])
@login_required
def submit_review(booking_id):
    """Submits 1-5 star review and feedback for a completed booking session."""
    booking = db.session.get(Booking, booking_id)
    if not booking:
        abort(404)
    if booking.user_id != session['user_id']:
        flash('Unauthorized to review this booking.', 'danger')
        return redirect(url_for('driver.my_bookings'))

    if booking.status not in ('COMPLETED', 'FINE_PAID'):
        flash('Reviews can only be submitted for completed parking sessions.', 'warning')
        return redirect(url_for('driver.my_bookings'))

    if booking.review:
        flash('You have already submitted a review for this booking session.', 'info')
        return redirect(url_for('driver.my_bookings'))

    rating = request.form.get('rating', type=int)
    comment = request.form.get('comment', '').strip()

    if not rating or rating < 1 or rating > 5 or not comment:
        flash('Please provide a rating (1 to 5 stars) and a written comment.', 'warning')
        return redirect(url_for('driver.my_bookings'))

    review = Review(
        booking_id=booking.id,
        parking_space_id=booking.parking_space_id,
        user_id=session['user_id'],
        rating=rating,
        comment=comment
    )
    db.session.add(review)

    from app.services.notification_service import notify_user
    driver_user = db.session.get(User, session['user_id'])
    notify_user(
        booking.parking_space.owner_id,
        title=f"New {rating}-Star Review Received",
        message=f"{driver_user.name if driver_user else 'A driver'} rated {booking.parking_space.title}: {rating}/5 — \"{comment[:80]}\".",
        link="/owner/spaces"
    )
    db.session.commit()

    log_audit_event(
        action='REVIEW_SUBMITTED',
        target_entity='Review',
        target_id=review.id,
        details=f"Rating: {rating}/5 for Space {booking.parking_space.title}",
        actor_id=session['user_id']
    )

    flash('Thank you! Your review and rating have been posted.', 'success')
    return redirect(url_for('driver.my_bookings'))


@driver_bp.route('/space-scan/<int:space_id>', methods=['GET', 'POST'])
@login_required
def space_scan(space_id):
    """
    Self-Service Wall QR Scan Terminal for Drivers.
    Triggered when a driver scans the physical QR sticker mounted at the parking space.
    - If user has an ACTIVE booking: executes or prompts Check-Out.
    - If user has an APPROVED or PENDING booking: executes or prompts Check-In.
    - If user recently completed a booking: displays completed receipt and prevents repeated loops.
    - If user has no active/approved booking: prompts with space details and 1-click Instant Reservation.
    """
    space = db.session.get(ParkingSpace, space_id)
    if not space:
        flash(
            f'Parking Space #{space_id} was not found or has been removed. '
            f'Please scan an active bay QR signboard or select a space below.',
            'warning'
        )
        return redirect(url_for('driver.scanner'))
    user_id = session['user_id']
    auto_execute = request.args.get('auto', '').lower() in ['1', 'true', 'yes']

    # Check for confirmed status query param (?status=checked_in or ?status=checked_out)
    # This ensures that refreshing the browser tab preserves the confirmation receipt and NEVER re-triggers auto-actions!
    status_param = request.args.get('status', '').lower()
    ref_param = request.args.get('ref', '')

    if status_param == 'checked_in':
        target_bkg = None
        if ref_param:
            target_bkg = Booking.query.filter_by(booking_reference=ref_param, user_id=user_id).first()
        if not target_bkg:
            target_bkg = Booking.query.filter_by(parking_space_id=space.id, user_id=user_id, status='ACTIVE').first()
        if target_bkg:
            return render_template('driver/space_scan_result.html', space=space, booking=target_bkg, mode='CHECKED_IN')

    if status_param == 'checked_out':
        target_bkg = None
        if ref_param:
            target_bkg = Booking.query.filter_by(booking_reference=ref_param, user_id=user_id).first()
        if not target_bkg:
            target_bkg = Booking.query.filter(
                Booking.parking_space_id == space.id,
                Booking.user_id == user_id,
                Booking.status.in_(('COMPLETED', 'FINE_PENDING', 'FINE_PAID'))
            ).order_by(Booking.check_out_time.desc()).first()
        if target_bkg:
            return render_template('driver/space_scan_result.html', space=space, booking=target_bkg, mode='CHECKED_OUT')

    detect_and_process_overtime()

    # 1. Check if driver currently has an ACTIVE or OVERTIME stay here -> Ready for Check-Out
    active_booking = Booking.query.filter(
        Booking.parking_space_id == space.id,
        Booking.user_id == user_id,
        Booking.status.in_(('ACTIVE', 'OVERTIME'))
    ).first()

    # 2. Check if driver has an APPROVED / UPCOMING reservation ready to enter -> Ready for Check-In
    approved_booking = Booking.query.filter(
        Booking.parking_space_id == space.id,
        Booking.user_id == user_id,
        Booking.status.in_(('APPROVED', 'UPCOMING'))
    ).order_by(Booking.booking_date.asc(), Booking.start_time.asc()).first()

    # 3. Check if driver has a PENDING booking awaiting owner approval (do NOT bypass owner approval)
    if not approved_booking and not active_booking:
        pending_booking = Booking.query.filter_by(
            parking_space_id=space.id,
            user_id=user_id,
            status='PENDING'
        ).order_by(Booking.booking_date.asc(), Booking.start_time.asc()).first()
        if pending_booking:
            flash(
                f"Booking {pending_booking.booking_reference} is still awaiting owner approval before check-in.",
                'warning'
            )

    # 4. Check for recently completed / fine-pending booking
    recent_completed = None
    if not active_booking and not approved_booking:
        recent_completed = Booking.query.filter(
            Booking.parking_space_id == space.id,
            Booking.user_id == user_id,
            Booking.status.in_(('COMPLETED', 'FINE_PENDING', 'FINE_PAID'))
        ).order_by(Booking.check_out_time.desc()).first()

    action = request.form.get('action') if request.method == 'POST' else None
    if auto_execute and not action:
        if active_booking:
            action = 'CHECK_OUT'
        elif approved_booking:
            action = 'CHECK_IN'

    if action == 'CHECK_IN' and approved_booking:
        success, res = process_qr_check_in(approved_booking.qr_token, space.owner_id)
        if success:
            flash(f"Check-In Confirmed! Welcome to {space.title}. Your arrival has been recorded.", 'success')
            return redirect(url_for('driver.space_scan', space_id=space.id, status='checked_in', ref=res.booking_reference))
        else:
            flash(f"Check-In Error: {res}", 'danger')
            return redirect(url_for('driver.space_scan', space_id=space.id))

    elif action == 'CHECK_OUT' and active_booking:
        success, res = process_qr_check_out(active_booking.qr_token, space.owner_id)
        if success:
            if res.status == 'FINE_PENDING':
                flash(
                    f"Check-Out Complete! Overtime detected ({res.overtime_minutes} min). "
                    f"Please pay the overtime fine of ₹{float(res.fine_amount):.2f}.",
                    'warning'
                )
            else:
                flash(f"Check-Out Complete! Total fee: ₹{res.total_price}. Thank you for parking responsibly!", 'success')
            return redirect(url_for('driver.space_scan', space_id=space.id, status='checked_out', ref=res.booking_reference))
        else:
            flash(f"Check-Out Error: {res}", 'danger')
            return redirect(url_for('driver.space_scan', space_id=space.id))

    # GET request evaluation (without auto action or when auto didn't match an active/approved state)
    if active_booking:
        mode = 'ACTIVE' # prompt check-out
        booking = active_booking
    elif approved_booking:
        mode = 'APPROVED' # prompt check-in
        booking = approved_booking
    elif recent_completed:
        mode = 'CHECKED_OUT' # show existing completed checkout state & receipt
        booking = recent_completed
    else:
        mode = 'NO_BOOKING' # prompt walk-up reservation
        booking = None

    return render_template('driver/space_scan_result.html', space=space, booking=booking, mode=mode)


@driver_bp.route('/notifications')
@login_required
@role_required('DRIVER', 'ADMIN')
def notifications():
    """Dedicated Driver Notifications center."""
    from app.models.notification import Notification
    user_id = session['user_id']
    target_user = db.session.get(User, user_id)
    filter_mode = request.args.get('filter', 'all').lower()
    q = Notification.query.filter_by(user_id=user_id)
    if filter_mode == 'unread':
        q = q.filter_by(is_read=False)
    items = q.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(100).all()
    unread_count = Notification.query.filter_by(user_id=user_id, is_read=False).count()
    return render_template(
        'notifications.html',
        target_user=target_user,
        notifications=items,
        unread_count=unread_count,
        filter_mode=filter_mode,
        role_scope='driver',
        role_label='Driver',
        current_endpoint='driver.notifications',
    )


@driver_bp.route('/scanner', methods=['GET', 'POST'])
@login_required
def scanner():
    """
    Driver mobile scanner interface: allows camera scanning of the wall QR code
    or typing the Space ID directly.
    """
    if request.method == 'POST':
        space_id = request.form.get('space_id', type=int)
        if space_id:
            return redirect(url_for('driver.space_scan', space_id=space_id))
        flash('Please provide a valid Space ID from the wall signboard.', 'warning')

    demo_spaces = ParkingSpace.query.filter_by(
        is_active=True,
        approval_status='APPROVED'
    ).order_by(ParkingSpace.id.asc()).limit(3).all()
    return render_template('driver/scanner.html', demo_spaces=demo_spaces)

