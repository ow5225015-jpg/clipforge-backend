import os, uuid, json, subprocess, threading, shutil, re, base64, gc, sys, time, tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel; from app.reframe import plan_reframe_subprocess as plan_reframe, opencv_version; from app.pot import ensure_pot, stop_pot, pot_ok; from app.designs import build_filter, design_for, LAYOUTS, DESIGNS  # version via metadata, cv2 imported lazily in render

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage")).resolve()
STORAGE.mkdir(parents=True, exist_ok=True)
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "250"))
MAX_HEIGHT = int(os.getenv("MAX_DOWNLOAD_HEIGHT", "480"))
# Render free tier is 512MB: never run two heavy jobs at once.
JOB_SEMAPHORE = threading.BoundedSemaphore(max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1"))))
app = FastAPI(title="ClipForge AI Backend", version="1.3.0",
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
def _cookies_source():
    """Path of the configured cookies file, or None. Never reads contents."""
    for cand in (os.getenv("YTDLP_COOKIES_FILE"), "/etc/secrets/youtube-cookies.txt", "/etc/secrets/cookies.txt"):
        if cand and Path(cand).is_file(): return cand
    return None

def cookies_configured():
    return bool(_cookies_source() or os.getenv("YTDLP_COOKIES_B64", "").strip())

@contextmanager
def writable_cookies(job_dir):
    """Yield a per-job writable copy of the cookies file (or None).

    yt-dlp rewrites the --cookies file on exit, but Render secret files
    (/etc/secrets/...) are mounted read-only, so passing the secret path
    directly fails with a read-only-filesystem error. Copy it into the
    private temp directory outside STORAGE (mode 0600, so it is never
    reachable via the /jobs/{id}/files/ route), hand yt-dlp the copy, and
    delete it afterwards. Contents are never logged or returned.
    """
    src = _cookies_source()
    b64 = "" if src else os.getenv("YTDLP_COOKIES_B64", "").strip()
    if not src and not b64:
        yield None
        return
    tmp_dir = Path(tempfile.mkdtemp(prefix="clipora-cookies-"))
    dst = tmp_dir / "youtube-cookies.txt"
    try:
        if src:
            shutil.copyfile(src, dst)
        else:
            dst.write_bytes(base64.b64decode(b64))
        dst.chmod(0o600)
    except Exception:
        # Unreadable/invalid cookie config: fall back to no cookies rather
        # than failing the job; the download error path explains options.
        shutil.rmtree(tmp_dir, ignore_errors=True)
        yield None
        return
    try:
        yield str(dst)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

def is_youtube(url):
    h = (urlparse(url).hostname or "").lower()
    return h == "youtu.be" or h.endswith("youtube.com") or h.endswith("youtube-nocookie.com")

def download_url(url, job_dir):
    # Per-job writable cookie copy (secret files are read-only); the copy
    # is deleted when this returns/raises. See writable_cookies().
    with writable_cookies(job_dir) as cookies:
        return _download_url(url, job_dir, cookies)

def _download_url(url, job_dir, cookies):
    job_dir.mkdir(parents=True, exist_ok=True); ensure_pot() if is_youtube(url) else None
    proxy = os.getenv("YTDLP_PROXY", "").strip()
    pot = os.getenv("POT_PROVIDER_URL", "http://127.0.0.1:4416").strip()
    # Prefer a single progressive file (YouTube: 360p) so there is no
    # ffmpeg merge step; cap height to keep RAM/disk tiny on 512MB.
    base = ["yt-dlp","--no-playlist","--retries","2","--fragment-retries","2",
            "--socket-timeout","30","--no-progress","--concurrent-fragments","1",
            "--http-chunk-size","1M","--no-mtime",
            "-f",f"b[height<={MAX_HEIGHT}][ext=mp4]/b[height<={MAX_HEIGHT}]/bv*[height<={MAX_HEIGHT}]+ba/b[height<={MAX_HEIGHT}]",
            "--merge-output-format","mp4","-o",str(job_dir/"src.%(ext)s")]
    if cookies: base += ["--cookies", cookies]
    if proxy: base += ["--proxy", proxy]
    if is_youtube(url) and pot:
        base += ["--extractor-args", f"youtubepot-bgutilhttp:base_url={pot}"]
    # android_vr first (worked in the local report, no PO token needed);
    # retries force IPv4, then the other clients remain as fallbacks.
    attempts = [(None, False), (None, True)]  # retry once forcing IPv4
    if is_youtube(url):
        clients = [("android_vr", False), ("android_vr", True), ("mweb,tv,web_safari", True), (None, True), ("web_embedded,tv_downgraded", True)]
        attempts = [("android_vr", False), ("android_vr", True), (None, True), ("mweb,tv", True)] if cookies else clients
    errors = []
    for client, force_ipv4 in attempts:
        for old in job_dir.glob("src.*"): old.unlink(missing_ok=True)
        cmd = base + (["--force-ipv4"] if force_ipv4 else []) + (["--extractor-args", f"youtube:player_client={client}"] if client else []) + [url]
        try:
            run(cmd, timeout=int(os.getenv("YTDLP_TIMEOUT", "900")))
        except Exception as e:
            errors.append(f"[{client or 'default'}{'+ipv4' if force_ipv4 else ''}] " + str(e)[-600:]); continue
        files = [p for p in job_dir.glob("src.*") if p.suffix not in (".part",".ytdl") and p.stat().st_size > 0]
        if files:
            stop_pot(); gc.collect()  # free Deno RAM before Whisper/ffmpeg
            return max(files, key=lambda p: p.stat().st_size)
        errors.append("yt-dlp finished but produced no file")
    stop_pot(); gc.collect()
    detail = " | ".join(errors)[-1500:]
    if re.search(r"Sign in to confirm|LOGIN_REQUIRED|HTTP Error 429|not a bot", detail):
        raise RuntimeError("YouTube blocked this server's IP (login/429 check) even after the free PO-token + player-client fallbacks. "
            "For a video you own: upload the file directly, or set your own cookies as a Render secret "
            "(YTDLP_COOKIES_B64 / secret file youtube-cookies.txt), or set your own YTDLP_PROXY. Details: " + detail)
    raise RuntimeError("Download failed: " + detail)

def transcribe(audio: Path):
    """Run Whisper in a child process so model RAM is fully freed
    before OpenCV face-tracking / ffmpeg rendering (512MB tier)."""
    if os.getenv("ENABLE_WHISPER") != "1":
        return {"engine":"fallback","segments":[],"note":"Set ENABLE_WHISPER=1 and pip install faster-whisper for real captions."}
    try:
        r = subprocess.run([sys.executable, "-m", "app.transcribe", str(audio)],
                           capture_output=True, text=True,
                           timeout=int(os.getenv("WHISPER_TIMEOUT", "1200")))
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout)[-500:])
        return json.loads(r.stdout.strip().splitlines()[-1])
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

