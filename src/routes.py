"""Application routes.

Notes for maintainers
---------------------
* Workers and admins authenticate with Flask-Login (ids are namespaced:
  "worker:<id>" / "user:<id>").  Customers authenticate with
  session["customer_id"].
* Every route that touches a booking/job verifies ownership in the query.
* Money is only ever credited by _settle_booking_payment(), which is
  idempotent and verifies amount + currency against Paystack.
"""
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import smtplib
import ssl
import time
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps
from urllib.parse import quote, urlparse

import cloudinary.uploader
import requests
from flask import (abort, flash, g, jsonify, make_response, redirect,
                   render_template, request, session, url_for)
from flask import current_app as app
from flask_login import current_user, login_user, logout_user
from itsdangerous import BadSignature, URLSafeTimedSerializer
from PIL import Image
from pywebpush import WebPushException, webpush
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload

import momo
from extensions import db, login_manager
from models import (Booking, CreditEntry, Customer, Job, Notification, Payment, PhoneOTP, Referral,
                    PushSubscription, Review, Service, User, WorkPhoto,
                    Worker, WorkerPayout, WorkerProfile)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:getserviceadmin1@gmail.com")

CURRENCY = "GHS"


def _env_float(name, default, lo=0.0, hi=None):
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = float(default)
    value = max(lo, value)
    return min(value, hi) if hi is not None else value


# The share of each job GetServis keeps, taken from the worker's side (0.05 = 5%). Change it with the
# COMMISSION_RATE environment variable; it applies to NEW payments, never to ones already made.
COMMISSION_RATE = _env_float("COMMISSION_RATE", 0.05, 0.0, 0.5)

# Rewards (credits). Credit is worth GHS, expires, and can only be spent as a discount on a booking.
# It is paid out of OUR commission: a credit can never exceed CREDIT_COMMISSION_SHARE of the commission on the
# job it is used on, so rewards can't make a job lose money, and the rest of the commission covers payment fees.
REWARDS_ENABLED = os.environ.get("REWARDS", "1") != "0"
REFERRER_REWARD_GHS = _env_float("REFERRER_REWARD_GHS", 5.0)    # for the customer who invited
REFERRED_REWARD_GHS = _env_float("REFERRED_REWARD_GHS", 5.0)    # welcome credit for an invited customer
LOYALTY_RATE = _env_float("LOYALTY_RATE", 0.01, 0.0, 0.1)       # share of each confirmed job's price given back as credit
CREDIT_COMMISSION_SHARE = _env_float("CREDIT_COMMISSION_SHARE", 0.5, 0.0, 1.0)
CREDIT_EXPIRY_DAYS = int(_env_float("CREDIT_EXPIRY_DAYS", 180, 1))
REFERRAL_MIN_JOB_GHS = _env_float("REFERRAL_MIN_JOB_GHS", 50.0)
REFERRAL_MONTHLY_CAP = int(_env_float("REFERRAL_MONTHLY_CAP", 10, 1))
MIN_CASH_GHS = 1.0                    # a customer always pays at least this much in cash
RESERVATION_HOURS = 2                 # credit held for an unfinished payment is freed after this long

# Photo proof of finished work
MAX_PROOF_PHOTOS = 6
REQUIRE_PROOF_PHOTOS = os.environ.get("REQUIRE_PROOF_PHOTOS", "1") == "1"
DEFAULT_BOOKING_AMOUNT = 200.0
MIN_BOOKING_AMOUNT = 50.0
MAX_BOOKING_AMOUNT = 100000.0
VERIFY_FEE_GHS = 50

PER_PAGE = 24
MAX_GEO_CANDIDATES = 500
MAX_WORK_IMAGES = 20
MIN_PASSWORD_LENGTH = 8
MIN_ADMIN_PASSWORD_LENGTH = 10
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60
RESET_TOKEN_MAX_AGE = 60 * 60   # password-reset links work for 1 hour

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg"}
ALLOWED_IMAGE_FORMATS = {"PNG", "JPEG"}

