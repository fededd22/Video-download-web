#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VidéoGrab — téléchargeur vidéo universel, en un seul fichier.
Flask + yt-dlp. Interface HTML/CSS/JS embarquée.

Démarrage (aucune dépendance à installer à la main) :
    python app.py                 # installe flask, yt-dlp et ffmpeg si besoin, puis http://localhost:8000
    python app.py --deps-only     # installe seulement les dépendances, sans démarrer le serveur

L'installation automatique utilise le pip de l'interpréteur courant, et réessaie
avec --user puis --break-system-packages sur les distributions qui bloquent pip
(Debian/Ubuntu récents). Pour la désactiver : VIDEODL_NO_AUTOINSTALL=1.

YouTube : « Sign in to confirm you're not a bot »
    1. Le plus efficace : panneau « Cookies » de l'interface (ou un fichier
       cookies.txt exporté du navigateur, placé à côté de ce script : il est lu
       automatiquement à chaque téléchargement).
    2. Sur ta propre machine, sans export : VIDEODL_COOKIES_FROM_BROWSER=firefox python app.py
    3. Le script réessaie seul d'autres clients YouTube (android_vr, tv, web_embedded…)
       quand la session est refusée — ça passe parfois sans cookies.
    4. Si ça échoue encore depuis un serveur, c'est l'IP qui est signalée :
       cookies d'un compte jetable, ou proxy résidentiel. Un PO token ne
       contourne pas un blocage d'IP.
    Mise à jour de yt-dlp : python app.py --update

Production (un seul processus, plusieurs threads) :
    pip install waitress
    waitress-serve --listen=0.0.0.0:8000 --threads=8 app:app

Vercel (serverless)
    Le script s'adapte tout seul dès que la variable VERCEL est présente :
      - pas d'installation de paquets à l'exécution (les dépendances viennent de requirements.txt) ;
      - écriture uniquement dans /tmp, supprimée après chaque requête ;
      - plus de tâche de fond : /api/download répond 501 et l'interface passe sur /api/fetch,
        qui télécharge puis renvoie le fichier streamé dans la même requête (la limite de
        4,5 Mo de Vercel ne s'applique pas aux réponses streamées) ;
      - cookies via variables d'environnement VIDEODL_COOKIES_TXT ou VIDEODL_COOKIES_B64.
    Fichiers joints : vercel.json (maxDuration), requirements.txt, README-vercel.md.
    Limites Vercel : 300 s par requête (Hobby), 512 Mo de /tmp, 500 Mo de bundle Python.
"""
from __future__ import annotations

import importlib.util
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

# ==========================================================================
# Installation automatique des dépendances
# ==========================================================================
REQUIRED_MODULES: List[Tuple[str, str]] = [
    ("flask", "flask>=3.0"),
    ("yt_dlp", "yt-dlp>=2024.12.13"),
]
AUTOINSTALL_DISABLED = os.environ.get("VIDEODL_NO_AUTOINSTALL") == "1"


def _pip_try(args: List[str]) -> Tuple[bool, str]:
    """Lance pip avec l'interpréteur courant, en tolérant les environnements verrouillés."""
    # PIP_USER=1 dans l'environnement ferait échouer toute installation : on le retire.
    env = {k: v for k, v in os.environ.items() if k != "PIP_USER"}
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

    base = [sys.executable, "-m", "pip", "install", "--quiet", "--no-input"] + args
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    variants = [base]
    if not in_venv:
        variants += [
            base + ["--user"],
            base + ["--break-system-packages"],
            base + ["--user", "--break-system-packages"],
        ]

    last_error = ""
    for cmd in variants:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env=env)
        except Exception as exc:  # pip absent, timeout, etc.
            last_error = str(exc)
            continue
        if result.returncode == 0:
            return True, ""
        lines = [l.strip() for l in (result.stderr or result.stdout or "").splitlines() if l.strip()]
        last_error = lines[-1] if lines else f"pip a renvoyé le code {result.returncode}"
    return False, last_error


def _pip(args: List[str]) -> bool:
    return _pip_try(args)[0]


def _missing_modules(pairs: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    missing = []
    for module, spec in pairs:
        try:
            available = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            available = False
        if not available:
            missing.append((module, spec))
    return missing


def _ensure_installed(pairs: List[Tuple[str, str]], fatal: bool = True) -> bool:
    missing = _missing_modules(pairs)
    if not missing:
        return True
    if AUTOINSTALL_DISABLED:
        if fatal:
            names = ", ".join(module for module, _ in missing)
            print(f"Dépendances manquantes : {names}")
            print("Installation automatique désactivée (VIDEODL_NO_AUTOINSTALL=1).")
            raise SystemExit(1)
        return False

    print("→ Installation automatique : " + ", ".join(module for module, _ in missing))
    all_ok = True
    for module, spec in missing:
        ok, error = _pip_try([spec])
        if not ok:
            # pip absent ou cassé : on tente de le restaurer, puis un seul nouvel essai
            try:
                subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"],
                               capture_output=True, text=True, timeout=300)
            except Exception:
                pass
            ok, error = _pip_try([spec])
        print(("   ✓ " if ok else "   ✗ ") + module)
        if not ok:
            all_ok = False
            if error:
                print(f"     pip : {error[:300]}")
            if fatal:
                print(f"   Échec : installe-le à la main → pip install {spec}")
                raise SystemExit(1)
    importlib.invalidate_caches()
    return all_ok


# Sur Vercel (ou toute autre plateforme serverless) : pas de pip à l'exécution,
# pas de disque persistant, pas de tâche de fond. Les dépendances viennent de requirements.txt.
SERVERLESS_ENV = bool(
    os.environ.get("VERCEL")
    or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    or os.environ.get("VIDEODL_SERVERLESS") == "1"
)

if not SERVERLESS_ENV:
    _ensure_installed(REQUIRED_MODULES)

    # ffmpeg : indispensable pour fusionner vidéo + audio et pour le MP3.
    # Absent du système → on installe le binaire embarqué d'imageio-ffmpeg (pas besoin de root).
    if shutil.which("ffmpeg") is None and importlib.util.find_spec("imageio_ffmpeg") is None:
        _ensure_installed([("imageio_ffmpeg", "imageio-ffmpeg>=0.5")], fatal=False)

import yt_dlp  # noqa: E402  (import après l'installation automatique)
from flask import Flask, Response, jsonify, request, send_file  # noqa: E402

# ==========================================================================
# Configuration (variables d'environnement, tout est optionnel)
# ==========================================================================
BUILD = "2026-12-16.5"
BASE_DIR = Path(__file__).resolve().parent

# Vercel / Lambda : seul /tmp est inscriptible, et il est éphémère.
IS_SERVERLESS = SERVERLESS_ENV
TMP_ROOT = Path(tempfile.gettempdir()) if IS_SERVERLESS else BASE_DIR
DOWNLOAD_DIR = Path(os.environ.get(
    "VIDEODL_DIR",
    str((TMP_ROOT / "videograb-dl") if IS_SERVERLESS else (BASE_DIR / "downloads")),
))
MAX_CONCURRENT = int(os.environ.get("VIDEODL_CONCURRENCY", "3"))
JOB_TTL = int(os.environ.get("VIDEODL_TTL", "1800"))                  # 30 min
MAX_DURATION = int(os.environ.get("VIDEODL_MAX_DURATION", "0"))       # 0 = illimité
ALLOW_PRIVATE = os.environ.get("VIDEODL_ALLOW_PRIVATE", "0") == "1"
PORT = int(os.environ.get("PORT", "8000"))

# Taille maximale du fichier produit. Sur Vercel, /tmp fait 512 Mo : on garde une marge.
MAX_FILE_BYTES = int(os.environ.get("VIDEODL_MAX_FILE_MB", "480" if IS_SERVERLESS else "0")) * 1024 * 1024

# Cookies (indispensable quand YouTube exige une session vérifiée)
COOKIES_FILE = Path(os.environ.get(
    "VIDEODL_COOKIES",
    str((TMP_ROOT / "cookies.txt") if IS_SERVERLESS else (BASE_DIR / "cookies.txt")),
))
COOKIES_FROM_BROWSER = os.environ.get("VIDEODL_COOKIES_FROM_BROWSER", "").strip()
PLAYER_CLIENTS = os.environ.get("VIDEODL_PLAYER_CLIENTS", "").strip()
COOKIES_FROM_ENV = False

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


# Serverless : pas de disque persistant → les cookies viennent d'une variable d'environnement.
# VIDEODL_COOKIES_TXT contient le cookies.txt brut ; VIDEODL_COOKIES_B64 la même chose en base64.
def _bootstrap_cookies_from_env() -> None:
    global COOKIES_FROM_ENV
    raw = os.environ.get("VIDEODL_COOKIES_TXT", "")
    if not raw:
        encoded = os.environ.get("VIDEODL_COOKIES_B64", "")
        if encoded:
            try:
                import base64

                raw = base64.b64decode(encoded).decode("utf-8", "replace")
            except Exception:
                raw = ""
    raw = raw.replace("\\n", "\n").replace("\r\n", "\n").strip()
    if not raw:
        return
    try:
        COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        COOKIES_FILE.write_text(raw + "\n", encoding="utf-8")
        os.chmod(COOKIES_FILE, 0o600)
        COOKIES_FROM_ENV = True
    except OSError:
        pass


