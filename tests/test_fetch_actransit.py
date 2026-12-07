"""Tests for tools/fetch_actransit.py: the feed check, and the Mobility Database fallback against a local server.

    python3 -m unittest discover -s tests
"""
import functools, http.server, os, subprocess, sys, tempfile, threading, unittest, zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_build_schedule import actransit_feed, bart_feed   # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'tools', 'fetch_actransit.py')
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import fetch_actransit                                     # noqa: E402

TODAY = '20261207'
HEAD = 'id,data_type,entity_type,location.country_code,provider,urls.direct_download,urls.authentication_type,urls.latest,status,redirect.id'


def runs_until(src, dst, end):
    """A copy of a feed whose service ends on `end` (YYYYMMDD)."""
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, 'w') as zo:
        for n in zi.namelist():
            data = zi.read(n)
            if n.endswith('calendar.txt'):
                data = data.replace(b'20261231', end.encode())
            elif n.endswith('calendar_dates.txt'):
                data = b'service_id,date,exception_type\n'
            zo.writestr(n, data)


def read(folder, name):
    with open(os.path.join(folder, name)) as f:
        return f.read()


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class FetchACTransit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.site = os.path.join(cls.tmp, 'site')
        for d in ('mdb-1244', 'mdb-2900', 'mdb-53'):
            os.makedirs(os.path.join(cls.site, d))
        feed = os.path.join(cls.tmp, 'feed.zip')
        actransit_feed(feed)
        cls.current = os.path.join(cls.site, 'mdb-2900', 'latest.zip')
        cls.stale = os.path.join(cls.site, 'mdb-1244', 'latest.zip')
        runs_until(feed, cls.current, '20270131')
        runs_until(feed, cls.stale, '20240302')
        runs_until(feed, os.path.join(cls.site, 'producer.zip'), '20270131')
        bart_feed(os.path.join(cls.site, 'mdb-53', 'latest.zip'))
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=cls.site))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.server.server_address[1]}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def catalog(self, name, rows):
        with open(os.path.join(self.site, name), 'w') as f:
            f.write(HEAD + '\n' + '\n'.join(rows) + '\n')
        return f'{self.base}/{name}'

    def fetch(self, catalog):
        work = tempfile.mkdtemp(dir=self.tmp)
        env = {k: v for k, v in os.environ.items() if k != 'ACT_TOKEN'}
        env.update(ACT_CATALOG=catalog, ACT_TODAY=TODAY, NO_PROXY='127.0.0.1,localhost', no_proxy='127.0.0.1,localhost')
        p = subprocess.run([sys.executable, SCRIPT], cwd=work, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        return read(work, 'act_path.txt'), read(work, 'act_source.txt'), p.stderr, work

    # ---- the feed check
    def test_current_feed_is_usable(self):
        self.assertEqual(fetch_actransit.usable(self.current, TODAY), '')

    def test_ended_feed_is_not(self):
        self.assertEqual(fetch_actransit.usable(self.stale, TODAY), 'service ends 20240302')

    def test_another_agency_is_not(self):
        self.assertEqual(fetch_actransit.usable(os.path.join(self.site, 'mdb-53', 'latest.zip'), TODAY), 'no FS, G, J route')

    def test_not_a_zip(self):
        junk = os.path.join(self.tmp, 'junk.zip')
        with open(junk, 'w') as f:
            f.write('<html>Forbidden</html>')
        self.assertEqual(fetch_actransit.usable(junk, TODAY), 'not a zip file')

    # ---- the catalog
    def test_follows_a_retired_entry_to_its_replacement(self):
        url = self.catalog('follow.csv', [
            f'mdb-1244,gtfs,,US,AC Transit,{self.base}/gone.zip,0,{self.base}/mdb-1244/latest.zip,deprecated,mdb-2900',
            f'mdb-2900,gtfs,,US,East Bay buses,https://api.actransit.org/transit/gtfs/download,1,{self.base}/mdb-2900/latest.zip,active,',
            f'mdb-53,gtfs,,US,Bay Area Rapid Transit (BART),,0,{self.base}/mdb-53/latest.zip,active,',
            f'mdb-3000,gtfs_rt,,US,AC Transit,,0,{self.base}/gone.zip,active,',
        ])
        path, source, log, work = self.fetch(url)
        self.assertEqual((path, source), ('act.zip', 'mobilitydatabase mdb-2900 Mobility Database copy'), log)
        self.assertEqual(fetch_actransit.usable(os.path.join(work, 'act.zip'), TODAY), '')

    def test_prefers_a_keyless_producer_address(self):
        url = self.catalog('producer.csv', [
            f'mdb-2900,gtfs,,US,Alameda-Contra Costa Transit District (AC Transit),{self.base}/producer.zip,0,{self.base}/mdb-2900/latest.zip,active,',
        ])
        path, source, log, _ = self.fetch(url)
        self.assertEqual((path, source), ('act.zip', 'mobilitydatabase mdb-2900 producer'), log)

    def test_nothing_current_keeps_the_built_in_times(self):
        url = self.catalog('stale.csv', [
            f'mdb-1244,gtfs,,US,AC Transit,{self.base}/gone.zip,0,{self.base}/mdb-1244/latest.zip,active,',
        ])
        path, source, log, _ = self.fetch(url)
        self.assertEqual((path, source), ('', 'none'))
        self.assertIn('mdb-1244 producer: no download; mdb-1244 Mobility Database copy: service ends 20240302', log)
        self.assertIn('ACT_TOKEN', log)

    def test_catalog_down(self):
        path, source, log, _ = self.fetch(f'{self.base}/missing.csv')
        self.assertEqual((path, source), ('', 'none'))
        self.assertIn('catalog did not download', log)


if __name__ == '__main__':
    unittest.main()
