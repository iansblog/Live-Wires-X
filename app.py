# app.py
from flask import Flask, render_template, jsonify, Response
import json
import re
import requests
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

app = Flask(__name__)

# The feed behind https://www.yaesu.com/jp/en/wires-x/active-list/index.html
SOURCE_URL = 'https://www.yaesu.com/jp/wires-x/apps/data/Active.xml'
REFRESH_MINUTES = 20  # how often Yaesu updates the list
RETRY_MINUTES = 5     # wait after a failed fetch, so an outage doesn't slow every page
FETCH_LOG_SIZE = 100

# Yaesu's XML tags -> the names used by the templates and JSON feed
XML_FIELDS = {
    'DTMF-ID': 'dtmf_id', 'CallSign': 'call_sign', 'AnaDig': 'ana_dig',
    'City': 'city', 'State': 'state', 'Country': 'country', 'Freq': 'freq',
    'SQL': 'sql', 'Lat': 'lat', 'Lon': 'lon', 'Comment': 'comment',
}

# Matches coordinates as published by Yaesu, e.g. N:33 19' 57"
DMS_PATTERN = re.compile(
    r"""\s*([NSEW]):\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)'\s*(\d+(?:\.\d+)?)"\s*"""
)

def dms_to_decimal(dms_str):
    """Convert a DMS string to signed decimal degrees, or "" if missing or malformed."""
    match = DMS_PATTERN.fullmatch(dms_str or "")
    if not match:
        return ""
    direction = match.group(1)
    degrees, minutes, seconds = map(float, match.groups()[1:])
    decimal = degrees + minutes / 60 + seconds / 3600
    if decimal > (90 if direction in 'NS' else 180):
        return ""
    return -decimal if direction in 'SW' else decimal

def fetch_remote_html(url, timeout=10):
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.5',
        'Accept-Encoding': 'gzip, deflate',
        'Connection': 'close'
    }
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        # The feed is declared as Shift_JIS but uses Microsoft's superset of it.
        return response.content.decode('cp932', errors='replace'), None
    except requests.exceptions.RequestException as exc:
        app.logger.warning("Fetching %s failed: %s", url, exc)
        return None, describe_fetch_error(exc)


def describe_fetch_error(exc):
    """A short explanation that is safe to show on the public status page."""
    if isinstance(exc, requests.exceptions.HTTPError):
        return f"yaesu.com returned HTTP {exc.response.status_code} {exc.response.reason}"
    if isinstance(exc, requests.exceptions.Timeout):
        return "yaesu.com took too long to respond"
    if isinstance(exc, requests.exceptions.SSLError):
        return "Secure connection to yaesu.com failed"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "Could not connect to yaesu.com"
    return "Unexpected error while fetching from yaesu.com"


def load_db_cache(cursor):
    cursor.execute('SELECT content, creation_time FROM history ORDER BY id DESC LIMIT 1')
    row = cursor.fetchone()
    if not row:
        return "", None
    return row[0], row[1]


def save_db_cache(cursor, html_content):
    cursor.execute('INSERT INTO history (content, creation_time) VALUES (?, ?)',
                   (html_content, str(datetime.now())))
    # Only the newest row is ever read, so don't let old pages pile up.
    cursor.execute('DELETE FROM history WHERE id <> ?', (cursor.lastrowid,))


def log_fetch(cursor, error, node_count, seconds):
    cursor.execute('INSERT INTO fetch_log (fetched_at, error, node_count, seconds) VALUES (?, ?, ?, ?)',
                   (str(datetime.now()), error, node_count, seconds))
    cursor.execute('DELETE FROM fetch_log WHERE id <= ?', (cursor.lastrowid - FETCH_LOG_SIZE,))


def minutes_since(timestamp):
    return (datetime.now() - datetime.fromisoformat(timestamp)).total_seconds() / 60


def format_age(minutes):
    minutes = max(0, int(minutes))
    for size, unit in ((1440, 'day'), (60, 'hour'), (1, 'minute')):
        if minutes >= size:
            count = minutes // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return "less than a minute"


def parse_nodes(content):
    """Parse the XML feed, or the old HTML page if that is what is still cached."""
    if not content.lstrip().startswith('<?xml'):
        return parse_history_html(content)
    if '<!DOCTYPE' in content:
        return []
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return []
    return build_nodes(
        {XML_FIELDS[field.tag]: field.text or '' for field in node if field.tag in XML_FIELDS}
        for node in root.iter('Node')
    )


def parse_history_html(html_content):
    pattern = r"dataList\[\d+\] ="
    matching_lines = [line.strip() for line in html_content.splitlines() if re.match(pattern, line)]

    data_list = []
    for line in matching_lines:
        matches = re.findall(r'(\w+):\"([^\"]+)\"', line)
        data_dict = dict(matches)
        data_list.append(data_dict)

    return build_nodes(data_list)


