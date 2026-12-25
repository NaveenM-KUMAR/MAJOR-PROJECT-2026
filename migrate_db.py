"""
Idempotent Database Migration Runner for Community Parking System.
Safely adds tables, columns, indexes, and default overtime configuration
for both MySQL and SQLite without dropping or losing any existing records.

Usage:
    python migrate_db.py
"""
from decimal import Decimal
from sqlalchemy import inspect, text
from app import create_app, db
from app.models import OvertimeFineConfig


def _get_existing_columns(inspector, table_name):
    if not inspector.has_table(table_name):
        return set()
    return {col['name'] for col in inspector.get_columns(table_name)}


def _get_existing_indexes(inspector, table_name):
    if not inspector.has_table(table_name):
        return set()
    indexes = {idx['name'] for idx in inspector.get_indexes(table_name) if idx.get('name')}
    try:
        for uq in inspector.get_unique_constraints(table_name):
            if uq.get('name'):
                indexes.add(uq['name'])
    except Exception:
        pass
    return indexes


def run_migrations(app=None):
    """Applies additive schema updates safely on the active SQLAlchemy database."""
    owns_app = app is None
    if owns_app:
        app = create_app()

    with app.app_context():
        engine = db.engine
        dialect = engine.dialect.name  # 'mysql' or 'sqlite'
        print(f"[migrate] Connected dialect: {dialect} | URL: {engine.url.render_as_string(hide_password=True)}")

        # 1. Create any new tables (parent_bookings, overtime_fine_configs, overtime_fines, payment_transactions)
        db.create_all()
        inspector = inspect(engine)

        # 2. Additive columns for existing `bookings` table
        existing_cols = _get_existing_columns(inspector, 'bookings')
        bookings_additions = [
            ('parent_booking_id', 'INT NULL' if dialect == 'mysql' else 'INTEGER'),
            ('session_index', 'INT NOT NULL DEFAULT 1' if dialect == 'mysql' else 'INTEGER NOT NULL DEFAULT 1'),
            ('reserved_slot_number', 'INT NULL' if dialect == 'mysql' else 'INTEGER'),
            ('actual_exit_time', 'DATETIME NULL' if dialect == 'mysql' else 'DATETIME'),
            ('overtime_minutes', 'INT NOT NULL DEFAULT 0' if dialect == 'mysql' else 'INTEGER NOT NULL DEFAULT 0'),
            ('fine_amount', 'DECIMAL(10,2) NOT NULL DEFAULT 0.00' if dialect == 'mysql' else 'NUMERIC(10,2) NOT NULL DEFAULT 0.00'),
            ('fine_payment_status', "VARCHAR(20) NOT NULL DEFAULT 'NONE'"),
            ('fine_transaction_id', 'VARCHAR(100) NULL' if dialect == 'mysql' else 'VARCHAR(100)'),
            ('expiry_notified_at', 'DATETIME NULL' if dialect == 'mysql' else 'DATETIME'),
            ('overtime_activated_at', 'DATETIME NULL' if dialect == 'mysql' else 'DATETIME'),
        ]

        added_cols = []
        with engine.begin() as conn:
            # Ensure MySQL ENUM columns (from legacy schema.sql) become VARCHAR(20)
            if dialect == 'mysql':
                conn.execute(text("ALTER TABLE `bookings` MODIFY COLUMN `status` VARCHAR(20) NOT NULL DEFAULT 'PENDING'"))
                conn.execute(text("ALTER TABLE `bookings` MODIFY COLUMN `payment_status` VARCHAR(20) NOT NULL DEFAULT 'PAID'"))

            for col_name, col_def in bookings_additions:
                if col_name not in existing_cols:
                    if dialect == 'mysql':
                        conn.execute(text(f"ALTER TABLE `bookings` ADD COLUMN `{col_name}` {col_def}"))
                    else:
                        conn.execute(text(f"ALTER TABLE bookings ADD COLUMN {col_name} {col_def}"))
                    added_cols.append(col_name)

            # Backfill actual_exit_time for previously completed bookings where check_out_time exists
            conn.execute(text(
                "UPDATE bookings SET actual_exit_time = check_out_time "
                "WHERE actual_exit_time IS NULL AND check_out_time IS NOT NULL"
            ))

            # Ensure helpful indexes & unique constraint exist
            existing_idxs = _get_existing_indexes(inspect(conn), 'bookings')
            if 'idx_bookings_space_date_status_time' not in existing_idxs:
                conn.execute(text(
                    "CREATE INDEX idx_bookings_space_date_status_time "
                    "ON bookings (parking_space_id, booking_date, status, start_time, end_time)"
                ))
            if 'uq_parent_booking_date' not in existing_idxs:
                conn.execute(text(
                    "CREATE UNIQUE INDEX uq_parent_booking_date "
                    "ON bookings (parent_booking_id, booking_date)"
                ))
            if 'ix_bookings_parent_booking_id' not in existing_idxs and 'idx_bookings_parent_booking_id' not in existing_idxs:
                conn.execute(text(
                    "CREATE INDEX idx_bookings_parent_booking_id ON bookings (parent_booking_id)"
                ))
            if 'ix_bookings_fine_payment_status' not in existing_idxs and 'idx_bookings_fine_payment_status' not in existing_idxs:
                conn.execute(text(
                    "CREATE INDEX idx_bookings_fine_payment_status ON bookings (fine_payment_status)"
                ))
            if 'ix_bookings_fine_transaction_id' not in existing_idxs and 'idx_bookings_fine_transaction_id' not in existing_idxs:
                conn.execute(text(
                    "CREATE INDEX idx_bookings_fine_transaction_id ON bookings (fine_transaction_id)"
                ))

            # Add MySQL FK for parent_booking_id if not already present
            if dialect == 'mysql':
                fks = inspect(conn).get_foreign_keys('bookings')
                has_parent_fk = any('parent_booking_id' in (fk.get('constrained_columns') or []) for fk in fks)
                if not has_parent_fk:
                    conn.execute(text(
                        "ALTER TABLE `bookings` ADD CONSTRAINT `fk_bookings_parent_booking` "
                        "FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL"
                    ))

        # 3. Seed default global overtime fine configuration if missing
        global_cfg = OvertimeFineConfig.query.filter(OvertimeFineConfig.parking_space_id.is_(None)).first()
        if not global_cfg:
            global_cfg = OvertimeFineConfig(
                parking_space_id=None,
                grace_period_minutes=0,
                billing_interval_minutes=30,
                fine_amount_per_interval=Decimal('50.00'),
                rounding_policy='CEIL',
                max_fine_cap=None,
                notification_interval_minutes=30,
                is_active=True
            )
            db.session.add(global_cfg)
            db.session.commit()
            print("[migrate] Seeded default global overtime configuration (₹50 / 30 min, CEIL, 0 min grace).")

        print(f"[migrate] Added columns to bookings: {added_cols if added_cols else 'None (already up to date)'}")
        print("[migrate] Migration completed successfully without data loss.")
        return True


if __name__ == '__main__':
    run_migrations()
