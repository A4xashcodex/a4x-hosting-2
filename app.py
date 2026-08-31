import os, json, time, uuid, shutil, threading, subprocess, sys, zipfile, shlex
from pathlib import Path, PurePosixPath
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
PUBLIC = BASE / 'public'

# Render can have a file named "data" in the project root, so never create
# runtime state inside BASE/data. Use /tmp by default (or custom env paths).
RUNTIME_DIR = Path(os.environ.get('RUNTIME_DIR', '/tmp/a4x_cloud')).resolve()
DATA_DIR = Path(os.environ.get('DATA_DIR', str(RUNTIME_DIR / 'data'))).resolve()
UPLOAD_DIR = Path(os.environ.get('UPLOAD_DIR', str(RUNTIME_DIR / 'uploads'))).resolve()

STATE_FILE = DATA_DIR / 'state.json'
USERS_FILE = DATA_DIR / 'users.json'
ERRORS_FILE = DATA_DIR / 'errors.json'

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__, static_folder=str(PUBLIC), static_url_path='/public', template_folder=str(BASE / 'templates'))
app.secret_key = os.environ.get('SECRET_KEY', uuid.uuid4().hex)
ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASS = os.environ.get('ADMIN_PASS', 'change-me')
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET')
oauth = OAuth(app) if OAuth and GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET else None
if oauth:
    oauth.register(name='google', client_id=GOOGLE_CLIENT_ID, client_secret=GOOGLE_CLIENT_SECRET,
                   server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
                   client_kwargs={'scope': 'openid email profile'})
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024
LOCK = threading.RLock()
PROCESSES = {}
STARTED_AT = time.time()
LIMITS = {'free': 1, 'monthly': 15, 'monthlyplus': None, 'yearly': 20, 'yearlyplus': None}
DEFAULT = {
    'plan': 'free', 'projects': [], 'files': [], 'servers': [], 'domains': [], 'logs': [],
    'deploys': 0, 'requests': 0, 'created_at': time.time(),
    'settings': {'background_url': ''}
}

def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')

def load_json_file(path, default):
    try:
        if path.exists():
            with path.open('r', encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, type(default)) else default
    except Exception:
        pass
    return default

def save_json_file(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)

def load_state():
    with LOCK:
        data = load_json_file(STATE_FILE, {})
        state = json.loads(json.dumps(DEFAULT))
        if isinstance(data, dict): state.update(data)
        for k in ('projects','files','servers','domains','logs'):
            if not isinstance(state.get(k), list): state[k] = []
        if not isinstance(state.get('settings'), dict): state['settings'] = {'background_url': ''}
        state['settings'].setdefault('background_url','')
        return state

def save_state(state):
    with LOCK: save_json_file(STATE_FILE, state)

def log_event(state, message, kind='info'):
    state['logs'].insert(0, {'id': str(uuid.uuid4()), 'time': now(), 'message': str(message), 'kind': kind})
    state['logs'] = state['logs'][:500]

def find(items, item_id): return next((x for x in items if x.get('id') == item_id), None)
def current_user(): return session.get('user')
def is_admin(): return bool(current_user() and current_user().get('role') == 'admin')

def login_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not current_user():
            if request.path.startswith('/api/'): return jsonify({'error':'Login required'}), 401
            return redirect(url_for('login_page'))
        return fn(*a, **kw)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not is_admin(): return jsonify({'error':'Admin access required'}), 403
        return fn(*a, **kw)
    return wrapped

def save_user_access(user):
    users = load_json_file(USERS_FILE, [])
    email = user.get('email','')
    found = next((u for u in users if u.get('email') == email), None)
    if found:
        found.update({'name':user.get('name',found.get('name','')), 'picture':user.get('picture',found.get('picture','')), 'last_login':now()})
        found['login_count'] = int(found.get('login_count',0)) + 1
    else:
        users.append({'email':email,'name':user.get('name',''),'picture':user.get('picture',''),'first_login':now(),'last_login':now(),'login_count':1})
    save_json_file(USERS_FILE, users)

def save_error_record(message, path):
    errors = load_json_file(ERRORS_FILE, [])
    errors.insert(0, {'time':now(),'path':path,'message':str(message)[:4000]})
    save_json_file(ERRORS_FILE, errors[:500])

def project_dir(project_id):
    d = UPLOAD_DIR / 'projects' / secure_filename(project_id)
    d.mkdir(parents=True, exist_ok=True)
    return d

