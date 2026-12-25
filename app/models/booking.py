import uuid
from datetime import datetime, date, time, timedelta
from decimal import Decimal
from app.utils.timezone import utcnow
from app import db

class Booking(db.Model):
    """Booking Model managing reservation state, multi-day grouping, overtime, fines, tokens, and check-in/out."""
    __tablename__ = 'bookings'
    __table_args__ = (
        db.UniqueConstraint('parent_booking_id', 'booking_date', name='uq_parent_booking_date'),
        db.Index('idx_bookings_space_date_status_time', 'parking_space_id', 'booking_date', 'status', 'start_time', 'end_time'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_reference = db.Column(db.String(30), unique=True, nullable=False, index=True)
    parent_booking_id = db.Column(db.Integer, db.ForeignKey('parent_bookings.id', ondelete='SET NULL'), nullable=True, index=True)
    session_index = db.Column(db.Integer, nullable=False, default=1)
    reserved_slot_number = db.Column(db.Integer, nullable=True)

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    parking_space_id = db.Column(db.Integer, db.ForeignKey('parking_spaces.id', ondelete='CASCADE'), nullable=False)
    
    booking_date = db.Column(db.Date, nullable=False, index=True)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=False)
    duration_hours = db.Column(db.Numeric(5, 2), nullable=False)
    
    vehicle_type = db.Column(db.String(50), nullable=False)
    vehicle_plate = db.Column(db.String(30), nullable=False)
    total_price = db.Column(db.Numeric(10, 2), nullable=False)
    
    # Payment status tracking (PAID, PENDING, REFUNDED, FAILED)
    payment_status = db.Column(db.String(20), nullable=False, default='PAID', index=True)
    payment_method = db.Column(db.String(50), nullable=False, default='UPI / Online')
    payment_transaction_id = db.Column(db.String(100), nullable=True, index=True)
    
    # State transitions:
    # Existing: PENDING -> APPROVED -> ACTIVE (Checked-In) -> COMPLETED (Checked-Out) | CANCELLED | REJECTED
    # Extended: UPCOMING -> ACTIVE -> OVERTIME -> FINE_PENDING -> FINE_PAID (or COMPLETED when no fine)
    status = db.Column(db.String(20), nullable=False, default='PENDING', index=True)
    
    # Unique cryptographic check-in/out verification token
    qr_token = db.Column(db.String(100), unique=True, nullable=False, index=True)
    
    check_in_time = db.Column(db.DateTime, nullable=True)
    check_out_time = db.Column(db.DateTime, nullable=True)
    actual_exit_time = db.Column(db.DateTime, nullable=True)

    # Overtime & Fine summary columns (source of truth for detailed fine breakdown is overtime_fines)
    overtime_minutes = db.Column(db.Integer, nullable=False, default=0)
    fine_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))
    fine_payment_status = db.Column(db.String(20), nullable=False, default='NONE', index=True)
    fine_transaction_id = db.Column(db.String(100), nullable=True, index=True)
    expiry_notified_at = db.Column(db.DateTime, nullable=True)
    overtime_activated_at = db.Column(db.DateTime, nullable=True)

    cancellation_reason = db.Column(db.Text, nullable=True)
    is_emergency = db.Column(db.Boolean, nullable=False, default=False)
    
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    # Relationships
    review = db.relationship('Review', backref='booking', uselist=False, cascade="all, delete-orphan")
    overtime_fine = db.relationship('OvertimeFine', backref='booking', uselist=False, cascade="all, delete-orphan")

    @staticmethod
    def generate_reference():
        """Generates a clean human-readable reference e.g., CPS-2026-A8F2K."""
        random_code = uuid.uuid4().hex[:6].upper()
        return f"CPS-{utcnow().year}-{random_code}"

    @staticmethod
    def generate_qr_token():
        """Generates a secure QR payload token."""
        return f"CPS-QR-{uuid.uuid4().hex}"

    @property
    def scheduled_start_at(self):
        return datetime.combine(self.booking_date, self.start_time)

    @property
    def scheduled_end_at(self):
        end_dt = datetime.combine(self.booking_date, self.end_time)
        if self.end_time <= self.start_time:
            end_dt += timedelta(days=1)
        return end_dt

    @property
    def effective_exit_time(self):
        return self.actual_exit_time or self.check_out_time

    @property
    def is_overtime(self):
        return self.status == 'OVERTIME'

    @property
    def has_pending_fine(self):
        return self.status == 'FINE_PENDING' or (
            float(self.fine_amount or 0) > 0 and self.fine_payment_status in ('ACCRUING', 'PENDING')
        )

    @property
    def total_with_fine(self):
        return round(float(self.total_price or 0) + float(self.fine_amount or 0), 2)

    @property
    def display_status(self):
        labels = {
            'PENDING': 'Pending Approval',
            'UPCOMING': 'Upcoming',
            'APPROVED': 'Upcoming (Approved)',
            'ACTIVE': 'Active',
            'OVERTIME': 'Overtime',
            'COMPLETED': 'Completed',
            'FINE_PENDING': 'Fine Pending',
            'FINE_PAID': 'Fine Paid',
            'CANCELLED': 'Cancelled',
            'REJECTED': 'Rejected',
        }
        return labels.get(self.status, self.status)

    def can_check_in(self):
        """Validates if current booking can be checked in."""
        return self.status in ('APPROVED', 'UPCOMING') and self.check_in_time is None

    def can_check_out(self):
        """Validates if current booking can be checked out (supports ACTIVE and OVERTIME)."""
        return (
            self.status in ('ACTIVE', 'OVERTIME')
            and self.check_in_time is not None
            and self.effective_exit_time is None
        )

    def can_cancel(self):
        """Only PENDING, UPCOMING, or APPROVED bookings before check-in can be cancelled."""
        return self.status in ('PENDING', 'APPROVED', 'UPCOMING') and self.check_in_time is None

    def can_pay_fine(self):
        """Allows fine payment when session exited with an unpaid overtime fine."""
        return (
            self.status == 'FINE_PENDING'
            and float(self.fine_amount or 0) > 0
            and self.fine_payment_status != 'PAID'
        )

    def to_dict(self):
        exit_dt = self.effective_exit_time
        return {
            'id': self.id,
            'booking_reference': self.booking_reference,
            'parent_booking_id': self.parent_booking_id,
            'parent_reference': self.parent_booking.parent_reference if self.parent_booking else None,
            'session_index': self.session_index,
            'reserved_slot_number': self.reserved_slot_number,
            'user_id': self.user_id,
            'driver_name': self.driver.name if self.driver else 'N/A',
            'driver_phone': self.driver.phone if self.driver else 'N/A',
            'parking_space_id': self.parking_space_id,
            'parking_title': self.parking_space.title if self.parking_space else 'N/A',
            'parking_address': self.parking_space.address if self.parking_space else 'N/A',
            'booking_date': self.booking_date.strftime('%Y-%m-%d') if self.booking_date else '',
            'start_time': self.start_time.strftime('%H:%M') if self.start_time else '',
            'end_time': self.end_time.strftime('%H:%M') if self.end_time else '',
            'duration_hours': float(self.duration_hours),
            'vehicle_type': self.vehicle_type,
            'vehicle_plate': self.vehicle_plate,
            'total_price': float(self.total_price),
            'overtime_minutes': int(self.overtime_minutes or 0),
            'fine_amount': float(self.fine_amount or 0),
            'fine_payment_status': self.fine_payment_status,
            'fine_transaction_id': self.fine_transaction_id,
            'total_with_fine': self.total_with_fine,
            'payment_status': self.payment_status,
            'payment_method': self.payment_method,
            'payment_transaction_id': self.payment_transaction_id,
            'status': self.status,
            'display_status': self.display_status,
            'qr_token': self.qr_token,
            'check_in_time': self.check_in_time.strftime('%Y-%m-%d %H:%M:%S') if self.check_in_time else None,
            'check_out_time': self.check_out_time.strftime('%Y-%m-%d %H:%M:%S') if self.check_out_time else None,
            'actual_exit_time': exit_dt.strftime('%Y-%m-%d %H:%M:%S') if exit_dt else None,
            'is_emergency': self.is_emergency,
            'has_review': self.review is not None
        }

    def __repr__(self):
        return f"<Booking {self.booking_reference} ({self.status})>"
