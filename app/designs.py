"""Clipora layouts + designs.

Layouts: auto (face-tracked full frame), reaction_split (reactor on top,
content below), gaming_split (gameplay on top, facecam below),
character_track (tighter tracked zoom on the main character/face),
blurred_bg (full frame over blurred background).
Designs: 20 presets; with design='variety' clip 1..20 each get a
 different design so a batch never looks copy-pasted.
"""
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
LAYOUTS = ["auto", "reaction_split", "gaming_split", "character_track", "blurred_bg"]

# name, caption color, hook box, accent, caption size, caption y-offset
_RAW = [
    ("Neon Violet", "0xE9D5FF", "0x7C3AED", "0xA855F7", 42, 220),
    ("Solar Gold", "0xFFE45E", "0xFFFFFF", "0xE8B25A", 44, 210),
    ("Mint Pop", "0x6EE7B7", "0x064E3B", "0x10B981", 40, 230),
    ("Rose Punch", "0xFDA4AF", "0x881337", "0xE56B8C", 44, 200),
    ("Ice Blue", "0xBAE6FD", "0x0C4A6E", "0x38BDF8", 40, 240),
    ("Lava", "0xFDBA74", "0x7C2D12", "0xF97316", 46, 215),
    ("Lime Shock", "0xD9F99D", "0x365314", "0x84CC16", 42, 225),
    ("Bubblegum", "0xFBCFE8", "0x831843", "0xEC4899", 40, 205),
    ("Mono Pro", "0xFFFFFF", "0x111111", "0xFFFFFF", 38, 235),
    ("Sunset", "0xFED7AA", "0x9A3412", "0xFB7185", 44, 220),
    ("Cyber Cyan", "0x67E8F9", "0x164E63", "0x22D3EE", 42, 210),
    ("Grape Soda", "0xDDD6FE", "0x4C1D95", "0x8B5CF6", 40, 230),
    ("Banana", "0xFEF08A", "0x713F12", "0xEAB308", 46, 200),
    ("Ocean Deep", "0xA5F3FC", "0x155E75", "0x06B6D4", 40, 240),
    ("Crimson", "0xFECACA", "0x7F1D1D", "0xEF4444", 44, 215),
    ("Forest", "0xBBF7D0", "0x14532D", "0x22C55E", 40, 225),
    ("Peach Cream", "0xFFEDD5", "0x9A3412", "0xFDBA74", 42, 205),
    ("Royal", "0xBFDBFE", "0x1E3A8A", "0x3B82F6", 40, 235),
    ("Magenta Wave", "0xF5D0FE", "0x701A75", "0xD946EF", 44, 220),
    ("Charcoal Gold", "0xFDE68A", "0x1C1917", "0xD97706", 42, 210),
]
DESIGNS = [{"name": n, "caption": c, "hook_box": h, "accent": a, "size": s, "cap_y": y}
           for n, c, h, a, s, y in _RAW]


def design_for(index, design="variety"):
    if design and design != "variety":
        for d in DESIGNS:
            if d["name"].lower().replace(" ", "_") == str(design).lower():
                return d
        try:
            return DESIGNS[int(design) % len(DESIGNS)]
        except Exception:
            pass
    return DESIGNS[(index - 1) % len(DESIGNS)]


def _fit(w, h):
    return (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}")


def _pad(w, h):
    return (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")


def build_filter(plan, layout, design, hook, captions, watermark, esc):
    """Return an ffmpeg filter_complex graph ending in [vout]."""
    layout = layout if layout in LAYOUTS else "auto"
    crop = plan["crop"]
    accent = design["accent"]
    if layout == "reaction_split":
        base = (f"[0:v]split=2[face][content];"
                f"[face]{crop},{_fit(720, 640)}[top];"
                f"[content]{_pad(720, 640)}[bottom];"
                f"[top][bottom]vstack=inputs=2,"
                f"drawbox=x=0:y=636:w=720:h=8:color={accent}:t=fill[base]")
    elif layout == "gaming_split":
        base = (f"[0:v]split=2[game][cam];"
                f"[game]{_pad(720, 832)}[top];"
                f"[cam]{crop},{_fit(720, 448)}[bottom];"
                f"[top][bottom]vstack=inputs=2,"
                f"drawbox=x=0:y=828:w=720:h=8:color={accent}:t=fill,"
                f"drawbox=x=4:y=840:w=712:h=436:color={accent}@0.9:t=4[base]")
    elif layout == "character_track":
        base = (f"[0:v]{crop},scale=864:1536:force_original_aspect_ratio=increase,"
                f"crop=720:1280,drawbox=x=6:y=6:w=708:h=1268:color={accent}@0.85:t=6[base]")
    elif layout == "blurred_bg":
        base = (f"[0:v]split=2[bg][fg];"
                f"[bg]{_fit(720, 1280)},gblur=sigma=28[blur];"
                f"[fg]scale=720:-2[front];"
                f"[blur][front]overlay=(W-w)/2:(H-h)/2[base]")
    else:  # auto: face/character-tracked full frame
        base = f"[0:v]{crop},{_fit(720, 1280)}[base]"
    chain = (f"drawbox=x=40:y=90:w=640:h=110:color={design['hook_box']}@0.95:t=fill,"
             f"drawtext=fontfile={FONT}:text='{esc(hook)}':fontcolor=white:"
             f"borderw=2:bordercolor=black:fontsize=34:x=(w-text_w)/2:y=125")
    if captions:
        chain += (f",drawtext=fontfile={FONT}:text='{esc(captions)}':"
                  f"fontcolor={design['caption']}:borderw=3:bordercolor=black:"
                  f"fontsize={design['size']}:x=(w-text_w)/2:y=h-{design['cap_y']}")
    if watermark is not False:
        wm = watermark.strip()[:60] if isinstance(watermark, str) and watermark.strip() else "Clipora AI"
        chain += (f",drawtext=fontfile={FONT}:text='{esc(wm)}':"
                  f"fontcolor=white@0.75:borderw=2:bordercolor=black:fontsize=28:"
                  f"x=w-text_w-24:y=h-60")
    return f"{base};[base]{chain}[vout]"