def render(src, out, clip, hook, watermark, captions, info, layout="auto", design="variety", index=1, tracking=True):
    plan = plan_reframe(src, clip["start"], clip["end"], info["width"], info["height"]) if tracking or layout != "auto" else {"crop": "crop=ih*9/16:ih:(iw-ih*9/16)/2:0", "mode": "center"}; d = design_for(index, design); vf = build_filter(plan, layout, d, hook, captions, watermark, esc); plan = {**plan, "layout": layout, "design": d["name"], "tracking": bool(tracking)}
    pass  # hook/captions/watermark drawn by designs.build_filter
    if captions:
        pass
    wm=watermark.strip()[:60] if isinstance(watermark,str) and watermark.strip() else "Vortclip AI"
    if watermark is not False:
        pass
    run(["ffmpeg","-nostdin","-loglevel","error","-y","-ss",str(clip["start"]),"-i",str(src),"-t",str(max(1,clip["end"]-clip["start"])),
         "-filter_threads","1","-filter_complex_threads","1",
         "-filter_complex",vf,"-map","[vout]","-map","0:a?","-c:v","libx264","-preset","veryfast","-threads","1",
         "-x264-params","rc-lookahead=0:sync-lookahead=0","-crf","24","-max_muxing_queue_size","256",
         "-c:a","aac","-b:a","96k","-movflags","+faststart",str(out)]); return plan

