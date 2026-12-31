
import os, json, time, uuid, shutil, threading, subprocess, sys, zipfile, shlex
from pathlib import Path
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, jsonify, request, send_from_directory, session, redirect, url_for, render_template, abort
from werkzeug.utils import secure_filename
try:
    import psutil
except Exception:
    psutil = None
try:
    from authlib.integrations.flask_client import OAuth
except Exception:
    OAuth = None

BASE = Path(__file__).resolve().parent
PUBLIC = BASE / "public"
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE / "data"))).resolve()
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(BASE / "uploads"))).resolve()
USERS_FILE = DATA_DIR / "users.json"
ERRORS_FILE = DATA_DIR / "errors.json"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=str(PUBLIC), static_url_path="/public", template_folder=str(BASE / "templates"))
app.secret_key = os.environ.get("SECRET_KEY", "change-me-before-production")
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "change-me")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").strip().lower()
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
BACKGROUND_VIDEO_URL = os.environ.get("BACKGROUND_VIDEO_URL", "").strip()
BACKGROUND_IMAGE_URL = os.environ.get("BACKGROUND_IMAGE_URL", "").strip()
GLOBAL_CONFIG_FILE = DATA_DIR / "global_config.json"

def load_global_config():
    cfg = load_json(GLOBAL_CONFIG_FILE, {})
    return {
        "background_video": str(cfg.get("background_video") or BACKGROUND_VIDEO_URL).strip(),
        "background_image": str(cfg.get("background_image") or BACKGROUND_IMAGE_URL).strip(),
    }

def save_global_config(cfg):
    save_json(GLOBAL_CONFIG_FILE, {
        "background_video": str(cfg.get("background_video","")).strip(),
        "background_image": str(cfg.get("background_image","")).strip(),
    })

oauth = OAuth(app) if OAuth and GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET else None
if oauth:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

LOCK = threading.RLock()
PROCESSES = {}
STARTED_AT = time.time()
FREE_PROJECT_LIMIT = 2

DEFAULT = {
    "plan": "free",
    "projects": [],
    "files": [],
    "servers": [],
    "domains": [],
    "logs": [],
    "deploys": 0,
    "requests": 0,
    "created_at": time.time(),
}

def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

def _read_json_valid(path, expected_type):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, expected_type) else None
    except Exception:
        return None

