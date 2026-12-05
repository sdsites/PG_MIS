from app.pg_geography import pg_villages
from services.audit_engine import AuditLogger
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, current_app, jsonify, send_file, abort, g
from bson import ObjectId
from datetime import datetime,timedelta,timezone
import jwt
import os
import secrets
import hmac
from werkzeug.utils import secure_filename
from ..utils import verify_password, hash_password, json_safe
from ..rbac import login_required, roles_required
from ..rbac import permissions_required
from ..permissions import P_NOTIFICATIONS_VIEW
from ..services.activity_log import record_event, record_failed_login
from ..constants import ROLES


auth_bp = Blueprint("auth", __name__, template_folder="../templates")

from .public_support import register_public_support, handle_web_login_support
register_public_support(auth_bp)

CADRE_TYPE_OPTIONS = [
    "Pashu Sakhi",
    "Matshya Sakhi",
    "Krishi Sakhi",
    "MBK",
]

# ------------------------------------------------------------
# Auth helpers
# ------------------------------------------------------------

def _to_object_id(value):
    """Safely convert a value to ObjectId."""
    try:
        if value and ObjectId.is_valid(str(value)):
            return ObjectId(str(value))
    except Exception:
        pass
    return None


def _as_str(value):
    """Safely serialize ObjectId/None/session values."""
    if value in (None, "", [], {}):
        return None
    try:
        return str(value)
    except Exception:
        return None


def _id_or_none(value):
    """Return ObjectId for valid ids, otherwise None."""
    return _to_object_id(value)


def _fetch_name_by_id(db, collection_name, value, name_fields=None):
    """Fetch display name from a Mongo collection by ObjectId/string id."""
    name_fields = name_fields or ["name", "pg_name", "full_name", "username"]
    oid = _to_object_id(value)
    doc = None

    if oid:
        doc = getattr(db, collection_name).find_one({"_id": oid})

    if not doc and value:
        doc = getattr(db, collection_name).find_one({"_id": str(value)})

    if not doc:
        return None

    for field in name_fields:
        if doc.get(field):
            return doc.get(field)

    return None


def _serialize_assigned_pg_ids(values):
    """Serialize assigned PG ids for session/JWT/mobile response."""
    return [str(x) for x in (values or []) if x]


def _active_status_ok(user):
    """Return whether user account is active enough to login."""
    status = (user.get("status") or "active").lower()
    return status == "active"


def _inactive_login_message(user):
    status = (user.get("status") or "active").lower()
    if status == "pending":
        return "Your account is pending block approval."
    if status == "rejected":
        return "Your account registration was rejected. Please contact your Block Admin."
    if status == "disabled":
        return "Your account is disabled. Please contact administrator."
    return "Your account is not active."


def _set_login_session(user):
    """Create web session for all roles including CLF_ADMIN."""
    session.clear()
    session["user_id"] = str(user["_id"])
    session["role"] = user.get("role")
    session["username"] = user.get("username")
    session["name"] = user.get("name") or user.get("full_name") or user.get("username")
    session["cadre_name"] = user.get("name") or user.get("full_name") or user.get("username")
    session["state_id"] = json_safe(user.get("state_id"))
    session["district_id"] = json_safe(user.get("district_id"))
    session["block_id"] = json_safe(user.get("block_id"))
    session["clf_id"] = json_safe(user.get("clf_id"))
    session["pg_id"] = json_safe(user.get("pg_id"))
    session["validator_level"] = user.get("validator_level")
    session["assigned_pg_ids"] = _serialize_assigned_pg_ids(user.get("assigned_pg_ids"))


def _safe_record_activity(db, **kwargs):
    """Audit failures are reported to server logs without duplicating writes."""
    try:
        return record_event(db, **kwargs)
    except Exception:
        current_app.logger.exception("Security/activity audit write failed")
        return None


def _safe_failed_login(db, user):
    try:
        record_failed_login(db, user)
    except Exception:
        current_app.logger.exception("Failed-login security audit write failed")


def _jwt_payload_for_user(user):
    """Build mobile JWT payload for all roles including CLF_ADMIN."""
    return {
        "user_id": str(user["_id"]),
        "role": user.get("role"),
        "state_id": _as_str(user.get("state_id")),
        "district_id": _as_str(user.get("district_id")),
        "block_id": _as_str(user.get("block_id")),
        "clf_id": _as_str(user.get("clf_id")),
        "pg_id": _as_str(user.get("pg_id")),
        "validator_level": user.get("validator_level"),
        "assigned_pg_ids": _serialize_assigned_pg_ids(user.get("assigned_pg_ids")),
        "exp": datetime.utcnow() + timedelta(hours=24),
    }


def _login_response_user(db, user):
    """Build mobile login user payload with PG/CLF names."""
    pg_name = _fetch_name_by_id(db, "pgs", user.get("pg_id"), ["name", "pg_name"])
    clf_name = _fetch_name_by_id(db, "clfs", user.get("clf_id"), ["name", "clf_name"])

    return {
        "id": str(user["_id"]),
        "username": user.get("username"),
        "name": user.get("name") or user.get("full_name") or user.get("username"),
        "full_name": user.get("full_name") or user.get("name") or "",
        "role": user.get("role"),
        "state_id": _as_str(user.get("state_id")),
        "district_id": _as_str(user.get("district_id")),
        "block_id": _as_str(user.get("block_id")),
        "clf_id": _as_str(user.get("clf_id")),
        "clf_name": clf_name,
        "pg_id": _as_str(user.get("pg_id")),
        "pg_name": pg_name,
        "validator_level": user.get("validator_level"),
        "assigned_pg_ids": _serialize_assigned_pg_ids(user.get("assigned_pg_ids")),
        "status": user.get("status") or "active",
    }


def _redirect_after_login(role):
    """Central web redirect rules."""
    if role in ["SUPER_ADMIN", "ADMIN"]:
        return redirect(url_for("reports.state_dashboard"))

    if role == "CLF_ADMIN":
        return redirect(url_for("clf.dashboard"))

    if role in ["DISTRICT_ADMIN", "BLOCK_ADMIN", "CLF_MANAGER"]:
        return redirect(url_for("reports.hierarchy_dashboard"))

    if role == "CADRE_CC":
        return redirect(url_for("reports.cadre_dashboard"))

    if role == "PG_DATA_ENTRY":
        return redirect(url_for("pg.pg_home"))

    return redirect(url_for("reports.hierarchy_dashboard"))

# ------------------------------------------------------------
# Public Login Pages
# ------------------------------------------------------------

@auth_bp.route("/about-us", methods=["GET"])
def about_us():
    """Public introduction to PG MIS; no sign-in required."""
    return render_template("about_us.html")


@auth_bp.route("/privacy-policy", methods=["GET"])
def privacy_policy():
    return render_template("privacy_policy.html")


@auth_bp.route("/login-support", methods=["GET", "POST"])
def login_support():
    return handle_web_login_support()
    

@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    db = current_app.mongo_db

    # ==========================================================
    # MOBILE LOGIN (JSON request → Returns JWT)
    # ==========================================================
    if request.method == "POST" and request.content_type and "application/json" in request.content_type:
        data = request.get_json(silent=True) or {}

        username = data.get("username", "").strip()
        password = data.get("password", "")

        if not username or not password:
            return jsonify({"error": "Username and password required"}), 400

        user = db.users.find_one({"username": username})

        if not user or not verify_password(password, user.get("password_hash", "")):
            _safe_failed_login(db, user)
            return jsonify({"error": "Invalid username or password"}), 401

        if not _active_status_ok(user):
            return jsonify({"error": _inactive_login_message(user)}), 403

        db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {"last_login": datetime.utcnow()}}
        )

        _safe_record_activity(db, action="login_success", title="Signed in via mobile/API",
                              category="authentication", severity="normal", actor=user)
        payload = _jwt_payload_for_user(user)

        token = jwt.encode(
            payload,
            current_app.config["JWT_SECRET_KEY"],
            algorithm="HS256",
        )

        return jsonify({
            "message": "Login successful",
            "token": token,
            "user": _login_response_user(db, user),
        }), 200

    # ==========================================================
    # WEB LOGIN (Form submit → Creates Session)
    # ==========================================================
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        user = db.users.find_one({"username": username})

        if not user or not verify_password(password, user.get("password_hash", "")):
            _safe_failed_login(db, user)
            flash("Invalid username or password.", "danger")
            return render_template("login.html")

        if not _active_status_ok(user):
            flash(_inactive_login_message(user), "danger")
            return render_template("login.html")

        _set_login_session(user)

        db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {"last_login": datetime.utcnow()}}
        )

        _safe_record_activity(db, action="login_success", title="Signed in to PG MIS",
                              category="authentication", severity="normal", actor=user)
        flash("Logged in successfully.", "success")
        return _redirect_after_login(user.get("role"))

    # ==========================================================
    # GET REQUEST → Render login page (Web only)
    # ==========================================================
    return render_template("login.html")


