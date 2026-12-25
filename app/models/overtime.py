from decimal import Decimal
from app import db
from app.utils.timezone import utcnow


class OvertimeFineConfig(db.Model):
    """
    Administrator-configurable overtime fine policy.
    A row with parking_space_id=NULL represents the global default policy.
    Optional per-space rows override the global default for specific spaces.
    """
    __tablename__ = 'overtime_fine_configs'

    id = db.Column(db.Integer, primary_key=True)
    parking_space_id = db.Column(
        db.Integer,
        db.ForeignKey('parking_spaces.id', ondelete='CASCADE'),
        unique=True,
        nullable=True,
        index=True
    )

    grace_period_minutes = db.Column(db.Integer, nullable=False, default=0)
    billing_interval_minutes = db.Column(db.Integer, nullable=False, default=30)
    fine_amount_per_interval = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('50.00'))

    # Rounding policies: CEIL, FLOOR, NEAREST, EXACT
    rounding_policy = db.Column(db.String(20), nullable=False, default='CEIL')
    max_fine_cap = db.Column(db.Numeric(10, 2), nullable=True)

    # Minimum gap between recurring "overtime still accruing" notifications
    notification_interval_minutes = db.Column(db.Integer, nullable=False, default=30)

    is_active = db.Column(db.Boolean, nullable=False, default=True)
    updated_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    parking_space = db.relationship('ParkingSpace', foreign_keys=[parking_space_id])
    updater = db.relationship('User', foreign_keys=[updated_by])

    def to_dict(self):
        return {
            'id': self.id,
            'parking_space_id': self.parking_space_id,
            'parking_space_title': self.parking_space.title if self.parking_space else 'Global Default',
            'grace_period_minutes': int(self.grace_period_minutes or 0),
            'billing_interval_minutes': int(self.billing_interval_minutes or 30),
            'fine_amount_per_interval': float(self.fine_amount_per_interval or 0),
            'rounding_policy': self.rounding_policy,
            'max_fine_cap': float(self.max_fine_cap) if self.max_fine_cap is not None else None,
            'notification_interval_minutes': int(self.notification_interval_minutes or 30),
            'is_active': self.is_active,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }

    def __repr__(self):
        scope = f"Space {self.parking_space_id}" if self.parking_space_id else "Global"
        return f"<OvertimeFineConfig {scope}: ₹{self.fine_amount_per_interval}/{self.billing_interval_minutes}m ({self.rounding_policy})>"


class OvertimeFine(db.Model):
    """
    Individual overtime fine record linked 1:1 to a daily booking session.
    UNIQUE(booking_id) enforces duplicate-fine prevention at the database level.
    """
    __tablename__ = 'overtime_fines'
    __table_args__ = (
        db.Index('idx_overtime_fines_user_status', 'user_id', 'fine_status'),
        db.Index('idx_overtime_fines_space_status', 'parking_space_id', 'fine_status'),
    )

    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(
        db.Integer,
        db.ForeignKey('bookings.id', ondelete='CASCADE'),
        unique=True,
        nullable=False,
        index=True
    )
    parent_booking_id = db.Column(
        db.Integer,
        db.ForeignKey('parent_bookings.id', ondelete='SET NULL'),
        nullable=True,
        index=True
    )
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    parking_space_id = db.Column(db.Integer, db.ForeignKey('parking_spaces.id', ondelete='CASCADE'), nullable=False, index=True)

    scheduled_end_at = db.Column(db.DateTime, nullable=False)
    actual_exit_at = db.Column(db.DateTime, nullable=True)

    overtime_minutes = db.Column(db.Integer, nullable=False, default=0)
    billable_intervals = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))

    # Snapshot of policy rules applied to this fine for audit accuracy
    applied_grace_minutes = db.Column(db.Integer, nullable=False, default=0)
    applied_interval_minutes = db.Column(db.Integer, nullable=False, default=30)
    applied_rate_per_interval = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('50.00'))
    applied_rounding_policy = db.Column(db.String(20), nullable=False, default='CEIL')
    applied_max_fine_cap = db.Column(db.Numeric(10, 2), nullable=True)

    fine_amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))

    # fine_status: ACCRUING, FINE_PENDING, FINE_PAID, WAIVED
    fine_status = db.Column(db.String(20), nullable=False, default='ACCRUING', index=True)
    # fine_payment_status: UNPAID, PENDING, PAID, FAILED
    fine_payment_status = db.Column(db.String(20), nullable=False, default='UNPAID', index=True)
    fine_transaction_id = db.Column(db.String(100), unique=True, nullable=True, index=True)
    paid_at = db.Column(db.DateTime, nullable=True)

    # Deduplication timestamps for notifications
    expiry_notified_at = db.Column(db.DateTime, nullable=True)
    overtime_notified_at = db.Column(db.DateTime, nullable=True)
    last_update_notified_at = db.Column(db.DateTime, nullable=True)
    fine_paid_notified_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    # Relationships
    user = db.relationship('User', foreign_keys=[user_id])
    parking_space = db.relationship('ParkingSpace', foreign_keys=[parking_space_id])
    parent_booking = db.relationship('ParentBooking', foreign_keys=[parent_booking_id], backref=db.backref('overtime_fines', lazy=True))

    def to_dict(self):
        return {
            'id': self.id,
            'booking_id': self.booking_id,
            'parent_booking_id': self.parent_booking_id,
            'user_id': self.user_id,
            'parking_space_id': self.parking_space_id,
            'scheduled_end_at': self.scheduled_end_at.strftime('%Y-%m-%d %H:%M:%S') if self.scheduled_end_at else None,
            'actual_exit_at': self.actual_exit_at.strftime('%Y-%m-%d %H:%M:%S') if self.actual_exit_at else None,
            'overtime_minutes': int(self.overtime_minutes or 0),
            'billable_intervals': float(self.billable_intervals or 0),
            'applied_grace_minutes': int(self.applied_grace_minutes or 0),
            'applied_interval_minutes': int(self.applied_interval_minutes or 30),
            'applied_rate_per_interval': float(self.applied_rate_per_interval or 0),
            'applied_rounding_policy': self.applied_rounding_policy,
            'applied_max_fine_cap': float(self.applied_max_fine_cap) if self.applied_max_fine_cap is not None else None,
            'fine_amount': float(self.fine_amount or 0),
            'fine_status': self.fine_status,
            'fine_payment_status': self.fine_payment_status,
            'fine_transaction_id': self.fine_transaction_id,
            'paid_at': self.paid_at.strftime('%Y-%m-%d %H:%M:%S') if self.paid_at else None,
        }

    def __repr__(self):
        return f"<OvertimeFine Booking={self.booking_id} {self.overtime_minutes}m ₹{self.fine_amount} ({self.fine_status})>"