def load_json(path, default):
    # If default is None, the caller only wants "missing vs existing" and must
    # accept any valid JSON object. V3 accidentally required type(None), which
    # made valid dict state files look invalid and caused fresh empty state on
    # every request.
    expected_type = None if default is None else type(default)

    def read_candidate(candidate):
        if not candidate.exists():
            return None
        try:
            with open(candidate, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if expected_type is not None and not isinstance(data, expected_type):
                return None
            return data
        except Exception:
            return None

    data = read_candidate(path)
    if data is not None:
        return data

    backup = path.with_name(path.name + ".bak")
    data = read_candidate(backup)
    if data is not None:
        return data

    snapshot = path.with_name(path.stem + ".snapshot.json")
    data = read_candidate(snapshot)
    if data is not None:
        return data

    return default

def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write + fsync a unique temporary file, keep the previous valid file as a
    # backup, then atomically replace the primary file. This protects projects
    # and file metadata from sudden process restarts while writing.
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    backup = path.with_name(path.name + ".bak")
    if path.exists():
        try:
            shutil.copy2(path, backup)
        except Exception:
            pass
    os.replace(tmp, path)

def current_user():
    return session.get("user")

def is_admin():
    u = current_user() or {}
    return u.get("role") == "admin"

def user_key():
    u = current_user()
    if not u:
        return None
    if is_admin():
        return "admin"
    return uuid.uuid5(uuid.NAMESPACE_URL, u.get("email", "unknown")).hex

def user_state_file():
    k = user_key()
    return DATA_DIR / "states" / f"{k}.json"

def user_root():
    k = user_key()
    root = UPLOAD_DIR / (k or "anonymous")
    root.mkdir(parents=True, exist_ok=True)
    return root

def load_state():
    path = user_state_file()
    with LOCK:
        # load_json automatically falls back to states/<user>.json.bak.
        # A fresh DEFAULT is used only when neither a primary nor backup state
        # has ever been created for this account.
        data = load_json(path, None)
        if data is None:
            return json.loads(json.dumps(DEFAULT))
        if not isinstance(data, dict):
            # Do not overwrite a non-dict/corrupt account file with an empty
            # state here; just return a fresh in-memory default.
            return json.loads(json.dumps(DEFAULT))
        merged = json.loads(json.dumps(DEFAULT))
        merged.update(data)
        for k in ("projects","files","servers","domains","logs"):
            if not isinstance(merged.get(k), list):
                merged[k] = []
        return merged

def save_state(state):
    with LOCK:
        path = user_state_file()
        save_json(path, state)
        snapshot = path.with_name(path.stem + ".snapshot.json")
        save_json(snapshot, state)

@app.before_request
def _lock_api_state():
    # Serialize API requests so a refresh/start/upload cannot write an older
    # copy of the user's state over a newly-created project or file.
    if request.path.startswith("/api/"):
        LOCK.acquire()

@app.teardown_request
def _unlock_api_state(exc):
    if request.path.startswith("/api/"):
        try:
            LOCK.release()
        except RuntimeError:
            pass

def log_event(state, message, kind="info"):
    state["logs"].insert(0, {"id": str(uuid.uuid4()), "time": now(), "message": message, "kind": kind})
    state["logs"] = state["logs"][:500]

def save_user_access(user):
    users = load_json(USERS_FILE, [])
    email = user.get("email", "")
    existing = next((x for x in users if x.get("email") == email), None)
    if existing:
        existing["name"] = user.get("name", existing.get("name",""))
        existing["picture"] = user.get("picture", existing.get("picture",""))
        existing["last_login"] = now()
        existing["login_count"] = int(existing.get("login_count", 0)) + 1
    else:
        users.append({
            "email": email,
            "name": user.get("name",""),
            "picture": user.get("picture",""),
            "first_login": now(),
            "last_login": now(),
            "login_count": 1,
        })
    save_json(USERS_FILE, users)

def save_error(message, path):
    errors = load_json(ERRORS_FILE, [])
    errors.insert(0, {"time": now(), "path": path, "message": str(message)[:4000]})
    save_json(ERRORS_FILE, errors[:500])

def login_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not current_user():
            if request.path.startswith("/api/"):
                return jsonify({"error":"Login required"}), 401
            return redirect(url_for("login_page"))
        return fn(*a, **kw)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not is_admin():
            return jsonify({"error":"Admin access required"}), 403
        return fn(*a, **kw)
    return wrapped

def find(items, item_id):
    return next((x for x in items if x.get("id") == item_id), None)

def public_project(project):
    p = dict(project)
    proc = PROCESSES.get((user_key(), project["id"]))
    p["running"] = bool(proc and proc.poll() is None)
    return p

def public_state():
    state = load_state()
    state["projects"] = [public_project(p) for p in state["projects"]]
    state["is_admin"] = is_admin()
    state["plan"] = "admin" if is_admin() else "free"
    state["admin_unlimited"] = is_admin()
    state["project_limit"] = None if is_admin() else FREE_PROJECT_LIMIT
    cfg = load_global_config()
    state["background_video"] = cfg["background_video"]
    state["background_image"] = cfg["background_image"]
    return state

def safe_rel(path_text):
    p = Path(path_text)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError("Invalid path")
    return p

def zip_meta(state, zip_id):
    f = find(state["files"], zip_id)
    return f if f and f.get("kind") == "zip" else None

def list_extracted(meta):
    root = user_root() / meta.get("extract_dir","")
    if not root.exists():
        return []
    out = []
    for p in root.rglob("*"):
        if p.is_file():
            out.append(str(p.relative_to(root)).replace("\\","/"))
    return sorted(out)

def cleanup_finished():
    dead = [k for k,p in PROCESSES.items() if p.poll() is not None]
    for k in dead:
        PROCESSES.pop(k, None)

def project_start_path(state, project):
    source_type = project.get("source_type")
    if source_type == "zip":
        meta = zip_meta(state, project.get("source_zip_id"))
        if not meta:
            return None, "ZIP source not found"
        startup = project.get("startup_file")
        if not startup:
            return None, "Choose a startup file first"
        root = user_root() / meta.get("extract_dir","")
        path = (root / safe_rel(startup)).resolve()
        if root.resolve() not in path.parents and path != root.resolve():
            return None, "Invalid startup file"
        if not path.exists():
            return None, "Selected startup file no longer exists"
        return path, None
    file_id = project.get("entry_file_id")
    if not file_id:
        return None, "Choose a startup file first"
    meta = find(state["files"], file_id)
    if not meta:
        return None, "Selected file no longer exists"
    root = user_root().resolve()
    path = (root / meta["stored_name"]).resolve()
    if root not in path.parents or not path.exists():
        return None, "Selected startup file no longer exists"
    return path, None

def append_process_log(project_id, text):
    state = load_state()
    p = find(state["projects"], project_id)
    if p:
        p.setdefault("process_logs", []).append({"time": now(), "text": text})
        p["process_logs"] = p["process_logs"][-400:]
        save_state(state)

def read_process_output(user_id, project_id, proc):
    try:
        # Read raw chunks instead of readline(): input("Prompt: ") writes a
        # prompt without a newline, and readline() would hide it until answered.
        while True:
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            output = chunk.decode("utf-8", errors="replace")
            state_path = DATA_DIR / "states" / f"{user_id}.json"
            with LOCK:
                state = load_json(state_path, json.loads(json.dumps(DEFAULT)))
                p = find(state.get("projects", []), project_id)
                if p:
                    p.setdefault("process_logs", []).append({"time": now(), "text": output})
                    p["process_logs"] = p["process_logs"][-400:]
                    save_json(state_path, state)
    finally:
        try:
            code = proc.wait(timeout=0.2)
        except Exception:
            code = "?"
        state_path = DATA_DIR / "states" / f"{user_id}.json"
        with LOCK:
            state = load_json(state_path, json.loads(json.dumps(DEFAULT)))
            p = find(state.get("projects", []), project_id)
            if p:
                p.setdefault("process_logs", []).append({"time": now(), "text": f"[process exited with code {code}]"})
                p["process_logs"] = p["process_logs"][-400:]
                save_json(state_path, state)
            PROCESSES.pop((user_id, project_id), None)

def start_project_process(project_id):
    state = load_state()
    project = find(state["projects"], project_id)
    if not project:
        return False, "Project not found"
    cleanup_finished()
    key = (user_key(), project_id)
    existing = PROCESSES.get(key)
    if existing and existing.poll() is None:
        return False, "Project is already running"
    path, err = project_start_path(state, project)
    if err:
        return False, err
    if path.suffix.lower() != ".py":
        return False, "This panel currently starts Python .py files"
    try:
        launch_user_key = user_key()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(path)],
            cwd=str(path.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED":"1"},
        )
        PROCESSES[key] = proc
        project["last_started_at"] = now()
        project["desired_running"] = True
        project.setdefault("process_logs", []).append({"time":now(),"text":f"[started pid {proc.pid}]"})
        log_event(state, f"Started project {project['name']}", "success")
        save_state(state)
        threading.Thread(target=read_process_output, args=(launch_user_key, project_id, proc), daemon=True).start()
        return True, "Project started"
    except Exception as e:
        return False, str(e)