def process(job_id, src: Path, n, hook, watermark, layout="auto", design="variety", tracking=True, charge=None):
    try:
        with lock: jobs[job_id].update(status="processing", progress=10)
        info=probe(src); job_dir=STORAGE/job_id; job_dir.mkdir(exist_ok=True)
        audio=job_dir/"audio.wav"
        run(["ffmpeg","-nostdin","-loglevel","error","-y","-threads","1","-i",str(src),"-vn","-ac","1","-ar","16000",str(audio)])
        with lock: jobs[job_id].update(progress=35)
        tr=transcribe(audio); audio.unlink(missing_ok=True); gc.collect(); clips=moments(info["duration"], tr["segments"], n)
        stop_pot(); gc.collect(); jobs[job_id].update(progress=55, transcript=tr)
        outputs=[]
        for i,c in enumerate(clips,1):
            out=job_dir/f"clip-{i}.mp4"
            caps=" ".join(s["text"] for s in tr["segments"] if c["start"]<=s["start"]<c["end"])[:90]
            meta=render(src,out,c,hook or c["hook"],watermark,caps,info,layout,design,i,tracking); gc.collect()
            outputs.append({**c,"file":out.name,"text":c["hook"],"download":f"/jobs/{job_id}/clips/{i}","reframe":{k:v for k,v in meta.items() if k!="crop"}})
            with lock: jobs[job_id].update(progress=55+int(45*i/max(len(clips),1)))
        # Free disk/RAM: source no longer needed once clips exist.
        try: src.unlink(missing_ok=True)
        except Exception: pass
        gc.collect()
        with lock: jobs[job_id].update(status="done",progress=100,info=info,clips=outputs)
    except Exception as e:
        with lock: jobs[job_id].update(status="failed",error=str(e)[:2000])
        credits.refund_charge(charge, job_id)

def new_job():
    job_id=uuid.uuid4().hex[:12]
    with lock: jobs[job_id]={"id":job_id,"status":"queued","progress":0,"clips":[]}
    return job_id

def pot_ok(): return __import__("socket").socket().connect_ex(("127.0.0.1",4416))==0
from app import credits
from app.payments import router as _pr; app.include_router(_pr); app.add_api_route("/health", lambda: health(), methods=["GET"])
def health():
    try:
        from yt_dlp.version import __version__ as ytdlp_version
    except Exception:
        ytdlp_version=None
    return {"ok":True,"credits_enforcement":credits.enforcement_enabled(),"credits_per_clip":credits.credits_per_clip(),"service":"clipforge-backend","whisper":os.getenv("ENABLE_WHISPER")=="1",
            "yt_dlp":ytdlp_version,"deno":bool(shutil.which("deno")),
            "pot_ok":pot_ok(),
            "opencv":opencv_version(),"face_tracking":os.getenv("FACE_TRACKING","1")!="0","cookies_configured":cookies_configured(),"proxy_configured":bool(os.getenv("YTDLP_PROXY")),"max_download_height":MAX_HEIGHT,"max_concurrent_jobs":int(os.getenv("MAX_CONCURRENT_JOBS","1")),"version":"1.3.0"}

@app.get("/")
def root(): return {"name":"ClipForge AI Backend","docs":"/docs","health":"/health"}

class UrlJob(BaseModel):
    url: str; clips: int=3; hook: str=""; watermark: bool | str=True; layout: str="auto"; design: str="variety"; tracking: bool=True


def _charge(authorization, clips, job_id):
    try:
        return credits.charge_for_job(authorization, clips, job_id)
    except credits.CreditError as exc:
        raise HTTPException(exc.status, exc.detail)

@app.get("/api/credits/balance")
def credits_balance(authorization: str = Header(default="")):
    if not credits.enforcement_enabled():
        return {"enforcement": False, "balance": None, "credits_per_clip": credits.credits_per_clip()}
    try:
        user = credits.verify_user(authorization)
        return {"enforcement": True, "balance": credits.balance(user), "credits_per_clip": credits.credits_per_clip(), "email": user.email}
    except credits.CreditError as exc:
        raise HTTPException(exc.status, exc.detail)

@app.post("/jobs/url")
def url_job(req: UrlJob, bg: BackgroundTasks,authorization:str=Header(default="")):
    if urlparse(req.url).scheme not in ("http","https"):
        raise HTTPException(400,"url must start with http:// or https://")
    job_id=new_job(); job_dir=STORAGE/job_id; job_dir.mkdir(parents=True,exist_ok=True)
    def work():
        with JOB_SEMAPHORE:  # one heavy job at a time on 512MB
            try:
                src=download_url(req.url, job_dir)
            except Exception as e:
                with lock: jobs[job_id].update(status="failed",error=str(e)[:2000])
                credits.refund_charge(charge, job_id)
                return
            process(job_id,src,max(1,min(req.clips,20)),req.hook,req.watermark,req.layout,req.design,req.tracking,charge)
    charge=_charge(authorization,max(1,min(req.clips,20)),job_id)
    bg.add_task(work)
    return {"id":job_id,"status":"queued","credits":charge}

