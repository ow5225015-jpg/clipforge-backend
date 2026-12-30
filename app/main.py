import os, uuid, json, subprocess, threading, shutil, re, base64, gc
from pathlib import Path
from urllib.parse import urlparse
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel; from app.reframe import plan_reframe_subprocess as plan_reframe, opencv_version; from app.pot import ensure_pot, stop_pot, pot_ok  # version via metadata, cv2 imported lazily in render

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage")).resolve()
STORAGE.mkdir(parents=True, exist_ok=True)
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "500"))
app = FastAPI(title="ClipForge AI Backend", version="1.2.0",
              description="Turn long videos into 9:16 viral clips. Only process videos you own or have rights to.")
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS", "https://clipforge-kzou.onrender.com").split(","),
                   allow_methods=["*"], allow_headers=["*"])
jobs = {}
lock = threading.Lock()

def run(cmd, timeout=1800):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode: raise RuntimeError((r.stderr or r.stdout)[-2000:])
    return r.stdout

def probe(p):
    out = run(["ffprobe","-v","quiet","-print_format","json","-show_format","-show_streams",str(p)])
    d = json.loads(out); dur = float(d["format"].get("duration",0))
    v = next((s for s in d["streams"] if s["codec_type"]=="video"), {})
    return {"duration":dur,"width":v.get("width"),"height":v.get("height")}

def esc(t): return t.replace("\\","").replace(":","\\:").replace("'","\\'").replace("%","\\%")[:90]

# --- URL download (YouTube etc.) -------------------------------------------
# Free path first: updated yt-dlp[default] (EJS) + Deno JS runtime + a local
# bgutil PO-token server (see Dockerfile). No paid proxy and no cookies are
# required for that. YouTube may still block datacenter IPs with
# LOGIN_REQUIRED / HTTP 429; a PO token does not bypass an IP login block.
# For videos you own, the legal fallbacks are: (1) upload the file directly
# (e.g. downloaded from YouTube Studio), or (2) set your OWN account cookies
# as a Render secret file / YTDLP_COOKIES_B64, or (3) your OWN proxy in
# YTDLP_PROXY. Never commit cookies or proxy credentials to git.
def cookies_path():
    for cand in (os.getenv("YTDLP_COOKIES_FILE"), "/etc/secrets/youtube-cookies.txt", "/etc/secrets/cookies.txt"):
        if cand and Path(cand).is_file(): return cand
    b64 = os.getenv("YTDLP_COOKIES_B64", "").strip()
    if b64:
        p = STORAGE / ".youtube-cookies.txt"
        try:
            p.write_bytes(base64.b64decode(b64)); p.chmod(0o600); return str(p)
        except Exception:
            return None
    return None

def is_youtube(url):
    h = (urlparse(url).hostname or "").lower()
    return h == "youtu.be" or h.endswith("youtube.com") or h.endswith("youtube-nocookie.com")

