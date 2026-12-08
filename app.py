import base64
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from flask import Flask, Response, redirect, request, send_from_directory

app = Flask(__name__)

BUILD_DIR = Path("/tmp/fdroid_build")
REPO_DIR = BUILD_DIR / "repo"
APK_CACHE_DIR = BUILD_DIR / "apks"

DRIVE_FOLDER_URL = os.environ.get(
    "DRIVE_FOLDER_URL",
    "https://drive.google.com/drive/folders/1C-SXbNAw43ydZ67Dn8t6RJRtFzL9GX3K?usp=drive_link",
)
KEYSTORE_B64 = os.environ.get("FDROID_KEYSTORE_B64", "").strip()
KEYSTORE_PASS = os.environ.get("FDROID_KEYSTORE_PASS", "fdroid-repo-pass").strip()
KEY_PASS = os.environ.get("FDROID_KEY_PASS", "").strip() or KEYSTORE_PASS
KEY_ALIAS = os.environ.get("FDROID_KEY_ALIAS", "fdroid-repo-key").strip()

BUILD_LOCK = threading.Lock()
LAST_BUILD_TIME = 0.0
LAST_ENTRIES: list[dict] = []
LAST_ERROR: str | None = None

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def extract_folder_id(value: str) -> str:
    m = re.search(r"/folders/([a-zA-Z0-9_-]+)", value.strip())
    if m:
        return m.group(1)
    raise ValueError("ID de dossier Google Drive introuvable.")


def fetch_drive_apks(folder_id: str) -> list[dict]:
    url = f"https://drive.google.com/drive/folders/{folder_id}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw_html = resp.read().decode("utf-8", errors="ignore")

    text = (
        raw_html.replace("\\u0022", '"')
        .replace("\\u0027", "'")
        .replace('\\"', '"')
        .replace("\\/", "/")
    )

    found: dict[str, str] = {}

    patterns = [
        r'"([a-zA-Z0-9_-]{20,50})"\s*,\s*"([^"\r\n]+\.apk)"',
        r'"([^"\r\n]+\.apk)"\s*,\s*"([a-zA-Z0-9_-]{20,50})"',
        r'"([^"\r\n]+\.apk)".{0,240}?"([a-zA-Z0-9_-]{20,50})"',
    ]

    for idx, pat in enumerate(patterns):
        for match in re.finditer(pat, text, re.IGNORECASE):
            if idx == 0:
                file_id, filename = match.group(1), match.group(2)
            else:
                filename, file_id = match.group(1), match.group(2)
            clean_name = html_lib.unescape(filename).strip()
            if file_id != folder_id and clean_name.lower().endswith(".apk"):
                found[file_id] = clean_name
        if found:
            break

    print(
        f"[DriveScan] html_len={len(text)}, apks={len(found)}, names={list(found.values())}",
        flush=True,
    )
    return [{"id": fid, "filename": fname} for fid, fname in found.items()]


def to_direct_url(file_id: str) -> str:
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"


def download_apk(file_id: str, dest: Path) -> None:
    url = to_direct_url(file_id)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Render F-Droid Repo)"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        content = resp.read()

    # Si Google Drive renvoie une page HTML de confirmation, tente d'extraire le lien/jeton de confirmation
    if not content.startswith(b"PK"):
        page = content.decode("utf-8", errors="ignore")
        action_match = re.search(r'action="(https://[^"]+)"', page)
        confirm_match = re.search(r'name="confirm"\s+value="([^"]+)"', page)
        uuid_match = re.search(r'name="uuid"\s+value="([^"]+)"', page)
        if action_match:
            params = {"id": file_id, "export": "download"}
            if confirm_match:
                params["confirm"] = confirm_match.group(1)
            if uuid_match:
                params["uuid"] = uuid_match.group(1)
            confirm_url = f"{html_lib.unescape(action_match.group(1))}?{urllib.parse.urlencode(params)}"
            req2 = urllib.request.Request(confirm_url, headers={"User-Agent": "Mozilla/5.0 (Render F-Droid Repo)"})
            with urllib.request.urlopen(req2, timeout=180) as resp2:
                content = resp2.read()

    dest.write_bytes(content)
    if not zipfile.is_zipfile(dest):
        raise RuntimeError(
            f"Réponse invalide pour le fichier Drive ({file_id}) : vérifie le partage public en lecture."
        )


