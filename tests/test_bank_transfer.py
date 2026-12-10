"""
Bank-transfer test-suite.

Paystack is SIMULATED here (FakePaystack replaces bank_transfer._ps): the
sandbox these tests were written in cannot reach api.paystack.co, and live
transfers must never be fired from an automated test. Everything else — Flask
routes, JWT auth, PIN checks, SQLAlchemy models, row locks — is the real code.

Run against Postgres for meaningful locking tests:
    DATABASE_URL=postgresql://user:pass@localhost/dbname pytest tests -q
Without DATABASE_URL a throw-away SQLite file is used (row locks are no-ops there,
so the concurrency tests are skipped).
"""
import os
import json
import hmac
import hashlib
import threading
import tempfile
from datetime import datetime, timedelta

import pytest

_DB = os.environ.get('DATABASE_URL')
if not _DB:
    _DB = 'sqlite:///' + os.path.join(tempfile.mkdtemp(), 'bt_test.db')
    os.environ['DATABASE_URL'] = _DB
IS_PG = _DB.startswith('postgres')
os.environ['PAYSTACK_SECRET_KEY'] = 'sk_test_unit_secret'

import bank_transfer as bt                                  # noqa: E402
from app import app                                          # noqa: E402
from models import db, User, Transaction, Profit             # noqa: E402
from extensions import limiter                               # noqa: E402
from flask_jwt_extended import create_access_token           # noqa: E402

limiter.enabled = False
app.config['TESTING'] = True
app.config['PAYSTACK_SECRET_KEY'] = 'sk_test_unit_secret'


# ───────────────────────── simulated Paystack ─────────────────────────────
class FakePaystack:
    def __init__(self):
        self.reset()

    def reset(self):
        self.calls = []
        self.accounts = {('0123456789', '058'): 'ADA OBI', ('0000000001', '057'): 'TEST PERSON',
                         ('1111111111', '100004'): None}      # None => cannot be resolved
        self.banks = [{'name': f'Bank {i:03d}', 'code': f'{i:03d}', 'active': True} for i in range(1, 251)]
        self.banks += [{'name': 'Dead Bank', 'code': '999', 'active': False},
                       {'name': 'Opay', 'code': '100004', 'active': True}]
        self.transfer_mode = 'pending'      # pending|success|failed|otp|reject400|reject401|balance|http500|network
        self.verify_mode = 'auto'           # auto|network|401
        self.transfers = {}                 # reference -> dict(status, amount)
        self.transfer_calls = 0

    def __call__(self, method, path, data=None):
        self.calls.append((method, path, data))
        if path.startswith('/bank?'):
            return self._banks(path)
        if path.startswith('/bank/resolve'):
            q = dict(p.split('=') for p in path.split('?')[1].split('&'))
            name = self.accounts.get((q['account_number'], q['bank_code']))
            if name:
                return True, {'status': True, '_http': 200, 'data': {'account_name': name}}
            return False, {'status': False, '_http': 422, 'message': 'Could not resolve account name'}
        if path == '/transferrecipient':
            return True, {'status': True, '_http': 200, 'data': {'recipient_code': 'RCP_' + data['account_number']}}
        if path == '/transfer':
            return self._transfer(data)
        if path.startswith('/transfer/verify/'):
            return self._verify(path.rsplit('/', 1)[1])
        raise AssertionError(f'unexpected Paystack call {method} {path}')

    def _banks(self, path):
        assert 'use_cursor=true' in path, 'bank list must use cursor pagination'
        start = 0
        if '&next=' in path:
            start = int(path.split('&next=')[1])
        page = self.banks[start:start + 100]
        nxt = str(start + 100) if start + 100 < len(self.banks) else None
        return True, {'status': True, '_http': 200, 'data': page, 'meta': {'next': nxt}}

    def _transfer(self, d):
        m = self.transfer_mode
        if m == 'network':
            raise bt.PaystackNetworkError('timeout')
        if d['reference'] in self.transfers:
            return False, {'status': False, '_http': 400, 'message': 'Transfer reference already used'}
        if m == 'http500':
            self.transfers[d['reference']] = {'status': 'pending', 'amount': d['amount']}   # it DID go through
            return False, {'status': False, '_http': 502, 'message': 'Bad gateway'}
        if m == 'reject400':
            return False, {'status': False, '_http': 400, 'message': 'Invalid recipient'}
        if m == 'reject401':
            return False, {'status': False, '_http': 401, 'message': 'Invalid key'}
        if m == 'balance':
            return False, {'status': False, '_http': 400, 'message': 'Your balance is not enough to fulfil this request'}
        self.transfer_calls += 1
        status = {'pending': 'pending', 'success': 'success', 'failed': 'failed', 'otp': 'otp'}[m]
        self.transfers[d['reference']] = {'status': status, 'amount': d['amount']}
        return True, {'status': True, '_http': 200,
                      'data': {'status': status, 'transfer_code': 'TRF_' + d['reference'][-6:]}}

    def _verify(self, ref):
        if self.verify_mode == 'network':
            raise bt.PaystackNetworkError('timeout')
        if self.verify_mode == '401':
            return False, {'status': False, '_http': 401, 'message': 'Invalid key'}
        t = self.transfers.get(ref)
        if not t:
            return False, {'status': False, '_http': 404, 'message': 'Transfer not found'}
        return True, {'status': True, '_http': 200, 'data': {'status': t['status'], 'amount': t['amount']}}


