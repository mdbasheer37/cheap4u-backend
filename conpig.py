# conpig.py
import os
from datetime import timedelta
from dotenv import load_dotenv

# override=False: Render dashboard env vars always win over .env file
load_dotenv(override=False)


def _fix_db_url(url):
    """Normalise any Postgres URL to the psycopg2 driver (the one in requirements.txt).

    Handles postgres://, postgresql:// and postgresql+psycopg:// (psycopg v3),
    which crashes with "No module named 'psycopg'" if v3 isn't installed.
    """
    if not url:
        return url
    for prefix in ('postgres://', 'postgresql+psycopg://', 'postgresql://'):
        if url.startswith(prefix):
            return 'postgresql+psycopg2://' + url[len(prefix):]
    return url


class Config:
    SECRET_KEY               = os.getenv('SECRET_KEY', 'cheap4u-secret-key')
    JWT_SECRET_KEY           = os.getenv('JWT_SECRET_KEY', 'cheap4u-jwt-key')
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(days=7)

    # Database — use os.environ directly (bypasses dotenv caching)
    # Tries DATABASE_URL first, then falls back to SQLite
    _raw_url = os.environ.get('DATABASE_URL') or os.getenv('DATABASE_URL', '')
    SQLALCHEMY_DATABASE_URI = _fix_db_url(_raw_url) or 'sqlite:///database.db'
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Connection pool settings to handle Render's cold starts.
    # 'connect_timeout' is a psycopg2 (Postgres)-only kwarg — it breaks
    # sqlite3.connect() if DATABASE_URL is ever missing/invalid and we
    # silently fall back to SQLite. Only apply it for Postgres.
    if SQLALCHEMY_DATABASE_URI.startswith('postgresql'):
        SQLALCHEMY_ENGINE_OPTIONS = {
            'pool_pre_ping': True,
            'pool_recycle':  300,
            'connect_args':  {'connect_timeout': 10},
        }
    else:
        SQLALCHEMY_ENGINE_OPTIONS = {
            'pool_pre_ping': True,
            'pool_recycle':  300,
        }

    PAYSTACK_SECRET_KEY  = os.getenv('PAYSTACK_SECRET_KEY', '')
    PAYSTACK_PUBLIC_KEY  = os.getenv('PAYSTACK_PUBLIC_KEY', '')

    CHEAPDATAHUB_API_KEY  = os.getenv('CHEAPDATAHUB_API_KEY', '')
    CHEAPDATAHUB_BASE_URL = os.getenv('CHEAPDATAHUB_BASE_URL',
                            'https://www.cheapdatahub.ng/api/v1/resellers/')

    VTUNAIJA_API_KEY  = os.getenv('VTUNAIJA_API_KEY', '')
    VTUNAIJA_BASE_URL = os.getenv('VTUNAIJA_BASE_URL',
                        'https://vtunaija.com.ng/api')

    TERMII_API_KEY   = os.getenv('TERMII_API_KEY', '')
    TERMII_SENDER_ID = os.getenv('TERMII_SENDER_ID', 'Cheap4uApp')

    DEBUG       = os.getenv('DEBUG', 'False').lower() == 'true'
    BACKEND_URL = os.getenv('BACKEND_URL',
                  'https://cheap4u-backend-z0a8.onrender.com')

    # ── Support Center — AI Chat Assistant ───────────────────────────
    # NEVER expose this key to the mobile app — it is only read here,
    # server-side, by ai_chat.py.
    GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
    GEMINI_MODEL   = os.getenv('GEMINI_MODEL', 'gemini-flash-latest')

    SUPPORT_PHONE  = os.getenv('SUPPORT_PHONE', '+2349037663816')
    SUPPORT_EMAIL  = os.getenv('SUPPORT_EMAIL', 'supportcheap4u@gmail.com')

    PROFIT_MARGIN_AIRTIME     = float(os.getenv('PROFIT_MARGIN_AIRTIME', '5'))
    PROFIT_MARGIN_ELECTRICITY = float(os.getenv('PROFIT_MARGIN_ELECTRICITY', '5'))
    PROFIT_MARGIN_EXAM_PIN    = float(os.getenv('PROFIT_MARGIN_EXAM_PIN', '10'))