def stop_project_process(project_id):
    key = (user_key(), project_id)
    proc = PROCESSES.get(key)
    if not proc or proc.poll() is not None:
        PROCESSES.pop(key, None)
        return False, "Project is not running"
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        state = load_state()
        p = find(state["projects"], project_id)
        if p:
            p["desired_running"] = False
            p.setdefault("process_logs", []).append({"time":now(),"text":"[stopped]"})
            log_event(state, f"Stopped project {p['name']}", "warning")
            save_state(state)
        PROCESSES.pop(key, None)
        return True, "Project stopped"
    except Exception as e:
        return False, str(e)


def _path_for_saved_project(user_id, state, project):
    root=(UPLOAD_DIR/user_id).resolve()
    if project.get("source_type")=="zip":
        meta=zip_meta(state,project.get("source_zip_id"))
        if not meta: return None
        startup=project.get("startup_file")
        if not startup: return None
        try: rel=safe_rel(startup)
        except ValueError: return None
        base=(root/meta.get("extract_dir","")).resolve()
        path=(base/rel).resolve()
        if base not in path.parents or not path.exists(): return None
        return path
    meta=find(state.get("files",[]),project.get("entry_file_id"))
    if not meta: return None
    path=(root/meta.get("stored_name","")).resolve()
    return path if path.exists() else None

def recover_desired_projects():
    # Render can restart the web process. Persistent data survives on the mounted disk;
    # this restores projects that the user explicitly left in the running state.
    states_dir=DATA_DIR/"states"
    if not states_dir.exists(): return
    for state_file in states_dir.glob("*.json"):
        user_id=state_file.stem
        with LOCK:
            state=load_json(state_file,json.loads(json.dumps(DEFAULT)))
        changed=False
        for project in state.get("projects",[]):
            if not project.get("desired_running"): continue
            path=_path_for_saved_project(user_id,state,project)
            if not path or path.suffix.lower()!=".py":
                project["desired_running"]=False
                changed=True
                continue
            key=(user_id,project.get("id"))
            if key in PROCESSES and PROCESSES[key].poll() is None: continue
            try:
                proc=subprocess.Popen(
                    [sys.executable,"-u",str(path)], cwd=str(path.parent),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                    env={**os.environ,"PYTHONUNBUFFERED":"1"},
                )
                PROCESSES[key]=proc
                project.setdefault("process_logs",[]).append({"time":now(),"text":f"[recovered pid {proc.pid}]"})
                threading.Thread(target=read_process_output,args=(user_id,project["id"],proc),daemon=True).start()
                changed=True
            except Exception as e:
                project.setdefault("process_logs",[]).append({"time":now(),"text":f"[recovery failed: {e}]"})
                changed=True
        if changed:
            with LOCK:
                # Reload latest state before merging recovery results so recovery
                # cannot erase a project/file created by a request at the same time.
                latest=load_json(state_file,json.loads(json.dumps(DEFAULT)))
                latest_projects={p.get("id"):p for p in latest.get("projects",[])}
                for rp in state.get("projects",[]):
                    if rp.get("id") in latest_projects:
                        # Merge only recovery/runtime fields; never replace a
                        # newer project's metadata or remove any project/file.
                        lp=latest_projects[rp.get("id")]
                        for key in ("process_logs","desired_running","last_started_at"):
                            if key in rp: lp[key]=rp[key]
                latest["projects"]=list(latest_projects.values())
                save_json(state_file,latest)

def _schedule_recovery():
    threading.Timer(2.0,recover_desired_projects).start()

_schedule_recovery()

@app.before_request
def require_login_for_api():
    if request.path.startswith("/api/") and request.path != "/api/health" and not current_user():
        return jsonify({"error":"Login required"}), 401

@app.get("/")
def index():
    if not current_user():
        return redirect(url_for("login_page"))
    return send_from_directory(str(BASE), "index.html")

@app.get("/login")
def login_page():
    if current_user():
        return redirect(url_for("index"))
    return render_template("login.html", google_enabled=bool(oauth))