def safe_relative(name):
    name = str(name or '').replace('\\','/').lstrip('/')
    parts = [p for p in PurePosixPath(name).parts if p not in ('','.','..')]
    return '/'.join(secure_filename(p) or 'file' for p in parts)

def add_file_meta(state, project_id, rel, disk_path, mime='application/octet-stream'):
    existing = next((f for f in state['files'] if f.get('project_id') == project_id and f.get('path') == rel), None)
    meta = {'id': existing['id'] if existing else str(uuid.uuid4()), 'name': Path(rel).name, 'path': rel,
            'stored_name': str(disk_path.relative_to(UPLOAD_DIR)).replace('\\','/'), 'size': disk_path.stat().st_size,
            'type': mime, 'added': now(), 'project_id': project_id}
    if existing: state['files'][state['files'].index(existing)] = meta
    else: state['files'].append(meta)
    return meta

def scan_project_files(state, project_id):
    root = project_dir(project_id)
    state['files'] = [f for f in state['files'] if f.get('project_id') != project_id]
    for path in root.rglob('*'):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            add_file_meta(state, project_id, rel, path)

def public_project(project):
    p = dict(project)
    proc = PROCESSES.get(project['id'])
    p['running'] = bool(proc and proc.poll() is None)
    return p

def public_state():
    state = load_state()
    state['projects'] = [public_project(p) for p in state['projects']]
    state['is_admin'] = is_admin()
    state['admin_unlimited'] = is_admin()
    if is_admin(): state['plan'] = 'yearlyplus'
    return state

def cleanup_finished():
    for pid, proc in list(PROCESSES.items()):
        if proc.poll() is not None: PROCESSES.pop(pid, None)

def append_process_log(project_id, text):
    state = load_state(); p = find(state['projects'], project_id)
    if not p: return
    p.setdefault('process_logs', []).append({'time':now(),'text':str(text)})
    p['process_logs'] = p['process_logs'][-500:]
    save_state(state)

def read_process_output(project_id, proc):
    try:
        for line in iter(proc.stdout.readline, ''):
            if not line: break
            append_process_log(project_id, line.rstrip())
    except Exception as e:
        append_process_log(project_id, '[reader error] ' + str(e))
    finally:
        try: append_process_log(project_id, f'[process exited with code {proc.wait(timeout=0.2)}]')
        except Exception: pass
        PROCESSES.pop(project_id, None)

def startup_argv(project, root):
    cmd = str(project.get('startup_command') or '').strip()
    startup_file = safe_relative(project.get('startup_file') or '')
    if cmd:
        parts = shlex.split(cmd)
        if not parts: raise ValueError('Startup command is empty')
        # Support Wispbyte-style Python startup commands without invoking a shell.
        exe = parts[0].lower()
        if exe in ('python','python3','python.exe'):
            parts[0] = sys.executable
        elif Path(parts[0]).name.lower().endswith('.py'):
            parts.insert(0, sys.executable)
        else:
            raise ValueError('For safety, this panel runs Python startup commands only (example: python main.py)')
        return parts
    if not startup_file:
        raise ValueError('Set a startup file or startup command first')
    path = (root / startup_file).resolve()
    if root.resolve() not in path.parents and path != root.resolve(): raise ValueError('Invalid startup file')
    if not path.exists() or path.suffix.lower() != '.py': raise ValueError('Startup file must be an existing .py file')
    return [sys.executable, '-u', str(path)]

def start_project_process(project_id):
    state = load_state(); project = find(state['projects'], project_id)
    if not project: return False, 'Project not found'
    cleanup_finished(); existing = PROCESSES.get(project_id)
    if existing and existing.poll() is None: return False, 'Project is already running'
    root = project_dir(project_id)
    try:
        argv = startup_argv(project, root)
        proc = subprocess.Popen(argv, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, env={**os.environ,'PYTHONUNBUFFERED':'1'})
        PROCESSES[project_id] = proc
        project['last_started_at'] = now()
        project.setdefault('process_logs', []).append({'time':now(),'text':f'[started pid {proc.pid}] $ ' + ' '.join(argv)})
        log_event(state, f"Started project {project['name']} (PID {proc.pid})", 'success'); save_state(state)
        threading.Thread(target=read_process_output, args=(project_id,proc), daemon=True).start()
        return True, 'Project started — live output is streaming to its console'
    except Exception as e:
        return False, str(e)

