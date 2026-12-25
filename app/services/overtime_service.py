"""
Overtime Parking Fine Management Service.
Handles administrator fine policies, deterministic server-side fine calculation,
expiry detection, ACTIVE -> OVERTIME transitions, deduplicated notifications,
exit finalization, and parent booking status rollups.
"""
import math
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from sqlalchemy.exc import IntegrityError
from app import db
from app.models.booking import Booking
from app.models.parent_booking import ParentBooking
from app.models.overtime import OvertimeFineConfig, OvertimeFine
from app.models.notification import Notification
from app.services.notification_service import notify_admins
from app.services.audit_service import log_audit_event
from app.utils.timezone import utcnow

VALID_ROUNDING_POLICIES = ('CEIL', 'FLOOR', 'NEAREST', 'EXACT')


def now_utc():
    """Server-side authoritative timestamp (mockable in tests)."""
    return utcnow()


def format_duration_human(minutes):
    """Formats integer minutes into a concise human string (e.g., '1h 30m' or '45m')."""
    mins = max(0, int(minutes or 0))
    hours, rem = divmod(mins, 60)
    if hours and rem:
        return f"{hours}h {rem}m"
    if hours:
        return f"{hours}h"
    return f"{rem}m"


def ensure_default_overtime_config():
    """Returns the global default OvertimeFineConfig row, creating it if absent."""
    cfg = OvertimeFineConfig.query.filter(
        OvertimeFineConfig.parking_space_id.is_(None)
    ).first()
    if cfg:
        return cfg

    cfg = OvertimeFineConfig(
        parking_space_id=None,
        grace_period_minutes=0,
        billing_interval_minutes=30,
        fine_amount_per_interval=Decimal('50.00'),
        rounding_policy='CEIL',
        max_fine_cap=None,
        notification_interval_minutes=30,
        is_active=True
    )
    db.session.add(cfg)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        cfg = OvertimeFineConfig.query.filter(
            OvertimeFineConfig.parking_space_id.is_(None)
        ).first()
    return cfg


def get_effective_overtime_config(parking_space_id=None):
    """Resolves active per-space policy override if present, otherwise global default."""
    if parking_space_id is not None:
        space_cfg = OvertimeFineConfig.query.filter_by(
            parking_space_id=parking_space_id,
            is_active=True
        ).first()
        if space_cfg:
            return space_cfg
    return ensure_default_overtime_config()