@auth_bp.route("/logout")
@login_required
def logout():
    _safe_record_activity(current_app.mongo_db, action="logout", title="Signed out of PG MIS",
                          category="authentication", severity="normal")
    session.clear()
    flash("Logged out.", "info")
    return redirect(url_for("auth.login"))


def _project_root():
    return os.path.dirname(current_app.root_path)


def _resolved_upload_root():
    upload_root = current_app.config.get("UPLOAD_FOLDER", "uploads") or "uploads"
    if os.path.isabs(upload_root):
        return os.path.normpath(upload_root)
    return os.path.normpath(os.path.join(_project_root(), upload_root))


def _save_cadre_file(file_storage, subdir="cadre_docs"):
    if not file_storage or not getattr(file_storage, "filename", ""):
        return None

    folder = os.path.join(_resolved_upload_root(), subdir)
    os.makedirs(folder, exist_ok=True)

    original = secure_filename(file_storage.filename)
    final_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_{original}"
    abs_path = os.path.join(folder, final_name)
    file_storage.save(abs_path)

    # Store a stable relative path in Mongo so the app can move across machines.
    return os.path.join("uploads", subdir, final_name).replace("\\", "/")


def _resolve_cadre_document_path(stored_path, subdir="cadre_docs"):
    if not stored_path:
        return None

    project_root = _project_root()
    app_root = current_app.root_path
    upload_root = _resolved_upload_root()
    normalized = str(stored_path).replace("\\", "/").strip()

    candidates = []

    if os.path.isabs(stored_path):
        candidates.append(os.path.normpath(stored_path))
        parts = normalized.lower().split("/uploads/", 1)
        if len(parts) == 2:
            tail = parts[1]
            candidates.append(os.path.normpath(os.path.join(upload_root, tail)))
            candidates.append(os.path.normpath(os.path.join(app_root, "uploads", tail)))
    else:
        candidates.append(os.path.normpath(os.path.join(project_root, normalized)))
        candidates.append(os.path.normpath(os.path.join(app_root, normalized)))
        if normalized.startswith("uploads/"):
            tail = normalized[len("uploads/"):]
            candidates.append(os.path.normpath(os.path.join(upload_root, tail)))
            candidates.append(os.path.normpath(os.path.join(app_root, "uploads", tail)))

    basename = os.path.basename(normalized)
    if basename:
        candidates.append(os.path.normpath(os.path.join(upload_root, subdir, basename)))
        candidates.append(os.path.normpath(os.path.join(app_root, "uploads", subdir, basename)))
        candidates.append(os.path.normpath(os.path.join(project_root, "uploads", subdir, basename)))

    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if os.path.exists(candidate):
            return candidate

    return None


def _serialize_profile_from_form(form, files=None, keep_existing_aadhaar=None):
    files = files or {}
    profile = {
        "full_name": (form.get("full_name") or "").strip(),
        "email": (form.get("email") or "").strip(),
        "phone": (form.get("phone") or "").strip(),
        "bank_name": (form.get("bank_name") or "").strip(),
        "account_number": (form.get("account_number") or "").strip(),
        "account_name": (form.get("account_name") or "").strip(),
        "ifsc_code": (form.get("ifsc_code") or "").strip(),
        "branch_name": (form.get("branch_name") or "").strip(),
    }
    aadhaar_path = _save_cadre_file(files.get("aadhaar_card")) if files else None
    if aadhaar_path:
        profile["aadhaar_card"] = aadhaar_path
    elif keep_existing_aadhaar:
        profile["aadhaar_card"] = keep_existing_aadhaar
    return profile


def _profile_summary_doc(profile):
    profile = profile or {}
    return {
        "full_name": profile.get("full_name", ""),
        "email": profile.get("email", ""),
        "phone": profile.get("phone", ""),
        "bank_name": profile.get("bank_name", ""),
        "account_number": profile.get("account_number", ""),
        "account_name": profile.get("account_name", ""),
        "ifsc_code": profile.get("ifsc_code", ""),
        "branch_name": profile.get("branch_name", ""),
        "aadhaar_card": profile.get("aadhaar_card"),
    }


def _seed_current_profile_fields(user_doc):
    return {
        "full_name": user_doc.get("full_name", ""),
        "email": user_doc.get("email", ""),
        "phone": user_doc.get("phone", ""),
        "bank_name": user_doc.get("bank_name", ""),
        "account_number": user_doc.get("account_number", ""),
        "account_name": user_doc.get("account_name", ""),
        "ifsc_code": user_doc.get("ifsc_code", ""),
        "branch_name": user_doc.get("branch_name", ""),
        "aadhaar_card": user_doc.get("aadhaar_card"),
    }


def _cadre_form_payload(db, form, files=None, block_id=None, self_registration=False):
    files = files or {}
    selected_block_id = block_id or (form.get("block_id") or "").strip()
    if not selected_block_id or not ObjectId.is_valid(selected_block_id):
        raise ValueError("Please select a valid block.")

    upstream = _resolve_upstream_ids(db, block_id=selected_block_id)

    pg_ids = form.getlist("assigned_pg_ids")
    assigned_oids = []
    for pg_id in pg_ids:
        if not ObjectId.is_valid(pg_id):
            continue

        pg_doc = db.pgs.find_one({"_id": ObjectId(pg_id)}, {"block_id": 1})
        if not pg_doc or str(pg_doc.get("block_id")) != str(selected_block_id):
            raise ValueError("Cadre can only be assigned PGs from the selected block.")

        assigned_oids.append(ObjectId(pg_id))

    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    full_name = (form.get("full_name") or "").strip()
    phone = (form.get("phone") or "").strip()
    email = (form.get("email") or "").strip()

    cadre_type = (form.get("cadre_type") or "").strip()

    if not username:
        raise ValueError("Username is required.")

    if not password:
        raise ValueError("Password is required.")

    if not full_name:
        raise ValueError("Cadre name is required.")

    if cadre_type not in CADRE_TYPE_OPTIONS:
        raise ValueError("Please select a valid Type of Community Cadre.")

    aadhaar_path = _save_cadre_file(files.get("aadhaar_card")) if files else None

    data = {
        "username": username,
        "password": password,
        "role": "CADRE_CC",

        "state_id": upstream["state_id"],
        "district_id": upstream["district_id"],
        "block_id": upstream["block_id"],

        "full_name": full_name,
        "email": email,
        "phone": phone,

        # New field: Type of Community Cadre
        "cadre_type": cadre_type,

        "aadhaar_card": aadhaar_path,

        "bank_name": (form.get("bank_name") or "").strip(),
        "account_number": (form.get("account_number") or "").strip(),
        "account_name": (form.get("account_name") or "").strip(),
        "ifsc_code": (form.get("ifsc_code") or "").strip(),
        "branch_name": (form.get("branch_name") or "").strip(),

        "assigned_pg_ids": assigned_oids,
        "pg_id": assigned_oids[0] if assigned_oids else None,

        "status": "pending" if self_registration else "active",
        "is_self_registered": bool(self_registration),

        "approved_at": None,
        "approved_by": None,
    }

    return data


