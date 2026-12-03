# bank_transfer.py — Wallet → any Nigerian bank account (via Paystack Transfers)
#
# Flow for one transfer (POST /api/bank-transfer/send):
#   1. Verify the transaction PIN server-side.
#   2. Resolve the destination account name with Paystack (so the user can't
#      send money to a mistyped number without seeing who owns it).
#   3. Debit wallet (amount + our fee) and save a PENDING transaction BEFORE
#      calling Paystack, so the money can never be spent twice.
#   4. Ask Paystack to send the money.
#        - rejected by Paystack         -> refund the wallet, mark failed
#        - accepted ("pending")         -> stays pending until Paystack's
#                                          webhook says success / failed
#        - network error / timeout      -> stays pending (the transfer may
#                                          have gone through); it is settled
#                                          later by the webhook or by
#                                          /status (never refunded blindly)
#   5. Webhook events transfer.success / transfer.failed / transfer.reversed
#      (handled in handle_transfer_event, called from payment.py) finish the
#      job. Refunds are idempotent — a wallet is never refunded twice.
#
# IMPORTANT (Paystack dashboard): Settings → Preferences → Transfers must have
# "Confirm transfers before sending" (OTP) turned OFF, otherwise Paystack
# waits for an OTP that nobody can enter and every transfer is refunded.

import os
import time
import uuid
import logging
from datetime import datetime, timedelta

import requests
from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import jwt_required

from models import db, User, Transaction, Profit
from flask_jwt_extended import get_jwt_identity
from extensions import limiter

logger = logging.getLogger(__name__)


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


MIN_AMOUNT   = _env_float('BANK_TRANSFER_MIN', 100)
MAX_AMOUNT   = _env_float('BANK_TRANSFER_MAX', 200000)      # per transfer
DAILY_LIMIT  = _env_float('BANK_TRANSFER_DAILY_LIMIT', 500000)

# What the USER pays on top of the amount: (up_to_amount, fee).
FEE_TIERS = [
    (5000,         _env_float('BANK_TRANSFER_FEE_TIER1', 30)),
    (50000,        _env_float('BANK_TRANSFER_FEE_TIER2', 50)),
    (float('inf'), _env_float('BANK_TRANSFER_FEE_TIER3', 80)),
]

# What PAYSTACK charges us per transfer (used only to record our profit).
PAYSTACK_FEE_TIERS = [(5000, 10.0), (50000, 25.0), (float('inf'), 50.0)]

# Banks where Paystack can't resolve the account name. Transfers still work
# but the name can't be shown, so the app warns the user to double-check.
SKIP_VERIFY_BANKS = {
    '100004', '999991', '50515', '090267', '090405', '110005',
    '566', '526', '101',
}

PAYSTACK_BASE = 'https://api.paystack.co'


def _fee_for(amount, tiers):
    for up_to, fee in tiers:
        if amount <= up_to:
            return fee
    return tiers[-1][1]


def user_fee(amount):
    return round(_fee_for(amount, FEE_TIERS), 2)


def _secret():
    return (current_app.config.get('PAYSTACK_SECRET_KEY', '') or '').strip()


# ── Paystack helpers ────────────────────────────────────────────────────────
class PaystackNetworkError(Exception):
    """Timeout / connection problem — outcome of the request is unknown."""


def _ps(method, path, data=None):
    """Returns (ok, json). Raises PaystackNetworkError if the request itself
    could not be completed (so callers can avoid refunding blindly)."""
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
    except ValueError:
        body = {'status': False, 'message': f'Bad response from payment provider (HTTP {r.status_code})'}
    return bool(body.get('status')), body


_BANK_CACHE = {'at': 0.0, 'banks': []}
_BANK_CACHE_TTL = 6 * 3600


