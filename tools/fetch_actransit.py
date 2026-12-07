#!/usr/bin/env python3
"""Download AC Transit's GTFS timetable for tools/build_schedule.py.

With the ACT_TOKEN secret, uses AC Transit's own API (the active schedule). Without it, or if the API fails, uses
the copy the Mobility Database keeps of every feed in its catalog (AC Transit publishes the feed under CC BY 3.0).
Either download must hold the J, FS and G at the board's stops and run past today. Records the result in
act_path.txt / act_source.txt and never fails the job; no feed just means the page keeps its built-in bus times.
"""
import csv, datetime as dt, io, os, re, ssl, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, zipfile

API = 'https://api.actransit.org/transit/gtfs/download?token='
CATALOG = os.environ.get('ACT_CATALOG') or 'https://files.mobilitydatabase.org/feeds_v2.csv'
AGENCY = re.compile(r'\bAC Transit\b|Alameda[- ]Contra Costa', re.I)
LINES, STOPS = {'J', 'FS', 'G'}, {'55998', '55722', '59600'}   # the board's lines and morning stops


_contexts = {}                                        # host -> SSL context that includes a fetched intermediate


def trusted_roots():
    paths = ssl.get_default_verify_paths()
    for f in (os.environ.get('FETCH_ROOTS'), os.environ.get('SSL_CERT_FILE'), paths.cafile, paths.openssl_cafile,
              '/etc/ssl/certs/ca-certificates.crt'):
        if f and os.path.exists(f):
            return f
    raise RuntimeError('no CA bundle found')


def as_pem(raw):
    if b'-----BEGIN CERTIFICATE-----' in raw:
        return raw.decode()
    for cmd in (['openssl', 'x509', '-inform', 'DER'], ['openssl', 'pkcs7', '-inform', 'DER', '-print_certs']):
        out = subprocess.run(cmd, input=raw, capture_output=True)
        if out.returncode == 0 and b'BEGIN CERTIFICATE' in out.stdout:
            return out.stdout.decode()
    raise ValueError('issuer certificate in an unknown format')


def complete_chain(host, port=443):
    """The server left out its intermediate certificate. Fetch it from the address the server's own certificate
    names (Authority Information Access), as browsers do. The chain must still end at a trusted root."""
    leaf = ssl.get_server_certificate((host, port), timeout=30)
    text = subprocess.run(['openssl', 'x509', '-noout', '-text'], input=leaf, capture_output=True, text=True).stdout
    m = re.search(r'CA Issuers - URI:(\S+)', text)
    if not m:
        raise RuntimeError('the certificate names no issuer to fetch')
    with urllib.request.urlopen(m.group(1), timeout=30) as r:
        issuer = as_pem(r.read())
    bundle = tempfile.NamedTemporaryFile('w', suffix='.pem', delete=False)
    with open(trusted_roots()) as roots:
        bundle.write(roots.read() + '\n' + issuer)
    bundle.close()
    _contexts[host] = ssl.create_default_context(cafile=bundle.name)
    print(f'  {host}: fetched its missing intermediate certificate from {m.group(1)}', file=sys.stderr)


def get(url, dest=None, tries=3):
    host = urllib.parse.urlsplit(url).hostname
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'mcgee-morning-board timetable job'})
            ctx = _contexts.get(host) or ssl.create_default_context(cafile=os.environ.get('FETCH_ROOTS') or None)
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                data = r.read()
            if dest:
                with open(dest, 'wb') as f:
                    f.write(data)
            return data
        except Exception as e:                        # noqa: BLE001
            print(f'  {url.split("?")[0]}: {e} (try {n + 1})', file=sys.stderr)
            code = getattr(e, 'code', None)
            if isinstance(code, int) and 400 <= code < 500 and code != 429:
                return None                           # a refusal, not a hiccup: don't knock again
            if 'CERTIFICATE_VERIFY_FAILED' in str(e) and host not in _contexts:
                try:
                    complete_chain(host, urllib.parse.urlsplit(url).port or 443)
                    continue
                except Exception as e2:               # noqa: BLE001
                    print(f'  {host}: could not complete the certificate chain: {e2}', file=sys.stderr)
            time.sleep(3 * (n + 1))
    return None


