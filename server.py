from flask import Flask, request, jsonify, send_from_directory
import json, os, sqlite3, hashlib, hmac, time, urllib.request, urllib.parse, urllib.error
from functools import wraps

app = Flask(__name__, static_folder='static')

DB_PATH = os.environ.get('DB_PATH', 'portal_data.db')

# ─── DB INIT ───────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS store (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )''')
        conn.commit()

init_db()

# ─── API AUTH (fail-open until configured) ─────────────────
# Set BOTH PORTAL_PASSWORD and PORTAL_AUTH_SECRET in Railway to require login for
# the data API. Until both are set, the API stays open exactly as before — so
# there is no risk of locking anyone out before the frontend is ready.
PORTAL_PASSWORD    = os.environ.get('PORTAL_PASSWORD', '')
PORTAL_AUTH_SECRET = os.environ.get('PORTAL_AUTH_SECRET', '')
# These API paths never require the cookie: login itself, and the sync trigger
# (used by the internal auto-sync loop and the in-app "Sync now" button).
_AUTH_OPEN_PATHS = ('/api/login', '/api/keka-sync')

def _auth_on():
    return bool(PORTAL_PASSWORD and PORTAL_AUTH_SECRET)

def _make_token():
    exp = str(int(time.time()) + 7 * 24 * 3600)
    sig = hmac.new(PORTAL_AUTH_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()
    return exp + '.' + sig

def _valid_token(tok):
    try:
        exp, sig = (tok or '').split('.', 1)
        good = hmac.new(PORTAL_AUTH_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False

@app.before_request
def _api_gate():
    if not _auth_on():
        return  # fail-open: nothing changes until configured
    path = request.path
    if not path.startswith('/api/') or path in _AUTH_OPEN_PATHS:
        return
    # The daily IT report refresh pushes one key with its own token (IT_PUSH_TOKEN in Railway),
    # so it keeps working after the portal password is turned on.
    push_tok = os.environ.get('IT_PUSH_TOKEN', '')
    if (push_tok and request.method == 'POST' and path == '/api/set/wiom_keka_it_report'
            and hmac.compare_digest(request.headers.get('X-IT-Push-Token', ''), push_tok)):
        return
    # The same token may also READ data keys (for the OM phone agent's refresh),
    # but never the users key, and never write or delete.
    if (push_tok and request.method == 'GET' and path.startswith('/api/get/')
            and path != '/api/get/wiom_keka_users'
            and hmac.compare_digest(request.headers.get('X-IT-Push-Token', ''), push_tok)):
        return
    if not _valid_token(request.cookies.get('portal_auth', '')):
        return jsonify({'ok': False, 'error': 'auth required'}), 401

@app.route('/api/login', methods=['POST'])
def api_login():
    if not _auth_on():
        return jsonify({'ok': True, 'protection': False})
    body = request.get_json(force=True, silent=True) or {}
    pw = body.get('password') or ''
    valid = (pw == PORTAL_PASSWORD)
    if not valid:
        for usr in (_store_get('wiom_keka_users', []) or []):
            if isinstance(usr, dict) and usr.get('password') == pw and pw:
                valid = True
                break
    if not valid:
        return jsonify({'ok': False, 'error': 'invalid credentials'}), 401
    resp = jsonify({'ok': True, 'protection': True})
    resp.set_cookie('portal_auth', _make_token(), httponly=True, samesite='Lax',
                    secure=True, max_age=7 * 24 * 3600)
    return resp

# ─── API ───────────────────────────────────────────────────
@app.route('/api/get/<key>')
def api_get(key):
    with get_db() as conn:
        row = conn.execute('SELECT value FROM store WHERE key=?', (key,)).fetchone()
    if row:
        try:
            return jsonify({'ok': True, 'data': json.loads(row['value'])})
        except:
            return jsonify({'ok': True, 'data': row['value']})
    return jsonify({'ok': True, 'data': None})

@app.route('/api/set/<key>', methods=['POST'])
def api_set(key):
    value = request.get_json(force=True)
    with get_db() as conn:
        conn.execute('INSERT OR REPLACE INTO store (key,value) VALUES (?,?)',
                     (key, json.dumps(value)))
        conn.commit()
    return jsonify({'ok': True})

@app.route('/api/delete/<key>', methods=['DELETE'])
def api_delete(key):
    with get_db() as conn:
        conn.execute('DELETE FROM store WHERE key=?', (key,))
        conn.commit()
    return jsonify({'ok': True})

@app.route('/api/keys')
def api_keys():
    with get_db() as conn:
        rows = conn.execute('SELECT key FROM store').fetchall()
    return jsonify({'ok': True, 'keys': [r['key'] for r in rows]})

# ─── KEKA HRMS SYNC ────────────────────────────────────────
# Credentials come ONLY from environment variables (set these in Railway).
KEKA_CLIENT_ID     = os.environ.get('KEKA_CLIENT_ID', '')
KEKA_CLIENT_SECRET = os.environ.get('KEKA_CLIENT_SECRET', '')
KEKA_API_KEY       = os.environ.get('KEKA_API_KEY', '')
KEKA_BASE          = os.environ.get('KEKA_BASE', 'https://omniainformation.keka.com/api/v1')
KEKA_LAPTOP_TYPE   = os.environ.get('KEKA_LAPTOP_TYPE_ID', '9992eb42-d8ab-4d7e-9a1b-183e951eedab')

def _keka_token():
    body = urllib.parse.urlencode({
        'grant_type': 'kekaapi', 'scope': 'kekaapi',
        'client_id': KEKA_CLIENT_ID, 'client_secret': KEKA_CLIENT_SECRET, 'api_key': KEKA_API_KEY,
    }).encode()
    req = urllib.request.Request('https://login.keka.com/connect/token', data=body,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode()).get('access_token')
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = e.read().decode()[:400]
        except Exception:
            pass
        raise Exception('Keka token %s @ %s :: %s' % (e.code, req.full_url, detail))

def _keka_get_all(path, token):
    out, page = [], 1
    while True:
        url = '%s/%s?pageNumber=%d&pageSize=100' % (KEKA_BASE, path, page)
        req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token,
                                                   'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.loads(r.read().decode())
        if not d.get('succeeded') or not d.get('data'):
            break
        out += d['data']
        if page >= (d.get('totalPages') or 1):
            break
        page += 1
    return out

def _txt(v):
    # Keka fields can be a plain string or an object like {id,title}/{id,name}
    if isinstance(v, dict):
        return v.get('title') or v.get('name') or ''
    return v or ''

def _store_get(key, default):
    with get_db() as conn:
        row = conn.execute('SELECT value FROM store WHERE key=?', (key,)).fetchone()
    if not row:
        return default
    try:
        return json.loads(row['value'])
    except:
        return default

def _store_set(key, value):
    with get_db() as conn:
        conn.execute('INSERT OR REPLACE INTO store (key,value) VALUES (?,?)', (key, json.dumps(value)))
        conn.commit()

@app.route('/api/keka-sync', methods=['POST'])
def api_keka_sync():
    """Pull employees + assets from Keka HRMS and merge into the portal store."""
    if not (KEKA_CLIENT_ID and KEKA_CLIENT_SECRET and KEKA_API_KEY):
        return jsonify({'ok': False, 'error': 'Keka credentials are not set. Add the KEKA_CLIENT_ID, '
                        'KEKA_CLIENT_SECRET and KEKA_API_KEY environment variables in Railway.'}), 400
    try:
        # Fetch Keka data via the helpdesk proxy. The portal's own server IP is blocked
        # by Keka's firewall, but the helpdesk's IP is allowed — so we ask it to fetch.
        errors = []
        proxy_url = os.environ.get('HELPDESK_PROXY_URL',
                                   'https://wiom-helpdesk-production.up.railway.app/api/agent/keka-proxy')
        try:
            _body = json.dumps({'clientId': KEKA_CLIENT_ID, 'clientSecret': KEKA_CLIENT_SECRET,
                                'apiKey': KEKA_API_KEY}).encode()
            _preq = urllib.request.Request(proxy_url, data=_body,
                                           headers={'Content-Type': 'application/json',
                                                    'x-agent-key': os.environ.get('AGENT_SECRET', '')})
            with urllib.request.urlopen(_preq, timeout=180) as _r:
                _pd = json.loads(_r.read().decode())
        except Exception as e:
            # Include the proxy's own error body (e.g. "Keka token 401 ...") so the
            # sync status shows WHY it failed, not just "502 Bad Gateway".
            _detail = ''
            if isinstance(e, urllib.error.HTTPError):
                try:
                    _detail = ' :: ' + e.read().decode('utf-8', 'replace')[:300]
                except Exception:
                    pass
            _store_set('wiom_keka_sync_status', {'at': int(time.time()), 'ok': False,
                       'error': 'helpdesk proxy call failed: ' + str(e) + _detail})
            return jsonify({'ok': False, 'error': 'helpdesk proxy call failed: ' + str(e) + _detail}), 502
        if not _pd.get('ok'):
            _store_set('wiom_keka_sync_status', {'at': int(time.time()), 'ok': False,
                       'error': 'helpdesk proxy: ' + str(_pd.get('error') or _pd)})
            return jsonify({'ok': False, 'error': 'helpdesk proxy: ' + str(_pd.get('error') or _pd)}), 502
        emps_raw = _pd.get('employees') or []
        assets_raw = _pd.get('assets') or []

        # ── Employees → {name, wiomId, dept, designation, email, phone, manager...} ──
        def _group_title(emp_obj, gtype):
            # Keka tags each group with a numeric groupType:
            #   1 = Business Unit, 2 = Department, 3 = Location, 5 = Pay group.
            for g in (emp_obj.get('groups') or []):
                if isinstance(g, dict) and g.get('groupType') == gtype:
                    return g.get('title') or g.get('name') or ''
            return ''

        def _dept_of(emp_obj):
            d = _txt(emp_obj.get('department'))
            if d:
                return d
            # An employee can belong to more than one Department group — show all of
            # them joined into a single value (e.g. "Tech For Future / Analytics").
            titles = []
            for g in (emp_obj.get('groups') or []):
                if isinstance(g, dict) and g.get('groupType') == 2:
                    t = g.get('title') or g.get('name')
                    if t and t not in titles:
                        titles.append(t)
            return ' / '.join(titles)

        def _mgr_name(mgr_obj):
            if not isinstance(mgr_obj, dict):
                return ''
            fl = ('%s %s' % (mgr_obj.get('firstName') or '', mgr_obj.get('lastName') or '')).strip()
            return (mgr_obj.get('name') or mgr_obj.get('displayName') or mgr_obj.get('fullName') or fl or '')

        import datetime as _dtmod
        _today_str = _dtmod.date.today().isoformat()
        # An employee has LEFT if Keka's employmentStatus is not 0 (Active) OR they
        # have an exit date that is today/past. Keka sometimes leaves employmentStatus=0
        # on people who have an exitDate set, so we must honour the exit date too.
        def _keka_left(e):
            if e.get('employmentStatus') != 0:
                return True
            ed = str(e.get('exitDate') or '')[:10]
            return bool(ed) and ed <= _today_str
        by_email, emp_map = {}, {}
        keka_num_status = {}   # employeeNumber -> 'Active' / 'Inactive' (authoritative from Keka)
        for e in emps_raw:
            num = str(e.get('employeeNumber') or '').strip()
            if not num or num == '01':
                continue
            email = (e.get('email') or '').lower()
            name  = e.get('displayName') or ('%s %s' % (e.get('firstName') or '', e.get('lastName') or '')).strip()
            mgr   = e.get('reportsTo') or e.get('reportingManager') or e.get('reportingTo') or e.get('l2Manager') or e.get('manager') or {}
            if not isinstance(mgr, dict):
                mgr = {}
            left = _keka_left(e)
            emp = {
                'id': 'KEKA-' + num, 'name': name, 'wiomId': num,
                'dept': _dept_of(e), 'designation': _txt(e.get('jobTitle')),
                'location': _group_title(e, 3),
                'email': email,
                'phone': e.get('mobilePhone') or e.get('workPhone') or e.get('phoneNumber') or '',
                'managerName': _mgr_name(mgr),
                'managerEmail': mgr.get('email') or '',
                'joinDate': e.get('joiningDate') or e.get('dateJoined') or '',
                'exitDate': str(e.get('exitDate') or '')[:10],
                'status': 'Inactive' if left else 'Active',
            }
            keka_num_status[num] = emp['status']
            if email:
                by_email[email] = emp           # ALL employees — used to enrich assets
            if not left:                         # only genuinely ACTIVE go into the directory
                emp_map[num] = emp

        # Directory = active Keka employees + any non-Keka (manually added) rows.
        # Ex-employees are dropped from the list, but their assets still show
        # (each asset carries its own assignedTo / dept / manager, set above).
        existing_emps = _store_get('wiom_keka_employees', [])
        non_keka = [x for x in existing_emps if not str(x.get('id', '')).startswith('KEKA-')]
        merged_emps = {str(x.get('wiomId') or x.get('id') or i): x for i, x in enumerate(non_keka)}
        merged_emps.update(emp_map)
        employees_out = list(merged_emps.values())
        # Reconcile EVERY directory row (incl. old manually-added "EMP-" rows that the
        # sync never refreshed) against Keka's authoritative status by employee number,
        # so people who have left are not left showing as Active.
        for emp in employees_out:
            num = str(emp.get('wiomId') or '').strip()
            if num and num in keka_num_status:
                emp['status'] = keka_num_status[num]
        # Directory shows ONLY working (Active) employees — people who have left Keka
        # are dropped from the People list. Their assets are untouched and still show
        # (flagged as ex-employee held via the asset's own assignedTo/manager), so
        # recovery is unaffected.
        employees_out = [e for e in employees_out if e.get('status') == 'Active']

        # ── Assets → portal asset shape ──
        # Keka only gives us type/category GUIDs, not names, so we classify each
        # asset into the portal's own categories from its NAME (with the laptop
        # type-id as an extra hint). Keeps everything out of a dead "OTHER" bucket.
        # Strong laptop model/line indicators (a real portable computer). The bare
        # words "laptop"/"notebook" are handled separately so a "laptop bag" or
        # "laptop charger" is not mistaken for a laptop.
        LAPTOP_MODELS = ('macbook', 'mac book', 'thinkpad', 'think pad', 'thinkbook',
                         'ideapad', 'idea pad', 'pavilion', 'latitude', 'latiude', 'inspiron',
                         'vostro', 'elitebook', 'elite book', 'probook', 'zbook', 'vivobook',
                         'zenbook', 'zenbbok', 'aspire', 'legion', 'victus', 'omen',
                         'surface laptop', 'surface pro', 'elite mt645', 'tuf gaming',
                         'thinkpad ultra', 'hp 240', 'hp240')

        def _asset_cat(name, is_laptop_type):
            n = (name or '').lower()
            def has(*w):
                return any(x in n for x in w)
            # 0) Core devices that are NEVER laptops — checked BEFORE Keka's laptop
            #    type-id, so a phone / desktop / SBC / dock / switch that Keka mis-typed
            #    as a laptop cannot land in LAPTOPS. (Mobile workstations such as the
            #    HP ZBook are excluded from the desktop guard.)
            #    Only unambiguous phone tokens here — brand words like "vivo" live in
            #    the keyword section below so they can't steal "Vivobook" etc.
            if has('imei', 'emei', 'smartphone'):
                return ('MOBILES', 'Mobile')
            if has('macstudio', 'mac studio', 'mac mini', 'imac', 'mini pc', 'raspberr') \
               or (has('workstation') and not has('zbook', 'firefly')):
                return ('COMPUTER HARDWARE', 'Desktop')
            if has('cisco', 'poe manage') or has('router', 'switch', 'ethernet', 'access point'):
                return ('NETWORKING', 'Networking')
            if has('caldigit', 'tbt5', 'thunderbolt dock'):
                return ('ACCESSORIES', 'Others')
            # 1) Keka's laptop type-id is authoritative for everything else — trust it
            #    so laptop spec words ("16GB RAM, 512GB SSD", "15 inch") can't misfile
            #    a real laptop.
            if is_laptop_type:
                return ('LAPTOPS', 'Laptop')
            # 2) A real laptop model line is always a laptop — a bundled charger/bag in
            #    the name must NOT demote it (Apple M-series notebooks included).
            if has(*LAPTOP_MODELS) or has('apple m2', 'apple m3', 'apple m4', 'apple m5'):
                return ('LAPTOPS', 'Laptop')
            # 3) The generic word "laptop"/"notebook" — but a laptop *bag* or *charger*
            #    (with no model) is an accessory, not a laptop.
            if has('laptop', 'notebook'):
                if has('bag'):                return ('ACCESSORIES', 'Bags')
                if has('adapter', 'charger'): return ('ACCESSORIES', 'Others')
                return ('LAPTOPS', 'Laptop')
            # 4) Everything else, by keyword.
            if has('monitor', 'screen', ' lcd', ' tft', ' inch', '"', 'ultragear', 'ultrawide') \
               or n.strip().startswith(('lg 2', 'lg 3')):                      return ('MONITORS', 'Monitor')
            if has('keyboard', 'keyborad', 'mx keys'):                         return ('KEYBOARD', 'Keyboard')
            if has('mouse', 'mx master', 'mx anywhere', 'mx vertical'):        return ('MOUSE', 'Mouse')
            if has('headset', 'headphone', 'earphone', 'earbud', 'jabra', 'evolve', 'airpod'):
                return ('ACCESSORIES', 'Headset')
            if has('bag'):                                                     return ('ACCESSORIES', 'Bags')
            if has('sim '):                                                    return ('ACCESSORIES', 'SIM')
            if has('ups'):                                                     return ('SECURITY', 'UPS')
            if has('router', 'switch', 'ethernet', 'access point', 'wifi', 'network'):
                return ('NETWORKING', 'Networking')
            if has('imei', 'emei', 'galaxy', 'redmi', 'oppo', 'vivo', 'realme', 'nokia', 'iphone',
                   'poco', 'moto', 'sm-m', 'sm-a', '5g', 'smartphone', 'samsungm', 'galaxy m'):
                return ('MOBILES', 'Mobile')
            # Peripherals / small accessories (a USB hub, dock, adapter, charger, cable,
            # webcam or flash drive is an accessory, not a computer).
            if has('adapter', 'charger', 'dock', ' hub', 'usb-c hub', 'usb hub', 'webcam',
                   'cable', 'pen drive', 'pendrive', 'flash drive', 'sandisk', 'usb drive'):
                return ('ACCESSORIES', 'Others')
            if has('desktop', 'raspberry', 'mini pc'):                         return ('COMPUTER HARDWARE', 'Desktop')
            if has('license', 'office 365', 'windows', 'adobe', 'software'):   return ('SOFTWARE', 'Software License')
            return ('COMPUTER HARDWARE', 'Others')

        keka_assets = []
        _used_ids = set()
        for a in assets_raw:
            at = a.get('assignedTo') if isinstance(a.get('assignedTo'), dict) else {}
            a_email = (at.get('email') or '').lower()
            a_name  = at.get('name') or at.get('displayName') or ''
            if not a_name and a_email in by_email:
                a_name = by_email[a_email]['name']
            emp = by_email.get(a_email, {})
            # NOTE: if the holder has LEFT the company (not an active employee), we
            # deliberately KEEP the asset assigned to them instead of returning it to
            # available stock. Losing that link would hide the fact that an ex-employee
            # still physically holds company hardware. The `exEmployee` flag set further
            # below marks these rows so the app/digest can surface them for recovery.
            cat, typ = _asset_cat(a.get('assetName') or a.get('name') or '',
                                  a.get('assetTypeId') == KEKA_LAPTOP_TYPE)
            serial = a.get('assetId') or a.get('serialNumber') or ''
            # Build a UNIQUE id. Keka sometimes reuses one asset GUID across several
            # physical rows (e.g. a bag logged 5 times), which would make the portal's
            # actions (view/edit/delete/assign) hit the wrong row. Prefer the serial
            # (unique here) and dedupe with a counter so every asset gets its own id.
            _base = (serial or '').strip() or str(a.get('id') or '') or str(len(keka_assets))
            _aid = 'KEKA-A-' + _base; _k = 2
            while _aid in _used_ids:
                _aid = 'KEKA-A-' + _base + '-' + str(_k); _k += 1
            _used_ids.add(_aid)
            keka_assets.append({
                'id': _aid,
                'name': a.get('assetName') or a.get('name') or 'Asset',
                'assetId': serial, 'serial': serial, 'category': cat, 'type': typ,
                'location': _txt(a.get('location')) or emp.get('location', ''), 'condition': '',
                'status': 'Assigned' if a_name else 'Available',
                # Keka's own status (0 available, 1 not available, 2 assigned) — used
                # below so assets marked "Not available" in Keka (repair / damaged /
                # sold / lost) don't show as free stock in the portal.
                'kekaStatus': a.get('status'),
                'ack': 'Not Applicable', 'assignedTo': a_name,
                'assignDate': ((a.get('assignedOn') or a.get('assignedDate') or '')[:10]) if a_name else '',
                'wiomId': emp.get('wiomId', ''), 'dept': emp.get('dept', ''), 'empEmail': a_email,
                'managerName': emp.get('managerName', ''), 'managerEmail': emp.get('managerEmail', ''),
                'vendor': '', 'invoice': '',
                'purchased': a.get('purchaseDate') or a.get('purchasedOn') or '',
                'warranty': a.get('warrantyExpiryDate') or a.get('warrantyExpiry') or '',
            })

        # Merge by serial so a manually-added laptop and its Keka copy collapse
        # into ONE row (Keka wins). Old rows kept the serial in `serial`; Keka
        # rows keep it in `assetId` — normalise both (trim + upper-case).
        existing_assets = _store_get('wiom_keka_assets', [])
        def _is_na(x):
            s = x.get('kekaStatus')
            return not x.get('assignedTo') and str(s).strip().lower().replace(' ', '') in ('1', 'notavailable')
        # Safety: Keka lists far more available than not-available stock. If most
        # unassigned rows look "not available", the status code means something
        # else — ignore it rather than wrongly retiring free stock.
        _free = [x for x in keka_assets if not x.get('assignedTo')]
        _na_ok = bool(_free) and sum(1 for x in _free if _is_na(x)) <= len(_free) // 2
        def _keka_not_available(x):
            return _na_ok and _is_na(x)
        def _akey(x):
            sn = (x.get('assetId') or x.get('serial') or '').strip().upper()
            return ('sn:' + sn) if sn else ('nm:' + (x.get('name') or '').strip().lower())
        merged_assets = {}
        for x in existing_assets:
            merged_assets[_akey(x)] = x
        for a in keka_assets:
            key = _akey(a)
            old = merged_assets.get(key)
            new_to = (a.get('assignedTo') or '').strip().lower()
            if old is not None:
                old_to = (old.get('assignedTo') or '').strip().lower()
                if a.get('status') == 'Assigned' and new_to and new_to != old_to:
                    # Newly (re)assigned to a DIFFERENT person → needs acknowledgement.
                    a['ack'] = 'Pending'
                    a['ackDate'] = ''
                else:
                    # Keep whatever acknowledgement state the app already had — we
                    # NEVER force old, un-acknowledged assignments into Pending, and
                    # a completed acknowledgement is preserved across every sync.
                    a['ack'] = old.get('ack', a.get('ack'))
                    if old.get('ackDate'):
                        a['ackDate'] = old.get('ackDate')
                # Preserve app-entered / imported fields that Keka's API does not provide
                # (warranty, purchase date, condition, vendor, etc.) so a one-time import
                # from the Keka Excel export survives every subsequent sync.
                for f in ('vendor', 'invoice', 'desc', 'photo', 'price', 'warranty', 'purchased', 'condition', 'location'):
                    if not a.get(f) and old.get(f):
                        a[f] = old.get(f)
                # Keep every other field the portal added (repair/issue notes, items given,
                # hardware specs, history). Fields about the previous holder are dropped
                # when the asset has moved to a different person.
                _moved = a.get('status') == 'Assigned' and new_to and new_to != old_to
                _holder_fields = ('itemsGiven', 'issueNote', 'issueDate', 'issueResolvedDate', 'ackTime',
                                  'ackBy', 'ackDevice', 'reminderCount', 'assignCondition')
                for f, v in old.items():
                    if f not in a and not (_moved and f in _holder_fields):
                        a[f] = v
                # Keep a cleaned-up model name / real serial (set when Keka had name and
                # serial swapped, e.g. an IMEI in the name) instead of Keka's raw text.
                if old.get('serial') and old.get('serial') != (old.get('assetId') or ''):
                    a['serial'] = old['serial']
                    if old.get('name'):
                        a['name'] = old['name']
                        # Re-derive category from the cleaned name (Keka's raw name was
                        # the serial, so its category guess was wrong).
                        a['category'], a['type'] = _asset_cat(a['name'], a.get('category') == 'LAPTOPS')
                # A record retired in the portal (sold / damaged / duplicate) stays retired
                # while Keka still lists it as available.
                if old.get('status') == 'Retired' and a.get('status') == 'Available':
                    a['status'] = 'Retired'
                # Marked "Not available" in Keka: keep the portal's own reason status
                # (Under Repair / Lost / Retired); otherwise it is out of stock → Retired.
                if _keka_not_available(a):
                    a['status'] = old.get('status') if old.get('status') in ('Under Repair', 'Lost / Stolen', 'Lost', 'Stolen', 'Retired') else 'Retired'
            else:
                if _keka_not_available(a):
                    a['status'] = 'Retired'
                # Brand-new asset row: if it arrives already assigned, require ack.
                if a.get('status') == 'Assigned' and new_to:
                    a['ack'] = 'Pending'
            merged_assets[key] = a
        assets_out = list(merged_assets.values())
        # Default condition for any asset that still has none (API doesn't send it).
        for a in assets_out:
            if not a.get('condition'):
                a['condition'] = 'Good'

        # Flag assets still assigned to someone who is NOT an active employee
        # (held by an ex-employee) so the app can surface unreturned assets.
        # Match by EMAIL / Wiom-ID first (robust), falling back to name — this avoids
        # both false positives (an active person whose name is spelled differently)
        # and false negatives (two people sharing a first name).
        _active = [e for e in employees_out if e.get('status') == 'Active']
        _active_names  = set((e.get('name')  or '').strip().lower() for e in _active)
        _active_emails = set((e.get('email') or '').strip().lower() for e in _active if e.get('email'))
        _active_wiom   = set(str(e.get('wiomId') or '').strip()     for e in _active if e.get('wiomId'))
        ex_held = 0
        for a in assets_out:
            if a.get('status') != 'Assigned' or not a.get('assignedTo'):
                a['exEmployee'] = False
                continue
            em = (a.get('empEmail') or '').strip().lower()
            wi = str(a.get('wiomId') or '').strip()
            nm = (a.get('assignedTo') or '').strip().lower()
            # Match on email / Wiom ID when we have them; the name is only a fallback.
            # Names repeat (two "Manoj Kumar"s), so a leaver would otherwise look active.
            if em or wi:
                holder_active = (em in _active_emails) or (wi in _active_wiom)
            else:
                holder_active = nm in _active_names
            a['exEmployee'] = not holder_active
            if not holder_active:
                ex_held += 1

        _store_set('wiom_keka_employees', employees_out)
        _store_set('wiom_keka_assets', assets_out)
        _store_set('wiom_keka_sync_status', {'at': int(time.time()), 'ok': True,
                   'employees': len(employees_out), 'assets': len(assets_out),
                   'exEmployeeHeld': ex_held})

        return jsonify({
            'exEmployeeHeld': ex_held,
            'ok': True,
            'employees': len(employees_out), 'employeesFromKeka': len(emp_map),
            'assets': len(assets_out), 'assetsFromKeka': len(keka_assets),
            'errors': errors,
            '_debug': {
                'empSampleKeys': list(emps_raw[0].keys()) if emps_raw else [],
                'assetSampleKeys': list(assets_raw[0].keys()) if assets_raw else [],
            },
        })
    except Exception as e:
        _store_set('wiom_keka_sync_status', {'at': int(time.time()), 'ok': False, 'error': str(e)})
        return jsonify({'ok': False, 'error': str(e)}), 500

# ─── DEBUG: outbound (egress) IP — to whitelist in Keka ─────
@app.route('/api/myip')
def api_myip():
    out = {}
    for name, url in (('ipify', 'https://api.ipify.org'),
                      ('aws', 'https://checkip.amazonaws.com')):
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                out[name] = r.read().decode().strip()
        except Exception as e:
            out[name] = 'err: ' + str(e)
    return jsonify(out)

# ─── AUTO-SYNC: refresh Keka data on startup + every 15 minutes ────────────
# So the portal always shows fresh Keka data without anyone clicking anything.
# Interval is configurable via KEKA_SYNC_MINUTES; disable with KEKA_AUTO_SYNC=0.
import threading, time as _time, datetime as _dt

def _auto_keka_sync_loop():
    port = int(os.environ.get('PORT', 8080))
    url = 'http://127.0.0.1:%d/api/keka-sync' % port
    _time.sleep(60)  # give the web server time to finish booting
    while True:
        try:
            req = urllib.request.Request(url, data=b'{}',
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=240) as r:
                d = json.loads(r.read().decode())
            print('[auto-keka-sync] %s employees=%s assets=%s' %
                  ('ok' if d.get('ok') else 'FAILED: ' + str(d.get('error')),
                   d.get('employees'), d.get('assets')), flush=True)
        except Exception as e:
            print('[auto-keka-sync] error:', e, flush=True)
        try:
            mins = float(os.environ.get('KEKA_SYNC_MINUTES', '15'))
        except ValueError:
            mins = 15
        _time.sleep(max(60, mins * 60))

if os.environ.get('KEKA_AUTO_SYNC', '1') == '1' and KEKA_CLIENT_ID:
    threading.Thread(target=_auto_keka_sync_loop, daemon=True).start()

# ─── SLACK DAILY DIGEST (via the helpdesk Slack bot) ───────────────────────
def _build_digest():
    assets = _store_get('wiom_keka_assets', []) or []
    pending_ack = [a for a in assets if a.get('ack') == 'Pending']
    ex_held     = [a for a in assets if a.get('exEmployee')]
    today = _dt.date.today()
    soon  = today + _dt.timedelta(days=30)
    exp = []
    for a in assets:
        w = a.get('warranty')
        if not w:
            continue
        try:
            d = _dt.date.fromisoformat(str(w)[:10])
        except Exception:
            continue
        if today <= d <= soon:
            exp.append(a)
    lines = [
        '• *Pending acknowledgements:* %d' % len(pending_ack),
        '• *Warranty expiring (30 days):* %d' % len(exp),
        '• *Assets to recover from ex-employees:* %d' % len(ex_held),
    ]
    if ex_held:
        lines.append('')
        lines.append('*Recover from ex-employees:*')
        for a in ex_held[:12]:
            lines.append('   • %s — %s' % (a.get('name', 'Asset'), a.get('assignedTo', '')))
    return '\n'.join(lines)

def _send_digest():
    if not KEKA_CLIENT_SECRET:
        return {'ok': False, 'error': 'no client secret configured'}
    body = {'clientSecret': KEKA_CLIENT_SECRET, 'header': 'Wiom IT Hub — Daily Digest',
            'text': _build_digest()}
    ch = os.environ.get('SLACK_ASSET_CHANNEL', '')
    if ch:
        body['channel'] = ch
    else:
        body['email'] = os.environ.get('SLACK_DIGEST_EMAIL', 'sajan.kumar@wiom.in')
    url = os.environ.get('HELPDESK_SLACK_URL',
                         'https://wiom-helpdesk-production.up.railway.app/api/agent/slack-notify')
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())

@app.route('/api/send-digest', methods=['POST'])
def api_send_digest():
    try:
        return jsonify(_send_digest())
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

def _digest_loop():
    _time.sleep(120)
    last_sent = ''
    try:
        hour = int(os.environ.get('SLACK_DIGEST_HOUR', '9'))
    except ValueError:
        hour = 9
    while True:
        try:
            now = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)  # IST
            today = now.strftime('%Y-%m-%d')
            if now.hour == hour and last_sent != today:
                d = _send_digest()
                last_sent = today
                print('[digest] sent for %s: %s' % (today, d.get('ok')), flush=True)
        except Exception as e:
            print('[digest] error:', e, flush=True)
        _time.sleep(20 * 60)

