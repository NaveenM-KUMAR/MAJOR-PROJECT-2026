import threading
from datetime import datetime, date, time, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from app import db
from app.utils.timezone import utcnow

from app.models.booking import Booking
from app.models.parent_booking import ParentBooking
from app.models.parking import ParkingSpace
from app.models.user import User
from app.models.notification import Notification
from app.services.notification_service import notify_user, notify_admins
from app.services.audit_service import log_audit_event

# Process-level mutex complements MySQL SELECT ... FOR UPDATE for SQLite threaded deployments
_SPACE_TXN_LOCK = threading.RLock()

OCCUPYING_STATUSES = ('PENDING', 'UPCOMING', 'APPROVED', 'ACTIVE', 'OVERTIME')
MAX_MULTI_DAY_DATES = 7
WEEKDAY_CODES = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')


def now_utc():
    return utcnow()


def _lock_parking_space(parking_space_id):
    """Acquires row lock on MySQL; on SQLite caller already holds _SPACE_TXN_LOCK."""
    query = ParkingSpace.query.filter_by(id=parking_space_id)
    if db.engine.dialect.name == 'mysql':
        query = query.with_for_update()
    return query.first()


def _is_day_available(parking, booking_date):
    if not parking.available_days:
        return True
    allowed = {d.strip().lower()[:3] for d in parking.available_days.split(',') if d.strip()}
    if not allowed:
        return True
    day_code = WEEKDAY_CODES[booking_date.weekday()].lower()
    return day_code in allowed


def _get_conflicting_bookings(parking_space_id, booking_date, start_time, end_time, exclude_booking_id=None, reference_time=None):
    """
    Returns all bookings that occupy capacity for [start_time, end_time] on booking_date.
    Includes:
    1. Regular overlapping bookings in OCCUPYING_STATUSES (PENDING, UPCOMING, APPROVED, ACTIVE, OVERTIME).
    2. Holdover vehicles that are still physically parked past their end time (actual_exit_time IS NULL)
       so occupied slots remain unavailable until actual vehicle exit!
    """
    current_dt = reference_time or now_utc()
    req_start_dt = datetime.combine(booking_date, start_time)
    req_end_dt = datetime.combine(booking_date, end_time)

    # 1. Direct time overlap on the requested date
    query = Booking.query.filter(
        Booking.parking_space_id == parking_space_id,
        Booking.booking_date == booking_date,
        Booking.status.in_(OCCUPYING_STATUSES),
        Booking.start_time < end_time,
        Booking.end_time > start_time
    )
    if exclude_booking_id:
        query = query.filter(Booking.id != exclude_booking_id)

    conflicts = list(query.all())
    conflict_ids = {b.id for b in conflicts}

    # 2. Overtime holdover check: parked vehicles without actual_exit_time whose end time passed
    holdover_q = Booking.query.filter(
        Booking.parking_space_id == parking_space_id,
        Booking.status.in_(('ACTIVE', 'OVERTIME')),
        Booking.check_in_time.isnot(None),
        Booking.check_out_time.is_(None),
        Booking.actual_exit_time.is_(None),
    )
    if exclude_booking_id:
        holdover_q = holdover_q.filter(Booking.id != exclude_booking_id)

    for hb in holdover_q.all():
        if hb.id in conflict_ids:
            continue
        hb_end = hb.scheduled_end_at
        if hb.status == 'OVERTIME' or current_dt > hb_end:
            # While physically parked past expiry, vehicle holds its bay across today until actual exit
            if hb.booking_date <= booking_date <= current_dt.date():
                # Block any session whose end is after the parked vehicle's check-in / start
                if req_end_dt > hb.scheduled_start_at:
                    conflicts.append(hb)
                    conflict_ids.add(hb.id)

    return conflicts


def _assign_consistent_slot(space, session_conflicts_list):
    """
    Finds a single logical bay number (1..space.total_slots) that is free across ALL
    sessions in a booking batch. Returns (slot_number_or_None, has_capacity_bool).
    """
    total_slots = max(1, int(space.total_slots or 1))
    occupied_across_all = set()

    for conflicts in session_conflicts_list:
        if len(conflicts) >= total_slots:
            return None, False
        for b in conflicts:
            if b.reserved_slot_number and 1 <= b.reserved_slot_number <= total_slots:
                occupied_across_all.add(b.reserved_slot_number)

    # Prefer a slot number unused on every selected date
    for candidate in range(1, total_slots + 1):
        if candidate not in occupied_across_all:
            return candidate, True

    # If aggregate capacity is available on every single date (e.g., fragmented existing bookings
    # across different slot numbers on different dates), still report conflict unless a single slot
    # can stay reserved consistently when total_slots > 1.
    if total_slots == 1:
        return None, False
    return None, False


def _run_maintenance_precheck():
    """Safely sweeps overdue no-shows & overtime before checking slot availability."""
    try:
        auto_cancel_no_shows()
    except Exception:
        pass
    try:
        from app.services.overtime_service import detect_and_process_overtime
        detect_and_process_overtime()
    except Exception:
        pass


