import hmac
import os
import secrets
from datetime import datetime, timedelta
from flask import Flask, render_template, session, redirect, url_for, request, abort, jsonify, flash
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from app.config import config_dict, mask_db_uri

db = SQLAlchemy()


def get_csrf_token():
    """Returns a stable session-bound CSRF token (creates one lazily)."""
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def _enable_sqlite_foreign_keys(engine):
    """Ensures SQLite enforces FOREIGN KEY / ON DELETE CASCADE constraints."""
    if engine.dialect.name != 'sqlite':
        return

    @event.listens_for(engine, 'connect')
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()


def create_app(config_name=None):
    """
    Application Factory for Community Parking System.
    """
    if config_name is None:
        config_name = os.environ.get('FLASK_ENV', 'development')

    app = Flask(__name__)
    cfg_cls = config_dict.get(config_name, config_dict['default'])
    app.config.from_object(cfg_cls)

    # Allow explicit DATABASE_URL override if set after module import (e.g., tests/scripts)
    env_db_url = (os.environ.get('DATABASE_URL') or '').strip()
    if env_db_url and not app.config.get('TESTING'):
        app.config['SQLALCHEMY_DATABASE_URI'] = env_db_url
        app.config['DB_BACKEND'] = 'sqlite' if env_db_url.startswith('sqlite') else env_db_url.split(':', 1)[0]

    # Warn if production runs with the fallback dev secret key
    if config_name == 'production' and app.config.get('SECRET_KEY') == 'cps-dev-secret-key-super-secure-2026':
        app.logger.warning("[SECURITY] Running in production with default SECRET_KEY. Set SECRET_KEY in environment!")

    # Ensure uploads and instance folders exist
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    os.makedirs(os.path.join(app.root_path, '..', 'instance'), exist_ok=True)

    # Initialize SQLAlchemy
    db.init_app(app)

    @app.before_request
    def protect_against_csrf():
        """Session-bound CSRF verification for all state-changing requests."""
        if request.method in ('GET', 'HEAD', 'OPTIONS', 'TRACE'):
            return None
        if app.config.get('TESTING') or not app.config.get('WTF_CSRF_ENABLED', True):
            return None

        session_token = session.get('_csrf_token')
        submitted_token = (
            request.form.get('csrf_token')
            or request.headers.get('X-CSRF-Token')
            or (request.get_json(silent=True) or {}).get('csrf_token')
        )
        if not session_token or not submitted_token or not hmac.compare_digest(str(session_token), str(submitted_token)):
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'success': False, 'message': 'Invalid or missing CSRF token. Please refresh the page.'}), 400
            flash('Your session form token expired or was invalid. Please try again.', 'warning')
            abort(400)
        return None

    @app.before_request
    def resolve_scoped_role_session():
        """
        Enables seamless multi-tab concurrent role testing for viva demonstration:
        Isolates session identity based on the current portal URL prefix (/admin, /owner, /driver).
        API routes (/api/...) explicitly resolve their own scoped identity via
        resolve_scoped_user_id() so unrelated tabs never overwrite payment identity.
        """
        path = request.path
        target_role = None
        if path.startswith('/admin'):
            target_role = 'admin'
        elif path.startswith('/owner') or path.startswith('/api/owner') or path == '/api/analytics/owner':
            target_role = 'owner'
        elif path.startswith('/driver'):
            target_role = 'driver'

        if target_role and f'{target_role}_user_id' in session:
            session['user_id'] = session[f'{target_role}_user_id']
            session['role'] = session[f'{target_role}_role']
            session['user_name'] = session.get(f'{target_role}_user_name', '')
            session['email'] = session.get(f'{target_role}_email', '')
            if target_role == 'owner' and 'owner_role_status' in session:
                session['owner_status'] = session['owner_role_status']

    # Register Jinja context processors & filters
    @app.context_processor
    def inject_current_user():
        from app.models.user import User
        from app.models.notification import Notification
        from app.models.booking import Booking
        current_user = None
        unread_notifications = 0
        recent_notifications = []
        active_stay = None
        active_role_scope = None
        if 'user_id' in session:
            current_user = db.session.get(User, session['user_id'])
            if current_user:
                active_role_scope = (current_user.role or '').lower()
                unread_notifications = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
                recent_notifications = Notification.query.filter_by(user_id=current_user.id).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(8).all()
                if current_user.role == 'DRIVER':
                    active_stay = Booking.query.filter(
                        Booking.user_id == current_user.id,
                        Booking.status.in_(('ACTIVE', 'OVERTIME'))
                    ).order_by(Booking.status.desc()).first()
        return dict(
            current_user=current_user,
            unread_notifications=unread_notifications,
            recent_notifications=recent_notifications,
            active_stay=active_stay,
            active_role_scope=active_role_scope,
            csrf_token=get_csrf_token,
            allow_demo_admin_shortcut=app.config.get('ALLOW_DEMO_ADMIN_SHORTCUT', False),
        )

    @app.template_filter('currency')
    def format_currency(val):
        try:
            return f"₹{float(val):,.2f}"
        except (ValueError, TypeError):
            return "₹0.00"

    @app.template_filter('badge_status')
    def badge_status(status):
        badges = {
            'APPROVED': 'bg-success',
            'UPCOMING': 'bg-info text-dark',
            'ACTIVE': 'bg-primary',
            'OVERTIME': 'bg-danger',
            'COMPLETED': 'bg-dark',
            'FINE_PENDING': 'bg-warning text-dark',
            'FINE_PAID': 'bg-success',
            'PENDING': 'bg-warning text-dark',
            'CANCELLED': 'bg-danger',
            'REJECTED': 'bg-secondary',
            'SUSPENDED': 'bg-danger'
        }
        return badges.get(status, 'bg-info')

    @app.template_filter('format_duration_mins')
    def format_duration_mins(mins):
        try:
            total = max(0, int(mins or 0))
            hrs, rem = divmod(total, 60)
            if hrs and rem:
                return f"{hrs}h {rem}m"
            if hrs:
                return f"{hrs}h"
            return f"{rem}m"
        except (ValueError, TypeError):
            return "0m"

    @app.template_filter('time_ago')
    def time_ago_filter(dt):
        if not dt:
            return '—'
        now = datetime.now()
        diff = now - dt
        seconds = diff.total_seconds()
        if seconds < 0:
            return dt.strftime('%I:%M %p')
        if seconds < 60:
            return 'Just now'
        minutes = int(seconds // 60)
        if minutes < 60:
            return f'{minutes}m ago'
        hours = int(minutes // 60)
        if hours < 24 and dt.date() == now.date():
            return f'{hours}h ago'
        if dt.date() == (now - timedelta(days=1)).date():
            return f'Yesterday, {dt.strftime("%I:%M %p")}'
        if dt.year == now.year:
            return dt.strftime('%b %d, %I:%M %p')
        return dt.strftime('%b %d, %Y, %I:%M %p')

    @app.template_filter('format_time')
    def format_time_filter(t, fmt='%I:%M %p'):
        if not t:
            return '—'
        try:
            return t.strftime(fmt)
        except Exception:
            return str(t)

    @app.template_filter('format_datetime')
    def format_datetime_filter(dt, fmt='%b %d, %Y • %I:%M %p'):
        if not dt:
            return '—'
        try:
            return dt.strftime(fmt)
        except Exception:
            return str(dt)

    @app.template_filter('format_date')
    def format_date_filter(d, fmt='%b %d, %Y'):
        if not d:
            return '—'
        try:
            return d.strftime(fmt)
        except Exception:
            return str(d)

    # Register Blueprints
    from app.routes.auth_routes import auth_bp
    from app.routes.driver_routes import driver_bp
    from app.routes.owner_routes import owner_bp
    from app.routes.admin_routes import admin_bp
    from app.routes.api_routes import api_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(driver_bp, url_prefix='/driver')
    app.register_blueprint(owner_bp, url_prefix='/owner')
    app.register_blueprint(admin_bp, url_prefix='/admin')
    app.register_blueprint(api_bp, url_prefix='/api')

    # Error Handlers
    @app.errorhandler(400)
    def bad_request_error(e):
        return render_template('errors/400.html', error=e), 400

    @app.errorhandler(403)
    def forbidden_error(e):
        return render_template('errors/403.html', error=e), 403

    @app.errorhandler(404)
    def not_found_error(e):
        return render_template('errors/404.html', error=e), 404

    @app.errorhandler(500)
    def internal_server_error(e):
        return render_template('errors/500.html', error=e), 500

    with app.app_context():
        _enable_sqlite_foreign_keys(db.engine)
        db.create_all()
        backend = app.config.get('DB_BACKEND') or db.engine.dialect.name
        masked_uri = mask_db_uri(app.config.get('SQLALCHEMY_DATABASE_URI'))
        app.logger.info(f"[DATABASE] Connected backend={backend.upper()} | URI={masked_uri}")
        if app.config.get('DB_CONNECTION_WARNING'):
            app.logger.warning(f"[DATABASE] {app.config['DB_CONNECTION_WARNING']}")

        try:
            from app.services.overtime_service import ensure_default_overtime_config
            ensure_default_overtime_config()
        except Exception as e:
            app.logger.warning(f"Overtime config seed check: {e}")

        # Only auto-seed demo records when explicitly opted in (prevents resurrecting erased data)
        if not app.config.get('TESTING') and app.config.get('AUTO_SEED_DEMO', False):
            try:
                from app.models.parking import ParkingSpace
                if not ParkingSpace.query.first():
                    from seed_data import seed_database
                    seed_database(app)
            except Exception as e:
                app.logger.warning(f"Auto-seed check: {e}")

    # CLI command for manual or cron-based overtime & no-show maintenance
    @app.cli.command('overtime-sweep')
    def overtime_sweep_command():
        from app.services.scheduler_service import run_scheduled_maintenance
        result = run_scheduled_maintenance(app)
        print(f"Overtime sweep result: {result}")

    # Start lightweight in-process overtime & expiry monitor (disabled during pytest)
    if not app.config.get('TESTING'):
        try:
            from app.services.scheduler_service import start_background_scheduler
            start_background_scheduler(app)
        except Exception as e:
            app.logger.warning(f"Scheduler startup warning: {e}")

    return app