def download_url(url, job_dir):
    job_dir.mkdir(parents=True, exist_ok=True); ensure_pot() if is_youtube(url) else None
    cookies, proxy = cookies_path(), os.getenv("YTDLP_PROXY", "").strip()
    pot = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip()
    base = ["yt-dlp","--no-playlist","--retries","3","--fragment-retries","3",
            "--socket-timeout","30","--no-progress",
            "-f","bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
            "--merge-output-format","mp4","-o",str(job_dir/"src.%(ext)s")]
    if cookies: base += ["--cookies", cookies]
    if proxy: base += ["--proxy", proxy]
    if is_youtube(url) and pot:
        base += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot}"]
    # Player-client fallbacks: POT-backed clients, yt-dlp defaults, then
    # clients that do not need a PO token. With own cookies, defaults first.
    attempts = [None]
    if is_youtube(url):
        clients = ["mweb,tv,web_safari", None, "android_vr,web_embedded,tv_downgraded"]
        attempts = ([None] + clients) if cookies else clients
    errors = []
    for client in attempts:
        for old in job_dir.glob("src.*"): old.unlink(missing_ok=True)
        cmd = base + (["--extractor-args", f"youtube:player_client={client}"] if client else []) + [url]
        try:
            run(cmd, timeout=int(os.getenv("YTDLP_TIMEOUT", "900")))
        except Exception as e:
            errors.append(str(e)[-600:]); continue
        files = [p for p in job_dir.glob("src.*") if p.suffix not in (".part",".ytdl") and p.stat().st_size > 0]
        if files: return max(files, key=lambda p: p.stat().st_size)
        errors.append("yt-dlp finished but produced no file")
    detail = " | ".join(errors)[-1500:]
    if re.search(r"Sign in to confirm|LOGIN_REQUIRED|HTTP Error 429|not a bot", detail):
        raise RuntimeError("YouTube blocked this server's IP (login/429 check) even after the free PO-token + player-client fallbacks. "
            "For a video you own: upload the file directly, or set your own cookies as a Render secret "
            "(YTDLP_COOKIES_B64 / secret file youtube-cookies.txt), or set your own YTDLP_PROXY. Details: " + detail)
    raise RuntimeError("Download failed: " + detail)

def transcribe(audio: Path):
    if os.getenv("ENABLE_WHISPER") != "1":
        return {"engine":"fallback","segments":[],"note":"Set ENABLE_WHISPER=1 and pip install faster-whisper for real captions."}
    try:
        from faster_whisper import WhisperModel
        m = WhisperModel(os.getenv("WHISPER_MODEL","tiny"), device="cpu", compute_type="int8", cpu_threads=1, num_workers=1)
        segs, info = m.transcribe(str(audio), vad_filter=True)
        return {"engine":"faster-whisper","language":info.language,
                "segments":[{"start":s.start,"end":s.end,"text":s.text.strip()} for s in segs]}
    except Exception as e:
        return {"engine":"fallback","segments":[],"note":str(e)[:300]}

def moments(duration, segments, n):
    # Score transcript segments by energy words/length; else evenly spaced windows.
    clips=[]
    if segments:
        scored=sorted(segments, key=lambda s: len(s["text"])+(50 if any(w in s["text"].lower() for w in ["never","secret","money","free","how","why","best","amazing"]) else 0), reverse=True)
        for s in scored[:n]:
            start=max(0,s["start"]-2); clips.append({"start":round(start,2),"end":round(min(duration,start+30),2),"hook":s["text"][:80],"score":85})
    else:
        length=min(30, max(5,duration/max(n,1)))
        for i in range(n):
            start=round(i*(duration-length)/max(n-1,1),2) if n>1 else 0
            clips.append({"start":start,"end":round(min(duration,start+length),2),"hook":"Watch this moment","score":70})
    return sorted(clips,key=lambda c:c["start"])

def render(src, out, clip, hook, watermark, captions, info):
    plan = plan_reframe(src, clip["start"], clip["end"], info["width"], info["height"]); vf = plan["crop"] + ",scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"
    vf += f",drawbox=x=40:y=90:w=640:h=110:color=white@0.95:t=fill,drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='{esc(hook)}':fontcolor=black:fontsize=34:x=(w-text_w)/2:y=125"
    if captions:
        vf += f",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='{esc(captions)}':fontcolor=yellow:borderw=3:bordercolor=black:fontsize=40:x=(w-text_w)/2:y=h-220"
    wm=watermark.strip()[:60] if isinstance(watermark,str) and watermark.strip() else "Clipora AI"
    if watermark is not False:
        vf += f",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='{esc(wm)}':fontcolor=white@0.75:borderw=2:bordercolor=black:fontsize=28:x=w-text_w-24:y=h-60"
    run(["ffmpeg","-y","-ss",str(clip["start"]),"-i",str(src),"-t",str(max(1,clip["end"]-clip["start"])),
         "-vf",vf,"-c:v","libx264","-preset","superfast","-threads","1","-crf","23","-c:a","aac","-movflags","+faststart",str(out)]); return plan