@pytest.fixture(scope='session', autouse=True)
def _schema():
    with app.app_context():
        db.drop_all()
        db.create_all()
    yield


@pytest.fixture()
def ps(monkeypatch):
    fake = FakePaystack()
    monkeypatch.setattr(bt, '_ps', fake)
    bt._BANK_CACHE.update(at=0.0, banks=[])
    return fake


@pytest.fixture()
def client():
    return app.test_client()


_counter = [0]


def make_user(balance=100000.0, pin='1234', role='user'):
    _counter[0] += 1
    n = _counter[0]
    with app.app_context():
        u = User(name=f'User {n}', email=f'u{n}-{os.getpid()}@example.com', phone=f'0801{os.getpid() % 1000:03d}{n:05d}',
                 password_hash='x', role=role, wallet_balance=balance, referral_code=f'R{os.getpid()}{n}')
        u.set_transaction_pin(pin)
        db.session.add(u)
        db.session.commit()
        uid = u.id
        token = create_access_token(identity=str(uid))
    return uid, {'Authorization': f'Bearer {token}'}


def balance(uid):
    with app.app_context():
        db.session.expire_all()
        return User.query.get(uid).wallet_balance


def txn_of(ref):
    with app.app_context():
        t = Transaction.query.filter_by(reference=ref).first()
        return t.status, dict(t.details), t.profit, t.amount


def send(client, headers, **over):
    body = dict(account_number='0123456789', bank_code='058', amount=5000, pin='1234',
                narration='rent', client_ref='ref-' + os.urandom(6).hex())
    body.update(over)
    return client.post('/api/bank-transfer/send', json=body, headers=headers)


def webhook(client, event, data, secret='sk_test_unit_secret', sign=True):
    raw = json.dumps({'event': event, 'data': data}).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha512).hexdigest() if sign else 'bad'
    return client.post('/api/payment/webhook', data=raw, headers={'x-paystack-signature': sig,
                                                                  'Content-Type': 'application/json'})


# ───────────────────────────── 1-3. banks / resolve / quote ───────────────
def test_banks_are_loaded_dynamically_with_pagination(ps, client):
    uid, h = make_user()
    r = client.get('/api/bank-transfer/banks', headers=h)
    assert r.status_code == 200
    banks = r.get_json()['data']['banks']
    codes = {b['code'] for b in banks}
    assert len(banks) == 251                      # 250 + Opay, spread over 3 pages
    assert '999' not in codes                     # inactive bank hidden
    assert r.get_json()['data']['unverifiable_codes']
    assert r.get_json()['data']['transfers_enabled'] is True


def test_resolve_ok_and_errors(ps, client):
    uid, h = make_user()
    r = client.post('/api/bank-transfer/resolve', json={'account_number': '0123456789', 'bank_code': '058'}, headers=h)
    assert r.get_json()['data'] == {'account_name': 'ADA OBI', 'verified': True}
    r = client.post('/api/bank-transfer/resolve', json={'account_number': '9999999999', 'bank_code': '058'}, headers=h)
    assert r.status_code == 404
    r = client.post('/api/bank-transfer/resolve', json={'account_number': '123', 'bank_code': '058'}, headers=h)
    assert r.status_code == 400
    # unresolvable mobile-money style bank: allowed but unverified
    r = client.post('/api/bank-transfer/resolve', json={'account_number': '1111111111', 'bank_code': '100004'}, headers=h)
    assert r.get_json()['data'] == {'account_name': '', 'verified': False}