@app.get("/auth/google")
def google_login():
    if not oauth:
        return "Google login is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.", 503
    return oauth.google.authorize_redirect(url_for("google_callback", _external=True))

@app.get("/auth/google/callback")
def google_callback():
    if not oauth:
        return redirect(url_for("login_page"))
    try:
        token = oauth.google.authorize_access_token()
        info = token.get("userinfo") or oauth.google.parse_id_token(token)
        email = str(info.get("email","")).strip().lower()
        if not email:
            return "Google did not return an email address.", 403
        role = "admin" if ADMIN_EMAIL and email == ADMIN_EMAIL else "user"
        user = {"email":email, "name":info.get("name",""), "picture":info.get("picture",""), "role":role}
        session["user"] = user
        save_user_access(user)
        return redirect(url_for("index"))
    except Exception as e:
        save_error("Google login error: " + str(e), "/auth/google/callback")
        return "Google login failed. Check OAuth redirect URI and credentials.", 500

@app.post("/auth/admin")
def admin_login():
    body = request.get_json(silent=True) or request.form
    if body.get("username") == ADMIN_USER and body.get("password") == ADMIN_PASS:
        session["user"] = {"email":ADMIN_USER,"name":"Administrator","role":"admin"}
        return jsonify({"ok":True,"redirect":"/"})
    return jsonify({"error":"Invalid admin credentials"}), 401

@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))

@app.get("/admin")
@login_required
def admin_page():
    if not is_admin():
        abort(403)
    return render_template("admin.html")

@app.get("/api/admin/users")
@admin_required
def admin_users():
    return jsonify({"users":load_json(USERS_FILE,[]),"errors":load_json(ERRORS_FILE,[])})

@app.get("/api/health")
def health():
    return jsonify({"status":"ok","service":"A4X CLOUD","runtime":"wispbyte-style","time":now()})

@app.get("/api/state")
@login_required
def get_state():
    return jsonify(public_state())

@app.post("/api/state/restore-snapshot")
@admin_required
def restore_state_snapshot():
    path = user_state_file()
    snapshot = path.with_name(path.stem + ".snapshot.json")
    data = load_json(snapshot, None)
    if not isinstance(data, dict):
        return jsonify({"error":"No valid snapshot is available"}),404
    save_state(data)
    return jsonify({"ok":True,"message":"Latest saved snapshot restored"})


@app.get("/api/settings/media")
@login_required
def get_media_settings():
    return jsonify(load_global_config())

@app.post("/api/settings/media")
@admin_required
def save_media_settings():
    body=request.get_json(silent=True) or {}
    video=str(body.get("background_video","")).strip()
    image=str(body.get("background_image","")).strip()
    for value in (video,image):
        if value and not (value.startswith("https://") or value.startswith("http://")):
            return jsonify({"error":"Use a full http:// or https:// media URL"}),400
    save_global_config({"background_video":video,"background_image":image})
    return jsonify({"ok":True,**load_global_config()})

@app.post("/api/projects")
@login_required
def create_project():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name","")).strip()
    if not name or len(name) > 80:
        return jsonify({"error":"Project name must be 1–80 characters"}), 400
    state = load_state()
    if not is_admin() and len(state["projects"]) >= FREE_PROJECT_LIMIT:
        return jsonify({"error":"Free plan limit reached: maximum 2 projects."}), 403
    if any(p["name"].lower() == name.lower() for p in state["projects"]):
        return jsonify({"error":"A project with that name already exists"}), 409

    source_type = body.get("source_type","direct")
    p = {
        "id": str(uuid.uuid4()),
        "name": name,
        "runtime": "Python",
        "created": now(),
        "source_type": source_type,
        "entry_file_id": None,
        "source_zip_id": None,
        "startup_file": None,
        "process_logs": [],
        "desired_running": False,
    }
    if source_type == "zip":
        meta = zip_meta(state, body.get("source_zip_id"))
        if not meta:
            return jsonify({"error":"Choose a valid ZIP source"}), 400
        files = list_extracted(meta)
        if not files:
            return jsonify({"error":"Unzip this ZIP first, then create the project"}), 400
        startup = str(body.get("startup_file",""))
        if startup not in files:
            return jsonify({"error":"Choose a startup file from this ZIP"}), 400
        p["source_zip_id"] = meta["id"]
        p["startup_file"] = startup
    elif source_type == "direct":
        file_id = body.get("entry_file_id")
        if file_id:
            meta = find(state["files"], file_id)
            if not meta or meta.get("kind") == "zip":
                return jsonify({"error":"Invalid direct startup file"}), 400
            p["entry_file_id"] = file_id
    else:
        return jsonify({"error":"Invalid project source"}), 400

    state["projects"].append(p)
    log_event(state, f"Created project {name}", "success")
    save_state(state)
    return jsonify(public_project(p)), 201

@app.delete("/api/projects/<project_id>")
@login_required
def delete_project(project_id):
    stop_project_process(project_id)
    state = load_state()
    p = find(state["projects"], project_id)
    if not p:
        return jsonify({"error":"Project not found"}), 404
    state["projects"] = [x for x in state["projects"] if x["id"] != project_id]
    log_event(state, f"Deleted project {p['name']}", "warning")
    save_state(state)
    return jsonify({"ok":True})