@app.post("/jobs/upload")
async def upload_job(bg: BackgroundTasks, file: UploadFile=File(...), clips: int=Form(3), hook: str=Form(""), watermark: str=Form(""), layout: str=Form("auto"), design: str=Form("variety"), tracking: bool=Form(True),authorization:str=Header(default="")):
    if not (file.content_type or "").startswith("video/"):
        raise HTTPException(400,"Please upload a video file")
    job_id=new_job(); job_dir=STORAGE/job_id; job_dir.mkdir(parents=True,exist_ok=True)
    src=job_dir/("src"+Path(file.filename or "video.mp4").suffix.lower())
    size=0
    with src.open("wb") as f:
        while chunk:=await file.read(256*1024):
            size+=len(chunk)
            if size>MAX_MB*1024*1024: raise HTTPException(413,f"Max {MAX_MB}MB")
            f.write(chunk)
    charge=_charge(authorization,max(1,min(clips,20)),job_id)
    def _work():
        with JOB_SEMAPHORE:
            process(job_id,src,max(1,min(clips,20)),hook,watermark,layout,design,tracking,charge)
    bg.add_task(_work)
    return {"id":job_id,"status":"queued","credits":charge}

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


@app.get("/api/layouts")
def layouts():
    return {"layouts": LAYOUTS, "designs": [d["name"] for d in DESIGNS], "design_mode": "variety = clips 1-20 each get a different design"}


# --- Owner Pro status + no watermark (server-verified via Supabase) ---
_OWNER_JOBS = set()
_charge_standard = _charge
_process_standard = process

def _charge(authorization, clips, job_id):
    charge = _charge_standard(authorization, clips, job_id)
    if isinstance(charge, dict) and charge.get("owner"):
        _OWNER_JOBS.add(job_id)
    return charge

def process(*args, **kwargs):
    job_id = args[0] if args else kwargs.get("job_id")
    charge = kwargs.get("charge")
    if charge is None and len(args) > 8:
        charge = args[8]
    if job_id in _OWNER_JOBS or (isinstance(charge, dict) and charge.get("owner")):
        if len(args) > 4:
            args = args[:4] + (False,) + args[5:]
      
    return _process_standard(*args, **kwargs)

@app.get("/api/credits/me")
def credits_me(authorization: str | None = Header(default=None)):
    try:
        user = credits.verify_user(authorization)
    except credits.CreditError as e:
        raise HTTPException(e.status, e.detail)
    return credits.balance_info(user)


@app.middleware("http")
async def _owner_balance_fields(request, call_next):
    response = await call_next(request)
    if request.url.path == "/api/credits/balance" and request.headers.get("authorization"):
        try:
            user = credits.verify_user(request.headers.get("authorization"))
        except Exception:
            return response
        if credits.is_owner(user):
            return JSONResponse({"balance": credits.balance(user), "enforcement_enabled": True, "credits_per_clip": 0, "owner": True, "unlimited": True, "plan": "owner_pro", "watermark": False, "email": user.get("email")})
    return response


@app.middleware("http")
async def _owner_balance_correct(request, call_next):
    response = await call_next(request)
    if request.url.path == "/api/credits/balance" and request.headers.get("authorization"):
        try:
            user = credits.verify_user(request.headers.get("authorization"))
        except Exception:
            return response
        if credits.is_owner(user):
            return JSONResponse({"balance": credits.balance(user), "enforcement": True, "enforcement_enabled": True, "credits_per_clip": 0, "owner": True, "unlimited": True, "plan": "owner_pro", "watermark": False, "email": user.get("email")}, headers={"Access-Control-Allow-Origin": "https://clipforge-kzou.onrender.com"})
    return response


@app.middleware("http")
async def _owner_balance_final(request, call_next):
    if request.url.path == "/api/credits/balance" and request.headers.get("authorization"):
        try:
            user = credits.verify_user(request.headers.get("authorization"))
        except Exception:
            return await call_next(request)
        if credits.is_owner(user):
            info = credits.balance_info(user)
            return JSONResponse({"balance": info["balance"], "enforcement": True, "credits_per_clip": 0, "owner": True, "unlimited": True, "plan": "owner_pro", "watermark": False, "email": info["email"]}, headers={"Access-Control-Allow-Origin": "https://clipforge-kzou.onrender.com"})
    return await call_next(request)