def save_overtime_config(
    parking_space_id=None,
    grace_period_minutes=0,
    billing_interval_minutes=30,
    fine_amount_per_interval=50.0,
    rounding_policy='CEIL',
    max_fine_cap=None,
    notification_interval_minutes=30,
    is_active=True,
    updated_by=None
):
    """Validates and creates or updates a global or per-space overtime fine configuration."""
    try:
        grace = int(grace_period_minutes)
        interval = int(billing_interval_minutes)
        notif_interval = int(notification_interval_minutes)
        rate = Decimal(str(fine_amount_per_interval)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        cap = None
        if max_fine_cap not in (None, '', 'null'):
            cap = Decimal(str(max_fine_cap)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except Exception:
        return False, "Invalid numeric value in overtime fine configuration."

    policy = (rounding_policy or 'CEIL').strip().upper()
    if grace < 0 or grace > 1440:
        return False, "Grace period must be between 0 and 1440 minutes."
    if interval < 1 or interval > 1440:
        return False, "Billing interval must be between 1 and 1440 minutes."
    if rate < Decimal('0.00'):
        return False, "Fine amount per interval cannot be negative."
    if cap is not None and cap < Decimal('0.00'):
        return False, "Maximum fine cap cannot be negative."
    if notif_interval < 1 or notif_interval > 1440:
        return False, "Notification interval must be between 1 and 1440 minutes."
    if policy not in VALID_ROUNDING_POLICIES:
        return False, f"Invalid rounding policy. Allowed: {', '.join(VALID_ROUNDING_POLICIES)}."

    if parking_space_id:
        cfg = OvertimeFineConfig.query.filter_by(parking_space_id=parking_space_id).first()
    else:
        cfg = OvertimeFineConfig.query.filter(OvertimeFineConfig.parking_space_id.is_(None)).first()

    if not cfg:
        cfg = OvertimeFineConfig(parking_space_id=parking_space_id or None)
        db.session.add(cfg)

    cfg.grace_period_minutes = grace
    cfg.billing_interval_minutes = interval
    cfg.fine_amount_per_interval = rate
    cfg.rounding_policy = policy
    cfg.max_fine_cap = cap
    cfg.notification_interval_minutes = notif_interval
    cfg.is_active = bool(is_active)
    cfg.updated_by = updated_by

    db.session.commit()

    log_audit_event(
        action='OVERTIME_CONFIG_UPDATED',
        target_entity='OvertimeFineConfig',
        target_id=cfg.id,
        details=(
            f"Scope={'Space ' + str(parking_space_id) if parking_space_id else 'Global'}, "
            f"Rate=₹{rate}/{interval}m, Grace={grace}m, Rounding={policy}, Cap={cap}"
        ),
        actor_id=updated_by
    )
    return True, cfg


def compute_overtime_minutes(scheduled_end_at, reference_time):
    """Returns elapsed overtime minutes (>= 0). Partial past-end minutes round up to >= 1."""
    if not scheduled_end_at or not reference_time:
        return 0
    elapsed_seconds = (reference_time - scheduled_end_at).total_seconds()
    if elapsed_seconds <= 0:
        return 0
    return max(1, int(math.ceil(elapsed_seconds / 60.0)))


def calculate_overtime_fine(overtime_minutes, config):
    """
    Deterministic server-side fine calculation engine.
    Applies grace period, billing interval, rounding policy (CEIL/FLOOR/NEAREST/EXACT), and cap.
    """
    mins = max(0, int(overtime_minutes or 0))
    grace = max(0, int(config.grace_period_minutes or 0))
    interval = max(1, int(config.billing_interval_minutes or 30))
    rate = Decimal(str(config.fine_amount_per_interval or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    policy = (config.rounding_policy or 'CEIL').upper()
    cap = Decimal(str(config.max_fine_cap)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if config.max_fine_cap is not None else None

    effective_minutes = max(0, mins - grace)
    if effective_minutes <= 0:
        billable_intervals = Decimal('0.00')
        fine_amount = Decimal('0.00')
    else:
        raw_intervals = Decimal(effective_minutes) / Decimal(interval)
        if policy == 'CEIL':
            billable_intervals = raw_intervals.to_integral_value(rounding=ROUND_CEILING)
        elif policy == 'FLOOR':
            billable_intervals = raw_intervals.to_integral_value(rounding=ROUND_FLOOR)
        elif policy == 'NEAREST':
            billable_intervals = raw_intervals.to_integral_value(rounding=ROUND_HALF_UP)
        elif policy == 'EXACT':
            billable_intervals = raw_intervals.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            billable_intervals = raw_intervals.to_integral_value(rounding=ROUND_CEILING)

        billable_intervals = billable_intervals.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        fine_amount = (billable_intervals * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if cap is not None and fine_amount > cap:
            fine_amount = cap

    return {
        'overtime_minutes': mins,
        'effective_minutes': effective_minutes,
        'billable_intervals': billable_intervals,
        'fine_amount': fine_amount,
        'applied_grace_minutes': grace,
        'applied_interval_minutes': interval,
        'applied_rate_per_interval': rate,
        'applied_rounding_policy': policy,
        'applied_max_fine_cap': cap,
    }


def _get_or_create_fine_record(booking, scheduled_end_at):
    """Idempotently fetches or creates the unique OvertimeFine row for a booking."""
    fine = OvertimeFine.query.filter_by(booking_id=booking.id).first()
    if fine:
        return fine, False

    fine = OvertimeFine(
        booking_id=booking.id,
        parent_booking_id=booking.parent_booking_id,
        user_id=booking.user_id,
        parking_space_id=booking.parking_space_id,
        scheduled_end_at=scheduled_end_at,
        fine_status='ACCRUING',
        fine_payment_status='UNPAID'
    )
    db.session.add(fine)
    try:
        db.session.flush()
        return fine, True
    except IntegrityError:
        db.session.rollback()
        existing = OvertimeFine.query.filter_by(booking_id=booking.id).first()
        return existing, False


def sync_parent_booking_rollup(parent_booking_id):
    """
    Recomputes total_fine_amount and overall booking_status on ParentBooking
    based on the current states of all its child daily Booking sessions.
    Original base_booking_amount is never overwritten by fines.
    """
    if not parent_booking_id:
        return None

    parent = db.session.get(ParentBooking, parent_booking_id)
    if not parent:
        return None

    children = Booking.query.filter_by(parent_booking_id=parent_booking_id).all()
    if not children:
        return parent

    total_fines = Decimal('0.00')
    statuses = []
    for c in children:
        total_fines += Decimal(str(c.fine_amount or 0))
        statuses.append(c.status)

    parent.total_fine_amount = total_fines.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    non_cancelled = [s for s in statuses if s not in ('CANCELLED', 'REJECTED')]
    if 'OVERTIME' in statuses:
        parent.booking_status = 'OVERTIME'
    elif 'ACTIVE' in statuses:
        parent.booking_status = 'ACTIVE'
    elif 'FINE_PENDING' in statuses:
        parent.booking_status = 'FINE_PENDING'
    elif non_cancelled and all(s in ('COMPLETED', 'FINE_PAID') for s in non_cancelled):
        parent.booking_status = 'FINE_PAID' if 'FINE_PAID' in non_cancelled else 'COMPLETED'
    elif 'UPCOMING' in statuses:
        parent.booking_status = 'UPCOMING'
    elif 'APPROVED' in statuses:
        parent.booking_status = 'APPROVED'
    elif 'PENDING' in statuses:
        parent.booking_status = 'PENDING'
    elif all(s == 'CANCELLED' for s in statuses):
        parent.booking_status = 'CANCELLED'
    elif all(s == 'REJECTED' for s in statuses):
        parent.booking_status = 'REJECTED'
    else:
        parent.booking_status = non_cancelled[0] if non_cancelled else 'CANCELLED'

    return parent


def detect_and_process_overtime(reference_time=None, booking_id=None, send_emails=True):
    """
    Authoritative server-side booking expiry & overtime detection engine.
    - Finds checked-in bookings (ACTIVE / OVERTIME) that have not exited past scheduled_end_at.
    - Transitions ACTIVE -> OVERTIME and keeps parking slot occupied until actual vehicle exit.
    - Creates/updates unique OvertimeFine record using active OvertimeFineConfig.
    - Dispatches deduplicated in-app & email notifications (expiry, activation, periodic fine updates).
    """
    current_dt = reference_time or now_utc()
    query = Booking.query.filter(
        Booking.status.in_(['ACTIVE', 'OVERTIME']),
        Booking.check_in_time.isnot(None),
        Booking.check_out_time.is_(None),
        Booking.actual_exit_time.is_(None),
    )
    if booking_id is not None:
        query = query.filter(Booking.id == booking_id)

    candidates = query.all()
    summary = {
        'checked': len(candidates),
        'newly_overtime': 0,
        'updated': 0,
        'notifications_sent': 0,
    }
    touched_parents = set()
    email_events = []

    for b in candidates:
        sched_end = b.scheduled_end_at
        if current_dt <= sched_end:
            continue

        config = get_effective_overtime_config(b.parking_space_id)
        ot_mins = compute_overtime_minutes(sched_end, current_dt)
        calc = calculate_overtime_fine(ot_mins, config)

        fine, created = _get_or_create_fine_record(b, sched_end)
        if not fine:
            continue

        # Never mutate a fine that is already paid
        if fine.fine_payment_status == 'PAID':
            continue

        prev_amount = Decimal(str(fine.fine_amount or 0))
        was_active = b.status == 'ACTIVE'

        # Update booking status & summary fields
        b.status = 'OVERTIME'
        if not b.overtime_activated_at:
            b.overtime_activated_at = current_dt
        if not b.expiry_notified_at:
            b.expiry_notified_at = current_dt

        b.overtime_minutes = calc['overtime_minutes']
        b.fine_amount = calc['fine_amount']
        b.fine_payment_status = 'ACCRUING'

        # Update fine record
        fine.scheduled_end_at = sched_end
        fine.overtime_minutes = calc['overtime_minutes']
        fine.billable_intervals = calc['billable_intervals']
        fine.applied_grace_minutes = calc['applied_grace_minutes']
        fine.applied_interval_minutes = calc['applied_interval_minutes']
        fine.applied_rate_per_interval = calc['applied_rate_per_interval']
        fine.applied_rounding_policy = calc['applied_rounding_policy']
        fine.applied_max_fine_cap = calc['applied_max_fine_cap']
        fine.fine_amount = calc['fine_amount']
        fine.fine_status = 'ACCRUING'
        if fine.fine_payment_status != 'PAID':
            fine.fine_payment_status = 'UNPAID'

        dur_str = format_duration_human(calc['overtime_minutes'])
        space_title = b.parking_space.title if b.parking_space else 'Parking Space'

        # 1. Booking Expiry + Overtime Activation Notifications (sent once per session)
        if was_active or created or not fine.expiry_notified_at:
            if not fine.expiry_notified_at:
                fine.expiry_notified_at = current_dt
                db.session.add(Notification(
                    user_id=b.user_id,
                    title="Booking Expired — Please Exit",
                    message=(
                        f"Your booking {b.booking_reference} at {space_title} ended at "
                        f"{sched_end.strftime('%I:%M %p')}. Your vehicle has not exited yet."
                    ),
                    link=f"/driver/booking/{b.booking_reference}"
                ))
                summary['notifications_sent'] += 1

        if was_active or created or not fine.overtime_notified_at:
            if not fine.overtime_notified_at:
                fine.overtime_notified_at = current_dt
                fine.last_update_notified_at = current_dt
                db.session.add(Notification(
                    user_id=b.user_id,
                    title="Overtime Parking Activated",
                    message=(
                        f"Booking {b.booking_reference} is now OVERTIME ({dur_str}). "
                        f"Current fine: ₹{calc['fine_amount']:.2f} "
                        f"(Rate: ₹{calc['applied_rate_per_interval']:.2f} / {calc['applied_interval_minutes']} min, "
                        f"{calc['applied_rounding_policy']}). Slot stays reserved until exit."
                    ),
                    link=f"/driver/booking/{b.booking_reference}"
                ))
                if b.parking_space:
                    db.session.add(Notification(
                        user_id=b.parking_space.owner_id,
                        title="Vehicle in Overtime",
                        message=(
                            f"Vehicle {b.vehicle_plate} (Ref {b.booking_reference}) at {space_title} "
                            f"is in overtime ({dur_str}). Current fine: ₹{calc['fine_amount']:.2f}. "
                            f"Slot remains occupied until exit."
                        ),
                        link="/owner/bookings"
                    ))
                    summary['notifications_sent'] += 1
                admin_notifs = notify_admins(
                    title="Overtime Parking Activated",
                    message=(
                        f"Booking {b.booking_reference} ({b.vehicle_plate}) at {space_title} entered OVERTIME "
                        f"({dur_str}). Current fine: ₹{calc['fine_amount']:.2f}."
                    ),
                    link="/admin/overtime-settings"
                )
                summary['notifications_sent'] += 1 + len(admin_notifs)
                email_events.append(('ACTIVATED', b.id, fine.id))

            summary['newly_overtime'] += 1
            log_audit_event(
                action='BOOKING_OVERTIME_ACTIVATED',
                target_entity='Booking',
                target_id=b.id,
                details=(
                    f"Ref={b.booking_reference}, Overtime={dur_str}, "
                    f"Fine=₹{calc['fine_amount']:.2f}, Policy={calc['applied_rounding_policy']}"
                ),
                actor_id=None
            )
        else:
            # 2. Periodic / fine-increase notification (throttled)
            notif_gap = max(1, int(config.notification_interval_minutes or 30))
            last_sent = fine.last_update_notified_at or fine.overtime_notified_at
            gap_elapsed = (not last_sent) or ((current_dt - last_sent) >= timedelta(minutes=notif_gap))
            amount_increased = calc['fine_amount'] > prev_amount

            if amount_increased and gap_elapsed:
                fine.last_update_notified_at = current_dt
                db.session.add(Notification(
                    user_id=b.user_id,
                    title="Overtime Fine Updated",
                    message=(
                        f"Overtime for {b.booking_reference} ({space_title}) is now {dur_str}. "
                        f"Updated fine amount: ₹{calc['fine_amount']:.2f}. Exit promptly to stop additional charges."
                    ),
                    link=f"/driver/booking/{b.booking_reference}"
                ))
                summary['notifications_sent'] += 1
                if b.parking_space:
                    db.session.add(Notification(
                        user_id=b.parking_space.owner_id,
                        title="Overtime Fine Escalated",
                        message=(
                            f"Vehicle {b.vehicle_plate} ({b.booking_reference}) at {space_title} "
                            f"is now {dur_str} overtime. Current fine: ₹{calc['fine_amount']:.2f}."
                        ),
                        link="/owner/bookings"
                    ))
                    summary['notifications_sent'] += 1
                email_events.append(('UPDATED', b.id, fine.id))

            summary['updated'] += 1

        if b.parent_booking_id:
            touched_parents.add(b.parent_booking_id)

    for pid in touched_parents:
        sync_parent_booking_rollup(pid)

    if summary['newly_overtime'] or summary['updated']:
        db.session.commit()

    if send_emails and email_events:
        try:
            from app.services.email_service import send_overtime_alert_email
            for event_type, bid, fid in email_events:
                bk = db.session.get(Booking, bid)
                fn = db.session.get(OvertimeFine, fid)
                if bk and fn and bk.driver and bk.parking_space:
                    send_overtime_alert_email(bk, fn, bk.driver, bk.parking_space, event_type=event_type)
        except Exception as e:
            print(f"Overtime email notification warning: {e}")

    return summary


def finalize_overtime_on_exit(booking, exit_time=None):
    """
    Finalizes overtime duration and fine amount when the vehicle actually exits.
    Called inside process_qr_check_out(). Does NOT commit — caller commits atomically.
    Returns (booking, fine_or_none).
    """
    actual_exit = exit_time or now_utc()
    booking.check_out_time = actual_exit
    booking.actual_exit_time = actual_exit

    sched_end = booking.scheduled_end_at
    ot_mins = compute_overtime_minutes(sched_end, actual_exit)

    if ot_mins <= 0:
        # Exited on time
        booking.status = 'COMPLETED'
        booking.overtime_minutes = 0
        booking.fine_amount = Decimal('0.00')
        booking.fine_payment_status = 'NONE'
        if booking.parent_booking_id:
            sync_parent_booking_rollup(booking.parent_booking_id)
        return booking, None

    config = get_effective_overtime_config(booking.parking_space_id)
    calc = calculate_overtime_fine(ot_mins, config)

    fine, _ = _get_or_create_fine_record(booking, sched_end)
    fine.scheduled_end_at = sched_end
    fine.actual_exit_at = actual_exit
    fine.overtime_minutes = calc['overtime_minutes']
    fine.billable_intervals = calc['billable_intervals']
    fine.applied_grace_minutes = calc['applied_grace_minutes']
    fine.applied_interval_minutes = calc['applied_interval_minutes']
    fine.applied_rate_per_interval = calc['applied_rate_per_interval']
    fine.applied_rounding_policy = calc['applied_rounding_policy']
    fine.applied_max_fine_cap = calc['applied_max_fine_cap']
    fine.fine_amount = calc['fine_amount']

    booking.overtime_minutes = calc['overtime_minutes']
    booking.fine_amount = calc['fine_amount']
    if not booking.overtime_activated_at:
        booking.overtime_activated_at = actual_exit

    dur_str = format_duration_human(calc['overtime_minutes'])
    space_title = booking.parking_space.title if booking.parking_space else 'Parking Space'

    if fine.fine_payment_status == 'PAID':
        fine.fine_status = 'FINE_PAID'
        booking.status = 'FINE_PAID'
        booking.fine_payment_status = 'PAID'
    elif calc['fine_amount'] > Decimal('0.00'):
        fine.fine_status = 'FINE_PENDING'
        fine.fine_payment_status = 'PENDING'
        booking.status = 'FINE_PENDING'
        booking.fine_payment_status = 'PENDING'

        db.session.add(Notification(
            user_id=booking.user_id,
            title="Overtime Fine Pending Payment",
            message=(
                f"Vehicle exited {space_title} ({booking.booking_reference}) with {dur_str} overtime. "
                f"Final overtime fine: ₹{calc['fine_amount']:.2f}. Please complete fine payment."
            ),
            link=f"/driver/booking/{booking.id}/pay-fine"
        ))
        if booking.parking_space:
            db.session.add(Notification(
                user_id=booking.parking_space.owner_id,
                title="Vehicle Exited — Fine Pending",
                message=(
                    f"Vehicle {booking.vehicle_plate} ({booking.booking_reference}) has exited. "
                    f"Bay is now free. Overtime: {dur_str}, Fine Pending: ₹{calc['fine_amount']:.2f}."
                ),
                link="/owner/bookings"
            ))
        notify_admins(
            title="Overtime Fine Pending Collection",
            message=(
                f"Booking {booking.booking_reference} exited {space_title} with {dur_str} overtime. "
                f"Fine Pending: ₹{calc['fine_amount']:.2f}."
            ),
            link="/admin/overtime-settings"
        )
    else:
        # Exited within grace period or rounding yielded ₹0.00
        fine.fine_status = 'WAIVED'
        fine.fine_payment_status = 'UNPAID'
        booking.status = 'COMPLETED'
        booking.fine_payment_status = 'NONE'

    if booking.parent_booking_id:
        sync_parent_booking_rollup(booking.parent_booking_id)

    return booking, fine


def get_live_overtime_snapshot(booking, reference_time=None):
    """
    Computes up-to-the-second overtime metrics for UI/API display using server-side time.
    Does not mutate database records.
    """
    current_dt = reference_time or now_utc()
    sched_end = booking.scheduled_end_at
    exit_dt = booking.effective_exit_time
    config = get_effective_overtime_config(booking.parking_space_id)

    if exit_dt:
        ot_mins = compute_overtime_minutes(sched_end, exit_dt)
        fine_amount = float(booking.fine_amount or 0)
        is_running = False
    elif booking.status in ('ACTIVE', 'OVERTIME') and booking.check_in_time is not None:
        ot_mins = compute_overtime_minutes(sched_end, current_dt)
        calc = calculate_overtime_fine(ot_mins, config)
        fine_amount = float(calc['fine_amount'])
        is_running = ot_mins > 0
    else:
        ot_mins = int(booking.overtime_minutes or 0)
        fine_amount = float(booking.fine_amount or 0)
        is_running = False

    return {
        'booking_id': booking.id,
        'booking_reference': booking.booking_reference,
        'status': booking.status,
        'display_status': booking.display_status,
        'server_time': current_dt.strftime('%Y-%m-%d %H:%M:%S'),
        'scheduled_end_at': sched_end.strftime('%Y-%m-%d %H:%M:%S'),
        'actual_exit_time': exit_dt.strftime('%Y-%m-%d %H:%M:%S') if exit_dt else None,
        'is_overtime': ot_mins > 0 or booking.status in ('OVERTIME', 'FINE_PENDING', 'FINE_PAID'),
        'is_running': is_running,
        'overtime_minutes': ot_mins,
        'overtime_human': format_duration_human(ot_mins),
        'fine_amount': round(fine_amount, 2),
        'fine_payment_status': booking.fine_payment_status,
        'fine_transaction_id': booking.fine_transaction_id,
        'original_booking_amount': float(booking.total_price or 0),
        'total_with_fine': round(float(booking.total_price or 0) + fine_amount, 2),
        'policy': config.to_dict() if config else None,
    }