def check_slot_availability(parking_space_id, booking_date, start_time, end_time, exclude_booking_id=None, run_sweep=True):
    """
    CRITICAL ANTI-DOUBLE-BOOKING & OVERTIME HOLDOVER ENGINE:
    Validates whether [start_time, end_time] on booking_date has open capacity (< total_slots),
    including vehicles currently in OVERTIME that have not exited yet.
    """
    if run_sweep:
        _run_maintenance_precheck()

    parking = db.session.get(ParkingSpace, parking_space_id)
    if not parking or not parking.is_active or parking.approval_status != 'APPROVED':
        return False, "Parking space is inactive, suspended, or unapproved."

    if start_time >= end_time:
        return False, "End time must be after start time."

    if not _is_day_available(parking, booking_date):
        return False, f"Parking space is not open on {booking_date.strftime('%A')}."

    if start_time < parking.operating_start or end_time > parking.operating_end:
        return False, (
            f"Requested time is outside operating hours "
            f"({parking.operating_start.strftime('%H:%M')} to {parking.operating_end.strftime('%H:%M')})."
        )

    conflicts = _get_conflicting_bookings(
        parking_space_id, booking_date, start_time, end_time,
        exclude_booking_id=exclude_booking_id
    )
    available_slots = parking.total_slots - len(conflicts)

    if available_slots <= 0:
        has_overtime = any(b.status == 'OVERTIME' for b in conflicts)
        if has_overtime:
            return False, (
                f"All {parking.total_slots} slot(s) are currently occupied (including an active overtime vehicle awaiting exit)."
            )
        return False, f"All {parking.total_slots} slot(s) for this parking space are booked during the selected time period."

    return True, f"{available_slots} slot(s) available."