def process(job_id, src: Path, n, hook, watermark):
    try:
        with lock: jobs[job_id].update(status="processing", progress=10)
        info=probe(src); job_dir=STORAGE/job_id; job_dir.mkdir(exist_ok=True)
        audio=job_dir/"audio.wav"
        run(["ffmpeg","-y","-i",str(src),"-vn","-ac","1","-ar","16000",str(audio)])
        with lock: jobs[job_id].update(progress=35)
        tr=transcribe(audio); gc.collect(); clips=moments(info["duration"], tr["segments"], n)
        stop_pot(); gc.collect(); jobs[job_id].update(progress=55, transcript=tr)
        outputs=[]
        for i,c in enumerate(clips,1):
            out=job_dir/f"clip-{i}.mp4"
            caps=" ".join(s["text"] for s in tr["segments"] if c["start"]<=s["start"]<c["end"])[:90]
            meta=render(src,out,c,hook or c["hook"],watermark,caps,info)
            outputs.append({**c,"file":out.name,"text":c["hook"],"download":f"/jobs/{job_id}/clips/{i}","reframe":{k:v for k,v in meta.items() if k!="crop"}})
            with lock: jobs[job_id].update(progress=55+int(45*i/max(len(clips),1)))
        with lock: jobs[job_id].update(status="done",progress=100,info=info,clips=outputs)
    except Exception as e:
        with lock: jobs[job_id].update(status="failed",error=str(e)[:2000])

def new_job():
    job_id=uuid.uuid4().hex[:12]
    with lock: jobs[job_id]={"id":job_id,"status":"queued","progress":0,"clips":[]}
    return job_id