def _create_user(data, creator_role):
    db = current_app.mongo_db
    username = data["username"]
    if db.users.find_one({"username": username}):
        raise ValueError("Username already exists.")

    user_doc = {
        "username": username,
        "password_hash": hash_password(data["password"]),
        "role": data["role"],
        "state_id": data.get("state_id"),
        "district_id": data.get("district_id"),
        "block_id": data.get("block_id"),
        "clf_id": data.get("clf_id"),
        "pg_id": data.get("pg_id"),
        "validator_level": data.get("validator_level"),
        "full_name": data.get("full_name") or data.get("name"),
        "name": data.get("name") or data.get("full_name"),
        "email": data.get("email"),
        "phone": data.get("phone"),
        "cadre_type": data.get("cadre_type"),
        "aadhaar_card": data.get("aadhaar_card"),
        "bank_name": data.get("bank_name"),
        "account_number": data.get("account_number"),
        "account_name": data.get("account_name"),
        "ifsc_code": data.get("ifsc_code"),
        "branch_name": data.get("branch_name"),
        "assigned_pg_ids": data.get("assigned_pg_ids") or [],
        "status": data.get("status") or "active",
        "is_self_registered": bool(data.get("is_self_registered")),
        "approved_at": data.get("approved_at"),
        "approved_by": data.get("approved_by"),
        "profile_validation_status": data.get("profile_validation_status") or "approved",
        "profile_validation_reason": data.get("profile_validation_reason") or "",
        "profile_submitted_at": data.get("profile_submitted_at"),
        "profile_validated_at": data.get("profile_validated_at"),
        "profile_validated_by": data.get("profile_validated_by"),
        "pending_profile": data.get("pending_profile"),
        "created_at": datetime.utcnow(),
        "created_by": creator_role,
        "last_login": None,
    }
    result = db.users.insert_one(user_doc)
    _safe_record_activity(db, action="user_created", title="Created user account",
                          category="users", severity="important",
                          entity="users", entity_id=result.inserted_id,
                          detail="Role: " + str(data.get("role") or ""))


@auth_bp.route("/users/create/admin", methods=["GET", "POST"])
@roles_required("SUPER_ADMIN")
def create_state_admin():
    db = current_app.mongo_db
    states = list(db.states.find())
    if request.method == "POST":
        try:
            data = {
                "username": request.form["username"],
                "password": request.form["password"],
                "role": "ADMIN",
                "state_id": request.form["state_id"],
            }
            _create_user(data, "SUPER_ADMIN")
            flash("State admin created.", "success")
            return redirect(url_for("auth.create_state_admin"))
        except Exception as e:
            flash(str(e), "danger")
    return render_template("user_create_admin.html", states=states)


def _resolve_upstream_ids(db, *, district_id=None, block_id=None, clf_id=None, pg_id=None):
    """Given a child geo id, resolve upstream ids.

    We store upstream ids on users for fast scoping and simpler dashboard filters.
    """
    out = {"state_id": None, "district_id": None, "block_id": None, "clf_id": None, "pg_id": None}
    if pg_id:
        pg = db.pgs.find_one({"_id": ObjectId(pg_id)}, {"state_id": 1, "district_id": 1, "block_id": 1, "clf_id": 1})
        if pg:
            out.update({
                "state_id": pg.get("state_id"),
                "district_id": pg.get("district_id"),
                "block_id": pg.get("block_id"),
                "clf_id": pg.get("clf_id"),
                "pg_id": ObjectId(pg_id),
            })
            return out

    if clf_id:
        clf = db.clfs.find_one({"_id": ObjectId(clf_id)}, {"block_id": 1})
        if clf and clf.get("block_id"):
            out["clf_id"] = ObjectId(clf_id)
            block_id = str(clf["block_id"])

    if block_id:
        blk = db.blocks.find_one({"_id": ObjectId(block_id)}, {"district_id": 1})
        if blk and blk.get("district_id"):
            out["block_id"] = ObjectId(block_id)
            district_id = str(blk["district_id"])

    if district_id:
        dist = db.districts.find_one({"_id": ObjectId(district_id)}, {"state_id": 1})
        if dist and dist.get("state_id"):
            out["district_id"] = ObjectId(district_id)
            out["state_id"] = dist.get("state_id")

    return out