@app.post("/api/projects/<project_id>/start")
@login_required
def start_project(project_id):
    ok, msg = start_project_process(project_id)
    state = load_state()
    project = find(state["projects"], project_id)
    if not project:
        return jsonify({"ok":False,"message":"Project not found"}), 404
    # A failed startup (missing package, syntax error, etc.) must never delete
    # the project or its uploaded file. The error belongs only in the console.
    return jsonify({"ok":ok,"message":msg,"project":public_project(project)}), 200 if ok else 400

@app.post("/api/projects/<project_id>/stop")
@login_required
def stop_project(project_id):
    ok, msg = stop_project_process(project_id)
    return jsonify({"ok":ok,"message":msg}), 200 if ok else 400

@app.post("/api/projects/<project_id>/deploy")
@login_required
def deploy_project(project_id):
    state = load_state()
    p = find(state["projects"], project_id)
    if not p:
        return jsonify({"error":"Project not found"}), 404
    state["deploys"] = int(state.get("deploys",0)) + 1
    p["last_deployed_at"] = now()
    log_event(state, f"Deploy recorded for {p['name']}", "success")
    save_state(state)
    return jsonify({"ok":True,"message":"Deploy recorded."})

@app.post("/api/projects/<project_id>/input")
@login_required
def send_project_input(project_id):
    """Forward a line to the running process stdin; supports repeated prompts."""
    body = request.get_json(silent=True) or {}
    value = body.get("input")
    if not isinstance(value, str):
        return jsonify({"ok": False, "message": "Input must be text."}), 400
    if len(value) > 8192:
        return jsonify({"ok": False, "message": "Input is too long (max 8192 characters)."}), 413
    proc = PROCESSES.get((user_key(), project_id))
    if not proc or proc.poll() is not None:
        return jsonify({"ok": False, "message": "Project is not running."}), 409
    if proc.stdin is None:
        return jsonify({"ok": False, "message": "This process does not accept interactive input."}), 409
    try:
        proc.stdin.write(value + "\n")
        proc.stdin.flush()
        return jsonify({"ok": True, "message": "Input sent."})
    except (BrokenPipeError, OSError, ValueError):
        return jsonify({"ok": False, "message": "Process input stream is closed."}), 409


@app.get("/api/projects/<project_id>/logs")
@login_required
def project_logs(project_id):
    state = load_state()
    p = find(state["projects"], project_id)
    if not p:
        return jsonify({"error":"Project not found"}), 404
    return jsonify({"logs":p.get("process_logs",[])[-400:]})

@app.post("/api/projects/<project_id>/entry")
@login_required
def set_entry(project_id):
    body = request.get_json(silent=True) or {}
    state = load_state()
    p = find(state["projects"], project_id)
    if not p:
        return jsonify({"error":"Project not found"}), 404
    if p.get("source_type") == "zip":
        meta = zip_meta(state, p.get("source_zip_id"))
        files = list_extracted(meta) if meta else []
        startup = str(body.get("startup_file",""))
        if startup not in files:
            return jsonify({"error":"Choose a file inside the selected ZIP"}), 400
        p["startup_file"] = startup
    else:
        file_id = body.get("file_id")
        meta = find(state["files"], file_id)
        if not meta or meta.get("kind") == "zip":
            return jsonify({"error":"Direct file not found"}), 404
        p["entry_file_id"] = file_id
    save_state(state)
    return jsonify({"ok":True})

def project_output_root(state, project):
    path, err = project_start_path(state, project)
    if err or not path:
        return None
    return path.parent.resolve()

def collect_project_outputs(state):
    outputs = []
    excluded = set()
    for f in state.get("files", []):
        try:
            excluded.add((user_root() / f.get("stored_name", "")).resolve())
        except Exception:
            pass
    for project in state.get("projects", []):
        root = project_output_root(state, project)
        if not root or not root.exists() or not root.is_dir():
            continue
        source_paths = set()
        startup, err = project_start_path(state, project)
        if startup and not err:
            source_paths.add(startup.resolve())
        if project.get("source_type") == "zip":
            meta = zip_meta(state, project.get("source_zip_id"))
            if meta:
                extracted_root = (user_root() / meta.get("extract_dir", "")).resolve()
                for rel in meta.get("extracted_files", []):
                    try:
                        source_paths.add((extracted_root / safe_rel(rel)).resolve())
                    except ValueError:
                        pass
        for candidate in root.rglob("*"):
            try:
                resolved = candidate.resolve()
                if not candidate.is_file() or resolved in source_paths or resolved in excluded:
                    continue
                if root not in resolved.parents:
                    continue
                rel = str(resolved.relative_to(root)).replace("\\", "/")
                if any(part.startswith(".") or part == "__pycache__" for part in Path(rel).parts):
                    continue
                stat = candidate.stat()
                outputs.append({
                    "project_id": project["id"],
                    "project_name": project.get("name", "Project"),
                    "path": rel,
                    "name": candidate.name,
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).astimezone().isoformat(timespec="seconds"),
                })
            except (OSError, ValueError):
                continue
    outputs.sort(key=lambda x: x["modified"], reverse=True)
    return outputs[:500]