if os.environ.get('SLACK_DIGEST', '1') == '1' and KEKA_CLIENT_SECRET:
    threading.Thread(target=_digest_loop, daemon=True).start()

# ─── GMAIL SYNC: IT inbox emails → Requests & Issues, bill emails → Expenses ──
# Reads ONE mailbox (GMAIL_SYNC_MAILBOX) read-only via a Google service account
# with domain-wide delegation, scope gmail.readonly. Set in Railway:
#   GOOGLE_SERVICE_ACCOUNT_JSON  (raw JSON or base64 of the key file)
#   GMAIL_SYNC_MAILBOX           e.g. it@wiom.in
#   GMAIL_SYNC_DAYS              how far back to look (default 30)
# New emails are merged into wiom_keka_email_requests / wiom_keka_email_bills;
# items already there keep their status (Open / Done / Ignored / Added).
import base64, re, html as _html

GMAIL_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'
GMAIL_MAX_PER_SYNC = 60
_gmail_tok = {'token': None, 'exp': 0}

def _google_key():
    raw = os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON', '').strip()
    if not raw:
        return None
    try:
        text = raw if raw.startswith('{') else base64.b64decode(raw).decode()
        key = json.loads(text)
        return key if key.get('client_email') and key.get('private_key') else None
    except Exception:
        return None

