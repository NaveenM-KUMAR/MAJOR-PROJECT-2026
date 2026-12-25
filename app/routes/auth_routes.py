from flask import Blueprint, render_template, request, redirect, url_for, flash, session
from sqlalchemy.exc import IntegrityError
from app import db
from app.models.user import User
from app.models.parking import ParkingSpace
from app.models.notification import Notification
from app.services.auth_service import register_user, authenticate_user, logout_user, ALLOWED_PUBLIC_ROLES
from app.services.notification_service import is_safe_internal_link
from app.utils.decorators import login_required
from app.utils.file_handler import save_uploaded_file

auth_bp = Blueprint('auth', __name__)

@auth_bp.route('/')
def index():
    """Public Landing Page showcasing Community Parking System features."""
    if 'user_id' in session:
        return redirect(url_for('auth.dashboard_redirect'))
        
    # Highlight top featured community parking spaces
    featured_spaces = ParkingSpace.query.filter_by(
        is_active=True,
        approval_status='APPROVED'
    ).limit(6).all()
    
    return render_template('index.html', featured_spaces=featured_spaces)


@auth_bp.route('/how-it-works')
def how_it_works():
    """Explains community sharing model for Drivers & Property Owners."""
    return render_template('how_it_works.html')


@auth_bp.route('/register', methods=['GET', 'POST'])
@auth_bp.route('/auth/register', methods=['GET', 'POST'])
def register():
    """User & Property Owner Registration."""
    is_switch = bool(request.args.get('switch') or request.form.get('switch'))
    if 'user_id' in session and not is_switch:
        return redirect(url_for('auth.dashboard_redirect'))

    requested_role = request.args.get('role', 'DRIVER').strip().upper()
    selected_role = requested_role if requested_role in ALLOWED_PUBLIC_ROLES else 'DRIVER'

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        phone = request.form.get('phone', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')
        role = request.form.get('role', 'DRIVER').strip().upper()
        if role not in ALLOWED_PUBLIC_ROLES:
            flash('Invalid account role selected. Only Driver or Space Owner registration is permitted.', 'danger')
            return render_template('auth/register.html', selected_role='DRIVER', is_switch=is_switch), 400
        selected_role = role
        
        owner_address = request.form.get('owner_address', '').strip()
        owner_id_proof_file = request.files.get('owner_id_proof')

        if not name or not email or not phone or not password:
            flash('Please complete all required fields.', 'warning')
            return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)

        if password != confirm_password:
            flash('Passwords do not match. Please verify.', 'danger')
            return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)

        if len(password) < 6:
            flash('Password must be at least 6 characters.', 'warning')
            return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)

        saved_proof_filename = None
        if role == 'OWNER' and owner_id_proof_file and owner_id_proof_file.filename:
            try:
                saved_proof_filename = save_uploaded_file(owner_id_proof_file, custom_prefix='owner_id')
            except Exception as e:
                flash(f"Error uploading ID document: {str(e)}", 'danger')
                return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)

        success, result = register_user(
            name=name,
            email=email,
            phone=phone,
            password=password,
            role=role,
            owner_address=owner_address if role == 'OWNER' else None,
            owner_id_proof=saved_proof_filename
        )

        if not success:
            flash(result, 'danger')
            return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)

        if role == 'OWNER':
            flash('Registration submitted! Your owner account is pending verification by our admin team.', 'info')
        else:
            flash('Account created successfully! Please log in.', 'success')

        return redirect(url_for('auth.login', switch=1) if is_switch else url_for('auth.login'))

    return render_template('auth/register.html', selected_role=selected_role, is_switch=is_switch)


