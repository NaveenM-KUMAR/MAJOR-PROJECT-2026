from decimal import Decimal
from app import db
from app.utils.timezone import utcnow


class PaymentTransaction(db.Model):
    """
    Central ledger for all booking and overtime fine payment transactions.
    Enforces idempotency keys and unique transaction/UTR references to prevent duplicate payments.
    """
    __tablename__ = 'payment_transactions'
    __table_args__ = (
        db.Index('idx_payment_txn_user_purpose', 'user_id', 'payment_purpose'),
        db.Index('idx_payment_txn_fine_status', 'overtime_fine_id', 'status'),
    )

    id = db.Column(db.Integer, primary_key=True)
    transaction_reference = db.Column(db.String(100), unique=True, nullable=False, index=True)
    idempotency_key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)

    # BOOKING | OVERTIME_FINE
    payment_purpose = db.Column(db.String(20), nullable=False, index=True)

    parent_booking_id = db.Column(db.Integer, db.ForeignKey('parent_bookings.id', ondelete='SET NULL'), nullable=True, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('bookings.id', ondelete='SET NULL'), nullable=True, index=True)
    overtime_fine_id = db.Column(db.Integer, db.ForeignKey('overtime_fines.id', ondelete='SET NULL'), nullable=True, index=True)

    amount = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal('0.00'))
    currency = db.Column(db.String(10), nullable=False, default='INR')
    payment_method = db.Column(db.String(50), nullable=False, default='UPI / Google Pay')
    payee_vpa = db.Column(db.String(100), nullable=True)
    external_utr = db.Column(db.String(100), unique=True, nullable=True)

    # INITIATED | PENDING | VERIFIED | FAILED | REFUNDED
    status = db.Column(db.String(20), nullable=False, default='INITIATED', index=True)
    failure_reason = db.Column(db.String(255), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    metadata_json = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    user = db.relationship('User', foreign_keys=[user_id])
    parent_booking = db.relationship('ParentBooking', foreign_keys=[parent_booking_id], backref=db.backref('transactions', lazy=True))
    booking = db.relationship('Booking', foreign_keys=[booking_id], backref=db.backref('transactions', lazy=True))
    overtime_fine = db.relationship('OvertimeFine', foreign_keys=[overtime_fine_id], backref=db.backref('transactions', lazy=True))

    def to_dict(self):
        return {
            'id': self.id,
            'transaction_reference': self.transaction_reference,
            'idempotency_key': self.idempotency_key,
            'user_id': self.user_id,
            'payment_purpose': self.payment_purpose,
            'parent_booking_id': self.parent_booking_id,
            'booking_id': self.booking_id,
            'overtime_fine_id': self.overtime_fine_id,
            'amount': float(self.amount or 0),
            'currency': self.currency,
            'payment_method': self.payment_method,
            'payee_vpa': self.payee_vpa,
            'external_utr': self.external_utr,
            'status': self.status,
            'failure_reason': self.failure_reason,
            'verified_at': self.verified_at.strftime('%Y-%m-%d %H:%M:%S') if self.verified_at else None,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }

    def __repr__(self):
        return f"<PaymentTransaction {self.transaction_reference} ({self.payment_purpose} ₹{self.amount} {self.status})>"