def _load_banks():
    now = time.time()
    if _BANK_CACHE['banks'] and now - _BANK_CACHE['at'] < _BANK_CACHE_TTL:
        return _BANK_CACHE['banks']

    banks, seen, cursor = [], set(), None
    for _ in range(6):                              # follow pagination
        path = '/bank?country=nigeria&currency=NGN&perPage=100'
        if cursor:
            path += f'&next={cursor}'
        try:
            ok, body = _ps('GET', path)
        except PaystackNetworkError:
            break
        if not ok:
            break
        for b in body.get('data', []):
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
            break

    if banks:
        banks.sort(key=lambda x: x['name'].lower())
        _BANK_CACHE.update(at=now, banks=banks)
        return banks
    return _BANK_CACHE['banks']                     # stale cache beats nothing


def _resolve(account_number, bank_code):
    """Returns (account_name | None, verified: bool)."""
    if str(bank_code) in SKIP_VERIFY_BANKS:
        return None, False
    try:
        ok, body = _ps('GET', f'/bank/resolve?account_number={account_number}&bank_code={bank_code}')
    except PaystackNetworkError:
        return None, False
    if ok:
        return body['data'].get('account_name'), True
    return None, False


# ── Settlement helpers (all idempotent) ─────────────────────────────────────
def _finalize_success(txn):
    if txn.status == 'success':
        return
    if txn.status == 'failed' and (txn.details or {}).get('refunded'):
        logger.error(f'[BankTransfer] {txn.reference} reported success AFTER being refunded — '
                     f'needs manual review')
        return
    txn.status = 'success'
    paystack_fee = _fee_for((txn.details or {}).get('recipient_amount', 0), PAYSTACK_FEE_TIERS)
    profit = round((txn.details or {}).get('fee', 0) - paystack_fee, 2)
    txn.profit = profit
    if profit and not Profit.query.filter_by(transaction_id=txn.id).first():
        db.session.add(Profit(transaction_id=txn.id, user_id=txn.user_id,
                              category='bank_transfer', amount=profit))
    db.session.commit()


def _refund(txn, reason):
    """Give the wallet its money back exactly once."""
    details = txn.details or {}
    if details.get('refunded'):
        return
    user = User.query.filter_by(id=txn.user_id).with_for_update().first()
    if not user:
        return
    user.wallet_balance = round((user.wallet_balance or 0) + txn.amount, 2)
    txn.status = 'failed'
    txn.profit = 0.0
    txn.details['refunded'] = True
    txn.details['error'] = reason
    Profit.query.filter_by(transaction_id=txn.id).delete()
    db.session.commit()
    logger.info(f'[BankTransfer] refunded ₦{txn.amount:,.2f} for {txn.reference}: {reason}')


def handle_transfer_event(event_type, data):
    """Called by payment.py's Paystack webhook for transfer.* events."""
    reference = (data or {}).get('reference', '')
    if not reference:
        return
    txn = Transaction.query.filter_by(reference=reference, type='bank_transfer').first()
    if not txn:
        return                                       # not one of ours (e.g. admin payouts)
    if event_type == 'transfer.success':
        _finalize_success(txn)
    elif event_type in ('transfer.failed', 'transfer.reversed'):
        reason = (data or {}).get('reason') or 'Transfer could not be completed'
        _refund(txn, reason if event_type == 'transfer.failed' else 'Transfer was reversed')


def _settle_from_paystack(txn):
    """Ask Paystack what really happened to a pending transfer."""
    try:
        ok, body = _ps('GET', f'/transfer/verify/{txn.reference}')
    except PaystackNetworkError:
        return
    if not ok:
        # Paystack has never heard of this reference: the request never
        # reached them, so it is safe to refund once it is clearly stale.
        msg = (body.get('message') or '').lower()
        age = (datetime.utcnow() - txn.created_at).total_seconds() if txn.created_at else 0
        if ('not found' in msg or 'invalid' in msg) and age > 600:
            _refund(txn, 'Transfer was not received by the payment provider')
        return
    status = (body.get('data') or {}).get('status', '')
    if status == 'success':
        _finalize_success(txn)
    elif status in ('failed', 'reversed'):
        _refund(txn, 'Transfer failed' if status == 'failed' else 'Transfer was reversed')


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


# ── Routes ──────────────────────────────────────────────────────────────────
@bank_transfer_bp.route('/banks', methods=['GET'])
@jwt_required()
def list_banks():
    user, err = _get_user()
    if err:
        return err
    _reconcile_user_pending(user.id)                 # settle any stuck earlier transfer
    db.session.refresh(user)
    banks = _load_banks()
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
            'wallet_balance': round(user.wallet_balance or 0, 2),
        },
    }), 200


