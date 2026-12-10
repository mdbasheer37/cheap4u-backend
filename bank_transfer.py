# bank_transfer.py — Wallet → any Nigerian bank account (via Paystack Transfers)
#
# Flow for one transfer (POST /api/bank-transfer/send):
#   0. Replay check: the app sends a client_ref (one per confirmed transfer,
#      re-used on retries). If that transfer already exists we just return it —
#      this is what makes a double-tap / retry after a timeout harmless.
#   1. Verify the transaction PIN server-side.
#   2. Validate the bank against Paystack's live list, resolve the destination
#      account name with Paystack, create the Paystack transfer recipient.
#   3. Lock the user's wallet row, re-check balance / limits / duplicates, debit
#      (amount + our fee) and save a PENDING transaction BEFORE calling
#      Paystack, so the money can never be spent twice.
#   4. Ask Paystack to send the money (using our own unique reference).
#        - definitively rejected by Paystack  -> refund the wallet, mark failed
#        - accepted ("pending")               -> stays pending until Paystack's
#                                                webhook says success / failed
#        - timeout / network error / HTTP 5xx -> stays pending (the transfer may
#                                                have gone through); it is
#                                                settled later by the webhook or
#                                                by /status — NEVER refunded
#                                                blindly
#   5. Webhook events transfer.success / transfer.failed / transfer.reversed
#      (handled in handle_transfer_event, called from payment.py) finish the
#      job. Every settlement step locks the transaction row and is idempotent:
#      a wallet is never refunded twice and never credited by a stale signal.
#
# Transaction statuses stored in Transaction.status for bank transfers:
#   pending | success | failed | reversed
#
# IMPORTANT (Paystack dashboard):
#   * Only a *registered* (not "starter") Paystack business can use Transfers.
#   * Developers → Transfer approvals → "Confirm transfers before sending"
#     (OTP) must be OFF, otherwise Paystack waits for an OTP nobody can enter.
#   * Your Paystack BALANCE must hold enough money to pay out transfers.
#   * If you enabled IP whitelisting in Paystack, Render's outbound IPs must
#     be on that list (or leave whitelisting off).

import os
import re
import time
import uuid
import hashlib
import logging
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta

import requests
from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import jwt_required, get_jwt_identity, verify_jwt_in_request
from flask_limiter.util import get_remote_address
from sqlalchemy.exc import IntegrityError

from models import db, User, Transaction, Profit
from extensions import limiter

logger = logging.getLogger(__name__)


# ── Rate-limit key: per logged-in user (falls back to IP) ───────────────────
def _rl_key():
    try:
        verify_jwt_in_request(optional=True)
        ident = get_jwt_identity()
        if ident:
            return f'bt-user-{ident}'
    except Exception:
        pass
    return get_remote_address()


# ── Auth helpers (self-contained, same rules as routes.py) ──────────────────
def _get_user():
    """Return (user, error_response) from the JWT identity."""
    try:
        user_id = int(get_jwt_identity())
    except (TypeError, ValueError):
        return None, (jsonify({'status': 'error', 'message': 'Invalid token'}), 401)
    user = User.query.get(user_id)
    if not user:
        return None, (jsonify({'status': 'error', 'message': 'User not found'}), 404)
    if not user.is_active:
        return None, (jsonify({'status': 'error', 'message': 'Account is blocked'}), 403)
    return user, None


