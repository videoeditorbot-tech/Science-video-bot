#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Science Video Orchestrator Bot (256 MB friendly)
- Control group : commands (/make /batch /auto /pause /resume /stop /status /clear)
- Storage group : every scene is uploaded here (file_id kept as a record) + final LOG record
- Output group  : final full video
Pipeline per chapter: Gemini script -> edge-tts -> Pillow layers -> FFmpeg (parallax) -> append (concat copy)
Sequential queue only. Temp files deleted right after use.

ENV (required): BOT_TOKEN, CONTROL_CHAT_ID, STORAGE_CHAT_ID, OUTPUT_CHAT_ID, GEMINI_API_KEY
ENV (optional): BACKUP_CHAT_ID (state backup group; defaults to STORAGE), MAX_MB (20), DEFAULT_MINUTES (10), GEMINI_MODEL, TTS_VOICE, VIDEO_LANG, FONT_PATH (Arabic TTF), CACHE_DIR, OUT_W, OUT_H
Needs: ffmpeg + ffprobe ; pip install requests pillow edge-tts arabic-reshaper python-bidi
"""
import os, sys, re, json, math, time, queue, shutil, threading, subprocess, traceback
import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter, features

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
except Exception:
    arabic_reshaper = None

TOKEN = os.environ["BOT_TOKEN"]
CONTROL = int(os.environ["CONTROL_CHAT_ID"])
STORAGE = int(os.environ["STORAGE_CHAT_ID"])
OUTPUT = int(os.environ["OUTPUT_CHAT_ID"])
BACKUP = int(os.environ.get("BACKUP_CHAT_ID") or STORAGE)   # state backup group (bot must be admin with pin rights)
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
VOICE = os.environ.get("TTS_VOICE", "ar-EG-SalmaNeural")
LANG = os.environ.get("VIDEO_LANG", "Egyptian Arabic")
FONT = os.environ.get("FONT_PATH", "font.ttf")
CACHE = os.path.abspath(os.environ.get("CACHE_DIR", "./cache"))
OUT_W = int(os.environ.get("OUT_W", "960"))   # smaller output = less RAM + smaller files
OUT_H = int(os.environ.get("OUT_H", "540"))
DEFAULT_MIN = int(os.environ.get("DEFAULT_MINUTES", "10"))
os.makedirs(CACHE, exist_ok=True)

W, H = 1280, 720
FPS = int(os.environ.get("FPS", "12"))                       # internal canvas (layout is designed for this)
MAX_UPLOAD = int(float(os.environ.get("MAX_MB", "20")) * 1024 * 1024)   # final video is compressed above this
SHAPES = ("rect", "circle", "triangle", "cylinder", "arrow")
API = f"https://api.telegram.org/bot{TOKEN}"
STATE_F = os.path.join(CACHE, "state.json")

lock = threading.RLock()
q = queue.Queue()
paused, stop, busy = threading.Event(), threading.Event(), threading.Event()
st = {"pending": [], "paused": False, "done": [], "minutes": DEFAULT_MIN, "job": None, "seen": []}
dirty = threading.Event()


# ---------------------------------------------------------------- state
def save():
    with lock:
        st["paused"] = paused.is_set()
        st["ts"] = time.time()
        st["done"] = st["done"][-100:]
        tmp = STATE_F + ".tmp"
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE_F)
    dirty.set()


def load():
    if os.path.exists(STATE_F):
        try:
            st.update(json.load(open(STATE_F, encoding="utf8")))
        except Exception:
            pass
    if st.get("paused"):
        paused.set()
    fixed = []
    for x in st["pending"]:
        x = list(x) if isinstance(x, (list, tuple)) else [x, st.get("minutes", DEFAULT_MIN)]
        fixed.append((x + [None])[:3])
    st["pending"] = fixed
    for t, m, o in st["pending"]:
        q.put((t, m, o))


def enqueue(items):
    """items: list of (topic, minutes, outline_or_None)"""
    with lock:
        for t, m, o in items:
            q.put((t, m, o))
            st["pending"].append([t, m, o])
        save()


# ---------------------------------------------------------------- telegram
def tg(method, files=None, **data):
    for attempt in range(4):
        try:
            if files:
                for fobj in files.values():
                    fobj.seek(0)
            r = requests.post(f"{API}/{method}", data=data, files=files, timeout=900)
            j = r.json()
        except (requests.RequestException, ValueError):
            time.sleep(3 * (attempt + 1))
            continue
        if j.get("ok"):
            return j["result"]
        if j.get("error_code") == 429:
            time.sleep(j.get("parameters", {}).get("retry_after", 5) + 1)
            continue
        raise RuntimeError(j)
    raise RuntimeError("Telegram request failed after retries")


def say(text, chat=CONTROL):
    try:
        tg("sendMessage", chat_id=chat, text=text[:4000])
    except Exception as e:
        print("say error:", e)


def upload(chat, path, caption=""):
    with open(path, "rb") as f:
        r = tg("sendVideo", files={"video": f}, chat_id=chat,
               caption=caption[:1000], supports_streaming="true")
    return r["video"]["file_id"]


def tg_download(file_id, dest):
    info = tg("getFile", file_id=file_id)
    with requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}",
                      stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)


# ---------------------------------------------------------------- backup (state.json pinned in BACKUP group)
blk = threading.Lock()
bkp = {"mid": None, "warned": False}


def backup_state():
    """Send state.json to the backup group, pin it, delete the previous copy."""
    with blk:
        dirty.clear()
        try:
            with open(STATE_F, "rb") as f:
                r = tg("sendDocument", files={"document": f}, chat_id=BACKUP,
                       caption="STATE " + time.strftime("%Y-%m-%d %H:%M:%S"))
            mid = r["message_id"]
            pinned = True
            try:
                tg("pinChatMessage", chat_id=BACKUP, message_id=mid, disable_notification="true")
            except Exception:
                pinned = False
                if not bkp["warned"]:
                    bkp["warned"] = True
                    say("⚠️ ما قدرتش أثبّت رسالة الباكأب. خلّي البوت أدمن في جروب الباكأب مع صلاحية تثبيت الرسائل، "
                        "وإلا الاستكمال بعد الـ restart مش هيشتغل.")
            old, bkp["mid"] = bkp["mid"], mid
            if pinned and old and old != mid:
                try:
                    tg("deleteMessage", chat_id=BACKUP, message_id=old)
                except Exception:
                    pass
        except Exception as e:
            print("backup error:", e)


def backup_loop():
    while True:
        dirty.wait()
        time.sleep(5)                       # debounce bursts of save()
        if dirty.is_set():
            backup_state()


def restore_backup():
    """At startup: if the pinned backup is newer than the local state (or local is gone), use it."""
    try:
        pm = tg("getChat", chat_id=BACKUP).get("pinned_message") or {}
        doc = pm.get("document") or {}
        if not doc.get("file_id"):
            return
        bkp["mid"] = pm.get("message_id")
        tmp = STATE_F + ".bk"
        tg_download(doc["file_id"], tmp)
        remote = json.load(open(tmp, encoding="utf8"))
        local_ts = 0
        if os.path.exists(STATE_F):
            try:
                local_ts = json.load(open(STATE_F, encoding="utf8")).get("ts", 0)
            except Exception:
                pass
        if remote.get("ts", 0) > local_ts:
            os.replace(tmp, STATE_F)
            say("♻️ استرجعت الحالة من جروب الباكأب.")
        else:
            os.remove(tmp)
    except Exception as e:
        print("restore error:", e)


# ---------------------------------------------------------------- gemini
GEM = "https://generativelanguage.googleapis.com/v1beta"


_models = []   # candidate models: GEMINI_MODEL + GEMINI_FALLBACKS + discovered stable flash models


def candidates():
    if not _models:
        _models.append(GEMINI_MODEL)
        _models.extend(m.strip() for m in os.environ.get("GEMINI_FALLBACKS", "").split(",") if m.strip())
        try:
            r = requests.get(f"{GEM}/models", params={"pageSize": 200},
                             headers={"x-goog-api-key": GEMINI_KEY}, timeout=30).json()
            found = []
            for m in r.get("models", []):
                name = m.get("name", "").replace("models/", "")
                mm = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(?:-lite)?", name)
                if mm and "generateContent" in m.get("supportedGenerationMethods", []):
                    found.append((-float(mm.group(1)), "lite" in name, name))
            _models.extend(n for _, _, n in sorted(found))
        except Exception:
            pass
        seen = set()
        _models[:] = [m for m in _models if not (m in seen or seen.add(m))]
    return _models


def gemini(prompt, temp=0.9):
    """Tries every candidate model; on 503/429/5xx waits with backoff and moves to the next model."""
    err = None
    for rnd in range(5):                              # 5 rounds over all models, growing wait between rounds
        for model in list(candidates()):
            status = 0
            try:
                r = requests.post(f"{GEM}/models/{model}:generateContent", timeout=120,
                                  headers={"x-goog-api-key": GEMINI_KEY}, json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": temp,
                                         "maxOutputTokens": 8192}})
                status = r.status_code
                j = r.json()
                cands = j.get("candidates") or []
                if cands:
                    cand = cands[0]
                    text = "".join(x.get("text", "") for x in (cand.get("content", {}).get("parts") or [])).strip()
                    if text:
                        text = re.sub(r"^```(?:json)?|```$", "", text).strip()
                        try:
                            return json.loads(text)
                        except ValueError:
                            err = f"bad JSON (finishReason={cand.get('finishReason')}) [model={model}]"
                            continue
                    err = f"empty reply (finishReason={cand.get('finishReason')}) [model={model}]"
                    continue
                e = j.get("error") or {}
                msg = e.get("message") or str(j.get("promptFeedback") or j)[:200]
                err = f"HTTP {status} {e.get('status', '')}: {msg} [model={model}]"
                if status in (401, 403) or "api key" in msg.lower():
                    raise RuntimeError(("Gemini failed: " + err).replace(GEMINI_KEY, "***"))
            except RuntimeError:
                raise
            except Exception as ex:
                err = f"{type(ex).__name__}: {ex}"
        time.sleep(min(10 * (rnd + 1), 45))           # all models busy: wait, then go round again
    raise RuntimeError(("Gemini failed: " + str(err)).replace(GEMINI_KEY, "***"))


def parse_outline(sc, topic):
    if isinstance(sc, list) and sc:
        sc = sc[0]
    chs = []
    for c in (sc.get("chapters") or []):
        if not isinstance(c, dict):
            continue
        p = c.get("part") if isinstance(c.get("part"), dict) else {}
        shp = p.get("shape")
        chs.append({"title": str(c.get("title") or "-"),
                    "brief": str(c.get("brief") or c.get("title") or ""),
                    "part": {"label": str(p.get("label") or ""),
                             "shape": shp if shp in SHAPES else "rect",
                             "color": str(p.get("color") or "#4fc3f7")}})
    if len(chs) < 4:
        raise RuntimeError("Outline too short / invalid")
    title = str(sc.get("title") or topic or "-")
    return {"title": title, "topic": str(sc.get("topic") or topic or title), "chapters": chs[:25]}


OUTLINE_JSON = ('{"topic": str (short subject), "title": str, "chapters": [{"title": str (max 6 words), '
                '"brief": str, "part": {"label": str (max 3 words), '
                '"shape": "rect|circle|triangle|cylinder|arrow", "color": "#RRGGBB"}}]}')


def make_outline(topic, minutes, nch, avoid=()):
    if topic:
        subject = f"about: {topic}"
    else:
        subject = ("about a topic YOU choose: an interesting device or system (engineering, physics, biology, "
                   "medicine...) that is best explained by building it from simple parts to complex")
        if avoid:
            subject += ". Do NOT choose any of these (or anything similar): " + "; ".join(avoid)
        import random
        field = random.choice(["aerospace", "medicine", "electronics", "biology of the human body", "energy and power",
                               "transportation", "optics and imaging", "chemistry in industry", "robotics",
                               "household machines", "communication systems", "civil engineering", "astronomy tools",
                               "renewable energy", "ocean and underwater technology"])
        subject += f". Pick from the field: {field}"
    sc = gemini(f"""You are a science educator. Plan a {minutes}-minute bottom-up explainer video {subject}.