def _gmail_configured():
    return bool(_google_key() and os.environ.get('GMAIL_SYNC_MAILBOX'))

def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode()

def _gmail_access_token():
    if _gmail_tok['token'] and _gmail_tok['exp'] > time.time() + 60:
        return _gmail_tok['token']
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = _google_key()
    now = int(time.time())
    header = _b64url(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
    claim = _b64url(json.dumps({
        'iss': key['client_email'], 'sub': os.environ['GMAIL_SYNC_MAILBOX'],
        'scope': GMAIL_SCOPE, 'aud': 'https://oauth2.googleapis.com/token',
        'iat': now, 'exp': now + 3600,
    }).encode())
    unsigned = (header + '.' + claim).encode()
    pkey = serialization.load_pem_private_key(key['private_key'].encode(), password=None)
    sig = pkey.sign(unsigned, padding.PKCS1v15(), hashes.SHA256())
    body = urllib.parse.urlencode({
        'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
        'assertion': unsigned.decode() + '.' + _b64url(sig),
    }).encode()
    req = urllib.request.Request('https://oauth2.googleapis.com/token', data=body,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception('Google auth failed: %s' % e.read().decode()[:300])
    _gmail_tok.update(token=d['access_token'], exp=time.time() + int(d.get('expires_in', 3600)))
    return _gmail_tok['token']

def _gmail_get(path, **params):
    url = 'https://gmail.googleapis.com/gmail/v1/users/me/' + path
    if params:
        url += '?' + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + _gmail_access_token()})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception('Gmail API %s: %s' % (e.code, e.read().decode()[:300]))

