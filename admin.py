
# admin.py — Self-contained: transfer logic built-in, no external imports needed
import logging
import requests as _requests
from flask import Blueprint, request, jsonify, current_app
from datetime import datetime, timedelta
from models import db, User, Transaction, Profit, WithdrawalRequest
from sqlalchemy import func
from flask_jwt_extended import jwt_required, get_jwt_identity
from functools import wraps

logger = logging.getLogger(__name__)
admin_bp = Blueprint('admin', __name__, url_prefix='/api/admin')
ADMIN_EMAILS = ['admin@cheap4u.com', 'muhammadibrahim3766@gmail.com']

# Mobile money banks — skip Paystack account resolve for these
SKIP_VERIFY_BANKS = {
    '100004', '999991', '50515', '090267', '566', '526', '101', '110005'
}


def admin_required(f):
    @wraps(f)
    @jwt_required()
    def decorated(*args, **kwargs):
        user_id = int(get_jwt_identity())
        user = User.query.get(user_id)
        if not user:
            return jsonify({'status': 'error', 'message': 'User not found'}), 404
        if user.role != 'admin' and user.email not in ADMIN_EMAILS:
            return jsonify({'status': 'error', 'message': 'Admin access required'}), 403
        if not user.is_active:
            return jsonify({'status': 'error', 'message': 'Account is blocked'}), 403
        return f(*args, **kwargs)
    return decorated


# ── Paystack transfer helpers (built-in — no external file needed) ────
def _ps(method, path, secret, data=None):
    headers = {'Authorization': f'Bearer {secret}', 'Content-Type': 'application/json'}
    url = f'https://api.paystack.co{path}'
    try:
        r = _requests.get(url, headers=headers, timeout=30) if method == 'GET' \
            else _requests.post(url, json=data, headers=headers, timeout=30)
        result = r.json()
        return result.get('status', False), result
    except Exception as e:
        return False, {'message': str(e)}


def _resolve_account(secret, account_number, bank_code):
    if str(bank_code) in SKIP_VERIFY_BANKS:
        return f'Account {account_number}'
    ok, result = _ps('GET',
        f'/bank/resolve?account_number={account_number}&bank_code={bank_code}', secret)
    return result['data']['account_name'] if ok else None


def _create_recipient(secret, account_number, bank_code, account_name):
    ok, result = _ps('POST', '/transferrecipient', secret, {
        'type': 'nuban', 'name': account_name,
        'account_number': account_number,
        'bank_code': str(bank_code), 'currency': 'NGN',
    })
    if ok:
        return result['data']['recipient_code']
    logger.error(f'Recipient failed [{bank_code}/{account_number}]: {result}')
    return None, result.get('message', 'Unknown error')


def _do_transfer(secret, recipient_code, amount, reason, reference):
    ok, result = _ps('POST', '/transfer', secret, {
        'source': 'balance', 'reason': reason,
        'amount': int(amount * 100),
        'recipient': recipient_code, 'reference': reference,
    })
    return (True, result['data']) if ok else (False, result.get('message', 'Transfer failed'))


# ── Routes ─────────────────────────────────────────────────────────────
@admin_bp.route('/promote', methods=['POST'])
def promote_to_admin():
    data = request.get_json() or {}
    if data.get('secret') != 'cheap4u-admin-setup-2024':
        return jsonify({'status': 'error', 'message': 'Invalid secret'}), 403
    email = (data.get('email') or '').lower()
    user = User.query.filter(func.lower(User.email) == email).first()
    if not user:
        return jsonify({'status': 'error', 'message': 'User not found'}), 404
    user.role = 'admin'
    db.session.commit()
    return jsonify({'status': 'success', 'message': f'{email} is now admin'})


