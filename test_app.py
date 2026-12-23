"""Run with: python -m unittest"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

import app as wires


def node(lat="N:33 19' 57&quot;", lon="W:112 03' 51&quot;", call_sign="K7TEST"):
    return (f'dataList[0] = {{id:"x", dtmf_id:"12345", call_sign:"{call_sign}", '
            f'country:"USA", lat:"{lat}", lon:"{lon}", comment:"hello"}};')


def xml_page(comment="hello", call_sign="K7TEST"):
    return ('<?xml version="1.0" encoding="SHIFT_JIS"?>\r\n<NodeData><Node><A-User-ID>x</A-User-ID>'
            f'<DTMF-ID>12345</DTMF-ID><CallSign>{call_sign}</CallSign><City></City><Country>USA</Country>'
            f"<Lat>S:33 19' 57\"</Lat><Lon>E:112 03' 51\"</Lon><IP>192.0.2.1</IP>"
            f'<Comment>{comment}</Comment></Node></NodeData>')


class ParserTests(unittest.TestCase):
    def test_parses_fields_and_location(self):
        [row] = wires.parse_history_html("<html>\n" + node() + "\n</html>")
        self.assertEqual(row['dtmf_id'], '12345')
        self.assertEqual(row['call_sign'], 'K7TEST')
        self.assertEqual(row['city'], '')
        self.assertEqual(row['lat'], "N:33 19' 57\"")
        self.assertAlmostEqual(row['latConverted'], 33.3325)
        self.assertAlmostEqual(row['lonConverted'], -112.0641667)
        self.assertEqual(row['geotag'], f"{row['latConverted']},{row['lonConverted']}")

    def test_hemisphere_signs(self):
        for text, expected in [("N:10 30' 00\"", 10.5), ("S:10 30' 00\"", -10.5),
                               ("E:010 30' 00\"", 10.5), ("W:010 30' 00\"", -10.5)]:
            with self.subTest(text):
                self.assertAlmostEqual(wires.dms_to_decimal(text), expected)

    def test_extra_spaces_are_accepted(self):
        self.assertAlmostEqual(wires.dms_to_decimal("N:33  19'  57\""), 33.3325)

    def test_bad_coordinate_only_drops_that_location(self):
        for bad in ["", "N:33 19'", "33 19 57", "N:abc", "N:95 00' 00&quot;"]:
            with self.subTest(bad):
                rows = wires.parse_history_html(node(lat=bad) + "\n" + node())
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]['geotag'], '')
                self.assertEqual(rows[0]['latConverted'], '')
                self.assertNotEqual(rows[1]['geotag'], '')

    def test_page_without_nodes(self):
        self.assertEqual(wires.parse_history_html("<html>maintenance</html>"), [])


    def test_parses_xml_feed(self):
        [row] = wires.parse_nodes(xml_page(comment="A &amp; B \u56de\u7dda"))
        self.assertEqual(row['call_sign'], 'K7TEST')
        self.assertEqual(row['city'], '')
        self.assertEqual(row['comment'], 'A & B \u56de\u7dda')
        self.assertAlmostEqual(row['latConverted'], -33.3325)
        self.assertNotIn('192.0.2.1', str(row))

    def test_broken_xml_gives_no_nodes(self):
        self.assertEqual(wires.parse_nodes(xml_page()[:-20]), [])

    def test_format_age(self):
        for minutes, text in [(0.5, 'less than a minute'), (1, '1 minute'), (125, '2 hours'), (88688, '61 days')]:
            self.assertEqual(wires.format_age(minutes), text)


class FetchTests(unittest.TestCase):
    def test_decodes_japanese_feed(self):
        response = mock.Mock(content=xml_page("\u56de\u7dda\u2460").encode('cp932'))
        with mock.patch.object(wires.requests, 'get', return_value=response):
            text, error = wires.fetch_remote_html('http://x')
        self.assertIsNone(error)
        self.assertIn("\u56de\u7dda\u2460", text)

    def test_errors_are_readable(self):
        response = wires.requests.Response()
        response.status_code, response.reason = 404, 'Not Found'
        with mock.patch.object(wires.requests, 'get', return_value=response), \
                self.assertLogs(wires.app.logger, 'WARNING'):
            self.assertEqual(wires.fetch_remote_html('http://x'),
                             (None, "yaesu.com returned HTTP 404 Not Found"))


class CacheTests(unittest.TestCase):
    def setUp(self):
        # The app opens history.db relative to the working directory.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)

    def seed(self, *ages_in_minutes):
        conn = sqlite3.connect('history.db')
        conn.execute('CREATE TABLE history (id INTEGER PRIMARY KEY, content TEXT, creation_time TIMESTAMP)')
        for age in ages_in_minutes:
            conn.execute('INSERT INTO history (content, creation_time) VALUES (?, ?)',
                         (node(call_sign="CACHED"), str(datetime.now() - timedelta(minutes=age))))
        conn.commit()
        conn.close()

    def stored(self):
        conn = sqlite3.connect('history.db')
        rows = [content for (content,) in conn.execute('SELECT content FROM history')]
        conn.close()
        return rows

    def fetch(self, html, error=None):
        with mock.patch.object(wires, 'fetch_remote_html', return_value=(html, error)) as remote:
            rows, message = wires.fetch_dataDB()
        return [r['call_sign'] for r in rows], message, remote

    def test_refresh_replaces_old_rows(self):
        self.seed(90, 60, 30)
        signs, _, _ = self.fetch(node(call_sign="FRESH"))
        self.assertEqual(signs, ["FRESH"])
        self.assertEqual(self.stored(), [node(call_sign="FRESH")])

    def test_page_without_nodes_keeps_cache(self):
        self.seed(30)
        with self.assertLogs(wires.app.logger, 'WARNING'):
            signs, message, _ = self.fetch("<html>maintenance</html>")
        self.assertEqual(signs, ["CACHED"])
        self.assertIn("Could not refresh", message)
        self.assertEqual(self.stored(), [node(call_sign="CACHED")])

    def test_fresh_cache_is_not_refetched(self):
        self.seed(5)
        signs, _, remote = self.fetch(node(call_sign="FRESH"))
        self.assertEqual(signs, ["CACHED"])
        remote.assert_not_called()

    def test_failed_fetch_is_not_retried_immediately(self):
        self.seed(30)
        with self.assertLogs(wires.app.logger, 'WARNING'):
            self.fetch(None, "down")
        signs, message, remote = self.fetch(node(call_sign="FRESH"))
        remote.assert_not_called()
        self.assertEqual(signs, ["CACHED"])
        self.assertIn("Could not refresh", message)
        with mock.patch.object(wires, 'RETRY_MINUTES', 0):
            self.assertEqual(self.fetch(node(call_sign="FRESH"))[0], ["FRESH"])

    def status(self, html, error=None):
        with mock.patch.object(wires, 'fetch_remote_html', return_value=(html, error)):
            response = wires.app.test_client().get('/status')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_status_page_when_working(self):
        page = self.status(xml_page())
        self.assertIn("Working", page)
        self.assertNotIn("Failing", page)

    def test_status_page_when_failing(self):
        self.seed(88688)
        with self.assertLogs(wires.app.logger, 'WARNING'):
            page = self.status(None, "yaesu.com returned HTTP 404 Not Found")
        self.assertIn("Failing", page)
        self.assertIn("HTTP 404 Not Found", page)
        self.assertIn("61 days", page)

    def status_json(self, html, error=None):
        with mock.patch.object(wires, 'fetch_remote_html', return_value=(html, error)):
            return wires.app.test_client().get('/status.json')

    def test_status_json_when_working(self):
        response = self.status_json(xml_page())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['status'], 'ok')
        self.assertIsNone(response.json['error'])
        self.assertEqual(response.json['node_count'], 1)
        self.assertEqual(response.json['data_age_minutes'], 0)
        self.assertRegex(response.json['last_success'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_status_json_when_failing(self):
        self.seed(88688)
        with self.assertLogs(wires.app.logger, 'WARNING'):
            response = self.status_json(None, "yaesu.com returned HTTP 404 Not Found")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json['status'], 'failing')
        self.assertIn('404', response.json['error'])
        self.assertEqual(response.json['data_age_minutes'], 88688)

    def test_status_json_with_no_data_at_all(self):
        with self.assertLogs(wires.app.logger, 'WARNING'):
            response = self.status_json(None, "down")
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(response.json['last_success'])

    def test_status_page_with_no_data_at_all(self):
        with self.assertLogs(wires.app.logger, 'WARNING'):
            self.assertIn("Never", self.status(None, "down"))

    def test_all_pages_render_with_a_bad_coordinate(self):
        page = node(lat="N:33 19'") + "\n" + node()
        with mock.patch.object(wires, 'fetch_remote_html', return_value=(page, None)):
            client = wires.app.test_client()
            for path in ('/', '/data', '/map', '/jsonView', '/status'):
                with self.subTest(path):
                    self.assertEqual(client.get(path).status_code, 200)


if __name__ == '__main__':
    unittest.main()