def build_nodes(data_list):
    nodes = []
    for item in data_list:
        lat = item.get('lat', '').replace('&quot;', '"')
        lon = item.get('lon', '').replace('&quot;', '"')
        lat_decimal = dms_to_decimal(lat)
        lon_decimal = dms_to_decimal(lon)
        has_location = lat_decimal != "" and lon_decimal != ""
        nodes.append({
            'dtmf_id': item.get('dtmf_id', ''),
            'call_sign': item.get('call_sign', ''),
            'ana_dig': item.get('ana_dig', ''),
            'city': item.get('city', ''),
            'state': item.get('state', ''),
            'country': item.get('country', ''),
            'freq': item.get('freq', ''),
            'sql': item.get('sql', ''),
            'lat': lat,
            'lon': lon,
            'latConverted': lat_decimal,
            'lonConverted': lon_decimal,
            'geotag': f"{lat_decimal},{lon_decimal}" if has_location else "",
            'comment': item.get('comment', '')
        })
    return nodes


def open_db():
    conn = sqlite3.connect('history.db')
    conn.execute('''CREATE TABLE IF NOT EXISTS history
                    (id INTEGER PRIMARY KEY, content TEXT, creation_time TIMESTAMP)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS fetch_log
                    (id INTEGER PRIMARY KEY, fetched_at TIMESTAMP, error TEXT,
                     node_count INTEGER, seconds REAL)''')
    return conn


def load_fetch_log(cursor):
    """Fetch attempts, newest first. A successful attempt has no error."""
    cursor.execute('SELECT fetched_at, error, node_count, seconds FROM fetch_log ORDER BY id DESC')
    return [dict(zip(('fetched_at', 'error', 'node_count', 'seconds'), row)) for row in cursor]


def fetch_dataDB():
    conn = open_db()
    try:
        cursor = conn.cursor()
        content, creation_time = load_db_cache(cursor)
        age = minutes_since(creation_time) if creation_time else None

        if age is not None and age < REFRESH_MINUTES:
            return parse_nodes(content), f"This data is {format_age(age)} old."

        log = load_fetch_log(cursor)
        retry_due = not (log and log[0]['error'] and minutes_since(log[0]['fetched_at']) < RETRY_MINUTES)
        if retry_due:
            started = time.monotonic()
            new_content, error = fetch_remote_html(SOURCE_URL)
            seconds = time.monotonic() - started
            nodes = parse_nodes(new_content) if new_content is not None else []
            if new_content is not None and not nodes:
                # e.g. a maintenance page served with 200 OK; keep the cached data.
                error = "yaesu.com responded, but with no node data"
            log_fetch(cursor, error, len(nodes), seconds)
            if not error:
                save_db_cache(cursor, new_content)
            conn.commit()
            if not error:
                return nodes, "This is the latest data from yaesu.com"
            app.logger.warning("Remote data refresh failed: %s", error)

        if content:
            return parse_nodes(content), f"Could not refresh data; showing cached content ({format_age(age)} old)."
        return [], "Could not retrieve data from the remote service. Please try again later."
    finally:
        conn.close()

@app.route('/')
def homePage():
    data_array, historyFileMessage = fetch_dataDB()
    return render_template('index.html', data_array=data_array, historyFileMessage=historyFileMessage)

@app.route('/data')
def dataPage():
    data_array, historyFileMessage = fetch_dataDB()
    return render_template('data.html', data_array=data_array, historyFileMessage=historyFileMessage)

@app.route('/map')
def mapPage():
    data_array, historyFileMessage = fetch_dataDB()
    return render_template('map.html', data_array=data_array, historyFileMessage=historyFileMessage)

def get_status():
    # Refreshes first if one is due, so this reports the current state.
    data_array, historyFileMessage = fetch_dataDB()
    conn = open_db()
    try:
        cursor = conn.cursor()
        _, last_success = load_db_cache(cursor)
        log = load_fetch_log(cursor)
    finally:
        conn.close()
    return {
        'historyFileMessage': historyFileMessage,
        'node_count': len(data_array),
        'error': log[0]['error'] if log else None,
        'last_success': last_success,
        'log': log,
    }

@app.route('/status')
def statusPage():
    status = get_status()
    last_success = status['last_success']
    status['log'] = status['log'][:20]
    for entry in status['log']:
        entry['age'] = format_age(minutes_since(entry['fetched_at']))
    return render_template(
        'status.html',
        **status,
        last_success_age=format_age(minutes_since(last_success)) if last_success else None,
        source_url=SOURCE_URL,
        refresh_minutes=REFRESH_MINUTES,
        retry_minutes=RETRY_MINUTES,
    )

def to_utc(timestamp):
    """Stored times are server-local; give monitors an unambiguous UTC time."""
    if not timestamp:
        return None
    return datetime.fromisoformat(timestamp).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

@app.route('/status.json')
def statusJson():
    """For uptime monitors: HTTP 200 when fetching works, 503 when it is failing."""
    status = get_status()
    last_success, log = status['last_success'], status['log']
    response = jsonify({
        'status': 'failing' if status['error'] else 'ok',
        'error': status['error'],
        'node_count': status['node_count'],
        'last_success': to_utc(last_success),
        'data_age_minutes': int(minutes_since(last_success)) if last_success else None,
        'last_attempt': to_utc(log[0]['fetched_at']) if log else None,
    })
    response.status_code = 503 if status['error'] else 200
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.route('/jsonView')
def jsonView():
    data_array, historyFileMessage = fetch_dataDB()
    payload = json.dumps(data_array, ensure_ascii=False)
    content_length = len(payload.encode('utf-8'))
    return Response(payload, mimetype='application/json', headers={'Content-Length': str(content_length)})

if __name__ == '__main__':
    app.run()