@app.get("/api/project-outputs")
@login_required
def project_outputs():
    return jsonify({"outputs": collect_project_outputs(load_state())})

@app.get("/api/project-outputs/<project_id>/download")
@login_required
def download_project_output(project_id):
    state = load_state()
    project = find(state["projects"], project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    try:
        rel_path = safe_rel(request.args.get("path", ""))
    except ValueError:
        return jsonify({"error": "Invalid output path"}), 400
    root = project_output_root(state, project)
    if not root:
        return jsonify({"error": "Project source is unavailable"}), 404
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.is_file():
        return jsonify({"error": "Output file not found"}), 404
    return send_from_directory(str(target.parent), target.name, as_attachment=True, download_name=target.name)

@app.delete("/api/project-outputs/<project_id>")
@login_required
def delete_project_output(project_id):
    state = load_state()
    project = find(state["projects"], project_id)
    if not project:
        return jsonify({"error": "Project not found"}), 404
    try:
        rel_path = safe_rel((request.get_json(silent=True) or {}).get("path", ""))
    except ValueError:
        return jsonify({"error": "Invalid output path"}), 400
    root = project_output_root(state, project)
    if not root:
        return jsonify({"error": "Project source is unavailable"}), 404
    target = (root / rel_path).resolve()
    if root not in target.parents or not target.is_file():
        return jsonify({"error": "Output file not found"}), 404
    startup, _ = project_start_path(state, project)
    if startup and target == startup.resolve():
        return jsonify({"error": "Cannot delete the project startup file here"}), 409
    target.unlink()
    log_event(state, f"Deleted output {target.name} from {project.get('name','project')}", "warning")
    save_state(state)
    return jsonify({"ok": True, "message": "Output deleted."})


@app.post("/api/files")
@login_required
def upload_files():
    project_id = request.form.get("project_id") or None
    state = load_state()
    incoming = request.files.getlist("files")
    if not incoming:
        return jsonify({"error":"No files selected"}), 400
    added = []
    root = user_root()
    direct = root / "direct"
    zips = root / "zips"
    direct.mkdir(parents=True, exist_ok=True)
    zips.mkdir(parents=True, exist_ok=True)

    for f in incoming:
        if not f or not f.filename:
            continue
        original = secure_filename(f.filename)
        if not original:
            continue
        ext = Path(original).suffix.lower()
        kind = "zip" if ext == ".zip" else "direct"
        folder = zips if kind == "zip" else direct
        stored_name = f"{uuid.uuid4().hex}_{original}"
        target = folder / stored_name
        f.save(str(target))
        rel = str(target.relative_to(root)).replace("\\","/")
        meta = {
            "id": str(uuid.uuid4()),
            "name": original,
            "stored_name": rel,
            "size": target.stat().st_size,
            "type": f.mimetype or "application/octet-stream",
            "added": now(),
            "project_id": project_id,
            "kind": kind,
        }
        if kind == "zip":
            meta["extracted"] = False
            meta["extract_dir"] = f"extracted/{meta['id']}"
        state["files"].append(meta)
        added.append(meta)
    if not added:
        return jsonify({"error":"No valid files uploaded"}), 400
    log_event(state, f"Uploaded {len(added)} file(s)", "success")
    save_state(state)
    return jsonify({"files":added}), 201


def text_file_ok(path):
    try:
        return path.stat().st_size <= 2_000_000
    except Exception:
        return False

@app.get("/api/files/<file_id>/content")
@login_required
def file_content(file_id):
    state=load_state()
    meta=find(state["files"],file_id)
    if not meta or meta.get("kind")=="zip":
        return jsonify({"error":"Editable direct file not found"}),404
    path=user_root()/meta["stored_name"]
    if not path.exists(): return jsonify({"error":"File is missing"}),404
    if not text_file_ok(path): return jsonify({"error":"File is too large for the web editor"}),413
    try:
        return jsonify({"name":meta["name"],"content":path.read_text(encoding="utf-8")})
    except UnicodeDecodeError:
        return jsonify({"error":"Only UTF-8 text files can be edited"}),400

@app.put("/api/files/<file_id>/content")
@login_required
def save_file_content(file_id):
    state=load_state()
    meta=find(state["files"],file_id)
    if not meta or meta.get("kind")=="zip":
        return jsonify({"error":"Editable direct file not found"}),404
    body=request.get_json(silent=True) or {}
    content=body.get("content")
    if not isinstance(content,str): return jsonify({"error":"Text content required"}),400
    if len(content)>2_000_000: return jsonify({"error":"Content is too large for the web editor"}),413
    path=user_root()/meta["stored_name"]
    path.write_text(content,encoding="utf-8")
    meta["size"]=path.stat().st_size
    meta["updated"]=now()
    log_event(state,f"Edited file {meta['name']}","success")
    save_state(state)
    return jsonify({"ok":True})

@app.get("/api/zips/<zip_id>/content")
@login_required
def zip_file_content(zip_id):
    rel=request.args.get("path","")
    state=load_state(); meta=zip_meta(state,zip_id)
    if not meta or not meta.get("extracted"):
        return jsonify({"error":"ZIP must be unzipped first"}),404
    try: rel_path=safe_rel(rel)
    except ValueError: return jsonify({"error":"Invalid file path"}),400
    root=(user_root()/meta["extract_dir"]).resolve()
    path=(root/rel_path).resolve()
    if root not in path.parents or not path.is_file(): return jsonify({"error":"File not found"}),404
    if not text_file_ok(path): return jsonify({"error":"File is too large for the web editor"}),413
    try: return jsonify({"name":rel,"content":path.read_text(encoding="utf-8")})
    except UnicodeDecodeError: return jsonify({"error":"Only UTF-8 text files can be edited"}),400

@app.put("/api/zips/<zip_id>/content")
@login_required
def save_zip_file_content(zip_id):
    body=request.get_json(silent=True) or {}
    rel=body.get("path",""); content=body.get("content")
    if not isinstance(content,str): return jsonify({"error":"Text content required"}),400
    if len(content)>2_000_000: return jsonify({"error":"Content is too large for the web editor"}),413
    state=load_state(); meta=zip_meta(state,zip_id)
    if not meta or not meta.get("extracted"):
        return jsonify({"error":"ZIP must be unzipped first"}),404
    try: rel_path=safe_rel(rel)
    except ValueError: return jsonify({"error":"Invalid file path"}),400
    root=(user_root()/meta["extract_dir"]).resolve()
    path=(root/rel_path).resolve()
    if root not in path.parents or not path.is_file(): return jsonify({"error":"File not found"}),404
    path.write_text(content,encoding="utf-8")
    log_event(state,f"Edited {rel} inside {meta['name']}","success")
    save_state(state)
    return jsonify({"ok":True})

@app.post("/api/files/<file_id>/extract")
@login_required
def extract_zip(file_id):
    state = load_state()
    meta = zip_meta(state, file_id)
    if not meta:
        return jsonify({"error":"ZIP file not found"}), 404
    root = user_root()
    archive = root / meta["stored_name"]
    dest = root / meta["extract_dir"]
    if not archive.exists():
        return jsonify({"error":"ZIP archive is missing"}), 404
    try:
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                name = Path(info.filename)
                if name.is_absolute() or ".." in name.parts:
                    continue
                if info.is_dir():
                    continue
                out = (dest / name).resolve()
                if dest.resolve() not in out.parents:
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        meta["extracted"] = True
        meta["extracted_at"] = now()
        meta["extracted_files"] = list_extracted(meta)
        log_event(state, f"Unzipped {meta['name']}", "success")
        save_state(state)
        return jsonify({"ok":True,"files":meta["extracted_files"]})
    except zipfile.BadZipFile:
        return jsonify({"error":"Invalid or corrupted ZIP file"}), 400
    except Exception as e:
        return jsonify({"error":str(e)}), 500

@app.get("/api/files/<file_id>/tree")
@login_required
def zip_tree(file_id):
    state = load_state()
    meta = zip_meta(state, file_id)
    if not meta:
        return jsonify({"error":"ZIP file not found"}), 404
    return jsonify({"files":list_extracted(meta)})

@app.delete("/api/files/<file_id>")
@login_required
def delete_file(file_id):
    state = load_state()
    f = find(state["files"], file_id)
    if not f:
        return jsonify({"error":"File not found"}), 404
    if any(p.get("entry_file_id") == file_id or p.get("source_zip_id") == file_id for p in state["projects"]):
        return jsonify({"error":"This file/ZIP is used by a project. Delete the project first."}), 409
    root = user_root()
    path = root / f["stored_name"]
    try:
        if path.exists():
            path.unlink()
        if f.get("kind") == "zip":
            d = root / f.get("extract_dir","")
            if d.exists():
                shutil.rmtree(d)
    except Exception as e:
        return jsonify({"error":str(e)}), 500
    state["files"] = [x for x in state["files"] if x["id"] != file_id]
    log_event(state, f"Deleted {f['name']}", "warning")
    save_state(state)
    return jsonify({"ok":True})

@app.get("/api/files/<file_id>/download")
@login_required
def download_file(file_id):
    state = load_state()
    f = find(state["files"], file_id)
    if not f:
        return jsonify({"error":"File not found"}), 404
    path = user_root() / f["stored_name"]
    if not path.exists():
        return jsonify({"error":"Stored file is missing"}), 404
    return send_from_directory(str(path.parent), path.name, as_attachment=True, download_name=f["name"])

@app.post("/api/servers")
@login_required
def create_server():
    b = request.get_json(silent=True) or {}
    name = str(b.get("name","")).strip()
    region = str(b.get("region","Unknown")).strip() or "Unknown"
    if not name:
        return jsonify({"error":"Server name required"}), 400
    state = load_state()
    s = {"id":str(uuid.uuid4()),"name":name,"region":region,"running":False,"created":now()}
    state["servers"].append(s)
    log_event(state, f"Added server {name}", "success")
    save_state(state)
    return jsonify(s), 201

@app.post("/api/servers/<server_id>/<action>")
@login_required
def server_action(server_id, action):
    if action not in ("start","stop"):
        return jsonify({"error":"Invalid action"}), 400
    state = load_state()
    s = find(state["servers"], server_id)
    if not s:
        return jsonify({"error":"Server not found"}), 404
    s["running"] = action == "start"
    save_state(state)
    return jsonify({"ok":True})

@app.delete("/api/servers/<server_id>")
@login_required
def delete_server(server_id):
    state=load_state()
    state["servers"]=[x for x in state["servers"] if x["id"] != server_id]
    save_state(state)
    return jsonify({"ok":True})

@app.post("/api/domains")
@login_required
def add_domain():
    b=request.get_json(silent=True) or {}
    name=str(b.get("name","")).strip()
    if not name:
        return jsonify({"error":"Domain required"}),400
    state=load_state()
    d={"id":str(uuid.uuid4()),"name":name,"status":"Pending DNS verification"}
    state["domains"].append(d)
    save_state(state)
    return jsonify(d),201

@app.delete("/api/domains/<domain_id>")
@login_required
def delete_domain(domain_id):
    state=load_state()
    state["domains"]=[x for x in state["domains"] if x["id"] != domain_id]
    save_state(state)
    return jsonify({"ok":True})

@app.get("/api/monitor")
@login_required
def monitor():
    state=load_state()
    cpu=psutil.cpu_percent(interval=0.05) if psutil else 0
    return jsonify({"uptime_seconds":time.time()-STARTED_AT,"requests":state.get("requests",0),"deploys":state.get("deploys",0),"cpu":cpu})

@app.post("/api/logs/clear")
@login_required
def clear_logs():
    state=load_state(); state["logs"]=[]; save_state(state); return jsonify({"ok":True})

@app.post("/api/reset")
@login_required
def reset_data():
    if not is_admin():
        return jsonify({"error":"Only admin can reset all of their panel data"}),403
    root=user_root()
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)
    save_state(json.loads(json.dumps(DEFAULT)))
    return jsonify({"ok":True})

