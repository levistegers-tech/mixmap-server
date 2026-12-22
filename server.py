from concurrent.futures import ThreadPoolExecutor
import os, threading
import asyncio, difflib, functools, glob, re, subprocess, tempfile, unicodedata
from urllib.parse import urlparse, urljoin
import numpy as np
import requests, yt_dlp
from flask import Flask, request, jsonify
from shazamio import Shazam

app = Flask(__name__)

@app.after_request
def cors(r):
    r.headers['Access-Control-Allow-Origin'] = '*'
    return r

@app.get('/')
@app.get('/health')
def health():
    return jsonify(ok=True)

def download(url, d):
    try:
        with yt_dlp.YoutubeDL({'outtmpl': d + '/v.%(ext)s', 'quiet': True, 'socket_timeout': 20, 'max_filesize': 60_000_000, 'format_sort': ['res:576', '+size']}) as y:
            y.download([url])
        return glob.glob(d + '/v.*')[0], 'TikTok'
    except Exception:
        j = requests.get('https://www.tikwm.com/api/', params={'url': url}, timeout=30).json()
        video = urljoin('https://www.tikwm.com', j['data']['play'])
        r = requests.get(video, timeout=60)
        r.raise_for_status()
        with open(d + '/v.mp4', 'wb') as f:
            f.write(r.content)
        return d + '/v.mp4', 'TikWM'

def length_of(path):
    return float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path]))

def estimate(url):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', url, '-ac', '1', '-ar', '11025', '-f', 'f32le', '-'], capture_output=True, timeout=30).stdout
    x = np.frombuffer(raw, np.float32)[:11025 * 15]
    frames = np.lib.stride_tricks.sliding_window_view(x, 1024)[::128] * np.hanning(1024).astype(np.float32)
    spec = np.log1p(np.abs(np.fft.rfft(frames)))
    on = np.maximum(np.diff(spec, axis=0), 0).sum(1)
    on -= on.mean()
    lags = np.arange(29, 74)
    ac = np.array([np.dot(on[:-l], on[l:]) for l in lags])
    return round(60 * 11025 / 128 / int(lags[ac.argmax()]))

@functools.lru_cache(maxsize=500)
def find_bpm(title, artist):
    plain = lambda x: re.sub(r'\W', '', re.sub(r'\(.*?\)', '', x).lower())
    q = re.sub(r'\(.*?\)', '', title) + ' ' + artist.split(',')[0]
    hits = requests.get('https://api.deezer.com/search', params={'q': q, 'limit': 5}, timeout=8).json()['data']
    # alleen het juiste nummer, anders liever geen bpm dan een verkeerde
    h = next(h for h in hits if difflib.SequenceMatcher(None, plain(h['title']), plain(title)).ratio() > .8)
    bpm = requests.get(f"https://api.deezer.com/track/{h['id']}", timeout=8).json().get('bpm')
    return {'bpm': round(bpm)} if bpm else {'bpm': estimate(h['preview']), 'est': True}

def add_bpm(song):
    if not song.get('bpm'):
        try:
            song.update(find_bpm(song['t'], song['a']))
        except Exception as e:
            app.logger.warning('BPM: %r', e)
    return song

def ocr(img):
    out = subprocess.run(['tesseract', img, '-', '--psm', '11', 'tsv'], capture_output=True, text=True, timeout=90).stdout
    words = []
    for row in out.split('\n')[1:]:
        c = row.split('\t')
        if len(c) == 12 and c[11].strip() and float(c[10]) > 30:
            x, y, w, h = map(int, c[6:10])
            words.append({'x': x, 'r': x + w, 'y': y + h / 2, 'h': h, 's': c[11]})
    return words

def lines(words):
    rows = []
    for w in sorted(words, key=lambda w: w['y']):
        if rows and abs(w['y'] - rows[-1][-1]['y']) < 22:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [(r[0]['y'], ' '.join(w['s'] for w in sorted(r, key=lambda w: w['x']))) for r in rows]