All text language: {LANG}. Exactly {nch} chapters. Start from the simplest base component and add ONE new
part per chapter until the whole system is complete. The LAST chapter is a recap of the whole build
(its part is ignored). Each chapter 'brief' is one sentence: what the new part is, why it is needed,
and how it connects to the previous parts.
Return ONLY JSON: {OUTLINE_JSON}""")
    return parse_outline(sc, topic)


def revise_outline(outline, feedback, minutes):
    n = len(outline["chapters"])
    sc = gemini(f"""You are a science educator. Current plan of a {minutes}-minute bottom-up explainer video
(language: {LANG}):
{json.dumps(outline, ensure_ascii=False)}
The user asks for this change: "{feedback}"
Apply it and return the FULL updated plan in the same JSON format, about {n} chapters, still bottom-up
(simplest part first, one new part per chapter, last chapter = recap).
Return ONLY JSON: {OUTLINE_JSON}""")
    return parse_outline(sc, outline.get("topic"))


def narrate(topic, title, chs, i, words):
    """Voice-over for ONE chapter (separate small Gemini call => long videos never hit output limits)."""
    prev = "; ".join(c["title"] for c in chs[:i]) or "-"
    last = i == len(chs) - 1
    goal = ("This is the final recap: review the whole build from the first simple idea to the complete system."
            if last else "Explain the new part, why it was added, and how it connects to what was built before.")
    for _ in range(2):
        res = gemini(f"""Write the voice-over for chapter {i + 1}/{len(chs)} of a video titled "{title}" about {topic}.
