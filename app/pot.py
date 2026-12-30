"""Lazy bgutil POT server: only run Deno during YouTube downloads.

Render free tier is 512MB; keeping Deno resident while OpenCV/ffmpeg
render OOM-kills the instance, so start it on demand and stop it
before transcription/rendering.
"""
import os, subprocess, time, urllib.request

_proc = None


def pot_ok():
    try:
        with urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_pot():
    global _proc
    if pot_ok():
        return True
    if not os.path.isdir("/opt/bgutil-pot"):
        return False
    _proc = subprocess.Popen(
        ["deno", "run", "--allow-env", "--allow-net", "--allow-ffi=/opt/bgutil-pot/node_modules", "--allow-read=/opt/bgutil-pot/node_modules", "src/main.ts", "--host", "127.0.0.1", "--port", "4416"],
        cwd="/opt/bgutil-pot", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if pot_ok():
            return True
        time.sleep(1)
    return False


def stop_pot():
    global _proc
    if _proc is not None:
        _proc.terminate()
        try:
            _proc.wait(timeout=5)
        except Exception:
            _proc.kill()
        _proc = None
