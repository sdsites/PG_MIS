from flask import Flask, session
import os
from pymongo import MongoClient, ASCENDING
from pymongo.errors import OperationFailure
from .config import Config
from flask_cors import CORS
from bson import ObjectId

mongo_client = None


def _to_object_id(value):
    """
    Safely convert string ObjectId values to ObjectId.
    Returns None if value is empty/invalid.
    """
    try:
        if value and ObjectId.is_valid(str(value)):
            return ObjectId(str(value))
    except Exception:
        pass
    return None


def create_app():
    app = Flask(__name__)
    CORS(app, supports_credentials=True)

    app.config.from_object(Config)
    # An environment override enables secure rotation without code changes.
    # Keep the legacy default only to avoid silently breaking existing mobile
    # sessions on deployment. Production MUST configure JWT_SECRET_KEY.
    app.config["JWT_SECRET_KEY"] = os.getenv("JWT_SECRET_KEY") or "change-this-to-strong-secret-key"
    app.config["JWT_EXPIRATION_SECONDS"] = 86400  # 1 day

    global mongo_client
    mongo_client = MongoClient(app.config["MONGO_URI"])
    app.mongo_db = mongo_client.get_default_database()

    init_indexes(app.mongo_db)

    # Blueprints
    from .auth.routes import auth_bp
    from .master_data.routes import master_data_bp
    from .pg.routes import pg_bp
    from .finance.routes import finance_bp
    from .business.routes import business_bp
    from .reports.routes import reports_bp
    from .activity.routes import activity_bp

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(master_data_bp, url_prefix="/master")
    app.register_blueprint(pg_bp, url_prefix="/pg")
    app.register_blueprint(finance_bp, url_prefix="/finance")
    app.register_blueprint(business_bp, url_prefix="/business")
    app.register_blueprint(reports_bp, url_prefix="/reports")
    app.register_blueprint(activity_bp, url_prefix="/activity")

    # PG deletion guard and scoped deletion/financial archive routes.
    from .services.pg_deletion import init_app as init_pg_deletion
    init_pg_deletion(app)

    # Read-only audit dashboard and privacy-safe write request tracking.
    from .services.activity_log import initialize_capture
    initialize_capture(app)

    # ------------------------------------------------------------
    # CLF Blueprint
    # ------------------------------------------------------------
    # This is intentionally kept safe for step-by-step implementation.
    # Once app/clf/__init__.py and app/clf/routes.py are created,
    # the CLF blueprint will be registered automatically.
    try:
        from .clf import clf_bp
        app.register_blueprint(clf_bp, url_prefix="/clf")
    except ModuleNotFoundError as exc:
        # Allow the project to keep running until the next step creates app/clf.
        # Re-raise if the missing module is not the CLF module itself.
        if exc.name not in ("app.clf", "app.clf.routes"):
            raise

    @app.route("/")
    def index():
        from flask import redirect, url_for
        return redirect(url_for("auth.login"))

    # ---- Role label helper for templates ----
    from .constants import ROLE_LABELS

    @app.context_processor
    def _inject_role_helpers():
        def role_label(role):
            return ROLE_LABELS.get(role, role or "")

        return {
            "role_label": role_label,
            "ROLE_LABELS": ROLE_LABELS,
        }

    # ---- PG/CLF context for PG + CLF scoped templates ----
    @app.context_processor
    def _inject_pg_context():
        """
        Provide current PG + CLF info for templates.

        Supports:
        - PG login context
        - active PG selection
        - CLF mapped through PG
        - string/ObjectId safe lookup
        """
        try:
            pg_id = (
                session.get("pg_id")
                or session.get("active_pg_id")
                or session.get("selected_pg_id")
            )

            pg = None
            clf = None

            pg_oid = _to_object_id(pg_id)
            if pg_oid:
                pg = app.mongo_db.pgs.find_one({"_id": pg_oid}) or {}

            if pg:
                clf_id = (
                    pg.get("clf_id")
                    or session.get("clf_id")
                    or session.get("active_clf_id")
                )

                clf_oid = _to_object_id(clf_id)
                if clf_oid:
                    clf = app.mongo_db.clfs.find_one({"_id": clf_oid}) or None

                if not clf and clf_id:
                    clf = app.mongo_db.clfs.find_one({"_id": str(clf_id)}) or None

                return {
                    "current_pg": pg,
                    "current_pg_name": pg.get("name") or session.get("pg_name") or "",
                    "current_clf": clf,
                    "current_clf_name": (clf or {}).get("name") if clf else "",
                }

            # CLF login context without active PG
            clf_id = session.get("clf_id") or session.get("active_clf_id")
            clf_oid = _to_object_id(clf_id)
            if clf_oid:
                clf = app.mongo_db.clfs.find_one({"_id": clf_oid}) or None

            if not clf and clf_id:
                clf = app.mongo_db.clfs.find_one({"_id": str(clf_id)}) or None

            return {
                "current_pg": None,
                "current_pg_name": session.get("pg_name") or "",
                "current_clf": clf,
                "current_clf_name": (clf or {}).get("name") if clf else "",
            }

        except Exception:
            pass

        return {
            "current_pg": None,
            "current_pg_name": session.get("pg_name") or "",
            "current_clf": None,
            "current_clf_name": "",
        }

    from .docs import register_docs
    register_docs(app)

    return app