Language: {LANG}. Spoken style, no headings, no markdown, no stage directions. About {words} words.
Chapter title: {chs[i]["title"]}. Chapter goal: {chs[i]["brief"]}. {goal}
Earlier chapters: {prev}.
Return ONLY JSON: {{"narration": str}}""")
        if isinstance(res, list) and res:
            res = res[0]
        t = str(res.get("narration", "")).strip() if isinstance(res, dict) else ""
        if len(t.split()) >= 8:
            return t
    raise RuntimeError("narration too short")


# ---------------------------------------------------------------- drawing
_fc = {}


def font(s):
    if s not in _fc:
        try:
            _fc[s] = ImageFont.truetype(FONT, s)
        except Exception:
            _fc[s] = ImageFont.load_default()
    return _fc[s]


# With libraqm Pillow shapes + orders Arabic itself (do NOT reshape/bidi first, or it comes out reversed).
# Without raqm we shape + reorder manually (arabic_reshaper + python-bidi).
HAS_RAQM = features.check("raqm")
TXT_KW = dict(direction="rtl", language="ar") if HAS_RAQM else {}


def ar(t):
    if HAS_RAQM or not arabic_reshaper:
        return t
    return get_display(arabic_reshaper.reshape(t))


def hexa(c, a):
    c = (c or "#4fc3f7").lstrip("#")
    try:
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), a)
    except Exception:
        return (79, 195, 247, a)


def layout(n):
    """Up to 12 parts -> 4 columns (big); up to 24 parts -> 6 columns (smaller)."""
    if n <= 12:
        return dict(cols=4, dx=300, dy=210, s=60, fs=24, cy=310)
    return dict(cols=6, dx=190, dy=150, s=40, fs=20, cy=318)


def pos(i, n):
    L = layout(n)
    cols = L["cols"]
    r, c0 = divmod(i, cols)
    R = math.ceil(n / cols)
    c = (cols - 1 - c0) if r % 2 else c0  # snake layout: consecutive parts always stay adjacent
    k = n if R == 1 else cols             # a single short row is centered; otherwise keep the grid columns
    return 640 + (c - (k - 1) / 2) * L["dx"], L["cy"] + (r - (R - 1) / 2) * L["dy"]


def shape(d, kind, x, y, col, s=60):
    ol = (255, 255, 255, col[3])
    if kind == "circle":
        d.ellipse([x - s, y - s, x + s, y + s], fill=col, outline=ol, width=4)
    elif kind == "triangle":
        d.polygon([(x, y - s), (x + s, y + s * .8), (x - s, y + s * .8)], fill=col, outline=ol)
    elif kind == "cylinder":
        d.rectangle([x - s * .8, y - s * .7, x + s * .8, y + s * .7], fill=col)
        d.ellipse([x - s * .8, y - s, x + s * .8, y - s * .4], fill=col, outline=ol, width=3)
        d.ellipse([x - s * .8, y + s * .4, x + s * .8, y + s], fill=col, outline=ol, width=3)
    elif kind == "arrow":
        d.polygon([(x - s, y - s * .3), (x + s * .2, y - s * .3), (x + s * .2, y - s * .7), (x + s, y),
                   (x + s * .2, y + s * .7), (x + s * .2, y + s * .3), (x - s, y + s * .3)],
                  fill=col, outline=ol)
    else:
        d.rounded_rectangle([x - s, y - s * .75, x + s, y + s * .75], 14, fill=col, outline=ol, width=4)


def link(d, a, b, col, n):
    """Connector between two parts, trimmed so it never crosses shapes or labels."""
    L = layout(n)
    s = L["s"]
    dx, dy = b[0] - a[0], b[1] - a[1]
    ln = math.hypot(dx, dy) or 1
    ux, uy = dx / ln, dy / ln
    ta = (s + 10 + L["fs"] + 8) if (dy > 0 and abs(dy) > abs(dx)) else s + 12  # leave room for the label
    tb = s + 10 if (dy > 0 and abs(dy) > abs(dx)) else s + 12
    if ln - ta - tb < 8:
        return
    d.line([(a[0] + ux * ta, a[1] + uy * ta), (b[0] - ux * tb, b[1] - uy * tb)], fill=col, width=6)


def center_text(d, x, y, text, size, fill, maxw=W - 100):
    t = ar(text)
    while True:
        f = font(size)
        w = d.textlength(t, font=f, **TXT_KW)
        if w <= maxw or size <= 12:
            break
        size -= 2
    d.text((x - w / 2, y), t, font=f, fill=fill, **TXT_KW)


def render(parts, idx, title, ctitle, step, total, d):
    """Writes bg.png (far layer), old.png (dimmed built parts), new.png (highlighted new part), hud.png (static)."""
    n = len(parts)
    L = layout(n)
    vis = n if idx is None else idx + 1
    bg = Image.new("RGB", (W, H))
    g = ImageDraw.Draw(bg)
    for yy in range(H):
        g.line([(0, yy), (W, yy)], fill=(5 + yy // 40, 10 + yy // 25, 30 + yy // 12))
    for gx in range(0, W, 60):
        for gy in range(0, H, 60):
            g.ellipse([gx - 1, gy - 1, gx + 1, gy + 1], fill=(60, 80, 120))
    bg.save(f"{d}/bg.png")
    bg.close()

    old = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    new = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    do, dn = ImageDraw.Draw(old), ImageDraw.Draw(new)
    for i in range(1, vis):
        is_new = (i == idx)
        link(dn if is_new else do, pos(i - 1, n), pos(i, n),
             (200, 220, 255, 230) if is_new else (200, 220, 255, 90), n)
    for i in range(vis):
        x, y = pos(i, n)
        p = parts[i]
        is_new = (i == idx)
        full = is_new or idx is None
        col = hexa(p.get("color"), 255 if full else 110)
        dd = dn if is_new else do
        if is_new:
            gl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(gl).ellipse([x - L["s"] - 40, y - L["s"] - 40, x + L["s"] + 40, y + L["s"] + 40], fill=hexa(p.get("color"), 150))
            new.alpha_composite(gl.filter(ImageFilter.GaussianBlur(28)))
            gl.close()
        shape(dd, p.get("shape", "rect"), x, y, col, L["s"])
        center_text(dd, x, y + L["s"] + 10, p.get("label", ""), L["fs"],
                    (255, 255, 255, 255 if full else 120), maxw=L["dx"] - 20)
    old.save(f"{d}/old.png")
    new.save(f"{d}/new.png")
    old.close()
    new.close()

    hud = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    h = ImageDraw.Draw(hud)
    h.rectangle([0, H - 90, W, H], fill=(0, 0, 0, 160))
    center_text(h, W / 2, H - 70, ctitle, 36, (255, 255, 255, 255))
    center_text(h, W / 2, 8, title, 28, (180, 220, 255, 255))
    h.text((24, H - 30), f"{step}/{total}", font=font(20), fill=(200, 200, 200, 255))
    hud.save(f"{d}/hud.png")
    hud.close()


# ---------------------------------------------------------------- ffmpeg
def dur(p):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p]).decode().strip())


def make_fc(ow, oh):
    """Filter graph that works directly at output size (much less RAM than 1280x720 RGBA layers)."""
    k = ow / W
    bw, bh = int(ow * 1.1) // 2 * 2, int(oh * 1.1) // 2 * 2
    return (f"[0:v]scale={bw}:{bh},crop={ow}:{oh}:'{(bw - ow) / 2:.1f}+sin(t*0.5)*{(bw - ow) / 2 * .8:.1f}'"
            f":'{(bh - oh) / 2:.1f}+cos(t*0.4)*{(bh - oh) / 2 * .8:.1f}'[bg];"
            f"[1:v]scale={ow}:{oh},format=rgba[old];"
            f"[2:v]scale={ow}:{oh},format=rgba,fade=t=in:st=0.3:d=1:alpha=1[new];"
            f"[3:v]scale={ow}:{oh},format=rgba[hud];"
            f"[bg][old]overlay=x='-sin(t*0.5)*{18 * k:.1f}':y='-cos(t*0.4)*{10 * k:.1f}'[a];"
            f"[a][new]overlay=x='-sin(t*0.5)*{18 * k:.1f}':y='-cos(t*0.4)*{10 * k:.1f}'[b];"
            f"[b][hud]overlay=0:0,format=yuv420p[v]")


def tts(txt, mp3):
    for _ in range(3):
        try:
            subprocess.run([sys.executable, "-m", "edge_tts", "--voice", VOICE, "--file", txt,
                            "--write-media", mp3], check=True, timeout=300)
            if os.path.exists(mp3) and os.path.getsize(mp3) > 0:
                return
        except Exception:
            time.sleep(3)
    raise RuntimeError("edge-tts failed")


def make_scene(ch, parts, idx, title, i, total, d, out):
    txt, mp3 = f"{d}/t.txt", f"{d}/a.mp3"
    with open(txt, "w", encoding="utf8") as f:
        f.write(ch["narration"])
    tts(txt, mp3)
    t = dur(mp3) + 0.6
    render(parts, idx, title, ch["title"], i + 1, total, d)
    # try the configured size first; if the OS kills ffmpeg (out of memory, SIGKILL) retry smaller
    attempts = [(OUT_W, OUT_H, FPS), (640, 360, 10), (480, 270, 8)]
    for n, (ow, oh, fps) in enumerate(attempts):
        cmd = ["ffmpeg", "-y", "-v", "error", "-filter_threads", "1"]
        for name in ("bg", "old", "new", "hud"):
            cmd += ["-loop", "1", "-framerate", str(fps), "-t", f"{t:.2f}", "-i", f"{d}/{name}.png"]
        cmd += ["-i", mp3, "-filter_complex_threads", "1", "-filter_complex", make_fc(ow, oh),
                "-map", "[v]", "-map", "4:a", "-af", "apad", "-r", str(fps),
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-threads", "1",
                "-x264-params", "rc-lookahead=0:ref=1:bframes=0:sync-lookahead=0",
                "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1",
                "-movflags", "+faststart", "-t", f"{t:.2f}", out]
        try:
            subprocess.run(cmd, check=True, timeout=900)
            break
        except subprocess.CalledProcessError as e:
            if n == len(attempts) - 1 or e.returncode not in (-9, 137):
                raise
            say(f"⚠️ الذاكرة خلصت، بعيد المحاولة بجودة أقل ({attempts[n + 1][0]}x{attempts[n + 1][1]})")
    for p in (txt, mp3, *(f"{d}/{n}.png" for n in ("bg", "old", "new", "hud"))):
        if os.path.exists(p):
            os.remove(p)


def append(acc, scene, d):
    """Incremental merge (stream copy, ~zero RAM). Scene file deleted right after."""
    if not os.path.exists(acc):
        shutil.move(scene, acc)
        return
    lst, tmp = f"{d}/l.txt", acc + ".new.mp4"
    with open(lst, "w") as f:
        f.write(f"file '{acc}'\nfile '{scene}'\n")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-c", "copy", "-movflags", "+faststart", tmp], check=True)
    os.replace(tmp, acc)
    os.remove(scene)
    os.remove(lst)


def shrink(path):
    """If the final video is bigger than MAX_UPLOAD, re-encode it at a bitrate that fits."""
    if os.path.getsize(path) <= MAX_UPLOAD:
        return False
    vb = max(int(MAX_UPLOAD * 8 * 0.95 / dur(path)) - 70000, 60000)
    tmp = path + ".s.mp4"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", path]
    if vb < 160000:                                   # very low bitrate: lower the resolution to keep it sharp
        cmd += ["-vf", "scale=-2:360"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-b:v", str(vb), "-maxrate", str(int(vb * 1.2)),
            "-bufsize", str(vb * 2), "-threads", "1", "-c:a", "copy", "-movflags", "+faststart", tmp]
    subprocess.run(cmd, check=True)
    os.replace(tmp, path)
    return True


# ---------------------------------------------------------------- production
def fmt(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def produce(topic, minutes, outline=None):
    key = [topic, minutes]
    job = st.get("job")
    ids = []
    resume = bool(job and job.get("key") == key and job.get("outline"))
    d = os.path.join(CACHE, "job")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    acc = f"{d}/final.mp4"
    if resume:
        outline, ids = job["outline"], list(job.get("scenes") or [])
        say(f"🔁 استكمال: {outline['title']}\n✅ جاهز {len(ids)}/{len(outline['chapters'])} فصل (محفوظين في المخزن)")
        try:                                   # rebuild the running video from the scenes kept in storage
            for k, fid in enumerate(ids):
                sc = f"{d}/r{k}.mp4"
                tg_download(fid, sc)
                append(acc, sc, d)
        except Exception as e:
            say(f"⚠️ ما قدرتش أسترجع الفصول المحفوظة ({str(e)[:120]}) - هبدأ الفيديو من الأول.")
            ids = []
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            for ch in outline["chapters"]:
                ch.pop("narration", None)
    elif outline is None:
        nch = min(25, max(6, round(minutes * 2.2)))   # ~2.2 chapters per minute, max 25 (layout limit)
        say(f"🎬 بدأ إنتاج: {topic}\n⏱ المدة المستهدفة ~{minutes} دقيقة ({nch} فصل)")
        outline = make_outline(topic, minutes, nch)
    else:
        say(f"🎬 بدأ إنتاج السيناريو المعتمد: {outline['title']}\n"
            f"⏱ المدة المستهدفة ~{minutes} دقيقة ({len(outline['chapters'])} فصل)")
    chs, title = outline["chapters"], outline["title"]
    topic = outline.get("topic") or topic
    words = round(minutes * 140 / len(chs))           # ~140 spoken words per minute
    parts = [c["part"] for c in chs[:-1]]  # last chapter = recap of everything
    with lock:
        st["job"] = {"key": key, "outline": outline, "scenes": ids}
        save()
    backup_state()
    try:
        for i in range(len(ids), len(chs)):
            while paused.is_set() and not stop.is_set():
                time.sleep(2)
            if stop.is_set():
                say("⏹ تم إيقاف الفيديو الحالي.")
                return
            ch = chs[i]
            say(f"📖 الفصل {i + 1}/{len(chs)}: {ch['title']}")
            if not ch.get("narration"):
                ch["narration"] = narrate(topic, title, chs, i, words)
            scene = f"{d}/s{i}.mp4"
            make_scene(ch, parts, i if i < len(parts) else None, title, i, len(chs), d, scene)
            ids.append(upload(STORAGE, scene, f"{title} | {i + 1}/{len(chs)}"))
            append(acc, scene, d)
            with lock:                                 # checkpoint: scene is safe in storage
                st["job"]["scenes"] = ids
                save()
            backup_state()
        if shrink(acc):
            say(f"🗜 الفيديو عدّى {MAX_UPLOAD // 1048576}MB فاتضغط تلقائياً.")
        total = dur(acc)
        fid = upload(OUTPUT, acc, f"{title} ({fmt(total)})")
        say(f"✅ اكتمل: {title} - المدة الفعلية {fmt(total)}")
        rec = {"topic": topic, "title": title, "final": fid, "scenes": ids, "seconds": int(total)}
        with lock:
            st["done"].append(rec)
            st["job"] = None
            save()
        backup_state()
        say("LOG " + json.dumps(rec, ensure_ascii=False), STORAGE)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def worker():
    while True:
        topic, mins, outline = q.get()
        while paused.is_set():
            time.sleep(2)
        busy.set()
        try:
            for attempt in range(3):               # transient failures resume from the last saved chapter
                try:
                    produce(topic, mins, outline)
                    break
                except Exception as e:
                    traceback.print_exc()
                    if attempt < 2 and not stop.is_set():
                        say(f"⚠️ تعثّر ({str(e)[:150]}) - إعادة المحاولة {attempt + 2}/3 من آخر فصل محفوظ بعد 30 ثانية.")
                        time.sleep(30)
                        continue
                    say(f"❌ فشل ({topic}): {str(e)[:300]}")
                    break
        finally:
            with lock:
                if [topic, mins, outline] in st["pending"]:
                    st["pending"].remove([topic, mins, outline])
                st["job"] = None
                save()
            backup_state()
            busy.clear()
            stop.clear()


# ---------------------------------------------------------------- commands
# ---- scenario proposal with inline buttons: approve / edit / reject
props = {}                      # pid -> {"minutes", "outline", "mid"}
_pid = [0]
awaiting = {"pid": None}       # proposal waiting for the user's edit note
MENU = [[("🎬 عمل فيديو", "mk")],
        [("📊 الحالة", "stat"), ("⏸ إيقاف مؤقت", "pa"), ("▶️ استئناف", "re")],
        [("⏹ إيقاف الحالي", "st")]]
CB_CMDS = {"mk": "/make", "stat": "/status", "pa": "/pause", "re": "/resume", "st": "/stop"}


def kb(rows):
    return json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]})


def send_kb(text, rows, chat=CONTROL):
    return tg("sendMessage", chat_id=chat, text=text[:4000], reply_markup=kb(rows))


def strip(mid):
    if mid:
        try:
            tg("editMessageReplyMarkup", chat_id=CONTROL, message_id=mid, reply_markup=kb([]))
        except Exception:
            pass


def scenario_text(pr):
    """Full scenario (complete sentences). Returns a list of messages, each < 3900 chars."""
    o, chs = pr["outline"], pr["outline"]["chapters"]
    head = f"📝 سيناريو مقترح\n🎞 {o['title']}\n⏱ {pr['minutes']} دقيقة • {len(chs)} فصل\n\n"
    msgs, cur = [], head
    for i, c in enumerate(chs):
        line = f"{i + 1}. {c['title']} - {c['brief']}\n\n"
        if len(cur) + len(line) > 3800:
            msgs.append(cur.rstrip())
            cur = ""
        cur += line
    msgs.append(cur.rstrip())
    return msgs


def remember(topic):
    with lock:
        seen = st.setdefault("seen", [])
        if topic and topic not in seen:
            seen.append(topic)
        st["seen"] = seen[-60:]
        save()


def show(outline, minutes):
    remember(outline.get("topic") or outline.get("title"))
    _pid[0] += 1
    pid = _pid[0]
    pr = {"minutes": minutes, "outline": outline}
    msgs = scenario_text(pr)
    for m in msgs[:-1]:
        say(m)
    r = send_kb(msgs[-1] + "\n\nوافق أو عدّل أو ارفض 👇", [[("✅ موافقة", f"ok:{pid}"), ("✏️ تعديل", f"ed:{pid}"),
                                                          ("❌ رفض", f"no:{pid}")]])
    pr["mid"] = r.get("message_id")
    props[pid] = pr
    while len(props) > 20:
        props.pop(next(iter(props)))


def propose(minutes, topic=None, base=None, feedback=None):
    """Runs in a thread (Gemini can take a while). base+feedback = revision of an existing proposal."""
    nch = min(25, max(6, round(minutes * 2.2)))
    try:
        if base is None:
            avoid = st.get("seen", [])[-40:] + [r.get("topic", "") for r in st["done"][-20:]] + [p[0] for p in st["pending"]]
            outline = make_outline(topic, minutes, nch, [a for a in avoid if a])
        else:
            outline = revise_outline(base["outline"], feedback, minutes)
    except Exception as e:
        say(f"❌ ما قدرتش أجهز السيناريو: {str(e)[:200]}")
        if base is not None:
            show(base["outline"], minutes)
        return
    show(outline, minutes)


def on_callback(cb):
    msg = cb.get("message") or {}
    if msg.get("chat", {}).get("id") != CONTROL:
        return

    def ans(t=""):
        try:
            tg("answerCallbackQuery", callback_query_id=cb["id"], text=t[:180])
        except Exception:
            pass

    data, mid = cb.get("data", ""), msg.get("message_id")
    if data in CB_CMDS:
        ans()
        return handle(CB_CMDS[data])
    act, _, pid = data.partition(":")
    pr = props.get(int(pid)) if pid.isdigit() else None
    if pr is None:
        ans("انتهت صلاحية هذا الاقتراح")
        return strip(mid)
    pid = int(pid)
    if act == "ok":
        ans("تمت الموافقة ✅")
        props.pop(pid, None)
        strip(mid)
        o = pr["outline"]
        enqueue([(o["topic"], pr["minutes"], o)])
        say(f"✅ تمت الموافقة: {o['title']}\n➕ اتضاف للطابور (قبله {max(len(st['pending']) - 1, 0)}).")
    elif act == "no":
        ans("تم الرفض")
        props.pop(pid, None)
        strip(mid)
        if awaiting["pid"] == pid:
            awaiting["pid"] = None
        say("❌ تم رفض السيناريو. اضغط 🎬 عمل فيديو لاقتراح جديد.")
    elif act == "ed":
        ans()
        awaiting["pid"] = pid
        say("✏️ اكتب التعديل اللي عايزه (اعمل Reply على رسالتي دي لو الجروب فيه Privacy Mode).\n"
            "مثال: ركّز أكتر على الأمان / قلّل الفصول / غيّر الموضوع لـ...")


def on_text(text):
    """Free text from the control chat = edit note for the proposal being edited."""
    pid = awaiting["pid"]
    if pid is None or pid not in props:
        return
    awaiting["pid"] = None
    base = props.pop(pid)
    strip(base.get("mid"))
    say("⏳ بعدّل السيناريو...")
    threading.Thread(target=propose, args=(base["minutes"], None, base, text), daemon=True).start()


HELP = ("/menu  قائمة الأزرار (🎬 عمل فيديو)\n"
        "/make [دقائق] [موضوع]  يقترح سيناريو وتوافق/تعدّل/ترفض\n"
        "/batch موضوع1 | 12 موضوع2  (يدخل الطابور مباشرة بدون موافقة)\n/auto عدد [المجال]\n"
        "/minutes N  (المدة الافتراضية 1-15)\n/pause /resume /stop /status /clear")


def parse_item(s):
    m = re.match(r"^(\d{1,2})\s+(.+)$", s.strip())
    if m and 1 <= int(m.group(1)) <= 15:
        return m.group(2).strip(), int(m.group(1))
    return s.strip(), st.get("minutes", DEFAULT_MIN)


def handle(text):
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd == "/make":
        if arg.isdigit() and 1 <= int(arg) <= 15:
            topic, minutes = None, int(arg)
        elif arg:
            topic, minutes = parse_item(arg)
        else:
            topic, minutes = None, st.get("minutes", DEFAULT_MIN)
        say("⏳ بجهّز سيناريو مقترح...")
        threading.Thread(target=propose, args=(minutes, topic), daemon=True).start()
    elif cmd in ("/start", "/menu"):
        send_kb("القائمة 👇", MENU)
    elif cmd == "/batch":
        items = [parse_item(t) + (None,) for t in arg.split("|") if t.strip()]
        if not items:
            return say("اكتب الموضوع بعد الأمر.")
        enqueue(items)
        say(f"➕ أضيف {len(items)} فيديو للطابور (" + " + ".join(f"{m}د" for _, m, _o in items) + ").")
    elif cmd == "/minutes":
        if not arg.isdigit() or not 1 <= int(arg) <= 15:
            return say("اكتب رقم من 1 إلى 15، مثال: /minutes 10")
        st["minutes"] = int(arg)
        save()
        say(f"⏱ المدة الافتراضية الآن {arg} دقيقة.")
    elif cmd == "/auto":
        p = arg.split(maxsplit=1)
        n = max(1, min(int(p[0]) if p and p[0].isdigit() else 3, 20))
        field = p[1] if len(p) > 1 else "science and engineering"
        res = gemini(f"List {n} distinct topics about {field}, each a device or system that can be "
                     f"explained by building it from simple parts to complex. Language: {LANG}. "
                     f"Return ONLY a JSON array of strings.")
        if isinstance(res, dict):
            res = next((v for v in res.values() if isinstance(v, list)), [])
        topics = [str(t) for t in res][:n]
        if not topics:
            return say("ما قدرتش أولّد مواضيع، جرّب تاني.")
        enqueue([(t, st.get("minutes", DEFAULT_MIN), None) for t in topics])
        say("➕ مواضيع:\n" + "\n".join(topics))
    elif cmd == "/pause":
        paused.set(); save(); say("⏸ إيقاف مؤقت (بعد الفصل الحالي).")
    elif cmd == "/resume":
        paused.clear(); save(); say("▶️ استئناف.")
    elif cmd == "/stop":
        if busy.is_set():
            stop.set()
            say("⏹ جاري إيقاف الفيديو الحالي (بعد الفصل اللي شغال).")
        else:
            say("مفيش فيديو شغال دلوقتي.")
    elif cmd == "/clear":
        with lock:
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break
            st["pending"] = st["pending"][:1] if busy.is_set() else []
            save()
        say("🧹 تم مسح الطابور (الفيديو الجاري مش متأثر).")
    elif cmd == "/status":
        say(f"الحالة: {'يعمل' if busy.is_set() else 'خامل'} | "
            f"{'متوقف مؤقتاً' if paused.is_set() else 'نشط'} | "
            f"المدة الافتراضية: {st.get('minutes', DEFAULT_MIN)}د | "
            f"في الانتظار: {len(st['pending'])} | منتهي: {len(st['done'])}"
            + (f" | الجاري: {len(st['job']['scenes'])}/{len(st['job']['outline']['chapters'])} فصل" if st.get("job") else ""))
    else:
        say(HELP)


def main():
    restore_backup()
    load()
    threading.Thread(target=backup_loop, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
    warn = []
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        warn.append("⚠️ ffmpeg/ffprobe مش موجودين على السيرفر")
    if not os.path.exists(FONT):
        warn.append(f"⚠️ ملف الخط مش موجود ({FONT}) - النص العربي مش هيظهر صح")
    if not HAS_RAQM and arabic_reshaper is None:
        warn.append("⚠️ ثبّت arabic-reshaper و python-bidi لعرض العربي (أو libraqm)")
    if st.get("job"):
        warn.append("🔁 لقيت فيديو ناقص هيكمل تلقائياً من آخر فصل محفوظ.")
    say("🤖 البوت اشتغل.\n" + HELP + ("\n" + "\n".join(warn) if warn else ""))
    try:
        send_kb("القائمة 👇", MENU)
    except Exception as e:
        print("menu error:", e)
    offset = 0
    while True:
        try:
            r = requests.get(f"{API}/getUpdates", timeout=70, params={
                "offset": offset, "timeout": 50,
                "allowed_updates": json.dumps(["message", "callback_query"])}).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                try:
                    if u.get("callback_query"):
                        on_callback(u["callback_query"])
                        continue
                    m = u.get("message") or {}
                    if m.get("chat", {}).get("id") != CONTROL:
                        continue
                    text = m.get("text", "")
                    if text.startswith("/"):
                        handle(text)
                    elif text:
                        on_text(text)
                except Exception as e:
                    say(f"خطأ: {str(e)[:300]}")
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()