@app.post("/api/console")
@login_required
def console_command():
    b=request.get_json(silent=True) or {}
    cmd=str(b.get("command","")).strip().lower()
    state=load_state()
    if cmd=="help": out="help, status, projects, files, clear, plan, time"
    elif cmd=="status": out="A4X CLOUD is online"
    elif cmd=="projects": out=f"{len(state['projects'])} project(s)"
    elif cmd=="files": out=f"{len(state['files'])} uploaded item(s)"
    elif cmd=="plan": out="ADMIN unlimited" if is_admin() else "FREE — maximum 2 projects"
    elif cmd=="time": out=now()
    elif cmd=="clear": out="__CLEAR__"
    else: out="Unknown command"
    return jsonify({"output":out})


def allowed_project_command(cmd):
    c=" ".join(str(cmd or "").strip().split())
    low=c.lower()
    if low in ("pip list","python --version","python -m pip list","python -m pip --version"):
        return True, c
    if low.startswith("pip install ") or low.startswith("python -m pip install "):
        return True, c
    if low.startswith("pip uninstall ") or low.startswith("python -m pip uninstall "):
        return True, c
    return False, "Allowed: pip install <package>, pip uninstall <package>, pip list, python --version"

def run_safe_command(command, cwd):
    ok, value=allowed_project_command(command)
    if not ok: return False, value
    try:
        parts=shlex.split(value)
        p=subprocess.run(parts,cwd=str(cwd),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                         text=True,timeout=180)
        return p.returncode==0,(p.stdout or f"Exited with {p.returncode}")[-12000:]
    except subprocess.TimeoutExpired:
        return False,"Command timed out after 180 seconds."
    except Exception as e:
        return False,str(e)

