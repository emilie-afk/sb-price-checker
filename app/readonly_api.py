"""Read-only API (contract v1) for the management dashboard's server.

    GET /api/readonly/v1[/datasets/<name>[/<id>]]
    Authorization: Bearer <READONLY_API_TOKEN>

Its own credential only (READONLY_API_TOKEN, plus READONLY_API_TOKEN_NEXT during a rotation), switched on only by
READONLY_API_ENABLED=true. The browser session, the site password and the signing key are never accepted here, and
the token reaches nothing else (every other route still needs a signed-in session). GET only.

It reuses the readers the pages use (market_position_counts, product_position_rows, per_competitor_diffs), so the
figures match the dashboard and the products page, and it never collects, syncs, matches, calls the model or
writes. Not returned: AI explanations, reviewer names, collection log messages and any configuration.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone

from flask import Blueprint, Response, request
from werkzeug.exceptions import HTTPException

from .database import get_db
from .routes import market_position_counts, product_position_rows, per_competitor_diffs, POSITIONS

SCHEMA_VERSION = '1.0'
APP = {'id': 'sb-price-checker', 'name': 'Competitor Price Checker', 'url': 'https://sb-price-checker.onrender.com/'}
MIN_TOKEN = 32
OTHER_SECRETS = ('APP_PASSWORD', 'FLASK_SECRET_KEY', 'ANTHROPIC_API_KEY')
RATE = (120, 60.0)          # per credential, per process (best effort)
FAIL_RATE = (20, 60.0)      # failed attempts per client address
TIMEZONE = 'UTC'            # stored timestamps are UTC; the pages show Vietnam time

bp = Blueprint('readonly_api', __name__, url_prefix='/api/readonly/v1')

_hits = {}


def _limited(key, limit, window):
    now = time.monotonic()
    start, n = _hits.get(key, (now, 0))
    if now - start >= window:
        start, n = now, 0
    n += 1
    _hits[key] = (start, n)
    if len(_hits) > 5000:
        _hits.clear()
    return int(start + window - now) + 1 if n > limit else 0


class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


HEADERS = {
    'Cache-Control': 'no-store, private, max-age=0', 'Pragma': 'no-cache', 'Vary': 'Authorization',
    'X-Content-Type-Options': 'nosniff', 'X-Robots-Tag': 'noindex',
}


def _json(body, status=200, headers=None):
    r = Response(json.dumps(body, default=str), status=status, mimetype='application/json')
    for k, v in {**HEADERS, **(headers or {})}.items():
        r.headers[k] = v
    return r


def _eq(a, b):
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(), hashlib.sha256(b.encode()).digest())


def _authenticate():
    if os.environ.get('READONLY_API_ENABLED', '') != 'true':
        raise ApiError(503, 'reporting_disabled', 'The read-only API is switched off for this app.')
    slots = [os.environ.get(k, '') for k in ('READONLY_API_TOKEN', 'READONLY_API_TOKEN_NEXT')]
    usable = [t for t in slots if len(t) >= MIN_TOKEN]
    if not usable:
        raise ApiError(503, 'reporting_not_configured', 'The read-only API has no credential configured.')
    for name in OTHER_SECRETS:
        other = os.environ.get(name, '')
        if other and any(_eq(t, other) for t in usable):
            raise ApiError(503, 'reporting_misconfigured', 'The read-only credential must differ from every other secret of this app.')
    for k in request.args:
        if re.fullmatch(r'(?i)token|access_token|api_key|key|secret|auth', k):
            raise ApiError(400, 'credential_in_url', 'Send the credential in the Authorization header, never in the address.')
    m = re.fullmatch(r'Bearer ([A-Za-z0-9._~+/=-]{1,512})', request.headers.get('Authorization', ''))
    slot = 0
    if m:
        for i, t in enumerate(slots):
            if len(t) >= MIN_TOKEN and _eq(m.group(1), t):
                slot = slot or i + 1
    if not slot:
        wait = _limited('fail:' + (request.remote_addr or 'unknown'), *FAIL_RATE)
        if wait:
            raise ApiError(429, 'rate_limited', 'Too many failed attempts. Try again later.', {'Retry-After': str(wait)})
        raise ApiError(401, 'unauthorized', 'A valid read-only credential is required.', {'WWW-Authenticate': 'Bearer realm="readonly"'})
    kid = hashlib.sha256(('sb-readonly-key-id:' + m.group(1)).encode()).hexdigest()[:16]
    wait = _limited('tok:' + kid, *RATE)
    if wait:
        raise ApiError(429, 'rate_limited', 'Too many requests. Slow down.', {'Retry-After': str(wait)})
    return slot


def _args(allowed, page=None):
    for k in request.args:
        if k not in allowed and not (page and k in ('limit', 'cursor')):
            raise ApiError(400, 'invalid_request', f'Unknown parameter: {k[:40]}.')
        if len(request.args.getlist(k)) > 1:
            raise ApiError(400, 'invalid_request', f'Repeat a parameter at most once: {k[:40]}.')
    if not page:
        return None, None
    raw = request.args.get('limit')
    try:
        limit = page[0] if raw is None else int(raw)
    except ValueError:
        limit = -1
    if limit < 1 or limit > page[1]:
        raise ApiError(400, 'invalid_request', f'limit must be 1-{page[1]}.')
    cur = request.args.get('cursor')
    offset = 0
    if cur is not None:
        try:
            if len(cur) > 400 or not re.fullmatch(r'[A-Za-z0-9_-]+', cur):
                raise ValueError
            offset = int(json.loads(base64.urlsafe_b64decode(cur + '=' * (-len(cur) % 4)))['o'])
        except Exception:
            raise ApiError(400, 'invalid_request', 'Invalid cursor.')
        if offset < 0:
            raise ApiError(400, 'invalid_request', 'Invalid cursor.')
    return limit, offset


def _cursor(offset):
    return base64.urlsafe_b64encode(json.dumps({'o': offset}, separators=(',', ':')).encode()).decode().rstrip('=')


def _page(items, limit, offset):
    if offset > len(items):
        raise ApiError(400, 'invalid_request', 'Invalid cursor.')
    page = items[offset:offset + limit]
    nxt = _cursor(offset + limit) if offset + limit < len(items) else None
    return page, {'limit': limit, 'next_cursor': nxt, 'has_more': nxt is not None, 'total': len(items)}


def _iso(v):
    if not v:
        return None
    s = str(v)[:19]
    try:
        return datetime.strptime(s, '%Y-%m-%dT%H:%M:%S').replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z')
    except ValueError:
        return None


def _envelope(dataset, data, updated=None, status=None, reasons=None, pagination=None, filters=None):
    if status is None:
        status = 'empty' if isinstance(data, list) and not data else 'ok'
    return {
        'schema_version': SCHEMA_VERSION, 'app': APP['id'], 'app_name': APP['name'], 'dataset': dataset,
        'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'data_updated_at': updated, 'data_updated_at_basis': 'source' if updated else 'unknown',
        'status': status, 'status_reasons': reasons or [], 'timezone': TIMEZONE, 'currency': 'USD', 'units': {'differences': 'percent'},
        'filters': filters or {}, 'period': None, 'pagination': pagination, 'links': {'app': APP['url']}, 'data': data,
    }


def _round(v, n=2):
    return None if v is None else round(float(v), n)


@bp.route('', methods=['GET', 'HEAD'], strict_slashes=False)
@bp.route('/meta', methods=['GET', 'HEAD'])
def meta():
    _args(set())
    data = {
        'app': APP, 'contract': {'schema_version': SCHEMA_VERSION, 'base_path': '/api/readonly/v1'}, 'saved_records': 'available',
        'notes': ['Figures match the dashboard and products page (same readers).', 'AI explanations and log messages are not returned.'],
        'datasets': [
            {'name': 'summary', 'description': 'Dashboard counts: tracked products, competitor catalogue, matches and market position.', 'detail': False, 'filters': [], 'recommended_poll_minutes': 360},
            {'name': 'products', 'description': 'Products with their market position and per-competitor difference.', 'detail': True, 'filters': ['position'], 'pagination': {'default_limit': 100, 'max_limit': 500}, 'recommended_poll_minutes': 360},
            {'name': 'collection-runs', 'description': 'Recent collection runs per competitor (no messages).', 'detail': False, 'filters': ['source'], 'pagination': {'default_limit': 20, 'max_limit': 100}, 'recommended_poll_minutes': 360},
        ],
    }
    return _json(_envelope(None, data))


@bp.route('/datasets/summary', methods=['GET', 'HEAD'])
def summary():
    _args(set())
    db = get_db()
    one = lambda sql: db.execute(sql).fetchone()[0]
    below, above, near = market_position_counts(db)
    synced = one("SELECT MAX(synced_at) FROM sb_products WHERE synced_at IS NOT NULL")
    last_run = one("SELECT MAX(ran_at) FROM collection_log WHERE status = 'success'")
    data = {
        'tracked_products': one('SELECT COUNT(*) FROM sb_products WHERE tracked=1'),
        'store_synced_at': _iso(synced),
        'competitor_products': one('SELECT COUNT(*) FROM competitor_products'),
        'competitor_variants': one('SELECT COUNT(*) FROM competitor_variants'),
        'matches_pending_review': one("SELECT COUNT(*) FROM matches WHERE status='pending'"),
        'matches_accepted': one("SELECT COUNT(*) FROM matches WHERE status='accepted'"),
        'market_position': {'sb_pricier': below, 'sb_cheaper': above, 'near_market': near},
        'competitor_products_by_source': {r[0]: r[1] for r in db.execute('SELECT source, COUNT(*) FROM competitor_products GROUP BY source ORDER BY source').fetchall()},
        'last_successful_collection_at': _iso(last_run),
    }
    updated = max([x for x in (_iso(synced), _iso(last_run)) if x], default=None)
    return _json(_envelope('summary', data, updated))


@bp.route('/datasets/products', methods=['GET', 'HEAD'])
def products():
    limit, offset = _args({'position'}, (100, 500))
    position = request.args.get('position')
    if position is not None and position not in POSITIONS:
        raise ApiError(400, 'invalid_request', 'Invalid value for position.')
    db = get_db()
    rows = product_position_rows(db, position)
    diffs, exact = per_competitor_diffs(db)
    items = [{
        'id': r[0], 'title': r[1], 'product_type': r[2], 'price_min': _round(r[3]), 'price_max': _round(r[4]),
        'accepted_matches': r[5], 'position': r[6], 'min_difference_pct': _round(r[7], 1),
        'competitors': {src: {'average_difference_pct': _round(d, 1), 'same_size_match': bool(exact.get(r[0], {}).get(src))} for src, d in sorted(diffs.get(r[0], {}).items())},
        'open_url': APP['url'].rstrip('/') + f'/products/{r[0]}',
    } for r in rows]
    page, pagination = _page(items, limit, offset)
    synced = db.execute("SELECT MAX(synced_at) FROM sb_products WHERE synced_at IS NOT NULL").fetchone()[0]
    return _json(_envelope('products', page, _iso(synced), pagination=pagination, filters={'position': position} if position else {}))


@bp.route('/datasets/products/<int:product_id>', methods=['GET', 'HEAD'])
def product(product_id):
    _args(set())
    db = get_db()
    p = db.execute('SELECT id, title, product_type, price_min, price_max, in_stock, synced_at FROM sb_products WHERE id=%s AND tracked=1', (product_id,)).fetchone()
    if not p:
        raise ApiError(404, 'not_found', 'No such record.')
    variants = db.execute('SELECT variant_title, price, available FROM sb_variants WHERE product_id=%s ORDER BY price ASC', (product_id,)).fetchall()
    matches = db.execute('''
        SELECT m.id, m.relationship, m.confidence, m.status, m.price_diff_pct, m.market_position,
               cp.source, cp.title, cp.url, cv.variant_title, cv.price, cv.available, cv.collected_at
        FROM matches m
        JOIN competitor_variants cv ON cv.id = m.competitor_variant_id
        JOIN competitor_products cp ON cp.id = cv.product_id
        WHERE m.sb_product_id = %s AND m.status IN ('accepted', 'pending')
        ORDER BY m.confidence DESC, m.id
    ''', (product_id,)).fetchall()
    data = {
        'id': p[0], 'title': p[1], 'product_type': p[2], 'price_min': _round(p[3]), 'price_max': _round(p[4]), 'in_stock': bool(p[5] if p[5] is not None else 1),
        'variants': [{'title': v[0], 'price': _round(v[1]), 'available': bool(v[2])} for v in variants],
        'matches': [{'id': m[0], 'relationship': m[1], 'confidence': m[2], 'status': m[3], 'difference_pct': _round(m[4], 1), 'market_position': m[5],
                     'competitor': m[6], 'competitor_title': m[7], 'competitor_url': m[8] if str(m[8] or '').startswith('https://') else None,
                     'variant_title': m[9], 'price': _round(m[10]), 'available': bool(m[11]), 'collected_at': _iso(m[12])} for m in matches],
        'open_url': APP['url'].rstrip('/') + f'/products/{p[0]}',
    }
    return _json(_envelope('products', data, _iso(p[6])))


@bp.route('/datasets/collection-runs', methods=['GET', 'HEAD'])
def collection_runs():
    limit, offset = _args({'source'}, (20, 100))
    source = request.args.get('source')
    if source is not None and not re.fullmatch(r'[a-z_]{1,40}', source):
        raise ApiError(400, 'invalid_request', 'Invalid value for source.')
    db = get_db()
    sql = 'SELECT id, source, products_found, status, ran_at FROM collection_log {} ORDER BY ran_at DESC, id DESC LIMIT 500'
    rows = (db.execute(sql.format('WHERE source = %s'), (source,)) if source else db.execute(sql.format(''))).fetchall()
    items = [{'id': r[0], 'source': r[1], 'products_found': r[2], 'status': r[3], 'ran_at': _iso(r[4])} for r in rows]
    page, pagination = _page(items, limit, offset)
    return _json(_envelope('collection-runs', page, items[0]['ran_at'] if items else None, pagination=pagination, filters={'source': source} if source else {}))


@bp.route('/<path:rest>', methods=['GET', 'HEAD'])
def _unknown(rest):
    raise ApiError(404, 'not_found', 'No such endpoint.')


@bp.route('', methods=['POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'], strict_slashes=False, endpoint='_write_root')
@bp.route('/<path:rest>', methods=['POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'], endpoint='_write_any')
def _write(rest=None):
    raise ApiError(405, 'method_not_allowed', 'This API is read-only: use GET.', {'Allow': 'GET, HEAD'})


STATEMENT_TIMEOUT_MS = 7000   # the database stops a slow statement itself; gunicorn's worker timeout is the outer bound


def _readonly_session():
    """Makes this request's own database connection read-only, with a statement timeout.

    The connection is opened for this request and closed when it ends (database.close_db), so these settings never
    reach another request. The database then refuses any write and cancels a statement that runs too long.
    """
    db = get_db()
    db.execute('SET TRANSACTION READ ONLY')
    db.execute('SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY')
    db.execute('SET statement_timeout = %d' % STATEMENT_TIMEOUT_MS)


@bp.before_request
def _guard():
    if request.method not in ('GET', 'HEAD'):
        raise ApiError(405, 'method_not_allowed', 'This API is read-only: use GET.', {'Allow': 'GET, HEAD'})
    request.readonly_slot = _authenticate()
    if request.endpoint not in ('readonly_api.meta', 'readonly_api._unknown'):
        _readonly_session()


@bp.after_request
def _slot(resp):
    slot = getattr(request, 'readonly_slot', None)
    if slot:
        resp.headers['X-Readonly-Key-Slot'] = str(slot)
    return resp


@bp.errorhandler(ApiError)
def _api_error(e):
    return _json({'schema_version': SCHEMA_VERSION, 'app': APP['id'], 'error': {'code': e.code, 'message': e.message, 'ref': secrets.token_hex(6)}}, e.status, e.headers)


@bp.errorhandler(Exception)
def _unexpected(e):
    if isinstance(e, HTTPException):
        code = {400: 'invalid_request', 404: 'not_found', 405: 'method_not_allowed', 413: 'too_large'}.get(e.code, 'internal_error')
        return _json({'schema_version': SCHEMA_VERSION, 'app': APP['id'], 'error': {'code': code, 'message': 'Request refused.', 'ref': secrets.token_hex(6)}}, e.code or 500)
    ref = secrets.token_hex(6)
    print(f'[readonly-api] error ref {ref} {type(e).__name__}', flush=True)
    pg_code = e.args[0].get('C') if 'pg8000' in type(e).__module__ and e.args and isinstance(e.args[0], dict) else None
    if pg_code == '57014':
        code, status, msg = 'source_timeout', 504, 'The source did not answer in time.'
    elif pg_code == '25006':
        code, status, msg = 'internal_error', 500, 'Something went wrong while reading this app.'
    elif 'pg8000' in type(e).__module__ or isinstance(e, (OSError, ConnectionError)):
        code, status, msg = 'source_unavailable', 503, 'The database could not be read.'
    else:
        code, status, msg = 'internal_error', 500, 'Something went wrong while reading this app.'
    return _json({'schema_version': SCHEMA_VERSION, 'app': APP['id'], 'error': {'code': code, 'message': msg, 'ref': ref}}, status)
