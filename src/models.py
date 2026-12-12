from extensions import db
from flask_login import UserMixin
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash


class User(UserMixin, db.Model):
    """Admin accounts."""
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(512))
    role = db.Column(db.String(20), default="customer")
    is_admin = db.Column(db.Boolean, default=False)
    is_super_admin = db.Column(db.Boolean, default=False)
    admin_permissions = db.Column(db.JSON, default=lambda: {})

    def get_id(self):
        # Namespaced so a User and a Worker with the same integer id can never
        # be confused by Flask-Login's user_loader.
        return f"user:{self.id}"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)


class Worker(UserMixin, db.Model):
    __tablename__ = 'worker'
    __table_args__ = (
        db.Index('ix_worker_approved_rating', 'is_approved', 'rating'),
    )

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80))
    profession = db.Column(db.String(80))
    location = db.Column(db.String(120))
    price = db.Column(db.Float)
    experience = db.Column(db.Integer)
    rating = db.Column(db.Float, default=0)            # denormalised, kept in sync by rate_worker
    total_ratings = db.Column(db.Integer, default=0)   # denormalised, kept in sync by rate_worker
    photo = db.Column(db.String(500), default='default.png')
    work_images = db.Column(db.Text, default='')       # comma-separated Cloudinary URLs
    phone = db.Column(db.String(20), unique=True)
    email = db.Column(db.String(120), unique=True, nullable=True)
    password_hash = db.Column(db.String(500))
    is_approved = db.Column(db.Boolean, default=False)
    status = db.Column(db.String(20), default="pending")
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    bio = db.Column(db.Text, nullable=True)
    is_verified = db.Column(db.Boolean, default=False)       # paid 'Verified' badge (not the phone check)
    phone_verified = db.Column(db.Boolean, default=False)    # SMS one-time-code check
    verified_at = db.Column(db.DateTime, nullable=True)
    fcm_token = db.Column(db.String(300))
    # Where we send this worker's money (Paystack Transfers to mobile money)
    payout_network = db.Column(db.String(3))            # MTN / VOD / ATL
    payout_number = db.Column(db.String(20))            # local format, e.g. 0241234567
    payout_name = db.Column(db.String(100))
    paystack_recipient_code = db.Column(db.String(60))

    def __repr__(self):
        return f'<Worker {self.name} - {self.profession}>'

    def get_id(self):
        return f"worker:{self.id}"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)


class Customer(db.Model):
    # Customers authenticate through session['customer_id'] (not Flask-Login).
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100))
    email = db.Column(db.String(100), unique=True)
    phone = db.Column(db.String(20), unique=True)   # NULL (not '') when not supplied
    phone_verified = db.Column(db.Boolean, default=False)
    password_hash = db.Column(db.String(500))
    profile_pic = db.Column(db.String(100))

    def __repr__(self):
        return f'<Customer {self.name}>'

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)


class Service(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80))
    category = db.Column(db.String(80))
    location = db.Column(db.String(120))


class Job(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_name = db.Column(db.String(80))
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    phone = db.Column(db.String(20))
    job_type = db.Column(db.String(80))
    location = db.Column(db.String(120))
    description = db.Column(db.Text)
    status = db.Column(db.String(20), default='open')
    budget = db.Column(db.String(50))
    title = db.Column(db.String(200))


class WorkerProfile(db.Model):
    # Currently unused by the routes (Worker already holds bio/photo). Kept so
    # existing databases don't need a migration.
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('worker.id'), unique=True)
    bio = db.Column(db.Text)
    skills = db.Column(db.String(200))
    profile_pic = db.Column(db.String(100))


class Booking(db.Model):
    __table_args__ = (
        db.Index('ix_booking_worker_created', 'worker_id', 'created_at'),
        db.Index('ix_booking_customer_created', 'customer_id', 'created_at'),
        db.Index('ix_booking_paystack_ref', 'paystack_ref'),
    )

    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), nullable=False)
    customer_name = db.Column(db.String(100))
    customer_phone = db.Column(db.String(20))
    customer_email = db.Column(db.String(100))
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True)
    customer_location = db.Column(db.String(200))
    service_needed = db.Column(db.String(100))
    job_date = db.Column(db.String(50))
    details = db.Column(db.Text)
    status = db.Column(db.String(20), default='pending')            # pending / accepted / declined / completed
    payment_status = db.Column(db.String(20), default='pending')    # pending / partially_paid / paid
    paystack_ref = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    worker = db.relationship('Worker', backref='bookings')
    total_amount = db.Column(db.Float, default=200.0)
    commission_amount = db.Column(db.Float, default=0.0)
    worker_payout = db.Column(db.Float, default=0.0)
    rating = db.Column(db.Integer, nullable=True)
    review = db.Column(db.Text, nullable=True)
    payout_status = db.Column(db.String(20), default='unpaid')
    notifications = db.relationship('Notification', cascade="all, delete-orphan")
    paid_amount = db.Column(db.Float, default=0.0)          # cash paid + credit applied (the value the worker earns on)
    credit_applied = db.Column(db.Float, default=0.0)       # part of paid_amount that came from rewards credit
    for_name = db.Column(db.String(100))                    # booked for someone else: who is on site
    for_phone = db.Column(db.String(20))
    proof_images = db.Column(db.Text)                       # comma-separated photo URLs of the finished work
    proof_note = db.Column(db.Text)
    proof_at = db.Column(db.DateTime)
    proposed_amount = db.Column(db.Float, nullable=True)
    proposed_by = db.Column(db.String(20), nullable=True)           # 'customer' or 'worker'
    proposed_status = db.Column(db.String(20), default='none')      # none / pending / accepted / declined