def _gmail_search(q):
    ids, page = [], None
    while len(ids) < GMAIL_MAX_PER_SYNC:
        params = {'q': q, 'maxResults': 50}
        if page:
            params['pageToken'] = page
        d = _gmail_get('messages', **params)
        ids += [m['id'] for m in d.get('messages', [])]
        page = d.get('nextPageToken')
        if not page:
            break
    return ids[:GMAIL_MAX_PER_SYNC]

def _gmail_text(payload):
    """Plain text of a message: text/plain part if present, else stripped HTML."""
    plain, htm = [], []
    def walk(p):
        mt, data = p.get('mimeType', ''), (p.get('body') or {}).get('data')
        if data and mt == 'text/plain':
            plain.append(base64.urlsafe_b64decode(data + '===').decode('utf-8', 'replace'))
        elif data and mt == 'text/html':
            htm.append(base64.urlsafe_b64decode(data + '===').decode('utf-8', 'replace'))
        for c in p.get('parts') or []:
            walk(c)
    walk(payload)
    if plain:
        return '\n'.join(plain)
    t = re.sub(r'(?is)<(script|style).*?</\1>', ' ', '\n'.join(htm))
    return _html.unescape(re.sub(r'<[^>]+>', ' ', t))

def _gmail_attachments(payload):
    out = []
    def walk(p):
        if p.get('filename'):
            out.append(p['filename'])
        for c in p.get('parts') or []:
            walk(c)
    walk(payload)
    return out

