"""Read-only API for the management dashboard (synthetic catalogue only).

Its own credential; GET only; the same figures as the dashboard and products page; nothing written; nothing
collected, synced, matched or sent to the model.
"""
import pytest

from tests.conftest import TEST_PASSWORD, TEST_SECRET, login, db_query, db_exec

TOKEN = 'synthetic-readonly-token-' + 'a' * 24
NEXT = 'synthetic-readonly-token-' + 'b' * 24
BASE = '/api/readonly/v1'


@pytest.fixture
def ro_env(env):
    env.setenv('READONLY_API_ENABLED', 'true')
    env.setenv('READONLY_API_TOKEN', TOKEN)
    env.delenv('READONLY_API_TOKEN_NEXT', raising=False)
    return env


def get(client, path, token=TOKEN, method='GET', **kw):
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    return client.open(BASE + path, method=method, headers=headers, **kw)


def seed_matches(app):
    rows = db_query(app, "SELECT p.id, v.id FROM sb_products p, competitor_variants v JOIN competitor_products c ON c.id = v.product_id "
                         "WHERE p.external_id IN ('sb-1','sb-4') AND c.external_id IN ('pd-1','pd-3') ORDER BY p.id, v.id")
    # sb-1 vs pd-1 (cheaper competitor), sb-4 vs pd-3 (pricier competitor); one pending match
    db_exec(app, "INSERT INTO matches (sb_product_id, competitor_variant_id, relationship, confidence, status, ai_explanation, price_diff_pct, market_position, reviewed_by, created_at) "
                 "VALUES (%s,%s,'exact',90,'accepted','SYNTHETIC AI TEXT',-20,'below_market','SYNTHETIC REVIEWER','2026-01-01T00:00:00')", (rows[0][0], rows[0][1]))
    db_exec(app, "INSERT INTO matches (sb_product_id, competitor_variant_id, relationship, confidence, status, price_diff_pct, market_position, created_at) "
                 "VALUES (%s,%s,'exact',80,'accepted',15,'above_market','2026-01-01T00:00:00')", (rows[-1][0], rows[-1][1]))
    db_exec(app, "INSERT INTO matches (sb_product_id, competitor_variant_id, relationship, confidence, status, price_diff_pct, created_at) "
                 "VALUES (%s,%s,'similar',50,'pending',3,'2026-01-01T00:00:00')", (rows[0][0], rows[-1][1]))
    return rows[0][0]


def test_off_unset_and_colliding_credentials_fail_closed(client, env):
    env.setenv('READONLY_API_ENABLED', 'false'); env.setenv('READONLY_API_TOKEN', TOKEN)
    assert get(client, '/datasets/summary').status_code == 503
    env.setenv('READONLY_API_ENABLED', 'true'); env.setenv('READONLY_API_TOKEN', 'short')
    assert get(client, '/datasets/summary', 'short').get_json()['error']['code'] == 'reporting_not_configured'
    env.setenv('READONLY_API_TOKEN', TEST_SECRET)
    assert get(client, '/datasets/summary', TEST_SECRET).get_json()['error']['code'] == 'reporting_misconfigured'


def test_rejects_missing_wrong_session_and_other_secrets(client, ro_env):
    assert get(client, '/datasets/summary', None).status_code == 401
    assert get(client, '/datasets/summary', 'x' * 40).status_code == 401
    assert get(client, '/datasets/summary', TEST_PASSWORD).status_code == 401
    assert login(client).status_code == 302          # a signed-in browser session is not a credential here
    assert get(client, '/datasets/summary', None).status_code == 401
    assert get(client, '/datasets/summary?token=' + TOKEN, None).get_json()['error']['code'] == 'credential_in_url'


def test_token_reaches_nothing_else_and_cannot_write(client, ro_env):
    for path in ('/', '/products', '/export.csv', '/mcg-status'):
        r = client.get(path, headers={'Authorization': f'Bearer {TOKEN}', 'X-Requested-With': 'fetch'})
        assert r.status_code == 401, path
    for path in ('/collect', '/sync-sb', '/match', '/refresh-prices'):
        assert client.post(path, headers={'Authorization': f'Bearer {TOKEN}', 'X-Requested-With': 'fetch'}).status_code == 401, path
    for m in ('POST', 'PUT', 'DELETE', 'PATCH'):
        r = get(client, '/datasets/products', method=m)
        assert r.status_code == 405 and r.headers['Allow'] == 'GET, HEAD', m


def test_rotation_and_revocation(client, ro_env):
    ro_env.setenv('READONLY_API_TOKEN_NEXT', NEXT)
    assert get(client, '/datasets/summary', NEXT).headers['X-Readonly-Key-Slot'] == '2'
    ro_env.setenv('READONLY_API_TOKEN', NEXT); ro_env.delenv('READONLY_API_TOKEN_NEXT')
    assert get(client, '/datasets/summary', TOKEN).status_code == 401