def done(path, source):
    open('act_path.txt', 'w').write(path)
    open('act_source.txt', 'w').write(source)
    print(f'AC Transit timetable: {source} -> {path or "none"}')
    sys.exit(0)


def usable(path, today=None):
    """'' when the zip holds a timetable for the J, FS and G at the board's stops that runs past today; else why not."""
    today = today or os.environ.get('ACT_TODAY') or dt.date.today().strftime('%Y%m%d')
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        return 'not a zip file'
    with z:
        names = {os.path.basename(n).lower(): n for n in z.namelist() if not n.endswith('/')}

        def rows(name):
            if name not in names:
                return []
            with z.open(names[name]) as f:
                return list(csv.DictReader(io.TextIOWrapper(f, encoding='utf-8-sig', newline='')))
        lines = {(r.get('route_short_name') or r.get('route_id') or '').strip().upper() for r in rows('routes.txt')}
        if not LINES <= lines:
            return 'no ' + ', '.join(sorted(LINES - lines)) + ' route'
        if not STOPS & {(r.get('stop_code') or '').strip() for r in rows('stops.txt')}:
            return "none of the board's stops"
        ends = [r.get('end_date', '').strip() for r in rows('calendar.txt')] + [r.get('date', '').strip() for r in rows('calendar_dates.txt')]
        last = max((e for e in ends if e), default='')
        if last < today:
            return f'service ends {last or "on no date"}'
    return ''


def from_catalog():
    """AC Transit's feed through the Mobility Database: the producer's own address when it needs no key, then the
    database's hosted copy. Retired catalog entries point at their replacements; the newest active entry goes first."""
    raw = get(CATALOG)
    if not raw:
        return None, 'the Mobility Database catalog did not download'
    try:
        rows = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
    except (UnicodeDecodeError, csv.Error) as e:
        return None, f'the catalog was not readable ({e})'
    by_id = {(r.get('id') or '').strip(): r for r in rows}
    todo = [r for r in rows if (r.get('data_type') or '').strip().lower() == 'gtfs' and AGENCY.search(r.get('provider') or '')]
    found = {}
    while todo:
        r = todo.pop()
        fid = (r.get('id') or '').strip()
        if fid and fid not in found:
            found[fid] = r
            todo += [by_id[x] for x in re.split(r'[\s|,;]+', r.get('redirect.id') or '') if x in by_id]
    if not found:
        return None, 'AC Transit is not in the catalog'
    number = lambda fid: int(re.sub(r'\D', '', fid) or 0)
    order = sorted(found.items(), key=lambda kv: ((kv[1].get('status') or '').strip().lower() not in ('', 'active'), -number(kv[0])))
    tried = []
    for fid, r in order:
        urls = []
        if (r.get('urls.authentication_type') or '').strip() in ('', '0') and (r.get('urls.direct_download') or '').strip():
            urls.append(('producer', r['urls.direct_download'].strip()))
        urls.append(('Mobility Database copy', (r.get('urls.latest') or '').strip() or f'https://files.mobilitydatabase.org/{fid}/latest.zip'))
        for kind, url in urls:
            why = usable('act.zip') if get(url, 'act.zip') else 'no download'
            if not why:
                return f'{fid} {kind}', ''
            tried.append(f'{fid} {kind}: {why}')
    return None, '; '.join(tried)


def main():
    token = os.environ.get('ACT_TOKEN', '').strip()
    if token:
        why = usable('act.zip') if get(API + token, 'act.zip') else 'no answer'
        if not why:
            done('act.zip', 'api')
        print(f'::warning::AC Transit\'s API gave no usable timetable ({why}); trying the Mobility Database.', file=sys.stderr)
    source, why = from_catalog()
    if source:
        print(f'::notice::AC Transit timetable from the Mobility Database: {source}', file=sys.stderr)
        done('act.zip', 'mobilitydatabase ' + source)
    print(f'::notice::No AC Transit timetable today: {why}.' + ('' if token else ' The ACT_TOKEN secret would use AC Transit\'s own API.'), file=sys.stderr)
    done('', 'none')


if __name__ == '__main__':
    main()