def stop_project_process(project_id):
    proc = PROCESSES.get(project_id)
    if not proc or proc.poll() is not None:
        PROCESSES.pop(project_id, None); return False, 'Project is not running'
    try:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill()
        state = load_state(); p = find(state['projects'], project_id)
        if p:
            p.setdefault('process_logs', []).append({'time':now(),'text':'[stopped]'})
            log_event(state, f"Stopped project {p['name']}", 'warning'); save_state(state)
        PROCESSES.pop(project_id,None); return True,'Project stopped'
    except Exception as e: return False,str(e)

def project_tree(root):
    def walk(path):
        items=[]
        for child in sorted(path.iterdir(), key=lambda p:(p.is_file(), p.name.lower())):
            rel=child.relative_to(root).as_posix()
            if child.is_dir(): items.append({'type':'dir','name':child.name,'path':rel,'children':walk(child)})
            else: items.append({'type':'file','name':child.name,'path':rel,'size':child.stat().st_size})
        return items
    return walk(root)

def safe_extract(zip_path, dest):
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if info.is_dir(): continue
            rel = safe_relative(info.filename)
            if not rel: continue
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents: raise ValueError('Unsafe ZIP path blocked')
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target,'wb') as out: shutil.copyfileobj(src,out)

@app.before_request
def count_request():
    if request.path.startswith('/api/') and request.path != '/api/health' and not current_user(): return jsonify({'error':'Login required'}),401
    if request.path.startswith('/api/'):
        state=load_state(); state['requests']=int(state.get('requests',0))+1; save_state(state)

@app.get('/')
def index():
    if not current_user(): return redirect(url_for('login_page'))
    return send_from_directory(str(BASE),'index.html')

@app.get('/login')
def login_page():
    if current_user(): return redirect(url_for('index'))
    return render_template('login.html', google_enabled=bool(oauth))

@app.get('/auth/google')
def google_login():
    if not oauth: return 'Google login is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.',503
    return oauth.google.authorize_redirect(url_for('google_callback',_external=True))

@app.get('/auth/google/callback')
def google_callback():
    if not oauth: return redirect(url_for('login_page'))
    try:
        token=oauth.google.authorize_access_token(); info=token.get('userinfo') or oauth.google.parse_id_token(token)
        email=str(info.get('email','')).strip().lower()
        if not email.endswith('@gmail.com'): return 'A Gmail account is required.',403
        user={'email':email,'name':info.get('name',''),'picture':info.get('picture',''),'role':'user'}
        session['user']=user; save_user_access(user); return redirect(url_for('index'))
    except Exception as e:
        save_error_record('Google login error: '+str(e),request.path); return 'Google login failed. Check OAuth redirect URI and credentials.',500

@app.post('/auth/admin')
def admin_login():
    body=request.get_json(silent=True) or request.form
    if body.get('username')==ADMIN_USER and body.get('password')==ADMIN_PASS:
        session['user']={'email':ADMIN_USER,'name':'Administrator','role':'admin'}; return jsonify({'ok':True,'redirect':'/'})
    return jsonify({'error':'Invalid admin credentials'}),401

@app.get('/logout')
def logout(): session.clear(); return redirect(url_for('login_page'))

@app.get('/admin')
@login_required
def admin_page():
    if not is_admin(): abort(403)
    return render_template('admin.html')

@app.get('/api/admin/users')
@admin_required
def admin_users(): return jsonify({'users':load_json_file(USERS_FILE,[]),'errors':load_json_file(ERRORS_FILE,[])})

@app.get('/api/health')
def health(): return jsonify({'status':'ok','service':'A4X CLOUD','runtime':'render','time':now()})

@app.get('/api/state')
def get_state(): return jsonify(public_state())

@app.post('/api/settings/background')
def set_background():
    url=str((request.get_json(silent=True) or {}).get('url','')).strip()
    if url and not (url.startswith('https://') or url.startswith('http://')): return jsonify({'error':'Use a full http:// or https:// image URL'}),400
    state=load_state(); state['settings']['background_url']=url; log_event(state,'Updated background image URL'); save_state(state)
    return jsonify({'ok':True,'background_url':url})

@app.post('/api/plan')
def set_plan():
    plan=(request.get_json(silent=True) or {}).get('plan','free')
    if plan not in LIMITS:return jsonify({'error':'Invalid plan'}),400
    state=load_state(); state['plan']=plan; log_event(state,f'Plan changed to {plan.upper()}'); save_state(state); return jsonify(public_state())