@auth_bp.route("/users/create/pg-member", methods=["GET", "POST"])
@roles_required("DISTRICT_ADMIN", "ADMIN", "SUPER_ADMIN")
def create_pg_member():
    """Create a PG login (PG_DATA_ENTRY) scoped to a PG.

    Requested: District Admin should be able to create PG logins.
    This keeps the existing PG_DATA_ENTRY workflow intact (PG user can update PG + members).
    """
    db = current_app.mongo_db
    role = session.get("role")

    # Scope PG list
    q = {}
    if role == "DISTRICT_ADMIN" and session.get("district_id"):
        q["district_id"] = ObjectId(session.get("district_id"))
    elif role == "ADMIN" and session.get("state_id"):
        q["state_id"] = ObjectId(session.get("state_id"))

    pgs = list(db.pgs.find(q).sort("name", 1))

    if request.method == "POST":
        try:
            pg_id = request.form["pg_id"]
            upstream = _resolve_upstream_ids(db, pg_id=pg_id)

            # Hard scope enforcement
            if role == "DISTRICT_ADMIN" and session.get("district_id") and str(upstream.get("district_id")) != str(session.get("district_id")):
                raise ValueError("You cannot create PG login outside your district.")
            if role == "ADMIN" and session.get("state_id") and str(upstream.get("state_id")) != str(session.get("state_id")):
                raise ValueError("You cannot create PG login outside your state.")

            data = {
                "username": request.form["username"].strip(),
                "password": request.form["password"],
                "role": "PG_DATA_ENTRY",
                "state_id": upstream["state_id"],
                "district_id": upstream["district_id"],
                "block_id": upstream["block_id"],
                "clf_id": upstream["clf_id"],
                "pg_id": upstream["pg_id"],
            }
            _create_user(data, role)
            flash("PG login created.", "success")
            return redirect(url_for("auth.create_pg_member"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_pg.html", pgs=pgs, title="Create PG Login")


@auth_bp.route("/users/create/district", methods=["GET", "POST"])
@roles_required("ADMIN")
def create_district_admin():
    """State Admin creates District Admin (flow: SUPER_ADMIN -> ADMIN -> DISTRICT_ADMIN)."""
    db = current_app.mongo_db
    # State admin is scoped to one state.
    state_id = session.get("state_id")
    districts_q = {"state_id": ObjectId(state_id)} if state_id else {}
    districts = list(db.districts.find(districts_q).sort("name", 1))

    if request.method == "POST":
        try:
            district_id = request.form["district_id"]
            upstream = _resolve_upstream_ids(db, district_id=district_id)
            data = {
                "username": request.form["username"].strip(),
                "password": request.form["password"],
                "role": "DISTRICT_ADMIN",
                "state_id": upstream["state_id"],
                "district_id": upstream["district_id"],
            }
            _create_user(data, "ADMIN")
            flash("District admin created.", "success")
            return redirect(url_for("auth.create_district_admin"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_district.html", districts=districts)


@auth_bp.route("/users/create/block", methods=["GET", "POST"])
@roles_required("DISTRICT_ADMIN")
def create_clf_admin():
    """District Admin creates Block Admin."""
    db = current_app.mongo_db
    district_id = session.get("district_id")
    blocks_q = {"district_id": ObjectId(district_id)} if district_id else {}
    blocks = list(db.blocks.find(blocks_q).sort("name", 1))

    if request.method == "POST":
        try:
            block_id = request.form["block_id"]
            upstream = _resolve_upstream_ids(db, block_id=block_id)
            data = {
                "username": request.form["username"].strip(),
                "password": request.form["password"],
                "role": "BLOCK_ADMIN",
                "state_id": upstream["state_id"],
                "district_id": upstream["district_id"],
                "block_id": upstream["block_id"],
            }
            _create_user(data, "DISTRICT_ADMIN")
            flash("Block admin created.", "success")
            return redirect(url_for("auth.create_clf_admin"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_block.html", blocks=blocks, title="Create Block Admin")


@auth_bp.route("/users/create/cadre", methods=["GET", "POST"])
@roles_required("BLOCK_ADMIN")
def create_cadre_cc():
    """Block Admin creates Cadre (CC) accounts and assigns PGs from the same block only."""
    db = current_app.mongo_db
    block_id = session.get("block_id")
    if not block_id:
        flash("Your account is not mapped to a block.", "danger")
        return redirect(url_for("reports.hierarchy_dashboard"))

    pgs = list(db.pgs.find({"block_id": ObjectId(block_id)}).sort("name", 1))

    if request.method == "POST":
        try:
            data = _cadre_form_payload(db, request.form, request.files, block_id=block_id, self_registration=False)
            _create_user(data, "BLOCK_ADMIN")
            flash("Cadre (CC) account created.", "success")
            return redirect(url_for("auth.manage_cadre_cc"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_cadre.html", pgs=pgs, title="Create Cadre (CC)", form_mode="create", pending_approval=False, blocks=[])


@auth_bp.route("/cadre/register", methods=["GET", "POST"])
def register_cadre_cc():
    db = current_app.mongo_db
    blocks = list(db.blocks.find().sort("name", 1))
    selected_block = request.form.get("block_id") if request.method == "POST" else request.args.get("block_id")
    pgs = []
    if selected_block and ObjectId.is_valid(selected_block):
        pgs = list(db.pgs.find({"block_id": ObjectId(selected_block)}).sort("name", 1))

    if request.method == "POST":
        try:
            data = _cadre_form_payload(db, request.form, request.files, self_registration=True)
            _create_user(data, "SELF_REGISTERED_CADRE")
            flash("Cadre registration submitted. Your Block Admin will approve it.", "success")
            return redirect(url_for("auth.login"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_cadre.html", pgs=pgs, title="Cadre (CC) Registration", form_mode="register", pending_approval=True, blocks=blocks, selected_block=selected_block)


# changes by atlanta
@auth_bp.route("/cadre/profile", methods=["GET", "POST"])
def cadre_profile():
    db = current_app.mongo_db

    def wants_json():
        accept = request.headers.get("Accept", "") or ""
        return (
            request.is_json
            or "application/json" in accept
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        )

    def auth_from_bearer():
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None, ("Missing token", 401)

        token = auth_header.split(" ", 1)[1].strip()
        if not token:
            return None, ("Missing token", 401)

        try:
            payload = jwt.decode(
                token,
                current_app.config["JWT_SECRET_KEY"],
                algorithms=["HS256"],
            )
            return payload, None
        except jwt.ExpiredSignatureError:
            return None, ("Token expired", 401)
        except jwt.InvalidTokenError:
            return None, ("Invalid token", 401)

    # ---------------------------------------------------------
    # MOBILE / API FLOW (JWT + JSON)
    # ---------------------------------------------------------
    if wants_json():
        payload, auth_error = auth_from_bearer()
        if auth_error:
            msg, code = auth_error
            return jsonify({"ok": False, "error": msg}), code

        if payload.get("role") != "CADRE_CC":
            return jsonify({"ok": False, "error": "Only CADRE_CC can access this endpoint"}), 403

        user_id = payload.get("user_id")
        if not user_id or not ObjectId.is_valid(user_id):
            return jsonify({"ok": False, "error": "Invalid user"}), 401

        user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC"})
        if not user:
            return jsonify({"ok": False, "error": "Cadre user not found"}), 404

        assigned_pg_ids = user.get("assigned_pg_ids") or []
        pgs = list(
            db.pgs.find(
                {"_id": {"$in": assigned_pg_ids}},
                {"name": 1, "pg_name": 1}
            ).sort("name", 1)
        ) if assigned_pg_ids else []

        pending_profile = user.get("pending_profile") or {}
        effective_profile = _seed_current_profile_fields(user)
        if pending_profile:
            effective_profile.update({k: v for k, v in pending_profile.items() if v not in (None, "")})

        profile_data = {
            "id": str(user["_id"]),
            "username": user.get("username", ""),
            "role": user.get("role", ""),
            "full_name": effective_profile.get("full_name", ""),
            "email": effective_profile.get("email", ""),
            "phone": effective_profile.get("phone", ""),
            "bank_name": effective_profile.get("bank_name", ""),
            "account_number": effective_profile.get("account_number", ""),
            "account_name": effective_profile.get("account_name", ""),
            "ifsc_code": effective_profile.get("ifsc_code", ""),
            "branch_name": effective_profile.get("branch_name", ""),
            "aadhaar_card": effective_profile.get("aadhaar_card"),
            "assigned_pg_ids": [str(x) for x in assigned_pg_ids],
            "assigned_pgs": [
                {
                    "_id": str(pg["_id"]),
                    "name": pg.get("name") or pg.get("pg_name") or "Unnamed PG",
                }
                for pg in pgs
            ],
            "status": user.get("status", "active"),
            "profile_status": user.get("profile_validation_status") or "approved",
            "profile_reason": user.get("profile_validation_reason") or "",
            "pending_profile": bool(user.get("pending_profile")),
        }

        if request.method == "GET":
            return jsonify({"ok": True, "profile": profile_data}), 200

        # POST multipart/json for mobile profile submission
        if request.content_type and "multipart/form-data" in request.content_type:
            incoming_form = request.form
            incoming_files = request.files
        else:
            json_body = request.get_json(silent=True) or {}
            incoming_form = json_body
            incoming_files = {}

        profile_payload = _serialize_profile_from_form(
            incoming_form,
            incoming_files,
            keep_existing_aadhaar=user.get("aadhaar_card"),
        )

        db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "pending_profile": _profile_summary_doc(profile_payload),
                "profile_validation_status": "pending",
                "profile_validation_reason": "",
                "profile_submitted_at": datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            }}
        )

        refreshed = db.users.find_one({"_id": user["_id"], "role": "CADRE_CC"})
        refreshed_pending = refreshed.get("pending_profile") or {}
        refreshed_effective = _seed_current_profile_fields(refreshed)
        if refreshed_pending:
            refreshed_effective.update({k: v for k, v in refreshed_pending.items() if v not in (None, "")})

        refreshed_pgs = list(
            db.pgs.find(
                {"_id": {"$in": refreshed.get("assigned_pg_ids") or []}},
                {"name": 1, "pg_name": 1}
            ).sort("name", 1)
        ) if refreshed.get("assigned_pg_ids") else []

        return jsonify({
            "ok": True,
            "message": "Profile submitted for approval",
            "profile": {
                "id": str(refreshed["_id"]),
                "username": refreshed.get("username", ""),
                "role": refreshed.get("role", ""),
                "full_name": refreshed_effective.get("full_name", ""),
                "email": refreshed_effective.get("email", ""),
                "phone": refreshed_effective.get("phone", ""),
                "bank_name": refreshed_effective.get("bank_name", ""),
                "account_number": refreshed_effective.get("account_number", ""),
                "account_name": refreshed_effective.get("account_name", ""),
                "ifsc_code": refreshed_effective.get("ifsc_code", ""),
                "branch_name": refreshed_effective.get("branch_name", ""),
                "aadhaar_card": refreshed_effective.get("aadhaar_card"),
                "assigned_pg_ids": [str(x) for x in (refreshed.get("assigned_pg_ids") or [])],
                "assigned_pgs": [
                    {
                        "_id": str(pg["_id"]),
                        "name": pg.get("name") or pg.get("pg_name") or "Unnamed PG",
                    }
                    for pg in refreshed_pgs
                ],
                "status": refreshed.get("status", "active"),
                "profile_status": refreshed.get("profile_validation_status") or "pending",
                "profile_reason": refreshed.get("profile_validation_reason") or "",
                "pending_profile": bool(refreshed.get("pending_profile")),
            }
        }), 200

    # ---------------------------------------------------------
    # WEB FLOW (existing behavior preserved)
    # ---------------------------------------------------------
    if "user_id" not in session:
        flash("Please log in first.", "warning")
        return redirect(url_for("auth.login"))

    if session.get("role") != "CADRE_CC":
        abort(403)

    user_id = session.get("user_id")
    if not user_id or not ObjectId.is_valid(user_id):
        abort(401)

    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC"})
    if not user:
        abort(404)

    assigned_pg_ids = user.get("assigned_pg_ids") or []
    pgs = list(db.pgs.find({"_id": {"$in": assigned_pg_ids}}).sort("name", 1)) if assigned_pg_ids else []

    if request.method == "POST":
        profile_payload = _serialize_profile_from_form(
            request.form,
            request.files,
            keep_existing_aadhaar=user.get("aadhaar_card"),
        )
        db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "pending_profile": _profile_summary_doc(profile_payload),
                "profile_validation_status": "pending",
                "profile_validation_reason": "",
                "profile_submitted_at": datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            }}
        )
        flash("Your profile has been submitted to the Block Admin for validation.", "success")
        return redirect(url_for("auth.cadre_profile"))

    pending_profile = user.get("pending_profile") or {}
    user_view = dict(user)
    if pending_profile:
        user_view.update({k: v for k, v in pending_profile.items() if v not in (None, "")})

    return render_template(
        "user_create_cadre.html",
        pgs=pgs,
        title="Cadre Profile",
        form_mode="profile",
        pending_approval=False,
        blocks=[],
        user_doc=user_view,
        profile_status=user.get("profile_validation_status") or "approved",
        profile_reason=user.get("profile_validation_reason") or "",
        pending_profile=pending_profile,
    )


@auth_bp.route("/users/manage/cadre", methods=["GET"])
@roles_required("BLOCK_ADMIN")
def manage_cadre_cc():
    db = current_app.mongo_db
    block_id = session.get("block_id")
    cadres = list(db.users.find({"role": "CADRE_CC", "block_id": ObjectId(block_id)}).sort("created_at", -1)) if block_id else []
    pgs = list(db.pgs.find({"block_id": ObjectId(block_id)}).sort("name", 1)) if block_id else []
    pg_name_map = {str(pg["_id"]): (pg.get("name") or pg.get("pg_name") or "Unnamed PG") for pg in pgs}
    validations = [c for c in cadres if (c.get("profile_validation_status") == "pending" and c.get("pending_profile"))]
    return render_template("manage_cadre_cc.html", cadres=cadres, pgs=pgs, pg_name_map=pg_name_map, validations=validations)


@auth_bp.route("/users/manage/cadre/<user_id>/assign", methods=["POST"])
@roles_required("BLOCK_ADMIN")
def assign_cadre_pgs(user_id):
    db = current_app.mongo_db
    block_id = session.get("block_id")
    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC", "block_id": ObjectId(block_id)})
    if not user:
        flash("Cadre account not found in your block.", "danger")
        return redirect(url_for("auth.manage_cadre_cc"))

    assigned_oids = []
    for pg_id in request.form.getlist("assigned_pg_ids"):
        if not ObjectId.is_valid(pg_id):
            continue
        pg_doc = db.pgs.find_one({"_id": ObjectId(pg_id)}, {"block_id": 1})
        if pg_doc and str(pg_doc.get("block_id")) == str(block_id):
            assigned_oids.append(ObjectId(pg_id))

    db.users.update_one({"_id": user["_id"]}, {"$set": {"assigned_pg_ids": assigned_oids, "pg_id": assigned_oids[0] if assigned_oids else None, "updated_at": datetime.utcnow()}})
    flash("Assigned PG list updated for Cadre.", "success")
    return redirect(url_for("auth.manage_cadre_cc"))


@auth_bp.route("/users/manage/cadre/<user_id>/approve", methods=["POST"])
@roles_required("BLOCK_ADMIN")
def approve_cadre_cc(user_id):
    db = current_app.mongo_db
    block_id = session.get("block_id")
    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC", "block_id": ObjectId(block_id)})
    if not user:
        flash("Cadre account not found in your block.", "danger")
        return redirect(url_for("auth.manage_cadre_cc"))

    db.users.update_one({"_id": user["_id"]}, {"$set": {"status": "active", "approved_at": datetime.utcnow(), "approved_by": session.get("user_id")}})
    flash("Cadre account approved.", "success")
    return redirect(url_for("auth.manage_cadre_cc"))


@auth_bp.route("/users/manage/cadre/<user_id>/profile-approve", methods=["POST"])
@roles_required("BLOCK_ADMIN")
def approve_cadre_profile(user_id):
    db = current_app.mongo_db
    block_id = session.get("block_id")
    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC", "block_id": ObjectId(block_id)})
    if not user:
        flash("Cadre account not found in your block.", "danger")
        return redirect(url_for("auth.manage_cadre_cc"))
    pending_profile = user.get("pending_profile") or {}
    if not pending_profile:
        flash("No pending profile validation found for this Cadre.", "warning")
        return redirect(url_for("auth.manage_cadre_cc"))
    update_doc = _profile_summary_doc(pending_profile)
    update_doc.update({
        "pending_profile": None,
        "profile_validation_status": "approved",
        "profile_validation_reason": "",
        "profile_validated_at": datetime.utcnow(),
        "profile_validated_by": session.get("user_id"),
        "updated_at": datetime.utcnow(),
    })
    db.users.update_one({"_id": user["_id"]}, {"$set": update_doc})
    flash("Cadre profile approved.", "success")
    return redirect(url_for("auth.manage_cadre_cc"))


@auth_bp.route("/users/manage/cadre/<user_id>/profile-reject", methods=["POST"])
@roles_required("BLOCK_ADMIN")
def reject_cadre_profile(user_id):
    db = current_app.mongo_db
    block_id = session.get("block_id")
    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC", "block_id": ObjectId(block_id)})
    if not user:
        flash("Cadre account not found in your block.", "danger")
        return redirect(url_for("auth.manage_cadre_cc"))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("Please provide a rejection reason.", "danger")
        return redirect(url_for("auth.manage_cadre_cc"))
    db.users.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "pending_profile": None,
            "profile_validation_status": "rejected",
            "profile_validation_reason": reason,
            "profile_validated_at": datetime.utcnow(),
            "profile_validated_by": session.get("user_id"),
            "updated_at": datetime.utcnow(),
        }}
    )
    flash("Cadre profile validation rejected.", "warning")
    return redirect(url_for("auth.manage_cadre_cc"))


# changes by atlanta
@auth_bp.route("/cadre/document/<user_id>")
def view_cadre_document(user_id):
    db = current_app.mongo_db

    def wants_mobile_auth():
        auth_header = request.headers.get("Authorization", "")
        return auth_header.startswith("Bearer ")

    if not ObjectId.is_valid(user_id):
        return abort(404, description="Invalid user id")

    # ---------------------------------------------------------
    # MOBILE / JWT FLOW
    # ---------------------------------------------------------
    if wants_mobile_auth():
        auth_header = request.headers.get("Authorization", "")
        token = auth_header.split(" ", 1)[1].strip()

        try:
            payload = jwt.decode(
                token,
                current_app.config["JWT_SECRET_KEY"],
                algorithms=["HS256"],
            )
        except jwt.ExpiredSignatureError:
            return jsonify({"ok": False, "error": "Token expired"}), 401
        except jwt.InvalidTokenError:
            return jsonify({"ok": False, "error": "Invalid token"}), 401

        token_user_id = payload.get("user_id")
        token_role = payload.get("role")

        if not token_user_id:
            return jsonify({"ok": False, "error": "Invalid user"}), 401

        # Mobile security:
        # CADRE_CC can only view own document
        if token_role == "CADRE_CC" and str(token_user_id) != str(user_id):
            return jsonify({"ok": False, "error": "Forbidden"}), 403

        # Allow admin-type roles in mobile too if needed
        allowed_roles = {
            "CADRE_CC",
            "ADMIN",
            "SUPER_ADMIN",
            "BLOCK_ADMIN",
            "CLF_ADMIN",
        }
        if token_role not in allowed_roles:
            return jsonify({"ok": False, "error": "Forbidden"}), 403

    # ---------------------------------------------------------
    # WEB / SESSION FLOW
    # Keep old behavior unchanged
    # ---------------------------------------------------------
    else:
        if "user_id" not in session:
            return abort(401)

    user = db.users.find_one({"_id": ObjectId(user_id)})
    if not user:
        return abort(404, description="User not found")

    mode = (request.args.get("mode") or "").strip().lower()

    if mode == "pending":
        filename = (user.get("pending_profile") or {}).get("aadhaar_card")
    else:
        filename = user.get("aadhaar_card")

    if not filename:
        return abort(404, description="Document not uploaded")

    path = _resolve_cadre_document_path(filename)
    if not path:
        return abort(404, description="File not found")

    return send_file(path)


# changes by atlanta
@auth_bp.route("/cadre/assigned-pgs", methods=["GET"])
def mobile_cadre_assigned_pgs():
    """
    Mobile API:
    Returns assigned PGs for logged-in CADRE_CC user using JWT from Authorization header.
    """
    db = current_app.mongo_db

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return jsonify({"error": "Missing token"}), 401

    token = auth_header.split(" ", 1)[1].strip()
    if not token:
        return jsonify({"error": "Missing token"}), 401

    try:
        payload = jwt.decode(
            token,
            current_app.config["JWT_SECRET_KEY"],
            algorithms=["HS256"],
        )
    except jwt.ExpiredSignatureError:
        return jsonify({"error": "Token expired"}), 401
    except jwt.InvalidTokenError:
        return jsonify({"error": "Invalid token"}), 401

    if payload.get("role") != "CADRE_CC":
        return jsonify({"error": "Only CADRE_CC can access this endpoint"}), 403

    user_id = payload.get("user_id")
    if not user_id or not ObjectId.is_valid(user_id):
        return jsonify({"error": "Invalid user"}), 401

    user = db.users.find_one({"_id": ObjectId(user_id), "role": "CADRE_CC"})
    if not user:
        return jsonify({"error": "User not found"}), 404

    assigned_pg_ids = user.get("assigned_pg_ids") or []
    pgs = list(
        db.pgs.find(
            {"_id": {"$in": assigned_pg_ids}},
            {
                "name": 1,
                "pg_name": 1,
                "sector": 1,
                "Block": 1,
                "block_name": 1,
                "District": 1,
                "Village": 1, "villages": 1, "pg_code": 1,
            },
        ).sort("name", 1)
    ) if assigned_pg_ids else []

    out = []
    for pg in pgs:
        out.append({
            "_id": str(pg["_id"]),
            "name": pg.get("name") or pg.get("pg_name") or "Unnamed PG",
            "sector": pg.get("sector") or "",
            "Block": pg.get("Block") or pg.get("block_name") or "",
            "District": pg.get("District") or "",
            "Village": pg.get("Village") or "",
            "villages": pg_villages(pg),
            "pg_code": pg.get("pg_code") or "",
        })

    return jsonify({
        "assigned_pg_count": len(out),
        "pgs": out,
    }), 200


@auth_bp.route("/users/create/clf", methods=["GET", "POST"])
@roles_required("BLOCK_ADMIN")
def create_clf_manager():
    """
    Block Admin creates CLF Admin login.

    New workflow:
    - CLF_ADMIN is under Block Admin.
    - CLF is auto-mapped with the same district/block as the logged-in Block Admin.
    - CLF_ADMIN can later operate assigned PGs.
    - CLF_ADMIN cannot create PG master records.
    """
    db = current_app.mongo_db
    block_id = session.get("block_id")

    if not block_id or not ObjectId.is_valid(str(block_id)):
        flash("Your account is not mapped to a valid block.", "danger")
        return redirect(url_for("reports.hierarchy_dashboard"))

    block_oid = ObjectId(str(block_id))
    clfs = list(db.clfs.find({"block_id": block_oid}).sort("name", 1))

    if request.method == "POST":
        try:
            clf_id = request.form.get("clf_id", "").strip()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            full_name = (
                request.form.get("full_name")
                or request.form.get("name")
                or request.form.get("admin_name")
                or ""
            ).strip()

            if not clf_id or not ObjectId.is_valid(clf_id):
                raise ValueError("Please select a valid CLF.")

            if not username:
                raise ValueError("Username is required.")

            if not password:
                raise ValueError("Password is required.")

            if not full_name:
                raise ValueError("CLF Admin name is required.")

            clf_doc = db.clfs.find_one({"_id": ObjectId(clf_id), "block_id": block_oid})
            if not clf_doc:
                raise ValueError("Selected CLF does not belong to your block.")

            upstream = _resolve_upstream_ids(db, clf_id=clf_id)

            if str(upstream.get("block_id")) != str(block_oid):
                raise ValueError("You cannot create CLF Admin outside your block.")

            data = {
                "username": username,
                "password": password,
                "role": "CLF_ADMIN",
                "state_id": upstream["state_id"],
                "district_id": upstream["district_id"],
                "block_id": upstream["block_id"],
                "clf_id": upstream["clf_id"],
                "full_name": full_name,
                "name": full_name,
                "assigned_pg_ids": [],
                "status": "active",
                "profile_validation_status": "approved",
            }

            _create_user(data, "BLOCK_ADMIN")

            # Mark CLF as having a login/admin mapped.
            created_user = db.users.find_one({"username": username, "role": "CLF_ADMIN"})
            if created_user:
                db.clfs.update_one(
                    {"_id": ObjectId(clf_id)},
                    {"$set": {
                        "clf_admin_user_id": created_user["_id"],
                        "updated_at": datetime.utcnow(),
                        "updated_by": ObjectId(session.get("user_id")) if session.get("user_id") and ObjectId.is_valid(str(session.get("user_id"))) else session.get("user_id"),
                    }}
                )

            flash("CLF Admin created successfully.", "success")
            return redirect(url_for("auth.create_clf_manager"))

        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_clf.html", clfs=clfs, title="Create CLF Admin")


@auth_bp.route("/users/create/pg", methods=["GET", "POST"])
@roles_required("BLOCK_ADMIN", "DISTRICT_ADMIN", "ADMIN", "SUPER_ADMIN")
def create_pg_data_entry():
    """
    Create PG Data Entry user.

    CLF_ADMIN is intentionally not allowed here because CLF cannot create PG
    or create PG login in the new workflow. Block/Admin hierarchy keeps this control.
    """
    db = current_app.mongo_db
    role = session.get("role")

    q = {}

    if role == "BLOCK_ADMIN" and session.get("block_id"):
        q["block_id"] = ObjectId(session.get("block_id"))
    elif role == "DISTRICT_ADMIN" and session.get("district_id"):
        q["district_id"] = ObjectId(session.get("district_id"))
    elif role == "ADMIN" and session.get("state_id"):
        q["state_id"] = ObjectId(session.get("state_id"))

    pgs = list(db.pgs.find(q).sort("name", 1))

    if request.method == "POST":
        try:
            pg_id = request.form["pg_id"]

            if not ObjectId.is_valid(pg_id):
                raise ValueError("Invalid PG selected.")

            upstream = _resolve_upstream_ids(db, pg_id=pg_id)

            if role == "BLOCK_ADMIN" and session.get("block_id") and str(upstream.get("block_id")) != str(session.get("block_id")):
                raise ValueError("You cannot create PG login outside your block.")

            if role == "DISTRICT_ADMIN" and session.get("district_id") and str(upstream.get("district_id")) != str(session.get("district_id")):
                raise ValueError("You cannot create PG login outside your district.")

            if role == "ADMIN" and session.get("state_id") and str(upstream.get("state_id")) != str(session.get("state_id")):
                raise ValueError("You cannot create PG login outside your state.")

            data = {
                "username": request.form["username"].strip(),
                "password": request.form["password"],
                "role": "PG_DATA_ENTRY",
                "state_id": upstream["state_id"],
                "district_id": upstream["district_id"],
                "block_id": upstream["block_id"],
                "clf_id": upstream["clf_id"],
                "pg_id": upstream["pg_id"],
            }
            _create_user(data, role)
            flash("PG data entry user created.", "success")
            return redirect(url_for("auth.create_pg_data_entry"))
        except Exception as e:
            flash(str(e), "danger")

    return render_template("user_create_pg.html", pgs=pgs, title="Create PG Login")


# State Admin password management: deny access unless role AND state match.
# State IDs are stored as both strings and ObjectIds in existing PG MIS users.
_STATE_PASSWORD_MANAGED_ROLES = (
    "DISTRICT_ADMIN", "BLOCK_ADMIN", "CLF_ADMIN", "CLF_MANAGER",
    "PG_DATA_ENTRY", "CADRE_CC", "CRCTA", "ANS", "CRCITARD",
)


def _user_password_management_scope(db):
    """Return the DB filter the authenticated role is allowed to manage.

    SUPER_ADMIN keeps the existing all-user behavior. State Admin can manage
    only known subordinate roles within its own verified, nonempty state.
    The state must come from the persisted admin record, not a URL/form field.
    """
    role = getattr(g, "role", None) or session.get("role")
    if role == "SUPER_ADMIN":
        return {}
    if role != "ADMIN":
        abort(403)

    actor_id = _to_object_id(session.get("user_id"))
    if not actor_id:
        abort(403)
    actor = db.users.find_one({"_id": actor_id, "role": "ADMIN"}, {"state_id": 1})
    if not actor:
        abort(403)

    state_id = actor.get("state_id")
    if state_id in (None, "", [], {}):
        # Fail closed: an unassigned State Admin must not see global users.
        abort(403)

    state_values = [str(state_id)]
    state_oid = _to_object_id(state_id)
    if state_oid:
        state_values.append(state_oid)

    return {
        "state_id": {"$in": state_values},
        "role": {"$in": list(_STATE_PASSWORD_MANAGED_ROLES)},
    }


def _state_password_csrf_token():
    """Create a per-session CSRF token for State Admin password reset forms."""
    if session.get("role") in ("SUPER_ADMIN", "ADMIN"):
        if not session.get("_state_password_csrf"):
            session["_state_password_csrf"] = secrets.token_urlsafe(32)
        return session["_state_password_csrf"]
    return None


def _verify_state_password_csrf():
    if session.get("role") not in ("SUPER_ADMIN", "ADMIN"):
        return
    expected = session.get("_state_password_csrf")
    provided = request.form.get("csrf_token", "")
    if not (expected and provided and hmac.compare_digest(expected, provided)):
        abort(403)


# User management presentation helpers. No changes to authentication or write policies.
_USER_VIEW_FIELDS = {
    key: 1 for key in (
        "username", "role", "status", "last_login", "full_name", "name", "email", "phone",
        "state_id", "district_id", "block_id", "clf_id", "pg_id", "assigned_pg_ids",
        "created_at", "created_by", "password_reset_at", "password_reset_by",
    )
}
_USER_GEOGRAPHY = (
    ("state_id", "states", "State", ("name", "state_name", "State")),
    ("district_id", "districts", "District", ("name", "district_name", "District")),
    ("block_id", "blocks", "Block", ("name", "block_name", "Block")),
    ("clf_id", "clfs", "CLF", ("name", "clf_name", "CLF Name")),
    ("pg_id", "pgs", "Producer Group", ("name", "pg_name", "PG Name")),
)


def _user_role_label(value):
    from ..constants import ROLE_LABELS
    value = str(value or "")
    return ROLE_LABELS.get(value, value or "Unknown role")


def _user_display_date(value):
    if isinstance(value, datetime):
        ist = timezone(timedelta(hours=5, minutes=30))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(ist).strftime("%d %b %Y, %I:%M %p IST")
    return str(value) if value else "Not recorded"


def _user_ref_key(value):
    if not value:
        return ""
    oid = _to_object_id(value)
    return str(oid) if oid else str(value)


def _user_ref_values(values):
    if not isinstance(values, (list, tuple)):
        values = [values] if values else []
    return list(dict.fromkeys(_user_ref_key(v) for v in values if v))


def _user_ref_query_values(values):
    result = []
    for value in values:
        if value:
            result.append(str(value))
            oid = _to_object_id(value)
            if oid:
                result.append(oid)
    return list(dict.fromkeys(result))


def _user_management_rows(db, users, scope):
    """Resolve only references from already-authorized user records, in batches."""
    maps = {}
    for field, collection, label, name_fields in _USER_GEOGRAPHY:
        keys = {_user_ref_key(u.get(field)) for u in users if u.get(field)}
        if field == "pg_id":
            keys.update(k for u in users for k in _user_ref_values(u.get("assigned_pg_ids")))
        refs = _user_ref_query_values(keys)
        maps[field] = {}
        if refs:
            for doc in getattr(db, collection).find({"_id": {"$in": refs}}, {k: 1 for k in name_fields}):
                name = next((str(doc[k]) for k in name_fields if doc.get(k)), None)
                if name:
                    maps[field][_user_ref_key(doc["_id"])] = name

    # Older created_by values contain only the creator's role, not a user ID.
    # Resolve actual account references only when the creator is within the same scope.
    actor_keys = {_user_ref_key(u.get("created_by")) for u in users if _to_object_id(u.get("created_by"))}
    actor_refs = _user_ref_query_values(actor_keys)
    actors = {}
    if actor_refs:
        for doc in db.users.find({**scope, "_id": {"$in": actor_refs}}, {"username": 1, "full_name": 1, "name": 1, "role": 1}):
            name = doc.get("full_name") or doc.get("name") or doc.get("username") or "Administrator"
            actors[_user_ref_key(doc["_id"])] = str(name) + " (" + _user_role_label(doc.get("role")) + ")"

    rows = []
    for user in users:
        # Explicitly allowlist output. In particular, never expose a password hash.
        row = {k: user.get(k) for k in _USER_VIEW_FIELDS}
        row["_id"] = str(user["_id"])
        row["display_name"] = user.get("full_name") or user.get("name") or ""
        row["role_label"] = _user_role_label(user.get("role"))
        row["status"] = str(user.get("status") or "active").lower()
        row["status_label"] = row["status"].replace("_", " ").title()
        row["last_login_label"] = _user_display_date(user.get("last_login"))
        row["created_at_label"] = _user_display_date(user.get("created_at"))
        row["password_reset_label"] = _user_display_date(user.get("password_reset_at"))
        creator = user.get("created_by")
        if _to_object_id(creator):
            row["creator_label"] = actors.get(_user_ref_key(creator), "Administrator (name unavailable)")
        else:
            row["creator_label"] = _user_role_label(creator) if creator else "Not recorded"
        for field, _, label, _ in _USER_GEOGRAPHY:
            key = _user_ref_key(user.get(field))
            row[field] = key
            row[field + "_label"] = maps[field].get(key, label + " unavailable") if key else ""
        assigned = _user_ref_values(user.get("assigned_pg_ids"))
        row["assigned_pg_names"] = [maps["pg_id"].get(k, "Producer Group unavailable") for k in assigned]
        rows.append(row)
    return rows


def _user_management_page(rows, args):
    """Filter and paginate on the server; the browser receives only the current page."""
    total = len(rows)
    counts = {
        "total": total,
        "active": sum(u["status"] == "active" for u in rows),
        "disabled": sum(u["status"] == "disabled" for u in rows),
    }
    counts["other"] = total - counts["active"] - counts["disabled"]
    filters = {key: str(args.get(key, "")).strip()[:200] for key in ("q", "role", "state_id", "district_id", "block_id", "status")}
    options = {}
    for field in ("role", "state_id", "district_id", "block_id", "status"):
        label_field = field + "_label" if field != "role" else "role_label"
        # Dependent geography choices stay within the already authorized dataset.
        candidates = rows
        if field in ("district_id", "block_id") and filters["state_id"]:
            candidates = [u for u in candidates if u["state_id"] == filters["state_id"]]
        if field == "block_id" and filters["district_id"]:
            candidates = [u for u in candidates if u["district_id"] == filters["district_id"]]
        pairs = {str(u[field]): u[label_field] for u in candidates if u.get(field)}
        options[field] = sorted(pairs.items(), key=lambda item: (item[1].casefold(), item[0]))
        if filters[field] and filters[field] not in pairs:
            # Keep an invalid/stale filter visible and return no matches, never broaden scope.
            options[field].append((filters[field], "Unavailable selection"))

    terms = filters["q"].casefold().split()
    search_fields = ("username", "display_name", "role_label", "status_label", "email", "phone",
                     "state_id_label", "district_id_label", "block_id_label", "clf_id_label", "pg_id_label")
    matched = []
    for row in rows:
        if any(filters[k] and str(row.get(k) or "") != filters[k] for k in ("role", "state_id", "district_id", "block_id", "status")):
            continue
        haystack = " ".join(str(row.get(k) or "") for k in search_fields) + " " + " ".join(row["assigned_pg_names"])
        if all(term in haystack.casefold() for term in terms):
            matched.append(row)
    try:
        limit = int(args.get("per_page", 25))
    except (ValueError, TypeError):
        limit = 25
    if limit not in (10, 25, 50, 100):
        limit = 25
    total_filtered = len(matched)
    pages = max(1, (total_filtered + limit - 1) // limit)
    try:
        page = min(pages, max(1, int(args.get("page", 1))))
    except (ValueError, TypeError):
        page = 1
    start = (page - 1) * limit
    return {
        "users": matched[start:start + limit], "counts": counts, "filters": filters,
        "filter_options": options, "page": page, "pages": pages, "per_page": limit,
        "filtered_total": total_filtered, "first_row": start + 1 if total_filtered else 0,
        "last_row": min(start + limit, total_filtered),
    }


@auth_bp.route("/users/password-reset", methods=["GET", "POST"])
@roles_required("SUPER_ADMIN", "ADMIN")
def super_admin_password_reset():
    """Scoped user table; existing route and legacy Super Admin POST retained."""
    db = current_app.mongo_db
    scope = _user_password_management_scope(db)

    # The legacy direct POST was only built for Super Admin. State Admin
    # must use the scoped edit route with CSRF validation instead.
    if request.method == "POST" and session.get("role") == "ADMIN":
        abort(403)

    # Keep backward compatibility: if any old form still posts here, reset password safely.
    if request.method == "POST":
        _verify_state_password_csrf()
        try:
            user_id = request.form.get("user_id")
            new_password = request.form.get("new_password", "")

            if not user_id:
                raise ValueError("Missing user_id.")
            if not ObjectId.is_valid(user_id):
                raise ValueError("Invalid user_id.")
            if not new_password or len(new_password) < 6:
                raise ValueError("Password must be at least 6 characters.")

            res = db.users.update_one(
                {"_id": ObjectId(user_id)},
                {"$set": {
                    "password_hash": hash_password(new_password),
                    "password_reset_at": datetime.utcnow(),
                    "password_reset_by": ObjectId(session.get("user_id")) if session.get("user_id") else None,
                    "updated_at": datetime.utcnow(),
                }}
            )

            if res.matched_count == 0:
                raise ValueError("User not found.")

            _safe_record_activity(db, action="password_reset", title="Reset user password",
                                  category="security", severity="critical", entity="users", entity_id=user_id)
            flash("Password reset successfully.", "success")
            return redirect(url_for("auth.super_admin_password_reset", user_id=user_id))

        except Exception as e:
            flash(str(e), "danger")
            return redirect(url_for("auth.super_admin_password_reset"))

    

    # Preserve old direct user links while moving the details to the existing edit page.
    selected_id = request.args.get("user_id")
    if selected_id and ObjectId.is_valid(selected_id):
        return redirect(url_for("auth.super_admin_user_edit", user_id=selected_id))

    users = list(db.users.find(scope, _USER_VIEW_FIELDS).sort([("role", 1), ("username", 1), ("_id", 1)]))
    rows = _user_management_rows(db, users, scope)
    return render_template("user_reset_password.html", **_user_management_page(rows, request.args))


@auth_bp.route("/users/password-reset/<user_id>/edit", methods=["GET", "POST"])
@roles_required("SUPER_ADMIN", "ADMIN")
def super_admin_user_edit(user_id):
    """
    SUPER_ADMIN user edit page.

    Functional now:
    - Reset password
    - Enable/disable user status

    Placeholder now:
    - Activity log section
    """
    db = current_app.mongo_db
    scope = _user_password_management_scope(db)
    is_state_admin = session.get("role") == "ADMIN"

    if not user_id or not ObjectId.is_valid(user_id):
        flash("Invalid user.", "danger")
        return redirect(url_for("auth.super_admin_password_reset"))

    user_obj_id = ObjectId(user_id)
    user = db.users.find_one(
        {"_id": user_obj_id, **scope},
        {**_USER_VIEW_FIELDS, "password_hash": 1}
    )

    if not user:
        if is_state_admin:
            abort(403)  # No target details leaked for unauthorized user IDs.
        flash("User not found.", "danger")
        return redirect(url_for("auth.super_admin_password_reset"))

    if request.method == "POST":
        # Check authorization BEFORE the exception-handler that flashes errors.
        _verify_state_password_csrf()
        if is_state_admin and request.form.get("action") != "reset_password":
            abort(403)  # State Admin cannot enable or disable user accounts.

        try:
            action = (request.form.get("action") or "").strip()

            if action == "reset_password":
                new_password = request.form.get("new_password", "")
                confirm_password = request.form.get("confirm_password", "")

                if not new_password or len(new_password) < 6:
                    raise ValueError("Password must be at least 6 characters.")

                if not confirm_password:
                    raise ValueError("Please confirm the new password.")

                if new_password != confirm_password:
                    raise ValueError("New password and confirm password do not match.")

                if user.get("password_hash") and verify_password(new_password, user.get("password_hash")):
                    raise ValueError("New password cannot be the same as the current password.")

                result = db.users.update_one(
                    {"_id": user_obj_id, **scope},
                    {"$set": {
                        "password_hash": hash_password(new_password),
                        "password_reset_at": datetime.utcnow(),
                        "password_reset_by": ObjectId(session.get("user_id")) if session.get("user_id") else None,
                        "updated_at": datetime.utcnow(),
                    }}
                )

                if not result.matched_count:
                    raise ValueError("User is no longer available within your permitted scope.")

                _safe_record_activity(db, action="password_reset", title="Reset user password",
                                      category="security", severity="critical", entity="users", entity_id=user_id)
                flash("Password reset successfully.", "success")
                return redirect(url_for("auth.super_admin_user_edit", user_id=user_id))

            elif action == "toggle_status":
                current_status = (user.get("status") or "active").lower()
                new_status = "disabled" if current_status == "active" else "active"

                db.users.update_one(
                    {"_id": user_obj_id},
                    {"$set": {
                        "status": new_status,
                        "status_updated_at": datetime.utcnow(),
                        "status_updated_by": ObjectId(session.get("user_id")) if session.get("user_id") else None,
                        "updated_at": datetime.utcnow(),
                    }}
                )

                _safe_record_activity(db, action="user_status_changed", title="Changed user account status",
                                      category="security", severity="critical", entity="users", entity_id=user_id,
                                      changes=[{"field": "status", "before": current_status, "after": new_status}])
                flash(f"User status changed to {new_status}.", "success")
                return redirect(url_for("auth.super_admin_user_edit", user_id=user_id))

            else:
                raise ValueError("Invalid action.")

        except Exception as e:
            flash(str(e), "danger")
            return redirect(url_for("auth.super_admin_user_edit", user_id=user_id))

    user = _user_management_rows(db, [user], scope)[0]

    from app.activity.routes import user_preview, IST
    recent = user_preview(db, user_id, limit=8)
    activity_logs = []
    for event in recent:
        ts = event.get("ts")
        date_label = (ts.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")) if isinstance(ts, datetime) else "-"
        activity_logs.append({"title": event.get("title"), "created_at": date_label,
                              "details": event.get("detail") or event.get("entity") or ""})

    return render_template(
        "user_edit.html",
        user=user,
        activity_logs=activity_logs,
        password_reset_csrf_token=_state_password_csrf_token(),
        is_state_admin=is_state_admin,
    )


@auth_bp.route("/notifications")
@login_required
@permissions_required(P_NOTIFICATIONS_VIEW)
def notifications():
    db = current_app.mongo_db
    user_id = session.get("user_id")
    role = session.get("role")
    q = {"$or": [{"to_user_id": str(user_id)}, {"to_role": role}]}
    notes = list(db.notifications.find(q).sort("ts", -1).limit(200))
    return render_template("notifications.html", notes=notes)


# === CORE ENGINE INTEGRATION ACTIVE ===
# AuditLogger.log(action, user_id, entity, entity_id) available