_bootstrap_cookies_from_env()

ANSI = re.compile(r"\x1b\[[0-9;]*m")
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,60}$")


def _find_ffmpeg() -> Optional[str]:
    """ffmpeg du système, sinon le binaire embarqué par imageio-ffmpeg."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = _find_ffmpeg()


# ==========================================================================
# Erreurs et utilitaires
# ==========================================================================
class ApiError(Exception):
    """Erreur renvoyée au client sous la forme {"detail": "..."}."""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _friendly(message: str) -> str:
    """Transforme une erreur yt-dlp en phrase lisible."""
    text = ANSI.sub("", str(message)).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "Erreur inconnue."
    last = lines[-1]
    last = re.sub(r"^ERROR:\s*", "", last)
    last = re.sub(r"^\[[^\]]+\]\s*[^:]*:\s*", "", last)
    known = {
        "Video unavailable": "Vidéo indisponible (supprimée, privée ou bloquée dans cette région).",
        "Private video": "Vidéo privée : impossible d'y accéder.",
        "This video is private": "Vidéo privée : impossible d'y accéder.",
        "Sign in to confirm you're not a bot": "YouTube exige une session vérifiée. Ouvre le panneau « Cookies » ci-dessous, colle le contenu de ton cookies.txt exporté du navigateur, puis relance.",
        "Sign in to confirm your age": "Vidéo réservée aux adultes : un cookies.txt est nécessaire (panneau « Cookies »).",
        "Unsupported URL": "Ce lien n'est pas reconnu par yt-dlp.",
        "is not a valid URL": "Ce lien n'est pas valide.",
    }
    for key, value in known.items():
        if key.lower() in last.lower():
            return value
    low = text.lower()
    if "certificate verify failed" in low:
        return "Le certificat du site n'a pas pu être vérifié : lien inaccessible."
    if "unable to download webpage" in low:
        return "Impossible d'ouvrir ce lien : le site ne répond pas, n'existe pas, ou bloque ce serveur."
    if "timed out" in low or "timeout" in low:
        return "Délai dépassé : la plateforme ne répond pas."
    return last[:400]


def _assert_public_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise ApiError("Nom de domaine introuvable.")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise ApiError("Ce lien pointe vers une adresse interne : refusé.")


def _clean_url(raw: Optional[str]) -> str:
    url = (raw or "").strip()
    if not url:
        raise ApiError("Colle un lien vidéo.")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ApiError("Lien invalide.")
    if not ALLOW_PRIVATE:
        _assert_public_host(parsed.hostname)
    return url


def _base_opts() -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 3,
        "cachedir": False,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    if COOKIES_FILE.is_file():
        opts["cookiefile"] = str(COOKIES_FILE)
    elif COOKIES_FROM_BROWSER:
        parts = COOKIES_FROM_BROWSER.split(":", 1)
        opts["cookiesfrombrowser"] = (parts[0], parts[1] if len(parts) > 1 else None, None, None)
    if PLAYER_CLIENTS:
        opts["extractor_args"] = {
            "youtube": {"player_client": [c.strip() for c in PLAYER_CLIENTS.split(",") if c.strip()]}
        }
    return opts


# --------------------------------------------------------------------------
# YouTube : « Sign in to confirm you're not a bot »
# --------------------------------------------------------------------------
BOT_ERROR_MARKERS = (
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "confirm your age",
    "use --cookies-from-browser",
)

# Clients essayés automatiquement quand la session est refusée.
# android_vr et web_embedded ne réclament pas de PO token ; tv est plus permissif avec des cookies.
CLIENT_FALLBACKS = ["android_vr", "tv", "web_embedded", "default,-web", "mweb"]


def _is_auth_error(exc: Exception) -> bool:
    text = ANSI.sub("", str(exc)).lower()
    return any(marker in text for marker in BOT_ERROR_MARKERS)


def _opts_with_clients(opts: Dict[str, Any], clients: str) -> Dict[str, Any]:
    trial = dict(opts)
    args = {key: dict(value) for key, value in (trial.get("extractor_args") or {}).items()}
    youtube_args = dict(args.get("youtube") or {})
    youtube_args["player_client"] = [c.strip() for c in clients.split(",") if c.strip()]
    args["youtube"] = youtube_args
    trial["extractor_args"] = args
    return trial


def _run_with_fallbacks(action, opts: Dict[str, Any]):
    """Exécute action(opts) ; si YouTube exige une session, réessaie avec d'autres clients."""
    try:
        return action(opts)
    except yt_dlp.utils.DownloadError as exc:
        if not _is_auth_error(exc):
            raise
        last_error: Exception = exc

    for clients in CLIENT_FALLBACKS:
        try:
            return action(_opts_with_clients(opts, clients))
        except yt_dlp.utils.DownloadError as exc:
            last_error = exc
            continue
    raise last_error


def _human_size(num: Optional[float]) -> Optional[str]:
    if not num:
        return None
    step = 1024.0
    for unit in ("o", "Ko", "Mo", "Go"):
        if num < step:
            return f"{num:.0f} {unit}" if unit == "o" else f"{num:.1f} {unit}"
        num /= step
    return f"{num:.1f} To"


def _safe_name(name: str, fallback: str = "video") -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or fallback)[:150]


# ==========================================================================
# Tâches de téléchargement
# ==========================================================================
JOBS: Dict[str, Dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="dl")


def _job_update(job_id: str, **fields: Any) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job.update(fields)
            job["updated"] = time.time()


def _cleanup_loop() -> None:
    while True:
        time.sleep(120)
        now = time.time()
        expired = []
        with JOBS_LOCK:
            for job_id, job in list(JOBS.items()):
                if job["status"] in ("done", "error") and now - job.get("updated", now) > JOB_TTL:
                    expired.append(job)
                    JOBS.pop(job_id, None)
        for job in expired:
            shutil.rmtree(job["dir"], ignore_errors=True)


threading.Thread(target=_cleanup_loop, daemon=True).start()


def _make_hook(job_id: str):
    def hook(d: Dict[str, Any]) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            percent = None
            if total:
                percent = round(done / total * 100, 1)
            else:
                frag_i, frag_n = d.get("fragment_index"), d.get("fragment_count")
                if frag_i and frag_n:
                    percent = round(frag_i / frag_n * 100, 1)
            speed = d.get("speed")
            _job_update(
                job_id,
                status="downloading",
                percent=percent if percent is not None else 0,
                downloaded=_human_size(done),
                total=_human_size(total),
                speed=f"{speed / 1048576:.1f} Mo/s" if speed else None,
                eta=d.get("eta"),
                note="",
            )
        elif d.get("status") == "finished":
            info = d.get("info_dict") or {}
            _job_update(
                job_id,
                status="processing",
                percent=100,
                speed=None,
                eta=0,
                title=info.get("title") or None,
                note="Fusion / conversion en cours…",
            )

    return hook


def _make_pp_hook(job_id: str):
    def hook(d: Dict[str, Any]) -> None:
        if d.get("status") == "started":
            _job_update(job_id, status="processing", note="Fusion / conversion en cours…")

    return hook


def _build_opts(job_id: str, payload: Dict[str, Any], outdir: Path) -> Dict[str, Any]:
    opts = _base_opts()
    kind = payload.get("kind") or "video"

    if kind == "video":
        try:
            height = int(payload.get("height") or 0)
        except (TypeError, ValueError):
            raise ApiError("Hauteur de vidéo invalide.")
        if height > 0:
            fmt = f"bv*[height<={height}]+ba/b[height<={height}]/bv*+ba/b"
        else:
            fmt = "bv*+ba/b"
        opts.update({
            "format": fmt,
            "merge_output_format": "mp4",
            "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        })
    elif kind == "audio":
        try:
            bitrate = int(payload.get("bitrate") or 192)
        except (TypeError, ValueError):
            raise ApiError("Débit audio invalide.")
        if bitrate not in (128, 192, 320):
            bitrate = 192
        opts.update({
            "format": "ba/b",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(bitrate),
            }],
        })
    elif kind == "raw":
        fid = str(payload.get("format_id") or "").strip()
        if not FORMAT_ID_RE.match(fid):
            raise ApiError("Identifiant de format invalide.")
        if fid == "direct":
            opts.update({"format": "b/best"})
        else:
            opts.update({"format": f"{fid}+ba/{fid}/b", "merge_output_format": "mp4"})
    else:
        raise ApiError("Type de téléchargement inconnu.")

    opts["outtmpl"] = str(outdir / "%(title).110B [%(id)s].%(ext)s")
    opts["progress_hooks"] = [_make_hook(job_id)]
    opts["postprocessor_hooks"] = [_make_pp_hook(job_id)]
    return opts