_AMT_RE = re.compile(r'(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)', re.I)
_TOTAL_RE = re.compile(r'(?:grand\s+total|total\s+amount|amount\s+(?:payable|paid|due)|invoice\s+total|net\s+payable|total)'
                       r'[^\d₹]{0,25}(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d{1,2})?)', re.I)

def _guess_amount(text):
    """Best guess at a bill's total: the 'Total …' figure if found, else the largest ₹ amount."""
    def num(s):
        try:
            return float(s.replace(',', ''))
        except ValueError:
            return 0.0
    totals = [num(m) for m in _TOTAL_RE.findall(text)]
    totals = [t for t in totals if t > 0]
    if totals:
        return max(totals)
    amts = [num(m) for m in _AMT_RE.findall(text)]
    amts = [a for a in amts if a > 0]
    return max(amts) if amts else None

def _parse_from(v):
    m = re.match(r'\s*"?([^"<]*)"?\s*<([^>]+)>', v or '')
    if m:
        return m.group(1).strip() or m.group(2), m.group(2).strip().lower()
    return (v or '').strip(), (v or '').strip().lower()

def _gmail_message(mid, full):
    d = _gmail_get('messages/' + mid, format='full' if full else 'metadata',
                   metadataHeaders=['From', 'Subject', 'Date'])
    hdr = {h['name'].lower(): h['value'] for h in (d.get('payload') or {}).get('headers', [])}
    name, email = _parse_from(hdr.get('from'))
    date = _dt.datetime.utcfromtimestamp(int(d.get('internalDate', '0')) / 1000) + _dt.timedelta(hours=5, minutes=30)
    mailbox = os.environ.get('GMAIL_SYNC_MAILBOX', '')
    return d, {
        'id': 'GM' + mid, 'gmailId': mid, 'threadId': d.get('threadId'),
        'fromName': name, 'fromEmail': email,
        'subject': hdr.get('subject', '(no subject)'), 'snippet': _html.unescape(d.get('snippet', '')),
        'date': date.strftime('%Y-%m-%d %H:%M'),
        'link': 'https://mail.google.com/mail/u/?authuser=%s#all/%s' % (urllib.parse.quote(mailbox), d.get('threadId')),
    }