@admin_bp.route('/exam-pin/products', methods=['GET'])
@admin_required
def exam_pin_products():
    """
    GET /api/admin/exam-pin/products
    Diagnostics for the CheapDataHub exam-PIN integration: the provider's raw
    products reply, the product picked for each exam, and the price users pay.
    """
    from cheapdatahub import (cheapdatahub_request, normalize_exam_products, _exam_overrides,
                              exam_unit_selling_price, PROFIT_MARGIN_EXAM_PIN)
    raw = cheapdatahub_request("exam-pin/products/", method="GET", timeout=20)
    chosen = normalize_exam_products(raw, _exam_overrides())
    return jsonify({
        'status': 'success',
        'data': {
            'margin_percent': PROFIT_MARGIN_EXAM_PIN,
            'chosen': {e: {**p, 'user_price_per_pin': exam_unit_selling_price(p['unit_cost'])}
                       for e, p in chosen.items()},
            'raw_provider_reply': raw,
        },
    })


@admin_bp.route('/users', methods=['GET'])
@admin_required
def get_all_users():
    users = User.query.order_by(User.created_at.desc()).all()
    return jsonify({
        'status': 'success',
        'data': [{
            'id': u.id, 'name': u.name, 'email': u.email, 'phone': u.phone,
            'wallet_balance': round(u.wallet_balance, 2),
            'referral_balance': round(u.referral_balance, 2),
            'referral_code': u.referral_code,
            'is_active': u.is_active, 'is_verified': u.is_verified, 'role': u.role,
            'created_at': u.created_at.isoformat() if u.created_at else None,
            'last_login': u.last_login.isoformat() if u.last_login else None,
            # PIN STATUS ONLY — never the PIN itself. Both PINs are bcrypt
            # hashed (one-way); there is no operation, admin or otherwise,
            # that recovers the original digits from a hash — that's the
            # whole point of hashing them in the first place, and it's not
            # something this endpoint (or any endpoint) can be made to do
            # without storing PINs in plaintext, which would undo that
            # security property for every user account. What IS useful and
            # safe to expose for support purposes: whether each PIN has
            # been set at all, when, and whether it's currently locked from
            # too many wrong attempts.
            'login_pin_set':                 bool(u.login_pin_hash),
            'login_pin_set_at':               u.login_pin_set_at.isoformat() if u.login_pin_set_at else None,
            'login_pin_locked':               bool(u.login_pin_locked_until and u.login_pin_locked_until > datetime.utcnow()),
            'transaction_pin_set':            bool(u.transaction_pin_hash),
            'transaction_pin_set_at':         u.transaction_pin_set_at.isoformat() if u.transaction_pin_set_at else None,
            'transaction_pin_locked':         bool(u.transaction_pin_locked_until and u.transaction_pin_locked_until > datetime.utcnow()),
            'virtual_account_number':         u.virtual_account_number,
            'virtual_bank_name':              u.virtual_bank_name,
        } for u in users]
    })


@admin_bp.route('/users/<int:user_id>/block', methods=['POST'])
@admin_required
def block_user(user_id):
    user = User.query.get_or_404(user_id)
    user.is_active = False
    db.session.commit()
    return jsonify({'status': 'success', 'message': f'User {user.email} blocked'})


@admin_bp.route('/users/<int:user_id>/unblock', methods=['POST'])
@admin_required
def unblock_user(user_id):
    user = User.query.get_or_404(user_id)
    user.is_active = True
    db.session.commit()
    return jsonify({'status': 'success', 'message': f'User {user.email} unblocked'})


@admin_bp.route('/transactions', methods=['GET'])
@admin_required
def get_all_transactions():
    query = Transaction.query.join(User, Transaction.user_id == User.id, isouter=True)
    if request.args.get('service_type'):
        query = query.filter(Transaction.service_type == request.args['service_type'])
    if request.args.get('status'):
        query = query.filter(Transaction.status == request.args['status'])
    txns = query.order_by(Transaction.created_at.desc()).limit(1000).all()
    return jsonify({
        'status': 'success',
        'data': [{
            'id': t.id,
            'user': {'id': t.user.id if t.user else None,
                     'name': t.user.name if t.user else 'Guest',
                     'email': t.user.email if t.user else None},
            'reference': t.reference, 'type': t.type,
            'service_type': t.service_type, 'amount': t.amount,
            'profit': t.profit, 'status': t.status,
            'created_at': t.created_at.isoformat(), 'details': t.details,
        } for t in txns]
    })