def _run_job(job_id: str, url: str, opts: Dict[str, Any], outdir: Path) -> None:
    try:
        _job_update(job_id, status="downloading", note="Connexion à la plateforme…")

        def _download(download_opts: Dict[str, Any]) -> None:
            with yt_dlp.YoutubeDL(download_opts) as ydl:
                ydl.download([url])

        _run_with_fallbacks(_download, opts)

        candidates = [
            p for p in outdir.rglob("*")
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not candidates:
            raise RuntimeError("Aucun fichier produit par yt-dlp.")
        final = max(candidates, key=lambda p: p.stat().st_size)
        _job_update(
            job_id,
            status="done",
            percent=100,
            note="",
            path=str(final),
            filename=final.name,
            filesize=_human_size(final.stat().st_size),
            finished=time.time(),
        )
    except yt_dlp.utils.DownloadError as exc:
        _job_update(job_id, status="error", error=_friendly(exc), note="")
    except Exception as exc:  # noqa: BLE001 — l'erreur est affichée à l'utilisateur
        _job_update(job_id, status="error", error=_friendly(exc), note="")


# ==========================================================================
# Application Flask
# ==========================================================================
app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.errorhandler(ApiError)
def _on_api_error(exc: ApiError):
    return jsonify({"detail": exc.message}), exc.code


@app.errorhandler(404)
def _on_404(_exc):
    if request.path.startswith("/api/"):
        return jsonify({"detail": "Route inconnue."}), 404
    return Response(PAGE, mimetype="text/html")


@app.errorhandler(500)
def _on_500(exc):
    return jsonify({"detail": f"Erreur interne du serveur : {exc}"}), 500


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.get("/api/health")
def api_health():
    return jsonify({
        "build": BUILD,
        "ffmpeg": bool(FFMPEG),
        "ffmpeg_path": FFMPEG,
        "concurrency": MAX_CONCURRENT,
        "ytdlp": getattr(yt_dlp.version, "__version__", "?"),
        "flask": "on",
        "cookies": _cookies_status(),
        "player_clients": PLAYER_CLIENTS or "défaut",
        "serverless": IS_SERVERLESS,
        "max_file_mb": (MAX_FILE_BYTES // (1024 * 1024)) if MAX_FILE_BYTES else 0,
        "endpoint": "/api/fetch" if IS_SERVERLESS else "/api/download",
    })


# --------------------------------------------------------------------------
# Cookies : import depuis l'interface (le contenu n'est jamais renvoyé au client)
# --------------------------------------------------------------------------
def _cookies_status() -> Dict[str, Any]:
    exists = COOKIES_FILE.is_file()
    stat = COOKIES_FILE.stat() if exists else None
    if COOKIES_FROM_ENV:
        source = "env"
    elif exists:
        source = "file"
    elif COOKIES_FROM_BROWSER:
        source = "browser"
    else:
        source = "none"
    return {
        "present": exists,
        "path": str(COOKIES_FILE),
        "size": stat.st_size if stat else 0,
        "updated": stat.st_mtime if stat else None,
        "browser": COOKIES_FROM_BROWSER or None,
        "source": source,
        "serverless": IS_SERVERLESS,
        "usable": exists or bool(COOKIES_FROM_BROWSER),
    }


@app.route("/api/cookies", methods=["GET"])
def api_cookies_get():
    return jsonify(_cookies_status())


@app.route("/api/cookies", methods=["POST"])
def api_cookies_post():
    if IS_SERVERLESS:
        raise ApiError(
            "Sur Vercel le disque n'est pas persistant : impossible d'enregistrer un fichier de "
            "cookies. Définis la variable d'environnement VIDEODL_COOKIES_TXT (contenu complet du "
            "cookies.txt) ou VIDEODL_COOKIES_B64, puis redéploie.",
            501,
        )
    content = ""
    if "file" in request.files:
        content = request.files["file"].read().decode("utf-8", "replace")
    else:
        payload = request.get_json(silent=True) or {}
        content = payload.get("content") or ""

    content = content.replace("\r\n", "\n").strip()
    if len(content) < 10:
        raise ApiError("Contenu vide : colle le contenu complet de ton cookies.txt.")
    if len(content) > 2_000_000:
        raise ApiError("Fichier trop volumineux (2 Mo maximum).")
    if "\t" not in content:
        raise ApiError(
            "Format inattendu : ce n'est pas un cookies.txt au format Netscape "
            "(colonnes séparées par des tabulations). Exporte-le avec une extension "
            "type « Get cookies.txt LOCALLY »."
        )

    tmp = COOKIES_FILE.with_name(COOKIES_FILE.name + ".tmp")
    tmp.write_text(content + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, COOKIES_FILE)
    return jsonify(_cookies_status())


@app.route("/api/cookies", methods=["DELETE"])
def api_cookies_delete():
    if IS_SERVERLESS:
        raise ApiError(
            "Sur Vercel, les cookies viennent des variables d'environnement : "
            "retire VIDEODL_COOKIES_TXT / VIDEODL_COOKIES_B64 puis redéploie.",
            501,
        )
    if COOKIES_FILE.is_file():
        COOKIES_FILE.unlink()
    return jsonify(_cookies_status())


@app.post("/api/info")
def api_info():
    payload = request.get_json(silent=True) or {}
    url = _clean_url(payload.get("url"))
    opts = _base_opts()
    opts.update({"skip_download": True, "extract_flat": False})

    def _extract(extract_opts: Dict[str, Any]):
        with yt_dlp.YoutubeDL(extract_opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = _run_with_fallbacks(_extract, opts)
    except yt_dlp.utils.DownloadError as exc:
        raise ApiError(_friendly(exc))
    except Exception as exc:  # noqa: BLE001
        raise ApiError(_friendly(exc))

    if not info:
        raise ApiError("Aucune information trouvée pour ce lien.")

    notice = None
    if info.get("_type") == "playlist" or "entries" in info:
        entries = [entry for entry in (info.get("entries") or []) if entry]
        if not entries:
            raise ApiError("Playlist vide ou inaccessible.")
        notice = "Ce lien est une playlist : seule la première vidéo est proposée."
        info = entries[0]

    formats = [f for f in (info.get("formats") or []) if f.get("format_id")]
    if not formats and info.get("url"):
        formats = [{
            "format_id": "direct",
            "ext": info.get("ext") or "mp4",
            "height": info.get("height"),
            "fps": info.get("fps"),
            "vcodec": info.get("vcodec"),
            "acodec": info.get("acodec"),
            "filesize": info.get("filesize") or info.get("filesize_approx"),
            "format_note": "lien direct",
            "tbr": info.get("tbr"),
        }]

    heights = sorted({
        int(f["height"])
        for f in formats
        if f.get("height") and f.get("vcodec") not in (None, "none")
    }, reverse=True)

    raw = []
    for f in formats:
        vcodec = f.get("vcodec")
        acodec = f.get("acodec")
        if vcodec == "none" and acodec == "none":
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        raw.append({
            "format_id": str(f["format_id"]),
            "ext": f.get("ext") or "?",
            "height": f.get("height"),
            "fps": f.get("fps"),
            "vcodec": None if vcodec in (None, "none") else vcodec,
            "acodec": None if acodec in (None, "none") else acodec,
            "size": _human_size(size),
            "note": f.get("format_note") or "",
            "tbr": round(f["tbr"]) if f.get("tbr") else None,
        })
    raw.sort(key=lambda r: (-(r["height"] or 0), -(r["tbr"] or 0)))

    duration = info.get("duration")
    if MAX_DURATION and duration and duration > MAX_DURATION:
        raise ApiError(f"Vidéo trop longue (limite : {MAX_DURATION // 60} min).")

    return jsonify({
        "build": BUILD,
        "title": info.get("title") or "Sans titre",
        "thumbnail": info.get("thumbnail"),
        "duration": duration,
        "uploader": info.get("uploader") or info.get("channel") or info.get("uploader_id"),
        "site": info.get("extractor_key") or info.get("extractor") or "web",
        "webpage_url": info.get("webpage_url") or url,
        "description": (info.get("description") or "")[:600],
        "heights": heights,
        "has_audio": True,
        "has_video": bool(heights),
        "formats": raw[:80],
        "notice": notice,
        "ffmpeg": bool(FFMPEG),
    })


def _stream_file(path: Path, cleanup_dir: Optional[Path] = None, chunk_size: int = 262144):
    """Générateur de lecture : indispensable pour dépasser la limite de 4,5 Mo de Vercel.

    Le dossier temporaire est supprimé à la fin du flux (ou si le client coupe).
    """
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk
    finally:
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)


@app.route("/api/fetch", methods=["GET", "POST"])
def api_fetch():
    """Télécharge et renvoie le fichier dans la même requête (compatible Vercel).

    GET  /api/fetch?url=...&kind=video&height=1080  → le navigateur télécharge directement
    POST /api/fetch {"url":..., "kind":...}         → utilisé par l'interface (progression)
    La réponse est streamée : la limite de 4,5 Mo de Vercel ne s'applique pas.
    """
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
    else:
        payload = request.args.to_dict()
    if payload.get("height") is not None and payload.get("height") != "":
        try:
            payload["height"] = int(payload["height"])
        except (TypeError, ValueError):
            raise ApiError("Hauteur de vidéo invalide.")
    if payload.get("bitrate") is not None and payload.get("bitrate") != "":
        try:
            payload["bitrate"] = int(payload["bitrate"])
        except (TypeError, ValueError):
            raise ApiError("Débit audio invalide.")

    url = _clean_url(payload.get("url"))
    job_id = uuid.uuid4().hex[:12]
    outdir = DOWNLOAD_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)

    try:
        opts = _build_opts(job_id, payload, outdir)

        def _download(download_opts: Dict[str, Any]) -> None:
            with yt_dlp.YoutubeDL(download_opts) as ydl:
                ydl.download([url])

        _run_with_fallbacks(_download, opts)

        candidates = [
            p for p in outdir.rglob("*")
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not candidates:
            raise ApiError("Aucun fichier produit par yt-dlp.")
        final = max(candidates, key=lambda p: p.stat().st_size)
        size = final.stat().st_size
        if MAX_FILE_BYTES and size > MAX_FILE_BYTES:
            raise ApiError(
                f"Fichier trop volumineux ({_human_size(size)}) : la limite de cette "
                f"plateforme est de {MAX_FILE_BYTES // (1024 * 1024)} Mo. Choisis une qualité "
                f"plus basse, ou héberge le script sur un VPS."
            )
        name = _safe_name(final.name, "video")
    except ApiError:
        shutil.rmtree(outdir, ignore_errors=True)
        raise
    except yt_dlp.utils.DownloadError as exc:
        shutil.rmtree(outdir, ignore_errors=True)
        raise ApiError(_friendly(exc))
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(outdir, ignore_errors=True)
        raise ApiError(_friendly(exc))

    response = Response(_stream_file(final, outdir), mimetype="application/octet-stream", direct_passthrough=True)
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
    response.headers["Content-Length"] = str(size)
    response.headers["X-Filename"] = quote(name)
    response.headers["Cache-Control"] = "no-store"
    response.call_on_close(lambda: shutil.rmtree(outdir, ignore_errors=True))
    return response


@app.post("/api/download")
def api_download():
    if IS_SERVERLESS:
        raise ApiError(
            "Mode serverless : pas de tâche de fond possible. Utilise /api/fetch, "
            "qui télécharge et renvoie le fichier dans la même requête.",
            501,
        )
    payload = request.get_json(silent=True) or {}
    url = _clean_url(payload.get("url"))

    job_id = uuid.uuid4().hex[:12]
    outdir = DOWNLOAD_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    opts = _build_opts(job_id, payload, outdir)

    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "percent": 0,
            "note": "En file d'attente…",
            "title": None,
            "error": None,
            "path": None,
            "filename": None,
            "dir": str(outdir),
            "created": time.time(),
            "updated": time.time(),
            "kind": payload.get("kind") or "video",
            "height": payload.get("height"),
            "bitrate": payload.get("bitrate"),
        }
    EXECUTOR.submit(_run_job, job_id, url, opts, outdir)
    return jsonify({"job_id": job_id})


@app.get("/api/job/<job_id>")
def api_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise ApiError("Tâche inconnue ou expirée.", 404)
        payload = {k: v for k, v in job.items() if k not in ("path", "dir")}
        payload["ready"] = job["status"] == "done"
        payload["download_url"] = f"/api/job/{job_id}/file" if job["status"] == "done" else None
    return jsonify(payload)


@app.get("/api/job/<job_id>/file")
def api_file(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise ApiError("Tâche inconnue ou expirée.", 404)
        if job["status"] != "done" or not job.get("path"):
            raise ApiError("Le fichier n'est pas encore prêt.", 409)
        path = Path(job["path"])
        name = _safe_name(job.get("filename") or path.name, "video")
    if not path.is_file():
        raise ApiError("Fichier supprimé (tâche expirée).", 410)
    return send_file(
        str(path),
        mimetype="application/octet-stream",
        as_attachment=True,
        download_name=name,
        conditional=False,
        etag=False,
        max_age=0,
    )


@app.get("/api/supported")
def api_supported():
    return jsonify({
        "count": len(yt_dlp.extractor.gen_extractors()),
        "note": "yt-dlp couvre 1800+ sites ; les plus courants sont listés dans l'interface.",
    })


# ==========================================================================
# Page unique (HTML + CSS + JS embarqués)
# ==========================================================================
PAGE = r"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VidéoGrab — télécharge n'importe quelle vidéo, dans toutes les qualités</title>
<meta name="description" content="Colle le lien d'une vidéo, choisis la qualité, VidéoGrab s'occupe du reste.">
<style>
:root {
  --bg: #08090f;
  --bg-soft: #0f1119;
  --card: rgba(20, 22, 34, 0.72);
  --stroke: rgba(255, 255, 255, 0.09);
  --text: #eef0f7;
  --muted: #9aa0b4;
  --accent: #7c5cff;
  --accent-2: #23d5c0;
  --danger: #ff6b6b;
  --radius: 18px;
}

* { box-sizing: border-box; }

/* l'attribut hidden doit toujours gagner, même sur un élément display:flex/grid */
[hidden] { display: none !important; }

html { scroll-behavior: smooth; }

body {
  margin: 0;
  min-height: 100vh;
  background: var(--bg);
  color: var(--text);
  font: 16px/1.55 "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
  -webkit-font-smoothing: antialiased;
  overflow-x: hidden;
}

.glow {
  position: fixed;
  border-radius: 50%;
  filter: blur(120px);
  opacity: 0.55;
  pointer-events: none;
  z-index: 0;
}
.glow-a { width: 620px; height: 620px; background: #4a2bff; top: -260px; left: -160px; }
.glow-b { width: 560px; height: 560px; background: #0e8f80; bottom: -280px; right: -180px; opacity: .38; }

a { color: var(--accent-2); text-decoration: none; }
a:hover { text-decoration: underline; }

/* ---------- top bar ---------- */
.topbar {
  position: relative;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  max-width: 1120px;
  margin: 0 auto;
  padding: 22px 24px;
}
.brand { display: flex; align-items: center; gap: 10px; color: var(--text); }
.brand:hover { text-decoration: none; }
.brand-mark {
  display: grid;
  place-items: center;
  width: 34px; height: 34px;
  border-radius: 11px;
  background: linear-gradient(135deg, var(--accent), var(--accent-2));
  color: #08090f;
  font-weight: 800;
  font-size: 19px;
}
.brand-text { font-size: 18px; letter-spacing: -0.2px; }
.brand-text b { font-weight: 800; }
.topnav { display: flex; align-items: center; gap: 22px; font-size: 14.5px; }
.topnav a { color: var(--muted); }
.topnav a:hover { color: var(--text); }
.badge {
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid rgba(255, 107, 107, .5);
  color: #ffb4b4;
  background: rgba(255, 107, 107, .1);
}

/* ---------- hero ---------- */
main {
  position: relative;
  z-index: 2;
  max-width: 1120px;
  margin: 0 auto;
  padding: 0 24px 80px;
}
.hero { text-align: center; padding: 48px 0 8px; }
.hero h1 {
  font-size: clamp(34px, 5.4vw, 60px);
  line-height: 1.06;
  letter-spacing: -1.6px;
  margin: 0 0 18px;
  font-weight: 800;
}
.grad {
  background: linear-gradient(100deg, #a78bfa, #23d5c0 70%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}
.sub {
  color: var(--muted);
  max-width: 660px;
  margin: 0 auto 34px;
  font-size: 16.5px;
}

.searchbar {
  display: flex;
  align-items: center;
  gap: 8px;
  max-width: 780px;
  margin: 0 auto;
  padding: 8px 8px 8px 16px;
  background: rgba(255, 255, 255, 0.045);
  border: 1px solid var(--stroke);
  border-radius: 16px;
  backdrop-filter: blur(14px);
  transition: border-color .18s, box-shadow .18s;
}
.searchbar:focus-within {
  border-color: rgba(124, 92, 255, .65);
  box-shadow: 0 0 0 4px rgba(124, 92, 255, .14);
}
.search-icon { opacity: .6; font-size: 15px; }
.searchbar input {
  flex: 1;
  min-width: 0;
  border: 0;
  background: transparent;
  color: var(--text);
  font-size: 15.5px;
  padding: 12px 4px;
  outline: none;
}
.searchbar input::placeholder { color: #6f7589; }

button, .primary {
  font: inherit;
  font-weight: 600;
  cursor: pointer;
  border-radius: 12px;
  border: 1px solid transparent;
  padding: 12px 20px;
  transition: transform .12s, filter .18s, background .18s;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  white-space: nowrap;
}
button:active { transform: translateY(1px); }
.primary {
  background: linear-gradient(135deg, var(--accent), #5b8cff);
  color: #fff;
  box-shadow: 0 8px 26px -10px rgba(124, 92, 255, .9);
}
.primary:hover { filter: brightness(1.08); text-decoration: none; }
.primary[disabled] { opacity: .6; cursor: progress; }
.ghost {
  background: rgba(255, 255, 255, .06);
  color: var(--text);
  border-color: var(--stroke);
  padding: 10px 14px;
}
.ghost:hover { background: rgba(255, 255, 255, .12); }

.spinner {
  width: 15px; height: 15px;
  border: 2px solid rgba(255,255,255,.35);
  border-top-color: #fff;
  border-radius: 50%;
  animation: spin .7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }

.chips {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
  margin: 26px auto 0;
  max-width: 780px;
}
.chips span {
  font-size: 13px;
  color: var(--muted);
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid var(--stroke);
  background: rgba(255,255,255,.03);
}

/* ---------- alerts ---------- */
.alert {
  max-width: 780px;
  margin: 18px auto 0;
  padding: 12px 16px;
  border-radius: 12px;
  font-size: 14.5px;
  text-align: left;
}
.alert.error { background: rgba(255,107,107,.1); border: 1px solid rgba(255,107,107,.35); color: #ffc0c0; }
.alert.info { background: rgba(35,213,192,.09); border: 1px solid rgba(35,213,192,.32); color: #a8f0e6; }

/* ---------- cookies ---------- */
.cookies-wrap { max-width: 780px; margin: 20px auto 0; text-align: left; }
.cookies { padding: 0; overflow: hidden; }
.cookies summary {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 15px 20px;
  cursor: pointer;
  list-style: none;
  font-weight: 600;
  font-size: 15px;
}
.cookies summary::-webkit-details-marker { display: none; }
.cookies summary::after { content: "▾"; color: var(--muted); margin-left: 4px; transition: transform .2s; }
.cookies[open] summary::after { transform: rotate(180deg); }
.cookies[open] summary { border-bottom: 1px solid var(--stroke); }
.cookie-state {
  margin-left: auto;
  font-size: 12px;
  font-weight: 500;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--stroke);
  color: var(--muted);
}
.cookie-state.ok { color: #a8f0e6; border-color: rgba(35,213,192,.45); background: rgba(35,213,192,.1); }
.cookie-state.missing { color: #ffc0c0; border-color: rgba(255,107,107,.4); background: rgba(255,107,107,.08); }
.cookie-help { font-size: 13.5px; color: var(--muted); margin: 14px 20px 0; }
.cookie-help code { background: rgba(255,255,255,.08); padding: 1px 5px; border-radius: 5px; }
#cookie-input {
  display: block;
  width: calc(100% - 40px);
  margin: 12px 20px 0;
  min-height: 110px;
  background: rgba(0,0,0,.35);
  color: var(--text);
  border: 1px solid var(--stroke);
  border-radius: 12px;
  padding: 12px;
  font: 12.5px/1.5 ui-monospace, "SF Mono", Menlo, monospace;
  resize: vertical;
}
#cookie-input:focus { outline: none; border-color: rgba(124,92,255,.6); }
.cookie-actions { display: flex; flex-wrap: wrap; gap: 10px; padding: 14px 20px 18px; }
.file-label { cursor: pointer; }
.cookie-msg { margin: 0 20px 16px; font-size: 13.5px; color: var(--muted); }
.cookie-msg.err { color: #ffc0c0; }
.cookie-msg.ok { color: #a8f0e6; }

/* ---------- cards ---------- */
.card {
  background: var(--card);
  border: 1px solid var(--stroke);
  border-radius: var(--radius);
  backdrop-filter: blur(16px);
  padding: 20px;
}
.result {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 18px;
  margin-top: 40px;
  animation: rise .35s ease-out;
}
@keyframes rise { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: none; } }

.media { display: flex; gap: 20px; align-items: flex-start; }
.thumb-wrap {
  position: relative;
  flex: 0 0 240px;
  border-radius: 12px;
  overflow: hidden;
  background: #14161f;
  aspect-ratio: 16 / 9;
}
.thumb-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
.duration {
  position: absolute;
  right: 8px; bottom: 8px;
  background: rgba(0,0,0,.78);
  font-size: 12px;
  padding: 2px 7px;
  border-radius: 6px;
  font-variant-numeric: tabular-nums;
}
.meta { min-width: 0; }
.site {
  display: inline-block;
  font-size: 11.5px;
  text-transform: uppercase;
  letter-spacing: .08em;
  color: var(--accent-2);
  border: 1px solid rgba(35,213,192,.35);
  background: rgba(35,213,192,.08);
  padding: 3px 9px;
  border-radius: 999px;
  margin-bottom: 10px;
}
.meta h2 {
  font-size: 20px;
  line-height: 1.3;
  margin: 0 0 6px;
  letter-spacing: -.3px;
  overflow-wrap: anywhere;
}
.uploader { color: var(--muted); margin: 0; font-size: 14px; }
.desc { color: var(--muted); font-size: 13.5px; margin: 12px 0 0; max-height: 4.6em; overflow: hidden; }

.options h3 { font-size: 15px; margin: 0 0 12px; font-weight: 600; letter-spacing: -.1px; }
.options h3 small { color: var(--muted); font-weight: 400; }
.mt { margin-top: 26px !important; }

.quality-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: 10px;
}
.qbtn {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  padding: 12px 14px;
  background: rgba(255,255,255,.045);
  border: 1px solid var(--stroke);
  border-radius: 13px;
  color: var(--text);
  text-align: left;
  font-weight: 500;
}
.qbtn:hover { border-color: rgba(124,92,255,.6); background: rgba(124,92,255,.12); }
.qbtn .q-top { font-size: 15.5px; font-weight: 700; }
.qbtn .q-sub { font-size: 12px; color: var(--muted); }
.qbtn.audio .q-top { color: var(--accent-2); }
.qbtn[disabled] { opacity: .45; cursor: not-allowed; }
.tag-hd {
  font-size: 10px;
  letter-spacing: .06em;
  padding: 1px 6px;
  border-radius: 5px;
  background: linear-gradient(135deg, var(--accent), var(--accent-2));
  color: #06070c;
  font-weight: 800;
  margin-left: 6px;
  vertical-align: middle;
}

/* ---------- raw formats ---------- */
.advanced { margin-top: 26px; }
.advanced summary {
  cursor: pointer;
  font-size: 14px;
  color: var(--muted);
  padding: 8px 0;
  list-style: none;
}
.advanced summary::before { content: "▸ "; }
.advanced[open] summary::before { content: "▾ "; }
.advanced summary:hover { color: var(--text); }
.table-wrap { overflow-x: auto; margin-top: 8px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid rgba(255,255,255,.06); white-space: nowrap; }
th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .05em; }
td.code { font-family: ui-monospace, "SF Mono", Menlo, monospace; color: #b9c0d4; }
td button { padding: 6px 12px; font-size: 12.5px; border-radius: 8px; }

/* ---------- progress ---------- */
.progress-card { margin-top: 22px; }
.progress-head {
  display: flex;
  justify-content: space-between;
  font-size: 14.5px;
  margin-bottom: 12px;
  gap: 12px;
}
#progress-status { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
#progress-percent { font-variant-numeric: tabular-nums; color: var(--accent-2); font-weight: 700; }
.bar {
  height: 9px;
  border-radius: 999px;
  background: rgba(255,255,255,.08);
  overflow: hidden;
}
.bar-fill {
  height: 100%;
  width: 0%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent), var(--accent-2));
  transition: width .3s ease;
  position: relative;
}
.bar-fill.busy { animation: pulse 1.4s ease-in-out infinite; }
@keyframes pulse { 0%,100% { opacity: .55; } 50% { opacity: 1; } }
.progress-meta {
  display: flex;
  gap: 18px;
  margin-top: 10px;
  font-size: 13px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  flex-wrap: wrap;
}
.progress-actions { display: flex; gap: 10px; margin-top: 18px; flex-wrap: wrap; }

/* ---------- how / faq ---------- */
.how, .faq { margin-top: 84px; }
.how h2, .faq h2 {
  font-size: clamp(22px, 3vw, 30px);
  letter-spacing: -.6px;
  margin: 0 0 24px;
}
.steps {
  list-style: none;
  padding: 0;
  margin: 0;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 16px;
}
.steps li {
  background: var(--card);
  border: 1px solid var(--stroke);
  border-radius: var(--radius);
  padding: 22px;
}
.steps .num {
  display: grid;
  place-items: center;
  width: 30px; height: 30px;
  border-radius: 9px;
  background: rgba(124,92,255,.18);
  border: 1px solid rgba(124,92,255,.4);
  color: #c3b5ff;
  font-weight: 700;
  font-size: 14px;
  margin-bottom: 14px;
}
.steps h4 { margin: 0 0 6px; font-size: 16px; }
.steps p { margin: 0; color: var(--muted); font-size: 14.5px; }

.faq details {
  border: 1px solid var(--stroke);
  border-radius: 14px;
  padding: 16px 18px;
  background: rgba(255,255,255,.025);
  margin-bottom: 10px;
}
.faq summary { cursor: pointer; font-weight: 600; font-size: 15px; }
.faq p { color: var(--muted); margin: 12px 0 0; font-size: 14.5px; }
.faq code {
  background: rgba(255,255,255,.08);
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 13px;
}

/* ---------- footer ---------- */
footer {
  position: relative;
  z-index: 2;
  border-top: 1px solid var(--stroke);
  padding: 26px 24px 40px;
  text-align: center;
  color: var(--muted);
  font-size: 13.5px;
}
footer p { margin: 0 0 8px; }
.stamp { font-size: 12px; opacity: .55; font-variant-numeric: tabular-nums; }

/* ---------- mobile ---------- */
@media (max-width: 720px) {
  .topnav a { display: none; }
  .hero { padding-top: 26px; }
  .searchbar { flex-wrap: wrap; padding: 12px; gap: 10px; }
  .searchbar input { flex: 1 1 100%; padding: 6px 2px; }
  .searchbar .primary { flex: 1 1 100%; }
  #paste-btn { flex: 0 0 auto; }
  .media { flex-direction: column; }
  .thumb-wrap { flex: none; width: 100%; }
  .result { margin-top: 28px; }
  .quality-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .how, .faq { margin-top: 56px; }
  .cookies summary { font-size: 14.5px; gap: 8px; }
  .cookie-state { font-size: 11px; padding: 2px 8px; }
  .cookies-wrap { margin-top: 16px; }
  .cookie-actions button, .cookie-actions .file-label { flex: 1 1 auto; }
}

</style>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>⬇️</text></svg>">
</head>
<body>
<div class="glow glow-a"></div>
<div class="glow glow-b"></div>

<header class="topbar">
  <a class="brand" href="/">
    <span class="brand-mark">↓</span>
    <span class="brand-text">Vidéo<b>Grab</b></span>
  </a>
  <nav class="topnav">
    <a href="#how">Comment ça marche</a>
    <a href="#faq">FAQ</a>
    <span class="badge" id="ffmpeg-badge" hidden>ffmpeg manquant</span>
  </nav>
</header>

<main>
  <section class="hero">
    <h1>Colle un lien.<br><span class="grad">On s'occupe de tout.</span></h1>
    <p class="sub">YouTube, TikTok, Instagram, X, Facebook, Vimeo, Dailymotion, Twitch, Reddit, SoundCloud… plus de 1800 plateformes. Toutes les qualités disponibles, jusqu'à la 4K.</p>

    <form class="searchbar" id="form" autocomplete="off">
      <span class="search-icon" aria-hidden="true">🔗</span>
      <input id="url" type="text" inputmode="url" spellcheck="false"
             placeholder="https://www.youtube.com/watch?v=…"
             aria-label="Lien de la vidéo" required>
      <button type="button" class="ghost" id="paste-btn" title="Coller depuis le presse-papiers">Coller</button>
      <button type="submit" class="primary" id="analyze-btn">
        <span class="btn-label">Analyser</span>
        <span class="spinner" hidden></span>
      </button>
    </form>

    <div class="chips" aria-label="Plateformes prises en charge">
      <span>YouTube</span><span>TikTok</span><span>Instagram</span><span>X / Twitter</span>
      <span>Facebook</span><span>Vimeo</span><span>Dailymotion</span><span>Twitch</span>
      <span>Reddit</span><span>SoundCloud</span><span>+ 1800 autres</span>
    </div>

    <div class="alert error" id="error" hidden></div>
    <div class="alert info" id="notice" hidden></div>
  </section>

  <section class="cookies-wrap">
    <details class="card cookies" id="cookies-card">
      <summary>
        <span>Cookies YouTube</span>
        <span class="cookie-state" id="cookie-state">—</span>
      </summary>
      <p class="cookie-help">
        Si YouTube répond « Sign in to confirm you're not a bot », ce n'est pas le script qui bloque :
        YouTube demande une session vérifiée. Connecte-toi à YouTube dans ton navigateur, exporte les
        cookies avec l'extension « Get cookies.txt LOCALLY », puis colle le contenu du fichier ici
        (ou importe le fichier). Il reste sur ce serveur, n'est jamais renvoyé au navigateur, et sert
        à chaque téléchargement.
      </p>
      <textarea id="cookie-input" spellcheck="false"
        placeholder="# Netscape HTTP Cookie File&#10;.youtube.com&#9;TRUE&#9;/&#9;TRUE&#9;1790000000&#9;SID&#9;..."></textarea>
      <div class="cookie-actions">
        <button type="button" class="primary" id="cookie-save">Enregistrer les cookies</button>
        <label class="ghost file-label">Importer un fichier<input type="file" id="cookie-file" accept=".txt,text/plain" hidden></label>
        <button type="button" class="ghost" id="cookie-delete">Supprimer</button>
      </div>
      <p class="cookie-msg" id="cookie-msg" hidden></p>
    </details>
  </section>

  <section class="result" id="result" hidden>
    <div class="card media">
      <div class="thumb-wrap">
        <img id="thumb" alt="" loading="lazy">
        <span class="duration" id="duration" hidden></span>
      </div>
      <div class="meta">
        <span class="site" id="site">web</span>
        <h2 id="title">Titre</h2>
        <p class="uploader" id="uploader"></p>
        <p class="desc" id="desc" hidden></p>
      </div>
    </div>

    <div class="card options">
      <h3>Qualité vidéo <small>(MP4)</small></h3>
      <div class="quality-grid" id="video-qualities"></div>

      <h3 class="mt">Audio seulement <small>(MP3)</small></h3>
      <div class="quality-grid" id="audio-qualities"></div>

      <details class="advanced">
        <summary>Voir tous les formats bruts</summary>
        <div class="table-wrap">
          <table id="raw-table">
            <thead>
              <tr><th>Format</th><th>Ext.</th><th>Résolution</th><th>Taille</th><th>Codecs</th><th></th></tr>
            </thead>
            <tbody></tbody>
          </table>
        </div>
      </details>
    </div>
  </section>

  <section class="card progress-card" id="progress-card" hidden>
    <div class="progress-head">
      <span id="progress-status">Préparation…</span>
      <span id="progress-percent">0 %</span>
    </div>
    <div class="bar"><div class="bar-fill" id="bar-fill"></div></div>
    <div class="progress-meta">
      <span id="progress-size"></span>
      <span id="progress-speed"></span>
      <span id="progress-eta"></span>
    </div>
    <div class="progress-actions" id="progress-actions" hidden>
      <a class="primary" id="save-link" href="#" download>Enregistrer le fichier</a>
      <button type="button" class="ghost" id="new-btn">Nouveau lien</button>
    </div>
    <div class="alert error" id="progress-error" hidden></div>
  </section>

  <section class="how" id="how">
    <h2>Trois étapes, c'est tout</h2>
    <ol class="steps">
      <li><span class="num">1</span><h4>Colle le lien</h4><p>Copie l'adresse de la vidéo depuis l'application ou le site, puis colle-la dans le champ.</p></li>
      <li><span class="num">2</span><h4>Choisis la qualité</h4><p>VidéoGrab liste toutes les pistes réellement disponibles : 360p, 720p, 1080p, 1440p, 4K, ou MP3.</p></li>
      <li><span class="num">3</span><h4>Télécharge</h4><p>Le serveur récupère les flux, les fusionne avec ffmpeg et te livre un fichier prêt à l'emploi.</p></li>
    </ol>
  </section>

  <section class="faq" id="faq">
    <h2>Questions fréquentes</h2>
    <details><summary>Pourquoi ai-je besoin d'un serveur et pas juste d'une page HTML ?</summary>
      <p>Un navigateur ne peut pas lire les flux vidéo d'un autre site (blocage CORS) ni déchiffrer les flux chiffrés. Le téléchargement doit donc se faire côté serveur : c'est le rôle de ce petit backend Python.</p></details>
    <details><summary>La qualité 4K n'apparaît pas, est-ce normal ?</summary>
      <p>La liste ne montre que ce que la plateforme propose réellement. Si la source plafonne à 720p, aucune magie ne créera du 4K. Certaines plateformes exigent aussi une connexion : ajoute un fichier <code>cookies.txt</code> (voir le README).</p></details>
    <details><summary>Le téléchargement échoue avec « sign in to confirm you're not a bot »</summary>
      <p>YouTube demande une session vérifiée : ce n'est pas le script qui bloque, c'est l'IP du serveur qui est signalée. Ouvre le panneau <strong>Cookies YouTube</strong> en haut de page, colle le contenu d'un <code>cookies.txt</code> exporté depuis ton navigateur (extension « Get cookies.txt LOCALLY », après connexion à YouTube), enregistre, puis relance. Le script réessaie aussi automatiquement d'autres clients YouTube. Un PO token ne sert à rien si l'IP elle-même est bloquée : dans ce cas, utilise les cookies d'un compte jetable ou un proxy résidentiel.</p></details>
    <details><summary>Est-ce légal ?</summary>
      <p>L'outil est technique. Télécharger une vidéo protégée par le droit d'auteur sans autorisation, ou contre les conditions d'utilisation d'une plateforme, peut être illégal dans ton pays. Utilise-le pour tes propres contenus, des contenus libres de droits, ou ce que tu as le droit de conserver.</p></details>
  </section>
</main>

<footer>
  <p>VidéoGrab — propulsé par <a href="https://github.com/yt-dlp/yt-dlp" target="_blank" rel="noopener">yt-dlp</a> et ffmpeg. Respecte le droit d'auteur et les conditions des plateformes.</p>
  <p class="stamp">build <span id="build-stamp">—</span></p>
</footer>

<script>
/* VidéoGrab — interface client */
(() => {
  const $ = (id) => document.getElementById(id);
  const state = { url: "", info: null, poll: null, job: null, serverless: false };

  const errorBox = $("error");
  const noticeBox = $("notice");
  const result = $("result");
  const progressCard = $("progress-card");

  const HEIGHT_LABEL = {
    4320: "8K", 2160: "4K", 1440: "2K", 1080: "Full HD", 720: "HD",
    480: "SD", 360: "SD", 240: "Basse", 144: "Très basse",
  };

  function show(el, msg) {
    if (!msg) { el.hidden = true; el.textContent = ""; return; }
    el.hidden = false;
    el.textContent = msg;
  }

  function humanDuration(sec) {
    if (!sec && sec !== 0) return "";
    const s = Math.round(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
  }

  function fmtEta(sec) {
    if (sec === null || sec === undefined) return "";
    if (sec < 60) return `reste ${Math.max(1, Math.round(sec))} s`;
    const m = Math.floor(sec / 60), s = Math.round(sec % 60);
    return `reste ${m} min ${s} s`;
  }

  async function api(path, options) {
    const res = await fetch(path, options);
    let data = null;
    try { data = await res.json(); } catch (_) { /* réponse non JSON */ }
    if (!res.ok) {
      const msg = (data && (data.detail || data.error)) || `Erreur ${res.status}`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    return data;
  }

  /* ---------------- santé / build ---------------- */
  async function boot() {
    try {
      const h = await api("/api/health");
      $("build-stamp").textContent = `${h.build} · yt-dlp ${h.ytdlp}`;
      if (!h.ffmpeg) {
        const badge = $("ffmpeg-badge");
        badge.hidden = false;
        badge.title = "ffmpeg est absent : la fusion vidéo+audio et le MP3 échoueront.";
      }
      renderCookies(h.cookies);
      state.serverless = !!h.serverless;
      if (state.serverless) adaptServerlessUi(h);
    } catch (_) {
      $("build-stamp").textContent = "hors ligne";
    }
    bindCookies();
  }

  /* ---------------- mode serverless (Vercel) ---------------- */
  function adaptServerlessUi(health) {
    const card = $("cookies-card");
    const help = card && card.querySelector(".cookie-help");
    if (help) {
      help.innerHTML =
        "Sur Vercel le disque n'est pas persistant : le fichier de cookies ne peut pas être stocké. " +
        "Définis plutôt la variable d'environnement <code>VIDEODL_COOKIES_TXT</code> " +
        "(contenu complet du cookies.txt) ou <code>VIDEODL_COOKIES_B64</code> dans les réglages du projet, puis redéploie.";
    }
    $("cookie-input").hidden = true;
    const actions = card && card.querySelector(".cookie-actions");
    if (actions) actions.hidden = true;
    const limit = health && health.max_file_mb ? `${health.max_file_mb} Mo` : "—";
    const note = document.createElement("p");
    note.className = "cookie-msg";
    note.textContent =
      `Hébergement serverless : chaque téléchargement se fait en une seule requête, sans barre de ` +
      `progression fine. Fichiers limités à ${limit}.`;
    card.appendChild(note);
  }

  async function streamDownload(payload) {
    if (!state.url) return;
    stopPolling();
    progressCard.hidden = false;
    $("progress-actions").hidden = true;
    show($("progress-error"), null);
    $("progress-status").textContent = "Téléchargement en cours sur le serveur…";
    $("progress-percent").textContent = "…";
    $("bar-fill").style.width = "8%";
    $("bar-fill").classList.add("busy");
    $("progress-size").textContent = "";
    $("progress-speed").textContent = "";
    $("progress-eta").textContent = "";
    progressCard.scrollIntoView({ behavior: "smooth", block: "center" });

    const started = Date.now();
    try {
      const res = await fetch("/api/fetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: state.url, ...payload }),
      });
      if (!res.ok) {
        let msg = `Erreur ${res.status}`;
        try { const data = await res.json(); msg = data.detail || msg; } catch (_) { /* pas de JSON */ }
        throw new Error(msg);
      }

      const total = Number(res.headers.get("Content-Length") || 0);
      const encoded = res.headers.get("X-Filename") || "";
      let filename = "video";
      if (encoded) { try { filename = decodeURIComponent(encoded); } catch (_) { filename = "video"; } }

      const reader = res.body.getReader();
      const parts = [];
      let received = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        parts.push(value);
        received += value.length;
        const seconds = (Date.now() - started) / 1000;
        if (total) {
          const pct = Math.min(100, (received / total) * 100);
          $("bar-fill").style.width = `${Math.max(4, pct)}%`;
          $("progress-percent").textContent = `${pct.toFixed(0)} %`;
          $("progress-size").textContent =
            `${(received / 1048576).toFixed(1)} / ${(total / 1048576).toFixed(1)} Mo`;
        } else {
          $("progress-size").textContent = `${(received / 1048576).toFixed(1)} Mo reçus`;
        }
        if (seconds > 1) {
          $("progress-speed").textContent = `${(received / 1048576 / seconds).toFixed(1)} Mo/s`;
        }
      }

      const blob = new Blob(parts, { type: "application/octet-stream" });
      const link = document.createElement("a");
      const objectUrl = URL.createObjectURL(blob);
      link.href = objectUrl;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 60000);

      $("bar-fill").classList.remove("busy");
      $("bar-fill").style.width = "100%";
      $("progress-percent").textContent = "100 %";
      $("progress-status").textContent = `Terminé — ${filename}`;
      $("progress-speed").textContent = "";
      $("progress-size").textContent = `${(received / 1048576).toFixed(1)} Mo`;
    } catch (err) {
      fail(err.message);
    }
  }

  /* ---------------- cookies ---------------- */
  function renderCookies(status) {
    const el = $("cookie-state");
    if (!el) return;
    el.classList.remove("ok", "missing");
    if (!status || !status.usable) {
      el.textContent = "absents";
      el.classList.add("missing");
      return;
    }
    el.classList.add("ok");
    if (status.source === "env") {
      el.textContent = "variable d'env.";
      return;
    }
    if (status.source === "browser") {
      el.textContent = `navigateur : ${status.browser}`;
      return;
    }
    const when = status.updated ? new Date(status.updated * 1000).toLocaleString("fr-FR") : "";
    el.textContent = `actifs${when ? " · " + when : ""}`;
  }

  function cookieMsg(text, kind) {
    const el = $("cookie-msg");
    el.textContent = text;
    el.className = "cookie-msg" + (kind ? " " + kind : "");
    el.hidden = !text;
  }

  function bindCookies() {
    const save = $("cookie-save");
    if (!save || save.dataset.bound) return;
    save.dataset.bound = "1";

    save.addEventListener("click", async () => {
      const content = $("cookie-input").value.trim();
      if (!content) { cookieMsg("Le champ est vide : colle d'abord le contenu de cookies.txt.", "err"); return; }
      save.disabled = true;
      try {
        const status = await api("/api/cookies", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content }),
        });
        renderCookies(status);
        $("cookie-input").value = "";
        cookieMsg("Cookies enregistrés. Relance l'analyse du lien.", "ok");
        /* relance directement si un lien est déjà saisi */
        const pending = $("url").value.trim();
        if (pending) await analyze(pending);
      } catch (err) {
        cookieMsg(err.message, "err");
      } finally {
        save.disabled = false;
      }
    });

    $("cookie-delete").addEventListener("click", async () => {
      try {
        renderCookies(await api("/api/cookies", { method: "DELETE" }));
        cookieMsg("Cookies supprimés.", "ok");
      } catch (err) {
        cookieMsg(err.message, "err");
      }
    });

    $("cookie-file").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      try {
        $("cookie-input").value = await file.text();
        cookieMsg(`Fichier « ${file.name} » chargé : clique sur « Enregistrer les cookies ».`, "ok");
      } catch (err) {
        cookieMsg(`Lecture impossible : ${err.message}`, "err");
      }
    });
  }

  function maybeOpenCookies(message) {
    if (!/cookie|session v[ée]rifi[ée]e|not a bot|bot/i.test(message || "")) return;
    const card = $("cookies-card");
    if (card) card.open = true;
  }

  /* ---------------- analyse ---------------- */
  $("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("url").value.trim();
    if (!url) return;
    await analyze(url);
  });

  async function analyze(url) {
    show(errorBox, null);
    show(noticeBox, null);
    result.hidden = true;
    progressCard.hidden = true;
    stopPolling();

    const btn = $("analyze-btn");
    btn.disabled = true;
    btn.querySelector(".btn-label").textContent = "Analyse…";
    btn.querySelector(".spinner").hidden = false;

    try {
      const info = await api("/api/info", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      state.url = info.webpage_url || url;
      state.info = info;
      render(info);
      result.hidden = false;
      result.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      show(errorBox, err.message);
      maybeOpenCookies(err.message);
    } finally {
      btn.disabled = false;
      btn.querySelector(".btn-label").textContent = "Analyser";
      btn.querySelector(".spinner").hidden = true;
    }
  }

  /* ---------------- rendu du résultat ---------------- */
  function render(info) {
    $("title").textContent = info.title;
    $("site").textContent = info.site || "web";
    $("uploader").textContent = info.uploader ? `par ${info.uploader}` : "";
    $("desc").textContent = info.description || "";
    $("desc").hidden = !info.description;

    const thumb = $("thumb");
    if (info.thumbnail) { thumb.src = info.thumbnail; thumb.alt = info.title; thumb.hidden = false; }
    else { thumb.removeAttribute("src"); thumb.hidden = true; }

    const dur = $("duration");
    if (info.duration) { dur.textContent = humanDuration(info.duration); dur.hidden = false; }
    else dur.hidden = true;

    if (info.notice) show(noticeBox, info.notice);

    /* qualités vidéo */
    const vq = $("video-qualities");
    vq.innerHTML = "";
    if (!info.heights || !info.heights.length) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "qbtn";
      b.innerHTML = `<span class="q-top">Meilleure qualité</span>
                     <span class="q-sub">le fichier tel que fourni</span>`;
      b.addEventListener("click", () => startDownload({ kind: "video", height: 0 }));
      vq.appendChild(b);
    } else {
      info.heights.forEach((h, i) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "qbtn";
        const label = HEIGHT_LABEL[h] ? `${h}p` : `${h}p`;
        const tag = h >= 1080 ? `<span class="tag-hd">${h >= 2160 ? "4K" : "HD"}</span>` : "";
        b.innerHTML = `<span class="q-top">${label}${tag}</span>
                       <span class="q-sub">MP4 · ${HEIGHT_LABEL[h] || "vidéo"}${i === 0 ? " · meilleure" : ""}</span>`;
        b.addEventListener("click", () => startDownload({ kind: "video", height: h }));
        vq.appendChild(b);
      });
    }

    /* audio */
    const aq = $("audio-qualities");
    aq.innerHTML = "";
    [320, 192, 128].forEach((br) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "qbtn audio";
      b.innerHTML = `<span class="q-top">MP3 ${br}</span><span class="q-sub">audio · ${br} kbit/s</span>`;
      b.addEventListener("click", () => startDownload({ kind: "audio", bitrate: br }));
      aq.appendChild(b);
    });

    /* formats bruts */
    const tbody = $("raw-table").querySelector("tbody");
    tbody.innerHTML = "";
    (info.formats || []).forEach((f) => {
      const tr = document.createElement("tr");
      const res = f.height ? `${f.height}p${f.fps ? " " + f.fps + "fps" : ""}` : "—";
      const codecs = [f.vcodec ? `v:${String(f.vcodec).split(".")[0]}` : null,
                      f.acodec ? `a:${String(f.acodec).split(".")[0]}` : null].filter(Boolean).join(" ");
      tr.innerHTML = `
        <td class="code">${escapeHtml(f.format_id)}</td>
        <td>${escapeHtml(f.ext)}</td>
        <td>${res}</td>
        <td>${escapeHtml(f.size || "—")}</td>
        <td class="code">${escapeHtml(codecs || "—")}</td>
        <td></td>`;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "ghost";
      btn.textContent = "Prendre";
      btn.addEventListener("click", () => startDownload({ kind: "raw", format_id: f.format_id }));
      tr.lastElementChild.appendChild(btn);
      tbody.appendChild(tr);
    });
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  /* ---------------- téléchargement ---------------- */
  async function startDownload(payload) {
    if (!state.url) return;
    if (state.serverless) { await streamDownload(payload); return; }
    stopPolling();
    progressCard.hidden = false;
    $("progress-actions").hidden = true;
    show($("progress-error"), null);
    $("progress-status").textContent = "Création de la tâche…";
    $("progress-percent").textContent = "0 %";
    $("bar-fill").style.width = "2%";
    $("bar-fill").classList.add("busy");
    $("progress-size").textContent = "";
    $("progress-speed").textContent = "";
    $("progress-eta").textContent = "";
    progressCard.scrollIntoView({ behavior: "smooth", block: "center" });

    try {
      const res = await api("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: state.url, ...payload }),
      });
      state.job = res.job_id;
      pollJob(res.job_id);
    } catch (err) {
      fail(err.message);
    }
  }

  function pollJob(jobId) {
    const tick = async () => {
      try {
        const job = await api(`/api/job/${jobId}`);
        update(job);
        if (job.status === "done") { finish(job); return; }
        if (job.status === "error") { fail(job.error || "Le téléchargement a échoué."); return; }
        state.poll = setTimeout(tick, 700);
      } catch (err) {
        fail(err.message);
      }
    };
    tick();
  }

  function update(job) {
    const pct = Math.max(0, Math.min(100, job.percent || 0));
    $("bar-fill").style.width = `${Math.max(2, pct)}%`;
    $("progress-percent").textContent = `${pct.toFixed(pct < 10 ? 1 : 0)} %`;
    const labels = {
      queued: "En file d'attente…",
      downloading: "Téléchargement des flux…",
      processing: "Fusion et conversion (ffmpeg)…",
      done: "Terminé",
      error: "Erreur",
    };
    $("progress-status").textContent = job.title
      ? `${labels[job.status] || job.status} — ${job.title}`
      : (labels[job.status] || job.status);
    $("progress-size").textContent = job.total ? `${job.downloaded || "0 o"} / ${job.total}` : "";
    $("progress-speed").textContent = job.speed || "";
    $("progress-eta").textContent = fmtEta(job.eta);
    if (job.status === "processing" || job.status === "queued") {
      $("bar-fill").classList.add("busy");
    } else {
      $("bar-fill").classList.remove("busy");
    }
  }

  function finish(job) {
    stopPolling();
    $("bar-fill").classList.remove("busy");
    $("bar-fill").style.width = "100%";
    $("progress-percent").textContent = "100 %";
    $("progress-status").textContent = `Terminé — ${job.filename || "fichier"}`;
    $("progress-size").textContent = job.filesize || "";
    $("progress-speed").textContent = "";
    $("progress-eta").textContent = "";
    const link = $("save-link");
    link.href = job.download_url;
    link.setAttribute("download", job.filename || "");
    $("progress-actions").hidden = false;
    /* déclenche l'enregistrement automatiquement */
    const a = document.createElement("a");
    a.href = job.download_url;
    a.download = job.filename || "";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function fail(message) {
    stopPolling();
    $("bar-fill").classList.remove("busy");
    $("progress-status").textContent = "Échec";
    show($("progress-error"), message);
    maybeOpenCookies(message);
  }

  function stopPolling() {
    if (state.poll) { clearTimeout(state.poll); state.poll = null; }
  }

  /* ---------------- boutons annexes ---------------- */
  $("paste-btn").addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        $("url").value = text.trim();
        await analyze(text.trim());
      }
    } catch (_) {
      show(errorBox, "Le navigateur a refusé l'accès au presse-papiers : colle le lien avec Ctrl+V.");
      $("url").focus();
    }
  });

  $("new-btn").addEventListener("click", () => {
    stopPolling();
    $("url").value = "";
    progressCard.hidden = true;
    result.hidden = true;
    show(errorBox, null);
    show(noticeBox, null);
    $("url").focus();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  boot();
})();