class Notification(db.Model):
    __table_args__ = (
        db.Index('ix_notification_worker_unread', 'worker_id', 'is_read'),
        db.Index('ix_notification_customer_unread', 'customer_id', 'is_read'),
        db.Index('ix_notification_booking', 'booking_id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), nullable=True)
    # FIX: this used to point at user.id (admins). Customers live in the customer table.
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id'))
    message = db.Column(db.String(500))
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    proposed_amount = db.Column(db.Float, nullable=True)
    proposed_by = db.Column(db.Integer, nullable=True)
    proposed_status = db.Column(db.String(20), default='none')


class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)   # = Worker.id
    endpoint = db.Column(db.Text, unique=True, nullable=False)
    p256dh = db.Column(db.Text, nullable=False)
    auth = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class WorkPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), index=True)
    image_url = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Review(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), nullable=False, index=True)
    customer_name = db.Column(db.String(100))
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    worker = db.relationship('Worker', backref='reviews')


class WorkerPayout(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(db.Integer, db.ForeignKey('worker.id'), nullable=False, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id', ondelete='CASCADE'), unique=True, nullable=False)
    customer_paid = db.Column(db.Float, nullable=False)
    platform_fee = db.Column(db.Float, nullable=False)
    worker_earnings = db.Column(db.Float, nullable=False)
    # pending = paid by customer, not yet released | queued = released, waiting to be sent/retried
    # processing = handed to Paystack | paid = arrived | failed = needs a person
    status = db.Column(db.String(20), default='pending')
    released_at = db.Column(db.DateTime)                 # when the customer confirmed the job
    attempts = db.Column(db.Integer, default=0)
    failure_reason = db.Column(db.String(255))
    last_attempt_at = db.Column(db.DateTime)
    provider = db.Column(db.String(10))                      # 'momo' or 'paystack': which service carries this payout
    paystack_transfer_ref = db.Column(db.String(100))   # our transfer reference, whichever provider is used
    recipient_code = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    paid_at = db.Column(db.DateTime)

    worker = db.relationship('Worker', backref='payouts')
    booking = db.relationship('Booking', backref=db.backref('payout', uselist=False, cascade="all, delete-orphan"))


class Payment(db.Model):
    """One row per Paystack charge attempt.

    The unique reference + status make payment settlement idempotent: the
    browser callback and the webhook can both arrive (in any order, any number
    of times) and the booking is only credited once.
    """
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(100), unique=True, nullable=False)
    booking_id = db.Column(db.Integer, db.ForeignKey('booking.id'), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)                    # GHS
    status = db.Column(db.String(20), default='initiated')          # initiated / pending / success / failed / mismatch
    provider = db.Column(db.String(10), default='paystack')         # 'paystack' or 'momo' (MTN MoMo)
    customer_id = db.Column(db.Integer, index=True)                 # who is paying (used to protect the payment pages)
    failure_reason = db.Column(db.String(200))
    credit_used = db.Column(db.Float, default=0.0)                  # credit applied on top of the cash in `amount`
    provider_ref = db.Column(db.String(64))                         # the provider's own transaction id
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    paid_at = db.Column(db.DateTime)

    booking = db.relationship('Booking', backref=db.backref('payments', cascade="all, delete-orphan"))


class PhoneOTP(db.Model):
    """One-time SMS codes. Only a keyed hash of the code is stored, never the code itself."""
    __table_args__ = (
        db.Index('ix_phoneotp_account', 'role', 'user_id', 'created_at'),
    )

    id = db.Column(db.Integer, primary_key=True)
    role = db.Column(db.String(10), nullable=False)          # 'customer' or 'worker'
    user_id = db.Column(db.Integer, nullable=False)
    phone = db.Column(db.String(20), nullable=False)         # the number the code was sent to
    code_hash = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    attempts = db.Column(db.Integer, default=0)
    consumed = db.Column(db.Boolean, default=False)


class CreditEntry(db.Model):
    """Rewards ledger. Positive rows are credit earned; negative 'spend' rows are credit used.
    Credit is worth GHS, never leaves the platform (no cash-out, no transfers) and expires."""
    __table_args__ = (
        db.Index('ix_credit_customer', 'customer_id', 'id'),
        db.Index('ix_credit_ref', 'ref'),
    )

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Float, nullable=False)                      # GHS, signed
    kind = db.Column(db.String(20), nullable=False)                   # welcome / referral_reward / loyalty / spend
    status = db.Column(db.String(12), default='active')               # active / reserved / applied / void
    booking_id = db.Column(db.Integer)
    ref = db.Column(db.String(64))                                    # makes each grant happen once; links a spend to its payment
    note = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime)


class Referral(db.Model):
    """A customer who invited someone. Rewarded only after the invited person's first paid, confirmed job."""
    __table_args__ = (
        db.Index('ix_referral_referrer', 'referrer_id', 'status'),
        db.Index('ix_referral_referred', 'referred_role', 'referred_id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, nullable=False)               # the inviting Customer
    referred_role = db.Column(db.String(10), nullable=False)          # 'customer' or 'worker'
    referred_id = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(12), default='pending')              # pending / rewarded / blocked
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    rewarded_at = db.Column(db.DateTime)
    note = db.Column(db.String(200))