# ── Bank transfers (wallet -> any Nigerian bank, see bank_transfer.py) ─────
def _bt_row(t):
    from bank_transfer import needs_manual_review
    d = t.details or {}
    return {
        'id': t.id,
        'reference': t.reference,
        'status': t.status,
        'user': {'id': t.user.id if t.user else None,
                 'name': t.user.name if t.user else 'Unknown',
                 'email': t.user.email if t.user else None},
        'recipient_name': d.get('account_name'),
        'bank_name': d.get('bank_name'),
        'account_number': d.get('account_number'),
        'name_verified': bool(d.get('name_verified')),
        'amount': d.get('recipient_amount'),
        'fee': d.get('fee'),
        'total_charged': t.amount,
        'profit': t.profit or 0.0,
        'narration': d.get('narration', ''),
        'refunded': bool(d.get('refunded')),
        'transfer_code': d.get('transfer_code'),
        'needs_review': needs_manual_review(t),
        'audit': d.get('audit', []),
        'created_at': t.created_at.isoformat() if t.created_at else None,
    }


@admin_bp.route('/bank-transfers', methods=['GET'])
@admin_required
def admin_list_bank_transfers():
    """List bank transfers. ?status=pending|success|failed|reversed|review
    &q=<reference / account number / recipient name / user email>&limit=&page="""
    from bank_transfer import needs_manual_review
    status = (request.args.get('status') or '').strip().lower()
    q = (request.args.get('q') or '').strip()
    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 200))
        page = max(1, int(request.args.get('page', 1)))
    except (TypeError, ValueError):
        limit, page = 50, 1

    query = Transaction.query.filter(Transaction.type == 'bank_transfer')
    if status in ('pending', 'success', 'failed', 'reversed'):
        query = query.filter(Transaction.status == status)
    # Searching (reference / account number / recipient / user) and the
    # "review" filter look inside the JSON details, so they scan the newest
    # 5000 transfers in Python; the plain list is paged in SQL.
    if q or status == 'review':
        rows = query.order_by(Transaction.created_at.desc()).limit(5000).all()
    else:
        rows = query.order_by(Transaction.created_at.desc()).limit(limit).offset((page - 1) * limit).all()

    out = []
    for t in rows:
        row = _bt_row(t)
        if q:
            ql = q.lower()
            hit = (ql in (t.reference or '').lower()
                   or ql in (row['account_number'] or '')
                   or ql in (row['recipient_name'] or '').lower()
                   or ql in (row['user']['email'] or '').lower()
                   or ql in (row['user']['name'] or '').lower())
            if not hit:
                continue
        if status == 'review' and not row['needs_review']:
            continue
        out.append(row)
    if q or status == 'review':
        out = out[(page - 1) * limit: page * limit]
    return jsonify({'status': 'success', 'data': out})


