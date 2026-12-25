from datetime import datetime, timedelta
from app.utils.timezone import utcnow
from sqlalchemy import func, distinct
from app import db
from app.models.user import User
from app.models.parking import ParkingSpace
from app.models.booking import Booking
from app.models.overtime import OvertimeFine
from app.models.review import Review

REALIZED_REVENUE_STATUSES = ('COMPLETED', 'FINE_PAID', 'FINE_PENDING')


def get_owner_revenue_analytics(owner_id):
    """
    Computes accurate base booking revenue, overtime fine revenue, utilization,
    and booking distribution for a parking owner.
    """
    spaces = ParkingSpace.query.filter_by(owner_id=owner_id).all()
    space_ids = [s.id for s in spaces]

    if not space_ids:
        return {
            'total_revenue': 0.0,
            'base_booking_revenue': 0.0,
            'fine_revenue_collected': 0.0,
            'fine_revenue_pending': 0.0,
            'completed_bookings': 0,
            'active_bookings': 0,
            'overtime_bookings': 0,
            'pending_requests': 0,
            'fine_pending_bookings': 0,
            'total_spaces': 0,
            'average_order_value': 0.0,
            'utilization_rate': 0.0,
            'daily_revenue_labels': [],
            'daily_revenue_data': [],
            'space_performance': []
        }

    # Base booking revenue from completed / exited sessions
    base_rev_val = db.session.query(func.sum(Booking.total_price)).filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status.in_(REALIZED_REVENUE_STATUSES)
    ).scalar() or 0.0

    # Collected overtime fine revenue (kept separate from original booking amount)
    fine_collected_val = db.session.query(func.sum(OvertimeFine.fine_amount)).filter(
        OvertimeFine.parking_space_id.in_(space_ids),
        OvertimeFine.fine_payment_status == 'PAID'
    ).scalar() or 0.0

    fine_pending_val = db.session.query(func.sum(OvertimeFine.fine_amount)).filter(
        OvertimeFine.parking_space_id.in_(space_ids),
        OvertimeFine.fine_status.in_(['ACCRUING', 'FINE_PENDING'])
    ).scalar() or 0.0

    total_rev_val = float(base_rev_val) + float(fine_collected_val)

    completed_count = Booking.query.filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status.in_(('COMPLETED', 'FINE_PAID'))
    ).count()

    active_count = Booking.query.filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status.in_(('ACTIVE', 'OVERTIME'))
    ).count()

    overtime_count = Booking.query.filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status == 'OVERTIME'
    ).count()

    fine_pending_count = Booking.query.filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status == 'FINE_PENDING'
    ).count()

    pending_count = Booking.query.filter(
        Booking.parking_space_id.in_(space_ids),
        Booking.status == 'PENDING'
    ).count()

    denom = max(1, completed_count + fine_pending_count)
    avg_val = round(float(base_rev_val) / denom, 2)

    # 7-day revenue trend (base + collected fines)
    daily_labels = []
    daily_data = []
    today = utcnow().date()

    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        day_str = d.strftime('%b %d')
        daily_labels.append(day_str)

        day_base = db.session.query(func.sum(Booking.total_price)).filter(
            Booking.parking_space_id.in_(space_ids),
            Booking.booking_date == d,
            Booking.status.in_(REALIZED_REVENUE_STATUSES)
        ).scalar() or 0.0

        day_fines = db.session.query(func.sum(Booking.fine_amount)).filter(
            Booking.parking_space_id.in_(space_ids),
            Booking.booking_date == d,
            Booking.fine_payment_status == 'PAID'
        ).scalar() or 0.0

        daily_data.append(float(day_base) + float(day_fines))

    # Space by space performance breakdown
    space_perf = []
    total_capacity = sum(s.total_slots for s in spaces)

    for s in spaces:
        s_rev = db.session.query(func.sum(Booking.total_price)).filter(
            Booking.parking_space_id == s.id,
            Booking.status.in_(REALIZED_REVENUE_STATUSES)
        ).scalar() or 0.0

        s_fine_rev = db.session.query(func.sum(Booking.fine_amount)).filter(
            Booking.parking_space_id == s.id,
            Booking.fine_payment_status == 'PAID'
        ).scalar() or 0.0

        s_bookings = Booking.query.filter(
            Booking.parking_space_id == s.id,
            Booking.status.in_(('APPROVED', 'UPCOMING', 'ACTIVE', 'OVERTIME', 'COMPLETED', 'FINE_PENDING', 'FINE_PAID'))
        ).count()

        space_perf.append({
            'id': s.id,
            'title': s.title,
            'locality': s.locality,
            'revenue': float(s_rev),
            'fine_revenue': float(s_fine_rev),
            'bookings_count': s_bookings,
            'slots': s.total_slots,
            'rating': s.average_rating
        })

    utilization_rate = min(100.0, round((active_count / max(1, total_capacity)) * 100.0, 1))

    return {
        'total_revenue': float(total_rev_val),
        'base_booking_revenue': float(base_rev_val),
        'fine_revenue_collected': float(fine_collected_val),
        'fine_revenue_pending': float(fine_pending_val),
        'completed_bookings': completed_count,
        'active_bookings': active_count,
        'overtime_bookings': overtime_count,
        'fine_pending_bookings': fine_pending_count,
        'pending_requests': pending_count,
        'total_spaces': len(spaces),
        'average_order_value': avg_val,
        'utilization_rate': utilization_rate,
        'daily_revenue_labels': daily_labels,
        'daily_revenue_data': daily_data,
        'space_performance': space_perf
    }