@app.post("/api/commands")
@login_required
def main_command():
    b=request.get_json(silent=True) or {}
    ok,out=run_safe_command(str(b.get("command","")),BASE)
    return jsonify({"ok":ok,"output":out})

@app.post("/api/projects/<project_id>/commands")
@login_required
def project_command(project_id):
    b=request.get_json(silent=True) or {}
    state=load_state(); project=find(state["projects"],project_id)
    if not project: return jsonify({"error":"Project not found"}),404
    path,err=project_start_path(state,project)
    cwd=path.parent if path else user_root()
    command=str(b.get("command",""))
    ok,out=run_safe_command(command,cwd)
    project.setdefault("process_logs",[]).extend([
        {"time":now(),"text":"$ "+command},
        {"time":now(),"text":out}
    ])
    project["process_logs"]=project["process_logs"][-400:]
    save_state(state)
    return jsonify({"ok":ok,"output":out})

@app.after_request
def add_request_count(resp):
    if request.path.startswith("/api/") and request.path != "/api/health" and current_user():
        state=load_state()
        state["requests"]=int(state.get("requests",0))+1
        save_state(state)
    return resp

@app.errorhandler(413)
def too_large(e):
    return jsonify({"error":"Upload too large (maximum 100 MB per request)"}),413

@app.errorhandler(Exception)
def handle_error(e):
    if request.path.startswith("/api/"):
        save_error(str(e), request.path)
        return jsonify({"error":"Server error"}),500
    raise e

@app.get("/<path:path>")
def static_fallback(path):
    target=BASE/path
    if target.is_file():
        return send_from_directory(str(target.parent), target.name)
    abort(404)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5050")))