@admin_bp.route('/bank-transfers/summary', methods=['GET'])
@admin_required
def admin_bank_transfer_summary():
    from bank_transfer import needs_manual_review, _day_start_utc, REVIEW_AFTER_MINUTES
    secret = (current_app.config.get('PAYSTACK_SECRET_KEY', '') or '').strip()
    rows = Transaction.query.filter(Transaction.type == 'bank_transfer').all()
    day_start = _day_start_utc()

    def blank():
        return {'count': 0, 'amount': 0.0, 'fees': 0.0}
    by_status = {s: blank() for s in ('success', 'pending', 'failed', 'reversed')}
    today = blank()
    review = []
    profit = 0.0
    for t in rows:
        d = t.details or {}
        b = by_status.setdefault(t.status, blank())
        b['count'] += 1
        b['amount'] += float(d.get('recipient_amount') or 0)
        b['fees'] += float(d.get('fee') or 0)
        if t.status == 'success':
            profit += float(t.profit or 0)
            if t.created_at and t.created_at >= day_start:
                today['count'] += 1
                today['amount'] += float(d.get('recipient_amount') or 0)
                today['fees'] += float(d.get('fee') or 0)
        if needs_manual_review(t):
            review.append(t.reference)
    for b in list(by_status.values()) + [today]:
        b['amount'] = round(b['amount'], 2)
        b['fees'] = round(b['fees'], 2)
    mode = 'not_configured'
    if secret:
        mode = 'test' if secret.startswith('sk_test') else 'live' if secret.startswith('sk_live') else 'unknown'
    return jsonify({'status': 'success', 'data': {
        'by_status': by_status,
        'today_successful': today,
        'total_profit': round(profit, 2),
        'needs_review_count': len(review),
        'needs_review_references': review[:50],
        'review_after_minutes': REVIEW_AFTER_MINUTES,
        'paystack_mode': mode,
    }})


@admin_bp.route('/bank-transfers/recheck', methods=['POST'])
@admin_required
def admin_recheck_bank_transfers():
    """Ask Paystack about every old pending transfer (or one: {"reference": ...})."""
    from bank_transfer import reconcile_all_pending, _settle_from_paystack
    ref = ((request.get_json(silent=True) or {}).get('reference') or '').strip()
    if ref:
        t = Transaction.query.filter_by(reference=ref, type='bank_transfer').first()
        if not t:
            return jsonify({'status': 'error', 'message': 'Transfer not found'}), 404
        if t.status == 'pending':
            _settle_from_paystack(t)
            db.session.refresh(t)
        return jsonify({'status': 'success', 'data': _bt_row(t)})
    checked = reconcile_all_pending()
    return jsonify({'status': 'success', 'message': f'Re-checked {checked} pending transfer(s)',
                    'data': {'checked': checked}})


@admin_bp.route('/profit', methods=['GET'])
@admin_required
def get_profit_summary():
    pt = float(db.session.query(func.sum(Profit.amount)).scalar() or 0)
    tt = float(db.session.query(func.sum(Transaction.profit)).filter(
        Transaction.status == 'success').scalar() or 0)
    total = max(pt, tt)
    withdrawn = float(db.session.query(func.sum(WithdrawalRequest.amount)).filter(
        WithdrawalRequest.status == 'completed').scalar() or 0)
    available = round(total - withdrawn, 2)

    cats = {'airtime': 0.0, 'data': 0.0, 'electricity': 0.0, 'cable_tv': 0.0, 'exam_pin': 0.0}
    for cat, amt in db.session.query(Profit.category, func.sum(Profit.amount)).group_by(Profit.category).all():
        # FIX: previously `if cat in cats` silently dropped any category
        # not in the hardcoded list above (e.g. 'spin_fee') from this
        # breakdown entirely, even though it was correctly counted in the
        # total. Every real category now shows up here.
        cats[cat] = round(float(amt), 2)
    if pt == 0 and tt > 0:
        for svc, amt in db.session.query(Transaction.service_type, func.sum(Transaction.profit)).filter(
            Transaction.status == 'success', Transaction.profit > 0).group_by(Transaction.service_type).all():
            if svc in cats:
                cats[svc] = round(float(amt), 2)

    return jsonify({'status': 'success', 'data': {
        'total_profit': round(total, 2), 'total_withdrawn': round(withdrawn, 2),
        'available_balance': available, 'total_available': available,
        'total_earned': round(total, 2),
        'by_category': cats, 'profit_by_category': cats,
    }})


@admin_bp.route('/wallet-summary', methods=['GET'])
@admin_required
def get_wallet_summary():
    return jsonify({'status': 'success', 'data': {
        'total_money_in_system': round(float(db.session.query(func.sum(User.wallet_balance)).scalar() or 0), 2),
        'total_profit': round(float(db.session.query(func.sum(Profit.amount)).scalar() or 0), 2),
        'available_profit': round(float(db.session.query(func.sum(Profit.amount)).scalar() or 0) -
            float(db.session.query(func.sum(WithdrawalRequest.amount)).filter(
                WithdrawalRequest.status == 'completed').scalar() or 0), 2),
    }})