def _gmail_sync():
    if not _gmail_configured():
        raise Exception('Gmail sync is not set up. Add GOOGLE_SERVICE_ACCOUNT_JSON '
                        'and GMAIL_SYNC_MAILBOX in Railway.')
    try:
        days = int(os.environ.get('GMAIL_SYNC_DAYS', '30'))
    except ValueError:
        days = 30
    mailbox = os.environ['GMAIL_SYNC_MAILBOX'].lower()
    domain = mailbox.split('@')[-1]

    bills = _store_get('wiom_keka_email_bills', []) or []
    reqs  = _store_get('wiom_keka_email_requests', []) or []
    known = set(b['id'] for b in bills) | set(r['id'] for r in reqs)

    # 1) Bills / invoices — any sender
    bill_q = ('newer_than:%dd -in:sent -in:chats -category:promotions -category:social '
              '(invoice OR bill OR receipt OR "tax invoice" OR "order confirmation" OR "payment received")') % days
    bill_ids = _gmail_search(bill_q)
    new_bills = 0
    for mid in bill_ids:
        if 'GM' + mid in known:
            continue
        d, item = _gmail_message(mid, full=True)
        text = item['subject'] + '\n' + _gmail_text(d.get('payload') or {})
        item.update(amount=_guess_amount(text), attachments=_gmail_attachments(d.get('payload') or {}),
                    vendor=item['fromName'], status='Open')
        bills.append(item)
        known.add(item['id'])
        new_bills += 1

    # 2) Requests / issues — colleagues writing to the IT mailbox
    emp_by_email = {(e.get('email') or '').lower(): e for e in (_store_get('wiom_keka_employees', []) or [])}
    req_q = ('in:inbox newer_than:%dd from:%s -from:%s -from:noreply -from:no-reply '
             '-category:promotions -category:social') % (days, domain, mailbox)
    new_reqs = 0
    for mid in _gmail_search(req_q):
        if 'GM' + mid in known:
            continue
        _, item = _gmail_message(mid, full=False)
        emp = emp_by_email.get(item['fromEmail'])
        if emp:
            item.update(empName=emp.get('name', ''), dept=emp.get('dept', ''), wiomId=emp.get('wiomId', ''))
        item['status'] = 'Open'
        reqs.append(item)
        known.add(item['id'])
        new_reqs += 1

    # Keep the newest 500 of each so the store doesn't grow forever
    bills = sorted(bills, key=lambda x: x.get('date', ''), reverse=True)[:500]
    reqs  = sorted(reqs,  key=lambda x: x.get('date', ''), reverse=True)[:500]
    _store_set('wiom_keka_email_bills', bills)
    _store_set('wiom_keka_email_requests', reqs)
    status = {'at': int(time.time()), 'ok': True, 'newBills': new_bills, 'newRequests': new_reqs,
              'mailbox': mailbox}
    _store_set('wiom_keka_gmail_sync_status', status)
    return status

