"""
Centralized Role-Aware Notification Service for Community Parking System.
Supports Driver, Owner, and Admin in-app notifications with multi-tab role isolation.
Uses the existing SQLAlchemy `notifications` table — zero external services or Supabase.
"""
from urllib.parse import urlparse
from app import db
from app.models.notification import Notification
from app.models.user import User

VALID_SCOPES = ('driver', 'owner', 'admin')


def notify_user(user_id, title, message, link=None):
    """Queues an in-app Notification row for a specific user (caller commits)."""
    if not user_id:
        return None
    notif = Notification(
        user_id=user_id,
        title=str(title)[:150],
        message=str(message),
        link=link,
        is_read=False
    )
    db.session.add(notif)
    return notif


def notify_admins(title, message, link='/admin/dashboard'):
    """Queues an in-app Notification for every active ADMIN user (caller commits)."""
    admins = User.query.filter_by(role='ADMIN', status='ACTIVE').all()
    created = []
    for admin in admins:
        n = notify_user(admin.id, title, message, link=link)
        if n:
            created.append(n)
    return created


def infer_scope_from_path(path_or_url):
    """Infers portal role scope ('admin' | 'owner' | 'driver') from a URL path or referrer."""
    if not path_or_url:
        return None
    try:
        path = urlparse(path_or_url).path
    except Exception:
        path = str(path_or_url)
    if path.startswith('/admin'):
        return 'admin'
    if path.startswith('/owner') or path.startswith('/api/owner') or path == '/api/analytics/owner':
        return 'owner'
    if path.startswith('/driver'):
        return 'driver'
    return None


def resolve_scoped_user_id(session, explicit_scope=None, referrer=None):
    """
    Resolves the intended user_id safely for multi-tab role testing:
    Prefers explicit_scope ('admin'/'owner'/'driver'), then referrer prefix,
    then falls back to session['user_id'].
    """
    scope = (explicit_scope or '').strip().lower()
    if scope not in VALID_SCOPES:
        scope = infer_scope_from_path(referrer)

    if scope and f'{scope}_user_id' in session:
        return session[f'{scope}_user_id'], scope

    user_id = session.get('user_id')
    fallback_scope = (session.get('role') or '').lower()
    return user_id, (fallback_scope if fallback_scope in VALID_SCOPES else None)


def is_safe_internal_link(link):
    """Ensures notification redirect targets stay strictly within this application."""
    if not link or not isinstance(link, str):
        return False
    return link.startswith('/') and not link.startswith('//')


def mark_notification_read(notif_id, user_id):
    notif = Notification.query.filter_by(id=notif_id, user_id=user_id).first()
    if not notif:
        return None
    if not notif.is_read:
        notif.is_read = True
        db.session.commit()
    return notif


def mark_all_notifications_read(user_id):
    updated = Notification.query.filter_by(user_id=user_id, is_read=False).update({'is_read': True})
    db.session.commit()
    return updated


def get_notifications_payload(user_id, limit=8):
    unread_count = Notification.query.filter_by(user_id=user_id, is_read=False).count()
    items = (
        Notification.query.filter_by(user_id=user_id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(limit)
        .all()
    )
    return unread_count, items