@admin_bp.route('/stats', methods=['GET'])
@admin_required
def get_sales_stats():
    today = datetime.utcnow().date()
    def stats_for(start, end):
        rows = db.session.query(
            Transaction.service_type, func.sum(Transaction.amount),
            func.sum(Transaction.profit), func.count(Transaction.id)
        ).filter(Transaction.created_at >= start, Transaction.created_at < end,
                 Transaction.status == 'success').group_by(Transaction.service_type).all()
        result = {s: {'sales': 0.0, 'profit': 0.0, 'count': 0}
                  for s in ('airtime','data','electricity','cable_tv','exam_pin','wallet_funding','transfer_to_bank')}
        for svc, sales, profit, count in rows:
            if svc in result:
                result[svc] = {'sales': round(float(sales or 0), 2),
                               'profit': round(float(profit or 0), 2), 'count': count}
        return result

    ds = datetime.combine(today, datetime.min.time())
    return jsonify({'status': 'success', 'data': {
        'daily':   stats_for(ds, ds + timedelta(days=1)),
        'weekly':  stats_for(ds - timedelta(days=6), ds + timedelta(days=1)),
        'monthly': stats_for(datetime(today.year, today.month, 1),
                             datetime(today.year + (1 if today.month == 12 else 0),
                                      1 if today.month == 12 else today.month + 1, 1)),
    }})


@admin_bp.route('/profit/withdraw', methods=['POST'])
@admin_required
def request_withdrawal():
    user_id = int(get_jwt_identity())
    user    = User.query.get(user_id)
    data    = request.get_json() or {}

    try:
        amount = float(data.get('amount', 0))
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'message': 'Invalid amount'}), 400

    if amount < 100:
        return jsonify({'status': 'error', 'message': 'Minimum withdrawal is ₦100'}), 400
    if amount > 500_000:
        return jsonify({'status': 'error', 'message': 'Maximum is ₦500,000'}), 400

    pt = float(db.session.query(func.sum(Profit.amount)).scalar() or 0)
    tt = float(db.session.query(func.sum(Transaction.profit)).filter(
        Transaction.status == 'success').scalar() or 0)
    gross = max(pt, tt)
    withdrawn = float(db.session.query(func.sum(WithdrawalRequest.amount)).filter(
        WithdrawalRequest.status == 'completed').scalar() or 0)
    available = gross - withdrawn

    if amount > available:
        return jsonify({'status': 'error',
                        'message': f'Insufficient profit. Available: ₦{available:,.2f}'}), 400

    bd             = data.get('bank_details', {})
    account_number = bd.get('account_number', '').strip()
    bank_code      = bd.get('bank_code', '').strip()

    if not account_number or not bank_code:
        return jsonify({'status': 'error',
                        'message': 'Account number and bank are required'}), 400

    secret = current_app.config.get('PAYSTACK_SECRET_KEY', '').strip()

    # Step 1: Resolve account name (skip for mobile money banks)
    account_name = _resolve_account(secret, account_number, bank_code)
    if not account_name:
        return jsonify({'status': 'error',
                        'message': 'Could not verify account number. Check details and try again.'}), 400

    # Step 2: Create withdrawal record
    withdrawal = WithdrawalRequest(
        user_id=user.id, amount=amount,
        bank_name=bd.get('bank_name', ''),
        account_number=account_number,
        account_name=account_name,
        status='pending',
    )
    db.session.add(withdrawal)
    db.session.flush()

    ref = f"WDL_{int(datetime.utcnow().timestamp())}_{user.id}"
    txn = Transaction(
        user_id=user.id, reference=ref, type='withdrawal',
        service_type='profit_withdrawal', amount=amount,
        status='pending', details={'withdrawal_id': withdrawal.id},
    )
    db.session.add(txn)
    db.session.commit()

    # Step 3: Create transfer recipient
    recipient_result = _create_recipient(secret, account_number, bank_code, account_name)
    if isinstance(recipient_result, tuple):
        recipient_code, recipient_err = recipient_result
        withdrawal.status = 'failed'
        txn.status = 'failed'
        db.session.commit()
        return jsonify({'status': 'error',
                        'message': f'Bank recipient error: {recipient_err}'}), 500
    recipient_code = recipient_result
    if not recipient_code:
        withdrawal.status = 'failed'
        txn.status = 'failed'
        db.session.commit()
        return jsonify({'status': 'error',
                        'message': 'Failed to set up bank recipient. Try again.'}), 500

    # Step 4: Send the money
    success, result = _do_transfer(secret, recipient_code, amount,
                                   reason=f'Cheap4u profit withdrawal #{withdrawal.id}',
                                   reference=ref)
    if not success:
        withdrawal.status = 'failed'
        txn.status = 'failed'
        db.session.commit()
        return jsonify({'status': 'error', 'message': f'Transfer failed: {result}'}), 500

    transfer_status = result.get('status', 'pending')
    if transfer_status == 'success':
        withdrawal.status = 'completed'
        txn.status = 'success'
        msg = f'₦{amount:,.2f} sent to {account_name} successfully!'
    else:
        withdrawal.status = 'processing'
        txn.status = 'processing'
        msg = f'₦{amount:,.2f} transfer initiated to {account_name}. Processing...'

    withdrawal.processed_at = datetime.utcnow()
    db.session.commit()

    return jsonify({'status': 'success', 'message': msg,
                    'data': {'withdrawal_id': withdrawal.id,
                             'transfer_status': transfer_status,
                             'account_name': account_name}})