def pot_ok(): return __import__("socket").socket().connect_ex(("127.0.0.1",4416))==0
PLANS={"free":{"price":0,"credits":100},"creator":{"price":9,"credits":1000},"pro":{"price":19,"credits":3000}} WALLETS={"trc20":"TYeEBjuFkpAWrsXopGfYDyQkEBm89udo1v","bep20":"0xb75763b48295062e55cd22ba6a3f0538bd2ca579","btc":"15sU6cYYgoNbrxqE6wS4wrMneqRprvG67q","binance":"926152717"} CHECKOUTS=STORAGE/"checkouts.jsonl"; PROOFS=STORAGE/"proofs"; PROOFS.mkdir(exist_ok=True) _hits={} @app.middleware("http") async def security_headers(request, call_next):     r=await call_next(request); r.headers["X-Content-Type-Options"]="nosniff"; r.headers["X-Frame-Options"]="DENY"; r.headers["Referrer-Policy"]="no-referrer"; r.headers["Strict-Transport-Security"]="max-age=31536000; includeSubDomains"; return r def _get_json(url, data=None):     import urllib.request     req=urllib.request.Request(url, data=json.dumps(data).encode() if data else None, headers={"Content-Type":"application/json","User-Agent":"CliporaAI/1.0"})     with urllib.request.urlopen(req, timeout=12) as resp: return json.loads(resp.read().decode()) def verify_tx(network, tx, price):     tx=tx.strip()     try:         if network=="trc20":             if not re.fullmatch(r"[0-9a-fA-F]{64}",tx): return False,"Invalid TRC20 tx hash"             d=_get_json("https://apilist.tronscanapi.com/api/transaction-info?hash="+tx)             t=d.get("tokenTransferInfo") or {}; amt=float(t.get("amount_str") or 0)/10**int(t.get("decimals") or 6)             ok=(t.get("to_address")==WALLETS["trc20"] and t.get("contract_address")=="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t" and amt>=price*0.99 and d.get("confirmed"))             return bool(ok), f"TRC20 USDT {amt} to {t.get('to_address')}"         if network=="bep20":             if not re.fullmatch(r"0x[0-9a-fA-F]{64}",tx): return False,"Invalid BEP20 tx hash"             d=_get_json("https://bsc-dataseed.binance.org/", {"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":[tx]})             rec=d.get("result") or {}             for log in rec.get("logs",[]):                 topics=log.get("topics",[])                 if log.get("address","").lower()=="0x55d398326f99059ff775485246999027b3197955" and len(topics)>=3 and topics[2][-40:].lower()==WALLETS["bep20"][2:].lower():                     amt=int(log.get("data","0x0"),16)/10**18; return amt>=price*0.99 and rec.get("status")=="0x1", f"BEP20 USDT {amt}"             return False,"No USDT transfer to our BEP20 wallet in this tx"         if network=="btc":             if not re.fullmatch(r"[0-9a-fA-F]{64}",tx): return False,"Invalid BTC txid"             d=_get_json("https://blockstream.info/api/tx/"+tx); sats=sum(o.get("value",0) for o in d.get("vout",[]) if o.get("scriptpubkey_address")==WALLETS["btc"])             p=_get_json("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd")["bitcoin"]["usd"]             usd=sats/10**8*p; return bool(d.get("status",{}).get("confirmed") and usd>=price*0.97), f"BTC ${usd:.2f} ({sats} sats)"     except Exception as e: return False,"Chain check unavailable: "+str(e)[:200]     return False,"Manual verification (Binance Pay)" def load_checkouts():     rows=[]     if CHECKOUTS.exists():         for line in CHECKOUTS.read_text().splitlines():             try: rows.append(json.loads(line))             except Exception: pass     return rows def save_checkouts(rows): CHECKOUTS.write_text("".join(json.dumps(r)+"
" for r in rows)) def require_admin(token):     t=os.getenv("ADMIN_TOKEN","")     if not t: raise HTTPException(503,"Set ADMIN_TOKEN in Render environment")     if not token or token!=t: raise HTTPException(401,"Invalid admin token") @app.get("/api/plans") def plans(): return {"plans":PLANS,"credits_per_clip":10,"wallets":WALLETS} @app.post("/api/checkout/crypto") async def crypto_checkout(request: Request, plan: str=Form(...), network: str=Form(...), email: str=Form(...), tx: str=Form(...), screenshot: UploadFile=None):     import time     ip=request.headers.get("x-forwarded-for",request.client.host if request.client else "?").split(",")[0].strip(); now=time.time()     _hits[ip]=[t for t in _hits.get(ip,[]) if now-t<3600]     if len(_hits[ip])>=5: raise HTTPException(429,"Too many checkout attempts. Try again in an hour.")     _hits[ip].append(now)     if plan not in ("creator","pro") or network not in WALLETS: raise HTTPException(400,"Unknown plan or network")     email=email.strip().lower(); tx=tx.strip()     if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email) or len(tx)<6 or len(tx)>200: raise HTTPException(400,"Valid email and transaction hash required")     rows=load_checkouts()     if any(r["tx"].lower()==tx.lower() for r in rows): raise HTTPException(409,"This transaction was already submitted")     proof=""     if screenshot is not None and screenshot.filename:         if not (screenshot.content_type or "").startswith("image/"): raise HTTPException(400,"Screenshot must be an image")         data=await screenshot.read(2*1024*1024+1)         if len(data)>2*1024*1024: raise HTTPException(413,"Screenshot max 2MB")         proof=uuid.uuid4().hex[:12]+Path(screenshot.filename).suffix.lower()[:8]; (PROOFS/proof).write_bytes(data)     ok,detail=verify_tx(network,tx,PLANS[plan]["price"])     rec={"id":uuid.uuid4().hex[:12],"ts":int(now),"plan":plan,"price":PLANS[plan]["price"],"credits":PLANS[plan]["credits"],"network":network,"email":email,"tx":tx,"proof":proof,"status":"auto_verified" if ok else "pending_verification","verify_detail":detail,"ip":ip}     with lock: rows.append(rec); save_checkouts(rows)     return {k:rec[k] for k in ("id","plan","credits","status","verify_detail")} @app.get("/api/admin/checkouts") def admin_checkouts(x_admin_token: str=Header("")):     require_admin(x_admin_token); return {"checkouts":load_checkouts()[-200:],"plans":PLANS} @app.post("/api/admin/checkouts/{cid}/{action}") def admin_action(cid: str, action: str, x_admin_token: str=Header("")):     require_admin(x_admin_token)     if action not in ("approve","reject"): raise HTTPException(400,"Unknown action")     rows=load_checkouts()     for r in rows:         if r["id"]==cid:             r["status"]="approved" if action=="approve" else "rejected"; r["credits_granted"]=r["credits"] if action=="approve" else 0             with lock: save_checkouts(rows)             return r     raise HTTPException(404,"Checkout not found") @app.get("/api/admin/proofs/{name}") def admin_proof(name: str, x_admin_token: str=Header("")):     require_admin(x_admin_token); p=(PROOFS/Path(name).name).resolve()     if PROOFS.resolve() not in p.parents or not p.exists(): raise HTTPException(404,"Proof not found")     return FileResponse(p) @app.get("/health")
def health():
    try:
        from yt_dlp.version import __version__ as ytdlp_version
    except Exception:
        ytdlp_version=None
    return {"ok":True,"service":"clipforge-backend","whisper":os.getenv("ENABLE_WHISPER")=="1",
            "yt_dlp":ytdlp_version,"deno":bool(shutil.which("deno")),
            "pot_ok":pot_ok(),
            "opencv":opencv_version(),"face_tracking":os.getenv("FACE_TRACKING","1")!="0","cookies_configured":bool(cookies_path()),"proxy_configured":bool(os.getenv("YTDLP_PROXY"))}

@app.get("/")
def root(): return {"name":"ClipForge AI Backend","docs":"/docs","health":"/health"}

class UrlJob(BaseModel):
    url: str; clips: int=3; hook: str=""; watermark: bool | str=True

@app.post("/jobs/url")
def url_job(req: UrlJob, bg: BackgroundTasks):
    if urlparse(req.url).scheme not in ("http","https"):
        raise HTTPException(400,"url must start with http:// or https://")
    job_id=new_job(); job_dir=STORAGE/job_id; job_dir.mkdir(parents=True,exist_ok=True)
    def work():
        try:
            src=download_url(req.url, job_dir)
        except Exception as e:
            with lock: jobs[job_id].update(status="failed",error=str(e)[:2000])
            return
        process(job_id,src,max(1,min(req.clips,20)),req.hook,req.watermark)
    bg.add_task(work)
    return {"id":job_id,"status":"queued"}

@app.post("/jobs/upload")
async def upload_job(bg: BackgroundTasks, file: UploadFile=File(...), clips: int=Form(3), hook: str=Form(""), watermark: str=Form("")):
    if not (file.content_type or "").startswith("video/"):
        raise HTTPException(400,"Please upload a video file")
    job_id=new_job(); job_dir=STORAGE/job_id; job_dir.mkdir(parents=True,exist_ok=True)
    src=job_dir/("src"+Path(file.filename or "video.mp4").suffix.lower())
    size=0
    with src.open("wb") as f:
        while chunk:=await file.read(1024*1024):
            size+=len(chunk)
            if size>MAX_MB*1024*1024: raise HTTPException(413,f"Max {MAX_MB}MB")
            f.write(chunk)
    bg.add_task(process,job_id,src,max(1,min(clips,20)),hook,watermark)
    return {"id":job_id,"status":"queued"}

@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    if job_id not in jobs: raise HTTPException(404,"Job not found (free Render disk is ephemeral)")
    return jobs[job_id]

@app.get("/jobs/{job_id}/files/{name}")
def download(job_id: str, name: str):
    p=(STORAGE/job_id/Path(name).name).resolve()
    if STORAGE not in p.parents or not p.exists(): raise HTTPException(404,"File not found")
    return FileResponse(p, media_type="video/mp4", filename=p.name)


@app.get("/jobs/{job_id}/clips/{n}")
def download_clip(job_id: str, n: int):
    return download(job_id, f"clip-{n}.mp4")