def _verify_pin(user, pin):
    """Server-side transaction PIN check (PIN or 'bio:<token>' fingerprint approval)."""
    if not pin:
        return False, 'PIN is required'
    result = user.check_transaction_auth(pin)
    db.session.commit()
    if result == 'ok':
        return True, None
    if result == 'bio_invalid':
        return False, 'Fingerprint approval is no longer valid. Please enter your PIN.'
    if result == 'locked':
        minutes = max(1, user.transaction_pin_lock_remaining() // 60)
        return False, f'Too many incorrect attempts. Try again in {minutes} minute(s).'
    if result == 'not_set':
        return False, 'No transaction PIN set. Please set one first.'
    return False, 'Incorrect transaction PIN'


bank_transfer_bp = Blueprint('bank_transfer', __name__, url_prefix='/api/bank-transfer')


# ── Settings (override with environment variables on Render if needed) ──────
def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def _env_bool(name, default=True):
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ('0', 'false', 'no', 'off', '')


# Kill-switch: set BANK_TRANSFER_ENABLED=false on Render to stop new transfers
# instantly (existing pending transfers still settle).
def transfers_enabled():
    return _env_bool('BANK_TRANSFER_ENABLED', True)


MIN_AMOUNT   = _env_float('BANK_TRANSFER_MIN', 100)
MAX_AMOUNT   = _env_float('BANK_TRANSFER_MAX', 200000)      # per transfer
DAILY_LIMIT  = _env_float('BANK_TRANSFER_DAILY_LIMIT', 500000)
# A pending transfer older than this is flagged for manual investigation.
REVIEW_AFTER_MINUTES = _env_float('BANK_TRANSFER_REVIEW_MINUTES', 30)

# What the USER pays on top of the amount: (up_to_amount, fee).
FEE_TIERS = [
    (5000,         _env_float('BANK_TRANSFER_FEE_TIER1', 30)),
    (50000,        _env_float('BANK_TRANSFER_FEE_TIER2', 50)),
    (float('inf'), _env_float('BANK_TRANSFER_FEE_TIER3', 80)),
]

# What PAYSTACK charges us per transfer (used only to record our profit).
# Check Paystack's current pricing and override on Render if it changes.
PAYSTACK_FEE_TIERS = [
    (5000,         _env_float('PAYSTACK_TRANSFER_FEE_TIER1', 10)),
    (50000,        _env_float('PAYSTACK_TRANSFER_FEE_TIER2', 25)),
    (float('inf'), _env_float('PAYSTACK_TRANSFER_FEE_TIER3', 50)),
]

# Banks where Paystack often can't resolve the account name. We still TRY to
# resolve them; only if that fails may the user continue — after an explicit
# "name could not be verified" confirmation (server-enforced, see /send).
# Override with BANK_TRANSFER_SKIP_VERIFY_CODES="100004,999991,..." if needed.
_DEFAULT_SKIP = '100004,999991,50515,090267,090405,110005,566,526,101'
SKIP_VERIFY_BANKS = {c.strip() for c in os.getenv('BANK_TRANSFER_SKIP_VERIFY_CODES', _DEFAULT_SKIP).split(',')
                     if c.strip()}

PAYSTACK_BASE = 'https://api.paystack.co'

# Paystack transfer statuses that mean "this transfer will NOT happen".
_FAILED_STATES = {'failed', 'abandoned', 'rejected', 'blocked'}


def _fee_for(amount, tiers):
    for up_to, fee in tiers:
        if amount <= up_to:
            return fee
    return tiers[-1][1]


def user_fee(amount):
    return round(_fee_for(amount, FEE_TIERS), 2)


def _secret():
    return (current_app.config.get('PAYSTACK_SECRET_KEY', '') or '').strip()


def _kobo(naira):
    return int(round(float(naira or 0) * 100))


def _parse_amount(raw):
    """Strict amount parsing. Rejects NaN/Infinity/negatives/booleans and more
    than 2 decimal places (float('nan') would otherwise slip past every
    < / > comparison below). Returns a float or None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d <= 0:
        return None
    if d != d.quantize(Decimal('0.01')):
        return None
    return float(d.quantize(Decimal('0.01')))


def _day_start_utc():
    """Start of the current day in Nigeria (UTC+1, no DST), as naive UTC."""
    lagos_now = datetime.utcnow() + timedelta(hours=1)
    return lagos_now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)


# ── Paystack helpers ────────────────────────────────────────────────────────
class PaystackNetworkError(Exception):
    """Timeout / connection problem — outcome of the request is unknown."""


def _ps(method, path, data=None):
    """Returns (ok, json). The JSON always carries '_http' (the HTTP status).
    Raises PaystackNetworkError if the request itself could not be completed
    (so callers can avoid refunding blindly)."""
    headers = {'Authorization': f'Bearer {_secret()}', 'Content-Type': 'application/json'}
    url = f'{PAYSTACK_BASE}{path}'
    try:
        if method == 'GET':
            r = requests.get(url, headers=headers, timeout=30)
        else:
            r = requests.post(url, json=data, headers=headers, timeout=30)
    except requests.exceptions.RequestException as e:
        logger.error(f'[BankTransfer] Paystack network error {method} {path}: {e}')
        raise PaystackNetworkError(str(e))
    try:
        body = r.json()
        if not isinstance(body, dict):
            raise ValueError('not an object')
    except ValueError:
        body = {'status': False, 'message': f'Bad response from payment provider (HTTP {r.status_code})'}
    body['_http'] = r.status_code
    return bool(body.get('status')) and 200 <= r.status_code < 300, body


_BANK_CACHE = {'at': 0.0, 'banks': []}
_BANK_CACHE_TTL = 6 * 3600


def _load_banks():
    """Active Nigerian banks straight from Paystack (cached 6h, never hardcoded).
    Uses cursor pagination (use_cursor=true) — without it Paystack only returns
    the first page, which silently hides many banks."""
    now = time.time()
    if _BANK_CACHE['banks'] and now - _BANK_CACHE['at'] < _BANK_CACHE_TTL:
        return _BANK_CACHE['banks']

    banks, seen, cursor = [], set(), None
    complete = False
    for _ in range(15):                              # follow pagination (safety cap)
        path = '/bank?country=nigeria&currency=NGN&use_cursor=true&perPage=100'
        if cursor:
            path += f'&next={cursor}'
        try:
            ok, body = _ps('GET', path)
        except PaystackNetworkError:
            break
        if not ok:
            break
        for b in body.get('data', []) or []:
            code = str(b.get('code', '')).strip()
            name = (b.get('name') or '').strip()
            if not code or not name or code in seen:
                continue
            if b.get('active') is False or b.get('is_deleted'):
                continue
            seen.add(code)
            banks.append({'name': name, 'code': code})
        cursor = (body.get('meta') or {}).get('next')
        if not cursor:
            complete = True
            break

    if banks and (complete or not _BANK_CACHE['banks']):
        banks.sort(key=lambda x: x['name'].lower())
        _BANK_CACHE.update(at=now, banks=banks)
        return banks
    return _BANK_CACHE['banks']                     # stale cache beats nothing


def _resolve(account_number, bank_code):
    """Returns (account_name | None, verified: bool)."""
    try:
        ok, body = _ps('GET', f'/bank/resolve?account_number={account_number}&bank_code={bank_code}')
    except PaystackNetworkError:
        return None, False
    if ok and (body.get('data') or {}).get('account_name'):
        return body['data']['account_name'], True
    return None, False


# ── Audit trail (kept inside Transaction.details; top-level reassign so the
#    MutableDict notices the change) ─────────────────────────────────────────
def _audit(txn, event, note=''):
    d = txn.details
    trail = list(d.get('audit') or [])
    trail.append({'t': datetime.utcnow().isoformat(timespec='seconds'), 'e': event, 'n': str(note)[:160]})
    d['audit'] = trail[-40:]


def _flag_review(txn, why):
    txn.details['needs_review'] = True
    txn.details['review_reason'] = why
    _audit(txn, 'flagged_for_review', why)
    logger.error(f'[BankTransfer] {txn.reference} needs manual review: {why}')


# ── Settlement helpers (all idempotent, all lock the transaction row) ───────
def _lock_txn(txn_id):
    return (Transaction.query.filter_by(id=txn_id)
            .with_for_update().populate_existing().first())


def _finalize_success(txn_id, source=''):
    """Mark a transfer successful exactly once and record our profit."""
    txn = _lock_txn(txn_id)
    if not txn:
        return
    d = txn.details
    if txn.status == 'success':
        db.session.rollback()                         # release the lock, nothing to do
        return
    if d.get('refunded'):
        _audit(txn, 'success_after_refund', source)
        _flag_review(txn, 'Paystack reports SUCCESS but the wallet was already refunded')
        db.session.commit()
        return
    txn.status = 'success'
    paystack_fee = _fee_for(d.get('recipient_amount', 0), PAYSTACK_FEE_TIERS)
    profit = round(float(d.get('fee', 0)) - paystack_fee, 2)
    txn.profit = profit
    if profit and not Profit.query.filter_by(transaction_id=txn.id).first():
        db.session.add(Profit(transaction_id=txn.id, user_id=txn.user_id,
                              category='bank_transfer', amount=profit))
    d['settled_at'] = datetime.utcnow().isoformat(timespec='seconds')
    _audit(txn, 'success', source)
    db.session.commit()


def _refund(txn_id, reason, final_status='failed', source=''):
    """Give the wallet its money back exactly once. Returns True if refunded now.

    final_status: 'failed' (transfer never completed) or 'reversed' (Paystack
    reversed it). A 'failed' signal for a transfer already marked successful
    is contradictory, so it is flagged for a human instead of refunded."""
    txn = _lock_txn(txn_id)
    if not txn:
        return False
    d = txn.details
    if d.get('refunded'):
        db.session.rollback()
        return False
    if txn.status == 'success' and final_status == 'failed':
        _audit(txn, 'failed_after_success_ignored', source)
        _flag_review(txn, 'Got a FAILED signal for a transfer already marked successful')
        db.session.commit()
        return False

    user = User.query.filter_by(id=txn.user_id).with_for_update().populate_existing().first()
    if not user:
        _flag_review(txn, 'Cannot refund: user not found')
        db.session.commit()
        return False
    user.wallet_balance = round((user.wallet_balance or 0) + txn.amount, 2)
    txn.status = final_status
    txn.profit = 0.0
    d['refunded'] = True
    d['refunded_at'] = datetime.utcnow().isoformat(timespec='seconds')
    d['refund_amount'] = txn.amount
    d['error'] = reason
    Profit.query.filter_by(transaction_id=txn.id).delete()
    _audit(txn, f'refunded_{final_status}', f'{source}: {reason}')
    db.session.commit()
    logger.info(f'[BankTransfer] refunded ₦{txn.amount:,.2f} for {txn.reference} ({final_status}): {reason}')
    return True


def handle_transfer_event(event_type, data):
    """Called by payment.py's Paystack webhook for transfer.* events.
    Raises on database errors so the webhook answers 5xx and Paystack retries."""
    data = data or {}
    reference = data.get('reference', '')
    if not reference:
        return
    txn = Transaction.query.filter_by(reference=reference, type='bank_transfer').first()
    if not txn:
        return                                       # not one of ours (e.g. admin payouts)

    # Sanity: the amount Paystack reports must be the amount we sent.
    paid = data.get('amount')
    if paid is not None:
        try:
            if int(paid) != _kobo((txn.details or {}).get('recipient_amount')):
                _flag_review(txn, f'Webhook amount mismatch ({paid} kobo vs ours)')
                db.session.commit()
                return
        except (TypeError, ValueError):
            pass

    code = data.get('transfer_code')
    if code and not (txn.details or {}).get('transfer_code'):
        txn.details['transfer_code'] = code
        db.session.commit()

    if event_type == 'transfer.success':
        _finalize_success(txn.id, 'webhook')
    elif event_type == 'transfer.failed':
        _refund(txn.id, 'Transfer could not be completed', 'failed', 'webhook')
    elif event_type == 'transfer.reversed':
        _refund(txn.id, 'Transfer was reversed by the bank', 'reversed', 'webhook')


def _settle_from_paystack(txn):
    """Ask Paystack what really happened to a pending transfer. Only definite
    answers move money; anything unclear leaves the transfer pending."""
    txn_id, reference, created = txn.id, txn.reference, txn.created_at
    expected = _kobo((txn.details or {}).get('recipient_amount'))
    try:
        ok, body = _ps('GET', f'/transfer/verify/{reference}')
    except PaystackNetworkError:
        return
    if not ok:
        # Paystack has never heard of this reference: the request never
        # reached them, so it is safe to refund — but only on a real 404
        # "not found" (NOT on auth errors) and once the request is clearly stale.
        msg = (body.get('message') or '').lower()
        age = (datetime.utcnow() - created).total_seconds() if created else 0
        if body.get('_http') == 404 and 'not found' in msg and age > 600:
            _refund(txn_id, 'Transfer was not received by the payment provider', 'failed', 'verify_not_found')
        else:
            logger.warning(f'[BankTransfer] verify {reference} inconclusive (HTTP {body.get("_http")}): {msg}')
        return
    t = body.get('data') or {}
    if t.get('amount') is not None and int(t['amount']) != expected:
        fresh = _lock_txn(txn_id)
        if fresh:
            _flag_review(fresh, 'Verify amount mismatch with Paystack')
            db.session.commit()
        return
    status = (t.get('status') or '').lower()
    if status == 'success':
        _finalize_success(txn_id, 'verify')
    elif status == 'reversed':
        _refund(txn_id, 'Transfer was reversed by the bank', 'reversed', 'verify')
    elif status in _FAILED_STATES:
        _refund(txn_id, 'Transfer could not be completed', 'failed', f'verify:{status}')


def _reconcile_user_pending(user_id):
    cutoff = datetime.utcnow() - timedelta(minutes=2)
    pending = (Transaction.query
               .filter_by(user_id=user_id, type='bank_transfer', status='pending')
               .filter(Transaction.created_at < cutoff)
               .order_by(Transaction.created_at.desc()).limit(5).all())
    for t in pending:
        try:
            _settle_from_paystack(t)
        except Exception as e:
            logger.error(f'[BankTransfer] reconcile error {t.reference}: {e}')
            db.session.rollback()


def reconcile_all_pending(limit=50):
    """Used by the admin dashboard: re-check every old pending transfer."""
    cutoff = datetime.utcnow() - timedelta(minutes=2)
    pending = (Transaction.query
               .filter_by(type='bank_transfer', status='pending')
               .filter(Transaction.created_at < cutoff)
               .order_by(Transaction.created_at.asc()).limit(limit).all())
    checked = 0
    for t in pending:
        try:
            _settle_from_paystack(t)
            checked += 1
        except Exception as e:
            logger.error(f'[BankTransfer] reconcile error {t.reference}: {e}')
            db.session.rollback()
    return checked


def needs_manual_review(txn):
    """Why (if at all) a bank transfer needs a human to look at it."""
    d = txn.details or {}
    if d.get('needs_review'):
        return d.get('review_reason') or 'Flagged by the system'
    age_min = ((datetime.utcnow() - txn.created_at).total_seconds() / 60) if txn.created_at else 0
    if txn.status == 'pending' and age_min > REVIEW_AFTER_MINUTES:
        return f'Pending for more than {int(REVIEW_AFTER_MINUTES)} minutes'
    if txn.status in ('failed', 'reversed') and not d.get('refunded'):
        return 'Marked failed but no refund recorded'
    return None


# ── Quote numbers (single source of truth for fee / total / limits) ─────────
def _sent_today(user_id):
    day_start = _day_start_utc()
    rows = Transaction.query.filter(
        Transaction.user_id == user_id, Transaction.type == 'bank_transfer',
        Transaction.status.in_(['pending', 'success']),
        Transaction.created_at >= day_start).all()
    return sum(float((t.details or {}).get('recipient_amount', 0) or 0) for t in rows)


def _check_amount(user, amount, sent_today=None):
    """Returns (error_message | None, fee, total)."""
    if amount < MIN_AMOUNT:
        return f'Minimum transfer is ₦{MIN_AMOUNT:,.0f}', 0.0, 0.0
    if amount > MAX_AMOUNT:
        return f'Maximum per transfer is ₦{MAX_AMOUNT:,.0f}', 0.0, 0.0
    fee = user_fee(amount)
    total = round(amount + fee, 2)
    if (user.wallet_balance or 0) < total:
        return (f'Insufficient balance. You need ₦{total:,.2f} '
                f'(₦{amount:,.2f} + ₦{fee:,.2f} fee).'), fee, total
    today = _sent_today(user.id) if sent_today is None else sent_today
    if today + amount > DAILY_LIMIT:
        left = max(0, DAILY_LIMIT - today)
        return f'Daily transfer limit reached. You can still send ₦{left:,.0f} today.', fee, total
    return None, fee, total


def _clean_client_ref(raw):
    ref = re.sub(r'[^A-Za-z0-9_-]', '', str(raw or ''))[:64]
    return ref if len(ref) >= 8 else ''


def _reference_for(user_id, client_ref):
    """Paystack wants lowercase letters/digits/-/_ and 16-50 characters."""
    if client_ref:
        digest = hashlib.sha256(f'{user_id}:{client_ref}'.encode()).hexdigest()[:24]
    else:
        digest = uuid.uuid4().hex[:24]
    return f'c4u-bt-{user_id}-{digest}'


# ── Routes ──────────────────────────────────────────────────────────────────
@bank_transfer_bp.route('/banks', methods=['GET'])
@jwt_required()
def list_banks():
    user, err = _get_user()
    if err:
        return err
    if _secret():
        _reconcile_user_pending(user.id)             # settle any stuck earlier transfer
        db.session.refresh(user)
    banks = _load_banks() if _secret() else []
    if not banks:
        return jsonify({'status': 'error',
                        'message': 'Could not load the bank list. Please try again.'}), 503
    return jsonify({
        'status': 'success',
        'data': {
            'banks':       banks,
            'min_amount':  MIN_AMOUNT,
            'max_amount':  MAX_AMOUNT,
            'daily_limit': DAILY_LIMIT,
            'fee_tiers':   [{'up_to': (None if up_to == float('inf') else up_to), 'fee': fee}
                            for up_to, fee in FEE_TIERS],
            'unverifiable_codes': sorted(SKIP_VERIFY_BANKS),
            'transfers_enabled':  transfers_enabled(),
            'wallet_balance': round(user.wallet_balance or 0, 2),
        },
    }), 200


@bank_transfer_bp.route('/resolve', methods=['POST'])
@limiter.limit("40 per 10 minutes", key_func=_rl_key)
@jwt_required()
def resolve_account():
    user, err = _get_user()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    account_number = str(data.get('account_number') or '').strip()
    bank_code = str(data.get('bank_code') or '').strip()
    if len(account_number) != 10 or not account_number.isdigit():
        return jsonify({'status': 'error', 'message': 'Account number must be 10 digits'}), 400
    if not bank_code:
        return jsonify({'status': 'error', 'message': 'Select a bank first'}), 400
    if not _secret():
        return jsonify({'status': 'error', 'message': 'Transfers are not available right now.'}), 503

    name, verified = _resolve(account_number, bank_code)
    if verified and name:
        return jsonify({'status': 'success',
                        'data': {'account_name': name, 'verified': True}}), 200
    if bank_code in SKIP_VERIFY_BANKS:
        return jsonify({'status': 'success',
                        'data': {'account_name': '', 'verified': False}}), 200
    return jsonify({'status': 'error',
                    'message': 'Could not find this account. Check the number and bank.'}), 404


@bank_transfer_bp.route('/quote', methods=['POST'])
@limiter.limit("60 per 10 minutes", key_func=_rl_key)
@jwt_required()
def quote():
    """Server-calculated fee/total/limits for the confirmation screen.
    Nothing is debited or sent here."""
    user, err = _get_user()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    amount = _parse_amount(data.get('amount'))
    if amount is None:
        return jsonify({'status': 'error', 'message': 'Enter a valid amount'}), 400
    problem, fee, total = _check_amount(user, amount)
    if problem:
        return jsonify({'status': 'error', 'message': problem}), 400
    return jsonify({'status': 'success', 'data': {
        'amount': amount, 'fee': fee, 'total': total,
        'wallet_balance': round(user.wallet_balance or 0, 2),
    }}), 200


@bank_transfer_bp.route('/send', methods=['POST'])
@limiter.limit("15 per 10 minutes", key_func=_rl_key)
@jwt_required()
def send_transfer():
    user, err = _get_user()
    if err:
        return err
    if not transfers_enabled():
        return jsonify({'status': 'error',
                        'message': 'Bank transfers are temporarily unavailable. Please try again later.'}), 503
    if not _secret():
        logger.error('[BankTransfer] PAYSTACK_SECRET_KEY is not set — cannot send transfers')
        return jsonify({'status': 'error',
                        'message': 'Bank transfers are temporarily unavailable. Please try again later.'}), 503

    data = request.get_json(silent=True) or {}
    account_number = str(data.get('account_number') or '').strip()
    bank_code      = str(data.get('bank_code') or '').strip()
    narration      = str(data.get('narration') or '').strip()[:60]
    pin            = str(data.get('pin') or '').strip()
    client_ref     = _clean_client_ref(data.get('client_ref'))
    confirm_unverified = data.get('confirm_unverified') is True
    amount = _parse_amount(data.get('amount'))

    # ── 0. replay: same confirmed transfer sent again (double tap / retry) ──
    if client_ref:
        existing = Transaction.query.filter_by(reference=_reference_for(user.id, client_ref)).first()
        if existing and existing.user_id == user.id:
            return _replay_response(existing, user)

    # ── 1. PIN ──
    pin_ok, pin_err = _verify_pin(user, pin)
    if not pin_ok:
        return jsonify({'status': 'error', 'message': pin_err}), 400

    # ── 2. basic validation (never trust the app) ──
    if amount is None:
        return jsonify({'status': 'error', 'message': 'Invalid amount'}), 400
    if len(account_number) != 10 or not account_number.isdigit():
        return jsonify({'status': 'error', 'message': 'Account number must be 10 digits'}), 400
    if not bank_code:
        return jsonify({'status': 'error', 'message': 'Select a bank'}), 400
    banks = _load_banks()
    if not banks:
        return jsonify({'status': 'error',
                        'message': 'Could not load the bank list. Please try again.'}), 503
    bank = next((b for b in banks if b['code'] == bank_code), None)
    if not bank:
        return jsonify({'status': 'error', 'message': 'This bank is not supported.'}), 400
    bank_name = bank['name']                         # name comes from Paystack, not the app

    problem, fee, total = _check_amount(user, amount)
    if problem:
        return jsonify({'status': 'error', 'message': problem}), 400

    # ── 3. verify destination + create Paystack recipient (no money moved yet) ──
    account_name, verified = _resolve(account_number, bank_code)
    if not verified:
        if bank_code not in SKIP_VERIFY_BANKS:
            return jsonify({'status': 'error',
                            'message': 'Could not verify this account. Check the number and bank.'}), 400
        if not confirm_unverified:
            return jsonify({'status': 'error', 'code': 'UNVERIFIED_CONFIRM_REQUIRED',
                            'message': "This bank's account name can't be checked. "
                                       "Confirm the account number is correct and try again."}), 400
    recipient_name = account_name or f'Account {account_number}'

    try:
        ok, body = _ps('POST', '/transferrecipient', {
            'type': 'nuban', 'name': recipient_name,
            'account_number': account_number, 'bank_code': bank_code, 'currency': 'NGN',
        })
    except PaystackNetworkError:
        return jsonify({'status': 'error',
                        'message': 'Network problem. Nothing was sent — please try again.'}), 503
    if not ok:
        logger.error(f'[BankTransfer] recipient failed: {body.get("message")}')
        return jsonify({'status': 'error',
                        'message': 'Could not set up this recipient. Check the account details.'}), 400
    recipient_code = (body.get('data') or {}).get('recipient_code')
    if not recipient_code:
        return jsonify({'status': 'error',
                        'message': 'Could not set up this recipient. Please try again.'}), 400

    # ── 4. lock wallet, re-check EVERYTHING under the lock, debit, record ──
    # Locking the user row serialises concurrent requests from the same user,
    # so two quick taps can never both pass the balance / limit / duplicate checks.
    locked = User.query.filter_by(id=user.id).with_for_update().populate_existing().first()
    reference = _reference_for(locked.id, client_ref)
    if client_ref:
        again = Transaction.query.filter_by(reference=reference).first()
        if again:
            db.session.rollback()
            return _replay_response(again, User.query.get(user.id))

    problem, fee, total = _check_amount(locked, amount)
    if problem:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': problem}), 400

    recent = datetime.utcnow() - timedelta(seconds=60)
    for t in Transaction.query.filter(
            Transaction.user_id == locked.id, Transaction.type == 'bank_transfer',
            Transaction.status.in_(['pending', 'success']), Transaction.created_at >= recent).all():
        dd = t.details or {}
        if dd.get('account_number') == account_number and dd.get('recipient_amount') == amount:
            db.session.rollback()
            return jsonify({'status': 'error',
                            'message': 'You just sent this same transfer. Please wait a minute '
                                       'before sending it again.'}), 400

    locked.wallet_balance = round(locked.wallet_balance - total, 2)
    txn = Transaction(
        user_id=locked.id, reference=reference, type='bank_transfer',
        service_type='transfer_to_bank', amount=total, profit=0.0, status='pending',
        details={
            'recipient_amount': amount, 'fee': fee,
            'bank_code': bank_code, 'bank_name': bank_name,
            'account_number': account_number, 'account_name': recipient_name,
            'name_verified': bool(verified), 'narration': narration,
            'recipient_code': recipient_code,
            'audit': [{'t': datetime.utcnow().isoformat(timespec='seconds'),
                       'e': 'debited', 'n': f'₦{total:,.2f} (amount {amount:,.2f} + fee {fee:,.2f})'}],
        })
    db.session.add(txn)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()                        # same client_ref raced us: nothing was debited
        again = Transaction.query.filter_by(reference=reference).first()
        if again:
            return _replay_response(again, User.query.get(user.id))
        return jsonify({'status': 'error', 'message': 'Could not start the transfer. Please try again.'}), 500
    txn_id = txn.id

    # ── 5. send ──
    reason = narration or 'Cheap4U transfer'
    try:
        ok, body = _ps('POST', '/transfer', {
            'source': 'balance', 'reason': reason, 'amount': _kobo(amount),
            'recipient': recipient_code, 'reference': reference,
        })
    except PaystackNetworkError:
        # Unknown outcome — keep it pending; webhook / verify will settle it.
        txn = _lock_txn(txn_id)
        txn.details['note'] = 'Awaiting confirmation from payment provider'
        _audit(txn, 'send_unknown_outcome', 'network error/timeout — left pending')
        db.session.commit()
        return _ok_response(txn_id, 'Your transfer is being processed. We will confirm shortly.')

    http = body.get('_http', 0)
    provider_msg = (body.get('message') or '')
    if not ok:
        logger.error(f'[BankTransfer] Paystack rejected {reference} (HTTP {http}): {provider_msg}')
        low = provider_msg.lower()
        if http >= 500 or http == 0 or ('reference' in low and ('already' in low or 'duplicate' in low)):
            # Provider-side error or "reference used": the transfer MAY exist. Do not refund.
            txn = _lock_txn(txn_id)
            txn.details['note'] = 'Awaiting confirmation from payment provider'
            _audit(txn, 'send_unclear', f'HTTP {http}')
            db.session.commit()
            return _ok_response(txn_id, 'Your transfer is being processed. We will confirm shortly.')
        if 'balance' in low or 'insufficient' in low:
            public_msg, code = 'Transfers are temporarily unavailable. Please try again later.', 'provider_balance'
        elif http in (401, 403):
            public_msg, code = 'Transfers are temporarily unavailable. Please try again later.', 'provider_auth'
        else:
            public_msg, code = 'Transfer could not be completed. Your money has been returned.', 'provider_rejected'
        _refund(txn_id, public_msg, 'failed', f'send_rejected:{code}')
        return _fail_response(txn_id, public_msg)

    t_data = body.get('data') or {}
    status = (t_data.get('status') or 'pending').lower()
    txn = _lock_txn(txn_id)
    if t_data.get('transfer_code'):
        txn.details['transfer_code'] = t_data.get('transfer_code')
    _audit(txn, 'accepted_by_provider', status)
    db.session.commit()

    if status == 'otp':
        # Paystack is waiting for an OTP nobody can type: undo it.
        logger.error('[BankTransfer] Paystack wants an OTP — turn OFF "Confirm transfers before '
                     'sending" in Paystack Dashboard → Developers → Transfer approvals.')
        _refund(txn_id, 'Transfers are temporarily unavailable. Please try again later.',
                'failed', 'send_otp_required')
        fresh = _lock_txn(txn_id)
        _flag_review(fresh, 'Paystack asked for an OTP (OTP approval is still ON in the dashboard)')
        db.session.commit()
        return _fail_response(txn_id, 'Transfers are temporarily unavailable. Please try again later.')

    if status == 'success':
        _finalize_success(txn_id, 'send_response')
        return _ok_response(txn_id, f'₦{amount:,.2f} sent to {recipient_name}.')
    if status == 'reversed':
        _refund(txn_id, 'Transfer was reversed by the bank', 'reversed', 'send_response')
        return _fail_response(txn_id, 'Transfer failed. Your money has been returned.')
    if status in _FAILED_STATES:
        _refund(txn_id, 'Transfer could not be completed', 'failed', f'send_response:{status}')
        return _fail_response(txn_id, 'Transfer failed. Your money has been returned.')

    return _ok_response(txn_id, f'₦{amount:,.2f} to {recipient_name} is being processed.')


# ── Response helpers ────────────────────────────────────────────────────────
_STATUS_MESSAGE = {
    'success':  'Transfer successful.',
    'pending':  'Your transfer is being processed.',
    'failed':   'Transfer failed. Your money has been returned.',
    'reversed': 'Transfer was reversed. Your money has been returned.',
}


def _result_payload(txn, user):
    d = txn.details or {}
    return {
        'reference':        txn.reference,
        'status':           txn.status,
        'amount':           d.get('recipient_amount'),
        'fee':              d.get('fee'),
        'total_charged':    txn.amount,
        'account_name':     d.get('account_name'),
        'bank_name':        d.get('bank_name'),
        'account_number':   d.get('account_number'),
        'narration':        d.get('narration', ''),
        'name_verified':    bool(d.get('name_verified')),
        'created_at':       txn.created_at.isoformat() if txn.created_at else None,
        'new_balance':      round(user.wallet_balance or 0, 2),
    }


def _ok_response(txn_id, message):
    txn = Transaction.query.get(txn_id)
    user = User.query.get(txn.user_id)
    db.session.refresh(txn)
    db.session.refresh(user)
    return jsonify({'status': 'success', 'message': message,
                    'data': _result_payload(txn, user)}), 200


def _fail_response(txn_id, message):
    txn = Transaction.query.get(txn_id)
    user = User.query.get(txn.user_id)
    db.session.refresh(txn)
    db.session.refresh(user)
    return jsonify({'status': 'error', 'message': message,
                    'data': _result_payload(txn, user)}), 400


def _replay_response(txn, user):
    """Answer for a transfer that was already created with this client_ref."""
    db.session.refresh(txn)
    db.session.refresh(user)
    if txn.status in ('failed', 'reversed'):
        return jsonify({'status': 'error', 'message': _STATUS_MESSAGE[txn.status],
                        'data': _result_payload(txn, user)}), 400
    msg = 'Transfer already submitted. ' + _STATUS_MESSAGE.get(txn.status, '')
    return jsonify({'status': 'success', 'message': msg.strip(),
                    'data': _result_payload(txn, user)}), 200


@bank_transfer_bp.route('/status/<reference>', methods=['GET'])
@jwt_required()
def transfer_status(reference):
    user, err = _get_user()
    if err:
        return err
    txn = Transaction.query.filter_by(reference=reference, user_id=user.id,
                                      type='bank_transfer').first()
    if not txn:
        return jsonify({'status': 'error', 'message': 'Transfer not found'}), 404
    if txn.status == 'pending' and _secret():
        _settle_from_paystack(txn)
        db.session.refresh(txn)
        db.session.refresh(user)
    payload = _result_payload(txn, user)
    return jsonify({'status': 'success', 'message': _STATUS_MESSAGE.get(txn.status, ''),
                    'data': payload}), 200