@app.post('/api/projects')
def create_project():
    body=request.get_json(silent=True) or {}; name=str(body.get('name','')).strip(); runtime=str(body.get('runtime','Python'))
    if not name or len(name)>80:return jsonify({'error':'Project name must be 1–80 characters'}),400
    state=load_state(); lim=None if is_admin() else LIMITS.get(state['plan'],1)
    if lim is not None and len(state['projects'])>=lim:return jsonify({'error':'Project limit reached. Upgrade your plan to add another project.'}),403
    if any(p['name'].lower()==name.lower() for p in state['projects']):return jsonify({'error':'A project with that name already exists'}),409
    p={'id':str(uuid.uuid4()),'name':name,'runtime':runtime,'created':now(),'startup_file':'','startup_command':'','process_logs':[]}
    state['projects'].append(p); project_dir(p['id']); log_event(state,f'Created project {name}','success'); save_state(state); return jsonify(public_project(p)),201

@app.get('/api/projects/<project_id>')
def project_detail(project_id):
    state=load_state(); p=find(state['projects'],project_id)
    if not p:return jsonify({'error':'Project not found'}),404
    root=project_dir(project_id); return jsonify({'project':public_project(p),'tree':project_tree(root),'files':[f for f in state['files'] if f.get('project_id')==project_id]})

@app.delete('/api/projects/<project_id>')
def delete_project(project_id):
    stop_project_process(project_id); state=load_state(); p=find(state['projects'],project_id)
    if not p:return jsonify({'error':'Project not found'}),404
    shutil.rmtree(project_dir(project_id),ignore_errors=True)
    state['files']=[f for f in state['files'] if f.get('project_id')!=project_id]; state['projects']=[x for x in state['projects'] if x['id']!=project_id]
    log_event(state,f"Deleted project {p['name']}",'warning'); save_state(state); return jsonify({'ok':True})

@app.post('/api/projects/<project_id>/start')
def start_project(project_id):
    ok,msg=start_project_process(project_id); return jsonify({'ok':ok,'message':msg}),200 if ok else 400
@app.post('/api/projects/<project_id>/stop')
def stop_project(project_id):
    ok,msg=stop_project_process(project_id); return jsonify({'ok':ok,'message':msg}),200 if ok else 400
@app.post('/api/projects/<project_id>/restart')
def restart_project(project_id):
    stop_project_process(project_id); ok,msg=start_project_process(project_id); return jsonify({'ok':ok,'message':msg}),200 if ok else 400

@app.post('/api/projects/<project_id>/startup')
def set_startup(project_id):
    body=request.get_json(silent=True) or {}; state=load_state(); p=find(state['projects'],project_id)
    if not p:return jsonify({'error':'Project not found'}),404
    startup_file=safe_relative(body.get('startup_file','')); startup_command=str(body.get('startup_command','')).strip()
    if startup_file:
        path=(project_dir(project_id)/startup_file).resolve()
        if not path.exists() or path.suffix.lower()!='.py':return jsonify({'error':'Startup file must be an existing Python .py file'}),400
    if startup_command:
        try: shlex.split(startup_command)
        except Exception:return jsonify({'error':'Invalid startup command'}),400
    p['startup_file']=startup_file; p['startup_command']=startup_command
    log_event(state,f"Updated startup for {p['name']}"); save_state(state); return jsonify({'ok':True})

@app.post('/api/projects/<project_id>/deploy')
def deploy_project(project_id):
    state=load_state(); p=find(state['projects'],project_id)
    if not p:return jsonify({'error':'Project not found'}),404
    state['deploys']=int(state.get('deploys',0))+1;p['last_deployed_at']=now();log_event(state,f"Deploy recorded for {p['name']}",'success');save_state(state)
    return jsonify({'ok':True,'message':'Deploy recorded. On Render, nested projects share the main service and cannot each receive a separate public port.'})

@app.get('/api/projects/<project_id>/logs')
def project_logs(project_id):
    state=load_state();p=find(state['projects'],project_id)
    if not p:return jsonify({'error':'Project not found'}),404
    return jsonify({'logs':p.get('process_logs',[])[-500:]})