@admin_bp.route('/withdraw', methods=['POST'])
@admin_required
def request_withdrawal_legacy():
    return request_withdrawal()


@admin_bp.route('/banks', methods=['GET'])
@admin_required
def list_banks():
    secret = current_app.config.get('PAYSTACK_SECRET_KEY', '').strip()
    ok, result = _ps('GET', '/bank?country=nigeria&perPage=100', secret)
    banks = result['data'] if ok else []
    return jsonify({'status': 'success',
                    'data': [{'name': b['name'], 'code': b['code']} for b in banks]})


@admin_bp.route('/withdraw/<int:withdrawal_id>/approve', methods=['POST'])
@admin_required
def approve_withdrawal(withdrawal_id):
    w = WithdrawalRequest.query.get_or_404(withdrawal_id)
    if w.status != 'pending':
        return jsonify({'status': 'error', 'message': 'Already processed'}), 400
    w.status = 'completed'
    w.processed_at = datetime.utcnow()
    txn = Transaction.query.filter(
        Transaction.user_id == w.user_id,
        Transaction.type == 'withdrawal',
        Transaction.details['withdrawal_id'].astext == str(w.id)
    ).first()
    if txn:
        txn.status = 'success'
    db.session.commit()
    return jsonify({'status': 'success', 'message': f'Withdrawal #{withdrawal_id} approved'})


@admin_bp.route('/withdrawals', methods=['GET'])
@admin_required
def list_withdrawals():
    status = request.args.get('status')
    query = WithdrawalRequest.query.join(User)
    if status:
        query = query.filter(WithdrawalRequest.status == status)
    ws = query.order_by(WithdrawalRequest.created_at.desc()).all()
    return jsonify({'status': 'success', 'data': [{
        'id': w.id,
        'user': {'id': w.user.id, 'name': w.user.name, 'email': w.user.email},
        'amount': round(w.amount, 2), 'bank_name': w.bank_name,
        'account_number': w.account_number, 'account_name': w.account_name,
        'status': w.status, 'created_at': w.created_at.isoformat(),
        'processed_at': w.processed_at.isoformat() if w.processed_at else None,
    } for w in ws]})