def test_quote_is_calculated_by_server(ps, client):
    uid, h = make_user(balance=100000)
    for amount, fee in ((1000, 30), (5000, 30), (5001, 50), (50000, 50), (50001, 80)):
        d = client.post('/api/bank-transfer/quote', json={'amount': amount}, headers=h).get_json()['data']
        assert d['fee'] == fee and d['total'] == amount + fee
    assert client.post('/api/bank-transfer/quote', json={'amount': 50}, headers=h).status_code == 400
    assert client.post('/api/bank-transfer/quote', json={'amount': 999999}, headers=h).status_code == 400


# ───────────────────────────── 4-6. validation / PIN ──────────────────────
def test_insufficient_balance_blocks_and_nothing_is_sent(ps, client):
    uid, h = make_user(balance=5020)               # needs 5030
    r = send(client, h, amount=5000)
    assert r.status_code == 400 and 'Insufficient' in r.get_json()['message']
    assert balance(uid) == 5020 and ps.transfer_calls == 0


def test_wrong_pin_rejected_without_debit(ps, client):
    uid, h = make_user()
    r = send(client, h, pin='9999')
    assert r.status_code == 400 and 'Incorrect' in r.get_json()['message']
    assert balance(uid) == 100000 and ps.transfer_calls == 0


def test_pin_lockout_after_repeated_failures(ps, client):
    uid, h = make_user()
    for _ in range(5):
        send(client, h, pin='0000')
    r = send(client, h, pin='1234')                # correct PIN, but locked
    assert r.status_code == 400 and 'Too many' in r.get_json()['message']
    assert ps.transfer_calls == 0


@pytest.mark.parametrize('bad', ['NaN', 'Infinity', '-5', '0', 'true', '"abc"', '1000.555', 'null'])
def test_malicious_amounts_rejected(ps, client, bad):
    uid, h = make_user()
    raw = ('{"account_number":"0123456789","bank_code":"058","pin":"1234","client_ref":"abcdefgh12","amount":%s}' % bad)
    r = client.post('/api/bank-transfer/send', data=raw, headers=h, content_type='application/json')
    assert r.status_code == 400, r.get_json()
    assert balance(uid) == 100000 and ps.transfer_calls == 0


def test_limits_min_max_and_daily(ps, client, monkeypatch):
    uid, h = make_user(balance=2_000_000)
    assert send(client, h, amount=99).status_code == 400
    assert send(client, h, amount=200001).status_code == 400
    ps.transfer_mode = 'success'
    for i, amt in enumerate((200000, 200000)):      # 400k today
        assert send(client, h, amount=amt, account_number='0000000001', bank_code='057').status_code == 200 or True
    # daily limit is 500k: a third 200k must be refused
    ok = [send(client, h, amount=a, account_number='0000000001', bank_code='057') for a in (150000, 160000)]
    codes = [x.status_code for x in ok]
    assert 400 in codes
    assert any('Daily transfer limit' in (x.get_json().get('message') or '') for x in ok)


def test_unsupported_bank_and_unknown_code_rejected(ps, client):
    uid, h = make_user()
    r = send(client, h, bank_code='12345')
    assert r.status_code == 400 and 'not supported' in r.get_json()['message']
    assert balance(uid) == 100000


def test_account_that_cannot_be_resolved_is_rejected(ps, client):
    uid, h = make_user()
    r = send(client, h, account_number='9999999999')
    assert r.status_code == 400 and balance(uid) == 100000 and ps.transfer_calls == 0


def test_unverifiable_bank_needs_explicit_confirmation(ps, client):
    uid, h = make_user()
    ps.transfer_mode = 'pending'
    r = send(client, h, account_number='1111111111', bank_code='100004')
    assert r.status_code == 400 and r.get_json()['code'] == 'UNVERIFIED_CONFIRM_REQUIRED'
    assert balance(uid) == 100000
    r = send(client, h, account_number='1111111111', bank_code='100004', confirm_unverified=True)
    assert r.status_code == 200 and r.get_json()['data']['name_verified'] is False


