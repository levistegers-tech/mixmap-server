import asyncio, difflib, glob, re, subprocess, tempfile, unicodedata
from urllib.parse import urlparse, urljoin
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
        with yt_dlp.YoutubeDL({'outtmpl': d + '/v.%(ext)s', 'quiet': True, 'socket_timeout': 20, 'max_filesize': 60_000_000}) as y:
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

def words(x):
    return re.findall(r'\w+', unicodedata.normalize('NFKD', x).encode('ascii', 'ignore').decode().lower())

def search(q):
    try:
        return requests.get('https://api.deezer.com/search', params={'q': q, 'limit': 15}, timeout=8).json().get('data', [])
    except Exception:
        return []

def match(text):
    seen = words(text)
    def share(x):
        w = words(x)
        return sum(bool(difflib.get_close_matches(y, seen, 1, 0.8)) for y in w) / len(w) if w else 0
    lines = [l.strip() for l in text.split('\n') if re.search(r'[^\W\d_]{3}', l) and len(l) < 60][:20]
    found = []
    for i, line in enumerate(lines):
        q = ' '.join(words(line + ' ' + (lines[i + 1] if i + 1 < len(lines) else '')))
        for h in search(q) or search(' '.join(words(line))):
            t, a = h['title_short'], h['artist']['name']
            if len(''.join(words(t))) > 2 and share(t) >= .75 and share(a) >= .5:
                if not any(f['t'] == t for f in found):
                    found.append({'t': t, 'a': a})
                break
        if len(found) == 2:
            break
    bpm = [int(x or y) for x, y in re.findall(r'(\d{2,3})\s*BPM|BPM\s*(\d{2,3})', text, re.I)]
    if len(found) == 2 and len(bpm) >= 2:
        found[0]['bpm'], found[1]['bpm'] = bpm[:2]
    return found

def length_of(path):
    return float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path]))

def read_screen(path, d):
    length, best = length_of(path), []
    for part in (.5, .15, .85):
        img = f'{d}/f.png'
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', str(length * part), '-i', path, '-frames:v', '1', '-vf', 'scale=1080:-2,format=gray,negate', img], check=True)
        text = subprocess.run(['tesseract', img, '-', '--psm', '11'], capture_output=True, text=True, timeout=60).stdout
        text = re.sub(r'\n\s*\n', '\n', text)
        found = match(text)
        if len(found) > len(best):
            best = found
        if len(best) == 2:
            break
    return best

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

@app.get('/analyze')
def analyze():
    url = request.args.get('url', '')
    host = urlparse(url).hostname or ''
    if not (host == 'tiktok.com' or host.endswith('.tiktok.com')):
        return jsonify(error='Geen TikTok-link'), 400
    with tempfile.TemporaryDirectory() as d:
        try:
            path, via = download(url, d)
        except Exception:
            return jsonify(error='Ophalen van de video mislukt'), 502
        try:
            return jsonify(songs=asyncio.run(recognize(path, d)), via=via)
        except Exception as e:
            app.logger.exception(e)
            return jsonify(error=f'Herkennen mislukt: {e}'[:120]), 500