def _init_stock_monthly_indexes(db):
    """Allow multiple monthly items without deleting or rewriting stock records.

    New records are unique by PG, period, stock_type and commodity. Legacy
    records without stock_type remain valid (MongoDB indexes it as null).
    The stock route will add input/product classification in the next step.
    Build the replacement before removing restrictive legacy indexes. If its
    build fails, startup stops and the legacy indexes remain untouched.
    """
    stock = db.pg_stocks_monthly
    period_keys = [("pg_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)]
    item_keys = period_keys + [("stock_type", ASCENDING), ("commodity", ASCENDING)]
    stock.create_index(item_keys, unique=True)

    # Match exact key patterns, including installations using custom names.
    # Never drop unrelated indexes or modify existing stock documents.
    legacy_patterns = (
        period_keys,
        period_keys + [("commodity", ASCENDING)],
    )
    for name, info in stock.index_information().items():
        if info.get("unique") and list(info.get("key", [])) in legacy_patterns:
            try:
                stock.drop_index(name)
            except OperationFailure as exc:
                # Another worker may have completed the same migration.
                if exc.code != 27:  # IndexNotFound
                    raise


def init_indexes(db):
    # ------------------------------------------------------------
    # Users
    # ------------------------------------------------------------
    db.users.create_index("username", unique=True)
    db.users.create_index("role")
    db.users.create_index([("state_id", ASCENDING), ("district_id", ASCENDING)])

    # New CLF role support indexes
    db.users.create_index([("role", ASCENDING), ("state_id", ASCENDING)])
    db.users.create_index([("role", ASCENDING), ("district_id", ASCENDING)])
    db.users.create_index([("role", ASCENDING), ("block_id", ASCENDING)])
    db.users.create_index([("role", ASCENDING), ("clf_id", ASCENDING)])
    db.users.create_index([("block_id", ASCENDING), ("clf_id", ASCENDING)])
    db.users.create_index([("created_by", ASCENDING), ("role", ASCENDING)])
    db.users.create_index([("is_active", ASCENDING), ("role", ASCENDING)])

    # ------------------------------------------------------------
    # Geo collections
    # ------------------------------------------------------------
    db.states.create_index("code", unique=True)
    db.districts.create_index([("state_id", ASCENDING), ("name", ASCENDING)])
    db.blocks.create_index([("district_id", ASCENDING), ("name", ASCENDING)])
    db.clfs.create_index([("block_id", ASCENDING), ("name", ASCENDING)])
    db.pgs.create_index([("clf_id", ASCENDING), ("name", ASCENDING)])

    # New CLF hierarchy/surveillance indexes
    db.clfs.create_index([("state_id", ASCENDING), ("district_id", ASCENDING), ("block_id", ASCENDING)])
    db.clfs.create_index([("district_id", ASCENDING), ("block_id", ASCENDING)])
    db.clfs.create_index([("created_by", ASCENDING), ("block_id", ASCENDING)])
    db.pgs.create_index([("block_id", ASCENDING), ("clf_id", ASCENDING)])
    db.pgs.create_index([("district_id", ASCENDING), ("block_id", ASCENDING), ("clf_id", ASCENDING)])
    db.pgs.create_index([("assigned_clf_user_id", ASCENDING)])
    db.pgs.create_index([("clf_id", ASCENDING), ("assigned_clf_user_id", ASCENDING)])

    # PG registration validation indexes
    db.pgs.create_index([("registration_validation.status", ASCENDING), ("block_id", ASCENDING)])
    db.pgs.create_index([("registration_validation.status", ASCENDING), ("clf_id", ASCENDING)])
    db.pgs.create_index([("registration_validation.submitted_at", ASCENDING)])
    db.pgs.create_index([("registration_validation.reviewed_by", ASCENDING)])

    # PG member registration validation indexes
    db.pgs.create_index([("member_registration_validation.status", ASCENDING), ("block_id", ASCENDING)])
    db.pgs.create_index([("member_registration_validation.status", ASCENDING), ("clf_id", ASCENDING)])
    db.pgs.create_index([("member_registration_validation.submitted_at", ASCENDING)])
    db.pgs.create_index([("member_registration_validation.reviewed_by", ASCENDING)])

    # ------------------------------------------------------------
    # PG-related
    # ------------------------------------------------------------
    db.pg_members.create_index("pg_id")
    db.pg_members.create_index([("pg_id", ASCENDING), ("validation_status", ASCENDING)])
    db.pg_members.create_index([("pg_id", ASCENDING), ("member_code", ASCENDING)])
    db.pg_members.create_index([("pg_id", ASCENDING), ("shg_member_id", ASCENDING)])

    db.pg_funds.create_index("pg_id")
    # db.pg_loans.create_index("pg_id")

    db.pg_member_loans.create_index([("pg_id", ASCENDING), ("member_id", ASCENDING)])

    db.pg_business_monthly.create_index(
        [("pg_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)],
        unique=True
    )
    db.pg_market_transactions.create_index(
        [("pg_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)],
        unique=True
    )
    _init_stock_monthly_indexes(db)
    db.pg_income_expenditure.create_index([("pg_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)])
    db.mpr_snapshots.create_index([("level", ASCENDING), ("ref_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)])
    db.audit_logs.create_index([("collection", ASCENDING), ("doc_id", ASCENDING)])
    db.audit_logs.create_index([("user.user_id", ASCENDING), ("ts", -1)])
    db.audit_logs.create_index([("ts", -1)])
    db.activity_events.create_index([("actor_id", ASCENDING), ("ts", -1)])
    db.activity_events.create_index([("severity", ASCENDING), ("ts", -1)])
    db.activity_events.create_index([("category", ASCENDING), ("ts", -1)])
    db.activity_events.create_index([("ts", -1)])

    # ------------------------------------------------------------
    # Workflow / counters / notifications / change requests / documents
    # ------------------------------------------------------------
    db.counters.create_index("seq")
    db.change_requests.create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    db.change_requests.create_index([("collection", ASCENDING), ("doc_id", ASCENDING)])

    # Additive indexes for scoped deletion audit and revoked login lookups.
    db.pg_deletion_history.create_index([("pg_id", ASCENDING), ("status", ASCENDING)])
    db.pg_deletion_history.create_index([("revoked_user_ids", ASCENDING), ("status", ASCENDING)])
    db.pg_deletion_history.create_index([("state_id", ASCENDING), ("status", ASCENDING), ("deleted_at", -1)])

    db.notifications.create_index([("to_user_id", ASCENDING), ("is_read", ASCENDING), ("ts", ASCENDING)])
    db.notifications.create_index([("to_role", ASCENDING), ("is_read", ASCENDING), ("ts", ASCENDING)])

    # CLF/block validation notification support
    db.notifications.create_index([("to_role", ASCENDING), ("block_id", ASCENDING), ("is_read", ASCENDING), ("ts", ASCENDING)])
    db.notifications.create_index([("to_role", ASCENDING), ("clf_id", ASCENDING), ("is_read", ASCENDING), ("ts", ASCENDING)])

    # Period locks (month freeze)
    db.period_locks.create_index(
        [("scope", ASCENDING), ("ref_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)],
        unique=True
    )

    # Monthly submission workflow
    db.monthly_module_submissions.create_index(
        [("pg_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING), ("module", ASCENDING)]
    )
    db.monthly_module_submissions.create_index(
        [("status", ASCENDING), ("current_level", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)]
    )
    db.monthly_module_submissions.create_index([("clf_id", ASCENDING), ("status", ASCENDING)])
    db.monthly_module_submissions.create_index([("block_id", ASCENDING), ("status", ASCENDING)])
    db.monthly_module_submissions.create_index([("district_id", ASCENDING), ("status", ASCENDING)])

    # ------------------------------------------------------------
    # Loan lifecycle accounts + repayments
    # ------------------------------------------------------------
    db.pg_loan_accounts.create_index([("pg_id", ASCENDING), ("status", ASCENDING), ("loan_no", ASCENDING)])
    db.pg_loan_repayments.create_index([("loan_id", ASCENDING), ("paid_at", ASCENDING)])

    db.pg_member_loan_accounts.create_index([("pg_id", ASCENDING), ("member_id", ASCENDING), ("status", ASCENDING)])
    db.pg_member_loan_accounts.create_index([("clf_id", ASCENDING), ("status", ASCENDING)])
    db.pg_member_loan_accounts.create_index([("block_id", ASCENDING), ("status", ASCENDING)])
    db.pg_member_loan_accounts.create_index([("district_id", ASCENDING), ("status", ASCENDING)])

    db.pg_member_loan_repayments.create_index([("loan_id", ASCENDING), ("paid_at", ASCENDING)])

    # Sector loan ledger workflow
    db.pg_sector_member_loan_accounts.create_index([("pg_id", ASCENDING), ("member_id", ASCENDING), ("sector", ASCENDING)])
    db.pg_sector_member_loan_accounts.create_index([("pg_id", ASCENDING), ("status", ASCENDING)])
    db.pg_sector_member_loan_accounts.create_index([("clf_id", ASCENDING), ("status", ASCENDING)])
    db.pg_sector_member_loan_accounts.create_index([("block_id", ASCENDING), ("status", ASCENDING)])
    db.pg_sector_member_loan_accounts.create_index([("district_id", ASCENDING), ("status", ASCENDING)])

    db.pg_sector_loan_ledgers.create_index([("account_id", ASCENDING), ("date", ASCENDING)])
    db.pg_sector_loan_ledgers.create_index([("pg_id", ASCENDING), ("member_id", ASCENDING), ("sector", ASCENDING)])
    db.pg_sector_loan_ledgers.create_index([("clf_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)])
    db.pg_sector_loan_ledgers.create_index([("block_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)])
    db.pg_sector_loan_ledgers.create_index([("district_id", ASCENDING), ("year", ASCENDING), ("month", ASCENDING)])

    # ------------------------------------------------------------
    # Grants / utilization
    # ------------------------------------------------------------
    db.pg_grants.create_index([("pg_id", ASCENDING), ("category", ASCENDING), ("release_date", ASCENDING)])
    db.pg_grants.create_index([("clf_id", ASCENDING), ("category", ASCENDING), ("release_date", ASCENDING)])
    db.pg_grants.create_index([("block_id", ASCENDING), ("category", ASCENDING), ("release_date", ASCENDING)])
    db.pg_grants.create_index([("district_id", ASCENDING), ("category", ASCENDING), ("release_date", ASCENDING)])

    db.pg_grant_utilizations.create_index([("grant_id", ASCENDING), ("utilized_at", ASCENDING)])
    db.pg_grant_utilizations.create_index([("pg_id", ASCENDING), ("status", ASCENDING)])
    db.pg_grant_utilizations.create_index([("clf_id", ASCENDING), ("status", ASCENDING)])
    db.pg_grant_utilizations.create_index([("block_id", ASCENDING), ("status", ASCENDING)])
    db.pg_grant_utilizations.create_index([("district_id", ASCENDING), ("status", ASCENDING)])

    # Grant heads master (for strict head validation in utilization)
    try:
        db.grant_heads.create_index([("name", ASCENDING)], unique=True)
        if db.grant_heads.count_documents({}) == 0:
            db.grant_heads.insert_many([
                {"name": "Infrastructure"},
                {"name": "Equipment"},
                {"name": "Training"},
                {"name": "Raw Materials"},
                {"name": "Packaging"},
                {"name": "Marketing"},
                {"name": "Transportation"},
                {"name": "Operations"},
                {"name": "Others"},
            ], ordered=False)
    except Exception:
        pass

    # ------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------
    db.pg_stock_movements.create_index([("pg_id", ASCENDING), ("commodity", ASCENDING), ("ts", ASCENDING)])
    db.pg_stock_movements.create_index([("clf_id", ASCENDING), ("commodity", ASCENDING), ("ts", ASCENDING)])
    db.pg_stock_movements.create_index([("block_id", ASCENDING), ("commodity", ASCENDING), ("ts", ASCENDING)])
    db.pg_stock_movements.create_index([("district_id", ASCENDING), ("commodity", ASCENDING), ("ts", ASCENDING)])

    # ------------------------------------------------------------
    # Governance + plans + gradation
    # ------------------------------------------------------------
    db.pg_meetings.create_index([("pg_id", ASCENDING), ("meeting_date", ASCENDING)])
    db.pg_business_plans.create_index([("pg_id", ASCENDING), ("year", ASCENDING)], unique=True)
    db.pg_gradation_snapshots.create_index([("pg_id", ASCENDING), ("year", ASCENDING), ("quarter", ASCENDING)], unique=True)

    db.pg_documents.create_index([("pg_id", ASCENDING), ("doc_type", ASCENDING), ("uploaded_at", ASCENDING)])
    db.pg_documents.create_index([("clf_id", ASCENDING), ("doc_type", ASCENDING), ("uploaded_at", ASCENDING)])
    db.pg_documents.create_index([("block_id", ASCENDING), ("doc_type", ASCENDING), ("uploaded_at", ASCENDING)])

    # ------------------------------------------------------------
    # Duplicate prevention best-effort
    # ------------------------------------------------------------
    # Enforce unique PG name within a block.
    db.pgs.create_index(
        [("name", ASCENDING), ("block_id", ASCENDING)],
        unique=True
    )

    # ------------------------------------------------------------
    # SHG Master TRESP import
    # ------------------------------------------------------------
    # Master fields are stored using human-readable column names.
    # These indexes keep cascading dropdown queries fast even at large scale.
    db.shg_master.create_index([
        ("State", ASCENDING),
        ("District", ASCENDING),
        ("Block", ASCENDING),
        ("Gram Panchayat", ASCENDING),
        ("Village", ASCENDING)
    ])
    db.shg_master.create_index([("SHG Code", ASCENDING)])
    db.shg_master.create_index([("State", ASCENDING), ("District", ASCENDING), ("Block", ASCENDING)])
    db.shg_master.create_index([("State", ASCENDING), ("District", ASCENDING), ("Block", ASCENDING), ("Gram Panchayat", ASCENDING)])
    db.shg_master.create_index([
        ("State", ASCENDING),
        ("District", ASCENDING),
        ("Block", ASCENDING),
        ("Gram Panchayat", ASCENDING),
        ("Village", ASCENDING),
        ("SHG Code", ASCENDING)
    ])

    db.shg_members_master.create_index([("SHG Code", ASCENDING), ("Member Code", ASCENDING)])
    db.shg_members_master.create_index([("District", ASCENDING), ("Block", ASCENDING)])
    db.shg_members_master.create_index([("SHG Code", ASCENDING), ("Member Name", ASCENDING)])