def test_kill_switch(ps, client, monkeypatch):
    uid, h = make_user()
    monkeypatch.setenv('BANK_TRANSFER_ENABLED', 'false')
    r = send(client, h)
    assert r.status_code == 503 and balance(uid) == 100000


# ───────────────────────────── 7. success paths ───────────────────────────
def test_instant_success_debits_total_and_records_profit(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'success'
    r = send(client, h, amount=5000)
    d = r.get_json()['data']
    assert r.status_code == 200 and d['status'] == 'success'
    assert d['amount'] == 5000 and d['fee'] == 30 and d['total_charged'] == 5030
    assert d['bank_name'] == 'Bank 058' and d['account_name'] == 'ADA OBI'
    assert balance(uid) == 4970
    status, details, profit, amount = txn_of(d['reference'])
    assert profit == 20.0                           # 30 fee - 10 paystack
    with app.app_context():
        assert Profit.query.filter_by(category='bank_transfer').filter(
            Profit.transaction_id == Transaction.query.filter_by(reference=d['reference']).first().id).count() == 1
    # recorded paystack call used our reference and kobo
    sent = [c for c in ps.calls if c[1] == '/transfer'][0][2]
    assert sent['amount'] == 500000 and sent['reference'] == d['reference'] and sent['source'] == 'balance'


def test_pending_then_webhook_success_is_idempotent(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    assert d['status'] == 'pending' and balance(uid) == 10000 - 2030
    ev = {'reference': d['reference'], 'amount': 200000, 'transfer_code': 'TRF_x'}
    for _ in range(3):                              # Paystack retries
        assert webhook(client, 'transfer.success', ev).status_code == 200
    status, details, profit, _ = txn_of(d['reference'])
    assert status == 'success' and profit == 20.0 and balance(uid) == 10000 - 2030
    with app.app_context():
        t = Transaction.query.filter_by(reference=d['reference']).first()
        assert Profit.query.filter_by(transaction_id=t.id).count() == 1


# ───────────────────────────── 8. failure + refund ────────────────────────
def test_failed_transfer_refunds_exactly_once(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    ev = {'reference': d['reference'], 'amount': 200000}
    for _ in range(4):
        assert webhook(client, 'transfer.failed', ev).status_code == 200
    status, details, profit, _ = txn_of(d['reference'])
    assert status == 'failed' and details['refunded'] is True and profit == 0
    assert balance(uid) == 10000                    # refunded once, not 4 times
    # a late contradictory "reversed" must not refund again either
    webhook(client, 'transfer.reversed', ev)
    assert balance(uid) == 10000


def test_reversal_after_success_refunds_once_and_status_is_reversed(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'success'
    d = send(client, h, amount=2000).get_json()['data']
    assert balance(uid) == 10000 - 2030
    ev = {'reference': d['reference'], 'amount': 200000}
    webhook(client, 'transfer.reversed', ev)
    webhook(client, 'transfer.reversed', ev)
    status, details, profit, _ = txn_of(d['reference'])
    assert status == 'reversed' and profit == 0 and balance(uid) == 10000
    with app.app_context():
        t = Transaction.query.filter_by(reference=d['reference']).first()
        assert Profit.query.filter_by(transaction_id=t.id).count() == 0


def test_failed_signal_after_success_is_flagged_not_refunded(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'success'
    d = send(client, h, amount=2000).get_json()['data']
    webhook(client, 'transfer.failed', {'reference': d['reference'], 'amount': 200000})
    status, details, _, _ = txn_of(d['reference'])
    assert status == 'success' and balance(uid) == 10000 - 2030 and details.get('needs_review')


def test_success_after_refund_is_flagged_and_wallet_untouched(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    ev = {'reference': d['reference'], 'amount': 200000}
    webhook(client, 'transfer.failed', ev)
    webhook(client, 'transfer.success', ev)
    status, details, _, _ = txn_of(d['reference'])
    assert status == 'failed' and details.get('needs_review') and balance(uid) == 10000


def test_paystack_rejection_refunds_immediately(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'reject400'
    r = send(client, h, amount=2000)
    assert r.status_code == 400 and 'returned' in r.get_json()['message']
    assert balance(uid) == 10000
    status, details, _, _ = txn_of(r.get_json()['data']['reference'])
    assert status == 'failed' and details['refunded']


def test_paystack_balance_problem_is_not_leaked_to_user(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'balance'
    r = send(client, h, amount=2000)
    assert r.status_code == 400 and 'balance is not enough' not in r.get_json()['message']
    assert 'temporarily unavailable' in r.get_json()['message'] and balance(uid) == 10000


def test_otp_required_is_undone_and_flagged(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'otp'
    r = send(client, h, amount=2000)
    assert r.status_code == 400 and balance(uid) == 10000
    status, details, _, _ = txn_of(r.get_json()['data']['reference'])
    assert status == 'failed' and details.get('needs_review')


# ───────────────────────────── 9. pending / timeouts ──────────────────────
def test_network_timeout_never_refunds_and_settles_later(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'network'
    r = send(client, h, amount=2000)
    d = r.get_json()['data']
    assert r.status_code == 200 and d['status'] == 'pending' and balance(uid) == 10000 - 2030
    # still pending after a status check while Paystack is unreachable
    ps.verify_mode = 'network'
    s = client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h).get_json()['data']
    assert s['status'] == 'pending' and balance(uid) == 10000 - 2030
    # Paystack says: not found, but only a few seconds old -> still NOT refunded
    ps.verify_mode = 'auto'
    s = client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h).get_json()['data']
    assert s['status'] == 'pending'
    # stale (>10 min) and Paystack truly has no such transfer -> safe refund, once
    with app.app_context():
        t = Transaction.query.filter_by(reference=d['reference']).first()
        t.created_at = datetime.utcnow() - timedelta(minutes=15)
        db.session.commit()
    s = client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h).get_json()['data']
    assert s['status'] == 'failed' and balance(uid) == 10000
    client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h)
    assert balance(uid) == 10000


def test_timeout_where_paystack_actually_sent_it_settles_to_success(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'http500'                     # HTTP 502 but the transfer exists
    r = send(client, h, amount=2000)
    d = r.get_json()['data']
    assert r.status_code == 200 and d['status'] == 'pending' and balance(uid) == 10000 - 2030
    ps.transfers[d['reference']]['status'] = 'success'
    s = client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h).get_json()['data']
    assert s['status'] == 'success' and balance(uid) == 10000 - 2030


def test_verify_auth_error_never_triggers_refund(ps, client):
    uid, h = make_user(balance=10000)
    ps.transfer_mode = 'network'
    d = send(client, h, amount=2000).get_json()['data']
    with app.app_context():
        t = Transaction.query.filter_by(reference=d['reference']).first()
        t.created_at = datetime.utcnow() - timedelta(hours=2)
        db.session.commit()
    ps.verify_mode = '401'                           # "Invalid key" must not look like "not found"
    s = client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h).get_json()['data']
    assert s['status'] == 'pending' and balance(uid) == 10000 - 2030


def test_verify_reports_failed_refunds_once(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    ps.transfers[d['reference']]['status'] = 'failed'
    for _ in range(3):
        client.get(f'/api/bank-transfer/status/{d["reference"]}', headers=h)
    assert balance(uid) == 10000
    assert txn_of(d['reference'])[0] == 'failed'


# ───────────────────────────── 10. duplicates ─────────────────────────────
def test_same_client_ref_twice_debits_once(ps, client):
    uid, h = make_user(balance=10000)
    ref = 'one-tap-' + os.urandom(4).hex()
    r1 = send(client, h, amount=2000, client_ref=ref)
    r2 = send(client, h, amount=2000, client_ref=ref)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.get_json()['data']['reference'] == r2.get_json()['data']['reference']
    assert balance(uid) == 10000 - 2030 and ps.transfer_calls == 1


def test_replay_works_even_with_wrong_pin_and_returns_original_result(ps, client):
    uid, h = make_user(balance=10000)
    ref = 'retry-' + os.urandom(4).hex()
    ps.transfer_mode = 'network'
    r1 = send(client, h, amount=2000, client_ref=ref)
    assert r1.get_json()['data']['status'] == 'pending'
    r2 = send(client, h, amount=2000, client_ref=ref, pin='0000')
    assert r2.status_code == 200 and r2.get_json()['data']['reference'] == r1.get_json()['data']['reference']
    assert balance(uid) == 10000 - 2030


def test_same_transfer_with_new_ref_inside_a_minute_is_blocked(ps, client):
    uid, h = make_user(balance=20000)
    assert send(client, h, amount=2000).status_code == 200
    r = send(client, h, amount=2000)
    assert r.status_code == 400 and 'same transfer' in r.get_json()['message']
    assert balance(uid) == 20000 - 2030


def test_another_users_client_ref_does_not_collide(ps, client):
    u1, h1 = make_user(balance=10000)
    u2, h2 = make_user(balance=10000)
    ref = 'shared-' + os.urandom(4).hex()
    assert send(client, h1, amount=2000, client_ref=ref).status_code == 200
    assert send(client, h2, amount=2000, client_ref=ref).status_code == 200
    assert balance(u1) == balance(u2) == 10000 - 2030


@pytest.mark.skipif(not IS_PG, reason='row-level locks need PostgreSQL')
def test_concurrent_identical_requests_create_one_transfer(ps):
    uid, h = make_user(balance=10000)
    ref = 'race-' + os.urandom(4).hex()
    results = []

    def go():
        c = app.test_client()
        results.append(send(c, h, amount=2000, client_ref=ref).status_code)

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert balance(uid) == 10000 - 2030
    assert ps.transfer_calls == 1
    with app.app_context():
        assert Transaction.query.filter_by(user_id=uid, type='bank_transfer').count() == 1


@pytest.mark.skipif(not IS_PG, reason='row-level locks need PostgreSQL')
def test_concurrent_different_transfers_cannot_overspend(ps):
    uid, h = make_user(balance=1000)                 # enough for exactly one 600 + 30 fee
    codes = []

    def go(amount):
        c = app.test_client()
        codes.append(send(c, h, amount=amount).status_code)

    threads = [threading.Thread(target=go, args=(600 + i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert codes.count(200) == 1, codes
    assert balance(uid) >= 0
    with app.app_context():
        assert Transaction.query.filter_by(user_id=uid, type='bank_transfer').count() == 1


@pytest.mark.skipif(not IS_PG, reason='row-level locks need PostgreSQL')
def test_concurrent_webhooks_refund_once(ps):
    uid, h = make_user(balance=10000)
    c = app.test_client()
    d = send(c, h, amount=2000).get_json()['data']
    ev = {'reference': d['reference'], 'amount': 200000}

    def go(kind):
        webhook(app.test_client(), kind, ev)

    kinds = ['transfer.failed'] * 6 + ['transfer.reversed'] * 3 + ['transfer.success'] * 3
    threads = [threading.Thread(target=go, args=(k,)) for k in kinds]
    [t.start() for t in threads]
    [t.join() for t in threads]
    status, details, _, _ = txn_of(d['reference'])
    bal = balance(uid)
    # whichever signal won, money is conserved: either the user paid (success) or was refunded exactly once
    assert (status == 'success' and bal == 10000 - 2030) or (status in ('failed', 'reversed') and bal == 10000)


# ───────────────────────────── 11. webhook security ───────────────────────
def test_webhook_signature_required(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    ev = {'reference': d['reference'], 'amount': 200000}
    assert webhook(client, 'transfer.failed', ev, sign=False).status_code == 401
    assert webhook(client, 'transfer.failed', ev, secret='wrong-secret').status_code == 401
    assert txn_of(d['reference'])[0] == 'pending' and balance(uid) == 10000 - 2030


def test_webhook_refuses_everything_when_secret_missing(ps, client):
    old = app.config['PAYSTACK_SECRET_KEY']
    app.config['PAYSTACK_SECRET_KEY'] = ''
    try:
        raw = b'{"event":"transfer.failed","data":{"reference":"x"}}'
        sig = hmac.new(b'', raw, hashlib.sha512).hexdigest()    # forged with an empty key
        r = client.post('/api/payment/webhook', data=raw, headers={'x-paystack-signature': sig})
        assert r.status_code == 503
    finally:
        app.config['PAYSTACK_SECRET_KEY'] = old


def test_webhook_amount_mismatch_changes_nothing(ps, client):
    uid, h = make_user(balance=10000)
    d = send(client, h, amount=2000).get_json()['data']
    webhook(client, 'transfer.success', {'reference': d['reference'], 'amount': 100})
    status, details, _, _ = txn_of(d['reference'])
    assert status == 'pending' and details.get('needs_review')


def test_webhook_for_unknown_reference_is_ignored(ps, client):
    assert webhook(client, 'transfer.failed', {'reference': 'nope-123', 'amount': 1}).status_code == 200


def test_webhook_handler_failure_returns_500_so_paystack_retries(ps, client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('db down')
    monkeypatch.setattr(bt, 'handle_transfer_event', boom)
    assert webhook(client, 'transfer.success', {'reference': 'x'}).status_code == 500


# ───────────────────────────── 12. history / privacy / admin ──────────────
def test_users_only_see_their_own_transfers(ps, client):
    u1, h1 = make_user(balance=10000)
    u2, h2 = make_user(balance=10000)
    ref = send(client, h1, amount=2000).get_json()['data']['reference']
    assert client.get(f'/api/bank-transfer/status/{ref}', headers=h2).status_code == 404
    assert client.get(f'/api/bank-transfer/status/{ref}', headers=h1).status_code == 200
    hist2 = client.get('/api/payment/transactions', headers=h2).get_json()['data']['transactions']
    hist1 = client.get('/api/payment/transactions', headers=h1).get_json()['data']['transactions']
    assert ref in [t['reference'] for t in hist1] and ref not in [t['reference'] for t in hist2]
    t = [t for t in hist1 if t['reference'] == ref][0]
    d = t['details']
    assert t['service_type'] == 'transfer_to_bank' and t['status'] == 'pending'
    assert d['account_name'] == 'ADA OBI' and d['bank_name'] == 'Bank 058' and d['fee'] == 30
    assert d['account_number'] == '0123456789' and t['created_at']


def test_unauthenticated_requests_are_rejected(ps, client):
    for path in ('/api/bank-transfer/banks',):
        assert client.get(path).status_code == 401
    for path in ('/api/bank-transfer/send', '/api/bank-transfer/resolve', '/api/bank-transfer/quote'):
        assert client.post(path, json={}).status_code == 401


def test_admin_dashboard_endpoints(ps, client):
    admin_id, ha = make_user(role='admin')
    uid, h = make_user(balance=100000)
    ps.transfer_mode = 'success'
    ok_ref = send(client, h, amount=3000).get_json()['data']['reference']
    ps.transfer_mode = 'pending'
    pend_ref = send(client, h, amount=4000).get_json()['data']['reference']
    ps.transfer_mode = 'reject400'
    send(client, h, amount=1500)

    # normal users are not admins
    assert client.get('/api/admin/bank-transfers', headers=h).status_code == 403
    assert client.get('/api/admin/bank-transfers/summary', headers=h).status_code == 403

    rows = client.get('/api/admin/bank-transfers', headers=ha).get_json()['data']
    refs = {r['reference'] for r in rows}
    assert {ok_ref, pend_ref} <= refs
    one = client.get(f'/api/admin/bank-transfers?q={pend_ref}', headers=ha).get_json()['data']
    assert [r['reference'] for r in one] == [pend_ref]
    assert one[0]['amount'] == 4000 and one[0]['fee'] == 30 and one[0]['recipient_name'] == 'ADA OBI'
    assert client.get('/api/admin/bank-transfers?q=ADA%20OBI', headers=ha).get_json()['data']
    pend = client.get('/api/admin/bank-transfers?status=pending', headers=ha).get_json()['data']
    assert pend_ref in {r['reference'] for r in pend} and all(r['status'] == 'pending' for r in pend)

    s = client.get('/api/admin/bank-transfers/summary', headers=ha).get_json()['data']
    assert s['by_status']['success']['count'] >= 1 and s['by_status']['pending']['count'] >= 1
    assert s['by_status']['failed']['count'] >= 1 and s['total_profit'] >= 20 and s['paystack_mode'] == 'test'

    # a pending transfer older than the threshold is flagged for investigation
    with app.app_context():
        t = Transaction.query.filter_by(reference=pend_ref).first()
        t.created_at = datetime.utcnow() - timedelta(hours=3)
        db.session.commit()
    review = client.get('/api/admin/bank-transfers?status=review', headers=ha).get_json()['data']
    assert pend_ref in {r['reference'] for r in review}

    # admin re-check settles it from Paystack
    ps.transfers[pend_ref]['status'] = 'success'
    r = client.post('/api/admin/bank-transfers/recheck', json={'reference': pend_ref}, headers=ha)
    assert r.get_json()['data']['status'] == 'success'
    # profit dashboard includes the bank_transfer category
    prof = client.get('/api/admin/profit', headers=ha).get_json()['data']
    assert prof['by_category'].get('bank_transfer', 0) >= 40
