from flask import session
from app import db
from app.models.user import User
from app.services.audit_service import log_audit_event
from app.services.notification_service import notify_user, notify_admins

ALLOWED_PUBLIC_ROLES = ('DRIVER', 'OWNER')


def register_user(name, email, phone, password, role='DRIVER', owner_address=None, owner_id_proof=None, allow_admin=False):
    """
    Registers a new Driver or Owner user.
    ADMIN accounts cannot be created through public registration (allow_admin must be True
    for internal setup/CLI calls only).
    Owners automatically enter 'PENDING' approval status and trigger Admin notifications.
    """
    email = email.strip().lower()
    phone = phone.strip()
    name = name.strip()
    role = (role or 'DRIVER').strip().upper()

    if role not in ALLOWED_PUBLIC_ROLES and not (allow_admin and role == 'ADMIN'):
        log_audit_event(
            action='PRIVILEGE_ESCALATION_BLOCKED',
            target_entity='User',
            target_id=None,
            details=f"Blocked unauthorized registration attempt with role={role} for email={email}",
            actor_id=None
        )
        return False, "Invalid account role selected. Only Driver or Space Owner accounts can be registered."

    if User.query.filter((User.email == email) | (User.phone == phone)).first():
        return False, "An account with this email address or phone number already exists."
        
    user = User(
        name=name,
        email=email,
        phone=phone,
        role=role,
        status='ACTIVE'
    )
    user.set_password(password)
    
    if role == 'OWNER':
        user.owner_status = 'PENDING'
        user.owner_address = owner_address
        user.owner_id_proof = owner_id_proof
    
    db.session.add(user)
    db.session.flush()

    if role == 'OWNER':
        notify_admins(
            title="New Owner Verification Pending",
            message=f"{user.name} ({user.email}) registered as a Property Owner and is awaiting KYC approval.",
            link="/admin/owners?status=PENDING"
        )
        notify_user(
            user.id,
            title="Owner Application Received",
            message="Thank you for registering! Your property owner application is pending admin verification.",
            link="/owner/approval-status"
        )
    else:
        notify_user(
            user.id,
            title="Welcome to Community Parking!",
            message="Your driver account is active. Search nearby spaces and book hourly or multi-day parking.",
            link="/driver/search"
        )

    db.session.commit()
    
    log_audit_event(
        action='USER_REGISTERED',
        target_entity='User',
        target_id=user.id,
        details=f"Registered {role}: {user.email}",
        actor_id=user.id
    )
    
    return True, user


def authenticate_user(email, password):
    """
    Authenticates a user via email and password.
    Returns (success: bool, user_or_error: User|str)
    """
    email = email.strip().lower()
    user = User.query.filter_by(email=email).first()
    
    if not user or not user.check_password(password):
        return False, "Invalid email address or password."
        
    if user.status == 'SUSPENDED':
        return False, "Your account has been suspended. Please contact administrator support."
        
    # Store essential user data in session
    # Store role-scoped session keys to support multi-tab concurrent role testing
    role_key = user.role.lower()
    session[f'{role_key}_user_id'] = user.id
    session[f'{role_key}_user_name'] = user.name
    session[f'{role_key}_email'] = user.email
    session[f'{role_key}_role'] = user.role
    if user.role == 'OWNER':
        session['owner_status'] = user.owner_status
        session['owner_role_status'] = user.owner_status

    # Set active portal default keys
    session['user_id'] = user.id
    session['user_name'] = user.name
    session['email'] = user.email
    session['role'] = user.role
    if user.role == 'OWNER':
        session['owner_status'] = user.owner_status

    log_audit_event(
        action='USER_LOGIN',
        target_entity='User',
        target_id=user.id,
        details=f"Successful login for {user.role}",
        actor_id=user.id
    )
    
    return True, user


def logout_user():
    """Clears active session role and logs audit event."""
    user_id = session.get('user_id')
    current_role = session.get('role', '').lower()
    if user_id:
        log_audit_event(
            action='USER_LOGOUT',
            target_entity='User',
            target_id=user_id,
            details=f"User {current_role.upper()} logged out",
            actor_id=user_id
        )
    if current_role:
        session.pop(f'{current_role}_user_id', None)
        session.pop(f'{current_role}_user_name', None)
        session.pop(f'{current_role}_email', None)
        session.pop(f'{current_role}_role', None)
        session.pop(f'{current_role}_status', None)
        if current_role == 'owner':
            session.pop('owner_role_status', None)

    session.pop('user_id', None)
    session.pop('user_name', None)
    session.pop('email', None)
    session.pop('role', None)
    session.pop('owner_status', None)