def calculate_session_price(space, start_time, end_time, use_daily_rate=False):
    """
    Computes server-authoritative duration & fee for a single daily session.
    Uses space.price_per_day when use_daily_rate=True and price_per_day is configured;
    otherwise uses space.price_per_hour * duration_hours.
    """
    dummy_date = date(2026, 1, 1)
    dt_start = datetime.combine(dummy_date, start_time)
    dt_end = datetime.combine(dummy_date, end_time)
    duration_hours = Decimal(str(round((dt_end - dt_start).total_seconds() / 3600.0, 2)))

    op_start_dt = datetime.combine(dummy_date, space.operating_start)
    op_end_dt = datetime.combine(dummy_date, space.operating_end)
    full_op_hours = max(1.0, (op_end_dt - op_start_dt).total_seconds() / 3600.0)
    is_full_day_window = float(duration_hours) >= (full_op_hours - 0.01)

    if use_daily_rate and space.price_per_day is not None and float(space.price_per_day) > 0:
        amount = Decimal(str(space.price_per_day)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        rate_basis = 'DAILY_RATE'
        unit_rate = amount
    else:
        hourly = Decimal(str(space.price_per_hour)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        amount = (hourly * duration_hours).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if amount < Decimal('1.00'):
            amount = hourly
        rate_basis = 'HOURLY_RATE'
        unit_rate = hourly

    return {
        'duration_hours': duration_hours,
        'amount': amount,
        'rate_basis': rate_basis,
        'unit_rate': unit_rate,
        'is_full_day_window': is_full_day_window,
    }


def _parse_date_val(val):
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    return datetime.strptime(str(val).strip(), '%Y-%m-%d').date()


def _parse_time_val(val):
    if isinstance(val, time):
        return val
    raw = str(val).strip()
    if len(raw) == 8:
        return datetime.strptime(raw, '%H:%M:%S').time()
    return datetime.strptime(raw, '%H:%M').time()


def validate_multi_day_sessions(
    parking_space_id,
    sessions_payload,
    duration_mode='CUSTOM',
    allow_past_dates=False,
    run_sweep=True
):
    """
    Validates 1..7 daily parking sessions, checks availability & conflicts for every session,
    verifies a consistent parking slot can be reserved across all dates, and returns
    a complete server-computed price breakdown.
    """
    if run_sweep:
        _run_maintenance_precheck()

    space = db.session.get(ParkingSpace, parking_space_id)
    if not space or not space.is_active or space.approval_status != 'APPROVED':
        return {
            'ok': False,
            'available': False,
            'message': 'Parking space is inactive, suspended, or unapproved.',
            'conflicts': [],
            'sessions': [],
            'total_amount': 0.0,
            'total_hours': 0.0,
            'reserved_slot_number': None,
        }

    if not sessions_payload or not isinstance(sessions_payload, list):
        return {
            'ok': False,
            'available': False,
            'message': 'Please select at least one parking date.',
            'conflicts': [],
            'sessions': [],
            'total_amount': 0.0,
            'total_hours': 0.0,
            'reserved_slot_number': None,
        }

    if len(sessions_payload) > MAX_MULTI_DAY_DATES:
        return {
            'ok': False,
            'available': False,
            'message': f'Maximum {MAX_MULTI_DAY_DATES} parking dates can be selected per booking.',
            'conflicts': [],
            'sessions': [],
            'total_amount': 0.0,
            'total_hours': 0.0,
            'reserved_slot_number': None,
        }

    today = now_utc().date()
    seen_dates = set()
    parsed_sessions = []
    conflicts = []
    conflict_lists_for_slot = []

    is_preset_multiday = str(duration_mode).upper() in ('1_DAY', '2_DAYS', '3_DAYS', '4_DAYS', '5_DAYS', '6_DAYS', '7_DAYS')
    has_daily_rate = space.price_per_day is not None and float(space.price_per_day) > 0

    for idx, item in enumerate(sessions_payload, start=1):
        try:
            b_date = _parse_date_val(item.get('date') or item.get('booking_date'))
            s_time = _parse_time_val(item.get('start_time'))
            e_time = _parse_time_val(item.get('end_time'))
        except Exception:
            return {
                'ok': False,
                'available': False,
                'message': f'Invalid date or time format for session #{idx}.',
                'conflicts': [{'date': str(item.get('date', '')), 'reason': 'Invalid date/time format.'}],
                'sessions': [],
                'total_amount': 0.0,
                'total_hours': 0.0,
                'reserved_slot_number': None,
            }

        date_str = b_date.strftime('%Y-%m-%d')
        if date_str in seen_dates:
            return {
                'ok': False,
                'available': False,
                'message': f'Duplicate date detected: {date_str}. Please select each date only once.',
                'conflicts': [{'date': date_str, 'reason': 'Duplicate date selected.'}],
                'sessions': [],
                'total_amount': 0.0,
                'total_hours': 0.0,
                'reserved_slot_number': None,
            }
        seen_dates.add(date_str)

        session_errors = []
        if not allow_past_dates and b_date < today:
            session_errors.append('Date cannot be in the past.')
        if s_time >= e_time:
            session_errors.append('End time must be after start time.')
        elif s_time < space.operating_start or e_time > space.operating_end:
            session_errors.append(
                f"Outside operating hours ({space.operating_start.strftime('%H:%M')}–{space.operating_end.strftime('%H:%M')})."
            )
        elif not allow_past_dates and b_date == today:
            now_dt = utcnow()
            end_dt = datetime.combine(b_date, e_time)
            grace_cutoff = datetime.combine(b_date, s_time) + timedelta(minutes=30)
            if end_dt <= now_dt:
                session_errors.append('Selected time window has already ended today. Choose a later time or tomorrow.')
            elif now_dt >= grace_cutoff:
                session_errors.append('Selected start time is too far in the past (would immediately expire as a no-show). Choose an upcoming start time.')
        if not _is_day_available(space, b_date):
            session_errors.append(f"Closed on {b_date.strftime('%A')}.")

        day_conflicts = []
        if not session_errors:
            day_conflicts = _get_conflicting_bookings(parking_space_id, b_date, s_time, e_time)
            if len(day_conflicts) >= space.total_slots:
                has_ot = any(b.status == 'OVERTIME' for b in day_conflicts)
                if has_ot:
                    session_errors.append('Slot occupied by an overtime vehicle awaiting exit.')
                else:
                    session_errors.append(
                        f"All {space.total_slots} slot(s) are already booked for {s_time.strftime('%H:%M')}–{e_time.strftime('%H:%M')}."
                    )

        # Determine pricing rule:
        # - For preset multi-day / full-day packages with price_per_day configured -> use daily rate unless user shortened window
        # - For custom dates with full operating window and price_per_day configured -> use daily rate
        # - Otherwise use hourly rate * hours
        custom_override = bool(item.get('is_custom_time', False))
        dummy_d = date(2026, 1, 1)
        op_hours = (datetime.combine(dummy_d, space.operating_end) - datetime.combine(dummy_d, space.operating_start)).total_seconds() / 3600.0
        req_hours = max(0.0, (datetime.combine(dummy_d, e_time) - datetime.combine(dummy_d, s_time)).total_seconds() / 3600.0)
        is_full_window = req_hours >= (op_hours - 0.01)

        use_daily = has_daily_rate and (
            (is_preset_multiday and not custom_override and is_full_window) or is_full_window
        )
        price_info = calculate_session_price(space, s_time, e_time, use_daily_rate=use_daily) if s_time < e_time else {
            'duration_hours': Decimal('0.00'),
            'amount': Decimal('0.00'),
            'rate_basis': 'HOURLY_RATE',
            'unit_rate': Decimal(str(space.price_per_hour)),
            'is_full_day_window': False,
        }

        if session_errors:
            conflicts.append({
                'date': date_str,
                'start_time': s_time.strftime('%H:%M'),
                'end_time': e_time.strftime('%H:%M'),
                'reason': ' '.join(session_errors),
                'conflicting_refs': [b.booking_reference for b in day_conflicts],
            })

        conflict_lists_for_slot.append(day_conflicts)
        parsed_sessions.append({
            'session_index': idx,
            'booking_date': b_date,
            'date': date_str,
            'display_date': b_date.strftime('%b %d, %Y (%a)'),
            'start_time': s_time,
            'end_time': e_time,
            'start_time_str': s_time.strftime('%H:%M'),
            'end_time_str': e_time.strftime('%H:%M'),
            'duration_hours': float(price_info['duration_hours']),
            'duration_hours_dec': price_info['duration_hours'],
            'amount': float(price_info['amount']),
            'amount_dec': price_info['amount'],
            'rate_basis': price_info['rate_basis'],
            'unit_rate': float(price_info['unit_rate']),
            'available': len(session_errors) == 0,
            'error': ' '.join(session_errors) if session_errors else None,
        })

    # Sort sessions chronologically and re-index
    parsed_sessions.sort(key=lambda s: (s['booking_date'], s['start_time']))
    for idx, s in enumerate(parsed_sessions, start=1):
        s['session_index'] = idx

    reserved_slot = None
    slot_ok = True
    if not conflicts:
        reserved_slot, slot_ok = _assign_consistent_slot(space, conflict_lists_for_slot)
        if not slot_ok:
            conflicts.append({
                'date': 'ALL',
                'start_time': '',
                'end_time': '',
                'reason': 'No single parking slot is simultaneously free across all selected dates/times.',
                'conflicting_refs': [],
            })

    total_amount = sum((s['amount_dec'] for s in parsed_sessions), Decimal('0.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total_hours = sum((s['duration_hours_dec'] for s in parsed_sessions), Decimal('0.00')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    is_valid = len(conflicts) == 0

    if is_valid:
        msg = f"All {len(parsed_sessions)} session(s) are available on Slot #{reserved_slot}."
    else:
        msg = f"{len(conflicts)} conflict(s) found. Please adjust the highlighted date(s) or time(s)."

    serializable_sessions = [
        {k: v for k, v in s.items() if k not in ('booking_date', 'start_time', 'end_time', 'duration_hours_dec', 'amount_dec')}
        for s in parsed_sessions
    ]

    return {
        'ok': is_valid,
        'available': is_valid,
        'message': msg,
        'conflicts': conflicts,
        'sessions': serializable_sessions,
        '_parsed_sessions': parsed_sessions,
        'selected_dates_count': len(parsed_sessions),
        'reserved_slot_number': reserved_slot,
        'total_amount': float(total_amount),
        'total_amount_dec': total_amount,
        'total_hours': float(total_hours),
        'space_price_per_hour': float(space.price_per_hour),
        'space_price_per_day': float(space.price_per_day) if space.price_per_day is not None else None,
        'duration_mode': duration_mode,
    }


def create_multi_day_booking(
    user_id,
    parking_space_id,
    sessions_payload,
    vehicle_type,
    vehicle_plate,
    duration_mode='CUSTOM',
    is_emergency=False,
    payment_method='UPI / Google Pay',
    idempotency_key=None,
    external_utr=None,
    simulated_outcome='SUCCESS',
    allow_past_dates=False,
    force_pay_on_arrival=False,
    razorpay_order_id=None,
    razorpay_payment_id=None,
    razorpay_signature=None,
):
    """
    Atomically creates a multi-day (1..7 dates) booking with:
    - Database-level transaction & locking (MySQL SELECT ... FOR UPDATE + SQLite mutex)
    - Re-validation of every date/time conflict inside the lock
    - Single server-verified payment (no Pay on Arrival for multi-day bookings)
    - One ParentBooking linked to individual daily Booking rows sharing the same reserved_slot_number
    - Complete rollback on any conflict, duplicate payment, or failure
    Returns: (success: bool, result_dict_or_error_dict)
    """
    from app.services.payment_service import verify_booking_payment_server_side, resolve_space_payee

    if not vehicle_plate or not str(vehicle_plate).strip():
        return False, {'message': 'Vehicle registration number is required.', 'conflicts': [], 'code': 400}

    # Check if this is truly multi-day before locking
    is_multiday_request = isinstance(sessions_payload, list) and len(sessions_payload) > 1
    allow_cash = force_pay_on_arrival or (not is_multiday_request)

    with _SPACE_TXN_LOCK:
        _run_maintenance_precheck()

        space = _lock_parking_space(parking_space_id)
        if not space:
            db.session.rollback()
            return False, {'message': 'Parking space not found.', 'conflicts': [], 'code': 404}

        user = db.session.get(User, user_id)
        if not user or user.status == 'SUSPENDED':
            db.session.rollback()
            return False, {'message': 'User account is inactive or suspended.', 'conflicts': [], 'code': 403}

        validation = validate_multi_day_sessions(
            parking_space_id=parking_space_id,
            sessions_payload=sessions_payload,
            duration_mode=duration_mode,
            allow_past_dates=allow_past_dates,
            run_sweep=False,
        )
        if not validation['ok']:
            db.session.rollback()
            return False, {
                'message': validation['message'],
                'conflicts': validation['conflicts'],
                'code': 409,
            }

        parsed_sessions = validation['_parsed_sessions']
        total_amount = validation['total_amount_dec']
        reserved_slot = validation['reserved_slot_number']
        payee_vpa, _ = resolve_space_payee(space)

        # Normalize duration mode
        count = len(parsed_sessions)
        mode_clean = str(duration_mode or ('1_DAY' if count == 1 else 'CUSTOM')).upper()
        if mode_clean not in ('1_DAY', '2_DAYS', '3_DAYS', '4_DAYS', '5_DAYS', '6_DAYS', '7_DAYS', 'CUSTOM'):
            mode_clean = f'{count}_DAYS' if count > 1 else '1_DAY'

        # Server-verified payment (recomputed amount — never trusts client amount/status!)
        pay_ok, pay_res, failed_txn = verify_booking_payment_server_side(
            user_id=user_id,
            expected_amount=total_amount,
            payment_method=payment_method,
            payee_vpa=payee_vpa,
            idempotency_key=idempotency_key,
            external_utr=external_utr,
            allow_pay_on_arrival=allow_cash,
            simulated_outcome=simulated_outcome,
            metadata={
                'parking_space_id': parking_space_id,
                'duration_mode': mode_clean,
                'dates': [s['date'] for s in parsed_sessions],
            },
            commit=False,
            parking_space_id=parking_space_id,
            razorpay_order_id=razorpay_order_id,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_signature=razorpay_signature,
        )
        if not pay_ok:
            if failed_txn is not None:
                # Persist FAILED transaction audit record without creating any booking rows
                db.session.commit()
            else:
                db.session.rollback()
            return False, {
                'message': pay_res,
                'conflicts': [],
                'failed_transaction': failed_txn.to_dict() if failed_txn else None,
                'code': 402 if failed_txn else 409,
            }

        txn = pay_res
        booking_pay_status = 'PAID' if txn.status == 'VERIFIED' else 'PENDING'
        initial_status = 'APPROVED' if is_emergency else 'PENDING'

        parent = ParentBooking(
            parent_reference=ParentBooking.generate_reference(),
            user_id=user_id,
            parking_space_id=parking_space_id,
            reserved_slot_number=reserved_slot,
            duration_mode=mode_clean,
            selected_dates_count=count,
            vehicle_type=vehicle_type,
            vehicle_plate=str(vehicle_plate).upper().strip(),
            base_booking_amount=total_amount,
            total_fine_amount=Decimal('0.00'),
            payment_status=booking_pay_status,
            payment_method=txn.payment_method,
            payment_transaction_id=txn.transaction_reference,
            booking_status=initial_status,
            is_emergency=is_emergency,
        )
        db.session.add(parent)
        db.session.flush()

        created_sessions = []
        for s in parsed_sessions:
            b = Booking(
                booking_reference=Booking.generate_reference(),
                parent_booking_id=parent.id,
                session_index=s['session_index'],
                reserved_slot_number=reserved_slot,
                user_id=user_id,
                parking_space_id=parking_space_id,
                booking_date=s['booking_date'],
                start_time=s['start_time'],
                end_time=s['end_time'],
                duration_hours=s['duration_hours_dec'],
                vehicle_type=vehicle_type,
                vehicle_plate=str(vehicle_plate).upper().strip(),
                total_price=s['amount_dec'],
                payment_status=booking_pay_status,
                payment_method=txn.payment_method,
                payment_transaction_id=txn.transaction_reference,
                status=initial_status,
                qr_token=Booking.generate_qr_token(),
                is_emergency=is_emergency,
            )
            db.session.add(b)
            created_sessions.append(b)

        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            return False, {'message': 'Duplicate date or reservation conflict detected. Transaction rolled back.', 'conflicts': [], 'code': 409}

        txn.parent_booking_id = parent.id
        if len(created_sessions) == 1:
            txn.booking_id = created_sessions[0].id

        dates_summary = ", ".join(s['date'] for s in parsed_sessions)
        owner_notif = Notification(
            user_id=space.owner_id,
            title=f"New {count}-Day Booking Request" if count > 1 else ("New Booking Request" if not is_emergency else "Emergency Booking Created"),
            message=(
                f"Driver {user.name} booked {space.title} (Slot #{reserved_slot}) "
                f"for {count} date(s): {dates_summary}. Parent Ref: {parent.parent_reference}."
            ),
            link="/owner/bookings"
        )
        db.session.add(owner_notif)

        if initial_status == 'APPROVED':
            db.session.add(Notification(
                user_id=user.id,
                title="Booking Confirmed!",
                message=f"Your booking {parent.parent_reference} for {space.title} is confirmed.",
                link=f"/driver/bookings/group/{parent.parent_reference}" if count > 1 else f"/driver/booking/{created_sessions[0].booking_reference}"
            ))
        else:
            db.session.add(Notification(
                user_id=user.id,
                title="Multi-Day Booking Submitted" if count > 1 else "Booking Request Submitted",
                message=(
                    f"Your booking {parent.parent_reference} at {space.title} for {count} date(s) "
                    f"(₹{total_amount:.2f}) is awaiting owner approval."
                ),
                link=f"/driver/bookings/group/{parent.parent_reference}" if count > 1 else f"/driver/booking/{created_sessions[0].booking_reference}"
            ))

        notify_admins(
            title=f"New {count}-Day Booking" if count > 1 else "New Booking Created",
            message=(
                f"{user.name} booked {space.title} ({dates_summary}) — ₹{total_amount:.2f} "
                f"[{parent.parent_reference}, {txn.status}]."
            ),
            link="/admin/bookings"
        )

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return False, {'message': 'Reservation conflict occurred. Please try again.', 'conflicts': [], 'code': 409}

    # Dispatch email notifications asynchronously outside DB lock
    try:
        from app.services.email_service import (
            send_booking_payment_receipt_email,
            send_owner_new_booking_alert_email,
            send_multiday_booking_receipt_email,
        )
        if count > 1:
            send_multiday_booking_receipt_email(parent, created_sessions, user, space, space.owner)
            send_owner_new_booking_alert_email(created_sessions[0], space.owner, space, user)
        else:
            send_booking_payment_receipt_email(created_sessions[0], user, space, space.owner)
            send_owner_new_booking_alert_email(created_sessions[0], space.owner, space, user)
    except Exception as e:
        print(f"Email notification warning: {e}")

    log_audit_event(
        action='MULTIDAY_BOOKING_CREATED' if count > 1 else 'BOOKING_CREATED',
        target_entity='ParentBooking' if count > 1 else 'Booking',
        target_id=parent.id if count > 1 else created_sessions[0].id,
        details=(
            f"Parent={parent.parent_reference}, Dates={count} ({dates_summary}), "
            f"Slot=#{reserved_slot}, Space={space.title}, Amount=₹{total_amount:.2f}, Txn={txn.transaction_reference}"
        ),
        actor_id=user_id
    )

    return True, {
        'parent_booking': parent,
        'sessions': created_sessions,
        'transaction': txn,
    }


def create_booking(
    user_id,
    parking_space_id,
    booking_date,
    start_time,
    end_time,
    vehicle_type,
    vehicle_plate,
    is_emergency=False,
    payment_method='UPI / Online',
    payment_transaction_id=None,
    payment_status='PAID',
    idempotency_key=None,
):
    """
    Backward-compatible single-day reservation creator with DB locking & anti-double-booking.
    Preserves exact return signature (success: bool, booking_or_error_str) for existing routes/tests.
    """
    if isinstance(booking_date, str):
        booking_date = datetime.strptime(booking_date, '%Y-%m-%d').date()
    if isinstance(start_time, str):
        start_time = datetime.strptime(start_time, '%H:%M').time()
    if isinstance(end_time, str):
        end_time = datetime.strptime(end_time, '%H:%M').time()

    if start_time >= end_time:
        return False, "End time must be after start time."

    with _SPACE_TXN_LOCK:
        parking = _lock_parking_space(parking_space_id)
        if not parking:
            db.session.rollback()
            return False, "Parking space not found."

        user = db.session.get(User, user_id)
        if not user or user.status == 'SUSPENDED':
            db.session.rollback()
            return False, "User account is inactive or suspended."

        is_avail, msg = check_slot_availability(parking_space_id, booking_date, start_time, end_time)
        if not is_avail:
            db.session.rollback()
            return False, msg

        conflicts = _get_conflicting_bookings(parking_space_id, booking_date, start_time, end_time)
        reserved_slot, _ = _assign_consistent_slot(parking, [conflicts])

        dt_start = datetime.combine(booking_date, start_time)
        dt_end = datetime.combine(booking_date, end_time)
        duration_hours = Decimal(str(round((dt_end - dt_start).total_seconds() / 3600.0, 2)))

        total_price = Decimal(str(parking.price_per_hour)) * duration_hours
        if total_price < Decimal('1.00'):
            total_price = Decimal(str(parking.price_per_hour))
        total_price = total_price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        booking_ref = Booking.generate_reference()
        qr_token = Booking.generate_qr_token()

        if not payment_transaction_id:
            from app.services.payment_service import generate_transaction_id
            payment_transaction_id = generate_transaction_id(payment_method or 'UPI')

        status = 'APPROVED' if is_emergency else 'PENDING'

        booking = Booking(
            booking_reference=booking_ref,
            session_index=1,
            reserved_slot_number=reserved_slot,
            user_id=user_id,
            parking_space_id=parking_space_id,
            booking_date=booking_date,
            start_time=start_time,
            end_time=end_time,
            duration_hours=duration_hours,
            vehicle_type=vehicle_type,
            vehicle_plate=vehicle_plate.upper().strip(),
            total_price=total_price,
            payment_status=payment_status or 'PAID',
            payment_method=payment_method or 'UPI / Online',
            payment_transaction_id=payment_transaction_id,
            status=status,
            qr_token=qr_token,
            is_emergency=is_emergency
        )

        db.session.add(booking)

        owner_notif = Notification(
            user_id=parking.owner_id,
            title="New Booking Request" if not is_emergency else "Emergency Booking Created",
            message=f"Driver {user.name} booked {parking.title} for {booking_date} ({start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')}).",
            link="/owner/bookings"
        )
        db.session.add(owner_notif)

        if status == 'APPROVED':
            driver_notif = Notification(
                user_id=user.id,
                title="Booking Confirmed!",
                message=f"Your booking {booking_ref} for {parking.title} is confirmed. View your QR ticket.",
                link=f"/driver/booking/{booking_ref}"
            )
            db.session.add(driver_notif)
        else:
            db.session.add(Notification(
                user_id=user.id,
                title="Booking Request Submitted",
                message=f"Your booking {booking_ref} for {parking.title} on {booking_date} is awaiting owner approval.",
                link=f"/driver/booking/{booking_ref}"
            ))

        notify_admins(
            title="Emergency Booking Created" if is_emergency else "New Booking Created",
            message=f"{user.name} booked {parking.title} on {booking_date} ({start_time.strftime('%H:%M')}-{end_time.strftime('%H:%M')}) — ₹{total_price:.2f} [{booking_ref}].",
            link="/admin/bookings"
        )

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return False, "Reservation conflict detected. Please try again."

    try:
        from app.services.email_service import send_booking_payment_receipt_email, send_owner_new_booking_alert_email
        send_booking_payment_receipt_email(booking, user, parking, parking.owner)
        send_owner_new_booking_alert_email(booking, parking.owner, parking, user)
    except Exception as e:
        print(f"Email notification warning: {e}")

    log_audit_event(
        action='BOOKING_CREATED',
        target_entity='Booking',
        target_id=booking.id,
        details=f"Reference: {booking_ref}, Space: {parking.title}, Emergency: {is_emergency}",
        actor_id=user_id
    )

    return True, booking


def update_booking_status(booking_id, new_status, actor_user_id, rejection_reason=None):
    """
    Transitions a booking between valid states:
    PENDING -> APPROVED | UPCOMING | REJECTED | CANCELLED
    APPROVED / UPCOMING -> ACTIVE | CANCELLED
    ACTIVE -> OVERTIME | COMPLETED | FINE_PENDING
    OVERTIME -> COMPLETED | FINE_PENDING
    FINE_PENDING -> FINE_PAID
    """
    from app.services.overtime_service import sync_parent_booking_rollup

    booking = db.session.get(Booking, booking_id)
    if not booking:
        return False, "Booking not found."

    valid_transitions = {
        'PENDING': ['APPROVED', 'UPCOMING', 'REJECTED', 'CANCELLED'],
        'UPCOMING': ['APPROVED', 'ACTIVE', 'CANCELLED'],
        'APPROVED': ['UPCOMING', 'ACTIVE', 'CANCELLED'],
        'ACTIVE': ['OVERTIME', 'COMPLETED', 'FINE_PENDING'],
        'OVERTIME': ['COMPLETED', 'FINE_PENDING'],
        'FINE_PENDING': ['FINE_PAID'],
        'FINE_PAID': [],
        'REJECTED': [],
        'CANCELLED': [],
        'COMPLETED': []
    }

    if new_status not in valid_transitions.get(booking.status, []):
        return False, f"Invalid status transition from {booking.status} to {new_status}."

    old_status = booking.status
    booking.status = new_status

    if new_status in ['REJECTED', 'CANCELLED'] and rejection_reason:
        booking.cancellation_reason = rejection_reason

    if new_status == 'CANCELLED':
        was_paid = (booking.payment_status == 'PAID')
        if was_paid:
            booking.payment_status = 'REFUNDED'
        owner_notif = Notification(
            user_id=booking.parking_space.owner_id,
            title="Slot Released: Booking Cancelled",
            message=f"Booking {booking.booking_reference} for {booking.parking_space.title} has been cancelled ({rejection_reason or 'Cancelled by user'}). Your parking bay is now open and bookable by other drivers.",
            link="/owner/bookings"
        )
        db.session.add(owner_notif)
        notify_admins(
            title="Booking Cancelled & Slot Released",
            message=f"Booking {booking.booking_reference} at {booking.parking_space.title} was cancelled ({rejection_reason or 'Cancelled by user'}).",
            link="/admin/bookings?status=CANCELLED"
        )

    if booking.parent_booking_id:
        sync_parent_booking_rollup(booking.parent_booking_id)

    notif_msg = f"Your booking {booking.booking_reference} for {booking.parking_space.title} is now {new_status}."
    if rejection_reason:
        notif_msg += f" Reason: {rejection_reason}"
    if new_status == 'CANCELLED' and booking.payment_status == 'REFUNDED':
        notif_msg += f" Any paid fee (₹{booking.total_price}) has been refunded."

    driver_notif = Notification(
        user_id=booking.user_id,
        title=f"Booking Status: {new_status}",
        message=notif_msg,
        link=f"/driver/booking/{booking.booking_reference}"
    )
    db.session.add(driver_notif)

    db.session.commit()

    log_audit_event(
        action=f"BOOKING_{new_status}",
        target_entity='Booking',
        target_id=booking.id,
        details=f"Transitioned from {old_status} to {new_status}. Reason: {rejection_reason}",
        actor_id=actor_user_id
    )

    return True, f"Booking status updated to {new_status}."


def approve_parent_booking(parent_booking_id, owner_id, action='APPROVE', reason=None):
    """Approves or rejects all PENDING child sessions belonging to a ParentBooking."""
    from app.services.overtime_service import sync_parent_booking_rollup

    parent = db.session.get(ParentBooking, parent_booking_id)
    if not parent:
        return False, "Parent booking not found."
    if parent.parking_space.owner_id != owner_id:
        return False, "Unauthorized action."

    target_status = 'APPROVED' if action == 'APPROVE' else 'REJECTED'
    updated_count = 0
    for child in parent.sessions:
        if child.status == 'PENDING':
            child.status = target_status
            if target_status == 'REJECTED' and reason:
                child.cancellation_reason = reason
            updated_count += 1

    if updated_count == 0:
        return False, "No pending sessions found in this multi-day booking."

    sync_parent_booking_rollup(parent.id)
    db.session.add(Notification(
        user_id=parent.user_id,
        title=f"Multi-Day Booking {target_status}",
        message=f"All {updated_count} session(s) under {parent.parent_reference} for {parent.parking_space.title} have been {target_status}.",
        link=f"/driver/bookings/group/{parent.parent_reference}"
    ))
    db.session.commit()

    log_audit_event(
        action=f"PARENT_BOOKING_{target_status}",
        target_entity='ParentBooking',
        target_id=parent.id,
        details=f"Updated {updated_count} child sessions under {parent.parent_reference}",
        actor_id=owner_id
    )
    return True, f"{updated_count} session(s) {target_status.lower()}."


def auto_cancel_no_shows():
    """
    CRITICAL 30-MINUTE GRACE WINDOW ENGINE:
    Inspects all PENDING, UPCOMING, or APPROVED bookings that have not checked in.
    If the current time is more than 30 minutes past the scheduled start time,
    the reservation is automatically cancelled for NO-SHOW.
    This immediately releases the parking slot back to the community pool.
    """
    from app.services.overtime_service import sync_parent_booking_rollup

    current_dt = now_utc()
    today_date = current_dt.date()

    candidates = Booking.query.filter(
        Booking.status.in_(['PENDING', 'UPCOMING', 'APPROVED']),
        Booking.check_in_time.is_(None),
        Booking.booking_date <= today_date
    ).all()

    cancelled_count = 0
    touched_parents = set()
    for b in candidates:
        sched_dt = datetime.combine(b.booking_date, b.start_time)
        grace_deadline = sched_dt + timedelta(minutes=30)

        if current_dt > grace_deadline:
            b.status = 'CANCELLED'
            b.cancellation_reason = 'Auto-cancelled: Driver did not check in within the 30-minute grace window.'
            if b.payment_status == 'PAID':
                b.payment_status = 'REFUNDED'

            driver_notif = Notification(
                user_id=b.user_id,
                title="Reservation Auto-Cancelled (No-Show)",
                message=f"Your reservation {b.booking_reference} for {b.parking_space.title} was cancelled because check-in was not completed within 30 minutes of {b.start_time.strftime('%I:%M %p')}. The bay has been released.",
                link="/driver/bookings"
            )
            owner_notif = Notification(
                user_id=b.parking_space.owner_id,
                title="Bay Auto-Released (Driver No-Show)",
                message=f"Driver for booking {b.booking_reference} at {b.parking_space.title} did not check in within 30 minutes of scheduled arrival. The slot was auto-released and is now available for other drivers.",
                link="/owner/bookings"
            )
            db.session.add_all([driver_notif, owner_notif])
            notify_admins(
                title="No-Show Auto-Cancelled",
                message=f"Booking {b.booking_reference} at {b.parking_space.title} auto-cancelled past 30-min grace window.",
                link="/admin/bookings?status=CANCELLED"
            )
            if b.parent_booking_id:
                touched_parents.add(b.parent_booking_id)

            log_audit_event(
                action='BOOKING_AUTO_CANCEL_NO_SHOW',
                target_entity='Booking',
                target_id=b.id,
                details=f"Auto-cancelled past 30-minute grace window. Scheduled: {b.start_time}, Deadline: {grace_deadline.strftime('%H:%M')}",
                actor_id=None
            )
            cancelled_count += 1

    for pid in touched_parents:
        sync_parent_booking_rollup(pid)

    if cancelled_count > 0:
        db.session.commit()

    return cancelled_count


def cancel_booking_by_driver(booking_id, user_id, reason="Cancelled by driver"):
    """
    Cancels an upcoming reservation on behalf of the driver before check-in.
    Frees the slot immediately, marks refund, and notifies the host.
    """
    booking = db.session.get(Booking, booking_id)
    if not booking:
        return False, "Booking not found."
    if booking.user_id != user_id:
        return False, "Unauthorized: You do not own this booking."
    if not booking.can_cancel():
        return False, f"Cannot cancel: Booking is currently {booking.status}."

    success, msg = update_booking_status(booking_id, 'CANCELLED', user_id, rejection_reason=reason)
    return success, msg


def process_qr_check_in(qr_token, owner_or_admin_id):
    """
    Executes driver check-in when owner or admin scans QR code / inputs token.
    Validates token, ensures booking is APPROVED/UPCOMING, and sets status to ACTIVE.
    """
    from app.services.overtime_service import sync_parent_booking_rollup

    booking = Booking.query.filter_by(qr_token=qr_token).first()
    if not booking:
        return False, "Invalid QR code token. Booking not found."

    actor = db.session.get(User, owner_or_admin_id) if owner_or_admin_id else None
    if actor and actor.role != 'ADMIN' and booking.parking_space.owner_id != actor.id:
        return False, "Unauthorized: You can only check in bookings for your own parking spaces."

    if booking.status in ('ACTIVE', 'OVERTIME'):
        return False, "This booking has already been checked in."
    if booking.status in ('COMPLETED', 'FINE_PENDING', 'FINE_PAID'):
        return False, "This booking has already completed and checked out."
    if booking.status in ['CANCELLED', 'REJECTED']:
        return False, f"Cannot check in: Booking was {booking.status}."
    if booking.status not in ('APPROVED', 'UPCOMING'):
        return False, f"Booking must be in APPROVED status to check in (Current status: {booking.status})."

    booking.status = 'ACTIVE'
    booking.check_in_time = now_utc()
    if booking.parent_booking_id:
        sync_parent_booking_rollup(booking.parent_booking_id)

    notif = Notification(
        user_id=booking.user_id,
        title="Check-In Successful",
        message=f"You have checked in at {booking.parking_space.title}. Enjoy your parking session!",
        link=f"/driver/booking/{booking.booking_reference}"
    )
    db.session.add(notif)
    notify_user(
        booking.parking_space.owner_id,
        title="Driver Checked In",
        message=f"Vehicle {booking.vehicle_plate} ({booking.booking_reference}) checked in at {booking.parking_space.title}.",
        link="/owner/bookings"
    )
    db.session.commit()

    log_audit_event(
        action='QR_CHECK_IN',
        target_entity='Booking',
        target_id=booking.id,
        details=f"Driver check-in verified for {booking.booking_reference}",
        actor_id=owner_or_admin_id
    )

    return True, booking


def process_qr_check_out(qr_token, owner_or_admin_id, exit_time=None):
    """
    Executes driver check-out from ACTIVE or OVERTIME state.
    Records actual_exit_time, finalizes any overtime fine server-side,
    transitions to COMPLETED (on time / ₹0 fine) or FINE_PENDING (fine > 0),
    and updates ParentBooking rollup atomically.
    """
    from app.services.overtime_service import finalize_overtime_on_exit

    booking = Booking.query.filter_by(qr_token=qr_token).first()
    if not booking:
        return False, "Invalid QR code token. Booking not found."

    actor = db.session.get(User, owner_or_admin_id) if owner_or_admin_id else None
    if actor and actor.role != 'ADMIN' and booking.parking_space.owner_id != actor.id:
        return False, "Unauthorized: You can only check out bookings for your own parking spaces."

    if booking.status in ('COMPLETED', 'FINE_PENDING', 'FINE_PAID'):
        return False, "This booking has already checked out."
    if booking.status not in ('ACTIVE', 'OVERTIME') or not booking.check_in_time:
        return False, "Cannot check out: Booking has not been checked in."

    actual_exit = exit_time or now_utc()
    booking, fine = finalize_overtime_on_exit(booking, exit_time=actual_exit)

    if booking.status == 'COMPLETED':
        notif = Notification(
            user_id=booking.user_id,
            title="Session Completed — Rate Your Experience",
            message=f"Thank you for using Community Parking! Please rate your stay at {booking.parking_space.title}.",
            link=f"/driver/booking/{booking.booking_reference}"
        )
        db.session.add(notif)
        notify_user(
            booking.parking_space.owner_id,
            title="Vehicle Checked Out — Bay Free",
            message=f"Vehicle {booking.vehicle_plate} ({booking.booking_reference}) checked out of {booking.parking_space.title} on time. Slot is now available.",
            link="/owner/bookings"
        )

    db.session.commit()

    log_audit_event(
        action='QR_CHECK_OUT',
        target_entity='Booking',
        target_id=booking.id,
        details=(
            f"Driver check-out verified for {booking.booking_reference}. "
            f"Status={booking.status}, Overtime={booking.overtime_minutes}m, Fine=₹{float(booking.fine_amount or 0):.2f}"
        ),
        actor_id=owner_or_admin_id
    )

    return True, booking
