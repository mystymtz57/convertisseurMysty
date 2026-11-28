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

app = Flask(__name__)
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
DOSSIER = Path(tempfile.mkdtemp(prefix="convertisseur_"))
DUREE_CONSERVATION = 3600  # secondes
jobs = {}
places = threading.Semaphore(3)  # 3 conversions en parallèle, les autres attendent

# choix: (extension, qualité) ; qualité = kbit/s pour l'audio, hauteur max pour la vidéo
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


def convertir(job_id, url, choix):
    with places:
        telecharger(job_id, url, choix)


def telecharger(job_id, url, choix):
    job = jobs[job_id]
    fmt, qualite = FORMATS[choix]
    sortie = DOSSIER / job_id
    sortie.mkdir()

    def progression(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job["progression"] = min(99, int(d["downloaded_bytes"] * 100 / total))

    options = {
        "outtmpl": str(sortie / "%(title).100B.%(ext)s"),
        "noplaylist": True,
        "ffmpeg_location": FFMPEG,
        "progress_hooks": [progression],
        "quiet": True,
        "no_warnings": True,
    }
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
            raise RuntimeError("Aucun fichier produit.")
        job.update(etat="termine", progression=100, fichier=fichiers[0])
    except Exception as e:
        job.update(etat="erreur", message=str(e).replace("ERROR: ", "")[:300])


@app.get("/")
def accueil():
    return render_template("index.html")


@app.post("/api/convertir")
def demarrer():
    nettoyer()
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    choix = str(data.get("format"))
    if urlparse(url).scheme not in ("http", "https"):
        return jsonify(erreur="Colle un lien valide (http ou https)."), 400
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
    if not job or job["etat"] != "termine":
        abort(404)
    return send_file(job["fichier"], as_attachment=True)


if __name__ == "__main__":
    # Accessible uniquement depuis ce PC
    app.run(host="127.0.0.1", port=5000)
