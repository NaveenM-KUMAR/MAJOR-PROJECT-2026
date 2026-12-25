import uuid
from decimal import Decimal
from app import db
from app.utils.timezone import utcnow


class ParentBooking(db.Model):
    """Groups 1..7 individual daily parking sessions under one parent booking and payment."""
    __tablename__ = 'parent_bookings'
    __table_args__ = (
        db.CheckConstraint('selected_dates_count >= 1 AND selected_dates_count <= 7', name='chk_parent_dates_count_range'),
        db.Index('idx_parent_bookings_user_status', 'user_id', 'booking_status'),
        db.Index('idx_parent_bookings_space_status', 'parking_space_id', 'booking_status'),
    )

    id = db.Column(db.Integer, primary_key=True)
    parent_reference = db.Column(db.String(32), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    parking_space_id = db.Column(db.Integer, db.ForeignKey('parking_spaces.id', ondelete='CASCADE'), nullable=False, index=True)

    # Consistent logical parking slot index reserved across all selected dates (1..space.total_slots)
    reserved_slot_number = db.Column(db.Integer, nullable=True)

    # '1_DAY'..'7_DAYS' or 'CUSTOM'
    duration_mode = db.Column(db.String(20), nullable=False, default='1_DAY')
    selected_dates_count = db.Column(db.Integer, nullable=False, default=1)

    vehicle_type = db.Column(db.String(50), nullable=False)
    vehicle_plate = db.Column(db.String(30), nullable=False)

    # Original booking amount stored separately from overtime fines
    base_booking_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))
    total_fine_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))

    payment_status = db.Column(db.String(20), nullable=False, default='PENDING', index=True)
    payment_method = db.Column(db.String(50), nullable=False, default='UPI / Google Pay')
    payment_transaction_id = db.Column(db.String(100), unique=True, nullable=True, index=True)

    # Overall rolled-up status across child daily sessions
    booking_status = db.Column(db.String(20), nullable=False, default='PENDING', index=True)
    is_emergency = db.Column(db.Boolean, nullable=False, default=False)

    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    # Relationships
    driver = db.relationship('User', foreign_keys=[user_id], backref=db.backref('parent_bookings', lazy=True))
    parking_space = db.relationship('ParkingSpace', foreign_keys=[parking_space_id], backref=db.backref('parent_bookings', lazy=True))
    sessions = db.relationship(
        'Booking',
        backref='parent_booking',
        lazy=True,
        order_by='Booking.booking_date.asc(), Booking.start_time.asc()'
    )

    @staticmethod
    def generate_reference():
        random_code = uuid.uuid4().hex[:6].upper()
        return f"CPS-GRP-{utcnow().year}-{random_code}"

    @property
    def total_payable_with_fines(self):
        return round(float(self.base_booking_amount or 0) + float(self.total_fine_amount or 0), 2)

    @property
    def paid_fine_amount(self):
        total = Decimal('0.00')
        for s in self.sessions:
            if s.fine_payment_status == 'PAID' and s.fine_amount:
                total += Decimal(str(s.fine_amount))
        return round(float(total), 2)

    @property
    def unpaid_fine_amount(self):
        total = Decimal('0.00')
        for s in self.sessions:
            if s.fine_payment_status in ('ACCRUING', 'PENDING') and s.fine_amount:
                total += Decimal(str(s.fine_amount))
        return round(float(total), 2)

    @property
    def pending_fine_sessions(self):
        return [s for s in self.sessions if s.status == 'FINE_PENDING' and float(s.fine_amount or 0) > 0]

    @property
    def is_multi_day(self):
        return (self.selected_dates_count or 1) > 1 or len(self.sessions) > 1

    @property
    def selected_dates_display(self):
        if not self.sessions:
            return []
        return [s.booking_date.strftime('%Y-%m-%d') for s in self.sessions if s.booking_date]

    def to_dict(self, include_sessions=False):
        data = {
            'id': self.id,
            'parent_reference': self.parent_reference,
            'user_id': self.user_id,
            'parking_space_id': self.parking_space_id,
            'parking_title': self.parking_space.title if self.parking_space else 'N/A',
            'reserved_slot_number': self.reserved_slot_number,
            'duration_mode': self.duration_mode,
            'selected_dates_count': self.selected_dates_count,
            'vehicle_type': self.vehicle_type,
            'vehicle_plate': self.vehicle_plate,
            'base_booking_amount': float(self.base_booking_amount or 0),
            'total_fine_amount': float(self.total_fine_amount or 0),
            'paid_fine_amount': self.paid_fine_amount,
            'unpaid_fine_amount': self.unpaid_fine_amount,
            'total_with_fines': self.total_payable_with_fines,
            'payment_status': self.payment_status,
            'payment_method': self.payment_method,
            'payment_transaction_id': self.payment_transaction_id,
            'booking_status': self.booking_status,
            'is_emergency': self.is_emergency,
            'selected_dates': self.selected_dates_display,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }
        if include_sessions:
            data['sessions'] = [s.to_dict() for s in self.sessions]
        return data

    def __repr__(self):
        return f"<ParentBooking {self.parent_reference} ({self.selected_dates_count}d, {self.booking_status})>"