def parse_apk(apk_path: Path) -> dict:
    proc = subprocess.run(
        ["aapt2", "dump", "badging", str(apk_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    out = proc.stdout
    pkg_match = re.search(
        r"package:\s+name='([^']+)'\s+versionCode='([^']+)'\s+versionName='([^']+)'",
        out,
    )
    if not pkg_match:
        raise RuntimeError(f"Métadonnées introuvables pour {apk_path.name}")

    label_match = re.search(r"application-label:'([^']*)'", out)
    icon_match = re.search(
        r"application-icon-\d+:'([^']*)'|application:\s+label='[^']*'\s+icon='([^']*)'",
        out,
    )
    icon_rel = (icon_match.group(1) or icon_match.group(2)) if icon_match else None

    return {
        "package_name": pkg_match.group(1),
        "version_code": int(pkg_match.group(2)),
        "version_name": pkg_match.group(3),
        "app_label": label_match.group(1) if label_match else pkg_match.group(1),
        "icon_rel": icon_rel,
    }


def extract_icon(apk_path: Path, icon_rel: str | None, out_icon: Path) -> None:
    if not icon_rel:
        return
    with zipfile.ZipFile(apk_path, "r") as zf:
        if icon_rel in zf.namelist():
            data = zf.read(icon_rel)
            if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"RIFF":
                out_icon.write_bytes(data)


def ensure_fdroid_config_and_key(build_dir: Path, repo_dir: Path, repo_url: str) -> None:
    icons_dir = repo_dir / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    default_icon = icons_dir / "icon.png"
    if not default_icon.exists():
        default_icon.write_bytes(base64.b64decode(TINY_PNG_B64))

    keystore_path = build_dir / "keystore.p12"
    if KEYSTORE_B64:
        keystore_path.write_bytes(base64.b64decode(KEYSTORE_B64))

    config_path = build_dir / "config.yml"
    config_text = (
        f'repo_url: "{repo_url}"\n'
        'repo_name: "Dépôt F-Droid Google Drive"\n'
        'repo_description: "Dépôt synchronisé depuis Google Drive"\n'
        "archive_older: 0\n"
        'keystore: "keystore.p12"\n'
        f'keystorepass: "{KEYSTORE_PASS}"\n'
        f'keypass: "{KEY_PASS}"\n'
        f'repo_keyalias: "{KEY_ALIAS}"\n'
    )
    config_path.write_text(config_text, encoding="utf-8")

    if not keystore_path.exists():
        subprocess.run(
            [
                "keytool",
                "-genkeypair",
                "-v",
                "-keystore",
                str(keystore_path),
                "-storetype",
                "PKCS12",
                "-alias",
                KEY_ALIAS,
                "-keyalg",
                "RSA",
                "-keysize",
                "4096",
                "-validity",
                "10000",
                "-storepass",
                KEYSTORE_PASS,
                "-keypass",
                KEY_PASS,
                "-dname",
                "CN=FDroidRepo, OU=Dev, O=UixDev, L=City, S=State, C=FR",
            ],
            check=True,
        )


def rewrite_jar_urls(jar_path: Path, url_map: dict[str, str]) -> None:
    if not jar_path.exists():
        return
    tmp_jar = jar_path.with_suffix(".tmp.jar")
    with zipfile.ZipFile(jar_path, "r") as zin, zipfile.ZipFile(tmp_jar, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            content = zin.read(item.filename)
            if item.filename == "index-v1.json":
                data = json.loads(content.decode("utf-8"))
                for _, apks in data.get("packages", {}).items():
                    for apk_entry in apks:
                        apk_name = apk_entry.get("apkName")
                        if apk_name in url_map:
                            apk_entry["apkName"] = url_map[apk_name]
                content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            zout.writestr(item, content)
    shutil.move(str(tmp_jar), str(jar_path))


def rebuild_repo(force: bool = False, repo_url: str = "https://server-uixdev-store.onrender.com/repo") -> None:
    global LAST_BUILD_TIME, LAST_ENTRIES, LAST_ERROR
    with BUILD_LOCK:
        if not force and (time.time() - LAST_BUILD_TIME) < 120 and (REPO_DIR / "index-v1.jar").exists():
            return

        try:
            if BUILD_DIR.exists():
                shutil.rmtree(BUILD_DIR)
            REPO_DIR.mkdir(parents=True, exist_ok=True)
            APK_CACHE_DIR.mkdir(parents=True, exist_ok=True)

            folder_id = extract_folder_id(DRIVE_FOLDER_URL)
            drive_apks = fetch_drive_apks(folder_id)

            entries = []
            url_map: dict[str, str] = {}

            for idx, item in enumerate(drive_apks, start=1):
                file_id = item["id"]
                direct_url = to_direct_url(file_id)
                temp_apk = APK_CACHE_DIR / f"app_{idx}.apk"
                download_apk(file_id, temp_apk)

                meta = parse_apk(temp_apk)
                pkg = meta["package_name"]
                ver_code = meta["version_code"]
                apk_filename = f"{pkg}_{ver_code}.apk"

                final_apk = REPO_DIR / apk_filename
                shutil.move(str(temp_apk), str(final_apk))
                extract_icon(final_apk, meta["icon_rel"], REPO_DIR / f"{pkg}.{ver_code}.png")

                url_map[apk_filename] = direct_url
                entries.append(
                    {
                        "name": meta["app_label"],
                        "drive_filename": item["filename"],
                        "package_name": pkg,
                        "version_code": ver_code,
                        "version_name": meta["version_name"],
                        "download_url": direct_url,
                    }
                )

            if entries:
                ensure_fdroid_config_and_key(BUILD_DIR, REPO_DIR, repo_url)
                subprocess.run(["fdroid", "update", "--create-metadata", "--pretty"], cwd=BUILD_DIR, check=True)
                rewrite_jar_urls(REPO_DIR / "index-v1.jar", url_map)
                for apk_file in REPO_DIR.glob("*.apk"):
                    apk_file.unlink()

            LAST_ENTRIES = entries
            LAST_ERROR = None
            LAST_BUILD_TIME = time.time()
        except Exception as exc:
            LAST_ERROR = str(exc)
            raise


def current_repo_url() -> str:
    host = request.host or "server-uixdev-store.onrender.com"
    return f"https://{host}/repo"


@app.route("/")
def home():
    repo_url = current_repo_url()
    try:
        rebuild_repo(force=False, repo_url=repo_url)
    except Exception:
        pass

    cards = "".join(
        f"""
        <div style="background:#181818;border:1px solid #2c2c2c;border-radius:10px;padding:1rem;margin-bottom:1rem;">
          <h3 style="margin:0 0 .4rem 0;">{html_lib.escape(str(e['name']))} <small style="color:#90caf9;">v{html_lib.escape(str(e['version_name']))} ({e['version_code']})</small></h3>
          <div style="color:#aaa;font-size:.88rem;">Fichier Drive : <code>{html_lib.escape(str(e['drive_filename']))}</code> · Package : <code>{html_lib.escape(str(e['package_name']))}</code></div>
          <a href="{html_lib.escape(str(e['download_url']))}" target="_blank" rel="noopener" style="display:inline-block;margin-top:.6rem;padding:.45rem .8rem;background:#1976d2;color:#fff;text-decoration:none;border-radius:6px;font-size:.9rem;">Télécharger l'APK sur Google Drive</a>
        </div>
        """
        for e in LAST_ENTRIES
    )
    err_html = (
        f'<div style="background:#4a1515;border:1px solid #b71c1c;padding:1rem;border-radius:8px;margin-bottom:1rem;"><strong>Erreur :</strong> {html_lib.escape(str(LAST_ERROR))}</div>'
        if LAST_ERROR
        else ""
    )

    html = f"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Dépôt F-Droid (Google Drive + Render)</title>
</head>
<body style="font-family:system-ui,sans-serif;max-width:820px;margin:2rem auto;padding:0 1rem;background:#111;color:#eee;">
  <h1>Dépôt F-Droid Synchronisé Google Drive</h1>
  {err_html}
  <div style="background:#1c1c1c;border:1px solid #333;border-radius:10px;padding:1rem;margin-bottom:1.5rem;">
    <p style="margin-top:0;"><strong>URL du dépôt à ajouter dans F-Droid :</strong></p>
    <p><code>{html_lib.escape(repo_url)}</code></p>
    <form method="POST" action="/refresh" style="margin:0;">
      <button type="submit" style="padding:.55rem 1rem;background:#2e7d32;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:600;">Actualiser depuis Google Drive</button>
    </form>
  </div>
  <h2>Applications indexées ({len(LAST_ENTRIES)})</h2>
  {cards if cards else "<p>Aucun APK trouvé pour le moment.</p>"}
</body>
</html>"""
    return Response(html, mimetype="text/html")


@app.route("/refresh", methods=["POST", "GET"])
def refresh():
    repo_url = current_repo_url()
    try:
        rebuild_repo(force=True, repo_url=repo_url)
    except Exception:
        pass
    return redirect("/")


@app.route("/repo/<path:filename>")
def serve_repo_file(filename: str):
    repo_url = current_repo_url()
    rebuild_repo(force=False, repo_url=repo_url)
    return send_from_directory(REPO_DIR, filename)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