@auth_bp.route('/login', methods=['GET', 'POST'])
@auth_bp.route('/auth/login', methods=['GET', 'POST'])
def login():
    """Unified user authentication for all roles with multi-tab role switcher."""
    if request.method == 'GET' and 'user_id' in session and not request.args.get('switch'):
        return redirect(url_for('auth.dashboard_redirect'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')

        if not email or not password:
            flash('Please enter both email and password.', 'warning')
            return render_template('auth/login.html')

        success, user_or_err = authenticate_user(email, password)
        if not success:
            flash(user_or_err, 'danger')
            return render_template('auth/login.html')

        flash(f"Welcome back, {user_or_err.name}!", 'success')
        
        next_page = request.args.get('next')
        if is_safe_internal_link(next_page) and '\\' not in next_page:
            return redirect(next_page)
            
        return redirect(url_for('auth.dashboard_redirect'))

    return render_template('auth/login.html')


@auth_bp.route('/logout')
@auth_bp.route('/auth/logout')
def logout():
    """Logs out current user."""
    logout_user()
    flash('You have been logged out securely.', 'info')
    return redirect(url_for('auth.login'))


@auth_bp.route('/dashboard')
@login_required
def dashboard_redirect():
    """Smart router directing users to role-specific dashboard."""
    role = session.get('role')
    if role == 'ADMIN':
        return redirect(url_for('admin.dashboard'))
    elif role == 'OWNER':
        return redirect(url_for('owner.dashboard'))
    else:
        return redirect(url_for('driver.dashboard'))


@auth_bp.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    """View and update profile settings."""
    user = db.session.get(User, session['user_id'])
    
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        phone = request.form.get('phone', '').strip()
        new_password = request.form.get('new_password', '')
        
        if name:
            user.name = name
            session['user_name'] = name
        if phone and phone != user.phone:
            existing_phone = User.query.filter(User.phone == phone, User.id != user.id).first()
            if existing_phone:
                flash('That phone number is already registered to another account.', 'danger')
                return redirect(url_for('auth.profile'))
            user.phone = phone

        if user.is_owner or user.role in ['OWNER', 'ADMIN']:
            upi_id = request.form.get('upi_id', '').strip()
            user.upi_id = upi_id if upi_id else None
            
        if new_password:
            if len(new_password) < 6:
                flash('New password must be at least 6 characters long.', 'warning')
            else:
                user.set_password(new_password)
                flash('Password updated successfully.', 'success')

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('Could not update profile due to duplicate contact details.', 'danger')
            return redirect(url_for('auth.profile'))
        flash('Profile updated successfully!', 'success')
        return redirect(url_for('auth.profile'))
        
    return render_template('auth/profile.html', user=user)


@auth_bp.route('/notifications')
@login_required
def notifications_center():
    """Unified role-aware notifications history page."""
    from app.services.notification_service import resolve_scoped_user_id
    explicit_scope = request.args.get('scope')
    target_uid, role_scope = resolve_scoped_user_id(session, explicit_scope=explicit_scope, referrer=request.referrer)
    target_user = db.session.get(User, target_uid)
    if not target_user:
        return redirect(url_for('auth.login'))

    filter_mode = request.args.get('filter', 'all').lower()
    q = Notification.query.filter_by(user_id=target_user.id)
    if filter_mode == 'unread':
        q = q.filter_by(is_read=False)
    items = q.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(100).all()
    unread_count = Notification.query.filter_by(user_id=target_user.id, is_read=False).count()

    role_labels = {'driver': 'Driver', 'owner': 'Owner', 'admin': 'Admin'}
    return render_template(
        'notifications.html',
        target_user=target_user,
        notifications=items,
        unread_count=unread_count,
        filter_mode=filter_mode,
        role_scope=role_scope or target_user.role.lower(),
        role_label=role_labels.get((role_scope or target_user.role.lower()), target_user.role.title()),
        current_endpoint='auth.notifications_center',
    )


@auth_bp.route('/notifications/open/<int:notif_id>')
@login_required
def open_notification(notif_id):
    """Marks a notification read (role-scoped for multi-tab safety) and redirects to its target link."""
    from app.services.notification_service import resolve_scoped_user_id, mark_notification_read, is_safe_internal_link
    target_uid, role_scope = resolve_scoped_user_id(
        session,
        explicit_scope=request.args.get('scope'),
        referrer=request.referrer
    )
    notif = mark_notification_read(notif_id, target_uid)
    if notif and is_safe_internal_link(notif.link):
        return redirect(notif.link)

    fallback = {
        'admin': url_for('admin.notifications'),
        'owner': url_for('owner.notifications'),
        'driver': url_for('driver.notifications'),
    }.get(role_scope, url_for('auth.notifications_center'))
    return redirect(fallback)


@auth_bp.route('/notifications/mark-read/<int:notif_id>', methods=['POST'])
@login_required
def mark_notification_read(notif_id):
    """Marks a user notification as read (respects multi-tab role scope)."""
    from app.services.notification_service import resolve_scoped_user_id, mark_notification_read as _mark_read
    explicit_scope = request.form.get('scope') or request.args.get('scope')
    target_uid, _ = resolve_scoped_user_id(session, explicit_scope=explicit_scope, referrer=request.referrer)
    _mark_read(notif_id, target_uid)
    return redirect(request.referrer or url_for('auth.dashboard_redirect'))


@auth_bp.route('/notifications/mark-all-read', methods=['POST'])
@login_required
def mark_all_notifications_read():
    """Marks all notifications as read for the active role tab user."""
    from app.services.notification_service import resolve_scoped_user_id, mark_all_notifications_read as _mark_all
    explicit_scope = request.form.get('scope') or request.args.get('scope')
    target_uid, _ = resolve_scoped_user_id(session, explicit_scope=explicit_scope, referrer=request.referrer)
    if target_uid:
        _mark_all(target_uid)
    return redirect(request.referrer or url_for('auth.dashboard_redirect'))
