"""Scoped PG retirement/deletion, with a durable recovery journal.

Single-host deployment only: all Flask requests share an advisory filesystem
lock; deletion holds it exclusively. External writers must be stopped. Never
run on multiple application hosts with independent instance directories.
"""
import hashlib
import hmac
import math
import os
import re
import secrets
import shutil
import time
import zipfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import click
import jwt
from bson import ObjectId, json_util
from bson.json_util import CANONICAL_JSON_OPTIONS
from pymongo.write_concern import WriteConcern
from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, send_file, url_for)
from app.rbac import roles_required
try:
    import fcntl
except ImportError:
    fcntl = None

bp = Blueprint('pg_deletion', __name__, url_prefix='/master/pgs')
HISTORY = 'pg_deletion_history'
PG_FIELDS = ('pg_id', 'PG_ID', 'active_pg_id', 'producer_group_id', 'pgId', 'mapped_pg_id', 'assigned_pg_id')
ARRAY_FIELDS = ('assigned_pg_ids', 'pg_ids', 'mapped_pg_ids', 'assigned_pgs', 'pgs')
SINGLE_FIELDS = ('pg_id', 'active_pg_id', 'selected_pg_id', 'mapped_pg_id', 'assigned_pg_id')
FINANCE = set('''pg_funds pg_loans pg_member_loans pg_loan_accounts pg_loan_repayments
pg_member_loan_accounts pg_member_loan_repayments pg_sector_member_loan_accounts
pg_sector_loan_ledgers pg_loan_ledgers pg_member_ledgers pg_grants pg_grant_utilizations
pg_cashbooks pg_ledger_books pg_payment_vouchers pg_receipt_vouchers pg_asset_registers
pg_income_expenditure pg_business_monthly pg_market_transactions pg_stocks_monthly
pg_stock_movements pg_stock_register pg_input_procurement pg_input_registers
pg_output_marketing pg_output_registers'''.split())
CHILDREN = FINANCE | set('''pg_members pg_crop_cycles pg_business_plans pg_meetings
pg_meeting_minutes pg_gradation_snapshots pg_documents monthly_module_submissions submissions'''.split())
LOANS = {'pg_loan_accounts', 'pg_member_loan_accounts', 'pg_sector_member_loan_accounts', 'pg_loans', 'pg_member_loans'}
LINKS = {'loan_id': LOANS, 'account_id': LOANS, 'grant_id': {'pg_grants'},
         'member_id': {'pg_members'}, 'pg_member_id': {'pg_members'},
         'utilization_id': {'pg_grant_utilizations'}, 'util_id': {'pg_grant_utilizations'}}
PROTECTED = {'audit_logs', 'activity_events', 'shg_master', 'shg_members_master', HISTORY,
             'states', 'districts', 'blocks', 'counters', 'grant_heads'}
MAX_DOCS = 5000  # refuse oversized synchronous operations instead of timing out mid-delete

class DeletionError(Exception):
    pass

def now():
    return datetime.utcnow()

def oid(v):
    return ObjectId(str(v)) if ObjectId.is_valid(str(v)) else None

def variants(values):
    result = []
    for v in values:
        if v is not None:
            for x in (v, str(v), oid(v)):
                if x is not None and x not in result:
                    result.append(x)
    return result

def any_field(fields, values):
    return {'$or': [{f: {'$in': values}} for f in fields]}

def canonical(obj):
    return json_util.dumps(obj, json_options=CANONICAL_JSON_OPTIONS, sort_keys=True, separators=(',', ':'))

def name(pg):
    return pg.get('name') or pg.get('pg_name') or pg.get('PG Name') or str(pg['_id'])

def enabled():
    return fcntl is not None and current_app.config.get('PG_DELETION_ENABLED', False)

def private_root(app):
    root = Path(app.config.get('PG_DELETION_PRIVATE_DIR') or (Path(app.instance_path) / 'pg_deletion_private')).absolute()
    static_root = Path(app.static_folder).resolve() if app.static_folder else None
    if root.resolve().is_relative_to(upload_root(app)) or (static_root and root.resolve().is_relative_to(static_root)):
        raise DeletionError('Recovery directory must be outside served upload/static folders.')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise DeletionError('Unsafe recovery directory.')
    root.chmod(0o700)
    return root

