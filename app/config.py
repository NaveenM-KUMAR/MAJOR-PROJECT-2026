import logging
import os
import re
import pymysql
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
INSTANCE_DIR = os.path.join(BASE_DIR, 'instance')
os.makedirs(INSTANCE_DIR, exist_ok=True)
SQLITE_DB_PATH = os.path.join(INSTANCE_DIR, 'community_parking.db')


def mask_db_uri(uri):
    """Masks any password inside a SQLAlchemy connection URI before logging."""
    if not uri:
        return ''
    return re.sub(r'://([^:@]+):([^@]+)@', r'://\1:***@', str(uri))


def _resolve_database_config():
    """
    Resolves the active database URI cleanly without silent database switching.

    Priority:
    1. Explicit non-MySQL DATABASE_URL (e.g., sqlite:///... or postgresql://...)
    2. Explicit MySQL configuration (DATABASE_URL=mysql... or DB_BACKEND=mysql)
       - Connects strictly with configured credentials (no password guessing).
       - Logs the exact failure clearly. Only falls back to SQLite if
         ALLOW_SQLITE_FALLBACK=true is explicitly set.
    3. Default (no DB_BACKEND or DB_BACKEND=sqlite): uses local SQLite database
       for reliable exhibition execution.
    """
    db_url = (os.environ.get('DATABASE_URL') or '').strip()
    db_backend = (os.environ.get('DB_BACKEND') or '').strip().lower()
    allow_fallback = (os.environ.get('ALLOW_SQLITE_FALLBACK') or 'false').strip().lower() == 'true'

    if db_url and not db_url.startswith('mysql'):
        backend = 'sqlite' if db_url.startswith('sqlite') else db_url.split(':', 1)[0]
        return db_url, backend, None

    if db_backend == 'mysql' or db_url.startswith('mysql'):
        mysql_user = os.environ.get('MYSQL_USER', 'root')
        mysql_pwd = os.environ.get('MYSQL_PASSWORD', '')
        mysql_host = os.environ.get('MYSQL_HOST', 'localhost')
        mysql_db = os.environ.get('MYSQL_DATABASE', 'community_parking_db')
        try:
            mysql_port = int(os.environ.get('MYSQL_PORT', 3306))
        except (ValueError, TypeError):
            mysql_port = 3306

        # Respect explicit DATABASE_URL when provided
        target_uri = db_url or f"mysql+pymysql://{mysql_user}:{mysql_pwd}@{mysql_host}:{mysql_port}/{mysql_db}"

        try:
            conn = pymysql.connect(
                host=mysql_host,
                user=mysql_user,
                password=mysql_pwd,
                port=mysql_port,
                connect_timeout=3
            )
            cur = conn.cursor()
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{mysql_db}` "
                f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            conn.commit()
            conn.close()
            return target_uri, 'mysql', None
        except Exception as exc:
            err_msg = (
                f"MySQL connection failed for {mysql_user}@{mysql_host}:{mysql_port}/{mysql_db} "
                f"({type(exc).__name__}: {exc})"
            )
            logger.error("[DATABASE] %s", err_msg)
            if not allow_fallback:
                raise RuntimeError(
                    f"{err_msg}. Set valid MYSQL_PASSWORD in .env, or set DB_BACKEND=sqlite "
                    f"(or ALLOW_SQLITE_FALLBACK=true) explicitly."
                ) from exc
            warning = (
                f"{err_msg}. Explicitly fell back to SQLite ({SQLITE_DB_PATH}) "
                f"because ALLOW_SQLITE_FALLBACK=true."
            )
            logger.warning("[DATABASE] %s", warning)
            return f"sqlite:///{SQLITE_DB_PATH}", 'sqlite', warning

    return f"sqlite:///{SQLITE_DB_PATH}", 'sqlite', None


def get_database_uri():
    """Returns the resolved SQLAlchemy URI (preserving backward compatibility)."""
    uri, _backend, _warning = _resolve_database_config()
    return uri


_RESOLVED_DB_URI, _RESOLVED_DB_BACKEND, _RESOLVED_DB_WARNING = _resolve_database_config()


class Config:
    """Base application configuration."""
    SECRET_KEY = os.environ.get('SECRET_KEY', 'cps-dev-secret-key-super-secure-2026')
    APP_BASE_URL = os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5000').rstrip('/')

    # Session & CSRF security
    WTF_CSRF_ENABLED = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() == 'true'

    # Never auto-seed demo records on startup unless explicitly enabled via env
    AUTO_SEED_DEMO = os.environ.get('AUTO_SEED_DEMO', 'false').lower() == 'true'

    # Never allow client-submitted simulated payment failure/success toggles outside testing
    ALLOW_SIMULATED_PAYMENT_OUTCOME = False

    # Payment gateway settings ('local' | 'razorpay')
    PAYMENT_PROVIDER = (os.environ.get('PAYMENT_PROVIDER') or 'local').strip().lower()
    RAZORPAY_KEY_ID = (os.environ.get('RAZORPAY_KEY_ID') or '').strip()
    RAZORPAY_KEY_SECRET = (os.environ.get('RAZORPAY_KEY_SECRET') or '').strip()

    # Uploads settings
    UPLOAD_FOLDER = os.path.join(BASE_DIR, 'app', 'static', 'uploads')
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', 16 * 1024 * 1024))
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}

    # Email settings
    MAIL_SERVER = os.environ.get('MAIL_SERVER', 'smtp.gmail.com')
    MAIL_PORT = int(os.environ.get('MAIL_PORT', 587))
    MAIL_USE_TLS = os.environ.get('MAIL_USE_TLS', 'true').lower() == 'true'
    MAIL_USERNAME = os.environ.get('MAIL_USERNAME', '')
    MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', '')
    MAIL_DEFAULT_SENDER = os.environ.get('MAIL_DEFAULT_SENDER', 'Community Parking System <noreply@cps.com>')

    SQLALCHEMY_DATABASE_URI = _RESOLVED_DB_URI
    DB_BACKEND = _RESOLVED_DB_BACKEND
    DB_CONNECTION_WARNING = _RESOLVED_DB_WARNING
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_recycle': 280,
        'pool_pre_ping': True
    }


class DevelopmentConfig(Config):
    DEBUG = True
    ALLOW_DEMO_ADMIN_SHORTCUT = True


class TestingConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    DB_BACKEND = 'sqlite'
    DB_CONNECTION_WARNING = None
    WTF_CSRF_ENABLED = False
    SECRET_KEY = 'test-secret-key'
    ALLOW_SIMULATED_PAYMENT_OUTCOME = True
    ALLOW_DEMO_ADMIN_SHORTCUT = True
    PAYMENT_PROVIDER = 'local'
    RAZORPAY_KEY_ID = ''
    RAZORPAY_KEY_SECRET = ''


class ProductionConfig(Config):
    DEBUG = False
    TESTING = False
    ALLOW_SIMULATED_PAYMENT_OUTCOME = False
    ALLOW_DEMO_ADMIN_SHORTCUT = False


config_dict = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'production': ProductionConfig,
    'default': DevelopmentConfig
}