@app.route('/api/gmail-sync', methods=['POST'])
def api_gmail_sync():
    try:
        return jsonify(_gmail_sync())
    except Exception as e:
        _store_set('wiom_keka_gmail_sync_status', {'at': int(time.time()), 'ok': False, 'error': str(e)})
        return jsonify({'ok': False, 'error': str(e)}), 500

def _auto_gmail_sync_loop():
    _time.sleep(90)
    while True:
        try:
            # Several gunicorn workers each run this loop; skip if one just synced
            last = (_store_get('wiom_keka_gmail_sync_status', {}) or {}).get('at', 0)
            if time.time() - last >= 120:
                d = _gmail_sync()
                print('[gmail-sync] ok bills=%s requests=%s' % (d['newBills'], d['newRequests']), flush=True)
        except Exception as e:
            _store_set('wiom_keka_gmail_sync_status', {'at': int(time.time()), 'ok': False, 'error': str(e)})
            print('[gmail-sync] error:', e, flush=True)
        try:
            mins = float(os.environ.get('GMAIL_SYNC_MINUTES', '15'))
        except ValueError:
            mins = 15
        _time.sleep(max(60, mins * 60))

if os.environ.get('GMAIL_AUTO_SYNC', '1') == '1' and _gmail_configured():
    threading.Thread(target=_auto_gmail_sync_loop, daemon=True).start()

# ─── ZOZO READ-ONLY CONNECTOR (MCP) ────────────────────────
# Off until ZOZO_MCP_SECRET is set. URL: /mcp/<ZOZO_MCP_SECRET>
import zozo_mcp
zozo_mcp.register(app, _store_get, get_db)

# ─── SERVE PORTAL ──────────────────────────────────────────
@app.route('/')
def index():
    return send_from_directory('static', 'index.html')

@app.route('/<path:path>')
def static_files(path):
    return send_from_directory('static', path)

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port, threaded=True)