@contextmanager
def locked(root, exclusive=False):
    if fcntl is None:
        raise DeletionError('Deletion requires POSIX file locking.')
    fd = os.open(root / 'request.lock', os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        until = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise DeletionError('PG deletion maintenance is busy. Retry when it finishes.')
                time.sleep(.05)
        yield
    finally:
        os.close(fd)

def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic_write(path, data):
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_dir(path.parent)

def read_json(path):
    return json_util.loads(path.read_text(encoding='utf-8'))

def upload_root(app):
    value = Path(app.config.get('UPLOAD_FOLDER') or 'uploads')
    if not value.is_absolute():
        value = Path(app.root_path).parent / value
    return value.resolve()

def active_actor(db):
    # New destructive endpoints are web-session-only, checked against live user
    # records, not stale roles or state IDs stored in a browser cookie.
    uid = oid(session.get('user_id'))
    actor = db.users.find_one({'_id': uid}) if uid else None
    if (not actor or actor.get('role') not in ('ADMIN', 'SUPER_ADMIN')
            or actor.get('role') != session.get('role')
            or str(actor.get('status') or 'active').lower() != 'active'
            or actor.get('is_active') is False):
        abort(403)
    if actor['role'] == 'ADMIN' and (not oid(actor.get('state_id')) or
            str(actor.get('state_id')) != str(session.get('state_id'))):
        abort(403)
    return actor

def scope_query(actor):
    return {} if actor['role'] == 'SUPER_ADMIN' else {'state_id': {'$in': variants([actor['state_id']])}}

def scoped_pg(db, actor, pg_id):
    ident = oid(pg_id)
    if not ident:
        abort(404)
    pg = db.pgs.find_one({'_id': ident, **scope_query(actor)})
    if not pg:
        abort(404)
    return pg

def scope_same(doc, pg):
    # Reject conflicting geography instead of deleting a cross-scope record.
    return all(not doc.get(k) or str(doc[k]) == str(pg.get(k))
               for k in ('state_id', 'district_id', 'block_id'))

def archive_rows(db):
    actor = active_actor(db)
    query = {**scope_query(actor), 'status': 'completed'}
    return list(db[HISTORY].find(query).sort('deleted_at', -1))

def referenced_values(doc, fields):
    for f in fields:
        value = doc.get(f)
        if value is None or value == '':
            continue
        if isinstance(value, list):
            yield from value
        else:
            yield value

def plan_deletion(db, pg, uploads):
    """Read-only impact plan. Only explicit PG ownership and known FK links.

    Unknown collections or ambiguous/cross-PG dependencies block execution.
    Master data and audit trails are never cascade-deleted.
    """
    pv = variants([pg['_id']]); pid = str(pg['_id'])
    direct = any_field(PG_FIELDS, pv)
    existing = set(db.list_collection_names())
    entries = {}; blockers = []; financial_blockers = []
    def put(coll, doc, action='delete', replacement=None):
        key = (coll, str(doc['_id']), type(doc['_id']).__name__)
        if key in entries:
            return False
        if len(entries) >= MAX_DOCS:
            raise DeletionError('Too many linked records for web deletion; request an offline reviewed migration.')
        entries[key] = {'collection': coll, 'before': doc, 'action': action, 'after': replacement}
        return True
    def add_owned(coll, doc):
        if any(str(v) != pid for v in referenced_values(doc, PG_FIELDS)) or not scope_same(doc, pg):
            blockers.append(f'{coll}: conflicting PG or jurisdiction reference ({doc["_id"]}).')
            return False
        return put(coll, doc)
    put('pgs', pg)
    for coll in sorted(CHILDREN & existing):
        query = direct if coll != 'submissions' else {'$or': direct['$or'] + [{'ref_id': {'$in': pv}}]}
        for doc in db[coll].find(query):
            add_owned(coll, doc)
    # Include legacy repayments/utilizations and ledger rows linked only by IDs.
    # Iterate to a fixed point; do not follow SHG master IDs or member codes.
    for _ in range(5):
        added = False
        for coll in sorted(CHILDREN & existing):
            if coll == 'pg_members':
                continue
            terms = []
            for field, parents in LINKS.items():
                ids = variants([e['before']['_id'] for e in entries.values() if e['collection'] in parents])
                if ids:
                    terms.append({field: {'$in': ids}})
            if not terms:
                continue
            for doc in db[coll].find({'$or': terms}):
                added = add_owned(coll, doc) or added
        if not added:
            break
    else:
        blockers.append('Dependency graph did not converge.')
    # Detect children that reference a different existing PG/loan/grant/member.
    for e in list(entries.values()):
        coll, doc = e['collection'], e['before']
        if coll not in CHILDREN or coll == 'pg_members':
            continue
        for field, parents in LINKS.items():
            for val in referenced_values(doc, (field,)):
                if not oid(val):
                    continue
                for parent in parents & existing:
                    other = db[parent].find_one({'_id': {'$in': variants([val])}})
                    if other and not any(x['collection'] == parent and str(x['before']['_id']) == str(val) for x in entries.values()):
                        blockers.append(f'{coll}: linked {field} belongs to an unrelated record.')
    for coll, field, kind in [('mpr_snapshots','level','pg'), ('period_locks','scope','pg')]:
        if coll in existing:
            for doc in db[coll].find({'$or': [direct, {field: {'$regex': '^pg$', '$options': 'i'}, 'ref_id': {'$in': pv}}]}):
                if str(doc.get(field) or 'pg').lower() not in ('pg', 'pg_data_entry'):
                    blockers.append(f'{coll}: shared aggregate record; review manually.')
                else:
                    add_owned(coll, doc)
    # Shared accounts and federation profiles: remove only the exact assignment.
    for coll in ('users', 'clfs'):
        if coll not in existing:
            continue
        for doc in db[coll].find(any_field(SINGLE_FIELDS + ARRAY_FIELDS, pv)):
            if not scope_same(doc, pg):
                blockers.append(f'{coll}: assignment crosses state/district/block; review manually.')
                continue
            if coll == 'users' and doc.get('role') == 'PG_DATA_ENTRY':
                refs = list(referenced_values(doc, SINGLE_FIELDS + ARRAY_FIELDS))
                if not refs or any(str(x) != pid for x in refs):
                    blockers.append('PG login is shared with another PG; review manually.')
                else:
                    put(coll, doc)
                continue
            if coll == 'users' and doc.get('role') not in ('CLF_ADMIN', 'CLF_MANAGER', 'CADRE_CC'):
                blockers.append('Unexpected user role references this PG; review manually.')
                continue
            replacement = dict(doc)
            for field in ARRAY_FIELDS:
                if field in doc:
                    if not isinstance(doc[field], list):
                        blockers.append(f'{coll}: unsupported assignment field format.')
                        continue
                    replacement[field] = [v for v in doc[field] if str(v) != pid]
            for field in SINGLE_FIELDS:
                if str(doc.get(field)) == pid:
                    replacement[field] = ((replacement.get('assigned_pg_ids') or [None])[0]
                                          if coll == 'users' and field == 'pg_id' and doc.get('role') == 'CADRE_CC' else None)
            put(coll, doc, 'unlink', replacement)
    # A PG login created by alternate legacy paths can be referenced by ID on PG.
    for field in ('user_id', 'pg_user_id', 'login_user_id'):
        if pg.get(field):
            u = db.users.find_one({'_id': {'$in': variants([pg[field]])}})
            if u and not any(e['collection'] == 'users' and e['before']['_id'] == u['_id'] and e['action'] == 'delete' for e in entries.values()):
                blockers.append('PG has an ambiguous login account reference; review manually.')
    if 'change_requests' in existing:
        for e in list(entries.values()):
            if e['action'] != 'delete':
                continue
            for doc in db.change_requests.find({'collection': e['collection'], 'doc_id': {'$in': variants([e['before']['_id']])}}):
                put('change_requests', doc)
    if 'notifications' in existing:
        userids = variants([e['before']['_id'] for e in entries.values() if e['collection']=='users' and e['action']=='delete'])
        terms = [{'meta.pg_id': {'$in': pv}}, {'pg_id': {'$in': pv}},
                 {'link': {'$regex': r'^/pg/(?:view/|validation/[^/]+/|registration/|members/)' + re.escape(pid) + r'(?:[/?#]|$)'}}]
        if userids:
            terms.append({'to_user_id': {'$in': userids}})
        for doc in db.notifications.find({'$or': terms}):
            if scope_same(doc, pg):
                put('notifications', doc)
            else:
                blockers.append('Notification references another jurisdiction.')
    # Unknown collections are not automatically deleted, even with an exact PG ID.
    known = CHILDREN | PROTECTED | {'pgs','users','clfs','mpr_snapshots','period_locks','change_requests','notifications'}
    child_refs = []
    for field, parents in LINKS.items():
        ids = variants([e['before']['_id'] for e in entries.values() if e['collection'] in parents])
        if ids:
            child_refs.append({field: {'$in': ids}})
    for coll in sorted(existing - known):
        if coll.startswith('system.'):
            continue
        if db[coll].find_one({'$or': direct['$or'] + child_refs + any_field(ARRAY_FIELDS, pv)['$or'] + [{'ref_id': {'$in': pv}}, {'meta.pg_id': {'$in': pv}}]}, {'_id': 1}):
            blockers.append(f'Unknown dependency in {coll}; no automatic deletion permitted.')
    # Inspect financial balances for the deletion audit. PG-owned balances may
    # be removed in complete mode after explicit PG-name confirmation; shared
    # or ambiguous references continue to block execution.
    def zero(value):
        try:
            return value is not None and math.isfinite(float(value)) and abs(float(value)) <= .005
        except (ValueError, TypeError, OverflowError):
            return False
    fees = 0
    for e in entries.values():
        coll, doc = e['collection'], e['before']
        if coll == 'pg_members' and doc.get('membership_fee_paid') not in (None, '', 0, '0'):
            fees += 1
        if coll in LOANS:
            outstanding = doc.get('outstanding_amount', (doc.get('summary') or {}).get('principal_outstanding') if isinstance(doc.get('summary'), dict) else None)
            if str(doc.get('status') or '').lower() not in ('closed','paid','repaid','settled') or not zero(outstanding):
                financial_blockers.append(f'{coll}: loan {doc.get("loan_no") or doc["_id"]} is open or has an unverified balance.')
        if coll in ('pg_funds','pg_grants') and not zero(doc.get('balance_amount', doc.get('balance'))):
            financial_blockers.append(f'{coll}: unspent or unverified balance ({doc["_id"]}).')
        if coll == 'pg_grant_utilizations' and str(doc.get('status') or '').lower() not in ('approved','rejected'):
            financial_blockers.append('A grant utilization is pending or has an unknown status.')
    cashbooks = [e['before'] for e in entries.values() if e['collection']=='pg_cashbooks']
    if cashbooks:
        try:
            periods = [(int(d['year']), int(d['month'])) for d in cashbooks]
            latest = max(periods)
            closing = [d.get('totals') or {} for d, period in zip(cashbooks, periods) if period == latest]
            if len(closing) != 1 or not all(zero(closing[0].get(k)) for k in ('closing_cash','closing_bank')):
                financial_blockers.append('Latest cashbook has an outstanding or unverified cash/bank balance.')
        except (KeyError, TypeError, ValueError):
            financial_blockers.append('Legacy cashbook period requires reconciliation.')
    # Only paths with ownership proven by the source's naming scheme are removed.
    files = {}
    def add_file(path):
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(uploads):
            blockers.append('Unsupported or unsafe PG attachment path; review manually.')
            return
        st = path.stat(); rel = str(path.relative_to(uploads))
        files[rel] = [st.st_size, st.st_mtime_ns]
    folder = uploads / 'pg_documents' / pid
    if folder.exists():
        if folder.is_symlink():
            blockers.append('PG document directory is a symbolic link.')
        else:
            for path in folder.rglob('*'):
                if path.is_symlink() or not path.is_dir():
                    add_file(path)
    for e in entries.values():
        if e['collection'] == 'pg_documents':
            rel = e['before'].get('relative_path')
            if rel and (not str(rel).replace('\\','/').startswith(f'pg_documents/{pid}/') or '..' in Path(rel).parts):
                blockers.append('Legacy PG document path needs manual verification.')
            elif rel and str(Path(rel)) not in files:
                blockers.append('A registered PG document is missing from storage.')
        if e['collection'] == 'pg_grant_utilizations':
            grant_id = str(e['before'].get('grant_id') or '')
            for filename in e['before'].get('attachments') or []:
                if not isinstance(filename, str) or not re.fullmatch(r'grant_' + re.escape(grant_id) + r'_\d{14,20}_[^/\\]+', filename):
                    blockers.append('Legacy grant attachment ownership requires review.')
                else:
                    add_file(uploads / filename)
    if uploads.exists():
        for path in uploads.glob(f'pg_mpr_{pid}_*'):
            add_file(path)
        for e in entries.values():
            if e['collection'] == 'pg_grants':
                for path in uploads.glob(f'grant_{e["before"]["_id"]}_*'):
                    add_file(path)
    # Detect a finance attachment referenced by a utilization outside this PG.
    if files and 'pg_grant_utilizations' in existing:
        filenames = [rel for rel in files if rel.startswith('grant_')]
        target_ids = [e['before']['_id'] for e in entries.values() if e['collection']=='pg_grant_utilizations']
        if filenames and db.pg_grant_utilizations.find_one({'attachments': {'$in': filenames}, '_id': {'$nin': target_ids}}):
            blockers.append('A grant attachment is shared by another record.')
    rows = sorted(entries.values(), key=lambda e: (e['collection'], str(e['before']['_id']), type(e['before']['_id']).__name__))
    counts = dict(Counter(e['collection'] + (' (unlink only)' if e['action']=='unlink' else '') for e in rows))
    financial_count = sum(e['collection'] in FINANCE for e in rows)
    digest = hashlib.sha256(canonical({'rows':rows, 'files':files}).encode()).hexdigest()
    return {'rows':rows, 'files':files, 'counts':counts, 'finance_count':financial_count,
            'fees':fees, 'blockers':sorted(set(blockers)), 'financial_blockers':sorted(set(financial_blockers)), 'digest':digest}


def durable_db(db):
    return db.with_options(write_concern=WriteConcern(w=1, j=True))


def copy_verified(src, dst):
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with src.open('rb') as inp, dst.open('wb') as out:
        os.chmod(dst, 0o600)
        shutil.copyfileobj(inp, out)
        out.flush(); os.fsync(out.fileno())
    sync_dir(dst.parent)
    if dst.stat().st_size != src.stat().st_size:
        raise DeletionError('Recovery attachment copy failed verification.')


def recover(root, db, uploads):
    """Idempotent rollback of the one pending operation, under exclusive lock."""
    marker = root / 'pending.json'
    if not marker.exists():
        return False
    operation = read_json(marker)['operation']
    if not oid(operation):
        raise DeletionError('Invalid recovery marker; administrator intervention required.')
    folder = root / str(operation)
    manifest = read_json(folder / 'recovery.json')
    db = durable_db(db)
    # Once the completion record is durable, the operation is committed.
    if db[HISTORY].find_one({'_id': operation, 'status':'completed'}):
        marker.unlink(); sync_dir(root); return True
    for e in manifest['rows']:
        db[e['collection']].replace_one({'_id':e['before']['_id']}, e['before'], upsert=True)
    for e in manifest['rows']:
        if canonical(db[e['collection']].find_one({'_id':e['before']['_id']})) != canonical(e['before']):
            raise DeletionError('Recovery record verification failed.')
    for rel in manifest['files']:
        dst = uploads / rel
        if not dst.resolve().is_relative_to(uploads) or dst.is_symlink():
            raise DeletionError('Unsafe restore target; manual recovery required.')
        copy_verified(folder / 'files' / rel, dst)
    db[HISTORY].update_one({'_id': operation}, {'$set': {'status':'rolled_back','rolled_back_at':now()}}, upsert=True)
    marker.unlink(); sync_dir(root)
    return True


def redact_credentials(value):
    if isinstance(value, dict):
        return {k: redact_credentials(v) for k,v in value.items() if str(k).lower().replace('_','') not in {'password','passwordhash','hashedpassword','passwd','token','accesstoken','refreshtoken','secret','jwt','csrf','csrftoken'}}
    if isinstance(value, list):
        return [redact_credentials(v) for v in value]
    return value

def execute(db, root, uploads, pg, actor, plan, mode, reason, reference):
    """Exclusive-lock caller only. Persist a full before-image before any write."""
    if mode not in ('preserve','complete') or plan['blockers']:
        raise DeletionError('Unresolved dependency or invalid deletion mode.')
    db = durable_db(db)
    operation = ObjectId(); folder = root / str(operation)
    folder.mkdir(mode=0o700)
    manifest = {'operation':operation, 'rows':plan['rows'], 'files':plan['files'], 'mode':mode}
    for rel, stat in plan['files'].items():
        src = uploads / rel
        if src.is_symlink() or not src.resolve().is_relative_to(uploads) or [src.stat().st_size,src.stat().st_mtime_ns] != stat:
            raise DeletionError('An attachment changed; reload the deletion preview.')
        copy_verified(src, folder / 'files' / rel)
    atomic_write(folder / 'recovery.json', canonical(manifest).encode())
    # Archive is deliberately separate from recovery backup: no credentials,
    # unrelated account snapshots or audit-log copies are downloadable.
    if mode == 'preserve':
        archive = folder / 'financial_archive.zip'
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('records.extended.json', canonical([{'collection':e['collection'],'document':redact_credentials(e['before'])} for e in plan['rows'] if e['collection'] in CHILDREN | {'pgs','mpr_snapshots','period_locks'} and e['action']=='delete']))
            for rel in plan['files']:
                z.write(folder / 'files' / rel, 'attachments/' + rel)
            z.writestr('README.txt', 'Read-only archive. Original PG/member IDs retained. Active dashboards exclude archived records. Import only via an approved recovery process. No login credentials included.\n')
        archive.chmod(0o600)
        with archive.open('rb') as f: os.fsync(f.fileno())
        sync_dir(folder)
    history = {'_id':operation, 'pg_id':pg['_id'], 'pg_name':name(pg), 'pg_code':pg.get('pg_code') or '',
               'state_id':pg.get('state_id'), 'district_id':pg.get('district_id'), 'block_id':pg.get('block_id'),
               'clf_id':pg.get('clf_id'), 'mode':mode, 'reason':reason, 'reconciliation_reference':reference,
               'actor_id':actor['_id'], 'actor_name':actor.get('username') or actor.get('name') or 'Administrator',
               'deleted_at':now(), 'status':'pending', 'counts':plan['counts'], 'finance_count':plan['finance_count'], 'fees':plan['fees'],
               'financial_warnings_at_deletion':plan['financial_blockers'] if mode=='complete' else [],
               'revoked_user_ids':[e['before']['_id'] for e in plan['rows'] if e['collection']=='users' and e['action']=='delete']}
    # Marker is fsynced before writes; every worker refuses requests if recovery
    # is pending. If killed after commit, recovery simply clears the marker.
    atomic_write(root / 'pending.json', canonical({'operation':operation}).encode())
    try:
        db[HISTORY].insert_one(history)
        # Unlink shared objects, delete children and dedicated account, PG last.
        for e in sorted(plan['rows'], key=lambda x: (x['collection']=='pgs', x['action']!='unlink')):
            coll = db[e['collection']]; q = {'_id':e['before']['_id']}
            if e['action']=='unlink':
                result = coll.replace_one(q, e['after'])
                if result.matched_count != 1: raise DeletionError('An assignment changed during deletion.')
            else:
                if coll.delete_one(q).deleted_count != 1: raise DeletionError('A record changed during deletion.')
        for rel in plan['files']:
            path = uploads / rel
            path.unlink(); sync_dir(path.parent)
        for e in plan['rows']:
            current = db[e['collection']].find_one({'_id':e['before']['_id']})
            if (e['action']=='delete' and current is not None) or (e['action']=='unlink' and canonical(current)!=canonical(e['after'])):
                raise DeletionError('Post-deletion integrity check failed.')
        db[HISTORY].update_one({'_id':operation}, {'$set': {'status':'completed','deleted_at':now()}})
        (root / 'pending.json').unlink(); sync_dir(root)
    except Exception:
        recover(root, db, uploads)
        raise
    return operation


def csrf_token():
    if not session.get('_pg_delete_csrf'):
        session['_pg_delete_csrf'] = secrets.token_urlsafe(32)
    return session['_pg_delete_csrf']


@bp.route('/<pg_id>/delete', methods=['GET','POST'])
@roles_required('ADMIN','SUPER_ADMIN')
def delete_pg(pg_id):
    db = current_app.mongo_db
    actor = active_actor(db)
    if not enabled():
        abort(503, 'PG deletion is disabled on this deployment.')
    pg = scoped_pg(db, actor, pg_id)
    if request.method == 'POST':
        if not hmac.compare_digest(str(session.get('_pg_delete_csrf') or ''), request.form.get('csrf_token','')) or not session.get('_pg_delete_csrf'):
            abort(403)
    try:
        plan = plan_deletion(db, pg, upload_root(current_app))
    except DeletionError as exc:
        flash(str(exc), 'danger'); return redirect(url_for('master_data.manage_pgs'))
    if request.method == 'POST':
        mode = request.form.get('mode')
        reason = (request.form.get('reason') or '').strip()
        expected = ('DELETE ALL ' if mode=='complete' else 'DELETE ') + str(name(pg)).strip()
        errors = []
        if mode not in ('preserve','complete'): errors.append('Choose a deletion type.')
        if not hmac.compare_digest(plan['digest'],request.form.get('digest','')): errors.append('Records changed since preview. Review the new impact before confirming again.')
        if not reason or len(reason)>1000: errors.append('Enter a deletion reason (maximum 1000 characters).')
        if request.form.get('confirmation','').strip() != expected: errors.append('Typed confirmation does not match.')
        if request.form.get('acknowledge') != 'yes': errors.append('Confirm that you reviewed the impact.')
        errors.extend(plan['blockers'])
        if errors:
            for error in errors[:15]: flash(error, 'danger')
        else:
            try:
                operation = execute(db, private_root(current_app), upload_root(current_app), pg, actor, plan, mode, reason, '')
            except Exception:
                current_app.logger.exception('PG deletion failed; recovery status must be checked')
                flash('Deletion failed. The recovery journal will prevent further writes if rollback is incomplete.', 'danger')
                return redirect(url_for('master_data.manage_pgs'))
            try:
                from app.services.activity_log import record_event
                record_event(db, action='pg_delete', title='Producer Group deleted', category='operations',
                             severity='critical', actor=actor, entity='pg', entity_id=pg['_id'],
                             detail=f'Mode: {mode}; deletion audit ID: {operation}')
            except Exception:
                # Dedicated deletion history is already durable. Do not make
                # an optional activity feed failure look like deletion failure.
                current_app.logger.exception('PG deletion activity feed recording failed')
            flash('PG removed. Financial archive preserved.' if mode=='preserve' else 'PG and its active records deleted.', 'success')
            return redirect(url_for('master_data.manage_pgs', tab='archive' if mode=='preserve' else 'history'))
    return render_template('pg_delete_review.html', pg=pg, pg_name=name(pg), plan=plan, csrf_token=csrf_token())


@bp.get('/archive/<operation>/download')
@roles_required('ADMIN','SUPER_ADMIN')
def download_archive(operation):
    db=current_app.mongo_db; actor=active_actor(db)
    op=oid(operation)
    row=db[HISTORY].find_one({'_id':op,'status':'completed','mode':'preserve',**scope_query(actor)}) if op else None
    if not row: abort(404)
    path=private_root(current_app) / str(op) / 'financial_archive.zip'
    if not path.is_file() or path.is_symlink(): abort(404)
    response=send_file(path, as_attachment=True, download_name=f'PG_financial_archive_{row["pg_id"]}.zip')
    response.headers['Cache-Control']='no-store, private'
    return response


def guard_deleted_context(db):
    """Reject stale credentials/PG references even in legacy web/mobile routes."""
    payload = dict(session) if session.get('user_id') else {}
    bearer = request.headers.get('Authorization','')
    if bearer.startswith('Bearer '):
        try:
            token = jwt.decode(bearer[7:],current_app.config['JWT_SECRET_KEY'],algorithms=['HS256'])
        except jwt.InvalidTokenError:
            token = {}
        if token:
            # Both credentials may be present; never let a stale JWT bypass
            # the revocation check through a different session.
            if payload and str(payload.get('user_id')) != str(token.get('user_id')):
                abort(401,'Conflicting authentication credentials.')
            payload = token
    if not payload: return
    uid = oid(payload.get('user_id'))
    if uid and db[HISTORY].find_one({'status':'completed','revoked_user_ids':{'$in':variants([uid])}}, {'_id':1}):
        session.clear(); abort(401,'This PG login has been removed.')
    refs = list(referenced_values(payload, SINGLE_FIELDS+ARRAY_FIELDS))
    if session.get('user_id'):
        refs.extend(referenced_values(dict(session), SINGLE_FIELDS+ARRAY_FIELDS))
    values = variants([v for v in refs if oid(v)])
    gone = {str(x['pg_id']) for x in db[HISTORY].find({'status':'completed','pg_id':{'$in':values}}, {'pg_id':1})} if values else set()
    if gone:
        if bearer or payload.get('role')=='PG_DATA_ENTRY':
            session.clear(); abort(401,'PG assignments changed; sign in again.')
        for field in SINGLE_FIELDS:
            if str(session.get(field)) in gone: session.pop(field,None)
        session.pop('active_pg_name',None)
        for field in ARRAY_FIELDS:
            if isinstance(session.get(field),list): session[field]=[v for v in session[field] if str(v) not in gone]
        if session.get('role')=='CADRE_CC' and not session.get('pg_id') and session.get('assigned_pg_ids'):
            session['pg_id']=session['assigned_pg_ids'][0]
    if request.endpoint and not request.endpoint.startswith('pg_deletion.'):
        sources = [request.view_args or {}, request.args]
        if request.is_json:
            body=request.get_json(silent=True)
            if isinstance(body,dict): sources.append(body)
        elif request.method in ('POST','PUT','PATCH','DELETE') and request.mimetype=='application/x-www-form-urlencoded':
            sources.append(request.form)
        explicit = variants([oid(src.get(key)) for src in sources for key in ('pg_id','pgId','active_pg_id') if oid(src.get(key))])
        if explicit and db[HISTORY].find_one({'status':'completed','pg_id':{'$in':explicit}},{'_id':1}):
            abort(404,'This PG is no longer active.')


def init_app(app):
    app.register_blueprint(bp)
    app.config['PG_DELETION_ENABLED'] = os.getenv('PG_DELETION_ENABLED','0').lower() not in ('0','false','no')
    app.config['PG_DELETION_PRIVATE_DIR'] = os.getenv('PG_DELETION_PRIVATE_DIR')
    @app.before_request
    def _pg_deletion_gate():
        if request.endpoint == 'static': return
        root_path = Path(app.config.get('PG_DELETION_PRIVATE_DIR') or (Path(app.instance_path) / 'pg_deletion_private'))
        if fcntl is not None and (enabled() or root_path.exists()):
            try:
                root = private_root(app)
                cm=locked(root, exclusive=request.endpoint=='pg_deletion.delete_pg' and request.method=='POST')
                cm.__enter__(); g._pg_delete_lock=cm
                if (root/'pending.json').exists(): abort(503,'PG deletion recovery is pending. Contact the server administrator.')
            except DeletionError as exc:
                abort(503,str(exc))
        elif (root_path/'pending.json').exists():
            abort(503,'PG deletion recovery is pending on an unsupported host.')
        guard_deleted_context(app.mongo_db)
    @app.teardown_request
    def _release_pg_deletion_gate(error):
        cm=g.pop('_pg_delete_lock',None)
        if cm: cm.__exit__(None,None,None)
    @app.cli.command('recover-pg-deletion')
    def _recover_pg_deletion():
        """Recover interrupted PG deletion (run on the same single app host)."""
        root=private_root(app)
        with locked(root,exclusive=True):
            result=recover(root,app.mongo_db,upload_root(app))
        click.echo('Recovery checked; pending operation resolved.' if result else 'No pending deletion.')