def test_figures_match_the_pages_and_private_fields_stay_out(app, client, ro_env):
    pid = seed_matches(app)
    before = db_query(app, 'SELECT (SELECT COUNT(*) FROM matches), (SELECT COUNT(*) FROM collection_log), (SELECT COUNT(*) FROM app_tasks), (SELECT COUNT(*) FROM sb_products)')
    s = get(client, '/datasets/summary')
    assert s.status_code == 200 and 'no-store' in s.headers['Cache-Control'] and 'Access-Control-Allow-Origin' not in s.headers
    d = s.get_json()['data']
    assert d['matches_accepted'] == 2 and d['matches_pending_review'] == 1
    assert d['market_position'] == {'sb_pricier': 1, 'sb_cheaper': 1, 'near_market': 0}
    assert d['competitor_products_by_source']['planet_desert'] == 5
    p = get(client, '/datasets/products').get_json()
    ids = [x['id'] for x in p['data']]
    from app.routes import product_position_rows
    from app.database import _connect
    with app.app_context():
        db = _connect()
        expect = [r[0] for r in product_position_rows(db)]
        db.close()
    assert ids == expect
    row = next(x for x in p['data'] if x['id'] == pid)
    assert row['position'] == 'below_market' and row['min_difference_pct'] == -20.0
    assert row['competitors']['planet_desert'] == {'average_difference_pct': -20.0, 'same_size_match': True}
    det = get(client, f'/datasets/products/{pid}').get_json()['data']
    text = str(det)
    assert 'SYNTHETIC AI TEXT' not in text and 'SYNTHETIC REVIEWER' not in text
    assert {m['status'] for m in det['matches']} == {'accepted', 'pending'}
    runs = get(client, '/datasets/collection-runs').get_json()
    assert runs['data'][0]['source'] == 'planet_desert' and 'message' not in runs['data'][0]
    assert db_query(app, 'SELECT (SELECT COUNT(*) FROM matches), (SELECT COUNT(*) FROM collection_log), (SELECT COUNT(*) FROM app_tasks), (SELECT COUNT(*) FROM sb_products)') == before


def test_filters_pagination_and_errors(app, client, ro_env):
    seed_matches(app)
    assert [x['position'] for x in get(client, '/datasets/products?position=above_market').get_json()['data']] == ['above_market']
    p1 = get(client, '/datasets/products?limit=2').get_json()
    assert len(p1['data']) == 2 and p1['pagination']['has_more']
    p2 = get(client, '/datasets/products?limit=2&cursor=' + p1['pagination']['next_cursor']).get_json()
    assert p2['data'][0]['id'] not in [x['id'] for x in p1['data']]
    for q in ('?limit=0', '?limit=501', '?cursor=***', '?position=nope', '?nope=1', '?limit=1&limit=2'):
        assert get(client, '/datasets/products' + q).status_code == 400, q
    assert get(client, '/datasets/products/999999').status_code == 404
    assert get(client, '/datasets/unknown').status_code == 404
    db_exec(app, 'DELETE FROM matches'); db_exec(app, 'DELETE FROM collection_log')
    r = get(client, '/datasets/collection-runs').get_json()
    assert r['status'] == 'empty' and r['data'] == [] and r['data_updated_at'] is None


def test_database_session_is_read_only_with_a_statement_timeout(app, client, ro_env, monkeypatch):
    """Each read-only request's own connection refuses writes and stops slow statements; other requests are unchanged."""
    from app import readonly_api
    from app.database import get_db
    seen = {}

    def spy():
        db = get_db()
        seen['ro'] = db.execute("SELECT current_setting('transaction_read_only')").fetchone()[0]
        seen['st'] = db.execute("SELECT current_setting('statement_timeout')").fetchone()[0]
        try:
            db.execute('CREATE TABLE readonly_probe (n int)')
            seen['write'] = 'allowed'
        except Exception as e:  # pg8000 DatabaseError
            seen['write'] = e.args[0].get('C')
        return []
    monkeypatch.setattr(readonly_api, 'product_position_rows', lambda *a, **k: spy())
    get(client, '/datasets/products')
    assert seen == {'ro': 'on', 'st': '7s', 'write': '25006'}
    # the app's own connection in another request is untouched
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT current_setting('transaction_read_only')").fetchone()[0] == 'off'


def test_slow_statement_is_cancelled_by_the_database_and_reported_as_timeout(app, client, ro_env, monkeypatch):
    from app import readonly_api
    from app.database import get_db
    monkeypatch.setattr(readonly_api, 'STATEMENT_TIMEOUT_MS', 100)
    monkeypatch.setattr(readonly_api, 'product_position_rows', lambda *a, **k: get_db().execute('SELECT pg_sleep(5)').fetchall())
    import time
    t0 = time.time()
    r = get(client, '/datasets/products')
    assert time.time() - t0 < 2
    assert r.status_code == 504 and r.get_json()['error']['code'] == 'source_timeout'
