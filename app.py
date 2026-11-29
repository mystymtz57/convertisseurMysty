import base64
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import imageio_ffmpeg
import yt_dlp
from flask import Flask, abort, jsonify, render_template, request, send_file

try:
    import curl_cffi  # noqa: F401

    _IMPERSONATE = "chrome"
except ImportError:
    _IMPERSONATE = None

app = Flask(__name__)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
DOSSIER = Path(tempfile.mkdtemp(prefix="convertisseur_"))
DUREE_CONSERVATION = 3600
jobs = {}
# Une seule conversion à la fois pour limiter la mémoire sur un hébergement gratuit.
places = threading.Semaphore(1)

FORMATS = {
    "mp3": ("mp3", "128"), "mp3hd": ("mp3", "320"), "m4a": ("m4a", "192"),
    "mp4": ("mp4", 720), "mp4hd": ("mp4", 1080), "mp42k": ("mp4", 1440),
    "wav": ("wav", None), "3gp": ("3gp", 360), "flv": ("flv", 720),
}


def nettoyer():
    for job_id, job in list(jobs.items()):
        if job["etat"] != "en_cours" and time.time() - job["cree"] > DUREE_CONSERVATION:
            shutil.rmtree(DOSSIER / job_id, ignore_errors=True)
            jobs.pop(job_id, None)


def fichier_cookies():
    """Retourne un chemin vers un fichier cookies si configuré, sinon None.

    Ordre : variable d'env COOKIES_B64 (base64 du cookies.txt, pratique sur
    Render), puis COOKIES_FILE (chemin), puis cookies.txt à côté de app.py.
    """
    b64 = os.environ.get("COOKIES_B64")
    if b64:
        try:
            cible = DOSSIER / "cookies.txt"
            cible.write_bytes(base64.b64decode(b64))
            return str(cible)
        except Exception:
            return None
    for candidat in (os.environ.get("COOKIES_FILE"), str(Path(__file__).with_name("cookies.txt"))):
        if candidat and Path(candidat).exists():
            return candidat
    return None


def convertir(job_id, url, choix):
    with places:
        telecharger(job_id, url, choix)


def telecharger(job_id, url, choix):
    job = jobs.get(job_id)
    if not job:
        return

    fmt, qualite = FORMATS[choix]
    sortie = DOSSIER / job_id
    sortie.mkdir(parents=True, exist_ok=True)

    def progression(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d.get("status") == "downloading" and total:
            job["progression"] = min(99, int(d.get("downloaded_bytes", 0) * 100 / total))

    options = {
        "outtmpl": str(sortie / "%(title).100B.%(ext)s"),
        "noplaylist": True,
        "ffmpeg_location": FFMPEG,
        "progress_hooks": [progression],
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        # YouTube bloque souvent les IP de datacenter (Render) via le client
        # "web" ; android/ios/tv passent généralement sans vérification.
        "extractor_args": {"youtube": {"player_client": ["android", "ios", "tv", "web"]}},
    }
    cookiefile = fichier_cookies()
    if cookiefile:
        options["cookiefile"] = cookiefile
    if _IMPERSONATE:
        options["impersonate"] = _IMPERSONATE

    if fmt in ("mp3", "m4a", "wav"):
        options["format"] = "bestaudio/best"
        extraction = {"key": "FFmpegExtractAudio", "preferredcodec": fmt}
        if qualite:
            extraction["preferredquality"] = qualite
        options["postprocessors"] = [extraction]
    else:
        h = f"[height<={qualite}]"
        options["format"] = f"bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}/b"
        options["merge_output_format"] = "mp4"
        options["postprocessors"] = [{"key": "FFmpegVideoConvertor", "preferedformat": fmt}]
        if fmt in ("3gp", "flv"):
            args = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "44100"]
            if fmt == "3gp":
                args += ["-vf", "scale=320:-2"]
            options["postprocessor_args"] = {"videoconvertor": args}

    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.download([url])
        fichiers = list(sortie.glob(f"*.{fmt}"))
        if not fichiers:
            raise RuntimeError("Aucun fichier compatible n'a été généré.")
        job.update(etat="termine", progression=100, fichier=fichiers[0])
    except Exception as e:
        print(f"[convertisseur] {job_id} {url}: {e}", flush=True)
        message = str(e).replace("ERROR: ", "").strip()
        bas = message.lower()
        if "sign in to confirm" in bas or "not a bot" in bas or "http error 403" in bas:
            message = (
                "Le site source refuse la requête depuis l'hébergement du convertisseur "
                "(protection anti-robot ou accès refusé). Ce blocage vient du site distant "
                "et ne peut pas être corrigé de façon garantie par le convertisseur. "
                "Essaie un autre lien ou un contenu que tu peux télécharger légalement."
            )
        job.update(etat="erreur", message=message[:500])


@app.get("/")
def accueil():
    return render_template("index.html")


@app.post("/api/convertir")
def demarrer():
    nettoyer()
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    choix = str(data.get("format", ""))
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return jsonify(erreur="Colle un lien valide commençant par http:// ou https://."), 400
    if choix not in FORMATS:
        return jsonify(erreur="Format invalide."), 400

    job_id = uuid.uuid4().hex
    jobs[job_id] = {"etat": "en_cours", "progression": 0, "cree": time.time()}
    threading.Thread(target=convertir, args=(job_id, url, choix), daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/etat/<job_id>")
def etat(job_id):
    job = jobs.get(job_id) or abort(404)
    return jsonify(
        etat=job["etat"],
        progression=job["progression"],
        message=job.get("message"),
        nom=job["fichier"].name if "fichier" in job else None,
    )


@app.get("/api/fichier/<job_id>")
def fichier(job_id):
    job = jobs.get(job_id)
    if not job or job["etat"] != "termine" or not job.get("fichier"):
        abort(404)
    return send_file(job["fichier"], as_attachment=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
