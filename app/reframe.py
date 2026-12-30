"""Free face-tracking 9:16 reframe (OpenCV Haar cascades, CPU only).

No paid API and no model download: the cascades ship inside
opencv-python-headless. Frames are sampled (not every frame), the largest
face is followed, its centre is smoothed, and ffmpeg pans a 9:16 crop
window so the face stays centred. Any failure (no OpenCV, no face,
already-vertical source) falls back to the previous centre crop.
"""
import os


def _even(n):
    n = int(n)
    return n if n % 2 == 0 else n - 1


def crop_geometry(width, height):
    """9:16 crop window for a source frame; full height, even width."""
    crop_w = _even(min(width, height * 9 / 16))
    return max(2, crop_w), _even(height)


def clamp_x(centre_x, width, crop_w):
    return max(0.0, min(float(width - crop_w), centre_x - crop_w / 2))


def smooth(centres, max_step):
    """Fill gaps by interpolation, EMA-smooth, cap pan speed (px/sample)."""
    known = [(i, c) for i, c in enumerate(centres) if c is not None]
    if not known:
        return []
    filled = []
    for i in range(len(centres)):
        if centres[i] is not None:
            filled.append(float(centres[i]))
        elif i < known[0][0]:
            filled.append(float(known[0][1]))
        elif i > known[-1][0]:
            filled.append(float(known[-1][1]))
        else:
            (i0, c0), (i1, c1) = [(a, b) for a, b in zip(known, known[1:]) if a[0] < i < b[0]][0]
            filled.append(c0 + (c1 - c0) * (i - i0) / (i1 - i0))
    out, prev = [], filled[0]
    for c in filled:
        prev = prev + 0.45 * (c - prev)  # EMA: no jitter, still follows movement
        if out:
            prev = max(out[-1] - max_step, min(out[-1] + max_step, prev))
        out.append(prev)
    return out


def x_expression(points):
    """ffmpeg crop-x expression linearly interpolating (time, x) points.

    Commas are escaped for the ffmpeg filter graph; 't' is clip time.
    """
    if len(points) == 1:
        return f"{points[0][1]:.1f}"
    expr = f"{points[-1][1]:.1f}"
    for (t0, x0), (t1, x1) in reversed(list(zip(points, points[1:]))):
        seg = f"{x0:.1f}+({x1 - x0:.1f})*(t-{t0:.2f})/{max(t1 - t0, 0.01):.2f}"
        expr = f"if(lt(t\\,{t1:.2f})\\,{seg}\\,{expr})"
    return expr


def _cascades(cv2):
    base = cv2.data.haarcascades
    out = []
    for name in ("haarcascade_frontalface_alt2.xml",
                 "haarcascade_frontalface_default.xml", "haarcascade_frontalface_alt.xml", "lbpcascade_frontalface_improved.xml",
                 "haarcascade_profileface.xml"):
        c = cv2.CascadeClassifier(base + name)
        if not c.empty():
            out.append(c)
    return out


def _largest_face_centre(cv2, cascades, frame, width):
    scale = 640.0 / frame.shape[1] if frame.shape[1] > 640 else 1.0
    small = cv2.resize(frame, None, fx=scale, fy=scale) if scale < 1 else frame
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    best = None
    for cascade in cascades:
        for img, flip in ((gray, False), (cv2.flip(gray, 1), True)):
            faces = cascade.detectMultiScale(img, scaleFactor=1.05, minNeighbors=3,
                                             minSize=(24, 24))
            for (x, y, w, h) in faces:
                cx = (img.shape[1] - (x + w / 2)) if flip else (x + w / 2)
                if best is None or w * h > best[0]:
                    best = (w * h, cx / scale)
            if best is not None:
                break  # frontal found; skip pricier passes on free CPU
        if best is not None:
            break
    return best[1] if best else None


def plan_reframe(src, start, end, width, height):
    """Return dict with ffmpeg crop filter + metadata for one clip."""
    crop_w, crop_h = crop_geometry(width, height)
    centre_x = clamp_x(width / 2, width, crop_w)
    fallback = {"mode": "center", "samples": 0, "faces_detected": 0,
                "crop": f"crop={crop_w}:{crop_h}:{centre_x:.0f}:0",
                "face_centre_x": None}
    if os.getenv("FACE_TRACKING", "1") == "0" or width - crop_w < 8:
        fallback["mode"] = "center" if width - crop_w >= 8 else "already-vertical"
        return fallback
    try:
        import cv2; cv2.setNumThreads(1)
    except Exception as e:  # keep rendering even if OpenCV is unavailable
        fallback["note"] = f"opencv unavailable: {e}"[:200]
        return fallback
    interval = float(os.getenv("FACE_SAMPLE_SECONDS", "0.5"))
    duration = max(0.1, end - start)
    times = [round(i * interval, 2) for i in range(int(duration / interval) + 1)]
    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        return fallback
    cascades, centres = _cascades(cv2), []
    try:
        for t in times:
            cap.set(cv2.CAP_PROP_POS_MSEC, (start + t) * 1000)
            ok, frame = cap.read()
            centres.append(_largest_face_centre(cv2, cascades, frame, width) if ok else None)
    finally:
        cap.release()
    detected = sum(c is not None for c in centres)
    if not detected:
        fallback.update(samples=len(times))
        return fallback
    smoothed = smooth(centres, max_step=max(40.0, width * 0.35 * interval))
    points = [(t, clamp_x(c, width, crop_w)) for t, c in zip(times, smoothed)]
    return {"mode": "face-track", "samples": len(times), "faces_detected": detected,
            "crop": f"crop={crop_w}:{crop_h}:{x_expression(points)}:0",
            "face_centre_x": round(smoothed[len(smoothed) // 2] / width, 3),
            "crop_x_start": round(points[0][1]), "crop_x_end": round(points[-1][1])}


def opencv_version():
    try:
        pass  # metadata only; do not import cv2 in health check
        from importlib.metadata import version; return version("opencv-python-headless")
    except Exception:
        return None



def plan_reframe_subprocess(src, start, end, width, height):
    """Run detection in a child process so OpenCV memory is freed
    before ffmpeg rendering (512MB Render free tier)."""
    import json, subprocess, sys
    r = subprocess.run([sys.executable, "-m", "app.reframe", str(src), str(start), str(end), str(width), str(height)], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-1000:])
    return json.loads(r.stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    import json, sys
    print(json.dumps(plan_reframe(sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))))