def read_key(img, right, y):
    crop = img + '.key.png'
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', img, '-vf', f'crop=85:46:{int(right) - 150}:{int(y) + 33},scale=340:-1', crop], check=True)
    text = subprocess.run(['tesseract', crop, '-', '--psm', '7'], capture_output=True, text=True, timeout=30).stdout
    m = re.search(r'(1[0-2]|[1-9])[AB]', text)
    return m[0] if m else ''

def editor(words, img):
    found = []
    def add(y, right, bpm):
        def text(dy):
            row = sorted((w for w in words if right * .16 < w['x'] < right * .8 and abs(w['y'] - y - dy) < 24), key=lambda w: w['x'])
            return (' '.join(w['s'] for w in row), row[0]['x']) if row else ('', 0)
        (title, x), (artist, ax) = text(0), text(56)
        if len(title) > 1 and len(artist) > 1 and abs(x - ax) < 30:
            found.append({'y': y, 'x': x, 'right': right, 't': title, 'a': artist, 'bpm': bpm, 'key': read_key(img, right, y)})
    for y, line in lines([w for w in words if w['x'] > 600]):
        m = re.search(r'(\d{2,3})\s*[bh]pm', line, re.I)
        if m:
            add(y, max(w['r'] for w in words if abs(w['y'] - y) < 22), int(m[1]))
    if len(found) == 1:
        # andere rij zonder leesbare bpm (logo eroverheen): zelfde linkerkant, ver erboven of eronder
        one = found[0]
        for w in words:
            if len(found) == 1 and abs(w['x'] - one['x']) < 25 and abs(w['y'] - one['y']) > 400:
                add(w['y'], one['right'], None)
    found.sort(key=lambda f: f['y'])
    return [{k: f[k] for k in ('t', 'a', 'bpm', 'key')} for f in found[:2]]

def player(words):
    # anker: de verstreken tijd linksonder (het TikTok-logo dekt de resterende tijd vaak af)
    for t in sorted((w for w in words if re.match(r'\d{1,2}:\d\d', w['s']) and w['x'] < 140), key=lambda w: -w['y']):
        def slot(offset):
            row = sorted((w for w in words if abs(w['y'] - (t['y'] + offset)) < 30 and w['x'] < 960), key=lambda w: w['x'])
            if not row or row[0]['x'] > 110:
                return ''
            part = [row[0]]
            for w in row[1:]:
                if w['x'] - part[-1]['r'] > 60:
                    break
                part.append(w)
            return ' '.join(w['s'] for w in part).strip(' |.-')
        title, artist = slot(-224), slot(-151)
        if len(title) > 1 and len(artist) > 1:
            return {'t': title, 'a': artist}
    return None

def same(a, b):
    return difflib.SequenceMatcher(None, a['t'].lower(), b['t'].lower()).ratio() > .8

def frame(path, at, d):
    img = f'{d}/f.png'
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', str(at), '-i', path, '-frames:v', '1', '-vf', 'scale=1180:-2,format=gray,negate', img], check=True)
    return ocr(img), img

def read_screen(path, d):
    length, seen, best = length_of(path), {}, []
    for part in (.05, .5, .3, .7, .85):
        words, img = frame(path, length * part, d)
        songs = editor(words, img)
        if len(songs) == 2:
            if all(x['bpm'] for x in songs):
                return songs
            best = songs
            continue
        song = player(words)
        if song:
            seen[part] = song
            first, last = seen[min(seen)], seen[max(seen)]
            if not same(first, last):
                return [first, last]
    return best or ([seen[min(seen)]] if seen else [])

