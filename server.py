import asyncio, glob, subprocess, tempfile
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

async def recognize(path, d):
    length = float(subprocess.check_output(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path]))
    shazam, songs, errors, tries, start = Shazam(), [], 0, 0, 0.0
    while start < min(length, 90):
        clip = f'{d}/c.wav'
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-ss', str(start), '-t', '10', '-i', path, '-vn', '-ac', '1', '-ar', '44100', clip], check=True)
        tries += 1
        try:
            t = (await asyncio.wait_for(shazam.recognize(clip), 25)).get('track')
            if t and not any(s['t'] == t['title'] for s in songs):
                songs.append({'t': t['title'], 'a': t['subtitle']})
        except Exception as e:
            errors += 1
            app.logger.warning('Shazam: %r', e)
        start += 4
    if errors == tries:
        raise RuntimeError('herkenningsdienst gaf geen antwoord')
    return songs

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