</script>
</body>
</html>
"""


if __name__ == "__main__":
    if "--update" in sys.argv or "--update-ytdlp" in sys.argv:
        print("→ Mise à jour de yt-dlp (les plateformes changent souvent)…")
        ok, error = _pip_try(["-U", "yt-dlp"])
        print("   ✓ yt-dlp à jour" if ok else f"   ✗ échec : {error[:200]}")
        raise SystemExit(0 if ok else 1)

    if "--deps-only" in sys.argv or "--install" in sys.argv:
        print(f"VidéoGrab {BUILD} — dépendances prêtes.")
        from importlib.metadata import PackageNotFoundError
        from importlib.metadata import version as _pkg_version

        def _ver(name: str) -> str:
            try:
                return _pkg_version(name)
            except PackageNotFoundError:
                return "?"

        print(f"flask {_ver('flask')} | yt-dlp {_ver('yt-dlp')}")
        print(f"ffmpeg : {FFMPEG or 'ABSENT'}")
        raise SystemExit(0)

    print(f"VidéoGrab {BUILD} — http://localhost:{PORT}")
    print(f"ffmpeg : {FFMPEG or 'ABSENT (fusion vidéo+audio et MP3 indisponibles)'}")
    print(f"yt-dlp : {getattr(yt_dlp.version, '__version__', '?')}")
    app.run(host="0.0.0.0", port=PORT, threaded=True, debug=False)
