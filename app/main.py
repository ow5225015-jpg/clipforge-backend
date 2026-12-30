import os, uuid, json, subprocess, threading, shutil, re
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

STORAGE = Path(os.getenv("STORAGE_DIR", "./storage")).resolve()
STORAGE.mkdir(parents=True, exist_ok=True)
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "500"))
app = FastAPI(title="ClipForge AI Backend", version="1.0.0",
    description="Turn long videos into 9:16 viral clips. Only process videos you own or have rights to.")
app.add_middleware(CORSMiddleware, allow_origins=os.getenv("CORS_ORIGINS","*").split(","),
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

def transcribe(audio: Path):
    if os.getenv("ENABLE_WHISPER") != "1":
        return {"engine":"fallback","segments":[],"note":"Set ENABLE_WHISPER=1 and pip install faster-whisper for real captions."}
    try:
        from faster_whisper import WhisperModel
        m = WhisperModel(os.getenv("WHISPER_MODEL","tiny"), device="cpu", compute_type="int8")
        segs, info = m.transcribe(str(audio), vad_filter=True)
        return {"engine":"faster-whisper","language":info.language,
                "segments":[{"start":s.start,"end":s.end,"text":s.text.strip()} for s in segs]}
    except Exception as e:
        return {"engine":"fallback","segments":[],"note":str(e)[:300]}

def moments(duration, segments, n):
    # Score transcript segments by energy words/length; else evenly spaced windows.
    clips=[]
    if segments:
        scored=sorted(segments, key=lambda s: len(s["text"])+ (50 if any(w in s["text"].lower() for w in ["never","secret","money","free","how","why","best","amazing"]) else 0), reverse=True)
        for s in scored[:n]:
            start=max(0,s["start"]-2); clips.append({"start":round(start,2),"end":round(min(duration,start+30),2),"hook":s["text"][:80],"score":85})
    else:
        length=min(30, max(5,duration/max(n,1)))
        for i in range(n):
            start=round(i*(duration-length)/max(n-1,1),2) if n>1 else 0
            clips.append({"start":start,"end":round(min(duration,start+length),2),"hook":"Watch this moment","score":70})
    return sorted(clips,key=lambda c:c["start"])

def render(src, out, clip, hook, watermark, captions):
    vf = "crop='min(iw,ih*9/16)':ih,scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"
    vf += f",drawbox=x=40:y=90:w=640:h=110:color=white@0.95:t=fill,drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='{esc(hook)}':fontcolor=black:fontsize=34:x=(w-text_w)/2:y=125"
    if captions:
        vf += f",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='{esc(captions)}':fontcolor=yellow:borderw=3:bordercolor=black:fontsize=40:x=(w-text_w)/2:y=h-220"
    if watermark:
        vf += ",drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='ClipForge AI':fontcolor=white@0.75:borderw=2:bordercolor=black:fontsize=28:x=w-text_w-24:y=h-60"
    run(["ffmpeg","-y","-ss",str(clip["start"]),"-i",str(src),"-t",str(max(1,clip["end"]-clip["start"])),
         "-vf",vf,"-c:v","libx264","-preset","veryfast","-crf","23","-c:a","aac","-movflags","+faststart",str(out)])

def process(job_id, src: Path, n, hook, watermark):
    try:
        with lock: jobs[job_id].update(status="processing", progress=10)
        info=probe(src); job_dir=STORAGE/job_id; job_dir.mkdir(exist_ok=True)
        audio=job_dir/"audio.wav"
        run(["ffmpeg","-y","-i",str(src),"-vn","-ac","1","-ar","16000",str(audio)])
        with lock: jobs[job_id].update(progress=30, info=info)
        tr=transcribe(audio)
        clips=moments(info["duration"], tr["segments"], n)
        outs=[]
        for i,c in enumerate(clips):
            out=job_dir/f"clip-{i+1}.mp4"
            render(src,out,c,hook or c["hook"],watermark,c["hook"] if tr["segments"] else "")
            outs.append({**c,"file":out.name,"download":f"/jobs/{job_id}/clips/{i+1}"})
            with lock: jobs[job_id].update(progress=30+int(65*(i+1)/len(clips)))
        with lock: jobs[job_id].update(status="done",progress=100,clips=outs,transcript=tr)
    except Exception as e:
        with lock: jobs[job_id].update(status="failed",error=str(e)[:1000])

def new_job():
    jid=uuid.uuid4().hex[:12]
    with lock: jobs[jid]={"id":jid,"status":"queued","progress":0,"clips":[]}
    return jid

@app.get("/health")
def health(): return {"ok":True,"service":"clipforge-backend","ffmpeg":bool(shutil.which("ffmpeg")),"whisper_enabled":os.getenv("ENABLE_WHISPER")=="1"}

@app.post("/jobs/upload")
async def upload(bg: BackgroundTasks, file: UploadFile=File(...), clips:int=Form(5), hook:str=Form(""), watermark:bool=Form(True)):
    jid=new_job(); d=STORAGE/jid; d.mkdir(parents=True,exist_ok=True)
    dest=d/("source"+Path(file.filename or "video.mp4").suffix)
    size=0
    with open(dest,"wb") as f:
        while chunk:=await file.read(1024*1024):
            size+=len(chunk)
            if size>MAX_MB*1024*1024: raise HTTPException(413,"File too large")
            f.write(chunk)
    bg.add_task(process,jid,dest,max(1,min(clips,20)),hook,watermark)
    return {"job_id":jid,"status":"queued"}

class UrlJob(BaseModel):
    url:str; clips:int=5; hook:str=""; watermark:bool=True

@app.post("/jobs/url")
def url_job(body:UrlJob, bg:BackgroundTasks):
    if not re.match(r"https?://",body.url): raise HTTPException(400,"Invalid URL")
    jid=new_job(); d=STORAGE/jid; d.mkdir(parents=True,exist_ok=True)
    def dl_and_process():
        try:
            with lock: jobs[jid].update(status="downloading",progress=5)
            run(["yt-dlp","-f","mp4/best","--no-playlist","-o",str(d/"source.%(ext)s"),body.url])
            src=next(p for p in d.glob("source.*"))
            process(jid,src,max(1,min(body.clips,20)),body.hook,body.watermark)
        except Exception as e:
            with lock: jobs[jid].update(status="failed",error=str(e)[:1000])
    bg.add_task(dl_and_process)
    return {"job_id":jid,"status":"queued","note":"Only download videos you own or have permission to use."}

@app.get("/jobs/{job_id}")
def status(job_id:str):
    if job_id not in jobs: raise HTTPException(404,"Job not found")
    return jobs[job_id]

@app.get("/jobs/{job_id}/clips/{n}")
def download(job_id:str,n:int):
    p=STORAGE/job_id/f"clip-{n}.mp4"
    if not p.exists(): raise HTTPException(404,"Clip not ready")
    return FileResponse(p,media_type="video/mp4",filename=f"clipforge-{job_id}-{n}.mp4")
