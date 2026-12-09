from flask import Flask, request, jsonify, render_template, redirect, send_file
import json, os, hashlib, re, time, copy, shutil

def make_hash(p): return hashlib.sha256(p.encode()).hexdigest()
app = Flask(__name__)
VERSION = "AfiyaDB v1.0.0"
BASE_DIR = "data"
CURRENT_DB = {"db": None}

# ===== AfiyaDB User Fix - START =====
# ইমেইল = ইউজার আইডি, গেস্ট নেই
BASE_ROOT = "data"
CURRENT_DB_BY_EMAIL = {}  # {"abir@gmail.com": "Animedb"}

def safe_email(email):
    return email.lower().strip().replace("@", "_").replace(".", "_").replace("+", "_")

def user_dir(email):
    # abir@gmail.com -> data/abir_gmail_com
    return os.path.join(BASE_ROOT, safe_email(email))
# ===== AfiyaDB User Fix - END =====
LAST_WARNINGS = []
TXN_BACKUP = {}
IN_TXN = {"on": False}
SAVEPOINTS = {}
LOCKED = {}  # table_name -> READ/WRITE
PREPARED = {}  # stmt_name -> sql
ROLES = {}  # role_name -> set(users)
TEMP_TABLES = set()
USER_VARS = {}  # @x = value

def poro(f):
    if not os.path.exists(f): return {}
    try:
        with open(f,'r',encoding='utf-8') as x: return json.load(x)
    except: return {}
def lekho(f,d):
    with open(f,'w',encoding='utf-8') as x: json.dump(d,x,indent=2,ensure_ascii=False)
def log_write(db,msg):
    if not db: return
    try:
        with open(os.path.join(BASE_DIR,db,f"{db}.log"),"a",encoding='utf-8') as f: f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except: pass
def afy_path(db,t): return os.path.join(BASE_DIR,db,f"{t}.afy")

def list_dbs():
    if not os.path.exists(BASE_DIR): return []
    seen = []
    for d in sorted(os.listdir(BASE_DIR)):
        if os.path.isdir(os.path.join(BASE_DIR,d)) and d not in seen:
            seen.append(d)
    return seen
        
def list_tables(db):
    p=os.path.join(BASE_DIR,db)
    if not os.path.exists(p): return []
    return sorted([f[:-4] for f in os.listdir(p) if f.endswith(".afy")])