@app.post('/api/files')
def upload_files():
    project_id=request.form.get('project_id') or None; state=load_state(); files=request.files.getlist('files')
    if not project_id:return jsonify({'error':'Choose a project before uploading files'}),400
    if not find(state['projects'],project_id):return jsonify({'error':'Project not found'}),404
    if not files:return jsonify({'error':'No files selected'}),400
    root=project_dir(project_id); added=[]
    for f in files:
        if not f or not f.filename: continue
        rel=safe_relative(f.filename)
        if not rel: continue
        target=(root/rel).resolve();
        if root.resolve() not in target.parents: continue
        target.parent.mkdir(parents=True,exist_ok=True); f.save(str(target)); added.append(add_file_meta(state,project_id,rel,target,f.mimetype or 'application/octet-stream'))
    if not added:return jsonify({'error':'No valid files uploaded'}),400
    log_event(state,f'Uploaded {len(added)} file(s) to project','success');save_state(state);return jsonify({'files':added}),201

@app.post('/api/files/<file_id>/unzip')
def unzip_file(file_id):
    state=load_state(); f=find(state['files'],file_id)
    if not f:return jsonify({'error':'File not found'}),404
    if not f.get('project_id'):return jsonify({'error':'ZIP must belong to a project'}),400
    if not f['name'].lower().endswith('.zip'):return jsonify({'error':'Selected file is not a ZIP archive'}),400
    source=UPLOAD_DIR/f['stored_name']; root=project_dir(f['project_id'])
    if not source.exists():return jsonify({'error':'Uploaded ZIP is missing'}),404
    try:
        safe_extract(source,root); scan_project_files(state,f['project_id']); log_event(state,f"Unzipped {f['name']}",'success');save_state(state);return jsonify({'ok':True,'message':'ZIP extracted successfully'})
    except zipfile.BadZipFile:return jsonify({'error':'Invalid or corrupted ZIP file'}),400
    except Exception as e:return jsonify({'error':str(e)}),400

@app.delete('/api/files/<file_id>')
def delete_file(file_id):
    state=load_state();f=find(state['files'],file_id)
    if not f:return jsonify({'error':'File not found'}),404
    pid=f.get('project_id'); p=find(state['projects'],pid) if pid else None
    if p and p.get('startup_file')==f.get('path'):return jsonify({'error':'This is the startup file. Change startup first.'}),409
    path=UPLOAD_DIR/f['stored_name']
    try:
        if path.exists():path.unlink()
    except Exception as e:return jsonify({'error':str(e)}),500
    state['files']=[x for x in state['files'] if x['id']!=file_id];log_event(state,f"Deleted file {f['name']}",'warning');save_state(state);return jsonify({'ok':True})

@app.get('/api/files/<file_id>/download')
def download_file(file_id):
    state=load_state();f=find(state['files'],file_id)
    if not f:return jsonify({'error':'File not found'}),404
    path=UPLOAD_DIR/f['stored_name']
    if not path.exists():return jsonify({'error':'File missing'}),404
    return send_from_directory(str(path.parent),path.name,as_attachment=True,download_name=f['name'])

@app.post('/api/servers')
def create_server():
    b=request.get_json(silent=True) or {};name=str(b.get('name','')).strip();region=str(b.get('region','Unknown')).strip() or 'Unknown'
    if not name:return jsonify({'error':'Server name required'}),400
    state=load_state();s={'id':str(uuid.uuid4()),'name':name,'region':region,'running':False,'created':now()};state['servers'].append(s);log_event(state,f'Added server {name} in {region}','success');save_state(state);return jsonify(s),201
@app.post('/api/servers/<server_id>/<action>')
def server_action(server_id,action):
    if action not in ('start','stop'):return jsonify({'error':'Invalid action'}),400
    state=load_state();s=find(state['servers'],server_id)
    if not s:return jsonify({'error':'Server not found'}),404
    s['running']=action=='start';log_event(state,f"{action.title()}ed server {s['name']}");save_state(state);return jsonify({'ok':True})
@app.delete('/api/servers/<server_id>')
def delete_server(server_id):
    state=load_state();s=find(state['servers'],server_id)
    if not s:return jsonify({'error':'Server not found'}),404
    state['servers']=[x for x in state['servers'] if x['id']!=server_id];log_event(state,f"Deleted server {s['name']}",'warning');save_state(state);return jsonify({'ok':True})

@app.post('/api/domains')
def create_domain():
    name=str((request.get_json(silent=True) or {}).get('name','')).strip().lower()
    if not name or ' ' in name:return jsonify({'error':'Enter a valid domain name'}),400
    state=load_state();d={'id':str(uuid.uuid4()),'name':name,'status':'Pending DNS verification','created':now()};state['domains'].append(d);log_event(state,f'Added domain {name}');save_state(state);return jsonify(d),201