PHONE_RE = re.compile(r"^\+?\d{9,15}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _apply_default_config():
    """Safe defaults; anything already configured explicitly is left alone.
    (Move these into your real config when convenient.)"""
    cfg = app.config
    if cfg.get("MAX_CONTENT_LENGTH") is None:
        cfg["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB request cap
    if cfg.get("SESSION_COOKIE_SAMESITE") is None:
        cfg["SESSION_COOKIE_SAMESITE"] = "Lax"
    if cfg.get("REMEMBER_COOKIE_SAMESITE") is None:
        cfg["REMEMBER_COOKIE_SAMESITE"] = "Lax"
    cfg["REMEMBER_COOKIE_HTTPONLY"] = True
    # Secure cookies need HTTPS. Set COOKIE_SECURE=0 to opt out (e.g. plain-HTTP staging).
    if not app.debug and not app.testing and os.environ.get("COOKIE_SECURE", "1") == "1":
        cfg["SESSION_COOKIE_SECURE"] = True
        cfg["REMEMBER_COOKIE_SECURE"] = True


_apply_default_config()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def _clean(value, maxlen=255):
    return (value or "").strip()[:maxlen]


def _to_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _to_int(value, default=0, lo=None, hi=None):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if lo is not None:
        number = max(lo, number)
    if hi is not None:
        number = min(hi, number)
    return number


def _money(value):
    """Round to 2dp. Raises TypeError/ValueError on junk input."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not a finite number")
    return round(number, 2)


def _pesewas(value):
    return int(round(float(value) * 100))


def _norm_phone(phone):
    return re.sub(r"[\s\-().]", "", phone or "")


def _phone_variants(phone):
    raw = (phone or "").strip()
    return list({raw, _norm_phone(raw)} - {""})


def _like_escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split_images(csv_text):
    return [x.strip() for x in (csv_text or "").split(",") if x.strip()]


def _find_by_identifier(model, identifier):
    """Look a Customer/Worker up by email or phone using index-friendly comparisons."""
    if not identifier:
        return None
    return model.query.filter(or_(
        model.email == identifier,
        model.email == identifier.lower(),
        model.phone.in_(_phone_variants(identifier)),
    )).first()


def haversine(lat1, lon1, lat2, lon2):
    radius = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return radius * 2 * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Login throttling (in-memory, per process).  For multiple gunicorn workers use
# Flask-Limiter with a Redis backend instead.
# ---------------------------------------------------------------------------
_failed_logins = {}


def _throttle_key(scope, identifier):
    return f"{scope}:{request.remote_addr}:{str(identifier or '').lower()[:120]}"


def _is_locked(key, limit=None):
    now = time.time()
    recent = [t for t in _failed_logins.get(key, []) if now - t < LOCKOUT_SECONDS]
    if recent:
        _failed_logins[key] = recent
    else:
        _failed_logins.pop(key, None)
    return len(recent) >= (limit or MAX_LOGIN_FAILURES)


def _record_failure(key):
    _failed_logins.setdefault(key, []).append(time.time())
    if len(_failed_logins) > 10000:  # keep memory bounded
        now = time.time()
        for k in [k for k, v in _failed_logins.items() if not v or now - v[-1] >= LOCKOUT_SECONDS]:
            _failed_logins.pop(k, None)


def _clear_failures(key):
    _failed_logins.pop(key, None)


# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------
@login_manager.user_loader
def load_user(user_id):
    kind, _, raw = (user_id or "").partition(":")
    model = {"user": User, "worker": Worker}.get(kind)
    if model is None or not raw.isdigit():
        return None  # also invalidates legacy un-namespaced ids
    return db.session.get(model, int(raw))


def _current_worker():
    if current_user.is_authenticated:
        user = current_user._get_current_object()
        if isinstance(user, Worker):
            return user
    return None


def _current_admin():
    if current_user.is_authenticated:
        user = current_user._get_current_object()
        if isinstance(user, User) and user.is_admin:
            return user
    return None


def _session_customer_id():
    raw = session.get("customer_id")
    return int(raw) if str(raw).isdigit() else None


def _load_customer():
    if "customer" not in g.__dict__:
        cid = _session_customer_id()
        g.customer = db.session.get(Customer, cid) if cid else None
        if cid and g.customer is None:
            session.pop("customer_id", None)
    return g.customer


def worker_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        worker = _current_worker()
        if worker is None:
            flash("Please log in as a worker.")
            return redirect(url_for("worker_login"))
        if _phone_enforced() and not worker.phone_verified:
            return _begin_verification("worker", worker, send=False)
        return f(*args, **kwargs)
    return wrapper


def customer_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        customer = _load_customer()
        if customer is None:
            flash("Please log in to continue.")
            return redirect(url_for("customer_login"))
        if _phone_enforced() and not customer.phone_verified:
            return _begin_verification("customer", customer, send=False)
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if _current_admin() is None:
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return wrapper


def permission_required(perm):
    """Apply *after* @admin_required."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            admin = _current_admin()
            if admin and (admin.is_super_admin or (admin.admin_permissions or {}).get(perm)):
                return f(*args, **kwargs)
            flash("You don't have permission", "danger")
            return redirect(url_for("admin_dashboard"))
        return wrapper
    return decorator


def _upload_image(file_storage, folder):
    """Validate (extension + real image content) and upload to Cloudinary.
    Returns the secure URL, or None if no file was supplied. Raises ValueError
    with a user-friendly message for bad files."""
    if not file_storage or not file_storage.filename:
        return None
    if not allowed_file(file_storage.filename):
        raise ValueError("Only PNG or JPG images are allowed.")
    try:
        image = Image.open(file_storage.stream)
        image_format = image.format
        image.verify()
    except Exception:
        raise ValueError("That file is not a valid image.")
    finally:
        file_storage.stream.seek(0)
    if image_format not in ALLOWED_IMAGE_FORMATS:
        raise ValueError("Only PNG or JPG images are allowed.")
    result = cloudinary.uploader.upload(file_storage, folder=folder, resource_type="image")
    return result.get("secure_url")


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    if session.get("customer_id") or current_user.is_authenticated:
        workers = (Worker.query.filter_by(is_approved=True)
                   .order_by(func.coalesce(Worker.rating, 0).desc(), Worker.id.desc())
                   .limit(PER_PAGE * 3).all())
        return render_template("index.html", workers=workers)
    return render_template("landing.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/join_choice")
def join_choice():
    return render_template("join_choice.html")


@app.route("/login")
def login_redirect():
    return redirect(url_for("login_choice"))


@app.route("/login_choice")
def login_choice():
    return render_template("login_choice.html")


@app.route("/service-worker.js")
def service_worker():
    response = make_response(app.send_static_file("service-worker.js"))
    response.headers["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------------------
# Registration & login
# ---------------------------------------------------------------------------
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return render_template("signup.html")

    name = _clean(request.form.get("name"), 80)
    phone = _norm_phone(request.form.get("phone"))
    email = _clean(request.form.get("email"), 120).lower() or None   # optional, used for password reset
    job_type = _clean(request.form.get("job_type"), 80)
    location = _clean(request.form.get("location"), 120)
    experience = _to_int(request.form.get("years"), default=0, lo=0, hi=70)
    password = (request.form.get("password") or "").strip()
    confirm = (request.form.get("confirm_password") or "").strip()

    if not (name and phone and job_type and location):
        flash("Please fill in all required fields.")
        return redirect(url_for("signup"))
    if not PHONE_RE.match(phone):
        flash("Please enter a valid phone number.")
        return redirect(url_for("signup"))
    if email and not EMAIL_RE.match(email):
        flash("Please enter a valid email address.")
        return redirect(url_for("signup"))
    if email and Worker.query.filter_by(email=email).first():
        flash("That email is already registered. Try logging in or resetting your password.")
        return redirect(url_for("signup"))
    if len(password) < MIN_PASSWORD_LENGTH:
        flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
        return redirect(url_for("signup"))
    if password != confirm:
        flash("Passwords do not match!")
        return redirect(url_for("signup"))
    if Worker.query.filter(Worker.phone.in_(_phone_variants(phone))).first():
        flash("Phone number already exists! Use different number")
        return redirect(url_for("signup"))

    try:
        photo_url = _upload_image(request.files.get("profile_pic"), "getservice_gh/profile/")
    except ValueError as exc:
        flash(str(exc))
        return redirect(url_for("signup"))
    except Exception:
        logger.exception("Signup photo upload failed")
        flash("We couldn't upload your photo. Please try again.")
        return redirect(url_for("signup"))

    worker = Worker(name=name, phone=phone, profession=job_type, location=location,
                    experience=experience, photo=photo_url, email=email,
                    status="pending", is_approved=False)
    worker.set_password(password)
    try:
        db.session.add(worker)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("That phone number or email is already registered.")
        return redirect(url_for("signup"))
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Signup failed")
        flash("Something went wrong. Please try again.")
        return redirect(url_for("signup"))

    _attach_referral("worker", worker)
    if _phone_enforced():
        return _begin_verification("worker", worker)
    flash("Account created! Waiting for admin approval.")
    return redirect(url_for("index"))


@app.route("/customer_register", methods=["GET", "POST"])
def customer_register():
    if request.method == "GET":
        return render_template("customer_register.html")

    name = _clean(request.form.get("name"), 100)
    email = _clean(request.form.get("email"), 100).lower()
    phone = _norm_phone(request.form.get("phone")) or None   # NULL, never '' (unique column)
    password = (request.form.get("password") or "").strip()

    if not name or not email or not password:
        flash("Fill all fields")
        return redirect(url_for("customer_register"))
    if not EMAIL_RE.match(email):
        flash("Please enter a valid email address.")
        return redirect(url_for("customer_register"))
    if phone and not PHONE_RE.match(phone):
        flash("Please enter a valid phone number.")
        return redirect(url_for("customer_register"))
    if len(password) < MIN_PASSWORD_LENGTH:
        flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
        return redirect(url_for("customer_register"))
    confirm = request.form.get("confirm_password")
    if confirm is not None and confirm.strip() != password:
        flash("Passwords do not match!")
        return redirect(url_for("customer_register"))

    conditions = [Customer.email == email]
    if phone:
        conditions.append(Customer.phone.in_(_phone_variants(phone)))
    if Customer.query.filter(or_(*conditions)).first():
        flash("Already registered, please login")
        return redirect(url_for("customer_login"))

    if _phone_enforced() and not phone:
        flash("A phone number is required so we can verify it by SMS.")
        return redirect(url_for("customer_register"))

    customer = Customer(name=name, email=email, phone=phone)
    customer.set_password(password)
    try:
        db.session.add(customer)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("Already registered, please login")
        return redirect(url_for("customer_login"))
    _attach_referral("customer", customer)
    if _phone_enforced():
        return _begin_verification("customer", customer)
    flash("Registration successful! Please login.")
    return redirect(url_for("customer_login"))


@app.route("/customer_login", methods=["GET", "POST"])
def customer_login():
    if request.method == "POST":
        identifier = _clean(request.form.get("phone") or request.form.get("email")
                            or request.form.get("identifier") or request.form.get("username"), 120)
        password = (request.form.get("password") or "").strip()
        key = _throttle_key("customer", identifier)
        if _is_locked(key):
            flash("Too many failed attempts. Try again in 15 minutes.")
            return render_template("customer_login.html"), 429

        customer = _find_by_identifier(Customer, identifier)
        if customer and customer.check_password(password):
            _clear_failures(key)
            if _phone_enforced() and not customer.phone_verified:
                return _begin_verification("customer", customer)
            logout_user()
            session.clear()
            session.permanent = True
            session["customer_id"] = customer.id
            response = make_response(redirect(url_for("index")))
            response.delete_cookie("remember_token")  # don't stay logged in as a worker too
            return response

        _record_failure(key)
        flash("Invalid email/phone or password.")
    return render_template("customer_login.html")


@app.route("/worker_login", methods=["GET", "POST"])
def worker_login():
    if request.method == "POST":
        identifier = _clean(request.form.get("email") or request.form.get("identifier")
                            or request.form.get("phone"), 120)
        password = (request.form.get("password") or "").strip()
        if not identifier or not password:
            flash("Please fill all fields")
            return redirect(url_for("worker_login"))

        key = _throttle_key("worker", identifier)
        if _is_locked(key):
            flash("Too many failed attempts. Try again in 15 minutes.")
            return render_template("worker_login.html"), 429

        worker = _find_by_identifier(Worker, identifier)
        if worker and worker.check_password(password):
            _clear_failures(key)
            if _phone_enforced() and not worker.phone_verified:
                return _begin_verification("worker", worker)
            session.clear()
            login_user(worker, remember=True)
            session.permanent = True
            flash("Login successful!")
            return redirect(url_for("index"))

        _record_failure(key)
        flash("Invalid email/phone or password")
        return redirect(url_for("worker_login"))
    return render_template("worker_login.html")


def _logout_response():
    logout_user()
    session.clear()
    response = make_response(redirect(url_for("index")))
    response.delete_cookie("remember_token")
    return response


@app.route("/worker_logout")
def worker_logout():
    return _logout_response()


@app.route("/customer_logout")
def customer_logout():
    return _logout_response()


@app.route("/logout")
def logout_all():
    return _logout_response()


# ---------------------------------------------------------------------------
# Search (one query, ratings aggregated in SQL, paginated)
# ---------------------------------------------------------------------------
@app.route("/search")
def search():
    q = _clean(request.args.get("q"), 100)
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    if lat is not None and not (math.isfinite(lat) and -90 <= lat <= 90):
        lat = None
    if lng is not None and not (math.isfinite(lng) and -180 <= lng <= 180):
        lng = None
    has_geo = lat is not None and lng is not None

    rating_sq = (db.session.query(Review.worker_id.label("wid"),
                                  func.avg(Review.rating).label("avg_rating"),
                                  func.count(Review.id).label("cnt"))
                 .group_by(Review.worker_id).subquery())
    avg_col = func.coalesce(rating_sq.c.avg_rating, 0)
    cnt_col = func.coalesce(rating_sq.c.cnt, 0)

    query = (db.session.query(Worker, avg_col, cnt_col)
             .outerjoin(rating_sq, rating_sq.c.wid == Worker.id)
             .filter(Worker.is_approved.is_(True)))
    if q:
        pattern = f"%{_like_escape(q)}%"
        query = query.filter(or_(
            Worker.name.ilike(pattern, escape="\\"),
            Worker.profession.ilike(pattern, escape="\\"),
            Worker.location.ilike(pattern, escape="\\"),
        ))
    query = query.order_by(avg_col.desc(), Worker.id)

    def decorate(rows):
        workers = []
        for worker, avg, cnt in rows:
            worker.avg_rating = round(float(avg or 0), 1)
            worker.review_count = int(cnt or 0)
            worker.distance = 9999
            if has_geo and worker.latitude is not None and worker.longitude is not None:
                worker.distance = haversine(lat, lng, float(worker.latitude), float(worker.longitude))
            workers.append(worker)
        return workers

    try:
        if has_geo:
            # Distance sorting needs coordinates; cap how many candidates we pull.
            workers = decorate(query.limit(MAX_GEO_CANDIDATES).all())
            workers.sort(key=lambda w: w.distance)
            start = (page - 1) * PER_PAGE
            has_next = len(workers) > start + PER_PAGE
            workers = workers[start:start + PER_PAGE]
        else:
            rows = query.offset((page - 1) * PER_PAGE).limit(PER_PAGE + 1).all()
            has_next = len(rows) > PER_PAGE
            workers = decorate(rows[:PER_PAGE])
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Search failed")
        workers, has_next = [], False

    return render_template("results.html", workers=workers, query=q,
                           page=page, has_next=has_next, has_prev=page > 1)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        email = _clean(request.form.get("email"), 120).lower()
        password = request.form.get("password") or ""
        key = _throttle_key("admin", email)
        if _is_locked(key):
            flash("Too many failed attempts. Try again in 15 minutes.")
            return render_template("admin_login.html"), 429

        user = User.query.filter(func.lower(User.email) == email).first()
        if user and user.is_admin and user.check_password(password):
            _clear_failures(key)
            session.clear()
            login_user(user)
            return redirect(url_for("admin_dashboard"))

        _record_failure(key)
        flash("Invalid credentials.")
    return render_template("admin_login.html")


@app.route("/admin")
@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    # Capped for now; add real pagination when the admin templates are redone.
    workers = Worker.query.order_by(Worker.id.desc()).limit(500).all()
    customers = Customer.query.order_by(Customer.id.desc()).limit(500).all()
    admins = User.query.filter_by(is_admin=True).all()
    pending = Worker.query.filter_by(is_approved=False).order_by(Worker.id.desc()).all()
    return render_template("admin_dashboard.html", workers=workers, customers=customers,
                           admins=admins, pending=pending,
                           total_workers=Worker.query.count(),
                           total_customers=Customer.query.count(),
                           payouts_attention=WorkerPayout.query.filter(
                               WorkerPayout.status.in_(("queued", "processing", "failed"))).count())


def _back_to_admin():
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/approve-worker/<int:id>", methods=["POST"])
@admin_required
def approve_worker(id):
    worker = db.session.get(Worker, id)
    if worker:
        worker.is_approved = True
        worker.status = "approved"
        db.session.commit()
    return _back_to_admin()


@app.route("/admin/unapprove-worker/<int:id>", methods=["POST"])
@admin_required
def unapprove_worker(id):
    worker = db.session.get(Worker, id)
    if worker:
        worker.is_approved = False
        worker.status = "pending"
        db.session.commit()
    return _back_to_admin()


@app.route("/admin/delete-worker/<int:id>", methods=["POST"])
@admin_required
def delete_worker(id):
    worker = db.session.get(Worker, id)
    if not worker:
        return _back_to_admin()
    try:
        Notification.query.filter_by(worker_id=id).delete(synchronize_session=False)
        PushSubscription.query.filter_by(user_id=id).delete(synchronize_session=False)
        WorkPhoto.query.filter_by(worker_id=id).delete(synchronize_session=False)
        WorkerProfile.query.filter_by(user_id=id).delete(synchronize_session=False)
        db.session.delete(worker)
        db.session.commit()
        flash("Worker deleted.")
    except IntegrityError:
        db.session.rollback()
        flash("This worker has bookings, reviews or payouts and can't be deleted. Unapprove them instead.")
    return _back_to_admin()


@app.route("/admin/approve-all-workers", methods=["POST"])
@admin_required
def approve_all_workers():
    try:
        count = (Worker.query.filter_by(is_approved=False)
                 .update({"is_approved": True, "status": "approved"}, synchronize_session=False))
        db.session.commit()
        flash(f"Approved {count} workers!")
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Approve-all failed")
        flash("Something went wrong approving workers.")
    return _back_to_admin()


@app.route("/admin/create-admin", methods=["POST"])
@admin_required
def create_admin():
    if not current_user.is_super_admin:
        flash("Only a super admin can create admins.", "danger")
        return _back_to_admin()

    email = _clean(request.form.get("email"), 120).lower()
    username = _clean(request.form.get("username"), 80)
    password = request.form.get("password") or ""
    role = request.form.get("role", "admin")

    if role not in ("admin", "super_admin"):
        role = "admin"
    if not EMAIL_RE.match(email) or not username:
        flash("A valid email and username are required.")
        return _back_to_admin()
    if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
        flash(f"Admin passwords must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters.")
        return _back_to_admin()
    if User.query.filter(func.lower(User.email) == email).first():
        flash("Email already exists as admin")
        return _back_to_admin()

    admin = User(username=username, email=email, role=role, is_admin=True,
                 is_super_admin=(role == "super_admin"), admin_permissions={})
    admin.set_password(password)
    try:
        db.session.add(admin)
        db.session.commit()
        flash("Admin created.")
    except IntegrityError:
        db.session.rollback()
        flash("That username or email is already taken.")
    return _back_to_admin()


@app.route("/add", methods=["POST"])
@admin_required
def add_service():
    name = _clean(request.form.get("name"), 80)
    category = _clean(request.form.get("category"), 80)
    location = _clean(request.form.get("location"), 120)
    if not name:
        flash("Service name is required.")
        return redirect(url_for("index"))
    db.session.add(Service(name=name, category=category, location=location))
    db.session.commit()
    flash("Service added successfully!")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Jobs board
# ---------------------------------------------------------------------------
@app.route("/post-job", methods=["GET", "POST"])
@app.route("/post_job", methods=["GET", "POST"])
def post_job():
    if request.method == "GET":
        return render_template("post_job.html")

    customer = _load_customer()
    if customer is None:
        flash("Please log in to post a job.")
        return redirect(url_for("customer_login"))

    title = _clean(request.form.get("title"), 200)
    description = _clean(request.form.get("description"), 5000)
    if not description:
        flash("Please describe the job.")
        return redirect(url_for("post_job"))

    job = Job(customer_id=customer.id, customer_name=customer.name, phone=customer.phone,
              title=title, location=_clean(request.form.get("location"), 120),
              job_type=_clean(request.form.get("category"), 80),
              description=description, budget=_clean(request.form.get("budget"), 50),
              status="open")
    try:
        db.session.add(job)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Posting job failed")
        flash("We couldn't post your job. Please try again.")
        return redirect(url_for("post_job"))
    return redirect(url_for("view_jobs"))


@app.route("/jobs")
def view_jobs():
    jobs = Job.query.order_by(Job.id.desc()).limit(200).all()
    return render_template("jobs.html", jobs=jobs)


@app.route("/delete-job/<int:job_id>", methods=["POST"])
def delete_job(job_id):
    job = Job.query.filter_by(id=job_id).first_or_404()
    customer = _load_customer()
    is_owner = customer is not None and job.customer_id == customer.id
    if not (is_owner or _current_admin()):
        abort(404)
    db.session.delete(job)
    db.session.commit()
    flash("Job deleted!", "success")
    return redirect(url_for("view_jobs"))


# ---------------------------------------------------------------------------
# Dashboards
# ---------------------------------------------------------------------------
@app.route("/customer/dashboard")
@customer_required
def customer_dashboard():
    customer = g.customer
    for payment in (Payment.query.filter_by(customer_id=customer.id, provider="momo", status="pending")
                    .order_by(Payment.id.desc()).limit(3).all()):
        try:
            _refresh_momo_payment(payment)   # picks up a payment the customer approved after leaving the page
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Refreshing MoMo payment %s failed", payment.id)
    bookings = (Booking.query.options(joinedload(Booking.worker))
                .filter_by(customer_id=customer.id)
                .order_by(Booking.id.desc()).limit(200).all())
    return render_template("customer_dashboard.html", customer=customer, bookings=bookings,
                           credit_balance=_credit_balance(customer.id) if _rewards_on() else None)


@app.route("/worker_dashboard")
@worker_required
def worker_dashboard():
    worker = _current_worker()

    bookings = (Booking.query.options(joinedload(Booking.payout)).filter_by(worker_id=worker.id)
                .order_by(Booking.created_at.desc()).limit(200).all())
    new_bookings_count = Booking.query.filter_by(worker_id=worker.id, status="pending").count()

    notifications = (Notification.query.filter_by(worker_id=worker.id)
                     .order_by(Notification.created_at.desc()).limit(10).all())
    unread_count = Notification.query.filter_by(worker_id=worker.id, is_read=False).count()

    reviews = (Review.query.filter_by(worker_id=worker.id)
               .order_by(Review.created_at.desc()).limit(50).all())
    avg, review_count = (db.session.query(func.avg(Review.rating), func.count(Review.id))
                         .filter(Review.worker_id == worker.id).one())
    avg_rating = round(float(avg), 1) if avg else 0

    totals = dict(db.session.query(WorkerPayout.status, func.coalesce(func.sum(WorkerPayout.worker_earnings), 0))
                  .filter(WorkerPayout.worker_id == worker.id).group_by(WorkerPayout.status).all())
    total_earnings = float(totals.get("paid") or 0)   # money that has actually reached the worker
    pending_earnings = float(sum((v or 0) for k, v in totals.items() if k in ("pending", "queued", "processing")))
    paid_bookings = (WorkerPayout.query.filter_by(worker_id=worker.id)
                     .order_by(WorkerPayout.created_at.desc()).limit(50).all())

    return render_template(
        "worker_dashboard.html",
        worker=worker, bookings=bookings, notifications=notifications,
        unread_count=unread_count, new_bookings_count=new_bookings_count,
        work_images=_split_images(worker.work_images),
        reviews=reviews, avg_rating=avg_rating, review_count=review_count,
        total_earnings=total_earnings, pending_earnings=pending_earnings, worker_share=total_earnings,
        paid_bookings=paid_bookings, VAPID_PUBLIC_KEY=VAPID_PUBLIC_KEY)


@app.route("/my-jobs")
@worker_required
def my_jobs():
    worker = _current_worker()
    bookings = (Booking.query.options(joinedload(Booking.payout)).filter_by(worker_id=worker.id)
                .order_by(Booking.created_at.desc()).limit(200).all())
    return render_template("worker_bookings.html", worker=worker, bookings=bookings)


@app.route("/my-jobs", methods=["POST"])
def my_jobs_check():
    # Legacy phone-number lookup removed: it exposed customers' details to anyone.
    return redirect(url_for("my_jobs"))


@app.route("/worker/<int:worker_id>")
def view_worker_profile(worker_id):
    worker = Worker.query.filter_by(id=worker_id).first_or_404()
    if not worker.is_approved:
        me = _current_worker()
        if not (_current_admin() or (me and me.id == worker.id)):
            abort(404)
    return render_template("worker_profile.html", worker=worker)


@app.route("/worker/profile", methods=["GET", "POST"])
@worker_required
def edit_worker_profile():
    # Profile editing lives in worker_update; this stub used to crash (undefined model).
    return redirect(url_for("worker_dashboard"))


# ---------------------------------------------------------------------------
# Push notifications (subscriptions are keyed by Worker.id)
# ---------------------------------------------------------------------------
@app.route("/api/save-subscription", methods=["POST"])
@worker_required
def save_subscription():
    worker = _current_worker()
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    if not (isinstance(endpoint, str) and endpoint.startswith("https://")
            and keys.get("p256dh") and keys.get("auth")):
        return jsonify({"error": "invalid subscription"}), 400
    try:
        sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
        if sub:
            sub.user_id = worker.id
            sub.p256dh = keys["p256dh"]
            sub.auth = keys["auth"]
        else:
            db.session.add(PushSubscription(user_id=worker.id, endpoint=endpoint,
                                            p256dh=keys["p256dh"], auth=keys["auth"]))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Saving push subscription failed")
        return jsonify({"error": "could not save subscription"}), 500
    return jsonify({"ok": True}), 200


def send_push_to_worker(worker_id, title, body):
    """Best-effort push. Never raises. (Move to a background queue when traffic grows.)"""
    if not VAPID_PRIVATE_KEY:
        return
    subs = PushSubscription.query.filter_by(user_id=worker_id).all()
    for sub in subs:
        try:
            parsed = urlparse(sub.endpoint)
            webpush(
                subscription_info={"endpoint": sub.endpoint,
                                   "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=json.dumps({"title": title, "body": body}),
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_SUBJECT, "aud": f"{parsed.scheme}://{parsed.netloc}"},
                ttl=3600, timeout=5,
            )
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning("Push failed for worker %s (status %s)", worker_id, status)
            if status in (404, 410):  # subscription is gone for good
                db.session.delete(sub)
                db.session.commit()
        except Exception:
            logger.exception("Unexpected push error for worker %s", worker_id)


# ---------------------------------------------------------------------------
# In-app notifications
# ---------------------------------------------------------------------------
def _notification_filter():
    """(column, id) identifying whose notifications the current visitor may see."""
    worker = _current_worker()
    if worker:
        return Notification.worker_id, worker.id
    cid = _session_customer_id()
    if cid:
        return Notification.customer_id, cid
    return None, None


@app.route("/api/mark-notification-read", methods=["POST"])
@app.route("/api/mark-notifications-read", methods=["POST"])
def mark_read_api():
    column, owner_id = _notification_filter()
    if column is None:
        return jsonify({"ok": False}), 401
    try:
        (Notification.query.filter(column == owner_id, Notification.is_read.is_(False))
         .update({"is_read": True}, synchronize_session=False))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Marking notifications read failed")
        return jsonify({"ok": False}), 500
    return jsonify({"ok": True})


@app.route("/api/check-notifications")
def check_notifications():
    column, owner_id = _notification_filter()
    if column is None:
        return jsonify({"has_new": False})
    unread = Notification.query.filter(column == owner_id, Notification.is_read.is_(False))
    count = unread.count()
    if not count:  # the common case on every poll: a single cheap query
        return jsonify({"has_new": False})
    latest = unread.order_by(Notification.created_at.desc()).first()
    return jsonify({"has_new": True, "count": count, "message": latest.message})


# ---------------------------------------------------------------------------
# Worker profile management
# ---------------------------------------------------------------------------
@app.route("/worker/update", methods=["POST"])
@worker_required
def worker_update():
    worker = _current_worker()
    try:
        new_email = _clean(request.form.get("email"), 120).lower()
        if new_email:   # blank = leave unchanged, so a worker can't lock themselves out by accident
            if not EMAIL_RE.match(new_email):
                flash("Please enter a valid email address.")
                return redirect(url_for("worker_dashboard"))
            if Worker.query.filter(Worker.email == new_email, Worker.id != worker.id).first():
                flash("That email is already used by another account.")
                return redirect(url_for("worker_dashboard"))
            worker.email = new_email

        job_type = _clean(request.form.get("job_type"), 80)
        if job_type:
            worker.profession = job_type

        location = _clean(request.form.get("location"), 120)
        if location:
            worker.location = location

        raw_price = request.form.get("price")
        if raw_price:
            price = _to_float(re.sub(r"[^\d.]", "", raw_price))
            if price is not None and 0 <= price <= MAX_BOOKING_AMOUNT:
                worker.price = round(price, 2)

        bio = _clean(request.form.get("bio"), 2000)
        if bio:
            worker.bio = bio

        lat = _to_float(request.form.get("latitude"))
        lng = _to_float(request.form.get("longitude"))
        if lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
            worker.latitude, worker.longitude = lat, lng

        new_photo = _upload_image(request.files.get("profile_pic"), "getservice_gh/profile/")
        if new_photo:
            worker.photo = new_photo

        work_files = request.files.getlist("work_photos") or request.files.getlist("work_files")
        images = _split_images(worker.work_images)
        for wf in work_files:
            if not (wf and wf.filename):
                continue
            if len(images) >= MAX_WORK_IMAGES:
                flash(f"You can keep up to {MAX_WORK_IMAGES} work photos.")
                break
            try:
                url = _upload_image(wf, "getservice_gh/work/")
            except ValueError as exc:
                flash(f"{wf.filename}: {exc}")
                continue
            if url:
                images.append(url)
        worker.work_images = ",".join(images)

        db.session.commit()
        flash("Profile updated!", "success")
    except ValueError as exc:  # bad profile picture
        db.session.rollback()
        flash(str(exc))
    except Exception:
        db.session.rollback()
        logger.exception("Worker profile update failed")
        flash("We couldn't update your profile. Please try again.")
    return redirect(url_for("worker_dashboard"))


@app.route("/delete_work_image", methods=["POST"])
@worker_required
def delete_work_image():
    worker = _current_worker()
    target = _clean(request.form.get("image_to_delete"), 500)
    images = _split_images(worker.work_images)
    if target and target in images:
        images.remove(target)
        worker.work_images = ",".join(images)
        db.session.commit()
    return redirect(url_for("worker_dashboard"))


# ---------------------------------------------------------------------------
# Booking helpers
# ---------------------------------------------------------------------------
def _booking_party(booking):
    """'worker' / 'customer' / None: how the current visitor relates to this booking."""
    worker = _current_worker()
    if worker and worker.id == booking.worker_id:
        return "worker"
    cid = _session_customer_id()
    if cid and booking.customer_id == cid:
        return "customer"
    return None


def _get_booking_for_party(booking_id, lock=False):
    """Fetch a booking only if the current visitor is its worker or its customer.
    Returns (booking, party). 404s otherwise, so existence isn't leaked."""
    query = Booking.query.filter_by(id=booking_id)
    if lock:
        query = query.with_for_update()
    booking = query.first_or_404()
    party = _booking_party(booking)
    if party is None:
        abort(404)
    return booking, party


def _get_worker_booking(booking_id):
    worker = _current_worker()
    return (Booking.query.filter_by(id=booking_id, worker_id=worker.id)
            .with_for_update().first_or_404())


def _get_customer_booking(booking_id, lock=False):
    query = Booking.query.filter_by(id=booking_id, customer_id=g.customer.id)
    if lock:
        query = query.with_for_update()
    return query.first_or_404()


def _notify(booking, to_party, message):
    """Queue an in-app notification (caller commits)."""
    if to_party == "worker":
        note = Notification(worker_id=booking.worker_id, booking_id=booking.id,
                            message=message[:500], is_read=False)
    elif booking.customer_id:
        note = Notification(customer_id=booking.customer_id, booking_id=booking.id,
                            message=message[:500], is_read=False)
    else:
        return
    db.session.add(note)


def _dashboard_for(party):
    return redirect(url_for("worker_dashboard" if party == "worker" else "customer_dashboard"))


def _refresh_payment_status(booking):
    paid = booking.paid_amount or 0
    total = booking.total_amount or 0
    if paid > 0 and paid + 0.005 >= total:
        booking.payment_status = "paid"
    elif paid > 0:
        booking.payment_status = "partially_paid"
    else:
        booking.payment_status = "pending"


# ---------------------------------------------------------------------------
# Creating a booking
# ---------------------------------------------------------------------------
@app.route("/book/<int:worker_id>", methods=["GET", "POST"])
@customer_required
def book_worker(worker_id):
    worker = Worker.query.filter_by(id=worker_id).first_or_404()
    if not worker.is_approved:
        abort(404)
    if request.method == "GET":
        # Creating a booking must be an explicit POST, never a link click.
        return redirect(url_for("view_worker_profile", worker_id=worker_id))

    customer = g.customer
    # Price comes from the worker's listed rate, never from the browser.
    price = worker.price or DEFAULT_BOOKING_AMOUNT
    total_amount = round(min(max(float(price), MIN_BOOKING_AMOUNT), MAX_BOOKING_AMOUNT), 2)
    fee = round(total_amount * COMMISSION_RATE, 2)

    for_name = for_phone = None
    if request.form.get("for_someone") == "1":   # e.g. a landlord or a relative abroad booking for the person on site
        for_name = _clean(request.form.get("for_name"), 100)
        for_phone = _norm_phone(request.form.get("for_phone"))
        if len(for_name) < 2 or not PHONE_RE.match(for_phone):
            flash("Please give the name and phone number of the person who will be at the property.", "danger")
            return redirect(url_for("view_worker_profile", worker_id=worker_id))

    booking = Booking(
        worker_id=worker.id,
        customer_id=customer.id,
        customer_name=customer.name,
        customer_phone=customer.phone,
        customer_email=customer.email,
        customer_location=_clean(request.form.get("location"), 200) or "Kumasi",
        service_needed=worker.profession or "General Service",
        job_date=_clean(request.form.get("date") or request.form.get("job_date"), 50) or None,
        details=_clean(request.form.get("details"), 2000) or f"Booking for {worker.name}",
        status="pending", payment_status="pending",
        total_amount=total_amount, commission_amount=fee,
        worker_payout=round(total_amount - fee, 2), paid_amount=0.0,
        proposed_amount=None, proposed_by=None, proposed_status="none",
        for_name=for_name, for_phone=for_phone,
    )
    try:
        db.session.add(booking)
        db.session.flush()  # get booking.id
        _notify(booking, "worker", f"New booking! GHS {total_amount:.2f} from {customer.name}")
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Booking creation failed")
        flash("We couldn't create your booking. Please try again.", "danger")
        return redirect(url_for("view_worker_profile", worker_id=worker_id))

    send_push_to_worker(worker.id, "New Booking! 🔔",
                        f"GHS {total_amount:.2f} from {customer.name} - Check dashboard!")
    flash(f"Booked {worker.name}!", "success")
    return redirect(url_for("customer_dashboard"))


# ---------------------------------------------------------------------------
# Price negotiation (either party may propose; only the OTHER party may answer)
# ---------------------------------------------------------------------------
@app.route("/booking/<int:id>/request_new_amount", methods=["POST"])
def request_new_amount(id):
    booking, party = _get_booking_for_party(id, lock=True)
    if booking.status not in ("pending", "accepted"):
        flash("This booking can no longer be renegotiated.")
        return _dashboard_for(party)
    try:
        new_amount = _money(request.form.get("new_amount"))
    except (TypeError, ValueError):
        flash("Please enter a valid amount.")
        return _dashboard_for(party)
    if not (MIN_BOOKING_AMOUNT <= new_amount <= MAX_BOOKING_AMOUNT) or new_amount < (booking.paid_amount or 0):
        flash(f"Amount must be between GHS {MIN_BOOKING_AMOUNT:.0f} and GHS {MAX_BOOKING_AMOUNT:.0f}, "
              "and not below what is already paid.")
        return _dashboard_for(party)

    booking.proposed_amount = new_amount
    booking.proposed_by = party
    booking.proposed_status = "pending"
    other = "worker" if party == "customer" else "customer"
    _notify(booking, other, f"{party.title()} proposed new price: GHS {new_amount:.2f} "
                            f"(was GHS {booking.total_amount:.2f})")
    db.session.commit()
    flash(f"New amount GHS {new_amount:.2f} proposed - other party notified")
    return _dashboard_for(party)


@app.route("/booking/<int:id>/accept_proposal", methods=["POST"])
def accept_proposal(id):
    booking, party = _get_booking_for_party(id, lock=True)
    if (booking.proposed_status != "pending" or booking.proposed_amount is None
            or booking.proposed_by == party):
        flash("There is no pending proposal from the other party to accept.")
        return _dashboard_for(party)

    new_total = _money(booking.proposed_amount)
    paid = _money(booking.paid_amount or 0)
    if new_total < paid:
        flash("This proposal is below the amount already paid. Please decline it.")
        return _dashboard_for(party)

    proposer = booking.proposed_by
    balance = _money(new_total - paid)
    fee = round(new_total * COMMISSION_RATE, 2)
    booking.total_amount = new_total
    booking.commission_amount = fee
    booking.worker_payout = round(new_total - fee, 2)
    _refresh_payment_status(booking)

    if balance > 0:
        booking.proposed_status = "accepted"   # cleared once the balance is paid
    else:
        booking.proposed_status = "none"
        booking.proposed_amount = None
        booking.proposed_by = None

    # Always tell the PROPOSER (the original code notified the acceptor by mistake).
    message = f"Your proposal of GHS {new_total:.2f} was ACCEPTED"
    if proposer == "customer" and balance > 0:
        message += f" - please pay the balance of GHS {balance:.2f}"
    _notify(booking, proposer, message)
    db.session.commit()

    if balance > 0 and party == "customer":
        flash(f"Accepted! New total GHS {new_total:.2f}. Please pay balance GHS {balance:.2f}")
        return redirect(url_for("pay_booking", booking_id=booking.id))
    flash(f"Accepted! New total GHS {new_total:.2f}")
    return _dashboard_for(party)


@app.route("/booking/<int:id>/decline_proposal", methods=["POST"])
def decline_proposal(id):
    booking, party = _get_booking_for_party(id, lock=True)
    if booking.proposed_status != "pending" or booking.proposed_by == party:
        flash("There is no pending proposal from the other party to decline.")
        return _dashboard_for(party)
    proposer = booking.proposed_by
    booking.proposed_status = "declined"
    _notify(booking, proposer, "Your price proposal was declined")
    db.session.commit()
    flash("Proposal declined")
    return _dashboard_for(party)


# ---------------------------------------------------------------------------
# Worker actions on bookings
# ---------------------------------------------------------------------------
@app.route("/booking/<int:booking_id>/accept", methods=["POST"])
@worker_required
def accept_booking(booking_id):
    booking = _get_worker_booking(booking_id)
    if booking.status != "pending":
        flash("This booking is no longer pending.", "info")
        return redirect(url_for("worker_dashboard"))
    booking.status = "accepted"
    _notify(booking, "customer", f"Accepted! Pay GHS {booking.total_amount:.2f} now")
    db.session.commit()
    flash("Booking accepted!", "success")
    return redirect(url_for("worker_dashboard"))


@app.route("/booking/<int:booking_id>/decline", methods=["POST"])
@worker_required
def decline_booking(booking_id):
    booking = _get_worker_booking(booking_id)
    if booking.status not in ("pending", "accepted") or (booking.paid_amount or 0) > 0:
        flash("This booking can't be declined (it is closed or already paid).", "info")
        return redirect(url_for("worker_dashboard"))
    booking.status = "declined"
    _notify(booking, "customer", "Your booking was declined by the worker")
    db.session.commit()
    flash("Booking declined", "info")
    return redirect(url_for("worker_dashboard"))


@app.route("/booking/<int:booking_id>/complete", methods=["POST"])
@worker_required
def complete_booking(booking_id):
    """The worker says the job is finished and sends photos of the work. This does NOT release any money:
    only the customer's confirmation (confirm_complete) does."""
    booking = _get_worker_booking(booking_id)
    if booking.status != "accepted":
        flash("Only accepted bookings can be marked as finished.", "info")
        return redirect(url_for("worker_dashboard"))
    existing = _split_images(booking.proof_images)
    files = [f for f in request.files.getlist("proof_photos") if f and f.filename]
    if REQUIRE_PROOF_PHOTOS and not existing and not files:
        flash("Please add at least one photo of the finished work.", "danger")
        return redirect(url_for("worker_dashboard"))
    added = 0
    for photo in files:
        if len(existing) >= MAX_PROOF_PHOTOS:
            flash(f"You can send up to {MAX_PROOF_PHOTOS} photos.", "info")
            break
        try:
            url = _upload_image(photo, "getservice_gh/proof/")
        except ValueError as exc:
            flash(f"{photo.filename}: {exc}", "danger")
            continue
        except Exception:
            logger.exception("Proof photo upload failed")
            flash("A photo could not be uploaded. Please try again.", "danger")
            continue
        if url:
            existing.append(url)
            added += 1
    if REQUIRE_PROOF_PHOTOS and not existing:
        return redirect(url_for("worker_dashboard"))
    already = Notification.query.filter(
        Notification.booking_id == booking.id, Notification.customer_id == booking.customer_id,
        Notification.message.startswith(FINISHED_PREFIX),
        Notification.created_at > datetime.utcnow() - timedelta(hours=6)).first()
    if already is not None and not added:
        flash("You already asked the customer to confirm. Please give them a little time.", "info")
        return redirect(url_for("worker_dashboard"))

    note = _clean(request.form.get("note"), 500)
    booking.proof_images = ",".join(existing)
    if note:
        booking.proof_note = note
    if added:
        booking.proof_at = datetime.utcnow()
    worker = _current_worker()
    photos = f" and sent {len(existing)} photo{'s' if len(existing) != 1 else ''}" if existing else ""
    _notify(booking, "customer", f"{FINISHED_PREFIX} {worker.name} says the job is finished{photos}. "
                                 "If you are happy with the work, confirm it is complete to release payment.")
    db.session.commit()
    flash("We asked the customer to confirm. Your payment is sent as soon as they do.", "success")
    return redirect(url_for("worker_dashboard"))


# ---------------------------------------------------------------------------
# Customer actions on bookings
# ---------------------------------------------------------------------------
@app.route("/booking/<int:booking_id>/delete", methods=["POST"])
@customer_required
def delete_booking(booking_id):
    booking = _get_customer_booking(booking_id, lock=True)
    if (booking.paid_amount or 0) > 0:
        flash("Paid bookings can't be deleted.", "danger")
        return redirect(url_for("customer_dashboard"))
    db.session.delete(booking)  # payout/payments/notifications cascade
    db.session.commit()
    return redirect(url_for("customer_dashboard"))


@app.route("/bookings/clear_accepted", methods=["POST"])
def clear_accepted():
    worker = _current_worker()
    cid = _session_customer_id()
    if not worker and not cid:
        return redirect(url_for("login_choice"))
    try:
        if worker:
            jobs = Booking.query.filter_by(worker_id=worker.id, status="accepted").all()
        else:
            jobs = Booking.query.filter_by(customer_id=cid, status="pending").all()
        for job in jobs:
            if job.payment_status == "paid":
                if worker:
                    job.status = "completed"   # keep paid jobs for earnings history
                continue
            if (job.paid_amount or 0) > 0:
                continue                       # never delete a booking with money on it
            db.session.delete(job)
        db.session.flush()
        if worker:
            Notification.query.filter_by(worker_id=worker.id).delete(synchronize_session=False)
        else:
            Notification.query.filter_by(customer_id=cid).delete(synchronize_session=False)
        db.session.commit()
        flash("Old pending bookings cleared", "info")
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("clear_accepted failed")
        flash("Something went wrong clearing bookings.", "danger")
    return _dashboard_for("worker" if worker else "customer")


# ---------------------------------------------------------------------------
# Paystack helpers
# ---------------------------------------------------------------------------
def _paystack_secret():
    return os.environ.get("PAYSTACK_SECRET_KEY") or app.config.get("PAYSTACK_SECRET_KEY")


def _paystack_verify(reference):
    """Ask Paystack for the real state of a transaction. Returns its `data` dict or None."""
    secret = _paystack_secret()
    if not secret or not reference:
        return None
    try:
        response = requests.get(
            f"https://api.paystack.co/transaction/verify/{quote(reference, safe='')}",
            headers={"Authorization": f"Bearer {secret}"}, timeout=15)
        body = response.json()
    except (requests.RequestException, ValueError):
        logger.exception("Paystack verify request failed")
        return None
    if response.status_code == 200 and body.get("status"):
        return body.get("data") or {}
    return None


def _paystack_initialize(payload):
    """Returns (authorization_url, error_message)."""
    secret = _paystack_secret()
    if not secret:
        return None, "Payments are not configured yet."
    try:
        response = requests.post("https://api.paystack.co/transaction/initialize",
                                 headers={"Authorization": f"Bearer {secret}"},
                                 json=payload, timeout=15)
        body = response.json()
    except (requests.RequestException, ValueError):
        logger.exception("Paystack initialize request failed")
        return None, "Could not reach the payment provider. Please try again."
    url = (body.get("data") or {}).get("authorization_url")
    if body.get("status") and url:
        return url, None
    return None, body.get("message") or "Payment could not be started."


def _sync_payout(booking):
    """Create/update the worker payout row from what has actually been paid."""
    paid = _money(booking.paid_amount or 0)
    fee = _money(paid * COMMISSION_RATE)
    earnings = _money(paid - fee)
    payout = booking.payout
    if payout is not None and payout.status != "pending":
        return   # already released to the worker: amounts are frozen
    if payout is None:
        db.session.add(WorkerPayout(worker_id=booking.worker_id, booking_id=booking.id,
                                    customer_paid=paid, platform_fee=fee,
                                    worker_earnings=earnings, status="pending"))
    else:
        payout.customer_paid = paid
        payout.platform_fee = fee
        payout.worker_earnings = earnings
    booking.commission_amount = fee
    booking.worker_payout = earnings


def _settle_booking_payment(reference, tx, expected_currency=None, provider=None, txn_id=None):
    """Credit a booking for a successful payment. Idempotent.

    `tx` is the provider's verified transaction data: {status, currency, amount in pesewas}.
    `provider` stops one provider's reference being settled through another's channel.
    Returns (outcome, payment); outcome is 'success', 'already', 'failed', 'mismatch' or 'unknown'."""
    payment = Payment.query.filter_by(reference=reference).with_for_update().first()
    if payment is None:
        logger.warning("Payment reference %s has no Payment row", reference)
        return "unknown", None
    if provider and (payment.provider or "paystack") != provider:
        logger.warning("Reference %s belongs to %s, not %s", reference, payment.provider, provider)
        return "unknown", None
    if payment.status == "success":
        return "already", payment
    if tx.get("status") != "success":
        return "failed", payment

    wanted_currency = expected_currency or CURRENCY
    if tx.get("currency", wanted_currency) != wanted_currency or int(tx.get("amount") or 0) != _pesewas(payment.amount):
        payment.status = "mismatch"
        _release_credit(reference)
        db.session.commit()
        logger.error("Amount/currency mismatch on %s: expected %s %s, got %s %s",
                     reference, payment.amount, wanted_currency, tx.get("amount"), tx.get("currency"))
        return "mismatch", payment

    booking = Booking.query.filter_by(id=payment.booking_id).with_for_update().first()
    payment.status = "success"
    payment.paid_at = datetime.utcnow()
    payment.failure_reason = None
    if txn_id:
        payment.provider_ref = str(txn_id)[:64]
    credit_used = payment.credit_used or 0.0
    value = payment.amount + credit_used   # cash from the customer + credit funded by us: the worker earns on all of it
    booking.paid_amount = _money((booking.paid_amount or 0) + value)
    if credit_used:
        booking.credit_applied = _money((booking.credit_applied or 0) + credit_used)
        CreditEntry.query.filter_by(ref=reference, kind="spend").update({"status": "applied"}, synchronize_session=False)
    booking.paystack_ref = reference
    if booking.paid_amount > (booking.total_amount or 0) + 0.005:
        logger.warning("Booking %s is overpaid (paid %s, total %s)", booking.id, booking.paid_amount, booking.total_amount)
    _refresh_payment_status(booking)

    if booking.proposed_status == "accepted" and booking.payment_status == "paid":
        booking.proposed_status = "none"   # negotiated balance has been settled
        booking.proposed_amount = None
        booking.proposed_by = None

    _sync_payout(booking)
    _notify(booking, "worker",
            f"Payment received: GHS {value:.2f}. Total paid: GHS {booking.paid_amount:.2f} "
            f"of GHS {booking.total_amount:.2f}")
    db.session.commit()
    return "success", payment


def _apply_worker_verification(tx):
    """Mark a worker verified after a genuine, correctly-sized verification payment."""
    metadata = tx.get("metadata") if isinstance(tx.get("metadata"), dict) else {}
    if tx.get("status") != "success" or metadata.get("type") != "verification":
        return False
    if tx.get("currency", CURRENCY) != CURRENCY or int(tx.get("amount") or 0) != VERIFY_FEE_GHS * 100:
        logger.error("Verification payment mismatch on %s", tx.get("reference"))
        return False
    try:
        worker_id = int(metadata.get("worker_id"))
    except (TypeError, ValueError):
        return False
    if not str(tx.get("reference", "")).startswith(f"VERIFY-{worker_id}-"):
        return False
    worker = db.session.get(Worker, worker_id)
    if worker is None:
        return False
    if not worker.is_verified:
        worker.is_verified = True
        worker.verified_at = datetime.utcnow()
        db.session.commit()
    return True


# ---------------------------------------------------------------------------
# Booking payments
# ---------------------------------------------------------------------------
PAYMENT_PENDING_MAX_AGE = timedelta(hours=24)
MOMO_NOT_FOUND_GRACE = timedelta(minutes=5)


def _momo_callback_url():
    configured = _cfg("MTN_CALLBACK_URL")
    if configured:
        return configured
    try:
        return url_for("momo_callback", _external=True)
    except RuntimeError:   # no request (e.g. a script): MTN falls back to polling
        return None


def _plan_payment(booking, customer, amount_due):
    """(credit, cash) for this attempt. The customer can opt out of using credit."""
    use_credit = request.form.get("skip_credit") != "1" if request.method == "POST" else True
    credit = _credit_for_payment(booking, customer.id, amount_due) if use_credit else 0.0
    return credit, round(amount_due - credit, 2)


def _start_paystack_payment(booking, customer, amount_due):
    credit, cash = _plan_payment(booking, customer, amount_due)
    reference = f"BOOK-{booking.id}-{secrets.token_hex(6)}"
    payment = Payment(reference=reference, booking_id=booking.id, customer_id=customer.id,
                      amount=cash, credit_used=credit, status="initiated", provider="paystack")
    db.session.add(payment)
    _reserve_credit(customer.id, credit, booking.id, reference)
    db.session.commit()
    url, error = _paystack_initialize({
        "email": customer.email or "customer@getservisgh.com",
        "amount": _pesewas(cash),
        "currency": CURRENCY,
        "reference": reference,
        "callback_url": url_for("pay_callback", booking_id=booking.id, _external=True),
        "metadata": {"booking_id": booking.id, "type": "booking",
                     "cancel_action": url_for("payment_cancel", booking_id=booking.id, _external=True)},
    })
    if url:
        return redirect(url)
    payment.status = "failed"
    _release_credit(reference)
    db.session.commit()
    flash(f"Payment init failed: {error}", "danger")
    return redirect(url_for("customer_dashboard"))


def _start_momo_payment(booking, customer, amount_due):
    """Send a payment prompt to the customer's MTN MoMo phone. They approve it with their PIN."""
    phone = _norm_phone(request.form.get("momo_number") or customer.phone)
    if not momo.valid_phone(phone):
        flash("Enter a valid MTN MoMo number, for example 0241234567.", "danger")
        return redirect(url_for("pay_booking", booking_id=booking.id))
    recent = Payment.query.filter(
        Payment.booking_id == booking.id, Payment.provider == "momo", Payment.status == "pending",
        Payment.created_at > datetime.utcnow() - timedelta(minutes=2)).first()
    if recent is not None:   # one prompt at a time: never double-charge by sending a second
        return redirect(url_for("pay_wait", reference=recent.reference))
    key = _throttle_key("momo-pay", customer.id)
    if _is_locked(key, 10):
        flash("Too many payment attempts. Please wait a few minutes and try again.", "danger")
        return redirect(url_for("customer_dashboard"))
    _record_failure(key)

    credit, cash = _plan_payment(booking, customer, amount_due)
    reference = str(uuid.uuid4())   # MTN requires a UUID; it also comes back to us as externalId
    payment = Payment(reference=reference, booking_id=booking.id, customer_id=customer.id,
                      amount=cash, credit_used=credit, status="pending", provider="momo")
    db.session.add(payment)
    _reserve_credit(customer.id, credit, booking.id, reference)
    db.session.commit()   # record the intent BEFORE contacting MTN
    outcome, detail = momo.request_payment(phone, cash, reference,
                                           f"{SMS_APP_NAME} booking #{booking.id}", _momo_callback_url())
    if outcome == "rejected":
        payment.status = "failed"
        payment.failure_reason = (detail or "MTN refused the request")[:200]
        _release_credit(reference)
        db.session.commit()
        flash("MTN could not start the payment. Check the number and try again.", "danger")
        return redirect(url_for("pay_booking", booking_id=booking.id))
    return redirect(url_for("pay_wait", reference=reference))   # accepted, or unknown: the wait page finds out


@app.route("/pay/<int:booking_id>", methods=["GET", "POST"])
@customer_required
def pay_booking(booking_id):
    customer = g.customer
    booking = Booking.query.filter_by(id=booking_id, customer_id=customer.id).first_or_404()
    if booking.status == "declined":
        flash("This booking was declined.", "danger")
        return redirect(url_for("customer_dashboard"))

    # The amount is ALWAYS computed server-side: what's still owed.
    amount_due = _money((booking.total_amount or 0) - (booking.paid_amount or 0))
    if amount_due <= 0:
        flash("This booking is already fully paid.", "info")
        return redirect(url_for("customer_dashboard"))

    momo_on, card_on = momo.collection_configured(), bool(_paystack_secret())
    if not momo_on and not card_on:
        flash("Online payment is not available yet. Please contact us.", "danger")
        return redirect(url_for("customer_dashboard"))
    method = (request.form.get("method") or "").lower() if request.method == "POST" else ""
    if method == "momo" and momo_on:
        return _start_momo_payment(booking, customer, amount_due)
    if method == "card" and card_on:
        return _start_paystack_payment(booking, customer, amount_due)
    if card_on and not momo_on:   # only Paystack is set up: behave exactly as before
        return _start_paystack_payment(booking, customer, amount_due)
    credit_use = _credit_for_payment(booking, customer.id, amount_due)
    return render_template("pay_choose.html", booking=booking, amount_due=amount_due,
                           momo_on=momo_on, card_on=card_on, default_phone=customer.phone or "",
                           credit_use=credit_use, cash_due=round(amount_due - credit_use, 2))


def _get_customer_payment(reference):
    payment = Payment.query.filter_by(reference=reference, customer_id=g.customer.id).first()
    if payment is None:
        abort(404)
    return payment


def _friendly_momo_reason(reason):
    text = (reason or "").lower()
    if "payer_not_found" in text or "not_found" in text:
        return "That number is not an MTN MoMo wallet."
    if "reject" in text or "declin" in text:
        return "The payment was declined on your phone."
    if "not_enough" in text or "insufficient" in text or "limit" in text:
        return "There is not enough money in that MoMo wallet."
    if "timeout" in text or "expire" in text or "delay" in text:
        return "The request timed out. Please try again."
    return "The payment was not completed."


def _refresh_momo_payment(payment):
    """Ask MTN what happened to a pending MoMo payment, and settle it if it succeeded.
    Returns 'success', 'pending' or 'failed'. Safe to call repeatedly."""
    if (payment.provider or "paystack") != "momo":
        return "success" if payment.status == "success" else ("failed" if payment.status in ("failed", "mismatch") else "pending")
    if payment.status == "success":
        return "success"
    if payment.status in ("failed", "mismatch"):
        return "failed"
    info = momo.payment_status(payment.reference)
    age = datetime.utcnow() - (payment.created_at or datetime.utcnow())
    state = info["state"]
    if state == "success":
        tx = {"status": "success", "currency": info["currency"] or momo.currency(),
              "amount": _pesewas(info["amount"]) if info["amount"] is not None else 0}
        outcome, _ = _settle_booking_payment(payment.reference, tx, expected_currency=momo.currency(),
                                             provider="momo", txn_id=info["txn_id"])
        return "success" if outcome in ("success", "already") else "failed"
    if state == "failed":
        payment.status = "failed"
        payment.failure_reason = _friendly_momo_reason(info["reason"])
        _release_credit(payment.reference)
        db.session.commit()
        return "failed"
    if (state == "not_found" and age > MOMO_NOT_FOUND_GRACE) or age > PAYMENT_PENDING_MAX_AGE:
        payment.status = "failed"
        payment.failure_reason = "The request expired. Please try again."
        _release_credit(payment.reference)
        db.session.commit()
        return "failed"
    return "pending"


@app.route("/pay/wait/<reference>")
@customer_required
def pay_wait(reference):
    payment = _get_customer_payment(reference)
    if (payment.provider or "paystack") != "momo":
        abort(404)
    return _no_store(make_response(render_template("pay_wait.html", payment=payment, booking=payment.booking)))


@app.route("/pay/status/<reference>")
@customer_required
def pay_status(reference):
    payment = _get_customer_payment(reference)
    before = payment.status
    try:
        state = _refresh_momo_payment(payment)
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Checking MoMo payment %s failed", reference)
        state = "pending"
    if state == "success" and before != "success":
        flash(f"Payment successful! GHS {payment.amount:.2f} paid", "success")
    message = payment.failure_reason if state == "failed" else None
    return _no_store(jsonify({"state": state, "message": message}))


@app.route("/momo/callback", methods=["POST", "PUT"])
def momo_callback():
    """MTN calls this when a payment or transfer changes state. Nothing in the body is trusted:
    it only tells us WHICH item to re-check, and we then ask MTN directly."""
    data = request.get_json(silent=True) or {}
    external_id = str(data.get("externalId") or "")[:64]
    if external_id:
        try:
            payment = Payment.query.filter_by(reference=external_id, provider="momo").first()
            if payment is not None:
                _refresh_momo_payment(payment)
            else:
                payout = WorkerPayout.query.filter_by(paystack_transfer_ref=external_id, provider="momo").first()
                if payout is not None:
                    _reconcile_payout(payout.id)
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("MoMo callback handling failed for %s", external_id)
    return "", 200


def _finish_payment(reference, booking_id):
    """Shared by the browser callback and the legacy verify route."""
    payment = (Payment.query.filter_by(reference=reference, booking_id=booking_id).first()
               if reference else None)
    if payment is None:
        flash("Unknown payment reference.", "danger")
        return
    tx = _paystack_verify(reference)
    if tx is None:
        flash("We couldn't confirm your payment yet. If you were charged, it will update shortly.", "warning")
        return
    outcome, payment = _settle_booking_payment(reference, tx, provider="paystack")
    if outcome == "success":
        flash(f"Payment successful! GHS {payment.amount:.2f} paid", "success")
    elif outcome == "already":
        flash("Payment already confirmed. Thank you!", "info")
    elif outcome == "mismatch":
        flash("The payment amount didn't match. Please contact support with your reference.", "danger")
    else:
        flash("Payment was not completed.", "danger")


@app.route("/pay/callback/<int:booking_id>")
def pay_callback(booking_id):
    # Settlement is verified against Paystack and the Payment row, so it's safe
    # even if the browser lost its session on the way back.
    _finish_payment(request.args.get("reference") or request.args.get("trxref"), booking_id)
    return redirect(url_for("customer_dashboard"))


@app.route("/verify/booking/<int:booking_id>")
@customer_required
def verify_booking(booking_id):
    # Legacy route. Ownership + reference + amount are all checked now.
    _get_customer_booking(booking_id)
    _finish_payment(request.args.get("reference"), booking_id)
    return redirect(url_for("customer_dashboard"))


@app.route("/paystack/webhook", methods=["POST"])
def paystack_webhook():
    secret = _paystack_secret()
    if not secret:
        abort(503)
    signature = request.headers.get("x-paystack-signature", "")
    expected = hmac.new(secret.encode(), request.get_data(), hashlib.sha512).hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        abort(401)

    payload = request.get_json(silent=True) or {}
    event = payload.get("event")
    if event in TRANSFER_EVENTS:
        tx = payload.get("data") or {}
        reference = str(tx.get("reference") or "")
        try:
            payout = (WorkerPayout.query.filter_by(paystack_transfer_ref=reference).with_for_update().first()
                      if reference else None)
            if payout is not None and (payout.provider or "paystack") == "paystack":
                _apply_transfer_status(payout, TRANSFER_EVENTS[event], tx.get("reason") or tx.get("message"))
                db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Transfer webhook failed for %s", reference)
            return jsonify({"status": "error"}), 500
    if event == "charge.success":
        tx = payload.get("data") or {}
        reference = str(tx.get("reference") or "")
        try:
            if reference.startswith("VERIFY-"):
                _apply_worker_verification(tx)
            elif reference:
                _settle_booking_payment(reference, tx, provider="paystack")
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Webhook processing failed for %s", reference)
            return jsonify({"status": "error"}), 500   # Paystack will retry
    return jsonify({"status": "ok"}), 200


@app.route("/payment/success/<int:booking_id>")
@customer_required
def payment_success(booking_id):
    booking = _get_customer_booking(booking_id)
    return render_template("payment_success.html", booking=booking)


@app.route("/payment/cancel/<int:booking_id>")
@customer_required
def payment_cancel(booking_id):
    booking = _get_customer_booking(booking_id)
    return render_template("payment_cancel.html", booking=booking)


# ---------------------------------------------------------------------------
# Worker verification badge (GHS 50)
# ---------------------------------------------------------------------------
@app.route("/worker/verify")
@worker_required
def verify_worker():
    worker = _current_worker()
    if worker.is_verified:
        flash("You are already verified!", "info")
        return redirect(url_for("worker_dashboard"))

    reference = f"VERIFY-{worker.id}-{int(time.time())}"
    email = worker.email if worker.email and "@" in worker.email else f"worker{worker.id}@getservisgh.com"
    url, error = _paystack_initialize({
        "email": email,
        "amount": VERIFY_FEE_GHS * 100,
        "currency": CURRENCY,
        "reference": reference,
        "callback_url": url_for("verify_callback", _external=True),
        "metadata": {"worker_id": worker.id, "type": "verification"},
    })
    if url:
        return redirect(url)
    flash(f"Paystack error: {error}", "danger")
    return redirect(url_for("worker_dashboard"))


@app.route("/verify/callback")
def verify_callback():
    tx = _paystack_verify(request.args.get("reference") or request.args.get("trxref"))
    if tx and _apply_worker_verification(tx):
        flash("You are now Verified ✓", "success")
    else:
        flash("We couldn't confirm your verification payment yet.", "warning")
    return redirect(url_for("worker_dashboard"))


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------
@app.route("/rate_worker/<int:booking_id>", methods=["GET", "POST"])
@customer_required
def rate_worker(booking_id):
    booking = _get_customer_booking(booking_id, lock=True)
    if booking.status != "completed":
        flash("You can rate a worker once the job is completed.", "info")
        return redirect(url_for("customer_dashboard"))
    if booking.rating is not None:
        flash("You have already rated this job.", "info")
        return redirect(url_for("customer_dashboard"))

    if request.method == "GET":
        return render_template("rate_worker.html", booking=booking)

    rating = _to_int(request.form.get("rating"), default=0)
    if not 1 <= rating <= 5:
        flash("Please choose a rating from 1 to 5.")
        return render_template("rate_worker.html", booking=booking)
    comment = _clean(request.form.get("review"), 1000)

    try:
        booking.rating = rating
        booking.review = comment
        db.session.add(Review(worker_id=booking.worker_id, customer_name=g.customer.name,
                              rating=rating, comment=comment))
        db.session.flush()
        avg, count = (db.session.query(func.avg(Review.rating), func.count(Review.id))
                      .filter(Review.worker_id == booking.worker_id).one())
        worker = db.session.get(Worker, booking.worker_id)
        worker.rating = round(float(avg or 0), 1)
        worker.total_ratings = int(count or 0)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Saving rating failed")
        flash("We couldn't save your rating. Please try again.", "danger")
        return render_template("rate_worker.html", booking=booking)

    flash("Thanks for your feedback!", "success")
    return redirect(url_for("customer_dashboard"))


# ---------------------------------------------------------------------------
# Phone verification (one-time SMS code)
# ---------------------------------------------------------------------------
# Switched on only when an SMS provider is configured (see INSTALL.md), so deploying this
# code can never lock anyone out. Set REQUIRE_PHONE_VERIFICATION=0 to switch it off again.
OTP_TTL_SECONDS = 10 * 60        # a code works for 10 minutes
OTP_MAX_ATTEMPTS = 5             # wrong guesses allowed per code
OTP_RESEND_SECONDS = 60          # wait between codes
OTP_DAILY_CAP = 5                # codes per account per 24 hours (limits SMS cost and abuse)
OTP_IP_LIMIT = 20                # sends per IP per 15 minutes (high: mobile networks share IPs)
VERIFY_SESSION_SECONDS = 30 * 60
SMS_APP_NAME = "GetServis"
PHONE_MODELS = {"customer": Customer, "worker": Worker}


def _cfg(name, default=None):
    return os.environ.get(name) or app.config.get(name) or default


def _sms_provider():
    """Name of the usable SMS provider, or None. 'console' only works in debug/testing."""
    provider = (_cfg("SMS_PROVIDER") or "").strip().lower()
    if provider == "arkesel" and _cfg("ARKESEL_API_KEY") and _cfg("SMS_SENDER_ID"):
        return provider
    if provider == "twilio" and _cfg("TWILIO_ACCOUNT_SID") and _cfg("TWILIO_AUTH_TOKEN") and _cfg("TWILIO_FROM"):
        return provider
    if provider == "console" and (app.debug or app.testing):
        return provider
    return None


def _phone_enforced():
    return _sms_provider() is not None and os.environ.get("REQUIRE_PHONE_VERIFICATION", "1") != "0"


def _intl_phone(phone):
    """0241234567 / +233 24 123 4567 -> 233241234567 (what SMS providers expect)."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10 and digits.startswith("0"):
        digits = "233" + digits[1:]
    return digits


def _mask_phone(phone):
    number = _norm_phone(phone)
    return number if len(number) <= 5 else f"{number[:3]}{'•' * (len(number) - 5)}{number[-2:]}"


def _send_sms(to_number, message):
    """Send one SMS. Returns True/False and never raises. `to_number` is digits only, e.g. 233241234567."""
    provider = _sms_provider()
    if provider is None:
        return False
    if provider == "console":
        logger.warning("DEV ONLY SMS to %s: %s", to_number, message)
        return True
    try:
        if provider == "arkesel":
            response = requests.post(
                "https://sms.arkesel.com/api/v2/sms/send",
                headers={"api-key": _cfg("ARKESEL_API_KEY"), "Content-Type": "application/json"},
                json={"sender": _cfg("SMS_SENDER_ID"), "message": message, "recipients": [to_number]},
                timeout=10)
            try:
                body = response.json()
            except ValueError:
                body = {}
            ok = response.status_code == 200 and str(body.get("status", "success")).lower() != "error"
        else:  # twilio
            sid, sender = _cfg("TWILIO_ACCOUNT_SID"), _cfg("TWILIO_FROM")
            data = {"To": f"+{to_number}", "Body": message}
            data["MessagingServiceSid" if sender.startswith("MG") else "From"] = sender
            response = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                                     auth=(sid, _cfg("TWILIO_AUTH_TOKEN")), data=data, timeout=10)
            ok = response.status_code in (200, 201)
        if not ok:
            logger.warning("SMS provider %s refused the message: HTTP %s %s",
                           provider, response.status_code, response.text[:200])
        return ok
    except requests.RequestException:
        logger.exception("Sending SMS via %s failed", provider)
        return False


def _hash_code(role, user_id, phone, code):
    key = str(app.config["SECRET_KEY"]).encode()
    return hmac.new(key, f"otp:{role}:{user_id}:{_intl_phone(phone)}:{code}".encode(), hashlib.sha256).hexdigest()


def _seconds_until_resend(role, user):
    last = (PhoneOTP.query.filter_by(role=role, user_id=user.id)
            .order_by(PhoneOTP.created_at.desc()).first())
    if last is None or last.created_at is None:
        return 0
    return max(0, int(OTP_RESEND_SECONDS - (datetime.utcnow() - last.created_at).total_seconds()))


def _issue_otp(role, user, skip_cooldown=False):
    """Create a fresh code and text it. Returns (ok, message_for_the_user)."""
    if not user.phone:
        return False, "Please add your phone number first."
    now = datetime.utcnow()
    ip_key = f"sms-ip:{request.remote_addr}"
    if _is_locked(ip_key, OTP_IP_LIMIT):
        return False, "Too many requests from your network. Please try again in a few minutes."

    PhoneOTP.query.filter(PhoneOTP.created_at < now - timedelta(days=2)).delete(synchronize_session=False)
    recent = (PhoneOTP.query.filter(PhoneOTP.role == role, PhoneOTP.user_id == user.id,
                                    PhoneOTP.created_at > now - timedelta(hours=24))
              .order_by(PhoneOTP.created_at.desc()).all())
    if len(recent) >= OTP_DAILY_CAP:
        return False, "You have asked for too many codes today. Please try again tomorrow."
    if recent and not skip_cooldown:
        wait = _seconds_until_resend(role, user)
        if wait > 0:
            return False, f"Please wait {wait} seconds before asking for another code."

    code = f"{secrets.randbelow(10 ** 6):06d}"
    PhoneOTP.query.filter_by(role=role, user_id=user.id, consumed=False).update(
        {"consumed": True}, synchronize_session=False)   # only the newest code works
    row = PhoneOTP(role=role, user_id=user.id, phone=user.phone,
                   code_hash=_hash_code(role, user.id, user.phone, code),
                   created_at=now, expires_at=now + timedelta(seconds=OTP_TTL_SECONDS),
                   attempts=0, consumed=False)
    db.session.add(row)
    db.session.commit()

    message = (f"{SMS_APP_NAME}: your verification code is {code}. "
               f"It expires in {OTP_TTL_SECONDS // 60} minutes. Never share it with anyone.")
    if not _send_sms(_intl_phone(user.phone), message):
        db.session.delete(row)   # a failed send should not use up the person's daily allowance
        db.session.commit()
        return False, "We couldn't send the SMS right now. Please try again in a moment."
    _record_failure(ip_key)       # counts sends for the per-IP limit
    return True, f"We sent a 6-digit code to {_mask_phone(user.phone)}."


def _check_otp(role, user, submitted):
    """Check a code. On success marks the phone verified. Returns (ok, message)."""
    code = re.sub(r"\D", "", submitted or "")
    if len(code) != 6:
        return False, "Please enter the 6-digit code."
    now = datetime.utcnow()
    row = (PhoneOTP.query.filter_by(role=role, user_id=user.id, consumed=False)
           .order_by(PhoneOTP.created_at.desc()).with_for_update().first())
    if row is None or row.expires_at < now or row.phone != user.phone:
        return False, "That code has expired. Please ask for a new one."
    row.attempts = (row.attempts or 0) + 1
    if not hmac.compare_digest(row.code_hash, _hash_code(role, user.id, user.phone, code)):
        left = OTP_MAX_ATTEMPTS - row.attempts
        if left <= 0:
            row.consumed = True
        db.session.commit()
        if left <= 0:
            return False, "Too many wrong attempts. Please ask for a new code."
        return False, f"That code is not right. {left} attempt{'s' if left != 1 else ''} left."
    PhoneOTP.query.filter_by(role=role, user_id=user.id, consumed=False).update(
        {"consumed": True}, synchronize_session=False)
    user.phone_verified = True
    db.session.commit()
    return True, ""


def _pending_verification():
    """(role, user) for the person partway through verification, else (None, None)."""
    pending = session.get("pv")
    try:
        role, user_id, started = pending["r"], int(pending["i"]), int(pending["t"])
    except (TypeError, KeyError, ValueError):
        return None, None
    if role not in PHONE_MODELS or time.time() - started > VERIFY_SESSION_SECONDS:
        session.pop("pv", None)
        return None, None
    user = db.session.get(PHONE_MODELS[role], user_id)
    if user is None:
        session.pop("pv", None)
        return None, None
    return role, user


def _begin_verification(role, user, send=True):
    """Park the person on the verification page. They are NOT logged in until the code checks out."""
    logout_user()
    session.clear()
    session["pv"] = {"r": role, "i": user.id, "t": int(time.time())}
    if not user.phone:
        flash("Please add your phone number to continue.", "info")
    elif send:
        ok, message = _issue_otp(role, user)
        flash(message, "success" if ok else "danger")
    else:
        flash("Please verify your phone number to continue.", "info")
    response = make_response(redirect(url_for("verify_phone")))
    response.delete_cookie("remember_token")
    return response


def _complete_login(role, user):
    logout_user()
    session.clear()
    if role == "customer":
        session["customer_id"] = user.id
    else:
        login_user(user, remember=True)
    session.permanent = True
    response = make_response(redirect(url_for("worker_dashboard" if role == "worker" else "index")))
    if role == "customer":
        response.delete_cookie("remember_token")
    return response


@app.route("/verify-phone", methods=["GET", "POST"])
def verify_phone():
    role, user = _pending_verification()
    if user is None:
        flash("Please log in to verify your phone number.")
        return redirect(url_for("login_choice"))
    if user.phone_verified:
        return _complete_login(role, user)

    def page(status=200):
        response = make_response(render_template(
            "verify_phone.html", role=role, masked=_mask_phone(user.phone), has_phone=bool(user.phone),
            resend_in=_seconds_until_resend(role, user) if user.phone else 0), status)
        return _no_store(response)

    if request.method == "POST":
        key = _throttle_key("otp-check", f"{role}:{user.id}")
        if _is_locked(key, 15):
            flash("Too many wrong codes. Please wait 15 minutes, then ask for a new code.", "danger")
            return page(429)
        ok, message = _check_otp(role, user, request.form.get("code"))
        if not ok:
            _record_failure(key)
            flash(message, "danger")
            return page()
        _clear_failures(key)
        flash("Phone number verified. Welcome!", "success")
        return _complete_login(role, user)
    return page()


@app.route("/verify-phone/resend", methods=["POST"])
def verify_phone_resend():
    role, user = _pending_verification()
    if user is None:
        return redirect(url_for("login_choice"))
    ok, message = _issue_otp(role, user)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("verify_phone"))


@app.route("/verify-phone/change", methods=["POST"])
def verify_phone_change():
    role, user = _pending_verification()
    if user is None:
        return redirect(url_for("login_choice"))
    phone = _norm_phone(request.form.get("phone"))
    if not PHONE_RE.match(phone):
        flash("Please enter a valid phone number.", "danger")
        return redirect(url_for("verify_phone"))
    model = PHONE_MODELS[role]
    if model.query.filter(model.phone.in_(_phone_variants(phone)), model.id != user.id).first():
        flash("That number is already registered to another account.", "danger")
        return redirect(url_for("verify_phone"))
    try:
        user.phone = phone
        user.phone_verified = False
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash("That number is already registered to another account.", "danger")
        return redirect(url_for("verify_phone"))
    ok, message = _issue_otp(role, user, skip_cooldown=True)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("verify_phone"))


# ---------------------------------------------------------------------------
# Password reset (signed, expiring, single-use links; no database changes needed)
# ---------------------------------------------------------------------------
RESET_MODELS = {"customer": Customer, "worker": Worker}


def _mail_setting(name, default=None):
    return os.environ.get(name) or app.config.get(name) or default


def _mail_configured():
    return bool(_mail_setting("MAIL_SERVER") and _mail_setting("MAIL_USERNAME") and _mail_setting("MAIL_PASSWORD"))


def _send_email(to_address, subject, body):
    """Send a plain-text email over SMTP. Returns True/False and never raises.
    Configure with env vars: MAIL_SERVER, MAIL_PORT (587), MAIL_USERNAME, MAIL_PASSWORD,
    MAIL_USE_TLS (1), MAIL_FROM (defaults to MAIL_USERNAME)."""
    if not _mail_configured():
        return False
    try:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = _mail_setting("MAIL_FROM") or _mail_setting("MAIL_USERNAME")
        message["To"] = to_address
        message.set_content(body)
        host, port = _mail_setting("MAIL_SERVER"), int(_mail_setting("MAIL_PORT", 587))
        user, password = _mail_setting("MAIL_USERNAME"), _mail_setting("MAIL_PASSWORD")
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10, context=context) as smtp:
                smtp.login(user, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=10) as smtp:
                if str(_mail_setting("MAIL_USE_TLS", "1")) != "0":
                    smtp.starttls(context=context)
                smtp.login(user, password)
                smtp.send_message(message)
        return True
    except (smtplib.SMTPException, OSError, ValueError):
        logger.exception("Sending email to %s failed", to_address)
        return False


def _reset_serializer(role):
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt=f"password-reset-{role}")


def _pw_fingerprint(user):
    # Part of the token: once the password changes, every earlier link stops working.
    return hashlib.sha256((user.password_hash or "").encode()).hexdigest()[:20]


def _make_reset_token(role, user):
    return _reset_serializer(role).dumps({"id": user.id, "f": _pw_fingerprint(user)})


def _load_reset_user(role, token):
    """Return the account a valid, unexpired, unused reset token belongs to, else None."""
    try:
        data = _reset_serializer(role).loads(token, max_age=RESET_TOKEN_MAX_AGE)
        user = db.session.get(RESET_MODELS[role], int(data["id"]))
        fingerprint = str(data["f"])
    except (BadSignature, KeyError, TypeError, ValueError):
        return None
    if user is None or not hmac.compare_digest(fingerprint.encode(), _pw_fingerprint(user).encode()):
        return None
    return user


def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"   # keep the token out of Referer headers
    return response


@app.route("/forgot-password/<role>", methods=["GET", "POST"])
def forgot_password(role):
    if role not in RESET_MODELS:
        abort(404)
    if request.method == "POST":
        identifier = _clean(request.form.get("identifier") or request.form.get("email"), 120)
        key = _throttle_key(f"forgot-{role}", identifier)
        if _is_locked(key):
            flash("Too many requests. Please try again in 15 minutes.")
            return render_template("forgot_password.html", role=role, sent=False), 429
        _record_failure(key)   # every request counts, so this can't be used to spam someone's inbox

        user = _find_by_identifier(RESET_MODELS[role], identifier) if identifier else None
        if user is not None and user.email and EMAIL_RE.match(user.email):
            link = url_for("reset_password", role=role, token=_make_reset_token(role, user), _external=True)
            sent = _send_email(
                user.email, "Reset your GetServis password",
                f"Hello {user.name or ''},\n\nUse this link to choose a new password. "
                f"It works once and expires in 1 hour:\n\n{link}\n\n"
                "If you did not ask for this, you can ignore this email; your password will not change.\n\n"
                "GetServis")
            if not sent and app.debug:
                logger.warning("DEV ONLY reset link for %s %s: %s", role, user.id, link)
        elif user is not None:
            logger.info("Password reset asked for %s %s, but there is no email on file", role, user.id)
        # Same answer whether or not an account matched, so this can't be used to find who is registered.
        return render_template("forgot_password.html", role=role, sent=True)
    return render_template("forgot_password.html", role=role, sent=False)


@app.route("/reset-password/<role>/<token>", methods=["GET", "POST"])
def reset_password(role, token):
    if role not in RESET_MODELS:
        abort(404)
    user = _load_reset_user(role, token)
    if user is None:
        flash("This reset link is invalid or has expired. Please request a new one.", "danger")
        return redirect(url_for("forgot_password", role=role))

    def page():
        return _no_store(make_response(render_template("reset_password.html", role=role, token=token)))

    if request.method == "POST":
        password = (request.form.get("password") or "").strip()
        confirm = (request.form.get("confirm_password") or "").strip()
        if len(password) < MIN_PASSWORD_LENGTH:
            flash(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.", "danger")
            return page()
        if password != confirm:
            flash("The two passwords do not match.", "danger")
            return page()
        try:
            user.set_password(password)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Password reset failed for %s %s", role, user.id)
            flash("Something went wrong. Please try again.", "danger")
            return page()
        flash("Your password has been changed. Please log in.", "success")
        return redirect(url_for("customer_login" if role == "customer" else "worker_login"))
    return page()


@app.route("/admin/reset-link/<role>/<int:user_id>", methods=["GET", "POST"])
@admin_required
def admin_reset_link(role, user_id):
    """For people with no email on file: an admin makes a one-hour link and passes it on
    privately (e.g. WhatsApp). Generating a link changes nothing in the database."""
    if role not in RESET_MODELS:
        abort(404)
    user = db.session.get(RESET_MODELS[role], user_id)
    if user is None:
        abort(404)
    link = url_for("reset_password", role=role, token=_make_reset_token(role, user), _external=True)
    logger.info("Admin %s generated a password-reset link for %s %s", current_user.id, role, user.id)
    return _no_store(make_response(render_template("admin_reset_link.html", user=user, role=role, link=link)))


# ---------------------------------------------------------------------------
# Releasing worker payments (Paystack Transfers to mobile money)
# ---------------------------------------------------------------------------
# Flow:  customer pays  ->  money is held in Paystack  ->  customer taps "Confirm job complete"
#        ->  payout is queued and sent at once  ->  Paystack webhook confirms (transfer.success).
# Transfers can only use Paystack's AVAILABLE balance. If it can't cover a payout yet, the payout
# stays queued and /internal/process-payouts (called every ~10 minutes by a cron service) retries it.
MOMO_NETWORKS = {"MTN": "MTN MoMo", "VOD": "Vodafone Cash", "ATL": "AirtelTigo Money"}
TRANSFER_EVENTS = {"transfer.success": "success", "transfer.failed": "failed", "transfer.reversed": "reversed"}
MIN_TRANSFER_PESEWAS = 10 * 100          # Paystack's minimum transfer in Ghana
PAYOUT_MAX_ATTEMPTS = 5                  # real failures before a person has to look at it
PAYOUT_MAX_AGE_DAYS = 7                  # give up waiting for funds/an account after this long
PAYOUT_RETRY_COOLDOWN = timedelta(minutes=10)
PAYOUT_STALE_AFTER = timedelta(minutes=5)
FINISHED_PREFIX = "Job finished:"


def _local_phone(phone):
    """233241234567 / +233 24 123 4567 / 241234567 -> 0241234567"""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("233") and len(digits) == 12:
        digits = "0" + digits[3:]
    elif len(digits) == 9:
        digits = "0" + digits
    return digits


def _paystack_api(method, path, payload=None):
    """Call Paystack. Returns (http_status, json_body); (None, None) if it could not be reached."""
    secret = _paystack_secret()
    if not secret:
        return None, None
    try:
        response = requests.request(method, f"https://api.paystack.co{path}",
                                    headers={"Authorization": f"Bearer {secret}"}, json=payload, timeout=20)
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body
    except requests.RequestException:
        logger.exception("Paystack %s %s failed", method, path)
        return None, None


def _create_momo_recipient(name, number, network):
    """Returns (recipient_code, error_message)."""
    http, body = _paystack_api("POST", "/transferrecipient", {
        "type": "mobile_money", "name": name, "account_number": number,
        "bank_code": network, "currency": CURRENCY})
    if http is None:
        return None, "We couldn't reach Paystack. Please try again in a moment."
    code = (body.get("data") or {}).get("recipient_code")
    if body.get("status") and code:
        return code, None
    return None, body.get("message") or "Paystack could not verify that mobile money number."


def _mirror_payout_status(payout):
    if payout.booking is not None:
        payout.booking.payout_status = payout.status


INSUFFICIENT_MARKERS = ("balance", "not_enough_funds", "not enough", "insufficient")
BAD_NUMBER_MARKERS = ("payee_not_found", "payee_not_allowed", "payee_not_active", "invalid_msisdn")


def _transfer_not_sent(payout, message):
    text = (message or "Could not send the money.")[:200]
    lowered = text.lower()
    logger.warning("Payout %s not sent: %s", payout.id, text)
    if any(marker in lowered for marker in INSUFFICIENT_MARKERS):
        # Not a real failure: the wallet we pay from just has not been topped up / settled yet.
        payout.attempts = max(0, (payout.attempts or 1) - 1)
        payout.status = "queued"
        payout.failure_reason = "Waiting for funds to become available in our payout wallet."
    elif any(marker in lowered for marker in BAD_NUMBER_MARKERS):
        payout.status = "failed"   # retrying cannot fix a wrong number
        payout.attempts = PAYOUT_MAX_ATTEMPTS
        payout.failure_reason = text
        _notify(payout.booking, "worker", "We could not send your payout because the mobile money number was not found. "
                                          "Please check it under 'Payouts go to' and tell us.")
    else:
        payout.failure_reason = text
        if (payout.attempts or 0) >= PAYOUT_MAX_ATTEMPTS:
            payout.status = "failed"
            _notify(payout.booking, "worker", f"We could not send your payout of GHS {payout.worker_earnings:.2f}. "
                                              "Our team has been told and will sort it out.")
        else:
            payout.status = "queued"
    _mirror_payout_status(payout)


def _apply_transfer_status(payout, state, reason=None):
    """Move a payout to match what Paystack says about its transfer. Safe to call repeatedly."""
    state = (state or "").lower()
    if state == "success":
        if payout.status != "paid":
            payout.status = "paid"
            payout.paid_at = datetime.utcnow()
            payout.failure_reason = None
            _mirror_payout_status(payout)
            worker = payout.worker
            _notify(payout.booking, "worker",
                    f"GHS {payout.worker_earnings:.2f} has been sent to your "
                    f"{MOMO_NETWORKS.get(worker.payout_network, 'mobile money')} number ending {(worker.payout_number or '')[-3:]}.")
    elif state in ("pending", "processing", "received", "queued"):
        if payout.status in ("queued", "processing"):
            payout.status = "processing"
            _mirror_payout_status(payout)
    elif state == "otp":
        payout.status = "failed"
        payout.attempts = PAYOUT_MAX_ATTEMPTS
        payout.failure_reason = ("Paystack is waiting for an OTP to approve this transfer. Turn off transfer OTP in the "
                                 "Paystack dashboard and cancel the pending transfer there before retrying.")
        _mirror_payout_status(payout)
        logger.error("Payout %s needs OTP approval: disable transfer OTP in the Paystack dashboard", payout.id)
    elif state in ("failed", "reversed", "abandoned", "blocked", "rejected", "cancelled"):
        if payout.status in ("processing", "paid"):
            if payout.status == "paid":
                payout.paid_at = None   # money came back to us (reversed), so it has not been paid
            _transfer_not_sent(payout, reason or f"Transfer {state}.")


def _payout_provider(worker):
    """Which service will carry this worker's money right now: 'momo', 'paystack', or None."""
    if not worker.payout_number:
        return None
    if worker.payout_network == "MTN" and momo.disbursement_configured():
        return "momo"   # MTN wallets are paid straight from our MTN MoMo disbursement wallet
    if worker.paystack_recipient_code and _paystack_secret():
        return "paystack"   # Vodafone / AirtelTigo wallets (and MTN if MoMo is not set up)
    return None


def _apply_momo_transfer_info(payout, info):
    """Move a payout to match MTN's answer about its transfer."""
    state = info["state"]
    if state == "success":
        _apply_transfer_status(payout, "success")
    elif state == "failed":
        _apply_transfer_status(payout, "failed", info["reason"] or "MTN could not complete the transfer.")
    elif state == "pending":
        _apply_transfer_status(payout, "pending")
    elif state == "not_found":
        # MTN may simply be slow to show a transfer it just accepted, so only retry after a safe delay;
        # sending again too early could pay the worker twice.
        if payout.last_attempt_at is None or datetime.utcnow() - payout.last_attempt_at > timedelta(minutes=10):
            payout.status = "queued"
            payout.attempts = max(0, (payout.attempts or 1) - 1)
            payout.failure_reason = "Retrying."
            _mirror_payout_status(payout)
    # 'unknown' (MTN unreachable): leave it as it is; it is checked again on the next run


def _dispatch_paystack_payout(payout_id, worker, reference, amount):
    http, body = _paystack_api("POST", "/transfer", {
        "source": "balance", "amount": amount, "recipient": worker.paystack_recipient_code,
        "reference": reference, "currency": CURRENCY, "reason": f"{SMS_APP_NAME} booking payout"})
    payout = WorkerPayout.query.filter_by(id=payout_id).with_for_update().first()
    if http is None:
        payout.failure_reason = "Waiting for Paystack to confirm."   # stays 'processing'; reconciled later
    elif body.get("status") and http in (200, 201):
        _apply_transfer_status(payout, (body.get("data") or {}).get("status") or "pending")
    else:
        _transfer_not_sent(payout, body.get("message"))
    db.session.commit()


def _dispatch_momo_payout(payout_id, worker, reference, amount_ghs, booking_id):
    outcome, detail = momo.send_money(worker.payout_number, amount_ghs, reference,
                                      f"{SMS_APP_NAME} payout, booking #{booking_id}", _momo_callback_url())
    # MoMo transfers usually finish within seconds, so take one quick look before settling for 'processing'.
    info = momo.transfer_status(reference) if outcome == "accepted" else None
    payout = WorkerPayout.query.filter_by(id=payout_id).with_for_update().first()
    if outcome == "rejected":
        _transfer_not_sent(payout, detail)
    elif outcome == "unknown":
        payout.failure_reason = "Waiting for MTN to confirm."   # stays 'processing'; reconciled later
    else:
        if info["state"] == "not_found":
            info = {"state": "pending", "reason": None}   # too soon to say; never treat this as a failure
        _apply_momo_transfer_info(payout, info)
    db.session.commit()


def _send_payout(payout_id, respect_cooldown=False):
    """Try to send one released payout. Commits. Returns the payout's resulting status."""
    payout = WorkerPayout.query.filter_by(id=payout_id).with_for_update().first()
    if payout is None or payout.status != "queued":
        return payout.status if payout is not None else None
    now = datetime.utcnow()
    if respect_cooldown and payout.last_attempt_at and now - payout.last_attempt_at < PAYOUT_RETRY_COOLDOWN:
        return payout.status
    worker = payout.worker

    if payout.released_at and now - payout.released_at > timedelta(days=PAYOUT_MAX_AGE_DAYS):
        payout.status = "failed"
        payout.failure_reason = f"Could not be sent within {PAYOUT_MAX_AGE_DAYS} days. " + (payout.failure_reason or "")
        _mirror_payout_status(payout)
        db.session.commit()
        return payout.status
    if not worker.payout_number:
        payout.failure_reason = "Waiting for the worker to add a mobile money account."
        db.session.commit()
        return payout.status
    provider = _payout_provider(worker)
    if provider is None:
        payout.failure_reason = (f"No payout method is available yet for "
                                 f"{MOMO_NETWORKS.get(worker.payout_network, 'this network')}.")
        db.session.commit()
        return payout.status

    amount_ghs = payout.worker_earnings or 0
    amount = _pesewas(amount_ghs)
    if provider == "paystack" and amount < MIN_TRANSFER_PESEWAS:
        payout.status = "failed"
        payout.failure_reason = f"Below Paystack's minimum transfer of GHS {MIN_TRANSFER_PESEWAS // 100}."
        _mirror_payout_status(payout)
        db.session.commit()
        return payout.status

    reference = str(uuid.uuid4()) if provider == "momo" else f"payout-{payout.id}-{secrets.token_hex(6)}"
    booking_id = payout.booking_id
    payout.paystack_transfer_ref = reference
    payout.provider = provider
    payout.recipient_code = worker.paystack_recipient_code if provider == "paystack" else None
    payout.status = "processing"
    payout.attempts = (payout.attempts or 0) + 1
    payout.last_attempt_at = now
    payout.failure_reason = None
    _mirror_payout_status(payout)
    db.session.commit()   # record the intent BEFORE calling the provider, so a crash can never lose track of it

    if provider == "momo":
        _dispatch_momo_payout(payout_id, worker, reference, amount_ghs, booking_id)
    else:
        _dispatch_paystack_payout(payout_id, worker, reference, amount)
    payout = WorkerPayout.query.filter_by(id=payout_id).first()
    return payout.status if payout is not None else None


def _reconcile_payout(payout_id):
    """Ask the provider what really happened to a transfer we sent but never heard back about."""
    payout = WorkerPayout.query.filter_by(id=payout_id).with_for_update().first()
    if payout is None or payout.status != "processing" or not payout.paystack_transfer_ref:
        return
    if payout.provider == "momo":
        _apply_momo_transfer_info(payout, momo.transfer_status(payout.paystack_transfer_ref))
        db.session.commit()
        return
    http, body = _paystack_api("GET", f"/transfer/verify/{quote(payout.paystack_transfer_ref, safe='')}")
    if http is None:
        return
    if http == 404:   # Paystack never received it, so it is safe to try again
        payout.status = "queued"
        payout.attempts = max(0, (payout.attempts or 1) - 1)
        payout.failure_reason = "Retrying."
        _mirror_payout_status(payout)
    elif body.get("status"):
        data = body.get("data") or {}
        _apply_transfer_status(payout, data.get("status"), data.get("reason"))
    db.session.commit()


def _run_payout_cycle(limit=25):
    now = datetime.utcnow()
    summary = {"checked": 0, "attempted": 0, "payments_checked": 0}
    # 1. MoMo payments whose callback never arrived: ask MTN directly
    pending_ids = [p.id for p in (Payment.query.filter(
        Payment.provider == "momo", Payment.status == "pending", Payment.created_at < now - timedelta(seconds=30))
        .order_by(Payment.id).limit(limit).all())]
    for payment_id in pending_ids:
        try:
            payment = Payment.query.filter_by(id=payment_id).first()
            if payment is not None:
                _refresh_momo_payment(payment)
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Payment %s failed during the scheduled run", payment_id)
        summary["payments_checked"] += 1
    # 2. transfers we sent but never heard back about, then 3. payouts waiting to go out
    stale = (WorkerPayout.query.filter(WorkerPayout.status == "processing",
                                       WorkerPayout.last_attempt_at < now - PAYOUT_STALE_AFTER)
             .order_by(WorkerPayout.id).limit(limit).all())
    queued = (WorkerPayout.query.filter(WorkerPayout.status == "queued")
              .order_by(WorkerPayout.id).limit(limit).all())
    for job, ids, key in ((_reconcile_payout, [p.id for p in stale], "checked"),
                          (lambda i: _send_payout(i, respect_cooldown=True), [p.id for p in queued], "attempted")):
        for payout_id in ids:
            try:
                job(payout_id)
            except SQLAlchemyError:
                db.session.rollback()
                logger.exception("Payout %s failed during the scheduled run", payout_id)
            summary[key] += 1
    return summary


def _send_waiting_payouts_for(worker_id):
    ids = [p.id for p in WorkerPayout.query.filter_by(worker_id=worker_id, status="queued").limit(10).all()]
    for payout_id in ids:
        try:
            _send_payout(payout_id)
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Payout %s failed", payout_id)


@app.route("/booking/<int:booking_id>/confirm_complete", methods=["POST"])
@customer_required
def confirm_complete(booking_id):
    """The customer confirms the job is done. This releases the worker's payment."""
    booking = _get_customer_booking(booking_id, lock=True)
    if booking.status == "completed":
        flash("You have already confirmed this job.", "info")
        return redirect(url_for("customer_dashboard"))
    if booking.status != "accepted":
        flash("Only accepted bookings can be confirmed.", "info")
        return redirect(url_for("customer_dashboard"))
    if booking.payment_status != "paid":
        flash("Please pay the full amount first, then confirm the job is complete.", "info")
        return redirect(url_for("customer_dashboard"))

    payout = WorkerPayout.query.filter_by(booking_id=booking.id).with_for_update().first()
    if payout is None:
        _sync_payout(booking)
        db.session.flush()
        payout = WorkerPayout.query.filter_by(booking_id=booking.id).with_for_update().first()
    booking.status = "completed"
    if payout.status == "pending":
        payout.status = "queued"
        payout.released_at = datetime.utcnow()
        booking.payout_status = "queued"
    _notify(booking, "worker", f"{g.customer.name} confirmed the job is complete. "
                               f"Your payout of GHS {payout.worker_earnings:.2f} is on its way.")
    _award_after_confirmation(booking, g.customer)
    db.session.commit()
    try:
        _send_payout(payout.id)
    except Exception:   # the customer's confirmation is already saved; the scheduled run will retry
        db.session.rollback()
        logger.exception("Immediate payout %s failed", payout.id)
    flash("Thank you! Payment is being sent to the worker.", "success")
    return redirect(url_for("rate_worker", booking_id=booking.id))


@app.route("/worker/payout-account", methods=["POST"])
@worker_required
def worker_payout_account():
    worker = _current_worker()
    key = _throttle_key("payout-pw", worker.id)
    if _is_locked(key):
        flash("Too many wrong passwords. Please wait 15 minutes.", "danger")
        return redirect(url_for("worker_dashboard"))
    if not worker.check_password((request.form.get("password") or "").strip()):
        _record_failure(key)   # changing where money goes needs the password again
        flash("That password is not right, so your payout account was not changed.", "danger")
        return redirect(url_for("worker_dashboard"))
    _clear_failures(key)

    network = (request.form.get("network") or "").upper()
    number = _local_phone(request.form.get("number") or worker.phone)
    name = _clean(request.form.get("account_name"), 100) or worker.name
    if network not in MOMO_NETWORKS:
        flash("Please choose your mobile money network.", "danger")
        return redirect(url_for("worker_dashboard"))
    sandbox_number = momo.is_sandbox() and 8 <= len(number) <= 15 and number.isdigit()
    if not (re.fullmatch(r"0\d{9}", number) or sandbox_number):
        flash("Enter a 10-digit mobile money number, for example 0241234567.", "danger")
        return redirect(url_for("worker_dashboard"))

    code = None
    if network == "MTN" and momo.disbursement_configured():
        # MTN wallets are paid directly through MoMo, so no Paystack record is needed.
        if momo.account_active(number) is False:   # None = MTN could not say; we save and the first payout will tell
            flash("MTN says that number is not an active MoMo wallet. Please check it.", "danger")
            return redirect(url_for("worker_dashboard"))
    elif _paystack_secret():
        code, error = _create_momo_recipient(name, number, network)
        if not code:
            flash(error, "danger")
            return redirect(url_for("worker_dashboard"))
    else:
        flash(f"Payouts to {MOMO_NETWORKS[network]} are not available yet.", "danger")
        return redirect(url_for("worker_dashboard"))

    worker.payout_network, worker.payout_number, worker.payout_name = network, number, name
    worker.paystack_recipient_code = code
    db.session.commit()
    flash("Payout account saved.", "success")
    _send_waiting_payouts_for(worker.id)   # anything that was waiting for an account goes out now
    return redirect(url_for("worker_dashboard"))


@app.route("/internal/process-payouts", methods=["GET", "POST"])
def process_payouts():
    """Called every ~10 minutes by a cron service. Retries payouts waiting for funds and checks
    transfers Paystack never confirmed. Needs CRON_SECRET; without it this route does not exist."""
    secret = os.environ.get("CRON_SECRET")
    supplied = request.headers.get("X-Cron-Secret") or request.args.get("key") or ""
    if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
        abort(404)
    return jsonify(_run_payout_cycle())


@app.route("/admin/payouts")
@admin_required
def admin_payouts():
    rows = (WorkerPayout.query.options(joinedload(WorkerPayout.worker))
            .filter(WorkerPayout.status.in_(("queued", "processing", "failed")))
            .order_by(WorkerPayout.id.desc()).limit(100).all())
    balances = {}   # how much is in each MTN wallet right now (payouts stop when the disbursement wallet is empty)
    for product in ("collection", "disbursement"):
        if momo.configured(product):
            balances[product] = momo.balance(product)
    return _no_store(make_response(render_template(
        "admin_payouts.html", payouts=rows, max_attempts=PAYOUT_MAX_ATTEMPTS, balances=balances,
        momo_sandbox=momo.is_sandbox())))


@app.route("/admin/payouts/<int:payout_id>/retry", methods=["POST"])
@admin_required
def admin_payout_retry(payout_id):
    payout = WorkerPayout.query.filter_by(id=payout_id).with_for_update().first_or_404()
    if payout.status not in ("failed", "queued"):
        flash("Only failed or waiting payouts can be retried.", "info")
        return redirect(url_for("admin_payouts"))
    payout.status = "queued"
    payout.attempts = 0
    payout.released_at = datetime.utcnow()   # a fresh 7-day window
    _mirror_payout_status(payout)
    db.session.commit()
    logger.info("Admin %s retried payout %s", current_user.id, payout_id)
    flash(f"Payout #{payout_id} is now: {_send_payout(payout_id)}.", "info")
    return redirect(url_for("admin_payouts"))


@app.route("/admin/payouts/<int:payout_id>/check", methods=["POST"])
@admin_required
def admin_payout_check(payout_id):
    _reconcile_payout(payout_id)
    flash("Checked with Paystack.", "info")
    return redirect(url_for("admin_payouts"))


# ---------------------------------------------------------------------------
# Rewards: credits, referrals and loyalty
# ---------------------------------------------------------------------------
_REF_N = 36 ** 6
_REF_M = 1000003                      # coprime with 36**6, so codes never collide
_REF_INV = pow(_REF_M, -1, _REF_N)
_B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _rewards_on():
    return REWARDS_ENABLED and COMMISSION_RATE > 0   # with no commission there is nothing to fund discounts from


def _referral_code(customer_id):
    """A short, unique, non-sequential invite code for a customer (no database column needed)."""
    n, out = (int(customer_id) * _REF_M) % _REF_N, ""
    for _ in range(6):
        n, digit = divmod(n, 36)
        out = _B36[digit] + out
    return out


def _customer_id_from_code(code):
    code = (code or "").strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{6}", code):
        return None
    return (int(code, 36) * _REF_INV) % _REF_N or None


def _credit_balance(customer_id):
    """Credit this customer can use right now. Spending uses the oldest credit first; expired credit is gone."""
    now = datetime.utcnow()
    spent, positives = 0.0, []
    for entry in CreditEntry.query.filter_by(customer_id=customer_id).order_by(CreditEntry.id).all():
        if entry.status == "void":
            continue
        if entry.amount < 0:   # a spend counts once reserved (briefly) or applied
            fresh = entry.created_at is not None and now - entry.created_at < timedelta(hours=RESERVATION_HOURS)
            if entry.status == "applied" or (entry.status == "reserved" and fresh):
                spent += -entry.amount
        else:
            positives.append(entry)
    available = 0.0
    for entry in positives:
        used = min(entry.amount, spent)
        spent -= used
        left = entry.amount - used
        if left > 0 and (entry.expires_at is None or entry.expires_at > now):
            available += left
    return round(available, 2)


def _credit_for_payment(booking, customer_id, amount_due):
    """How much credit may be used on this payment. Never more than the share of OUR commission on this job
    that we allow, and the customer always pays some cash."""
    if not _rewards_on():
        return 0.0
    available = _credit_balance(customer_id)
    if available <= 0:
        return 0.0
    cap = round((booking.total_amount or 0) * COMMISSION_RATE * CREDIT_COMMISSION_SHARE, 2) - (booking.credit_applied or 0)
    return round(max(min(available, cap, amount_due - MIN_CASH_GHS), 0.0), 2)


def _grant_credit(customer_id, amount, kind, ref, note="", booking_id=None):
    """Add credit, once per (customer, kind, ref). The caller commits. Returns the entry or None."""
    amount = round(amount, 2)
    if amount <= 0 or not _rewards_on():
        return None
    if CreditEntry.query.filter_by(customer_id=customer_id, kind=kind, ref=ref).first() is not None:
        return None
    now = datetime.utcnow()
    entry = CreditEntry(customer_id=customer_id, amount=amount, kind=kind, status="active", booking_id=booking_id,
                        ref=ref, note=note[:200], created_at=now, expires_at=now + timedelta(days=CREDIT_EXPIRY_DAYS))
    db.session.add(entry)
    return entry


def _reserve_credit(customer_id, credit, booking_id, reference):
    if credit > 0:
        db.session.add(CreditEntry(customer_id=customer_id, amount=-credit, kind="spend", status="reserved",
                                   booking_id=booking_id, ref=reference, note=f"Used on booking #{booking_id}",
                                   created_at=datetime.utcnow()))


def _release_credit(reference):
    """Give back credit that was held for a payment that did not go through."""
    CreditEntry.query.filter_by(ref=reference, kind="spend", status="reserved").update(
        {"status": "void"}, synchronize_session=False)


def _attach_referral(role, user):
    """Called right after a new account is created: remember who invited them (if anyone)."""
    code = session.pop("ref", None)
    if not code or not _rewards_on():
        return
    referrer_id = _customer_id_from_code(code)
    referrer = db.session.get(Customer, referrer_id) if referrer_id else None
    if referrer is None:
        return
    same_phone = bool(user.phone) and _norm_phone(user.phone) == _norm_phone(referrer.phone)
    same_email = bool(user.email) and bool(referrer.email) and user.email.lower() == referrer.email.lower()
    if same_phone or same_email:   # inviting yourself with a second account
        return
    try:
        db.session.add(Referral(referrer_id=referrer.id, referred_role=role, referred_id=user.id, status="pending"))
        if role == "customer":
            _grant_credit(user.id, REFERRED_REWARD_GHS, "welcome", f"welcome-{user.id}", "Welcome gift from a friend's invite")
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not record referral for %s %s", role, user.id)


def _reward_referrer(referral, booking):
    now = datetime.utcnow()
    recent = Referral.query.filter(Referral.referrer_id == referral.referrer_id, Referral.status == "rewarded",
                                   Referral.rewarded_at > now - timedelta(days=30)).count()
    if recent >= REFERRAL_MONTHLY_CAP:
        referral.status, referral.note = "blocked", "monthly limit reached"
        return
    if _grant_credit(referral.referrer_id, REFERRER_REWARD_GHS, "referral_reward", f"referral-{referral.id}",
                     "A friend you invited completed a job", booking.id) is not None:
        db.session.add(Notification(customer_id=referral.referrer_id, is_read=False,
                                    message=f"You earned GHS {REFERRER_REWARD_GHS:.2f} credit: someone you invited completed a job."))
    referral.status, referral.rewarded_at = "rewarded", now


def _award_after_confirmation(booking, customer):
    """A job was paid and confirmed: loyalty credit for the customer, and the referral reward if it was
    the invited person's (or invited worker's) first job. The caller commits."""
    if not _rewards_on():
        return
    total = booking.total_amount or 0
    _grant_credit(customer.id, total * LOYALTY_RATE, "loyalty", f"booking-{booking.id}", f"Thanks for booking #{booking.id}", booking.id)
    if total < REFERRAL_MIN_JOB_GHS:
        return
    for role, referred_id in (("customer", customer.id), ("worker", booking.worker_id)):
        referral = Referral.query.filter_by(referred_role=role, referred_id=referred_id, status="pending").first()
        if referral is not None:
            _reward_referrer(referral, booking)


@app.before_request
def capture_referral_code():
    """Remember an invite code from ?ref=CODE until the person signs up."""
    code = request.args.get("ref")
    if code and request.method == "GET" and "customer_id" not in session and not current_user.is_authenticated:
        code = code.strip().upper()
        if re.fullmatch(r"[0-9A-Z]{6}", code):
            session["ref"] = code


@app.context_processor
def inject_feature_flags():
    return {"rewards_on": _rewards_on(), "proof_required": REQUIRE_PROOF_PHOTOS,
            "commission_pct": f"{COMMISSION_RATE * 100:g}", "credit_expiry_days": CREDIT_EXPIRY_DAYS,
            "referrer_reward": REFERRER_REWARD_GHS,
            "referred_reward": REFERRED_REWARD_GHS}


@app.route("/rewards")
@customer_required
def rewards():
    customer = g.customer
    if not _rewards_on():
        flash("Rewards are not switched on yet.", "info")
        return redirect(url_for("customer_dashboard"))
    code = _referral_code(customer.id)
    entries = (CreditEntry.query.filter_by(customer_id=customer.id).order_by(CreditEntry.id.desc()).limit(20).all())
    return render_template(
        "rewards.html", balance=_credit_balance(customer.id), code=code,
        link=url_for("join_choice", ref=code, _external=True), entries=entries,
        invited=Referral.query.filter_by(referrer_id=customer.id).count(),
        rewarded=Referral.query.filter_by(referrer_id=customer.id, status="rewarded").count(),
        loyalty_pct=f"{LOYALTY_RATE * 100:g}", expiry_days=CREDIT_EXPIRY_DAYS,
        share_pct=f"{CREDIT_COMMISSION_SHARE * 100:g}")


# ---------------------------------------------------------------------------
# PWA / Android (Trusted Web Activity) support
# ---------------------------------------------------------------------------
@app.route("/manifest.json")
def manifest():
    """Web app manifest at a predictable root URL, with the correct MIME type.
    The file itself lives at static/manifest.json."""
    response = make_response(app.send_static_file("manifest.json"))
    response.headers["Content-Type"] = "application/manifest+json"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/.well-known/assetlinks.json")
def assetlinks():
    """Digital Asset Links. Without this, the Android app built from your AAB shows
    a browser address bar instead of opening full-screen. File: static/assetlinks.json"""
    response = make_response(app.send_static_file("assetlinks.json"))
    response.headers["Content-Type"] = "application/json"
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
# create_all() only creates MISSING tables (e.g. the new `payment` table). It
# does not alter existing ones; see schema_changes.sql, and consider Flask-Migrate.
with app.app_context():
    db.create_all()