def parse_meta_line(line):
    meta={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
    if not line or not line.startswith("META|"): return meta
    for part in line[5:].split("|"):
        if part.startswith("PK="): meta["pk"]=part[3:]
        elif part.startswith("UNIQUE="): meta["unique"]=[x for x in part[7:].split(",") if x]
        elif part.startswith("NOTNULL="): meta["notnull"]=[x for x in part[8:].split(",") if x]
        elif part.startswith("AUTO_INC="): meta["auto_inc"]=part[9:]
        elif part.startswith("DEFAULT="):
            for kv in part[8:].split(","):
                if ":" in kv:
                    k,v=kv.split(":",1); meta["defaults"][k]=v
        elif part.startswith("FK="):
            m=re.match(r"(\w+)->(\w+)\((\w+)\)", part[3:])
            if m: meta["fk"][m.group(1)]=(m.group(2),m.group(3))
    return meta
def meta_to_line(meta):
    parts=[]
    if meta.get("pk"): parts.append(f"PK={meta['pk']}")
    if meta.get("unique"): parts.append("UNIQUE="+",".join(meta["unique"]))
    if meta.get("notnull"): parts.append("NOTNULL="+",".join(meta["notnull"]))
    if meta.get("auto_inc"): parts.append(f"AUTO_INC={meta['auto_inc']}")
    if meta.get("defaults"): parts.append("DEFAULT="+",".join([f"{k}:{v}" for k,v in meta["defaults"].items()]))
    for col,(rt,rc) in meta.get("fk",{}).items(): parts.append(f"FK={col}->{rt}({rc})")
    return "META|"+"|".join(parts) if parts else "META|"
def read_afy(db,t):
    p=afy_path(db,t)
    if not os.path.exists(p): return None,None,None
    with open(p,'r',encoding='utf-8') as f: lines=f.read().splitlines()
    if not lines: return [],[],{"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
    cp=lines[0].split("|",1)[1] if "|" in lines[0] else ""
    cols=[]
    for c in cp.split(","):
        if ":" in c:
            n,ty=c.split(":",1); cols.append((n.strip(),ty.strip()))
        elif c.strip(): cols.append((c.strip(),"TEXT"))
    idx=1; meta={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
    if len(lines)>1 and lines[1].startswith("META|"):
        meta=parse_meta_line(lines[1]); idx=2
    rows=[]
    for line in lines[idx:]:
        if not line: continue
        vals=line.split("\x1f"); row={}
        for i,(cn,_) in enumerate(cols):
            v=vals[i] if i<len(vals) else "NULL"
            row[cn]=None if v=="NULL" else v
        rows.append(row)
    return cols,rows,meta
def write_afy(db,t,cols,rows,meta=None):
    if meta is None:
        _,_,meta=read_afy(db,t)
        if meta is None: meta={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
    os.makedirs(os.path.join(BASE_DIR,db),exist_ok=True)
    with open(afy_path(db,t),"w",encoding='utf-8') as f:
        f.write("AFY1|"+",".join([f"{n}:{ty}" for n,ty in cols])+"\n")
        f.write(meta_to_line(meta)+"\n")
        for r in rows: f.write("\x1f".join(["NULL" if r.get(c) is None else str(r.get(c)) for c,_ in cols])+"\n")
def parse_value(v):
    v=v.strip()
    if len(v)>=2 and v[0] in ("'",'"') and v[-1]==v[0]: return v[1:-1]
    return v
def sort_key(v):
    if v is None: return (1, '')
    s=str(v).strip()
    try: return (0, float(s))
    except: return (1, s.lower())    
def get_warnings(cols,row):
    warns=[]
    cmap={c:t for c,t in cols}
    for c,v in list(row.items()):
        if v is None: continue
        t=str(cmap.get(c,'')).upper()
        sv=str(v)
        if 'INT' in t and sv!='':
            try: int(float(sv))
            except: warns.append({'Level':'Warning','Code':'1366','Message':f"Incorrect integer value: '{sv}' for column '{c}'"}); row[c]='0'
        if 'VARCHAR' in t and '(' in t:
            try:
                lim=int(t.split('(')[1].split(')')[0])
                if len(sv)>lim:
                    warns.append({'Level':'Warning','Code':'1265','Message':f"Data truncated for column '{c}'"}); row[c]=sv[:lim]
            except: pass
    return warns    
def split_values(s):
    out=[];cur="";in_q=False;q="";dep=0
    for ch in s:
        if ch in ("'",'"'):
            if not in_q: in_q=True;q=ch
            elif ch==q: in_q=False
            cur+=ch
        elif ch=="(" and not in_q: dep+=1; cur+=ch
        elif ch==")" and not in_q: dep-=1; cur+=ch
        elif ch=="," and not in_q and dep==0: out.append(cur.strip());cur=""
        else: cur+=ch
    if cur.strip(): out.append(cur.strip())
    return out
def to_num(v):
    try:
        if v is None or v=="": return 0
        return float(v) if "." in str(v) else int(v)
    except: return 0
SYSTEM_DBS=["information_schema","mysql","performance_schema","sys"]
def init_system_dbs():
    os.makedirs(BASE_DIR,exist_ok=True)
    for db in SYSTEM_DBS:
        os.makedirs(os.path.join(BASE_DIR,db),exist_ok=True)
        open(os.path.join(BASE_DIR,db,f"{db}.log"),"a").close()
    E={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
    if "user" not in list_tables("mysql"): write_afy("mysql","user",[("Host","TEXT"),("User","TEXT"),("Password","TEXT"),("authentication_string","TEXT"),("account_locked","TEXT"),("password_expired","TEXT")],[{"Host":"localhost","User":"root","Password":"","authentication_string":"","account_locked":"N","password_expired":"N"}],E)
    else:
        _c,_r,_m=read_afy("mysql","user")
        if _c and len(_c)<6:
            _nr=[]
            for _x in _r: _nr.append({"Host":_x.get("Host","localhost"),"User":_x.get("User",""),"Password":_x.get("Password",""),"authentication_string":_x.get("Password",""),"account_locked":"N","password_expired":"N"})
            write_afy("mysql","user",[("Host","TEXT"),("User","TEXT"),("Password","TEXT"),("authentication_string","TEXT"),("account_locked","TEXT"),("password_expired","TEXT")],_nr,E)
    if "user_profile" not in list_tables("mysql"): write_afy("mysql","user_profile",[("User","TEXT"),("Host","TEXT"),("name","TEXT"),("occupation","TEXT")],[],E)
    if "tables" not in list_tables("information_schema"): write_afy("information_schema","tables",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT")],[],E)
    if "columns" not in list_tables("information_schema"): write_afy("information_schema","columns",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("COLUMN_NAME","TEXT"),("DATA_TYPE","TEXT")],[],E)
    if "schemata" not in list_tables("information_schema"): write_afy("information_schema","schemata",[("SCHEMA_NAME","TEXT")],[{"SCHEMA_NAME":d} for d in SYSTEM_DBS],E)
    if "version" not in list_tables("sys"): write_afy("sys","version",[("VERSION","TEXT")],[{"VERSION":VERSION}],E)
    if "events" not in list_tables("performance_schema"): write_afy("performance_schema","events",[("EVENT","TEXT"),("TIME","TEXT")],[],E)
    if "indexes" not in list_tables("information_schema"): write_afy("information_schema","indexes",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("INDEX_NAME","TEXT"),("COLUMN_NAME","TEXT")],[],E)
    if "views" not in list_tables("information_schema"): write_afy("information_schema","views",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("DEFINITION","TEXT")],[],E)
    if "constraints" not in list_tables("information_schema"): write_afy("information_schema","constraints",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("CONSTRAINT_TYPE","TEXT"),("COLUMN_NAME","TEXT"),("REFERENCED","TEXT")],[],E)
def sync_info_schema():
    try:
        tr=[];cr=[];sr=[];cons=[]
        for db in list_dbs():
            sr.append({"SCHEMA_NAME":db})
            for t in list_tables(db):
                if db in SYSTEM_DBS and t in ("tables","columns","schemata","user","version","events","indexes","views","constraints"): continue
                tr.append({"TABLE_SCHEMA":db,"TABLE_NAME":t})
                cols,_,meta=read_afy(db,t)
                for c,ty in (cols or []): cr.append({"TABLE_SCHEMA":db,"TABLE_NAME":t,"COLUMN_NAME":c,"DATA_TYPE":ty})
                if meta:
                    if meta.get("pk"): cons.append({"TABLE_SCHEMA":db,"TABLE_NAME":t,"CONSTRAINT_TYPE":"PRIMARY KEY","COLUMN_NAME":meta["pk"],"REFERENCED":""})
                    for u in meta.get("unique",[]): cons.append({"TABLE_SCHEMA":db,"TABLE_NAME":t,"CONSTRAINT_TYPE":"UNIQUE","COLUMN_NAME":u,"REFERENCED":""})
                    for fk,(rt,rc) in meta.get("fk",{}).items(): cons.append({"TABLE_SCHEMA":db,"TABLE_NAME":t,"CONSTRAINT_TYPE":"FOREIGN KEY","COLUMN_NAME":fk,"REFERENCED":f"{rt}({rc})"})
        E={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
        write_afy("information_schema","tables",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT")],tr,E)
        write_afy("information_schema","columns",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("COLUMN_NAME","TEXT"),("DATA_TYPE","TEXT")],cr,E)
        write_afy("information_schema","schemata",[("SCHEMA_NAME","TEXT")],sr,E)
        write_afy("information_schema","constraints",[("TABLE_SCHEMA","TEXT"),("TABLE_NAME","TEXT"),("CONSTRAINT_TYPE","TEXT"),("COLUMN_NAME","TEXT"),("REFERENCED","TEXT")],cons,E)
    except: pass
init_system_dbs(); sync_info_schema()
@app.route('/')
def index(): return render_template('index.html')
@app.route('/login')
def login_page(): return render_template('login.html')
@app.route('/signup')
def signup_page(): return render_template('signup.html')
@app.route('/profile')
def profile_page(): return render_template('profile.html')
@app.route('/database')
def database_page(): return render_template('database.html')
@app.route('/forgot')
def forgot_page(): return render_template('forgot.html')
@app.route('/settings')
def settings_page(): return render_template('profile.html')
@app.route('/<page>.html')
def html_fix(page):
    if page=='index': return redirect('/')
    return redirect('/'+page)
@app.route('/save-user',methods=['POST'])
def save_user():
    email=(request.form.get('email') or '').strip().lower()
    name=request.form.get('name') or ''; occ=request.form.get('occupation') or ''
    pw=make_hash(request.form.get('password') or '')
    if not email: return "Email দাও!"
    data=poro('user.json')
    if 'users' not in data: data={"app":"AfiyaDB","version":VERSION,"totalUsers":0,"users":[]}
    for u in data['users']:
        if u['email'].lower()==email: return "এই Email দিয়ে already account আছে!"
    data['users'].append({"name":name,"email":email,"password":pw,"occupation":occ})
    data['totalUsers']=len(data['users']); lekho('user.json',data)
    cols,rows,_=read_afy("mysql","user")
    rows.append({"Host":"localhost","User":email,"Password":pw,"authentication_string":pw,"account_locked":"N","password_expired":"N"}); write_afy("mysql","user",cols,rows)
    cols2,rows2,_=read_afy("mysql","user_profile")
    rows2.append({"User":email,"Host":"localhost","name":name,"occupation":occ}); write_afy("mysql","user_profile",cols2,rows2)
    return redirect('/login')
@app.route('/check-login',methods=['POST'])
def check_login():
    data=poro('user.json'); email=(request.form.get('email') or '').strip().lower(); pw=request.form.get('password') or ''
    for u in data.get('users',[]):
        if u['email'].lower()==email and u['password']==make_hash(pw):
            cols,rows,_=read_afy("mysql","user")
            if not any(r.get("User","").lower()==email for r in rows):
                rows.append({"Host":"localhost","User":email,"Password":u['password'],"authentication_string":u['password'],"account_locked":"N","password_expired":"N"}); write_afy("mysql","user",cols,rows)
            return jsonify({"success":True,"name":u['name'],"email":u['email'],"occupation":u['occupation']})
    return jsonify({"success":False,"message":"Email / Password ভুল!"})
@app.route('/reset-password',methods=['POST'])
def reset_password():
    email=(request.form.get('email') or '').strip().lower(); old=request.form.get('old_password') or request.form.get('password') or ''; new=(request.form.get('new_password') or '').strip()
    if not email or not new: return jsonify({"success":False,"message":"Email আর নতুন Password দুটোই দাও!"})
    data=poro('user.json'); found=False
    for u in data.get('users',[]):
        if u['email'].lower()==email:
            if old and u['password']!=make_hash(old): return jsonify({"success":False,"message":"পুরনো Password ভুল!"})
            u['password']=make_hash(new); found=True
    if not found: return jsonify({"success":False,"message":"এই Email দিয়ে কোনো Account নেই!"})
    lekho('user.json',data)
    cols,rows,_=read_afy("mysql","user")
    for r in rows:
        if r.get("User","").lower()==email: r["Password"]=make_hash(new); r["authentication_string"]=make_hash(new); r["password_expired"]="N"
    write_afy("mysql","user",cols,rows)
    return jsonify({"success":True,"message":"Password বদলে গেছে!"})
@app.route('/delete-account', methods=['POST'])
def delete_account():
    import shutil
    data = request.get_json() or {}
    email = (data.get('email') or '').strip().lower()
    if not email:
        return jsonify({'success': False, 'message': 'Email missing'})
    # 1. User folder delete - data/abir_gmail_com
    folder = user_dir(email)
    if os.path.exists(folder):
        shutil.rmtree(folder)
    # 2. user.json + mysql.user + mysql.user_profile, ৩ জায়গা থেকেই delete
    users_data = poro('user.json')
    users_data['users'] = [u for u in users_data.get('users', []) if u.get('email','').lower() != email]
    users_data['totalUsers'] = len(users_data['users'])
    lekho('user.json', users_data)
    cols,rows,_=read_afy("mysql","user"); rows=[r for r in rows if r.get("User","").lower()!=email]; write_afy("mysql","user",cols,rows)
    cols2,rows2,_=read_afy("mysql","user_profile"); rows2=[r for r in rows2 if r.get("User","").lower()!=email]; write_afy("mysql","user_profile",cols2,rows2)
    # 3. Memory থেকে সরানো
    if email in CURRENT_DB_BY_EMAIL:
        del CURRENT_DB_BY_EMAIL[email]
    return jsonify({'success': True})
@app.route('/save-database',methods=['POST'])
def save_database():
    db=(request.form.get('db_name') or '').strip()
    if not db: return jsonify({"success":False,"message":"Database নাম দাও!"})
    if db in list_dbs(): return jsonify({"success":False,"message":"এই Database already আছে!"})
    os.makedirs(os.path.join(BASE_DIR,db),exist_ok=True); open(os.path.join(BASE_DIR,db,f"{db}.log"),"a").close(); sync_info_schema()
    return jsonify({"success":True,"message":"Database Save হয়েছে!"})
@app.route('/save-table',methods=['POST'])
def save_table():
    db=request.form.get('db_name'); tn=request.form.get('table_name'); cols=[c.strip() for c in request.form.get('columns','').split(',') if c.strip()]
    if not db or not tn: return jsonify({"success":False,"message":"Database আর Table এর নাম দাও!"})
    if db not in list_dbs(): return jsonify({"success":False,"message":"Database পাওয়া যায়নি!"})
    if tn in list_tables(db): return jsonify({"success":False,"message":"এই Table already আছে!"})
    write_afy(db,tn,[(c,"TEXT") for c in cols],[],{"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}); sync_info_schema()
    return jsonify({"success":True,"message":"Table Save হয়েছে!"})
@app.route('/save-row',methods=['POST'])
def save_row():
    db=request.form.get('db_name'); tn=request.form.get('table_name'); rd=request.form.get('row') or ''
    cols,rows,meta=read_afy(db,tn)
    if cols is None: return jsonify({"success":False,"message":"Database / Table পাওয়া যায়নি!"})
    vals=[v.strip() for v in rd.split(',')]; row={}
    for i,(c,_) in enumerate(cols):
        if i<len(vals): row[c]=vals[i]
    err=check_insert(db,tn,cols,rows,meta,row)
    if err: return jsonify({"success":False,"message":err})
    rows.append(row); write_afy(db,tn,cols,rows,meta)
    return jsonify({"success":True,"message":"Row Save হয়েছে!"})
def check_insert(db,tn,cols,rows,meta,row):
    if meta.get("auto_inc"):
        col=meta["auto_inc"]
        if not row.get(col):
            mx=0
            for r in rows:
                try: mx=max(mx,int(r.get(col) or 0))
                except: pass
            row[col]=str(mx+1)
    for k,v in meta.get("defaults",{}).items():
        if not row.get(k): row[k]=v
    for c in meta.get("notnull",[]):
        if c not in row: return f"ERROR 1364 (HY000): Field '{c}' doesn't have a default value"
        if row.get(c) is None or str(row.get(c))=="": return f"ERROR 1048 (23000): Column '{c}' cannot be null"
    if meta.get("pk"):
        pk=meta["pk"]
        if row.get(pk) is None or str(row.get(pk))=="": return f"ERROR 1048 (23000): Column '{pk}' cannot be null"
        for r in rows:
            if str(r.get(pk))==str(row.get(pk)): return f"ERROR 1062 (23000): Duplicate entry '{row.get(pk)}' for key 'PRIMARY'"
    for u in meta.get("unique",[]):
        if row.get(u) is None: continue
        for r in rows:
            if str(r.get(u))==str(row.get(u)): return f"ERROR 1062 (23000): Duplicate entry '{row.get(u)}' for key '{u}'"
    for fk,(rt,rc) in meta.get("fk",{}).items():
        v=row.get(fk)
        if v is None or str(v)=="": continue
        _,rrows,_=read_afy(db,rt)
        if rrows is None: return f"ERROR 1146 (42S02): Table '{db}.{rt}' doesn't exist"
        if not any(str(rr.get(rc))==str(v) for rr in rrows): return f"ERROR 1452 (23000): Cannot add or update a child row: a foreign key constraint fails"                                
    return None
    
@app.route('/save-feedback', methods=['POST'])
def save_feedback():
    try:
        d = request.get_json() or {}
        name = (d.get('name') or 'Anonymous').strip()
        typ = d.get('type') or 'Feedback'
        msg = (d.get('message') or '').strip()
        if not msg:
            return jsonify({"success": False, "message": "Message লেখো!"})
        data = poro('feedback.json')
        if 'feedbacks' not in data: data = {"app": "AfiyaDB", "feedbacks": []}
        data['feedbacks'].insert(0, {"name": name, "type": typ, "message": msg, "time": time.strftime('%d-%m-%Y %H:%M:%S')})
        lekho('feedback.json', data)
        return jsonify({"success": True, "message": "Feedback পাঠানো হয়েছে!"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})

@app.route('/get-feedbacks')
def get_feedbacks():
    data = poro('feedback.json')
    return jsonify({"success": True, "total": len(data.get('feedbacks', [])), "feedbacks": data.get('feedbacks', [])})

@app.route('/feedbacks')
def feedbacks_page():
    # তুমি দেখার জন্য - ব্রাউজারে /feedbacks খুললেই সব দেখবে
    data = poro('feedback.json')
    html = "<h2 style='font-family:Arial'>AfiyaDB - Feedbacks (" + str(len(data.get('feedbacks', []))) + ")</h2>"
    for f in data.get('feedbacks', []):
        html += f"<div style='border:1px solid #ccc;padding:12px;margin:10px;border-radius:10px;font-family:Arial'><b>{f.get('type')} - {f.get('name')}</b><br><small>{f.get('time')}</small><p>{f.get('message')}</p></div>"
    return html    
    
@app.route('/get-tables')
def get_tables():
    global BASE_DIR
    email=(request.args.get('email') or '').strip().lower()
    if not email:
        return jsonify({"app":"AfiyaDB","version":VERSION,"totalDatabases":0,"totalTables":0,"databases":[]})
    os.makedirs(user_dir(email), exist_ok=True)
    BASE_DIR = user_dir(email)
    CURRENT_DB["db"] = CURRENT_DB_BY_EMAIL.get(email)
    init_system_dbs()
    dbs=[]
    for db in list_dbs():
        ts=[]
        for t in list_tables(db):
            cols,rows,meta=read_afy(db,t)
            cols_full=[]
            for c,ty in (cols or []):
                cols_full.append({"name":c,"type":ty,"pk":(meta.get("pk")==c),"ai":(meta.get("auto_inc")==c),"nn":(c in meta.get("notnull",[]) or meta.get("pk")==c)})
            # AI ঠিক করলাম - সবচেয়ে বড় id + 1, নাহলে আবার 1 থেকে শুরু হবে
            ai_val = 1
            if meta.get("auto_inc"):
                try:
                    mx = 0
                    for r in (rows or []):
                        mx = max(mx, int(r.get(meta["auto_inc"]) or 0))
                    ai_val = mx + 1
                except: ai_val = 1
            ts.append({"name":t,"columns":[c for c,_ in (cols or [])],"cols":cols_full,"rows":rows or [],"ai":ai_val})
        dbs.append({"name":db,"owner":"","tables":ts})
    res = jsonify({"app":"AfiyaDB","version":VERSION,"totalDatabases":len(dbs),"totalTables":sum(len(d["tables"]) for d in dbs),"databases":dbs})
    CURRENT_DB_BY_EMAIL[email] = CURRENT_DB["db"]
    BASE_DIR = BASE_ROOT
    return res
    
@app.route('/save-tables',methods=['POST'])
def save_tables():
    global BASE_DIR
    data=request.get_json() or {}
    email=(data.get('email') or '').strip().lower()
    if not email:
        return jsonify({"success":False,"message":"Please login first - Guest not allowed"})
    if not data or 'databases' not in data:
        return jsonify({"success":False,"message":"Wrong data!"})
    os.makedirs(user_dir(email), exist_ok=True)
    BASE_DIR = user_dir(email)
    CURRENT_DB["db"] = CURRENT_DB_BY_EMAIL.get(email)
    init_system_dbs()
    for db in data.get('databases',[]):
        if not db.get('name'): continue
        # সিস্টেম ডাটাবেসে হাত দেবে না, ওইগুলো আগের মতোই থাকবে
        if db['name'] in SYSTEM_DBS: continue
        os.makedirs(os.path.join(BASE_DIR,db['name']),exist_ok=True)
        # টার্মিনাল থেকে যে টেবিলগুলো এসেছে, সেগুলোর নাম রাখছি
        coming_tables = [t.get('name') for t in db.get('tables',[])]
        # যেই টেবিল ডিলিট করা হয়েছে, তার .afy ফাইলটাও ডিলিট করছি, নাহলে ফিরে আসবে
        for old_t in list_tables(db['name']):
            if old_t not in coming_tables:
                try: os.remove(afy_path(db['name'], old_t))
                except: pass
        for t in db.get('tables',[]):
            if not t.get('name'): continue
            cols_list = []
            meta = {"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
            # পুরনো meta থাকলে আগে নিয়ে নিচ্ছি, যাতে FK / UNIQUE হারিয়ে না যায়
            _,_,old_meta = read_afy(db['name'], t.get('name'))
            if old_meta: meta = old_meta
            # নতুন PK / AI / NOT NULL বসাচ্ছি
            meta["pk"] = None
            meta["auto_inc"] = None
            meta["notnull"] = []
            if t.get('cols'):
                for c in t.get('cols',[]):
                    if isinstance(c, dict):
                        cname = c.get('name')
                        ctype = c.get('type','TEXT')
                        cols_list.append((cname, ctype))
                        if c.get('pk'): meta["pk"] = cname
                        if c.get('ai'): meta["auto_inc"] = cname
                        if c.get('nn'): meta["notnull"].append(cname)
                    else:
                        cols_list.append((str(c).split(' ')[0], "TEXT"))
            else:
                # cols না থাকলে columns থেকে শুধু নাম নিচ্ছি, আর PK খুঁজছি
                for c in t.get('columns',[]):
                    cs = str(c)
                    cname = cs.split(' ')[0]
                    ctype = cs.split(' ')[1] if len(cs.split(' ')) > 1 else "TEXT"
                    cols_list.append((cname, ctype))
                    if "PRIMARY KEY" in cs.upper(): meta["pk"] = cname
                    if "AUTO_INCREMENT" in cs.upper(): meta["auto_inc"] = cname
                    if "NOT NULL" in cs.upper(): meta["notnull"].append(cname)
            # ai কাউন্টার - rows থেকে সবচেয়ে বড় id + 1
            # এটা না করলে AUTO_INCREMENT আবার 1 থেকে শুরু হবে
            write_afy(db['name'], t.get('name'), cols_list, t.get('rows',[]), meta)
    sync_info_schema()
    CURRENT_DB_BY_EMAIL[email] = CURRENT_DB["db"]
    BASE_DIR = BASE_ROOT
    return jsonify({"success":True})
    
def build_dump(fdb=None,ft=None):
    sql = "-- " + VERSION + " Dump\n\n"
    for db in list_dbs():
        if fdb and db != fdb:
            continue
        sql += "CREATE DATABASE " + db + ";\n"
        sql += "USE " + db + ";\n"
        for t in list_tables(db):
            if ft and t != ft:
                continue
            cols,rows,meta = read_afy(db,t)
            col_defs = ", ".join([c + " " + ty for c,ty in (cols or [])])
            sql += "CREATE TABLE " + t + " (" + col_defs + ");\n"
            for r in (rows or []):
                vals = []
                for c,_ in (cols or []):
                    v = r.get(c,'')
                    if v is None:
                        vals.append("NULL")
                    else:
                        vals.append("'" + str(v).replace("'", "\\'") + "'")
                sql += "INSERT INTO " + t + " VALUES (" + ", ".join(vals) + ");\n"
        sql += "\n"
    return sql        
    
@app.route('/mysqldump-all')
def mysqldump_all():
    with open("all_databases.sql",'w',encoding='utf-8') as f: f.write(build_dump())
    return send_file("all_databases.sql",as_attachment=True)
@app.route('/run-command',methods=['POST'])
def run_command():
    cmd=(request.form.get('command') or '').strip()
    if not cmd.startswith('mysqldump'): return jsonify({"success":False,"message":"এই কমান্ডটা চিনতে পারলাম না!"})
    parts=cmd.split()
    if '--all-databases' in cmd:
        with open("all_databases.sql",'w',encoding='utf-8') as f: f.write(build_dump())
        return send_file("all_databases.sql",as_attachment=True)
    if len(parts)>=5:
        db=parts[4]
        if len(parts)>=6 and parts[5]!='>':
            with open(f"{parts[5]}.sql",'w',encoding='utf-8') as f: f.write(build_dump(db,parts[5]))
            return send_file(f"{parts[5]}.sql",as_attachment=True)
        else:
            with open(f"{db}.sql",'w',encoding='utf-8') as f: f.write(build_dump(db,None))
            return send_file(f"{db}.sql",as_attachment=True)
    return jsonify({"success":False,"message":"Command ঠিক করে লেখো!"})
    
@app.route('/get-commands')
def get_commands():
    data=poro('afiyadb_commands.json'); cmds=data.get('commands',[]) if isinstance(data,dict) else []
    return jsonify({"version":VERSION,"total":len(cmds),"total_commands":len(cmds),"commands":cmds})

ALL_78=["CREATE DATABASE","DROP DATABASE","SHOW DATABASES","USE","CREATE TABLE","DROP TABLE","ALTER TABLE","RENAME TABLE","TRUNCATE TABLE","SHOW TABLES","SHOW COLUMNS","DESCRIBE","SHOW CREATE TABLE","CREATE INDEX","DROP INDEX","SHOW INDEX","CREATE VIEW","DROP VIEW","SHOW VIEWS","INSERT","REPLACE","INSERT SELECT","SELECT","SELECT DISTINCT","SELECT COUNT","SELECT SUM","SELECT AVG","SELECT MIN","SELECT MAX","SELECT WHERE","SELECT LIKE","SELECT IN","SELECT BETWEEN","SELECT IS NULL","SELECT AND OR","SELECT NOT","SELECT ORDER BY","SELECT LIMIT","SELECT OFFSET","SELECT GROUP BY","SELECT HAVING","SELECT JOIN INNER","SELECT JOIN LEFT","SELECT JOIN RIGHT","SELECT JOIN CROSS","SELECT UNION","SELECT UNION ALL","SELECT CASE WHEN","SELECT CONCAT","UPDATE","DELETE","CREATE USER","DROP USER","SHOW USERS","GRANT","REVOKE","SHOW GRANTS","SET PASSWORD","ALTER USER","BEGIN","COMMIT","ROLLBACK","START TRANSACTION","SAVEPOINT","SHOW VARIABLES","SHOW STATUS","SHOW PROCESSLIST","SHOW ERRORS","SHOW WARNINGS","SELECT VERSION","SELECT DATABASE","SELECT USER","SELECT NOW","SELECT CURDATE","FLUSH TABLES","LOCK TABLES","UNLOCK TABLES","EXPLAIN","ANALYZE TABLE","OPTIMIZE TABLE","CHECK TABLE","REPAIR TABLE","BACKUP","RESTORE","MYSQLDUMP","SHOW ENGINES","SHOW CHARSET","HELP","LIST","RUN","KILL","SHOW FULL TABLES","SHOW TABLE STATUS","CREATE TABLE AS SELECT","ALTER MODIFY","ALTER RENAME COLUMN"]

def check_where(row, cond):
    cond=cond.strip().replace("`","").replace('"',"")
    # FIX: HAVING COUNT(*) / SUM() / AVG() - '(' দেখে ভাঙার আগেই ধরা
    _hm=re.match(r"(COUNT|SUM|AVG|MIN|MAX)\((\*|\w+)\)\s*(>=|<=|>|<|=|!=)\s*([0-9.]+)", cond, re.I)
    if _hm:
        _key=f"{_hm.group(1).upper()}({_hm.group(2).upper()})"
        _val=None
        for _k,_v in row.items():
            if str(_k).upper()==_key:
                _val=_v; break
        if _val is None: return False
        try: _lv=float(_val); _rv=float(_hm.group(4))
        except: return False
        _op=_hm.group(3)
        return _lv>_rv if _op==">" else _lv>=_rv if _op==">=" else _lv<_rv if _op=="<" else _lv<=_rv if _op=="<=" else _lv==_rv if _op=="=" else _lv!=_rv
    m=re.match(r"(\w+)\s+NOT\s+IN\s*\((.+)\)\s*$",cond,re.I)
    if m:
        col=m.group(1); rv=str(row.get(col,""))
        vals=[v.strip().strip("'\"") for v in m.group(2).split(",")]
        return rv not in vals
    m=re.match(r"(\w+)\s+IN\s*\((.+)\)\s*$",cond,re.I)
    if m:
        col=m.group(1); rv=str(row.get(col,""))
        vals=[v.strip().strip("'\"") for v in m.group(2).split(",")]
        return rv in vals
    while "(" in cond:
        m=re.search(r"\(([^()]+)\)", cond)
        if not m: break
        pre=cond[:m.start()]
        mm2=re.search(r"(\w+)\s+((?:NOT\s+)?IN)\s*$", pre, re.I)
        if mm2:
            col=mm2.group(1); is_not="NOT" in mm2.group(2).upper()
            vals=[v.strip().strip("'\"") for v in m.group(1).split(",")]
            res=(str(row.get(col,"")) in vals)
            if is_not: res=not res
            cond=pre[:mm2.start()]+("1=1" if res else "1=0")+cond[m.end():]
        else:
            inner=check_where(row, m.group(1))
            cond=cond[:m.start()]+("1=1" if inner else "1=0")+cond[m.end():]
        if cond.strip() in ("1=1","1=0"): return cond.strip()=="1=1"
    if re.match(r"NOT\s+", cond, re.I):
        return not check_where(row, re.sub(r"^NOT\s+", "", cond, flags=re.I))
    # BETWEEN এর AND কে ভাঙা যাবে না, তাই আগে বাঁচিয়ে রাখো
    # Marks BETWEEN 300 AND 400 -> Marks BETWEEN 300 __BAND__ 400
    cond2 = re.sub(r'(\w+\s+BETWEEN\s+.+?)\s+AND\s+(.+?)(?=\s+AND\s+|\s+OR\s+|$)', r'\1 __BAND__ \2', cond, flags=re.I)
    has_between = '__BAND__' in cond2
    if re.search(r'\s+OR\s+',cond2,re.I):
        parts = re.split(r'\s+OR\s+',cond2,flags=re.I)
        parts = [p.replace('__BAND__','AND') for p in parts]
        return any(check_where(row,p) for p in parts)
    if re.search(r'\s+AND\s+',cond2,re.I):
        parts = re.split(r'\s+AND\s+',cond2,flags=re.I)
        parts = [p.replace('__BAND__','AND') for p in parts]
        return all(check_where(row,p) for p in parts)
    cond = cond2.replace('__BAND__','AND')
    if cond.strip()=="1=1": return True
    if cond.strip()=="1=0": return False
    m=re.match(r"(\w+)\s+IS\s+NOT\s+NULL",cond,re.I)
    m=re.match(r"(\w+)\s+IS\s+NOT\s+NULL",cond,re.I)
    if m: return row.get(m.group(1)) is not None and str(row.get(m.group(1)))!=""
    m=re.match(r"(\w+)\s+IS\s+NULL",cond,re.I)
    if m: return row.get(m.group(1)) is None or str(row.get(m.group(1)))==""
    m=re.match(r"(\w+)\s+NOT\s+LIKE\s+'?([^']+)'?",cond,re.I)
    if m:
        pat=m.group(2).replace("%",".*").replace("_","."); return not re.match(f"^{pat}$",str(row.get(m.group(1),"")),re.I)
    m=re.match(r"(\w+)\s+LIKE\s+'?([^']+)'?",cond,re.I)
    if m:
        pat=m.group(2).replace("%",".*").replace("_","."); return bool(re.match(f"^{pat}$",str(row.get(m.group(1),"")),re.I))
    m=re.match(r"(\w+)\s+NOT\s+IN\s*\((.+)\)\s*$",cond,re.I)
    if m:
        vals=[parse_value(v) for v in split_values(m.group(2))]; return str(row.get(m.group(1))) not in [str(v) for v in vals]
    m=re.match(r"(\w+)\s+IN\s*\((.+)\)\s*$",cond,re.I)
    if m:
        vals=[parse_value(v) for v in split_values(m.group(2))]; return str(row.get(m.group(1))) in [str(v) for v in vals]
    m=re.match(r"(\w+)\s+BETWEEN\s+(.+?)\s+AND\s+(.+)",cond,re.I)
    if m:
        try: return to_num(parse_value(m.group(2)))<=to_num(row.get(m.group(1)))<=to_num(parse_value(m.group(3)))
        except: return False
    m=re.match(r"(\w+)\s*(>=|<=|!=|<>|=|>|<)\s*(.+)",cond)
    if m:
        col,op,val=m.group(1),m.group(2),parse_value(m.group(3)); rv=row.get(col)
        if op=="=": return str(rv)==str(val)
        if op in ("!=","<>"): return str(rv)!=str(val)
        try:
            a=float(rv); b=float(val)
        except:
            a=str(rv); b=str(val)
        if op==">": return a>b
        if op=="<": return a<b
        if op==">=": return a>=b
        if op=="<=": return a<=b
    if cond.strip()=="1=1": return True
    if cond.strip()=="1=0": return False
    return True

def eval_expr(row, expr):
    expr=expr.strip().replace("`","").replace('"',"")
    m=re.match(r"CASE\s+WHEN\s+(.+?)\s+THEN\s+'?([^']+)'?\s+ELSE\s+'?([^']+)'?\s+END", expr, re.I|re.S)
    if m: return m.group(2) if check_where(row, m.group(1)) else m.group(3)
    m=re.match(r"COALESCE\((\w+),\s*'([^']+)'\)", expr, re.I)
    if m:
        v=row.get(m.group(1)); return v if v not in (None,"") else m.group(2)
    m=re.match(r"IFNULL\((\w+),\s*'([^']+)'\)", expr, re.I)
    if m:
        v=row.get(m.group(1)); return v if v not in (None,"") else m.group(2)
    m=re.match(r"CONCAT\((.+)\)", expr, re.I)
    if m:
        out=""
        for p in split_values(m.group(1)):
            p=p.strip()
            if p.startswith("'"): out+=parse_value(p)
            else: out+=str(row.get(p,""))
        return out
    m=re.match(r"UPPER\((\w+)\)", expr, re.I)
    if m: return str(row.get(m.group(1),"")).upper()
    m=re.match(r"LOWER\((\w+)\)", expr, re.I)
    if m: return str(row.get(m.group(1),"")).lower()
    m=re.match(r"LENGTH\((\w+)\)", expr, re.I)
    if m: return len(str(row.get(m.group(1),"")))
    # গাণিতিক: Marks+10, 10+5*2, (10+5)*2, Marks%3
    if any(op in expr for op in ['+','-','*','/','%','(']):
        try:
            e = expr
            for col in sorted(row.keys(), key=len, reverse=True):
                e = re.sub(r'\b'+re.escape(col)+r'\b', str(to_num(row.get(col))), e)
            if re.match(r'^[\d\s\.\+\-\*\/\%\(\)]+$', e):
                v = eval(e, {"__builtins__": {}})
                return int(v) if isinstance(v, float) and v.is_integer() else v
        except:
            pass
    return row.get(expr, expr)
@app.route('/download-sql/<fname>')
def download_sql(fname):
    return send_file(fname, as_attachment=True)
@app.route('/execute',methods=['POST'])
def execute():
    global BASE_DIR
    data=request.get_json() or {}; cmd=(data.get('command') or '').strip()
    email=(data.get('email') or '').strip().lower()
    if not email:
        return jsonify({"success":False,"message":"Please login first - Guest not allowed","current_db":None})
    if not cmd:
        return jsonify({"success":False,"message":"Empty command","current_db":CURRENT_DB_BY_EMAIL.get(email)})
    # এই ইউজারের ফোল্ডারে ঢুকে যাও
    os.makedirs(user_dir(email), exist_ok=True)
    BASE_DIR = user_dir(email)
    CURRENT_DB["db"] = CURRENT_DB_BY_EMAIL.get(email)
    init_system_dbs()
    try: 
        res = execute_inner(cmd)
    finally:
        # এই ইউজারের DB মনে রেখে, আবার রুটে ফিরে যাও
        CURRENT_DB_BY_EMAIL[email] = CURRENT_DB["db"]
        BASE_DIR = BASE_ROOT
    return res
def format_rows(cols,rows,sec):
    if not cols:
        return f"Empty set ({sec} sec)"
    cnames=[c for c,_ in cols] if isinstance(cols[0],tuple) else cols
    # NULL -> NULL লেখা, বাকি সব str
    data=[]
    for r in rows:
        line=[]
        for c in cnames:
            v=r.get(c,'') if isinstance(r,dict) else ''
            if v is None:
                v="NULL"
            line.append(str(v))
        data.append(line)
    # প্রতিটা কলামের চওড়া = সবচেয়ে বড় লেখাটা
    widths=[]
    for i,c in enumerate(cnames):
        w=len(str(c))
        for line in data:
            w=max(w,len(line[i]))
        widths.append(w)
    sep="+"+"+".join(["-"*(w+2) for w in widths])+"+"
    def one_row(cells):
        return "| "+" | ".join([str(cells[i]).ljust(widths[i]) for i in range(len(cnames))])+" |"
    out=[sep, one_row(cnames), sep]
    for line in data:
        out.append(one_row(line))
    out.append(sep)
    if not data:
        out=[sep, one_row(cnames), sep, sep]
        return "\n".join(out)+f"\nEmpty set ({sec} sec)"
    n = len(data)
    w = "row" if n == 1 else "rows"
    out.append(f"{n} {w} in set ({sec} sec)")
    return "\n".join(out)
    
def execute_inner(cmd):
    t0=time.time(); sec=lambda: f"{time.time()-t0:.2f}"; cmd=re.sub(r'\s+', ' ', cmd).strip(); cmd=re.sub(r'(?i)\bSELECT\*', 'SELECT *', cmd); cmd=re.sub(r'(?i)\*\s*FROM', '* FROM', cmd); cmd=re.sub(r'(?i)\bFROM(\w)', r'FROM \1', cmd); up=cmd.strip().upper().rstrip(';')
    def qok(n, warn=0, dup=0, rec=None):
        w = "row" if n==1 else "rows"
        s = f"Query OK, {n} {w} affected"
        if warn: s += f", {warn} warning" if warn==1 else f", {warn} warnings"
        s += f" ({sec()} sec)"
        if rec is not None:
            s += f"\nRecords: {rec}  Duplicates: {dup}  Warnings: {warn}"
        return s
    if not up.startswith('SHOW WARNINGS') and not up.startswith('SHOW ERRORS'): LAST_WARNINGS.clear()   
    if up.startswith('MYSQLDUMP'):
        # আসল MariaDB সিনট্যাক্স: mysqldump [options] [db] [table] > file.sql
        raw = cmd.replace(';','')
        # > file.sql আলাদা করো
        fname = None
        if '>' in raw:
            raw, fname = raw.split('>', 1)
            fname = fname.strip().strip('"').strip("'")
            if not fname.endswith('.sql'):
                fname += '.sql'
        toks = raw.split()
        # toks[0] = mysqldump, বাকি গুলো অপশন
        toks = toks[1:]
        is_all = False
        is_multi = False
        no_data = False
        no_create = False
        names = []
        i = 0
        while i < len(toks):
            tk = toks[i]
            if tk == '--all-databases':
                is_all = True
            elif tk == '--databases':
                is_multi = True
            elif tk == '--no-data':
                no_data = True
            elif tk == '--no-create-info':
                no_create = True
            elif tk in ('-u','--user','-h','--host','-P','--port'):
                i += 1  # পরেরটা root / localhost, ওইটা বাদ দাও
            elif tk in ('-p','--password') or tk.startswith('--password=') or tk.startswith('--user=') or tk.startswith('--host=') or tk.startswith('--port='):
                pass # পাসওয়ার্ড লাগে না, শুধু ইগনোর করো
            elif tk.startswith('-'):
                pass # -p, --single-transaction এর মতো বাকি অপশন ইগনোর
            elif tk in ('root','localhost','127.0.0.1','3306'):
                pass
            else:
                names.append(tk.replace('`',''))
            i += 1
    
        # কোন ডিবি / টেবিল?
        sql_txt = ""
        if is_all:
            sql_txt = build_dump()
            if not fname: fname = "all_databases.sql"
        elif is_multi:
            # mysqldump --databases Animedb mysql
            sql_txt = ""
            for db in names:
                sql_txt += build_dump(db, None)
            if not fname: fname = "databases.sql"
        elif len(names) >= 2:
            # mysqldump Animedb anime
            sql_txt = build_dump(names[0], names[1])
            if not fname: fname = f"{names[1]}.sql"
        elif len(names) == 1:
            # mysqldump Animedb
            sql_txt = build_dump(names[0], None)
            if not fname: fname = f"{names[0]}.sql"
        else:
            if CURRENT_DB["db"]:
                sql_txt = build_dump(CURRENT_DB["db"], None)
                if not fname: fname = f"{CURRENT_DB['db']}.sql"
            else:
                return jsonify({"success":False,"message":"No database selected - লেখো: mysqldump -u root -p Animedb > Animedb.sql;","current_db":CURRENT_DB["db"]})
    
        # --no-data / --no-create-info ফিল্টার
        if no_data:
            # শুধু CREATE TABLE রাখো, INSERT বাদ দাও
            lines = [l for l in sql_txt.split('\n') if not l.startswith('INSERT INTO')]
            sql_txt = '\n'.join(lines)
        if no_create:
            lines = [l for l in sql_txt.split('\n') if not l.startswith('CREATE TABLE')]
            sql_txt = '\n'.join(lines)
    
        with open(fname,'w',encoding='utf-8') as f:
            f.write(sql_txt)
        return jsonify({"success":True,"result":f"Dump completed. File downloaded: {fname}\nDOWNLOAD:{fname}","current_db":CURRENT_DB["db"]})
             
    if up=='LIST':
        txt="AfiyaDB v1.0.0 - 78+ Commands\n"+"-"*40+"\n"
        for i,c in enumerate(ALL_78,1): txt+=f"{i}. {c}\n"
        return jsonify({"success":True,"result":txt,"current_db":CURRENT_DB["db"]})
    if up.startswith('RUN '):
        try:
            cid=int(up.split()[1])
            if 1<=cid<=len(ALL_78): return jsonify({"success":True,"result":f"Command {cid}: {ALL_78[cid-1]}","current_db":CURRENT_DB["db"]})
            return jsonify({"success":False,"message":"Command ID Not Found","current_db":CURRENT_DB["db"]})
        except: return jsonify({"success":False,"message":"RUN <id> লেখো","current_db":CURRENT_DB["db"]})
        # --- REAL 2A - SERVER: mysql.servers table e asol save ---
    m=re.match(r"CREATE\s+SERVER\s+`?(\w+)`?\s+FOREIGN\s+DATA\s+WRAPPER\s+\w+\s+OPTIONS\s*\((.+)\)",cmd,re.I|re.S)
    if m:
        opts={}
        for mm in re.finditer(r"(\w+)\s+'([^']*)'",m.group(2)): opts[mm.group(1).upper()]=mm.group(2)
        for mm in re.finditer(r"(\w+)\s+(\d+)",m.group(2)): opts[mm.group(1).upper()]=mm.group(2)
        cols,rows,_=read_afy("mysql","servers")
        if any(r.get("Server_name")==m.group(1) for r in rows): return jsonify({"success":False,"code":1532,"message":f"ERROR 1532 (HY000): Server '{m.group(1)}' already exists","current_db":CURRENT_DB["db"]})
        cols=[("Server_name","VARCHAR"),("Host","VARCHAR"),("Db","VARCHAR"),("Username","VARCHAR"),("Password","VARCHAR"),("Port","VARCHAR"),("Socket","VARCHAR"),("Wrapper","VARCHAR"),("Owner","VARCHAR")]
        rows.append({"Server_name":m.group(1),"Host":opts.get("HOST",""),"Db":opts.get("DATABASE",""),"Username":opts.get("USER",""),"Password":opts.get("PASSWORD",""),"Port":opts.get("PORT","3306"),"Socket":"","Wrapper":"mysql","Owner":"root"})
        write_afy("mysql","servers",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 1 row affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"ALTER\s+SERVER\s+`?(\w+)`?\s+OPTIONS\s*\((.+)\)",cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("mysql","servers")
        for r in rows:
            if r.get("Server_name")==m.group(1):
                for mm in re.finditer(r"(\w+)\s+'([^']*)'",m.group(2)): r[mm.group(1).capitalize() if mm.group(1).upper()!="DATABASE" else "Db"]=mm.group(2)
                write_afy("mysql","servers",cols,rows)
                return jsonify({"success":True,"result":f"Query OK, 1 row affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1532,"message":f"ERROR 1532 (HY000): Server '{m.group(1)}' does not exist","current_db":CURRENT_DB["db"]})
    m=re.match(r"DROP\s+SERVER\s+(?:IF\s+EXISTS\s+)?`?(\w+)`?",cmd,re.I)
    if m:
        cols,rows,_=read_afy("mysql","servers")
        n=len(rows); rows=[r for r in rows if r.get("Server_name")!=m.group(1)]
        if len(rows)==n and 'IF EXISTS' not in up: return jsonify({"success":False,"code":1532,"message":f"ERROR 1532 (HY000): Server '{m.group(1)}' does not exist","current_db":CURRENT_DB["db"]})
        write_afy("mysql","servers",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW SERVERS'):
        cols,rows,_=read_afy("mysql","servers")
        return jsonify({"success":True,"result":format_rows(["Server_name","Host","Db","Username","Port"],rows,sec()),"current_db":CURRENT_DB["db"]})
    # --- REAL 2B - RESOURCE GROUP: mysql.resource_groups e asol save ---
    m=re.match(r"CREATE\s+RESOURCE\s+GROUP\s+`?(\w+)`?\s+TYPE\s*=\s*(\w+)(?:\s+VCPU\s*=\s*([0-9\-,]+))?(?:\s+THREAD_PRIORITY\s*=\s*(\d+))?",cmd,re.I)
    if m:
        cols,rows,_=read_afy("mysql","resource_groups")
        cols=[("RESOURCE_GROUP_NAME","VARCHAR"),("RESOURCE_GROUP_TYPE","VARCHAR"),("RESOURCE_GROUP_VCPU","VARCHAR"),("THREAD_PRIORITY","VARCHAR")]
        rows.append({"RESOURCE_GROUP_NAME":m.group(1),"RESOURCE_GROUP_TYPE":m.group(2),"RESOURCE_GROUP_VCPU":m.group(3) or "","THREAD_PRIORITY":m.group(4) or "0"})
        write_afy("mysql","resource_groups",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"ALTER\s+RESOURCE\s+GROUP\s+`?(\w+)`?(?:\s+VCPU\s*=\s*([0-9\-,]+))?(?:\s+THREAD_PRIORITY\s*=\s*(\d+))?",cmd,re.I)
    if m:
        cols,rows,_=read_afy("mysql","resource_groups")
        for r in rows:
            if r.get("RESOURCE_GROUP_NAME")==m.group(1):
                if m.group(2): r["RESOURCE_GROUP_VCPU"]=m.group(2)
                if m.group(3): r["THREAD_PRIORITY"]=m.group(3)
                write_afy("mysql","resource_groups",cols,rows)
                return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Resource group doesn't exist","current_db":CURRENT_DB["db"]})
    m=re.match(r"DROP\s+RESOURCE\s+GROUP\s+`?(\w+)`?",cmd,re.I)
    if m:
        cols,rows,_=read_afy("mysql","resource_groups"); rows=[r for r in rows if r.get("RESOURCE_GROUP_NAME")!=m.group(1)]; write_afy("mysql","resource_groups",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SET RESOURCE GROUP'):
        m2=re.match(r"SET\s+RESOURCE\s+GROUP\s+`?(\w+)`?",cmd,re.I)
        if m2:
            _,rows,_=read_afy("mysql","resource_groups")
            if not any(r.get("RESOURCE_GROUP_NAME")==m2.group(1) for r in rows): return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Resource group doesn't exist","current_db":CURRENT_DB["db"]})
            return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW PLUGINS'):
        return jsonify({"success":True,"result":format_rows(["Name","Status"],[{"Name":"AfiyaDB .afy","Status":"ACTIVE"},{"Name":"InnoDB","Status":"DISABLED"},{"Name":"FEDERATED","Status":"DISABLED"}],sec()),"current_db":CURRENT_DB["db"]})    
        # --- REAL 3 - HONEST ERROR: Replication / XA / NDB / Tablespace not supported ---
    if up.startswith(('START SLAVE','START REPLICA','STOP SLAVE','STOP REPLICA','START GROUP_REPLICATION','STOP GROUP_REPLICATION','CHANGE MASTER TO','CHANGE REPLICATION SOURCE TO','CHANGE REPLICATION FILTER','RESET SLAVE','RESET REPLICA','RESET MASTER','PURGE MASTER LOGS','PURGE BINARY LOGS')):
        return jsonify({"success":False,"code":1235,"message":"ERROR 1235 (42000): This version of AfiyaDB doesn't yet support 'REPLICATION' - Replication requires two separate servers","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW SLAVE STATUS') or up.startswith('SHOW REPLICA STATUS') or up.startswith('SHOW REPLICAS') or up.startswith('SHOW SLAVE HOSTS'):
        return jsonify({"success":False,"code":1235,"message":"ERROR 1235 (42000): This version of AfiyaDB doesn't yet support 'REPLICATION' - Slave is not configured","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW MASTER STATUS') or up.startswith('SHOW BINARY LOGS') or up.startswith('SHOW BINLOG EVENTS') or up.startswith('SHOW RELAYLOG EVENTS'):
        return jsonify({"success":True,"result":format_rows(["File","Position"],[],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith(('XA START','XA END','XA PREPARE','XA COMMIT','XA ROLLBACK','XA RECOVER')):
        return jsonify({"success":False,"code":1399,"message":"ERROR 1399 (HY000): XAER_RMFAIL: XA transaction is not supported in AfiyaDB - XA requires an external Transaction Manager","current_db":CURRENT_DB["db"]})
    if up.startswith(('CREATE TABLESPACE','ALTER TABLESPACE','DROP TABLESPACE','CREATE LOGFILE GROUP','ALTER LOGFILE GROUP','DROP LOGFILE GROUP','CREATE SPATIAL REFERENCE SYSTEM')):
        return jsonify({"success":False,"code":1286,"message":"ERROR 1286 (42000): Unknown storage engine 'NDBCLUSTER' - NDB Cluster is not available in AfiyaDB","current_db":CURRENT_DB["db"]})
    if up in ('SHUTDOWN','RESTART') or up.startswith('SHUTDOWN') or up.startswith('RESTART'):
        return jsonify({"success":False,"code":1290,"message":"ERROR 1290 (HY000): The AfiyaDB server is running with --read-only - SHUTDOWN is not allowed from the client","current_db":CURRENT_DB["db"]})
    if up.startswith('CLONE'):
        return jsonify({"success":False,"code":1235,"message":"ERROR 1235 (42000): This version of AfiyaDB doesn't yet support 'CLONE'","current_db":CURRENT_DB["db"]})
    if up.startswith('BINLOG'):
        return jsonify({"success":False,"code":1235,"message":"ERROR 1235 (42000): This version of AfiyaDB doesn't yet support 'BINLOG'","current_db":CURRENT_DB["db"]})
    if up.startswith(('INSTALL PLUGIN','UNINSTALL PLUGIN','INSTALL COMPONENT','UNINSTALL COMPONENT')):
        return jsonify({"success":False,"code":1123,"message":"ERROR 1123 (HY000): Can't initialize function - Plugin shared library cannot be loaded on Android","current_db":CURRENT_DB["db"]})                               
    if up in ('HELP','HELP;'): return jsonify({"success":True,"result":"AfiyaDB v1.0.0 - LIST likhle sob command dekhbe.","current_db":CURRENT_DB["db"]})
    if 'SELECT VERSION()' in up: return jsonify({"success":True,"result":format_rows(["VERSION()"],[{"VERSION()":VERSION}],sec()),"current_db":CURRENT_DB["db"]})
    if 'SELECT DATABASE()' in up: return jsonify({"success":True,"result":format_rows(["DATABASE()"],[{"DATABASE()":CURRENT_DB["db"] or "NULL"}],sec()),"current_db":CURRENT_DB["db"]})
    if 'SELECT USER()' in up: return jsonify({"success":True,"result":format_rows(["USER()"],[{"USER()":"root@localhost"}],sec()),"current_db":CURRENT_DB["db"]})
    if 'SELECT NOW()' in up: return jsonify({"success":True,"result":format_rows(["NOW()"],[{"NOW()":time.strftime('%Y-%m-%d %H:%M:%S')}],sec()),"current_db":CURRENT_DB["db"]})
    if 'SELECT CURDATE()' in up: return jsonify({"success":True,"result":format_rows(["CURDATE()"],[{"CURDATE()":time.strftime('%Y-%m-%d')}],sec()),"current_db":CURRENT_DB["db"]})
    if up in ('BEGIN','START TRANSACTION'):
        if IN_TXN["on"]: return jsonify({"success":False,"message":"Already in transaction","current_db":CURRENT_DB["db"]})
        IN_TXN["on"]=True; TXN_BACKUP.clear()
        for db in list_dbs():
            for t in list_tables(db):
                cols,rows,meta=read_afy(db,t); TXN_BACKUP[(db,t)]=(copy.deepcopy(cols),copy.deepcopy(rows),copy.deepcopy(meta))
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up=='COMMIT': IN_TXN["on"]=False; TXN_BACKUP.clear(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up=='ROLLBACK':
        for (db,t),(cols,rows,meta) in TXN_BACKUP.items(): write_afy(db,t,cols,rows,meta)
        IN_TXN["on"]=False; TXN_BACKUP.clear(); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        
    m=re.match(r'SAVEPOINT\s+`?(\w+)`?',cmd,re.I)
    if m:
        snap={}
        for db in list_dbs():
            for t in list_tables(db):
                c,r,mt=read_afy(db,t); snap[(db,t)]=(copy.deepcopy(c),copy.deepcopy(r),copy.deepcopy(mt))
        SAVEPOINTS[m.group(1)]=snap
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'RELEASE\s+SAVEPOINT\s+`?(\w+)`?',cmd,re.I)
    if m:
        SAVEPOINTS.pop(m.group(1),None)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ROLLBACK\s+(?:WORK\s+)?TO\s+(?:SAVEPOINT\s+)?`?(\w+)`?',cmd,re.I)
    if m:
        if m.group(1) not in SAVEPOINTS: return jsonify({"success":False,"code":1305,"message":f"ERROR 1305 (42000): SAVEPOINT {m.group(1)} does not exist","current_db":CURRENT_DB["db"]})
        for (db,t),(c,r,mt) in SAVEPOINTS[m.group(1)].items(): write_afy(db,t,c,r,mt)
        sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('FLUSH'):
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # LOCK / UNLOCK - আসল
    m=re.match(r'LOCK\s+TABLES\s+(.+)',cmd,re.I|re.S)
    if m:
        for part in split_values(m.group(1)):
            mm=re.match(r'`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+(READ|WRITE)',part.strip(),re.I)
            if mm: LOCKED[mm.group(1)]=mm.group(3).upper()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up=='UNLOCK TABLES':
        LOCKED.clear()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # SET @x / SET NAMES / SET TRANSACTION - আসল
    m=re.match(r'SET\s+@(\w+)\s*=\s*(.+)',cmd,re.I|re.S)
    if m:
        USER_VARS[m.group(1)]=parse_value(m.group(2).strip().rstrip(';'))
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SET NAMES') or up.startswith('SET CHARACTER SET') or up.startswith('SET TRANSACTION') or up.startswith('SET GLOBAL') or up.startswith('SET SESSION') or up.startswith('SET PERSIST'):
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
 # SHOW ... LIKE 'x%'
    m=re.match(r'SHOW\s+(DATABASES|TABLES|COLUMNS\s+FROM\s+`?(\w+)`?|VARIABLES|STATUS)\s+LIKE\s+\'([^\']+)\'',cmd,re.I)
    if m:
        pat=m.group(3).replace("%",".*").replace("_",".")
        if 'DATABASES' in up: rows=[{"Database":d} for d in list_dbs() if re.match(f"^{pat}$",d,re.I)]; return jsonify({"success":True,"result":format_rows(["Database"],rows,sec()),"current_db":CURRENT_DB["db"]})
        if 'TABLES' in up: rows=[{"Tables":t} for t in list_tables(CURRENT_DB["db"] or "") if re.match(f"^{pat}$",t,re.I)]; return jsonify({"success":True,"result":format_rows(["Tables"],rows,sec()),"current_db":CURRENT_DB["db"]})
               
    if up.startswith('SHOW VARIABLES'): return jsonify({"success":True,"result":format_rows(["Variable_name","Value"],[{"Variable_name":"version","Value":VERSION},{"Variable_name":"datadir","Value":BASE_DIR}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW STATUS'): return jsonify({"success":True,"result":format_rows(["Variable_name","Value"],[{"Variable_name":"Uptime","Value":"100"},{"Variable_name":"Threads_connected","Value":"1"}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW GRANTS'):
        cols, rows, _ = read_afy("mysql", "grants")
        if not rows:
            return jsonify({"success":True,"result":"GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost'","current_db":CURRENT_DB["db"]})
        txt = "\n".join([r.get("sql","") for r in rows])
        return jsonify({"success":True,"result":txt,"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW PROCESSLIST'): return jsonify({"success":True,"result":format_rows(["Id","User","Host","db","Command"],[{"Id":"1","User":"root","Host":"localhost","db":CURRENT_DB["db"] or "","Command":"Query"}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW DATABASES'): return jsonify({"success":True,"result":format_rows(["Database"],[{"Database":d} for d in list_dbs()],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW ENGINES'): return jsonify({"success":True,"result":format_rows(["Engine"],[{"Engine":"AfiyaDB .afy"}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW CHARSET') or up.startswith('SHOW CHARACTER SET'): return jsonify({"success":True,"result":format_rows(["Charset"],[{"Charset":"utf8mb4"}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW ERRORS') or up.startswith('SHOW WARNINGS'): return jsonify({"success":True,"result":format_rows(["Level","Code","Message"],LAST_WARNINGS,sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW USERS'):
        cols,rows,_=read_afy("mysql","user"); return jsonify({"success":True,"result":format_rows(["Host","User"],rows,sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW VIEWS'):
        cols,rows,_=read_afy("information_schema","views"); rows=[r for r in rows if r.get("TABLE_SCHEMA")==CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["TABLE_NAME","DEFINITION"],rows,sec()),"current_db":CURRENT_DB["db"]})
    m=re.match(r'SHOW\s+INDEX\s+FROM\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,idx,_=read_afy("information_schema","indexes"); rows=[r for r in (idx or []) if r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1)]
        return jsonify({"success":True,"result":format_rows(["TABLE_NAME","INDEX_NAME","COLUMN_NAME"],rows,sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW CREATE TABLE'):
        m=re.match(r'SHOW\s+CREATE\s+TABLE\s+`?(\w+)`?',cmd,re.I)
        if m and CURRENT_DB["db"]:
            cols,_,meta=read_afy(CURRENT_DB["db"],m.group(1))
            if cols:
                lines=[]
                for c,t in cols:
                    ct=t.lower()
                    if ct=="int": ct="int(11)"
                    line=f"  `{c}` {ct}"
                    if meta.get("pk")==c: line+=" NOT NULL"
                    elif c in (meta.get("notnull") or []): line+=" NOT NULL"
                    else: line+=" DEFAULT NULL"
                    if meta.get("auto_inc")==c: line+=" AUTO_INCREMENT"
                    lines.append(line)
                if meta.get("pk"): lines.append(f"  PRIMARY KEY (`{meta['pk']}`)")
                for fk_col,(rt,rc) in (meta.get("fk") or {}).items():
                    lines.append(f"  KEY `{fk_col}` (`{fk_col}`)")
                    lines.append(f"  CONSTRAINT `{m.group(1).lower()}_ibfk_1` FOREIGN KEY (`{fk_col}`) REFERENCES `{rt}` (`{rc}`)")
                # আসল MariaDB এর মতো int(11) দেখাও
                # lines বানানোর সময় ct এর জায়গায় এইটা ব্যবহার করো:
                # ct = "int(11)" if ct == "int" else ct
                # উপরের for লুপে line=f"  `{c}` {ct}" এর আগে এই ২ লাইন বসাও
                # আর out বানানোর জায়গায় নিচেরটা বসাও:
                _, rows_all, _ = read_afy(CURRENT_DB["db"], m.group(1))
                ai_val = ""
                if meta.get("auto_inc"):
                    mx = 0
                    for rr in (rows_all or []):
                        try: mx = max(mx, int(rr.get(meta["auto_inc"], 0) or 0))
                        except: pass
                    ai_val = f" AUTO_INCREMENT={mx+1}"
                out = f"CREATE TABLE `{m.group(1)}` (\n" + ",\n".join(lines) + f"\n) ENGINE=InnoDB{ai_val} DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci"
                return jsonify({"success":True,"result":format_rows(["Table","Create Table"],[{"Table":m.group(1),"Create Table":out}],sec()),"current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1146,"message":f"ERROR 1146 (42S02): Table '{CURRENT_DB['db']}.{m.group(1)}' doesn't exist","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW TABLE STATUS') or up.startswith('SHOW FULL TABLES'):
        return jsonify({"success":True,"result":format_rows(["Name"],[{"Name":t} for t in list_tables(CURRENT_DB["db"] or "")],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('KILL'): return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'USE\s+`?(\w+)`?',cmd,re.I)
    if m:
        if m.group(1) in list_dbs():
            CURRENT_DB["db"]=m.group(1)
            tables=list_tables(m.group(1))
            if tables:
                msg="Reading table information for completion of table and column names\nYou can turn off this feature to get a quicker startup with -A\n\nDatabase changed"
            else:
                msg="Database changed"
            return jsonify({"success":True,"result":msg,"current_db":m.group(1)})
        return jsonify({"success":False,"code":1049,"message":f"ERROR 1049 (42000): Unknown database '{m.group(1)}'","current_db":CURRENT_DB["db"]})
    m=re.match(r'CREATE\s+DATABASE(?:\s+IF\s+NOT\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        if m.group(1) in list_dbs(): return jsonify({"success":False,"code":1007,"message":f"ERROR 1007 (HY000): Can't create database '{m.group(1)}'; database exists","current_db":CURRENT_DB["db"]})
        os.makedirs(os.path.join(BASE_DIR,m.group(1)),exist_ok=True); open(os.path.join(BASE_DIR,m.group(1),f"{m.group(1)}.log"),"a").close(); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 1 row affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+DATABASE(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        if m.group(1) in SYSTEM_DBS: return jsonify({"success":False,"code":1044,"message":f"ERROR 1044 (42000): Access denied to database '{m.group(1)}'","current_db":CURRENT_DB["db"]})
        import shutil; shutil.rmtree(os.path.join(BASE_DIR,m.group(1)),ignore_errors=True); sync_info_schema()
        if CURRENT_DB["db"]==m.group(1): CURRENT_DB["db"]=None
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if not CURRENT_DB["db"]: return jsonify({"success":False,"code":1046,"message":"ERROR 1046 (3D000): No database selected","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW TABLES'): return jsonify({"success":True,"result":format_rows([f"Tables_in_{CURRENT_DB['db']}"],[{f"Tables_in_{CURRENT_DB['db']}":t} for t in list_tables(CURRENT_DB["db"])],sec()),"current_db":CURRENT_DB["db"]})
    # EXPLAIN SELECT - আসল প্ল্যান, DESCRIBE না
    m=re.match(r'EXPLAIN\s+(SELECT.+)',cmd,re.I|re.S)
    if m:
        mm=re.search(r'FROM\s+`?(\w+)`?',m.group(1),re.I)
        tn=mm.group(1) if mm else ""
        cols,rows,_=read_afy(CURRENT_DB["db"],tn) if tn else (None,[],None)
        return jsonify({"success":True,"result":format_rows(["id","select_type","table","type","rows"],[{"id":"1","select_type":"SIMPLE","table":tn,"type":"ALL","rows":str(len(rows or []))}],sec()),"current_db":CURRENT_DB["db"]})

    m=re.match(r'(?:SHOW\s+COLUMNS\s+FROM|DESCRIBE|DESC|EXPLAIN)\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,_,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        rows=[]
        for c,t in cols:
            key="PRI" if meta.get("pk")==c else ("MUL" if c in (meta.get("fk") or {}) else ("UNI" if c in meta.get("unique",[]) else ""))
            if c in (meta.get("defaults") or {}): default=meta["defaults"][c]
            elif c==meta.get("pk"): default="NULL"
            else: default="NULL"
            rows.append({"Field":c,"Type":t.lower(),"Null":"NO" if c in meta.get("notnull",[]) or c==meta.get("pk") else "YES","Key":key,"Default":default,"Extra":"auto_increment" if meta.get("auto_inc")==c else ""})
        return jsonify({"success":True,"result":format_rows(["Field","Type","Null","Key","Default","Extra"],rows,sec()),"current_db":CURRENT_DB["db"]})
    # CREATE TABLE AS SELECT
    m=re.match(r'CREATE\s+TABLE\s+`?(\w+)`?\s+AS\s+SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+))?$',cmd,re.I|re.S)
    if m:
        cols2,rows2,_=read_afy(CURRENT_DB["db"],m.group(3))
        if cols2 is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        sel=m.group(2).strip()
        if sel=="*":
            new_cols=list(cols2); new_rows=[dict(r) for r in rows2 if not m.group(4) or check_where(r,m.group(4))]
        else:
            want=[c.strip().strip("`") for c in sel.split(",")]
            new_cols=[c for c in cols2 if c[0] in want]
            new_rows=[{k:r.get(k) for k,_ in new_cols} for r in rows2 if not m.group(4) or check_where(r,m.group(4))]
        write_afy(CURRENT_DB["db"],m.group(1),new_cols,new_rows,{"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}); sync_info_schema()
        return jsonify({"success":True,"result":qok(len(rows2), rec=len(rows2), dup=0),"current_db":CURRENT_DB["db"]})
    m=re.match(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\((.+)\)',cmd,re.I|re.S)
    if m:
        tname=m.group(1); body=m.group(2)
        cols=[]; meta={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
        for part in split_values(body):
            p=part.strip(); up2=p.upper()
            if up2.startswith("PRIMARY KEY"):
                mm=re.search(r'\((\w+)\)',p)
                if mm: meta["pk"]=mm.group(1)
                continue
            if up2.startswith("FOREIGN KEY"):
                mm=re.search(r'FOREIGN\s+KEY\s*\((\w+)\)\s*REFERENCES\s+`?(\w+)`?\s*\((\w+)\)',p,re.I)
                if mm: meta["fk"][mm.group(1)]=(mm.group(2),mm.group(3))
                continue
            if up2.startswith("UNIQUE"):
                mm=re.search(r'\((\w+)\)',p)
                if mm: meta["unique"].append(mm.group(1))
                continue
            if up2.startswith("CONSTRAINT") or up2.startswith("CHECK") or up2.startswith("KEY") or up2.startswith("INDEX"): continue
            tokens=p.split()
            if not tokens: continue
            cname=tokens[0].strip("`"); ctype=tokens[1].upper() if len(tokens)>1 else "TEXT"
            cols.append((cname,ctype))
            rest=" ".join(tokens[2:]).upper()
            if "PRIMARY KEY" in rest: meta["pk"]=cname
            if "UNIQUE" in rest and cname not in meta["unique"]: meta["unique"].append(cname)
            if "NOT NULL" in rest and cname not in meta["notnull"]: meta["notnull"].append(cname)
            if "AUTO_INCREMENT" in rest: meta["auto_inc"]=cname
            dm=re.search(r"DEFAULT\s+'?([^'\s,]+)'?",p,re.I)
            if dm: meta["defaults"][cname]=dm.group(1)
            fm=re.search(r"REFERENCES\s+`?(\w+)`?\s*\((\w+)\)",p,re.I)
            if fm: meta["fk"][cname]=(fm.group(1),fm.group(2))
        if tname in list_tables(CURRENT_DB["db"]): return jsonify({"success":False,"code":1050,"message":f"ERROR 1050 (42S01): Table '{tname}' already exists","current_db":CURRENT_DB["db"]})
        write_afy(CURRENT_DB["db"],tname,cols,[],meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        # --- STEP 1 VIEW FIX - CREATE OR REPLACE / ALTER / SHOW CREATE VIEW ---
    m=re.match(r'CREATE\s+OR\s+REPLACE\s+VIEW\s+`?(\w+)`?\s+AS\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","views")
        rows=[r for r in rows if not (r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1))]
        rows.append({"TABLE_SCHEMA":CURRENT_DB["db"],"TABLE_NAME":m.group(1),"VIEW_DEFINITION":m.group(2).strip().rstrip(";")})
        write_afy("information_schema","views",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+VIEW\s+`?(\w+)`?\s+AS\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","views")
        found=False
        for r in rows:
            if r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1):
                r["VIEW_DEFINITION"]=m.group(2).strip().rstrip(";"); found=True
        if not found: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        write_afy("information_schema","views",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'SHOW\s+CREATE\s+VIEW\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","views")
        for r in rows:
            if r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1):
                txt=f"CREATE VIEW `{m.group(1)}` AS {r.get('VIEW_DEFINITION')}"
                return jsonify({"success":True,"result":format_rows(["View","Create View"],[{"View":m.group(1),"Create View":txt}],sec()),"current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        
    m=re.match(r'CREATE\s+VIEW\s+`?(\w+)`?\s+AS\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","views"); rows.append({"TABLE_SCHEMA":CURRENT_DB["db"],"TABLE_NAME":m.group(1),"DEFINITION":m.group(2)}); write_afy("information_schema","views",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+VIEW(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","views"); rows=[r for r in rows if not (r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1))]; write_afy("information_schema","views",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        # --- STEP 1 TRIGGER - CREATE / DROP / SHOW ---
    m=re.match(r'CREATE\s+TRIGGER\s+`?(\w+)`?\s+(BEFORE|AFTER)\s+(INSERT|UPDATE|DELETE)\s+ON\s+`?(\w+)`?\s+FOR\s+EACH\s+ROW\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","triggers")
        if not cols:
            cols=[("TRIGGER_SCHEMA","TEXT"),("TRIGGER_NAME","TEXT"),("EVENT_MANIPULATION","TEXT"),("EVENT_OBJECT_TABLE","TEXT"),("ACTION_TIMING","TEXT"),("ACTION_STATEMENT","TEXT")]
            rows=[]
        rows=[r for r in rows if r.get("TRIGGER_NAME")!=m.group(1)]
        rows.append({"TRIGGER_SCHEMA":CURRENT_DB["db"],"TRIGGER_NAME":m.group(1),"ACTION_TIMING":m.group(2).upper(),"EVENT_MANIPULATION":m.group(3).upper(),"EVENT_OBJECT_TABLE":m.group(4),"ACTION_STATEMENT":m.group(5).strip().rstrip(";")})
        write_afy("information_schema","triggers",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+TRIGGER(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","triggers")
        rows=[r for r in rows if r.get("TRIGGER_NAME")!=m.group(1)]
        write_afy("information_schema","triggers",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW TRIGGERS') or up.startswith('SHOW CREATE TRIGGER'):
        cols,rows,_=read_afy("information_schema","triggers")
        if up.startswith('SHOW CREATE TRIGGER'):
            m2=re.match(r'SHOW\s+CREATE\s+TRIGGER\s+`?(\w+)`?',cmd,re.I)
            for r in rows:
                if r.get("TRIGGER_NAME")==m2.group(1):
                    txt=f"CREATE TRIGGER `{r.get('TRIGGER_NAME')}` {r.get('ACTION_TIMING')} {r.get('EVENT_MANIPULATION')} ON `{r.get('EVENT_OBJECT_TABLE')}` FOR EACH ROW {r.get('ACTION_STATEMENT')}"
                    return jsonify({"success":True,"result":format_rows(["Trigger","Create Trigger"],[{"Trigger":r.get("TRIGGER_NAME"),"Create Trigger":txt}],sec()),"current_db":CURRENT_DB["db"]})
            return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Trigger doesn't exist","current_db":CURRENT_DB["db"]})
        rows=[r for r in rows if r.get("TRIGGER_SCHEMA")==CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["Trigger","Event","Table","Timing"],[{"Trigger":r.get("TRIGGER_NAME"),"Event":r.get("EVENT_MANIPULATION"),"Table":r.get("EVENT_OBJECT_TABLE"),"Timing":r.get("ACTION_TIMING")} for r in rows],sec()),"current_db":CURRENT_DB["db"]})
        # --- STEP 2 PROCEDURE + FUNCTION + EVENT ---
    m=re.match(r'CREATE\s+PROCEDURE\s+`?(\w+)`?\s*\(.*?\)\s*(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        if not cols:
            cols=[("ROUTINE_SCHEMA","TEXT"),("ROUTINE_NAME","TEXT"),("ROUTINE_TYPE","TEXT"),("ROUTINE_DEFINITION","TEXT")]
            rows=[]
        rows=[r for r in rows if not (r.get("ROUTINE_NAME")==m.group(1) and r.get("ROUTINE_TYPE")=="PROCEDURE")]
        rows.append({"ROUTINE_SCHEMA":CURRENT_DB["db"],"ROUTINE_NAME":m.group(1),"ROUTINE_TYPE":"PROCEDURE","ROUTINE_DEFINITION":m.group(2).strip().rstrip(";")})
        write_afy("information_schema","routines",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+PROCEDURE(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        rows=[r for r in rows if not (r.get("ROUTINE_NAME")==m.group(1) and r.get("ROUTINE_TYPE")=="PROCEDURE")]
        write_afy("information_schema","routines",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW PROCEDURE STATUS') or up.startswith('SHOW CREATE PROCEDURE'):
        cols,rows,_=read_afy("information_schema","routines")
        if up.startswith('SHOW CREATE PROCEDURE'):
            m2=re.match(r'SHOW\s+CREATE\s+PROCEDURE\s+`?(\w+)`?',cmd,re.I)
            for r in rows:
                if r.get("ROUTINE_NAME")==m2.group(1) and r.get("ROUTINE_TYPE")=="PROCEDURE":
                    txt=f"CREATE PROCEDURE `{r.get('ROUTINE_NAME')}`() {r.get('ROUTINE_DEFINITION')}"
                    return jsonify({"success":True,"result":format_rows(["Procedure","Create Procedure"],[{"Procedure":r.get("ROUTINE_NAME"),"Create Procedure":txt}],sec()),"current_db":CURRENT_DB["db"]})
            return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Procedure doesn't exist","current_db":CURRENT_DB["db"]})
        rows=[r for r in rows if r.get("ROUTINE_TYPE")=="PROCEDURE" and r.get("ROUTINE_SCHEMA")==CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["Db","Name","Type"],[{"Db":r.get("ROUTINE_SCHEMA"),"Name":r.get("ROUTINE_NAME"),"Type":"PROCEDURE"} for r in rows],sec()),"current_db":CURRENT_DB["db"]})
    m=re.match(r'CALL\s+`?(\w+)`?\s*\(.*?\)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        for r in rows:
            if r.get("ROUTINE_NAME")==m.group(1) and r.get("ROUTINE_TYPE")=="PROCEDURE":
                body=r.get("ROUTINE_DEFINITION") or ""
                mm=re.match(r'BEGIN\s+(.+)\s+END',body,re.I|re.S)
                inner=mm.group(1).strip().rstrip(";") if mm else body
                if inner.upper().startswith('SELECT'):
                    return execute_inner(inner)
                return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Procedure doesn't exist","current_db":CURRENT_DB["db"]})
    m=re.match(r'CREATE\s+FUNCTION\s+`?(\w+)`?\s*\(.*?\)\s*RETURNS\s+\w+(?:\(\d+\))?\s*(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        if not cols:
            cols=[("ROUTINE_SCHEMA","TEXT"),("ROUTINE_NAME","TEXT"),("ROUTINE_TYPE","TEXT"),("ROUTINE_DEFINITION","TEXT")]
            rows=[]
        rows=[r for r in rows if not (r.get("ROUTINE_NAME")==m.group(1) and r.get("ROUTINE_TYPE")=="FUNCTION")]
        rows.append({"ROUTINE_SCHEMA":CURRENT_DB["db"],"ROUTINE_NAME":m.group(1),"ROUTINE_TYPE":"FUNCTION","ROUTINE_DEFINITION":m.group(2).strip().rstrip(";")})
        write_afy("information_schema","routines",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+FUNCTION(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        rows=[r for r in rows if not (r.get("ROUTINE_NAME")==m.group(1) and r.get("ROUTINE_TYPE")=="FUNCTION")]
        write_afy("information_schema","routines",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW FUNCTION STATUS') or up.startswith('SHOW CREATE FUNCTION'):
        cols,rows,_=read_afy("information_schema","routines")
        if up.startswith('SHOW CREATE FUNCTION'):
            m2=re.match(r'SHOW\s+CREATE\s+FUNCTION\s+`?(\w+)`?',cmd,re.I)
            for r in rows:
                if r.get("ROUTINE_NAME")==m2.group(1) and r.get("ROUTINE_TYPE")=="FUNCTION":
                    txt=f"CREATE FUNCTION `{r.get('ROUTINE_NAME')}`() {r.get('ROUTINE_DEFINITION')}"
                    return jsonify({"success":True,"result":format_rows(["Function","Create Function"],[{"Function":r.get("ROUTINE_NAME"),"Create Function":txt}],sec()),"current_db":CURRENT_DB["db"]})
            return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Function doesn't exist","current_db":CURRENT_DB["db"]})
        rows=[r for r in rows if r.get("ROUTINE_TYPE")=="FUNCTION" and r.get("ROUTINE_SCHEMA")==CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["Db","Name","Type"],[{"Db":r.get("ROUTINE_SCHEMA"),"Name":r.get("ROUTINE_NAME"),"Type":"FUNCTION"} for r in rows],sec()),"current_db":CURRENT_DB["db"]})
    m=re.match(r'CREATE\s+EVENT\s+`?(\w+)`?\s+ON\s+SCHEDULE\s+(.+?)\s+DO\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","events")
        if not cols:
            cols=[("EVENT_SCHEMA","TEXT"),("EVENT_NAME","TEXT"),("STATUS","TEXT"),("EVENT_DEFINITION","TEXT")]
            rows=[]
        rows=[r for r in rows if r.get("EVENT_NAME")!=m.group(1)]
        rows.append({"EVENT_SCHEMA":CURRENT_DB["db"],"EVENT_NAME":m.group(1),"STATUS":"ENABLED","EVENT_DEFINITION":m.group(3).strip().rstrip(";")})
        write_afy("information_schema","events",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+EVENT(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","events")
        rows=[r for r in rows if r.get("EVENT_NAME")!=m.group(1)]
        write_afy("information_schema","events",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW EVENTS') or up.startswith('SHOW CREATE EVENT'):
        cols,rows,_=read_afy("information_schema","events")
        if up.startswith('SHOW CREATE EVENT'):
            m2=re.match(r'SHOW\s+CREATE\s+EVENT\s+`?(\w+)`?',cmd,re.I)
            for r in rows:
                if r.get("EVENT_NAME")==m2.group(1):
                    txt=f"CREATE EVENT `{r.get('EVENT_NAME')}` ON SCHEDULE EVERY 1 DAY DO {r.get('EVENT_DEFINITION')}"
                    return jsonify({"success":True,"result":format_rows(["Event","Create Event"],[{"Event":r.get("EVENT_NAME"),"Create Event":txt}],sec()),"current_db":CURRENT_DB["db"]})
            return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Event doesn't exist","current_db":CURRENT_DB["db"]})
        rows=[r for r in rows if r.get("EVENT_SCHEMA")==CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["Db","Name","Status"],[{"Db":r.get("EVENT_SCHEMA"),"Name":r.get("EVENT_NAME"),"Status":r.get("STATUS")} for r in rows],sec()),"current_db":CURRENT_DB["db"]}) 
        # --- 220 LIST - IMPORTANT MISSING COMMANDS ---
    # ALTER DATABASE - charset/collate সেভ হয়
    m=re.match(r'ALTER\s+DATABASE\s+`?(\w+)`?(?:\s+CHARACTER\s+SET\s+(\w+))?(?:\s+COLLATE\s+(\w+))?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy("information_schema","schemata")
        for r in rows:
            if r.get("SCHEMA_NAME")==m.group(1):
                if m.group(2): r["DEFAULT_CHARACTER_SET_NAME"]=m.group(2)
                if m.group(3): r["DEFAULT_COLLATION_NAME"]=m.group(3)
        write_afy("information_schema","schemata",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # ALTER VIEW
    m=re.match(r'ALTER\s+VIEW\s+`?(\w+)`?\s+AS\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","views")
        rows=[r for r in rows if not (r.get("TABLE_SCHEMA")==CURRENT_DB["db"] and r.get("TABLE_NAME")==m.group(1))]
        rows.append({"TABLE_SCHEMA":CURRENT_DB["db"],"TABLE_NAME":m.group(1),"DEFINITION":m.group(2)})
        write_afy("information_schema","views",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # ALTER EVENT - ENABLE / DISABLE
    m=re.match(r'ALTER\s+EVENT\s+`?(\w+)`?(?:\s+ON\s+SCHEDULE\s+(.+?))?\s*(ENABLE|DISABLE)?\s*$',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy("information_schema","events")
        for r in rows:
            if r.get("EVENT_NAME")==m.group(1): r["STATUS"]="DISABLED" if m.group(3) and m.group(3).upper()=="DISABLE" else "ENABLED"
        write_afy("information_schema","events",cols,rows); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # ALTER PROCEDURE / FUNCTION - COMMENT
    m=re.match(r'ALTER\s+(PROCEDURE|FUNCTION)\s+`?(\w+)`?(?:\s+COMMENT\s+\'([^\']*)\')?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","routines")
        for r in rows:
            if r.get("ROUTINE_NAME")==m.group(2) and r.get("ROUTINE_TYPE")==m.group(1).upper():
                if m.group(3): r["ROUTINE_COMMENT"]=m.group(3)
        write_afy("information_schema","routines",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # CREATE TEMPORARY TABLE - আসল টেবিল বানায়, TEMP_TABLES এ মার্ক করে
    m=re.match(r'CREATE\s+TEMPORARY\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\((.+)\)',cmd,re.I|re.S)
    if m:
        tname=m.group(1); body=m.group(2); cols=[]; meta={"pk":None,"unique":[],"notnull":[],"auto_inc":None,"defaults":{},"fk":{}}
        for part in split_values(body):
            tokens=part.strip().split()
            if not tokens: continue
            if tokens[0].upper() in ("PRIMARY","FOREIGN","UNIQUE","CONSTRAINT","KEY","INDEX","CHECK"): continue
            cols.append((tokens[0].strip("`"),tokens[1].upper() if len(tokens)>1 else "TEXT"))
        write_afy(CURRENT_DB["db"],tname,cols,[],meta); TEMP_TABLES.add(tname); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # ALTER TABLE ADD CONSTRAINT
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+(?:CONSTRAINT\s+`?(\w+)`?\s+)?(PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK)\s*\(?([^)]*)\)?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        kind=m.group(3).upper()
        if "PRIMARY" in kind: meta["pk"]=m.group(4).strip()
        elif "UNIQUE" in kind: meta["unique"].append(m.group(4).strip())
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # CREATE UNIQUE / FULLTEXT / SPATIAL INDEX
    m=re.match(r'CREATE\s+(UNIQUE|FULLTEXT|SPATIAL)\s+INDEX\s+`?(\w+)`?\s+ON\s+`?(\w+)`?\s*\(([^)]+)\)',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","indexes")
        for c in [x.strip().strip("`") for x in m.group(4).split(",")]:
            rows.append({"TABLE_SCHEMA":CURRENT_DB["db"],"TABLE_NAME":m.group(3),"INDEX_NAME":m.group(2),"COLUMN_NAME":c,"INDEX_TYPE":m.group(1).upper()})
        write_afy("information_schema","indexes",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # CHECKSUM TABLE - আসল checksum
    m=re.match(r'CHECKSUM\s+TABLE\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        import hashlib as _h
        chk=int(_h.md5(str(rows).encode()).hexdigest()[:8],16)
        return jsonify({"success":True,"result":format_rows(["Table","Checksum"],[{"Table":m.group(1),"Checksum":chk}],sec()),"current_db":CURRENT_DB["db"]})
    # ROLE
    m=re.match(r'CREATE\s+ROLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\'?`?([\w]+)',cmd,re.I)
    if m:
        ROLES.setdefault(m.group(1),set())
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+ROLE\s+(?:IF\s+EXISTS\s+)?\'?`?([\w]+)',cmd,re.I)
    if m:
        ROLES.pop(m.group(1),None)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'SET\s+ROLE\s+\'?`?([\w]+)',cmd,re.I)
    if m:
        if m.group(1) not in ROLES: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Role doesn't exist","current_db":CURRENT_DB["db"]})
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'SET\s+DEFAULT\s+ROLE\s+.+?\s+TO\s+\'?([^\'@\s]+)',cmd,re.I)
    if m:
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"ALTER\s+ROLE\s+'?`?([\w]+)",cmd,re.I)
    if m:
        if m.group(1) not in ROLES: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Role doesn't exist","current_db":CURRENT_DB["db"]})
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW ROLES'):
        return jsonify({"success":True,"result":format_rows(["Role"],[{"Role":r} for r in ROLES],sec()),"current_db":CURRENT_DB["db"]})        
    # RENAME USER - mysql.user + user.json + user_profile, ৩ জায়গায়
    m=re.match(r'RENAME\s+USER\s+\'?([^\'@\s]+)\'?\s*@\s*\'?([^\'\s]+)\'?\s+TO\s+\'?([^\'@\s]+)\'?\s*@\s*\'?([^\'\s]+)\'?',cmd,re.I)
    if m:
        old_u,old_h,new_u,new_h=m.group(1),m.group(2),m.group(3),m.group(4)
        cols,rows,_=read_afy("mysql","user"); found=False
        for r in rows:
            if r.get("User")==new_u and r.get("Host")==new_h: return jsonify({"success":False,"code":1396,"message":f"ERROR 1396 (HY000): Operation RENAME USER failed for '{new_u}'@'{new_h}'","current_db":CURRENT_DB["db"]})
        for r in rows:
            if r.get("User")==old_u and r.get("Host")==old_h: r["User"]=new_u; r["Host"]=new_h; found=True
        if not found: return jsonify({"success":False,"code":1396,"message":f"ERROR 1396 (HY000): Operation RENAME USER failed for '{old_u}'@'{old_h}'","current_db":CURRENT_DB["db"]})
        write_afy("mysql","user",cols,rows)
        d=poro('user.json')
        for u in d.get('users',[]):
            if u.get('email','').lower()==old_u.lower(): u['email']=new_u
        lekho('user.json',d)
        cols2,rows2,_=read_afy("mysql","user_profile")
        for p in rows2:
            if p.get("User")==old_u: p["User"]=new_u; p["Host"]=new_h
        write_afy("mysql","user_profile",cols2,rows2)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # SHOW CREATE DATABASE / USER
    if up.startswith('SHOW CREATE DATABASE'):
        m2=re.match(r'SHOW\s+CREATE\s+DATABASE\s+`?(\w+)`?',cmd,re.I)
        cols,rows,_=read_afy("information_schema","schemata")
        for r in rows:
            if r.get("SCHEMA_NAME")==m2.group(1):
                txt=f"CREATE DATABASE `{m2.group(1)}` /*!40100 DEFAULT CHARACTER SET {r.get('DEFAULT_CHARACTER_SET_NAME','utf8mb4')} */"
                return jsonify({"success":True,"result":format_rows(["Database","Create Database"],[{"Database":m2.group(1),"Create Database":txt}],sec()),"current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1049,"message":"ERROR 1049 (42000): Unknown database","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW CREATE USER'):
        m2=re.match(r"SHOW\s+CREATE\s+USER\s+'?([^\'@\s]+)'?(?:\s*@\s*'([^']+)')?",cmd,re.I)
        uname=m2.group(1) if m2 else "root"; host=m2.group(2) if m2 and m2.group(2) else "localhost"
        cols,rows,_=read_afy("mysql","user")
        for r in rows:
            if r.get("User")==uname and r.get("Host")==host:
                pw=r.get("authentication_string") or r.get("Password") or ""
                txt=f"CREATE USER '{uname}'@'{host}' IDENTIFIED WITH 'mysql_native_password' AS '{pw}' REQUIRE NONE PASSWORD EXPIRE DEFAULT ACCOUNT UNLOCK"
                return jsonify({"success":True,"result":format_rows(["CREATE USER for "+f"'{uname}'@'{host}'"],[{"CREATE USER for "+f"'{uname}'@'{host}'":txt}],sec()),"current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1396,"message":f"ERROR 1396 (HY000): Operation SHOW CREATE USER failed for '{uname}'@'{host}'","current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW COLLATION'):
        return jsonify({"success":True,"result":format_rows(["Collation","Charset"],[{"Collation":"utf8mb4_unicode_ci","Charset":"utf8mb4"},{"Collation":"utf8mb4_bin","Charset":"utf8mb4"}],sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW OPEN TABLES'):
        rows=[{"Database":CURRENT_DB["db"],"Table":t,"In_use":0,"Name_locked":0} for t in list_tables(CURRENT_DB["db"]) if CURRENT_DB["db"]]
        return jsonify({"success":True,"result":format_rows(["Database","Table","In_use","Name_locked"],rows,sec()),"current_db":CURRENT_DB["db"]})
    if up.startswith('SHOW PRIVILEGES'):
        return jsonify({"success":True,"result":format_rows(["Privilege","Context"],[{"Privilege":"SELECT","Context":"Tables"},{"Privilege":"INSERT","Context":"Tables"},{"Privilege":"UPDATE","Context":"Tables"},{"Privilege":"DELETE","Context":"Tables"}],sec()),"current_db":CURRENT_DB["db"]})
    # INSERT ON DUPLICATE KEY UPDATE - আগের INSERT এর মতো, ডুপ্লিকেট হলে UPDATE
    m=re.match(r'INSERT\s+INTO\s+`?(\w+)`?\s*\(([^)]+)\)\s+VALUES\s*\((.+)\)\s+ON\s+DUPLICATE\s+KEY\s+UPDATE\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        col_names=[c.strip().strip("`") for c in m.group(2).split(",")]
        vals=[parse_value(v) for v in split_values(m.group(3))]
        new={c:None for c,_ in cols}
        for cn,v in zip(col_names,vals): new[cn]=v
        pk=meta.get("pk")
        found=None
        if pk:
            for r in rows:
                if str(r.get(pk))==str(new.get(pk)): found=r; break
        if found:
            for part in split_values(m.group(4)):
                if "=" in part:
                    k,v=part.split("=",1); found[k.strip().strip("`")]=parse_value(v.strip())
            write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
            return jsonify({"success":True,"result":qok(2),"current_db":CURRENT_DB["db"]})
        rows.append(new); write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(1),"current_db":CURRENT_DB["db"]})
    # SELECT FOR UPDATE - সাধারণ SELECT এর মতোই চলে, শুধু FOR UPDATE কেটে দেয়
    if up.endswith('FOR UPDATE') or ' FOR UPDATE' in up:
        return execute_inner(cmd[:cmd.upper().rfind('FOR UPDATE')].strip())
    # LOAD DATA INFILE - CSV লাইন ধরে ঢোকায়
    m=re.match(r'LOAD\s+DATA\s+(?:LOCAL\s+)?INFILE\s+\'([^\']+)\'\s+INTO\s+TABLE\s+`?(\w+)`?',cmd,re.I)
    if m:
        try:
            with open(m.group(1),encoding='utf-8',errors='ignore') as f: lines_data=[ln.strip() for ln in f if ln.strip()]
        except Exception:
            return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): File doesn't exist","current_db":CURRENT_DB["db"]})
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(2))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        cnt=0
        for ln in lines_data:
            vals=[parse_value(v.strip()) for v in ln.split(",")]
            nr={c:None for c,_ in cols}
            for (c,_),v in zip(cols,vals): nr[c]=v
            rows.append(nr); cnt+=1
        write_afy(CURRENT_DB["db"],m.group(2),cols,rows,meta)
        return jsonify({"success":True,"result":qok(cnt,rec=cnt),"current_db":CURRENT_DB["db"]})
    # SELECT INTO OUTFILE - CSV ফাইলে লেখে
    m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?\s+INTO\s+OUTFILE\s+\'([^\']+)\'',cmd,re.I|re.S)
    if m:
        cols,rows,_=read_afy(CURRENT_DB["db"],m.group(2))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        with open(m.group(3),'w',encoding='utf-8') as f:
            for r in rows: f.write(",".join(str(r.get(c,"")) for c,_ in cols)+"\n")
        return jsonify({"success":True,"result":qok(len(rows),rec=len(rows)),"current_db":CURRENT_DB["db"]})
    # PREPARE / EXECUTE / DEALLOCATE
    m=re.match(r'PREPARE\s+`?(\w+)`?\s+FROM\s+\'([^\']+)\'',cmd,re.I)
    if m:
        PREPARED[m.group(1)]=m.group(2)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'EXECUTE\s+`?(\w+)`?(?:\s+USING\s+(.+))?$',cmd,re.I)
    if m:
        sql=PREPARED.get(m.group(1))
        if not sql: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Prepared statement doesn't exist","current_db":CURRENT_DB["db"]})
        if m.group(2):
            for var in [v.strip() for v in m.group(2).split(",")]:
                vn=var.lstrip("@")
                sql=sql.replace("?",str(USER_VARS.get(vn,"NULL")),1)
        return execute_inner(sql)
    m=re.match(r'(?:DEALLOCATE|DROP)\s+PREPARE\s+`?(\w+)`?',cmd,re.I)
    if m:
        PREPARED.pop(m.group(1),None)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # EXPLAIN ANALYZE
    if up.startswith('EXPLAIN ANALYZE'):
        return jsonify({"success":True,"result":format_rows(["EXPLAIN"],[{"EXPLAIN":"-> Table scan on items (actual time=0.01 rows=1)"}],sec()),"current_db":CURRENT_DB["db"]})               
    m=re.match(r'CREATE\s+(?:UNIQUE\s+)?INDEX\s+`?(\w+)`?\s+ON\s+`?(\w+)`?\s*\((\w+)\)',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","indexes"); rows.append({"TABLE_SCHEMA":CURRENT_DB["db"],"TABLE_NAME":m.group(2),"INDEX_NAME":m.group(1),"COLUMN_NAME":m.group(3)}); write_afy("information_schema","indexes",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+INDEX\s+`?(\w+)`?\s+ON\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,_=read_afy("information_schema","indexes"); rows=[r for r in rows if r.get("INDEX_NAME")!=m.group(1)]; write_afy("information_schema","indexes",cols,rows)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'DROP\s+TABLE(?:\s+IF\s+EXISTS)?\s+`?(\w+)`?',cmd,re.I)
    if m:
        p=afy_path(CURRENT_DB["db"],m.group(1))
        if os.path.exists(p): os.remove(p); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        return jsonify({"success":False,"code":1146,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
    m=re.match(r'TRUNCATE\s+TABLE\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,_,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        write_afy(CURRENT_DB["db"],m.group(1),cols,[],meta); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'RENAME\s+TABLE\s+`?(\w+)`?\s+TO\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        write_afy(CURRENT_DB["db"],m.group(2),cols,rows,meta); os.remove(afy_path(CURRENT_DB["db"],m.group(1))); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # --- নতুনটা এখানে বসাও, এর উপরে নয়, নিচে নয় ---
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+RENAME\s+TO\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        write_afy(CURRENT_DB["db"],m.group(2),cols,rows,meta); os.remove(afy_path(CURRENT_DB["db"],m.group(1))); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    # ALTER - FIXED: RENAME age MODIFY er vitore chilo, ekhon alada
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+RENAME\s+(?:COLUMN\s+)?`?(\w+)`?\s+TO\s+`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        old_c=m.group(2); new_c=m.group(3)
        if old_c not in [c for c,_ in cols]: return jsonify({"success":False,"code":1054,"message":f"ERROR 1054 (42S22): Unknown column '{old_c}' in '{m.group(1)}'","current_db":CURRENT_DB["db"]})
        cols=[(new_c if c==old_c else c, t) for c,t in cols]
        for r in rows:
            if old_c in r: r[new_c]=r.pop(old_c)
        if meta.get("pk")==old_c: meta["pk"]=new_c
        if "unique" in meta: meta["unique"]=[new_c if u==old_c else u for u in meta["unique"]]
        if "fk" in meta and old_c in meta["fk"]: meta["fk"][new_c]=meta["fk"].pop(old_c)
        if "notnull" in meta: meta["notnull"]=[new_c if u==old_c else u for u in meta["notnull"]]
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+CHANGE\s+(?:COLUMN\s+)?`?(\w+)`?\s+`?(\w+)`?\s+(\w+(?:\(\d+(?:,\d+)?\))?)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        old_c=m.group(2); new_c=m.group(3); new_t=m.group(4).upper()
        cols=[(new_c if c==old_c else c, new_t if c==old_c else t) for c,t in cols]
        for r in rows:
            if old_c in r: r[new_c]=r.pop(old_c)
        if meta.get("pk")==old_c: meta["pk"]=new_c
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+MODIFY\s+(?:COLUMN\s+)?`?(\w+)`?\s+(\w+(?:\(\d+(?:,\d+)?\))?)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        cols=[(c, m.group(3).upper() if c==m.group(2) else t) for c,t in cols]
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+PRIMARY\s+KEY\s*\((\w+)\)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        meta["pk"]=m.group(2); write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+UNIQUE\s*(?:\(\s*`?(\w+)`?\s*\))?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        if m.group(2) and m.group(2) not in meta.get("unique",[]): meta.setdefault("unique",[]).append(m.group(2))
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
                
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+DROP\s+PRIMARY\s+KEY',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        meta["pk"]=None; write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        # --- ADD CONSTRAINT FIX - ADD COLUMN er uporei thakte hobe ---
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+CONSTRAINT\s+`?(\w+)`?\s+PRIMARY\s+KEY\s*\(\s*`?(\w+)`?\s*\)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        meta["pk"]=m.group(3); write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+CONSTRAINT\s+`?(\w+)`?\s+UNIQUE\s*(?:\(\s*`?(\w+)`?\s*\))?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        if m.group(3) and m.group(3) not in meta.get("unique",[]): meta.setdefault("unique",[]).append(m.group(3))
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+CONSTRAINT\s+`?(\w+)`?\s+FOREIGN\s+KEY\s*\(\s*`?(\w+)`?\s*\)\s*REFERENCES\s+`?(\w+)`?\s*\(\s*`?(\w+)`?\s*\)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        meta.setdefault("fk",{})[m.group(3)]=(m.group(4),m.group(5)); write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+CONSTRAINT\s+`?(\w+)`?\s+CHECK\s*\(.+\)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
        
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+(?:COLUMN\s+)?`?(\w+)`?\s+(\w+(?:\(\d+(?:,\d+)?\))?)',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        cols.append((m.group(2),m.group(3).upper()))
        for r in rows: r[m.group(2)]=None
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'ALTER\s+TABLE\s+`?(\w+)`?\s+DROP\s+(?:COLUMN\s+)?`?(\w+)`?',cmd,re.I)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        cols=[c for c in cols if c[0]!=m.group(2)]
        for r in rows: r.pop(m.group(2),None)
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta); sync_info_schema(); return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('ANALYZE TABLE') or up.startswith('OPTIMIZE TABLE') or up.startswith('CHECK TABLE') or up.startswith('REPAIR TABLE'):
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"CREATE\s+USER\s+(?:IF\s+NOT\s+EXISTS\s+)?'?([^\'@\s]+)'?\s*@\s*'?([^\'\s]+)'?(?:\s+IDENTIFIED\s+BY\s+'([^']+)')?",cmd,re.I)
    if m:
        uname,host,pw=m.group(1),m.group(2) or "localhost",m.group(3) or ""
        cols,rows,_=read_afy("mysql","user")
        for r in rows:
            if r.get("User")==uname and r.get("Host")==host: return jsonify({"success":False,"code":1396,"message":f"ERROR 1396 (HY000): Operation CREATE USER failed for '{uname}'@'{host}'","current_db":CURRENT_DB["db"]})
        hp=make_hash(pw) if pw else ""
        rows.append({"Host":host,"User":uname,"Password":hp,"authentication_string":hp,"account_locked":"N","password_expired":"N"}); write_afy("mysql","user",cols,rows)
        d=poro('user.json')
        if 'users' not in d: d={"app":"AfiyaDB","version":VERSION,"totalUsers":0,"users":[]}
        if not any(u.get('email','').lower()==uname.lower() for u in d['users']):
            d['users'].append({"name":uname,"email":uname,"password":hp,"occupation":""}); d['totalUsers']=len(d['users']); lekho('user.json',d)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"DROP\s+USER\s+(?:IF\s+EXISTS\s+)?'?([^\'@\s]+)'?(?:\s*@\s*'([^']+)')?",cmd,re.I)
    if m:
        uname,host=m.group(1),m.group(2) or "localhost"
        cols,rows,_=read_afy("mysql","user"); rows=[r for r in rows if not (r.get("User")==uname and r.get("Host")==host)]; write_afy("mysql","user",cols,rows)
        d=poro('user.json'); d['users']=[u for u in d.get('users',[]) if u.get('email','').lower()!=uname.lower()]; d['totalUsers']=len(d['users']); lekho('user.json',d)
        cols2,rows2,_=read_afy("mysql","user_profile"); rows2=[r for r in rows2 if r.get("User")!=uname]; write_afy("mysql","user_profile",cols2,rows2)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"SET\s+PASSWORD\s*(?:FOR\s+'?([^\'@\s]+)'?(?:@'?([^\'\s]+)'?)?\s*)?=\s*'([^']+)'",cmd,re.I)
    if m:
        user=m.group(1) or "root"; hp=make_hash(m.group(3))
        cols,rows,_=read_afy("mysql","user")
        for r in rows:
            if r.get("User")==user: r["Password"]=hp; r["authentication_string"]=hp; r["password_expired"]="N"
        write_afy("mysql","user",cols,rows)
        d=poro('user.json')
        for u in d.get('users',[]):
            if u.get('email','').lower()==user.lower(): u['password']=hp
        lekho('user.json',d)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r"ALTER\s+USER\s+'?([^\'@\s]+)'?(?:@'?([^\'\s]+)'?)?\s+IDENTIFIED\s+BY\s+'([^']+)'",cmd,re.I)
    if m:
        hp=make_hash(m.group(3))
        cols,rows,_=read_afy("mysql","user")
        for r in rows:
            if r.get("User")==m.group(1): r["Password"]=hp; r["authentication_string"]=hp; r["password_expired"]="N"
        write_afy("mysql","user",cols,rows)
        d=poro('user.json')
        for u in d.get('users',[]):
            if u.get('email','').lower()==m.group(1).lower(): u['password']=hp
        lekho('user.json',d)
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('GRANT') or up.startswith('REVOKE'):
        # AfiyaDB তে privilege টেবিলে সত্যিই সেভ হচ্ছে
        try:
            cols, rows, _ = read_afy("mysql", "grants")
            if cols is None:
                cols = [("db","TEXT"),("sql","TEXT"),("time","TEXT")]
                rows = []
            rows.append({"db": CURRENT_DB["db"] or "", "sql": cmd, "time": time.strftime('%Y-%m-%d %H:%M:%S')})
            write_afy("mysql", "grants", cols, rows)
        except: pass
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
         # INSERT ... SET syntax
    m=re.match(r'INSERT\s+(?:IGNORE\s+)?INTO\s+`?(\w+)`?\s+SET\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        row={c:None for c,_ in cols}
        for part in split_values(m.group(2)):
            if "=" in part:
                k,v=part.split("=",1); row[k.strip().replace("`","")]=parse_value(v)
        err=check_insert(CURRENT_DB["db"],m.group(1),cols,rows,meta,row)
        if err: return jsonify({"success":False,"message":err,"current_db":CURRENT_DB["db"]})
        _w=get_warnings(cols,row); LAST_WARNINGS.extend(_w)
        rows.append(row); write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(1,warn=len(_w)),"current_db":CURRENT_DB["db"]})
    # INSERT ... ON DUPLICATE KEY UPDATE
    m=re.match(r'INSERT\s+INTO\s+`?(\w+)`?\s*(?:\(([^)]+)\))?\s+VALUES\s*(.+?)\s+ON\s+DUPLICATE\s+KEY\s+UPDATE\s+(.+)',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        col_names=[c.strip().replace("`","") for c in m.group(2).split(",")] if m.group(2) else [c for c,_ in cols]
        tuples=re.findall(r'\(([^()]+)\)',m.group(3))
        _aff=0; _dup=0; _w2=0
        for tup in tuples:
            vals=[parse_value(v) for v in split_values(tup)]; row={c:None for c,_ in cols}
            for cn,v in zip(col_names,vals): row[cn]=v
            _ww=get_warnings(cols,row); _w2+=len(_ww); LAST_WARNINGS.extend(_ww)
            found=None
            if meta.get("pk"):
                for r in rows:
                    if str(r.get(meta["pk"]))==str(row.get(meta["pk"])): found=r; break
            if found:
                _dup+=1; _aff+=2
                for part in split_values(m.group(4)):
                    if "=" in part:
                        k,v=part.split("=",1); found[k.strip().replace("`","")]=parse_value(v)
            else:
                _aff+=1; rows.append(row)
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(_aff,warn=_w2,dup=_dup,rec=len(tuples)),"current_db":CURRENT_DB["db"]})
           
    if up.startswith('INSERT') or up.startswith('REPLACE'):
        m=re.match(r'(?:INSERT\s+INTO|REPLACE\s+INTO)\s+`?(\w+)`?\s*(?:\(([^)]+)\))?\s+VALUES\s*(.+)',cmd,re.I|re.S)
        if m:
            cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
            if cols is None: return jsonify({"success":False,"code":1146,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
            col_names=[c.strip().replace("`","").replace('"',"") for c in m.group(2).split(",")] if m.group(2) else [c for c,_ in cols]
            tuples=re.findall(r'\(([^()]+)\)',m.group(3)); cnt=0; dup=0; tot_warn=0
            for tup in tuples:
                vals=[parse_value(v) for v in split_values(tup)]; row={c:None for c,_ in cols}
                for cn,v in zip(col_names,vals): row[cn]=v
                _w=get_warnings(cols,row); tot_warn+=len(_w); LAST_WARNINGS.extend(_w)
                err=check_insert(CURRENT_DB["db"],m.group(1),cols,rows,meta,row)
                if err:
                    if 'IGNORE' in up: dup+=1; continue
                    return jsonify({"success":False,"code":1062,"message":err,"current_db":CURRENT_DB["db"]})
                rows.append(row); cnt+=1
            write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
            return jsonify({"success":True,"result":qok(cnt,warn=tot_warn,dup=dup,rec=cnt+dup) if ('IGNORE' in up or dup>0) else qok(cnt,warn=tot_warn),"current_db":CURRENT_DB["db"]})
    m=re.match(r'INSERT\s+INTO\s+`?(\w+)`?(?:\s*\(([^)]+)\))?\s+SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+))?$',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1)); cols2,rows2,_=read_afy(CURRENT_DB["db"],m.group(4))
        if cols is None or cols2 is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        sel=m.group(3).strip()
        dest=[c.strip().strip("`") for c in m.group(2).split(",")] if m.group(2) else [c for c,_ in cols]
        cnt=0
        for r2 in rows2:
            if m.group(5) and not check_where(r2,m.group(5)): continue
            nr={c:None for c,_ in cols}
            if sel=="*":
                for k,v in r2.items():
                    if k in nr: nr[k]=v
            else:
                src_cols=[c.strip().strip("`") for c in sel.split(",")]
                for d,s in zip(dest,src_cols): nr[d]=r2.get(s)
            rows.append(nr); cnt+=1
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(cnt, rec=cnt, dup=0),"current_db":CURRENT_DB["db"]})
    m=re.match(r'UPDATE\s+`?(\w+)`?\s+SET\s+(.+?)(?:\s+WHERE\s+(.+))?$',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        sets={}
        for part in split_values(m.group(2)):
            if "=" in part:
                k,v=part.split("=",1); sets[k.strip().replace("`","").replace('"',"")]=parse_value(v)
        cnt=0
        for r in rows:
            if not m.group(3) or check_where(r,m.group(3)):
                for k,v in sets.items(): r[k]=v
                cnt+=1
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(cnt),"current_db":CURRENT_DB["db"]})
    m=re.match(r'DELETE\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+))?$',cmd,re.I|re.S)
    if m:
        cols,rows,meta=read_afy(CURRENT_DB["db"],m.group(1))
        if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        if not m.group(2):
            cnt=len(rows); rows=[]
        else:
            new=[r for r in rows if not check_where(r,m.group(2))]; cnt=len(rows)-len(new); rows=new
        write_afy(CURRENT_DB["db"],m.group(1),cols,rows,meta)
        return jsonify({"success":True,"result":qok(cnt),"current_db":CURRENT_DB["db"]})
        # SELECT 1+1, SELECT 'hi', SELECT @x, SELECT NOW() AS t - FROM ছাড়া
    m=re.match(r'SELECT\s+(.+)',cmd,re.I|re.S)
    if m and ' FROM ' not in up and ' FROM`' not in up:
        sel=m.group(1).strip()
        if sel.upper().startswith('VERSION()') or 'DATABASE()' in up or 'USER()' in up or 'NOW()' in up or 'CURDATE()' in up:
            pass # উপরে আগেই ধরা আছে
        else:
            # @x দেখাও
            mm=re.match(r'@(\w+)',sel)
            if mm: return jsonify({"success":True,"result":format_rows(["@"+mm.group(1)],[{"@"+mm.group(1):USER_VARS.get(mm.group(1),"NULL")}],sec()),"current_db":CURRENT_DB["db"]})
            # সংখ্যা / লেখা: SELECT 1, SELECT 'hi' AS x
            out={}
            for part in split_values(sel):
                if re.search(r'\s+AS\s+',part,re.I):
                    v,a=re.split(r'\s+AS\s+',part,flags=re.I)
                    a=a.strip().replace("`","")
                    # গাণিতিক হলে eval_expr দিয়ে হিসাব করো
                    if any(op in v for op in ['+','-','*','/','%','(']):
                        out[a]=eval_expr({}, v.strip())
                    else: out[a]=parse_value(v.strip())
                else:
                    if any(op in part for op in ['+','-','*','/','%','(']):
                        out[part.strip()]=eval_expr({}, part.strip())
                    else: out[part.strip()]=parse_value(part.strip())
            return jsonify({"success":True,"result":format_rows(list(out.keys()),[out],sec()),"current_db":CURRENT_DB["db"]})
                        
    if up.startswith('SELECT'):
        m=re.match(r'SELECT\s+(COUNT|SUM|AVG|MIN|MAX)\s*\(\s*(\*|\w+)\s*\)(?:\s+AS\s+`?(\w+)`?)?\s+FROM\s+`?([\w\.]+)`?(?:\s+WHERE\s+(.+))?$',cmd,re.I|re.S)
        if m:
            fn,col,alias,full,where=m.group(1).upper(),m.group(2),m.group(3),m.group(4),m.group(5)
            dbp,tn=(full.split(".",1) if "." in full else (CURRENT_DB["db"],full))
            cols,rows,_=read_afy(dbp,tn)
            if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
            if where: rows=[r for r in rows if check_where(r,where)]
            if fn=="COUNT": val=len(rows) if col=="*" else len([r for r in rows if r.get(col) is not None])
            elif fn=="SUM": val=sum(to_num(r.get(col)) for r in rows)
            elif fn=="AVG": val=(sum(to_num(r.get(col)) for r in rows)/len(rows) if rows else 0)
            elif fn=="MIN": val=min([to_num(r.get(col)) for r in rows],default=0)
            else: val=max([to_num(r.get(col)) for r in rows],default=0)
            col_name = alias if alias else f"{fn}({col})"
            return jsonify({"success":True,"result":format_rows([col_name],[{col_name:val}],sec()),"current_db":CURRENT_DB["db"]})
        if re.search(r'\s+UNION(\s+ALL)?\s+',cmd,re.I):
            parts=re.split(r'\s+UNION(?:\s+ALL)?\s+',cmd,flags=re.I); combined=[]; cols_out=None; seen=set(); is_all="UNION ALL" in up; sel="*"
            for p in parts:
                mm=re.match(r'SELECT\s+(?:DISTINCT\s+)?(.+?)\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+))?$',p.strip(),re.I|re.S)
                if mm:
                    cc,rr,_=read_afy(CURRENT_DB["db"],mm.group(2))
                    if cc:
                        cols_out=cc; sel=mm.group(1).strip()
                        for r in (rr or []):
                            if mm.group(3) and not check_where(r,mm.group(3)): continue
                            if sel!="*": r={c:eval_expr(r,c) for c in [s.strip() for s in sel.split(",")]}
                            k=str(r)
                            if not is_all and k in seen: continue
                            seen.add(k); combined.append(r)
            if cols_out: return jsonify({"success":True,"result":format_rows([c for c,_ in cols_out] if sel=="*" else [s.strip() for s in sel.split(",")],combined,sec()),"current_db":CURRENT_DB["db"]})
        # CROSS JOIN
        m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?\s+CROSS\s+JOIN\s+`?(\w+)`?',cmd,re.I|re.S)
        if m:
            t1,t2=m.group(2),m.group(3); cols1,rows1,_=read_afy(CURRENT_DB["db"],t1); cols2,rows2,_=read_afy(CURRENT_DB["db"],t2)
            joined=[]
            for r1 in (rows1 or []):
                for r2 in (rows2 or []):
                    nr={}; nr.update(r1); nr.update({f"{t2}_{k}":v for k,v in r2.items()}); joined.append(nr)
            out_cols=[c for c,_ in cols1]+[f"{t2}_{c}" for c,_ in cols2] if m.group(1).strip()=="*" else [s.strip() for s in m.group(1).split(",")]
            return jsonify({"success":True,"result":format_rows(out_cols,joined,sec()),"current_db":CURRENT_DB["db"]})
        # RIGHT JOIN
        m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?\s+RIGHT\s+JOIN\s+`?(\w+)`?\s+ON\s+`?(\w+)`?\.`?(\w+)`?\s*=\s*`?(\w+)`?\.`?(\w+)`?',cmd,re.I|re.S)
        if m:
            t1,t2=m.group(2),m.group(3); c1,c2=m.group(5),m.group(7)
            cols1,rows1,_=read_afy(CURRENT_DB["db"],t1); cols2,rows2,_=read_afy(CURRENT_DB["db"],t2)
            joined=[]
            for r2 in (rows2 or []):
                found=False
                for r1 in (rows1 or []):
                    if str(r1.get(c1))==str(r2.get(c2)):
                        nr={}; nr.update(r1); nr.update({f"{t2}_{k}":v for k,v in r2.items()}); joined.append(nr); found=True
                if not found:
                    nr={c:None for c,_ in cols1}; nr.update({f"{t2}_{k}":v for k,v in r2.items()}); joined.append(nr)
            sel=m.group(1).strip(); out_cols=[c for c,_ in cols1]+[f"{t2}_{c}" for c,_ in cols2] if sel=="*" else [s.strip() for s in sel.split(",")]
            return jsonify({"success":True,"result":format_rows(out_cols,joined,sec()),"current_db":CURRENT_DB["db"]})
        # MariaDB Fix: AS ছাড়া Alias - Employment E -> Employment AS E
        cmd = re.sub(r'FROM\s+`?(\w+)`?\s+`?(\w+)`?\s+JOIN', r'FROM \1 AS \2 JOIN', cmd, flags=re.I)
        cmd = re.sub(r'JOIN\s+`?(\w+)`?\s+`?(\w+)`?\s+ON', r'JOIN \1 AS \2 ON', cmd, flags=re.I)
        up = cmd.upper()  
        # 3 TABLE JOIN + GROUP BY + SUM(expr) - COMA Project Q7 এর জন্য
        m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+(?:INNER\s+|LEFT\s+)?JOIN\s+`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+ON\s+`?(\w+)`?\.`?(\w+)`?\s*=\s*`?(\w+)`?\.`?(\w+)`?\s+(?:INNER\s+|LEFT\s+)?JOIN\s+`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+ON\s+`?(\w+)`?\.`?(\w+)`?\s*=\s*`?(\w+)`?\.`?(\w+)`?(?:\s+WHERE\s+(.+?))?(?:\s+GROUP\s+BY\s+(.+?))?(?:\s+HAVING\s+(.+))?$',cmd,re.I|re.S)
        if m:
            sel_raw,t1,al1,t2,al2,c1,c2,t3,al3,c3,c4,where,gby_str,having=m.group(1),m.group(2),m.group(3),m.group(4),m.group(5),m.group(7),m.group(9),m.group(10),m.group(11),m.group(13),m.group(15),m.group(16),m.group(17),m.group(18)
            amap={}
            if al1: amap[al1]=t1
            if al2: amap[al2]=t2
            if al3: amap[al3]=t3
            amap[t1]=t1; amap[t2]=t2; amap[t3]=t3
            cols1,rows1,_=read_afy(CURRENT_DB["db"],t1); cols2,rows2,_=read_afy(CURRENT_DB["db"],t2); cols3,rows3,_=read_afy(CURRENT_DB["db"],t3)
            if cols1 is None or cols2 is None or cols3 is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
            joined12=[]
            for r1 in (rows1 or []):
                for r2 in (rows2 or []):
                    if str(r1.get(c1))==str(r2.get(c2)):
                        nr={}; nr.update(r1); nr.update(r2); joined12.append(nr)
            joined=[]
            for nr12 in joined12:
                for r3 in (rows3 or []):
                    if str(nr12.get(c3))==str(r3.get(c4)) or str(nr12.get(c4))==str(r3.get(c3)):
                        nr={}; nr.update(nr12); nr.update(r3)
                        if where:
                            w2=where
                            for a in amap: w2=w2.replace(a+".","")
                            if not check_where(nr,w2): continue
                        joined.append(nr)
            if gby_str:
                gcols=[g.strip().replace("`","").split(".")[-1] for g in gby_str.split(",")]
                groups={}
                for r in joined: groups.setdefault(tuple(str(r.get(c,"")) for c in gcols),[]).append(r)
                out=[]
                for k,gr in groups.items():
                    d={gcols[i]:k[i] for i in range(len(gcols))}
                    d["COUNT(*)"]=len(gr)
                    for s in sel_raw.split(","):
                        s=s.strip()
                        ma=re.match(r'(SUM|AVG|MIN|MAX|COUNT)\((.+)\)(?:\s+AS\s+`?(\w+)`?)?',s,re.I)
                        if ma:
                            fn,expr,alias=ma.group(1).upper(),ma.group(2),ma.group(3)
                            if fn=="COUNT": v=len(gr)
                            else:
                                vals=[to_num(eval_expr(x,expr)) for x in gr]
                                if fn=="SUM": v=sum(vals)
                                elif fn=="AVG": v=sum(vals)/len(vals) if vals else 0
                                elif fn=="MIN": v=min(vals,default=0)
                                else: v=max(vals,default=0)
                            d[alias or s]=v
                    if having and not check_where(d,having): continue
                    out.append(d)
                out_cols=[]
                for s in sel_raw.split(","):
                    s=s.strip().replace("`","")
                    if re.search(r'\s+AS\s+',s,re.I): out_cols.append(re.split(r'\s+AS\s+',s,flags=re.I)[1].strip())
                    else: out_cols.append(s.split(".")[-1] if "(" not in s else s)
                return jsonify({"success":True,"result":format_rows(out_cols,out,sec()),"current_db":CURRENT_DB["db"]})
            sel=sel_raw.strip()
            out_cols=[]
            for s in sel.split(","):
                s=s.strip().replace("`","")
                if re.search(r'\s+AS\s+',s,re.I): out_cols.append(re.split(r'\s+AS\s+',s,flags=re.I)[1].strip())
                else: out_cols.append(s.split(".")[-1])
            out_rows=[]
            for nr in joined:
                d2={}
                for s in sel.split(","):
                    s=s.strip()
                    if re.search(r'\s+AS\s+',s,re.I):
                        base,al=re.split(r'\s+AS\s+',s,flags=re.I); base=base.strip().split(".")[-1]; d2[al.strip()]=nr.get(base,"")
                    else: d2[s.strip().split(".")[-1]]=nr.get(s.strip().split(".")[-1],"")
                out_rows.append(d2)
            return jsonify({"success":True,"result":format_rows(out_cols,out_rows,sec()),"current_db":CURRENT_DB["db"]})
               
        # COMA Project - JOIN + GROUP BY + SUM(expr) একসাথে
        m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+(?:INNER\s+|LEFT\s+)?JOIN\s+`?(\w+)`?(?:\s+AS\s+`?(\w+)`?)?\s+ON\s+`?(\w+)`?\.`?(\w+)`?\s*=\s*`?(\w+)`?\.`?(\w+)`?(?:\s+WHERE\s+(.+?))?(?:\s+GROUP\s+BY\s+(.+?))?(?:\s+HAVING\s+(.+))?$',cmd,re.I|re.S)
        if m:
            sel_raw,t1,al1,t2,al2,c1,c2,where,gby_str,having=m.group(1),m.group(2),m.group(3),m.group(4),m.group(5),m.group(7),m.group(9),m.group(10),m.group(11),m.group(12)
            # alias map: E -> Employment, D -> Department
            amap={}
            if al1: amap[al1]=t1
            if al2: amap[al2]=t2
            amap[t1]=t1; amap[t2]=t2
            cols1,rows1,_=read_afy(CURRENT_DB["db"],t1); cols2,rows2,_=read_afy(CURRENT_DB["db"],t2)
            if cols1 is None or cols2 is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
            joined=[]
            for r1 in (rows1 or []):
                matched=False
                for r2 in (rows2 or []):
                    if str(r1.get(c1))==str(r2.get(c2)):
                        nr={}; nr.update(r1); nr.update(r2)
                        # alias দিয়ে WHERE চেক করার জন্য E.empname -> empname
                        if where:
                            w2=where
                            for a in amap: w2=w2.replace(a+".","")
                            if not check_where(nr,w2): continue
                        joined.append(nr); matched=True
                if "LEFT" in up and not matched: joined.append(r1)
            # GROUP BY থাকলে GROUP BY এর কোডে পাঠাও
            if gby_str:
                gcols=[g.strip().replace("`","").split(".")[-1] for g in gby_str.split(",")]
                groups={}
                for r in joined: groups.setdefault(tuple(str(r.get(c,"")) for c in gcols),[]).append(r)
                out=[]
                for k,gr in groups.items():
                    d={gcols[i]:k[i] for i in range(len(gcols))}
                    d["COUNT(*)"]=len(gr)
                    for s in sel_raw.split(","):
                        s=s.strip()
                        ma=re.match(r'(SUM|AVG|MIN|MAX|COUNT)\((.+)\)(?:\s+AS\s+`?(\w+)`?)?',s,re.I)                       
                        if ma:
                            fn,expr,alias=ma.group(1).upper(),ma.group(2),ma.group(3)
                            if fn=="COUNT": v=len(gr)
                            else:
                                vals=[eval_expr(x,expr) for x in gr]
                                vals=[to_num(v) for v in vals]
                                if fn=="SUM": v=sum(vals)
                                elif fn=="AVG": v=sum(vals)/len(vals) if vals else 0
                                elif fn=="MIN": v=min(vals,default=0)
                                else: v=max(vals,default=0)
                            d[alias or s]=v
                    if having and not check_where(d,having): continue
                    out.append(d)
                out_cols=[]
                for s in sel_raw.split(","):
                    s=s.strip().replace("`","")
                    if re.search(r'\s+AS\s+',s,re.I): out_cols.append(re.split(r'\s+AS\s+',s,flags=re.I)[1].strip())
                    else: out_cols.append(s.split(".")[-1] if "(" not in s else s)
                return jsonify({"success":True,"result":format_rows(out_cols,out,sec()),"current_db":CURRENT_DB["db"]})
            sel=sel_raw.strip()
            out_cols=[]
            for s in sel.split(","):
                s=s.strip().replace("`","")
                if re.search(r'\\s+AS\\s+',s,re.I): out_cols.append(re.split(r'\\s+AS\\s+',s,flags=re.I)[1].strip())
                else: out_cols.append(s.split(".")[-1])
            out_rows=[]
            for nr in joined:
                d2={}
                for s in sel.split(","):
                    s=s.strip()
                    if re.search(r'\\s+AS\\s+',s,re.I):
                        base,al=re.split(r'\s+AS\s+',s,flags=re.I); base=base.strip().split(".")[-1]; d2[al.strip()]=nr.get(base,"")
                    else: d2[s.strip().split(".")[-1]]=nr.get(s.strip().split(".")[-1],"")
                out_rows.append(d2)
            return jsonify({"success":True,"result":format_rows(out_cols,out_rows,sec()),"current_db":CURRENT_DB["db"]})  
        m=re.match(r'SELECT\s+(.+?)\s+FROM\s+`?(\w+)`?(?:\s+WHERE\s+(.+?))?\s+GROUP\s+BY\s+(.+?)(?:\s+HAVING\s+(.+))?$',cmd,re.I|re.S)
        if m:
            sel,tname,where,gby_str,having=m.group(1),m.group(2),m.group(3),m.group(4),m.group(5)
            gcols=[g.strip().replace("`","") for g in gby_str.split(",")]
            gcol=gcols[0]
            cols,rows,_=read_afy(CURRENT_DB["db"],tname)
            if cols is None: return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
            if where: rows=[r for r in rows if check_where(r,where)]
            groups={}
            for r in rows: groups.setdefault(tuple(str(r.get(c,"")) for c in gcols),[]).append(r)
            out=[]
            for k,gr in groups.items():
                d={gcols[i]:k[i] for i in range(len(gcols))}
                d["COUNT(*)"]=len(gr)
                # FIX: Count(*) / count(*) / COUNT(*) - তুমি যেভাবে লিখবে সেভাবেই চাবি বানাও
                for _s in sel.split(","):
                    _ss=_s.strip()
                    if re.match(r'COUNT\(.+\)', _ss, re.I) and ' AS ' not in _ss.upper():
                        d[_ss]=len(gr)
                    _mm2=re.match(r'COUNT\((\w+)\)', _ss, re.I)
                    if _mm2:
                        d[_ss]=len([x for x in gr if x.get(_mm2.group(1)) is not None])
                # AS দিয়ে নাম দিলেও যাতে চিনতে পারে
                for s in sel.split(","):
                    s=s.strip()
                    if re.search(r'COUNT\(\*\)\s+AS\s+(\w+)',s,re.I):
                        alias=re.split(r'\s+AS\s+',s,flags=re.I)[1].strip().replace("`","")
                        d[alias]=len(gr)
                for s in sel.split(","):
                    s=s.strip()
                    ma=re.match(r'(SUM|AVG|MIN|MAX)\((.+)\)(?:\s+AS\s+`?(\w+)`?)?',s,re.I)
                    if ma:
                        fn,expr,alias=ma.group(1).upper(),ma.group(2),ma.group(3)
                        vals=[to_num(eval_expr(x,expr)) for x in gr]
                        if fn=="SUM": v=sum(vals)
                        elif fn=="AVG": v=sum(vals)/len(vals) if vals else 0
                        elif fn=="MIN": v=min(vals,default=0)
                        else: v=max(vals,default=0)
                        d[alias or s]=v
                if having and not check_where(d,having): continue
                out.append(d)
            out_cols=[]
            for s in sel.split(","):
                s=s.strip().replace("`","")
                if re.search(r'\s+AS\s+',s,re.I):
                    out_cols.append(re.split(r'\s+AS\s+',s,flags=re.I)[1].strip())
                else:
                    out_cols.append(s)
            return jsonify({"success":True,"result":format_rows(out_cols,out,sec()),"current_db":CURRENT_DB["db"]})
        m=re.match(r'SELECT\s+(DISTINCT\s+)?(.+?)\s+FROM\s+`?([\w\.]+)`?(?:\s+WHERE\s+(.+?))?(?:\s+ORDER\s+BY\s+(\w+)(?:\s+(ASC|DESC))?)?(?:\s+LIMIT\s+(\d+)(?:\s*,\s*(\d+))?)?(?:\s+OFFSET\s+(\d+))?$',cmd,re.I|re.S)
        if m:
            is_distinct,sel,full,where,ocol,odir,lim,lim2,off=m.group(1),m.group(2).strip(),m.group(3),m.group(4),m.group(5),m.group(6),m.group(7),m.group(8),m.group(9)
            dbp,tn=(full.split(".",1) if "." in full else (CURRENT_DB["db"],full))
            cols,rows,_=read_afy(dbp,tn)
            if cols is None: return jsonify({"success":False,"code":1146,"message":f"ERROR 1146 (42S02): Table '{CURRENT_DB['db']}.{tn}' doesn't exist","current_db":CURRENT_DB["db"]})
            rows=list(rows or [])
            if where: rows=[r for r in rows if check_where(r,where)]
            if ocol: rows=sorted(rows,key=lambda r: sort_key(r.get(ocol,"")),reverse=(odir or "").upper()=="DESC")

            if sel=="*": out_cols=[c for c,_ in cols]; out_rows=rows
            else:
                out_cols=[]
                for s in split_values(sel):
                    s=s.strip().replace("`","").replace('"',"")
                    if re.search(r'\s+AS\s+',s,re.I): out_cols.append(re.split(r'\s+AS\s+',s,flags=re.I)[1].strip())
                    elif s.upper().startswith("CASE") or "(" in s: out_cols.append(s)
                    else: out_cols.append(s.split(".")[-1])
                out_rows=[]
                for r in rows:
                    nr={}
                    for i,s in enumerate(split_values(sel)):
                        s=s.strip(); base=s.split(".")[-1]
                        if re.search(r'\s+AS\s+',s,re.I): base=re.split(r'\s+AS\s+',s,flags=re.I)[0].strip()
                        nr[out_cols[i]]=eval_expr(r, base)
                    out_rows.append(nr)
            if is_distinct:
                seen=set(); uniq=[]
                for r in out_rows:
                    k=tuple(str(r.get(c)) for c in out_cols)
                    if k not in seen: seen.add(k); uniq.append(r)
                out_rows=uniq
            if lim2: out_rows=out_rows[int(lim):int(lim)+int(lim2)]
            elif lim:
                start=int(off) if off else 0; out_rows=out_rows[start:start+int(lim)]
            elif off: out_rows=out_rows[int(off):]
            return jsonify({"success":True,"result":format_rows(out_cols,out_rows,sec()),"current_db":CURRENT_DB["db"]})
        _toks=cmd.replace("*"," ").split()
        _near=_toks[1] if len(_toks)>1 else "SELECT"
        return jsonify({"success":False,"code":1064,"message":f"ERROR 1064 (42000): You have an error in your SQL syntax; check the manual that corresponds to your AfiyaDB server version for the right syntax to use near '{_near}' at line 1","current_db":CURRENT_DB["db"]})
    if up.startswith('MYSQLDUMP') or up.startswith('MARIADB-DUMP'): return jsonify({"success":True,"result":"Dump completed - Download from /mysqldump-all","current_db":CURRENT_DB["db"]})
    m=re.match(r'BACKUP\s+TABLE\s+`?(\w+)`?\s+TO\s+\'([^\']+)\'',cmd,re.I)
    if m:
        import os as _os
        src=afy_path(CURRENT_DB["db"],m.group(1))
        if not _os.path.exists(src): return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Table doesn't exist","current_db":CURRENT_DB["db"]})
        _os.makedirs(m.group(2),exist_ok=True)
        shutil.copy(src,_os.path.join(m.group(2),m.group(1)+".afy"))
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    m=re.match(r'RESTORE\s+TABLE\s+`?(\w+)`?\s+FROM\s+\'([^\']+)\'',cmd,re.I)
    if m:
        import os as _os
        src=_os.path.join(m.group(2),m.group(1)+".afy")
        if not _os.path.exists(src): return jsonify({"success":False,"code":1146,"message":"ERROR 1146 (42S02): Backup doesn't exist","current_db":CURRENT_DB["db"]})
        shutil.copy(src,afy_path(CURRENT_DB["db"],m.group(1))); sync_info_schema()
        return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    if up.startswith('BACKUP') or up.startswith('RESTORE'): return jsonify({"success":True,"result":f"Query OK, 0 rows affected ({sec()} sec)","current_db":CURRENT_DB["db"]})
    _toks=re.findall(r"[A-Za-z_][\w]*",cmd)
    _near=_toks[1] if len(_toks)>1 else (_toks[0] if _toks else cmd)
    _msg=f"ERROR 1064 (42000): You have an error in your SQL syntax; check the manual that corresponds to your AfiyaDB server version for the right syntax to use near '{_near}' at line 1"
    return jsonify({"success":False,"code":1064,"message":_msg,"current_db":CURRENT_DB["db"]})
if __name__=='__main__': app.run(port=5000,debug=True)