@bank_transfer_bp.route('/resolve', methods=['POST'])
@limiter.limit("40 per 10 minutes")
@jwt_required()
def resolve_account():
    user, err = _get_user()
    if err:
        return err
    data = request.get_json() or {}
    account_number = str(data.get('account_number') or '').strip()
    bank_code = str(data.get('bank_code') or '').strip()
    if len(account_number) != 10 or not account_number.isdigit():
        return jsonify({'status': 'error', 'message': 'Account number must be 10 digits'}), 400
    if not bank_code:
        return jsonify({'status': 'error', 'message': 'Select a bank first'}), 400

    name, verified = _resolve(account_number, bank_code)
    if verified and name:
        return jsonify({'status': 'success',
                        'data': {'account_name': name, 'verified': True}}), 200
    if bank_code in SKIP_VERIFY_BANKS:
        return jsonify({'status': 'success',
                        'data': {'account_name': '', 'verified': False}}), 200
    return jsonify({'status': 'error',
                    'message': 'Could not find this account. Check the number and bank.'}), 404


@bank_transfer_bp.route('/send', methods=['POST'])
@limiter.limit("15 per 10 minutes")
@jwt_required()
def send_transfer():
    user, err = _get_user()
    if err:
        return err

    data = request.get_json() or {}
    account_number = str(data.get('account_number') or '').strip()
    bank_code      = str(data.get('bank_code') or '').strip()
    bank_name      = (data.get('bank_name') or '').strip()[:80]
    narration      = (data.get('narration') or '').strip()[:60]
    pin            = (data.get('pin') or '').strip()
    try:
        amount = round(float(data.get('amount', 0)), 2)
    except (TypeError, ValueError):
        return jsonify({'status': 'error', 'message': 'Invalid amount'}), 400

    # ── 1. PIN ──
    pin_ok, pin_err = _verify_pin(user, pin)
    if not pin_ok:
        return jsonify({'status': 'error', 'message': pin_err}), 400

    # ── 2. basic validation ──
    if len(account_number) != 10 or not account_number.isdigit():
        return jsonify({'status': 'error', 'message': 'Account number must be 10 digits'}), 400
    if not bank_code:
        return jsonify({'status': 'error', 'message': 'Select a bank'}), 400
    if amount < MIN_AMOUNT:
        return jsonify({'status': 'error', 'message': f'Minimum transfer is ₦{MIN_AMOUNT:,.0f}'}), 400
    if amount > MAX_AMOUNT:
        return jsonify({'status': 'error', 'message': f'Maximum per transfer is ₦{MAX_AMOUNT:,.0f}'}), 400

    fee   = user_fee(amount)
    total = round(amount + fee, 2)
    if (user.wallet_balance or 0) < total:
        return jsonify({'status': 'error',
                        'message': f'Insufficient balance. You need ₦{total:,.2f} '
                                   f'(₦{amount:,.2f} + ₦{fee:,.2f} fee).'}), 400

    # ── 3. limits & duplicate guard ──
    day_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = sum(
        (t.details or {}).get('recipient_amount', 0)
        for t in Transaction.query.filter(
            Transaction.user_id == user.id, Transaction.type == 'bank_transfer',
            Transaction.status.in_(['pending', 'success']), Transaction.created_at >= day_start).all())
    if sent_today + amount > DAILY_LIMIT:
        left = max(0, DAILY_LIMIT - sent_today)
        return jsonify({'status': 'error',
                        'message': f'Daily transfer limit reached. You can still send ₦{left:,.0f} today.'}), 400

    recent = datetime.utcnow() - timedelta(seconds=60)
    for t in Transaction.query.filter(
            Transaction.user_id == user.id, Transaction.type == 'bank_transfer',
            Transaction.status.in_(['pending', 'success']), Transaction.created_at >= recent).all():
        d = t.details or {}
        if d.get('account_number') == account_number and d.get('recipient_amount') == amount:
            return jsonify({'status': 'error',
                            'message': 'You just sent this same transfer. Please wait a minute '
                                       'before sending it again.'}), 400

    # ── 4. verify destination + create Paystack recipient ──
    account_name, verified = _resolve(account_number, bank_code)
    if not verified and bank_code not in SKIP_VERIFY_BANKS:
        return jsonify({'status': 'error',
                        'message': 'Could not verify this account. Check the number and bank.'}), 400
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
    recipient_code = body['data']['recipient_code']

    # ── 5. debit wallet + save pending transaction (BEFORE sending) ──
    locked = User.query.filter_by(id=user.id).with_for_update().first()
    if (locked.wallet_balance or 0) < total:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': 'Insufficient balance'}), 400
    locked.wallet_balance = round(locked.wallet_balance - total, 2)

    reference = f'c4u-bt-{locked.id}-{uuid.uuid4().hex[:16]}'
    txn = Transaction(
        user_id=locked.id, reference=reference, type='bank_transfer',
        service_type='transfer_to_bank', amount=total, profit=0.0, status='pending',
        details={
            'recipient_amount': amount, 'fee': fee,
            'bank_code': bank_code, 'bank_name': bank_name,
            'account_number': account_number, 'account_name': recipient_name,
            'name_verified': bool(verified), 'narration': narration,
            'recipient_code': recipient_code,
        })
    db.session.add(txn)
    db.session.commit()

    # ── 6. send ──
    reason = narration or 'Cheap4U transfer'
    try:
        ok, body = _ps('POST', '/transfer', {
            'source': 'balance', 'reason': reason, 'amount': int(round(amount * 100)),
            'recipient': recipient_code, 'reference': reference,
        })
    except PaystackNetworkError:
        # Unknown outcome — keep it pending; webhook / /status will settle it.
        txn.details['note'] = 'Awaiting confirmation from payment provider'
        db.session.commit()
        return jsonify({
            'status': 'success',
            'message': 'Your transfer is being processed. We will confirm shortly.',
            'data': _result_payload(txn, locked),
        }), 200

    if not ok:
        provider_msg = (body.get('message') or '').lower()
        logger.error(f'[BankTransfer] Paystack rejected {reference}: {body.get("message")}')
        if 'balance' in provider_msg or 'insufficient' in provider_msg:
            public_msg = 'Transfers are temporarily unavailable. Please try again later.'
        else:
            public_msg = 'Transfer could not be completed. Your money has been returned.'
        _refund(txn, public_msg)
        db.session.refresh(locked)
        return jsonify({'status': 'error', 'message': public_msg}), 400

    t_data = body.get('data') or {}
    status = t_data.get('status', 'pending')
    txn.details['transfer_code'] = t_data.get('transfer_code')

    if status == 'otp':
        # Paystack is waiting for an OTP nobody can type: undo it.
        logger.error('[BankTransfer] Paystack wants an OTP — disable "Confirm transfers before '
                     'sending" in Paystack Settings → Preferences → Transfers.')
        _refund(txn, 'Transfers are temporarily unavailable. Please try again later.')
        db.session.refresh(locked)
        return jsonify({'status': 'error',
                        'message': 'Transfers are temporarily unavailable. Please try again later.'}), 400

    if status == 'success':
        _finalize_success(txn)
        message = f'₦{amount:,.2f} sent to {recipient_name}.'
    elif status in ('failed', 'reversed'):
        _refund(txn, 'Transfer failed')
        db.session.refresh(locked)
        return jsonify({'status': 'error',
                        'message': 'Transfer failed. Your money has been returned.'}), 400
    else:
        db.session.commit()
        message = f'₦{amount:,.2f} to {recipient_name} is being processed.'

    return jsonify({'status': 'success', 'message': message,
                    'data': _result_payload(txn, locked)}), 200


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
        'new_balance':      round(user.wallet_balance or 0, 2),
    }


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
    if txn.status == 'pending':
        _settle_from_paystack(txn)
        db.session.refresh(txn)
        db.session.refresh(user)
    return jsonify({'status': 'success', 'data': _result_payload(txn, user)}), 200