async def listen(path, d):
    length = length_of(path)
    shazam, hits = Shazam(), {}
    async def one(start, rate):
        clip = f'{d}/{start:.0f}_{rate}.wav'
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', str(start), '-t', '10', '-i', path, '-vn', '-ac', '1', '-af', f'aresample=44100,asetrate={int(44100 * rate)},aresample=44100', clip], check=True)
        try:
            t = (await asyncio.wait_for(shazam.recognize(clip), 25)).get('track')
            if t:
                hits.setdefault(t['title'], (start, t['subtitle']))
        except Exception as e:
            app.logger.warning('Shazam: %r', e)
    end = max(length - 10, 0)
    for starts, rate in (((0, end), 1), ((end * .25, end * .75, end * .5), 1), ((0, end), .87), ((0, end), 1.15)):
        await asyncio.gather(*(one(x, rate) for x in starts))
        if len(hits) >= 2:
            break
    ordered = sorted(hits.items(), key=lambda h: h[1][0])
    return [{'t': t, 'a': v[1]} for t, v in ordered]

async def recognize(path, d):
    try:
        screen = read_screen(path, d)
    except Exception as e:
        app.logger.warning('Beeld: %r', e)
        screen = []
    if len(screen) == 2:
        return screen
    heard = await listen(path, d)
    if len(heard) >= 2:
        return [heard[0], heard[-1]]
    have = {s['t'].lower() for s in heard}
    return (heard + [s for s in screen if s['t'].lower() not in have])[:2]

jobs, lock = {}, threading.Lock()
loader, worker = ThreadPoolExecutor(2), ThreadPoolExecutor(1)

def analyze(url, folder, fetched):
    try:
        path, via = fetched.result()
    except Exception:
        jobs[url] = {'done': True, 'error': 'Ophalen van de video mislukt'}
    else:
        try:
            found = asyncio.run(recognize(path, folder.name))
            with ThreadPoolExecutor(2) as pool:
                jobs[url] = {'done': True, 'songs': list(pool.map(add_bpm, found)), 'via': via}
        except Exception as e:
            app.logger.exception(e)
            jobs[url] = {'done': True, 'error': f'Herkennen mislukt: {e}'[:120]}
    folder.cleanup()

@app.get('/start')
def start():
    url = request.args.get('url', '')
    host = urlparse(url).hostname or ''
    if not (host == 'tiktok.com' or host.endswith('.tiktok.com')):
        return jsonify(done=True, error='Geen TikTok-link')
    with lock:
        if url not in jobs or (jobs[url]['done'] and len(jobs[url].get('songs', [])) < 2):
            jobs[url] = {'done': False}
            folder = tempfile.TemporaryDirectory()
            # downloaden loopt vooruit, herkennen gaat een voor een
            worker.submit(analyze, url, folder, loader.submit(download, url, folder.name))
    return jsonify(done=False)

@app.get('/result')
def result():
    return jsonify(jobs.get(request.args.get('url', ''), {'done': False, 'unknown': True}))

# inbox voor links uit het deelmenu; Upstash bewaart ze ook als Render slaapt
memory = set()

def store(command, *args):
    base, token = os.environ.get('UPSTASH_REDIS_REST_URL'), os.environ.get('UPSTASH_REDIS_REST_TOKEN')
    if base and token:
        r = requests.post(base, json=[command, 'inbox', *args], headers={'Authorization': 'Bearer ' + token}, timeout=10)
        r.raise_for_status()
        return r.json()['result']
    if command == 'SADD':
        memory.update(args)
    elif command == 'SREM':
        memory.difference_update(args)
    return list(memory)

@app.get('/add')
def add():
    m = re.search(r'https?://(?:[\w-]+\.)*tiktok\.com/[^\s?"<>]*', request.args.get('url', ''))
    if not m:
        return 'Geen TikTok-link gevonden'
    store('SADD', m[0])
    with app.test_request_context(query_string={'url': m[0]}):
        start()
    return 'Toegevoegd aan Mixmap'

@app.get('/inbox')
def inbox():
    return jsonify(urls=store('SMEMBERS'))

@app.get('/ack')
def ack():
    store('SREM', request.args.get('url', ''))
    return jsonify(ok=True)