@app.delete('/api/domains/<domain_id>')
def delete_domain(domain_id):
    state=load_state();d=find(state['domains'],domain_id)
    if not d:return jsonify({'error':'Domain not found'}),404
    state['domains']=[x for x in state['domains'] if x['id']!=domain_id];log_event(state,f"Removed domain {d['name']}",'warning');save_state(state);return jsonify({'ok':True})

@app.get('/api/monitor')
def monitor():
    cleanup_finished();state=public_state()
    if psutil:
        cpu=psutil.cpu_percent(interval=None);mem=psutil.virtual_memory();disk=psutil.disk_usage(str(BASE));cpu_v=cpu;mem_used=mem.used;mem_total=mem.total;disk_used=disk.used;disk_total=disk.total
    else: cpu_v=mem_used=mem_total=disk_used=disk_total=0
    return jsonify({'uptime_seconds':int(time.time()-STARTED_AT),'requests':state['requests'],'deploys':state['deploys'],'running_projects':sum(1 for p in state['projects'] if p['running']),'cpu':cpu_v,'memory_used':mem_used,'memory_total':mem_total,'disk_used':disk_used,'disk_total':disk_total,'system':'online'})

@app.post('/api/logs/clear')
def clear_logs():
    state=load_state();state['logs']=[];save_state(state);return jsonify({'ok':True})
@app.post('/api/reset')
def reset_state():
    for pid in list(PROCESSES):stop_project_process(pid)
    state=json.loads(json.dumps(DEFAULT));state['created_at']=time.time();save_state(state);shutil.rmtree(UPLOAD_DIR,ignore_errors=True);UPLOAD_DIR.mkdir(exist_ok=True);return jsonify({'ok':True})

@app.post('/api/console')
def console():
    raw=str((request.get_json(silent=True) or {}).get('command','')).strip();cmd=raw.lower();state=public_state()
    if not raw:return jsonify({'ok':False,'output':'No command entered'}),400
    if cmd=='help':out='Commands: help, status, projects, deploy, clear, plan, time, start <project>, stop <project>, logs <project>. Project output streams after Start.'
    elif cmd=='status':out=f"Cloud: ONLINE\nProjects: {len(state['projects'])}\nRunning: {sum(1 for p in state['projects'] if p['running'])}"
    elif cmd=='projects':out='\n'.join(f"{'●' if p['running'] else '○'} {p['name']}" for p in state['projects']) or 'No projects'
    elif cmd=='plan':out=f"Plan: {'ADMIN / YEARLY+' if is_admin() else state['plan'].upper()} | Limit: {'Unlimited' if is_admin() or LIMITS.get(state['plan']) is None else LIMITS[state['plan']]}"
    elif cmd=='time':out=now()
    elif cmd=='deploy':state2=load_state();state2['deploys']=int(state2.get('deploys',0))+1;log_event(state2,'Console deploy command recorded');save_state(state2);out='Deploy command recorded. Use a project Deploy button for per-project action.'
    elif cmd=='clear':out='__CLEAR__'
    elif cmd.startswith('start '):
        name=raw[6:].strip().lower();p=next((x for x in state['projects'] if x['name'].lower()==name),None);out='Project not found' if not p else start_project_process(p['id'])[1]
    elif cmd.startswith('stop '):
        name=raw[5:].strip().lower();p=next((x for x in state['projects'] if x['name'].lower()==name),None);out='Project not found' if not p else stop_project_process(p['id'])[1]
    elif cmd.startswith('logs '):
        name=raw[5:].strip().lower();p=next((x for x in state['projects'] if x['name'].lower()==name),None);out='Project not found' if not p else '\n'.join(x.get('text','') for x in p.get('process_logs',[])[-50:]) or 'No process logs'
    else:out=f'Unknown command: {raw}. Type help.'
    return jsonify({'ok':True,'output':out})

@app.errorhandler(Exception)
def app_error(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e,HTTPException):return e
    save_error_record(repr(e),request.path);return jsonify({'error':'Internal server error'}),500
@app.errorhandler(413)
def too_large(e):return jsonify({'error':'Upload is too large. Maximum is 100 MB.'}),413
@app.get('/<path:path>')
def fallback(path):
    if path.startswith('public/'):return send_from_directory(str(BASE),path)
    return send_from_directory(str(BASE),'index.html')