def get_admin_system_analytics():
    """
    Computes global system KPIs, high demand localities, emergency usage,
    overtime fine metrics, and booking statistics.
    """
    total_users = User.query.filter_by(role='DRIVER').count()
    total_owners = User.query.filter_by(role='OWNER').count()
    pending_owners = User.query.filter_by(role='OWNER', owner_status='PENDING').count()
    approved_owners = User.query.filter_by(role='OWNER', owner_status='APPROVED').count()

    total_spaces = ParkingSpace.query.count()
    active_spaces = ParkingSpace.query.filter_by(is_active=True, approval_status='APPROVED').count()

    total_bookings = Booking.query.count()
    active_bookings = Booking.query.filter_by(status='ACTIVE').count()
    overtime_bookings = Booking.query.filter_by(status='OVERTIME').count()
    fine_pending_bookings = Booking.query.filter_by(status='FINE_PENDING').count()
    fine_paid_bookings = Booking.query.filter_by(status='FINE_PAID').count()
    completed_bookings = Booking.query.filter_by(status='COMPLETED').count()
    cancelled_bookings = Booking.query.filter_by(status='CANCELLED').count()
    emergency_bookings = Booking.query.filter_by(is_emergency=True).count()

    total_base_volume = db.session.query(func.sum(Booking.total_price)).filter(
        Booking.status.in_(REALIZED_REVENUE_STATUSES)
    ).scalar() or 0.0

    total_fines_collected = db.session.query(func.sum(OvertimeFine.fine_amount)).filter(
        OvertimeFine.fine_payment_status == 'PAID'
    ).scalar() or 0.0

    total_fines_pending = db.session.query(func.sum(OvertimeFine.fine_amount)).filter(
        OvertimeFine.fine_status.in_(['ACCRUING', 'FINE_PENDING'])
    ).scalar() or 0.0

    total_gross_volume = float(total_base_volume) + float(total_fines_collected)

    top_areas = db.session.query(
        ParkingSpace.locality,
        func.count(Booking.id).label('booking_count'),
        func.sum(Booking.total_price).label('area_revenue')
    ).join(Booking).filter(
        Booking.status.in_(REALIZED_REVENUE_STATUSES)
    ).group_by(ParkingSpace.locality).order_by(func.count(Booking.id).desc()).limit(5).all()

    area_labels = [a[0] for a in top_areas]
    area_counts = [a[1] for a in top_areas]

    status_distribution = {
        'Completed': completed_bookings,
        'Active': active_bookings,
        'Overtime': overtime_bookings,
        'Fine Pending': fine_pending_bookings,
        'Fine Paid': fine_paid_bookings,
        'Pending': Booking.query.filter_by(status='PENDING').count(),
        'Approved': Booking.query.filter(Booking.status.in_(('APPROVED', 'UPCOMING'))).count(),
        'Cancelled': cancelled_bookings
    }

    return {
        'total_users': total_users,
        'total_owners': total_owners,
        'pending_owners': pending_owners,
        'approved_owners': approved_owners,
        'total_spaces': total_spaces,
        'active_spaces': active_spaces,
        'total_bookings': total_bookings,
        'active_bookings': active_bookings,
        'overtime_bookings': overtime_bookings,
        'fine_pending_bookings': fine_pending_bookings,
        'fine_paid_bookings': fine_paid_bookings,
        'completed_bookings': completed_bookings,
        'cancelled_bookings': cancelled_bookings,
        'emergency_bookings': emergency_bookings,
        'total_base_volume': float(total_base_volume),
        'total_fines_collected': float(total_fines_collected),
        'total_fines_pending': float(total_fines_pending),
        'total_gross_volume': float(total_gross_volume),
        'top_areas': [{'locality': a[0], 'bookings': a[1], 'revenue': float(a[2] or 0)} for a in top_areas],
        'area_chart_labels': area_labels,
        'area_chart_data': area_counts,
        'status_distribution': status_distribution
    }
