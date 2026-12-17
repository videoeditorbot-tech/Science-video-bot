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
import os, sys, re, json, math, time, queue, shutil, threading, subprocess, traceback, random, zlib, zipfile, gc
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
VOICE = os.environ.get("TTS_VOICE", "ar-EG-ShakirNeural")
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
# ---------------------------------------------------------------- icon library (extra badges)
EXTRA = {}


class Pen:
    """Small drawing toolkit on the 400x400 badge canvas (white symbol on coloured badge)."""

    def __init__(s, d, c, w):
        s.d, s.c, s.w = d, c, w

    def L(s, *p, wd=18, col=None):
        s.d.line(p, fill=col or s.w, width=wd, joint="curve")

    def R(s, *b, r=14, f=None, wd=16, col=None):
        s.d.rounded_rectangle(b, r, fill=f, outline=col or s.w, width=wd)

    def E(s, *b, f=None, wd=16, col=None):
        s.d.ellipse(b, fill=f, outline=col or s.w, width=wd)

    def P(s, *p, col=None):
        s.d.polygon(p, fill=col or s.w)

    def O(s, pts, wd=16, col=None):
        """closed outline polygon"""
        pts = list(pts)
        s.d.line(pts + [pts[0], pts[1]], fill=col or s.w, width=wd, joint="curve")

    def ell(s, cx, cy, rx, ry, deg=0, wd=14, f=None, col=None):
        a = math.radians(deg)
        pts = []
        for i in range(73):
            t = math.radians(i * 5)
            x, y = rx * math.cos(t), ry * math.sin(t)
            pts.append((cx + x * math.cos(a) - y * math.sin(a), cy + x * math.sin(a) + y * math.cos(a)))
        if f:
            s.d.polygon(pts, fill=f)
        else:
            s.d.line(pts, fill=col or s.w, width=wd, joint="curve")

    def rot(s, cx, cy, pts, deg):
        a = math.radians(deg)
        return [(cx + (x - cx) * math.cos(a) - (y - cy) * math.sin(a),
                 cy + (x - cx) * math.sin(a) + (y - cy) * math.cos(a)) for x, y in pts]


def art(name):
    def deco(fn):
        EXTRA[name] = fn
        return fn
    return deco


# ------------------------------------------------------------------ science / space
@art("atom")
def _(p):
    for deg in (0, 60, 120):
        p.ell(200, 200, 125, 45, deg, wd=14)
    p.E(172, 172, 228, 228, f=p.w, wd=1)


@art("dna")
def _(p):
    for y in range(85, 325, 30):
        o = 62 * math.sin(y / 30)
        p.L(200 - o, y, 200 + o, y, wd=9)
    for sgn in (1, -1):
        p.L(*[(200 + sgn * 62 * math.sin(y / 30), y) for y in range(70, 332, 6)], wd=18)


@art("planet")
def _(p):
    p.ell(200, 200, 160, 48, -22, wd=30, col=p.c)
    p.E(125, 125, 275, 275, f=p.w, wd=1)
    # front half of the ring crosses over the planet
    a = math.radians(-22)
    pts = []
    for i in range(0, 37):
        t = math.radians(i * 5)
        x, y = 160 * math.cos(t), 48 * math.sin(t)
        pts.append((200 + x * math.cos(a) - y * math.sin(a), 200 + x * math.sin(a) + y * math.cos(a)))
    p.L(*pts, wd=30, col=p.c)
    p.L(*pts, wd=14)


@art("rocket")
def _(p):
    p.P((200, 55), (255, 130), (255, 255), (145, 255), (145, 130))
    p.E(172, 125, 228, 181, f=p.c, wd=1)
    p.P((145, 205), (95, 290), (145, 262))
    p.P((255, 205), (305, 290), (255, 262))
    p.P((172, 280), (228, 280), (200, 345))


@art("satellite")
def _(p):
    p.d.rectangle([165, 165, 235, 235], fill=p.w)
    for x0 in (45, 255):
        p.R(x0, 165, x0 + 100, 235, r=6, wd=10)
        p.L(x0 + 50, 165, x0 + 50, 235, wd=6)
    p.L(145, 200, 165, 200, wd=10)
    p.L(235, 200, 255, 200, wd=10)
    p.L(200, 165, 200, 110, wd=10)
    p.E(185, 85, 215, 115, f=p.w, wd=1)
    p.L(200, 235, 200, 280, wd=10)
    p.d.arc([160, 250, 240, 330], 20, 160, fill=p.w, width=12)


@art("microscope")
def _(p):
    p.L(150, 85, 215, 185, wd=44)
    p.L(215, 185, 232, 212, wd=26)
    p.d.arc([120, 130, 300, 310], -75, 80, fill=p.w, width=20)
    p.L(110, 322, 290, 322, wd=26)
    p.L(150, 262, 235, 262, wd=16)


@art("flask")
def _(p):
    p.d.polygon([(165, 70), (235, 70), (235, 160), (320, 310), (80, 310), (165, 160)], outline=p.w, width=18)
    p.d.polygon([(135, 255), (265, 255), (302, 300), (98, 300)], fill=p.w)
    p.L(150, 70, 250, 70, wd=22)


@art("bulb")
def _(p):
    p.E(115, 60, 285, 230)
    p.d.rectangle([160, 238, 240, 262], fill=p.w)
    p.d.rectangle([170, 272, 230, 292], fill=p.w)
    p.L(175, 210, 175, 150, 200, 180, 225, 150, 225, 210, wd=12)


@art("sun")
def _(p):
    for a in range(0, 360, 45):
        x, y = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 95 * x, 200 + 95 * y, 200 + 140 * x, 200 + 140 * y, wd=22)
    p.E(135, 135, 265, 265, f=p.w, wd=1)


@art("moon")
def _(p):
    p.E(105, 85, 295, 275, f=p.w, wd=1)
    p.E(155, 60, 330, 235, f=p.c, wd=1, col=p.c)
    for x, y, r in ((280, 280, 9), (320, 215, 7), (110, 300, 7)):
        p.E(x - r, y - r, x + r, y + r, f=p.w, wd=1)


@art("cloud")
def _(p):
    p.E(80, 175, 190, 285, f=p.w, wd=1)
    p.E(135, 110, 265, 240, f=p.w, wd=1)
    p.E(215, 150, 325, 260, f=p.w, wd=1)
    p.R(130, 205, 275, 285, r=2, f=p.w, wd=1)


@art("rain")
def _(p):
    p.E(80, 105, 180, 205, f=p.w, wd=1)
    p.E(130, 60, 250, 180, f=p.w, wd=1)
    p.E(205, 95, 315, 205, f=p.w, wd=1)
    p.R(125, 135, 270, 205, r=2, f=p.w, wd=1)
    for x in (120, 185, 250):
        p.L(x, 240, x - 22, 310, wd=18)


@art("snow")
def _(p):
    for a in (0, 60, 120):
        x, y = math.cos(math.radians(a)) * 135, math.sin(math.radians(a)) * 135
        p.L(200 - x, 200 - y, 200 + x, 200 + y, wd=16)
    for a in range(0, 360, 60):
        for r in (70, 105):
            cx, cy = 200 + r * math.cos(math.radians(a)), 200 + r * math.sin(math.radians(a))
            for da in (-40, 40):
                bx, by = cx + 30 * math.cos(math.radians(a + da)), cy + 30 * math.sin(math.radians(a + da))
                p.L(cx, cy, bx, by, wd=10)


@art("leaf")
def _(p):
    p.ell(205, 195, 140, 68, -45, f=p.w)
    p.L(110, 290, 290, 110, wd=10, col=p.c)
    p.L(150, 250, 150, 200, wd=8, col=p.c)
    p.L(200, 200, 245, 200, wd=8, col=p.c)
    p.L(95, 305, 70, 330, wd=14)


@art("tree")
def _(p):
    p.d.rectangle([180, 250, 220, 335], fill=p.w)
    p.P((200, 55), (290, 160), (110, 160))
    p.P((200, 105), (305, 215), (95, 215))
    p.P((200, 155), (320, 270), (80, 270))


@art("brain")
def _(p):
    p.E(75, 105, 205, 235, f=p.w, wd=1)
    p.E(195, 105, 325, 235, f=p.w, wd=1)
    p.E(110, 85, 220, 195, f=p.w, wd=1)
    p.E(180, 85, 290, 195, f=p.w, wd=1)
    p.E(115, 190, 285, 300, f=p.w, wd=1)
    p.L(200, 95, 200, 290, wd=8, col=p.c)
    p.L(125, 150, 165, 170, 150, 215, wd=8, col=p.c)
    p.L(275, 150, 235, 170, 250, 215, wd=8, col=p.c)


@art("eye")
def _(p):
    top = [(70 + i * 13, 200 - 90 * math.sin(math.pi * i / 20)) for i in range(21)]
    bot = [(330 - i * 13, 200 + 90 * math.sin(math.pi * i / 20)) for i in range(21)]
    p.O(top + bot, wd=18)
    p.E(150, 150, 250, 250, f=p.w, wd=1)
    p.E(178, 178, 222, 222, f=p.c, wd=1)


@art("lungs")
def _(p):
    p.L(200, 65, 200, 170, wd=22)
    p.L(200, 170, 150, 205, wd=16)
    p.L(200, 170, 250, 205, wd=16)
    p.ell(135, 245, 52, 90, 12, f=p.w)
    p.ell(265, 245, 52, 90, -12, f=p.w)


@art("bone")
def _(p):
    p.L(120, 280, 280, 120, wd=44)
    for cx, cy in ((95, 255), (145, 305), (255, 95), (305, 145)):
        p.E(cx - 32, cy - 32, cx + 32, cy + 32, f=p.w, wd=1)


@art("cell")
def _(p):
    p.E(75, 85, 325, 315, wd=18)
    p.E(150, 150, 250, 250, f=p.w, wd=1)
    p.E(178, 178, 205, 205, f=p.c, wd=1)
    for x, y in ((115, 150), (290, 135), (130, 270), (280, 275), (215, 110)):
        p.E(x - 12, y - 12, x + 12, y + 12, f=p.w, wd=1)


@art("virus")
def _(p):
    for a in range(0, 360, 36):
        x, y = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 80 * x, 200 + 80 * y, 200 + 130 * x, 200 + 130 * y, wd=12)
        p.E(200 + 140 * x - 16, 200 + 140 * y - 16, 200 + 140 * x + 16, 200 + 140 * y + 16, f=p.w, wd=1)
    p.E(115, 115, 285, 285, f=p.w, wd=1)
    for x, y in ((170, 170), (235, 190), (195, 240)):
        p.E(x - 14, y - 14, x + 14, y + 14, f=p.c, wd=1)


@art("pill")
def _(p):
    p.L(125, 275, 275, 125, wd=100)
    p.E(75, 225, 175, 325, f=p.w, wd=1)
    p.E(225, 75, 325, 175, f=p.w, wd=1)
    p.L(165, 235, 235, 165, wd=14, col=p.c)
    p.L(197, 267, 267, 197, wd=14, col=p.c)


@art("syringe")
def _(p):
    cx, cy = 205, 195
    barrel = p.rot(cx, cy, [(cx - 85, cy - 28), (cx + 85, cy - 28), (cx + 85, cy + 28), (cx - 85, cy + 28)], -45)
    p.O(barrel, wd=16)
    liquid = p.rot(cx, cy, [(cx - 75, cy - 14), (cx + 5, cy - 14), (cx + 5, cy + 14), (cx - 75, cy + 14)], -45)
    p.P(*liquid)
    for k in (-20, 20, 60):
        a = p.rot(cx, cy, [(cx + k, cy - 28), (cx + k, cy - 8)], -45)
        p.L(*a, wd=8)
    p.L(*p.rot(cx, cy, [(cx - 85, cy), (cx - 140, cy)], -45), wd=9)
    p.L(*p.rot(cx, cy, [(cx + 85, cy), (cx + 120, cy)], -45), wd=14)
    p.L(*p.rot(cx, cy, [(cx + 120, cy - 40), (cx + 120, cy + 40)], -45), wd=18)


@art("thermometer")
def _(p):
    p.R(170, 60, 230, 250, r=30)
    p.E(145, 225, 255, 335, f=p.w, wd=1)
    p.d.rectangle([188, 130, 212, 260], fill=p.c)
    p.E(173, 250, 227, 310, f=p.c, wd=1)
    for y in (100, 140, 180):
        p.L(250, y, 290, y, wd=10)


@art("pulse")
def _(p):
    p.L(55, 210, 125, 210, 150, 150, 190, 290, 230, 100, 265, 230, 285, 210, 345, 210, wd=18)


@art("scale")
def _(p):
    p.L(200, 80, 200, 320, wd=16)
    p.L(110, 320, 290, 320, wd=22)
    p.L(85, 130, 315, 130, wd=16)
    for x in (85, 315):
        p.L(x, 130, x - 40, 230, wd=8)
        p.L(x, 130, x + 40, 230, wd=8)
        p.d.pieslice([x - 60, 170, x + 60, 290], 0, 180, fill=p.w)
    p.E(185, 65, 215, 95, f=p.w, wd=1)


@art("clock")
def _(p):
    p.E(75, 75, 325, 325, wd=20)
    p.L(200, 200, 200, 120, wd=16)
    p.L(200, 200, 260, 235, wd=16)
    p.E(188, 188, 212, 212, f=p.w, wd=1)
    for a in range(0, 360, 90):
        x, y = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 105 * x, 200 + 105 * y, 200 + 125 * x, 200 + 125 * y, wd=10)


@art("hourglass")
def _(p):
    p.L(100, 70, 300, 70, wd=22)
    p.L(100, 330, 300, 330, wd=22)
    p.O([(115, 80), (285, 80), (205, 200), (285, 320), (115, 320), (195, 200)], wd=16)
    p.P((160, 305), (240, 305), (200, 255))
    p.P((190, 150), (210, 150), (200, 200))


@art("book")
def _(p):
    p.O([(200, 110), (75, 90), (75, 300), (200, 320)], wd=16)
    p.O([(200, 110), (325, 90), (325, 300), (200, 320)], wd=16)
    for y in (150, 195, 240):
        p.L(110, y, 175, y + 8, wd=8)
        p.L(225, y + 8, 290, y, wd=8)


@art("globe")
def _(p):
    p.E(75, 75, 325, 325, wd=16)
    p.ell(200, 200, 70, 125, 0, wd=12)
    p.L(75, 200, 325, 200, wd=12)
    p.L(95, 140, 305, 140, wd=10)
    p.L(95, 260, 305, 260, wd=10)
    p.L(200, 75, 200, 325, wd=10)


@art("mountain")
def _(p):
    p.P((60, 310), (160, 120), (230, 235), (270, 170), (345, 310))
    p.P((160, 120), (130, 175), (150, 165), (165, 185), (185, 165), (195, 175), col=(255, 255, 255, 255))
    p.E(255, 70, 305, 120, f=p.w, wd=1)


@art("star")
def _(p):
    pts = []
    for i in range(10):
        r = 135 if i % 2 == 0 else 58
        a = math.radians(-90 + i * 36)
        pts.append((200 + r * math.cos(a), 205 + r * math.sin(a)))
    p.P(*pts)


@art("telescope")
def _(p):
    p.L(95, 215, 275, 130, wd=60)
    p.L(95, 215, 120, 202, wd=82)
    p.L(275, 130, 320, 108, wd=38)
    p.L(200, 215, 150, 335, wd=14)
    p.L(200, 215, 250, 335, wd=14)
    p.L(200, 215, 200, 335, wd=10)


@art("prism")
def _(p):
    p.O([(200, 95), (290, 255), (110, 255)], wd=16)
    p.L(55, 190, 150, 200, wd=12)
    for i, y in enumerate((165, 205, 245, 285)):
        p.L(245, 215 + i * 6 - 12, 345, y, wd=10)


@art("radar")
def _(p):
    p.E(75, 75, 325, 325, wd=14)
    p.E(125, 125, 275, 275, wd=10)
    p.L(200, 200, 280, 120, wd=14)
    p.d.pieslice([75, 75, 325, 325], -75, -15, fill=tuple((a + 255) // 2 for a in p.c[:3]) + (255,))
    p.E(190, 190, 210, 210, f=p.w, wd=1)
    p.E(245, 235, 265, 255, f=p.w, wd=1)


# ------------------------------------------------------------------ energy / mechanics
@art("windturbine")
def _(p):
    p.P((190, 215), (210, 215), (222, 335), (178, 335))
    for a in (-90, 30, 150):
        pts = p.rot(200, 190, [(200, 190), (190, 120), (200, 50), (210, 120)], a + 90)
        p.P(*pts)
    p.E(184, 174, 216, 206, f=p.w, wd=1)


@art("solar")
def _(p):
    panel = [(95, 330), (305, 330), (345, 210), (135, 210)]
    p.P(*panel)
    for t in (0.33, 0.66):
        p.L(95 + 210 * t, 330, 135 + 210 * t, 210, wd=8, col=p.c)
    p.L(115, 270, 325, 270, wd=8, col=p.c)
    p.E(150, 65, 230, 145, f=p.w, wd=1)
    for a in range(180, 360, 40):
        x, y = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(190 + 55 * x, 105 + 55 * y, 190 + 80 * x, 105 + 80 * y, wd=9)


@art("spring")
def _(p):
    pts = [(200, 55)]
    for i in range(9):
        pts.append((130 if i % 2 == 0 else 270, 95 + i * 27))
    pts.append((200, 345))
    p.L(*pts, wd=18)


@art("lever")
def _(p):
    p.P((200, 235), (150, 320), (250, 320))
    p.L(60, 255, 340, 195, wd=22)
    p.E(75, 185, 145, 255, f=p.w, wd=1)
    p.d.rectangle([275, 140, 335, 200], fill=p.w)


@art("pulley")
def _(p):
    p.L(105, 70, 295, 70, wd=16)
    p.L(200, 70, 200, 110, wd=12)
    p.E(130, 110, 270, 250, wd=16)
    p.E(188, 168, 212, 192, f=p.w, wd=1)
    p.L(135, 180, 135, 300, wd=10)
    p.L(265, 180, 265, 250, wd=10)
    p.d.rectangle([225, 250, 305, 320], fill=p.w)
    p.d.rectangle([105, 300, 165, 340], fill=p.w)


@art("wheel")
def _(p):
    p.E(70, 70, 330, 330, wd=34)
    for a in range(0, 180, 45):
        x, y = math.cos(math.radians(a)) * 130, math.sin(math.radians(a)) * 130
        p.L(200 - x, 200 - y, 200 + x, 200 + y, wd=12)
    p.E(170, 170, 230, 230, f=p.w, wd=1)
    p.E(188, 188, 212, 212, f=p.c, wd=1)


@art("wrench")
def _(p):
    p.L(130, 270, 260, 140, wd=44)
    p.E(215, 70, 335, 190, f=p.w, wd=1)
    p.d.polygon([(275, 130), (335, 70), (345, 120)], fill=p.c)
    p.d.polygon([(275, 130), (335, 70), (290, 62)], fill=p.c)
    p.E(70, 255, 150, 335, f=p.w, wd=1)
    p.E(95, 280, 125, 310, f=p.c, wd=1)


@art("faucet")
def _(p):
    p.L(90, 140, 250, 140, 250, 220, wd=44)
    p.L(150, 140, 150, 90, wd=16)
    p.L(115, 90, 185, 90, wd=20)
    p.P((250, 250), (275, 290), (250, 330), (225, 290))
    p.d.pieslice([225, 262, 275, 330], 0, 360, fill=p.w)


@art("fuel")
def _(p):
    p.R(95, 75, 255, 330, r=16)
    p.R(125, 105, 225, 180, r=6, wd=10)
    p.L(255, 130, 305, 130, 305, 235, wd=14)
    p.L(305, 235, 330, 260, wd=14)
    p.L(70, 330, 280, 330, wd=18)


# ------------------------------------------------------------------ transport / buildings
@art("bridge")
def _(p):
    p.L(55, 215, 345, 215, wd=20)
    p.L(110, 215, 110, 95, wd=18)
    p.L(290, 215, 290, 95, wd=18)
    p.d.arc([105, 70, 295, 340], 200, 340, fill=p.w, width=12)
    for x in (150, 200, 250):
        p.L(x, 215, x, 140 + abs(x - 200) * 0.5, wd=8)
    p.L(55, 250, 345, 250, wd=10)
    p.L(110, 250, 110, 320, wd=14)
    p.L(290, 250, 290, 320, wd=14)


@art("building")
def _(p):
    p.R(105, 65, 295, 335, r=10)
    for y in (105, 160, 215, 270):
        for x in (140, 195, 250):
            p.d.rectangle([x - 12, y, x + 12, y + 28], fill=p.w)
    p.d.rectangle([185, 300, 215, 335], fill=p.c)


@art("factory")
def _(p):
    p.P((65, 335), (65, 200), (145, 250), (145, 200), (225, 250), (225, 150), (335, 150), (335, 335))
    p.d.rectangle([255, 70, 295, 155], fill=p.w)
    for x in (110, 190, 270):
        p.d.rectangle([x - 15, 280, x + 15, 315], fill=p.c)
    p.E(240, 40, 300, 80, f=p.w, wd=1)


@art("car")
def _(p):
    p.P((60, 250), (60, 205), (115, 190), (150, 135), (260, 135), (305, 190), (345, 205), (345, 250))
    p.P((165, 150), (245, 150), (280, 190), (130, 190), col=p.c)
    for x in (130, 275):
        p.E(x - 40, 215, x + 40, 295, f=p.w, wd=1)
        p.E(x - 15, 240, x + 15, 270, f=p.c, wd=1)


@art("plane")
def _(p):
    p.L(60, 200, 340, 200, wd=34)
    p.P((340, 200), (300, 180), (300, 220))
    p.P((190, 195), (235, 195), (145, 65), (110, 65))
    p.P((190, 205), (235, 205), (145, 335), (110, 335))
    p.P((75, 195), (110, 195), (80, 140), (60, 140))
    p.P((75, 205), (110, 205), (80, 260), (60, 260))


@art("ship")
def _(p):
    p.P((60, 255), (340, 255), (295, 325), (105, 325))
    p.L(200, 255, 200, 70, wd=12)
    p.P((210, 80), (210, 235), (310, 235))
    p.P((190, 110), (190, 235), (120, 235))
    p.L(60, 345, 340, 345, wd=10)


@art("train")
def _(p):
    p.R(95, 65, 305, 285, r=40)
    p.R(125, 105, 275, 185, r=12, wd=10)
    p.E(135, 215, 165, 245, f=p.w, wd=1)
    p.E(235, 215, 265, 245, f=p.w, wd=1)
    p.L(135, 310, 110, 345, wd=12)
    p.L(265, 310, 290, 345, wd=12)
    p.L(150, 285, 150, 315, wd=8)
    p.L(250, 285, 250, 315, wd=8)


# ------------------------------------------------------------------ electronics / communication
@art("camera")
def _(p):
    p.R(65, 120, 335, 305, r=26)
    p.P((140, 120), (165, 80), (235, 80), (260, 120))
    p.E(145, 150, 255, 260, wd=18)
    p.E(177, 182, 223, 228, f=p.w, wd=1)
    p.E(290, 145, 312, 167, f=p.w, wd=1)


@art("speaker")
def _(p):
    p.P((75, 165), (135, 165), (215, 95), (215, 305), (135, 235), (75, 235))
    for r in (45, 85):
        p.d.arc([215 - r, 200 - r, 215 + r, 200 + r], -50, 50, fill=p.w, width=16)
    p.d.arc([215 - 125, 200 - 125, 215 + 125, 200 + 125], -50, 50, fill=p.w, width=16)


@art("mic")
def _(p):
    p.R(155, 55, 245, 215, r=45)
    p.d.arc([115, 120, 285, 290], 10, 170, fill=p.w, width=16)
    p.L(200, 290, 200, 335, wd=16)
    p.L(150, 340, 250, 340, wd=16)


@art("lock")
def _(p):
    p.d.arc([135, 55, 265, 215], 180, 360, fill=p.w, width=26)
    p.L(148, 135, 148, 190, wd=26)
    p.L(252, 135, 252, 190, wd=26)
    p.R(95, 180, 305, 335, r=22, f=p.w)
    p.E(180, 220, 220, 260, f=p.c, wd=1)
    p.L(200, 245, 200, 295, wd=16, col=p.c)


@art("key")
def _(p):
    p.E(65, 120, 185, 240, wd=26)
    p.L(185, 180, 335, 180, wd=26)
    p.L(285, 180, 285, 240, wd=22)
    p.L(325, 180, 325, 225, wd=22)
    p.E(105, 160, 145, 200, f=p.w, wd=1)


@art("wifi")
def _(p):
    for r in (60, 110, 160):
        p.d.arc([200 - r, 285 - r, 200 + r, 285 + r], 225, 315, fill=p.w, width=24)
    p.E(178, 262, 222, 306, f=p.w, wd=1)


@art("signal")
def _(p):
    for i in range(5):
        h = 55 + i * 50
        p.R(80 + i * 52, 330 - h, 80 + i * 52 + 36, 330, r=6, f=p.w, wd=1)


@art("server")
def _(p):
    for y in (70, 150, 230):
        p.R(85, y, 315, y + 70, r=14, wd=14)
        p.E(115, y + 25, 135, y + 45, f=p.w, wd=1)
        p.L(175, y + 35, 280, y + 35, wd=10)
    p.L(200, 300, 200, 335, wd=10)


@art("database")
def _(p):
    p.d.rectangle([95, 105, 305, 285], outline=None, fill=p.w)
    p.d.rectangle([113, 105, 287, 285], fill=p.c)
    for y in (105, 170, 235):
        p.ell(200, y, 105, 32, 0, f=p.c)
        p.ell(200, y, 105, 32, 0, wd=14)
    p.L(95, 105, 95, 285, wd=16)
    p.L(305, 105, 305, 285, wd=16)
    p.ell(200, 285, 105, 32, 0, wd=14)
    p.d.rectangle([108, 105, 292, 140], fill=p.c)
    p.ell(200, 105, 105, 32, 0, f=p.w)


@art("code")
def _(p):
    p.L(150, 110, 70, 200, 150, 290, wd=26)
    p.L(250, 110, 330, 200, 250, 290, wd=26)
    p.L(225, 90, 175, 310, wd=22)


@art("robot")
def _(p):
    p.R(90, 120, 310, 300, r=34)
    p.E(135, 175, 185, 225, f=p.w, wd=1)
    p.E(215, 175, 265, 225, f=p.w, wd=1)
    p.L(150, 262, 250, 262, wd=14)
    p.L(200, 120, 200, 75, wd=14)
    p.E(182, 50, 218, 86, f=p.w, wd=1)
    p.L(90, 190, 62, 190, wd=18)
    p.L(310, 190, 338, 190, wd=18)


@art("mail")
def _(p):
    p.R(65, 110, 335, 295, r=22)
    p.L(75, 125, 200, 225, 325, 125, wd=16)


@art("phone")
def _(p):
    p.R(125, 55, 275, 345, r=34)
    p.L(180, 90, 220, 90, wd=10)
    p.E(185, 300, 215, 330, wd=10)
    p.d.rectangle([145, 120, 255, 280], fill=p.w)


@art("monitor")
def _(p):
    p.R(65, 80, 335, 270, r=20)
    p.L(200, 270, 200, 315, wd=22)
    p.L(135, 330, 265, 330, wd=22)
    p.L(105, 235, 160, 185, 200, 215, 260, 150, 300, 175, wd=10)


@art("chat")
def _(p):
    p.R(65, 80, 335, 270, r=40, f=p.w)
    p.P((120, 265), (120, 340), (190, 265))
    for x in (140, 200, 260):
        p.E(x - 14, 161, x + 14, 189, f=p.c, wd=1)


# ------------------------------------------------------------------ data / goals
@art("graph")
def _(p):
    p.L(75, 70, 75, 325, 335, 325, wd=18)
    p.L(115, 270, 170, 205, 215, 240, 270, 150, 320, 110, wd=20)
    p.P((335, 95), (335, 145), (285, 110))


@art("target")
def _(p):
    p.E(70, 70, 330, 330, wd=18)
    p.E(115, 115, 285, 285, wd=16)
    p.E(160, 160, 240, 240, f=p.w, wd=1)
    p.L(200, 200, 320, 80, wd=14)
    p.P((300, 55), (345, 55), (345, 100))
    p.P((300, 55), (345, 100), (330, 75))


@art("chart_pie")
def _(p):
    p.E(70, 80, 320, 330, wd=16)
    p.d.pieslice([70, 80, 320, 330], -90, 40, fill=p.w)
    p.d.pieslice([95, 55, 345, 305], -150, -92, fill=p.w)


@art("hexagon")
def _(p):
    pts = [(200 + 130 * math.cos(math.radians(60 * i - 90)), 200 + 130 * math.sin(math.radians(60 * i - 90))) for i in range(6)]
    p.O(pts, wd=18)
    pts2 = [(200 + 60 * math.cos(math.radians(60 * i - 90)), 200 + 60 * math.sin(math.radians(60 * i - 90))) for i in range(6)]
    p.P(*pts2)
    for (x1, y1), (x2, y2) in zip(pts, pts2):
        p.L(x1, y1, x2, y2, wd=8)


@art("warning")
def _(p):
    p.O([(200, 70), (335, 310), (65, 310)], wd=20)
    p.L(200, 140, 200, 240, wd=22)
    p.E(186, 262, 214, 290, f=p.w, wd=1)


@art("check")
def _(p):
    p.E(70, 70, 330, 330, wd=20)
    p.L(125, 205, 180, 262, 280, 140, wd=30)


@art("arrows")
def _(p):
    p.L(85, 150, 290, 150, wd=22)
    p.P((320, 150), (270, 110), (270, 190))
    p.L(315, 250, 110, 250, wd=22)
    p.P((80, 250), (130, 210), (130, 290))


@art("balloon")
def _(p):
    p.ell(200, 160, 95, 110, 0, f=p.w)
    p.P((200, 268), (178, 292), (222, 292))
    p.L(200, 292, 190, 322, 210, 342, wd=8)
    p.L(150, 100, 165, 75, wd=14, col=p.c)


# ------------------------------------------------------------------ pack 2: more drawings
def _arc(p, box, a0, a1, wd=16):
    p.d.arc(box, a0, a1, fill=p.w, width=wd)


def _dot(p, x, y, r, f=None):
    p.d.ellipse([x - r, y - r, x + r, y + r], fill=f or p.w)


@art("magnifier")
def _(p):
    p.E(95, 80, 255, 240, wd=24)
    p.L(240, 225, 320, 305, wd=36)


@art("testtube")
def _(p):
    p.L(150, 70, 150, 255, wd=16)
    p.L(250, 70, 250, 255, wd=16)
    _arc(p, [142, 205, 258, 320], 0, 180)
    p.L(130, 70, 270, 70, wd=16)
    p.d.chord([152, 205, 248, 312], 0, 180, fill=p.w)
    p.d.rectangle([152, 200, 248, 255], fill=p.w)


@art("molecule")
def _(p):
    p.L(200, 200, 105, 115, wd=12)
    p.L(200, 200, 305, 125, wd=12)
    p.L(200, 200, 225, 315, wd=12)
    _dot(p, 200, 200, 48)
    _dot(p, 105, 115, 30)
    _dot(p, 305, 125, 30)
    _dot(p, 225, 315, 30)


@art("volcano")
def _(p):
    p.P((55, 330), (150, 165), (250, 165), (345, 330))
    p.L(165, 145, 140, 100, wd=12)
    p.L(235, 145, 265, 95, wd=12)
    _dot(p, 200, 120, 16)
    _dot(p, 180, 78, 10)
    _dot(p, 230, 70, 12)
    p.L(200, 190, 190, 250, 205, 300, wd=10, col=p.c)


@art("wind")
def _(p):
    for y, x1, r in ((140, 250, 38), (205, 290, 0), (265, 230, 30)):
        p.L(70, y, x1, y, wd=16)
        if r:
            _arc(p, [x1 - r, y - 2 * r, x1 + r, y], -170, 90, wd=16)


@art("tornado")
def _(p):
    for i, (y, w) in enumerate(((95, 125), (145, 100), (195, 75), (245, 52), (295, 28))):
        p.L(200 - w + 10 * (-1) ** i, y, 200 + w + 10 * (-1) ** i, y, wd=22)


@art("rainbow")
def _(p):
    for k, r in enumerate((140, 105, 70)):
        p.d.arc([200 - r, 310 - r, 200 + r, 310 + r], 180, 360, fill=p.w, width=20 if k < 2 else 18)
    p.E(40, 300, 80, 330, wd=1, f=p.w)
    p.E(320, 300, 360, 330, wd=1, f=p.w)


@art("fish")
def _(p):
    p.ell(175, 200, 105, 62, 0, f=p.w)
    p.P((265, 200), (345, 140), (345, 260))
    _dot(p, 120, 185, 11, p.c)
    p.L(205, 150, 225, 250, wd=8, col=p.c)


@art("bird")
def _(p):
    p.ell(190, 210, 100, 52, 0, f=p.w)
    p.E(255, 140, 325, 210, f=p.w, wd=1)
    p.P((310, 165), (360, 180), (312, 195))
    p.P((110, 205), (45, 150), (65, 235))
    p.P((170, 190), (130, 90), (230, 185))
    _dot(p, 285, 165, 7, p.c)


@art("butterfly")
def _(p):
    p.ell(135, 150, 62, 78, -25, f=p.w)
    p.ell(265, 150, 62, 78, 25, f=p.w)
    p.ell(150, 265, 45, 58, 25, f=p.w)
    p.ell(250, 265, 45, 58, -25, f=p.w)
    p.L(200, 125, 200, 320, wd=16, col=p.c)
    p.L(200, 125, 165, 75, wd=8)
    p.L(200, 125, 235, 75, wd=8)


@art("flower")
def _(p):
    p.L(200, 215, 200, 335, wd=14)
    p.ell(245, 285, 38, 15, -35, f=p.w)
    for a in range(0, 360, 60):
        x, y = 200 + 62 * math.cos(math.radians(a)), 145 + 62 * math.sin(math.radians(a))
        _dot(p, x, y, 38)
    _dot(p, 200, 145, 34, p.c)


@art("sprout")
def _(p):
    p.L(200, 335, 200, 205, wd=16)
    p.ell(145, 190, 58, 28, -35, f=p.w)
    p.ell(258, 160, 58, 28, 35, f=p.w)
    p.L(100, 335, 300, 335, wd=18)


@art("paw")
def _(p):
    p.ell(200, 270, 78, 58, 0, f=p.w)
    for x, y in ((105, 205), (158, 145), (242, 145), (295, 205)):
        _dot(p, x, y, 30)


@art("bee")
def _(p):
    p.ell(175, 120, 44, 26, -30, f=p.w)
    p.ell(235, 120, 44, 26, 30, f=p.w)
    p.ell(200, 220, 90, 62, 0, f=p.w)
    for x in (165, 205, 245):
        p.L(x, 165, x, 275, wd=16, col=p.c)
    p.P((285, 210), (335, 220), (285, 235))
    p.L(125, 195, 95, 165, wd=8)


@art("tooth")
def _(p):
    p.d.polygon([(115, 110), (155, 85), (200, 105), (245, 85), (285, 110), (292, 190),
                 (268, 325), (238, 325), (218, 225), (182, 225), (162, 325), (132, 325), (108, 190)], fill=p.w)


@art("stethoscope")
def _(p):
    p.L(125, 70, 125, 170, wd=16)
    p.L(275, 70, 275, 170, wd=16)
    _arc(p, [125, 115, 275, 265], 0, 180)
    p.L(200, 265, 200, 295, wd=16)
    p.L(200, 295, 255, 295, wd=16)
    p.E(240, 270, 310, 340, wd=14)


@art("medcross")
def _(p):
    p.R(75, 75, 325, 325, r=45, wd=16)
    p.P((172, 115), (228, 115), (228, 172), (285, 172), (285, 228), (228, 228),
        (228, 285), (172, 285), (172, 228), (115, 228), (115, 172), (172, 172))


@art("bandage")
def _(p):
    p.P(*p.rot(200, 200, [(60, 160), (340, 160), (340, 240), (60, 240)], -40))
    p.P(*p.rot(200, 200, [(155, 160), (245, 160), (245, 240), (155, 240)], -40), col=p.c)
    p.P(*p.rot(200, 200, [(165, 170), (235, 170), (235, 230), (165, 230)], -40))
    for dx in (-3, 3):
        _dot(p, 200 + dx * 10, 200, 4, p.c)


@art("comet")
def _(p):
    _dot(p, 270, 130, 50)
    p.P((235, 160), (60, 250), (70, 320), (300, 175))
    p.L(110, 255, 200, 215, wd=7, col=p.c)
    p.L(120, 295, 230, 235, wd=7, col=p.c)


@art("galaxy")
def _(p):
    for s in (1, -1):
        pts = []
        for i in range(60):
            t = i / 59 * 4.3
            r = 16 + 30 * t
            pts.append((200 + s * r * math.cos(t), 200 + s * r * math.sin(t) * .75))
        p.L(*pts, wd=18)
    _dot(p, 200, 200, 22)


@art("ufo")
def _(p):
    p.d.pieslice([140, 105, 260, 235], 180, 360, fill=p.w)
    p.ell(200, 235, 135, 42, 0, f=p.w)
    for x in (120, 200, 280):
        _dot(p, x, 238, 9, p.c)
    p.L(150, 290, 120, 335, wd=12)
    p.L(250, 290, 280, 335, wd=12)


@art("eclipse")
def _(p):
    for a in range(0, 360, 30):
        c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 105 * c, 200 + 105 * s, 200 + 140 * c, 200 + 140 * s, wd=12)
    p.E(115, 115, 285, 285, f=p.c, wd=16)


@art("blackhole")
def _(p):
    p.ell(200, 200, 140, 48, -20, wd=14)
    p.ell(200, 200, 100, 34, -20, wd=10)
    p.E(155, 155, 245, 245, f=p.c, wd=16)


@art("orbit")
def _(p):
    p.E(65, 65, 335, 335, wd=8)
    _dot(p, 200, 200, 42)
    _dot(p, 305, 105, 20)
    p.E(125, 125, 275, 275, wd=6)
    _dot(p, 100, 230, 12)


@art("pendulum")
def _(p):
    p.L(110, 75, 290, 75, wd=16)
    p.L(200, 75, 125, 265, wd=8)
    _dot(p, 115, 290, 38)
    p.E(245, 250, 325, 330, wd=6)
    _arc(p, [95, 40, 305, 250], 40, 140, wd=6)


@art("ramp")
def _(p):
    p.O([(65, 310), (335, 310), (335, 170)], wd=16)
    _dot(p, 150, 235, 30)
    p.L(185, 245, 235, 270, wd=10)


@art("circuit")
def _(p):
    p.L(90, 110, 310, 110, 310, 300, 90, 300, 90, 110, wd=12)
    p.L(90, 160, 90, 250, wd=40, col=p.c)
    p.L(65, 170, 115, 170, wd=14)
    p.L(75, 235, 105, 235, wd=14)
    p.L(310, 170, 310, 240, wd=40, col=p.c)
    p.E(280, 170, 340, 240, wd=12)


@art("resistor")
def _(p):
    p.L(55, 200, 110, 200, 135, 140, 175, 260, 215, 140, 255, 260, 275, 200, 345, 200, wd=16)


@art("switch")
def _(p):
    p.L(65, 250, 150, 250, wd=14)
    p.L(250, 250, 335, 250, wd=14)
    _dot(p, 150, 250, 18)
    _dot(p, 250, 250, 18)
    p.L(150, 250, 240, 160, wd=16)


@art("plug")
def _(p):
    p.R(135, 160, 265, 265, r=24, f=p.w, wd=1)
    p.L(170, 165, 170, 90, wd=24)
    p.L(230, 165, 230, 90, wd=24)
    p.L(200, 265, 200, 335, wd=24)


@art("coil")
def _(p):
    for i in range(5):
        p.ell(105 + i * 48, 200, 24, 75, 0, wd=12)
    p.L(55, 200, 80, 200, wd=12)
    p.L(320, 200, 345, 200, wd=12)


@art("capacitor")
def _(p):
    p.L(160, 100, 160, 300, wd=28)
    p.L(240, 100, 240, 300, wd=28)
    p.L(60, 200, 160, 200, wd=14)
    p.L(240, 200, 340, 200, wd=14)


@art("gravity")
def _(p):
    _dot(p, 200, 135, 52)
    p.L(200, 85, 212, 58, wd=10)
    p.L(200, 215, 200, 300, wd=22)
    p.P((155, 290), (245, 290), (200, 345))
    p.L(110, 350, 290, 350, wd=1)


@art("soundwave")
def _(p):
    for i, h in enumerate((50, 110, 170, 220, 130, 190, 90, 45)):
        x = 75 + i * 35
        p.L(x, 200 - h / 2, x, 200 + h / 2, wd=18)


@art("mirror")
def _(p):
    p.L(100, 225, 300, 225, wd=24)
    for x in range(110, 300, 36):
        p.L(x, 240, x - 14, 262, wd=8)
    p.L(80, 85, 195, 215, wd=10)
    p.L(205, 215, 320, 85, wd=10)


@art("ice")
def _(p):
    p.R(105, 105, 295, 295, r=34, wd=16)
    p.L(140, 150, 185, 150, wd=12)
    p.L(140, 150, 140, 195, wd=12)
    p.L(240, 260, 265, 260, wd=10)


@art("steam")
def _(p):
    for x in (145, 200, 255):
        p.L(*[(x + 14 * math.sin(y / 18), y) for y in range(70, 190, 6)], wd=14)
    p.R(105, 225, 295, 320, r=24, wd=16)


@art("gps")
def _(p):
    p.E(125, 70, 275, 220, f=p.w, wd=1)
    p.P((135, 185), (265, 185), (200, 330))
    _dot(p, 200, 145, 32, p.c)


@art("cursor")
def _(p):
    p.P((125, 65), (125, 305), (188, 250), (232, 340), (280, 318), (236, 232), (318, 228))


@art("folder")
def _(p):
    p.P((65, 120), (160, 120), (190, 155), (335, 155), (335, 310), (65, 310))


@art("file")
def _(p):
    p.O([(120, 70), (235, 70), (290, 125), (290, 330), (120, 330)], wd=16)
    p.L(235, 70, 235, 125, 290, 125, wd=12)
    for y in (190, 240, 290):
        p.L(150, y, 260, y, wd=12)


@art("download")
def _(p):
    p.L(200, 70, 200, 215, wd=28)
    p.P((135, 195), (265, 195), (200, 275))
    p.L(95, 325, 305, 325, wd=24)


@art("upload")
def _(p):
    p.L(200, 275, 200, 130, wd=28)
    p.P((135, 150), (265, 150), (200, 70))
    p.L(95, 325, 305, 325, wd=24)


@art("sliders")
def _(p):
    for x, y in ((115, 150), (200, 255), (285, 125)):
        p.L(x, 75, x, 325, wd=12)
        p.E(x - 30, y - 24, x + 30, y + 24, f=p.w, wd=1)


@art("bug")
def _(p):
    p.ell(200, 220, 62, 88, 0, f=p.w)
    p.E(163, 95, 237, 160, f=p.w, wd=1)
    for y, dx in ((185, 50), (230, 62), (275, 50)):
        p.L(145, y, 145 - dx, y - 22, wd=12)
        p.L(255, y, 255 + dx, y - 22, wd=12)
    p.L(185, 100, 165, 70, wd=8)
    p.L(215, 100, 235, 70, wd=8)
    p.L(200, 165, 200, 300, wd=8, col=p.c)


@art("network")
def _(p):
    pts = ((200, 200), (100, 100), (300, 100), (100, 300), (300, 300))
    for x, y in pts[1:]:
        p.L(200, 200, x, y, wd=10)
    _dot(p, 200, 200, 42)
    for x, y in pts[1:]:
        _dot(p, x, y, 28)


@art("laptop")
def _(p):
    p.R(110, 105, 290, 250, r=14, wd=16)
    p.L(65, 295, 335, 295, wd=24)


@art("tablet")
def _(p):
    p.R(120, 65, 280, 335, r=26, wd=16)
    _dot(p, 200, 305, 10)


@art("headphones")
def _(p):
    _arc(p, [95, 75, 305, 285], 180, 360, wd=22)
    p.R(82, 190, 135, 305, r=16, f=p.w, wd=1)
    p.R(265, 190, 318, 305, r=16, f=p.w, wd=1)


@art("gamepad")
def _(p):
    p.R(65, 140, 335, 290, r=70, wd=16)
    p.L(135, 190, 135, 245, wd=14)
    p.L(108, 217, 162, 217, wd=14)
    _dot(p, 265, 195, 13)
    _dot(p, 300, 228, 13)


@art("drone")
def _(p):
    p.R(168, 180, 232, 225, r=12, f=p.w, wd=1)
    for sx in (-1, 1):
        for sy in (-1, 1):
            p.L(200 + sx * 30, 202 + sy * 10, 200 + sx * 100, 202 + sy * 62, wd=10)
            p.L(200 + sx * 100 - 38, 202 + sy * 62 - 14, 200 + sx * 100 + 38, 202 + sy * 62 - 14, wd=12)


@art("qr")
def _(p):
    for x, y in ((100, 100), (230, 100), (100, 230)):
        p.R(x, y, x + 70, y + 70, r=6, wd=12)
        p.R(x + 22, y + 22, x + 48, y + 48, r=2, f=p.w, wd=1)
    for x, y in ((230, 230), (280, 230), (255, 262), (230, 290), (290, 290)):
        p.d.rectangle([x, y, x + 24, y + 24], fill=p.w)


@art("calculator")
def _(p):
    p.R(105, 65, 295, 335, r=26, wd=16)
    p.R(135, 95, 265, 150, r=6, f=p.w, wd=1)
    for r_ in range(3):
        for c_ in range(3):
            _dot(p, 150 + c_ * 50, 195 + r_ * 45, 14)


@art("pi")
def _(p):
    p.L(95, 130, 305, 130, wd=26)
    p.L(150, 135, 150, 315, wd=26)
    p.L(255, 135, 250, 275, 270, 310, 305, 305, wd=26)


@art("cube")
def _(p):
    p.O([(200, 65), (315, 128), (200, 192), (85, 128)], wd=12)
    p.O([(85, 128), (200, 192), (200, 335), (85, 268)], wd=12)
    p.O([(200, 192), (315, 128), (315, 268), (200, 335)], wd=12)


@art("sphere")
def _(p):
    p.E(85, 85, 315, 315, wd=14)
    p.ell(200, 200, 115, 36, 0, wd=8)
    p.ell(200, 200, 36, 115, 0, wd=8)


@art("cylinder")
def _(p):
    p.ell(200, 115, 100, 36, 0, wd=14)
    p.L(100, 115, 100, 290, wd=14)
    p.L(300, 115, 300, 290, wd=14)
    _arc(p, [100, 255, 300, 325], 0, 180, wd=14)


@art("triangle")
def _(p):
    p.O([(200, 75), (335, 305), (65, 305)], wd=20)


@art("infinity")
def _(p):
    pts = []
    for i in range(73):
        t = math.radians(i * 5)
        dn = 1 + math.sin(t) ** 2
        pts.append((200 + 125 * math.cos(t) / dn, 200 + 125 * math.sin(t) * math.cos(t) / dn))
    p.L(*pts, wd=24)


@art("percent")
def _(p):
    p.L(290, 85, 110, 315, wd=24)
    p.E(95, 85, 170, 160, wd=20)
    p.E(230, 240, 305, 315, wd=20)


@art("plusminus")
def _(p):
    p.L(150, 85, 150, 190, wd=24)
    p.L(98, 138, 202, 138, wd=24)
    p.L(240, 280, 320, 280, wd=24)
    p.L(250, 120, 330, 120, wd=24)
    p.L(250, 160, 330, 160, wd=24)


@art("umbrella")
def _(p):
    p.d.pieslice([65, 85, 335, 330], 180, 360, fill=p.w)
    p.L(200, 210, 200, 310, wd=16)
    _arc(p, [150, 290, 200, 340], 0, 180, wd=16)


@art("house")
def _(p):
    p.P((200, 65), (340, 195), (60, 195))
    p.P((105, 195), (295, 195), (295, 325), (105, 325))
    p.d.rectangle([172, 245, 228, 325], fill=p.c)


@art("coin")
def _(p):
    p.E(75, 75, 325, 325, wd=16)
    p.E(112, 112, 288, 288, wd=8)
    p.L(240, 150, 165, 145, 160, 195, 240, 205, 240, 255, 160, 250, wd=12)
    p.L(200, 122, 200, 278, wd=10)


@art("money")
def _(p):
    p.R(55, 125, 345, 275, r=16, wd=16)
    p.E(155, 155, 245, 245, wd=14)
    _dot(p, 100, 200, 9)
    _dot(p, 300, 200, 9)


@art("cart")
def _(p):
    p.L(65, 95, 110, 95, 150, 255, 305, 255, wd=16)
    p.P((125, 135), (335, 135), (310, 235), (145, 235))
    _dot(p, 175, 305, 20)
    _dot(p, 280, 305, 20)


@art("trophy")
def _(p):
    p.P((125, 85), (275, 85), (255, 205), (145, 205))
    _arc(p, [65, 100, 150, 185], 90, 270, wd=14)
    _arc(p, [250, 100, 335, 185], -90, 90, wd=14)
    p.L(200, 205, 200, 275, wd=24)
    p.R(135, 280, 265, 325, r=10, f=p.w, wd=1)


@art("medal")
def _(p):
    p.L(150, 65, 185, 190, wd=28)
    p.L(250, 65, 215, 190, wd=28)
    p.E(125, 175, 275, 325, f=p.w, wd=1)
    p.E(155, 205, 245, 295, wd=8, col=p.c)


@art("flag")
def _(p):
    p.L(120, 65, 120, 340, wd=18)
    p.P((120, 80), (320, 125), (120, 190))


@art("crown")
def _(p):
    p.P((85, 285), (75, 125), (150, 200), (200, 95), (250, 200), (325, 125), (315, 285))


@art("puzzle")
def _(p):
    p.R(105, 140, 295, 310, r=14, f=p.w, wd=1)
    _dot(p, 200, 125, 36)
    _dot(p, 312, 225, 36)
    _dot(p, 105, 225, 30, p.c)


@art("question")
def _(p):
    _arc(p, [135, 75, 265, 205], -180, 90, wd=28)
    p.L(200, 205, 200, 245, wd=28)
    _dot(p, 200, 305, 18)


@art("exclamation")
def _(p):
    p.L(200, 80, 200, 235, wd=40)
    _dot(p, 200, 305, 24)


@art("person")
def _(p):
    _dot(p, 200, 125, 55)
    p.d.pieslice([100, 205, 300, 405], 180, 360, fill=p.w)


@art("team")
def _(p):
    for x, y, r in ((120, 145, 34), (280, 145, 34), (200, 120, 44)):
        _dot(p, x, y, r)
    p.d.pieslice([60, 200, 180, 320], 180, 360, fill=p.w)
    p.d.pieslice([220, 200, 340, 320], 180, 360, fill=p.w)
    p.d.pieslice([130, 185, 270, 340], 180, 360, fill=p.w)


@art("thumbsup")
def _(p):
    p.R(75, 190, 130, 320, r=8, f=p.w, wd=1)
    p.P((150, 200), (150, 320), (275, 320), (312, 250), (300, 212), (222, 212), (232, 130), (200, 80), (172, 175))


@art("calendar")
def _(p):
    p.R(75, 95, 325, 325, r=26, wd=16)
    p.L(75, 165, 325, 165, wd=16)
    p.L(140, 70, 140, 120, wd=20)
    p.L(260, 70, 260, 120, wd=20)
    for r_ in range(2):
        for c_ in range(4):
            _dot(p, 130 + c_ * 47, 205 + r_ * 55, 11)


@art("checklist")
def _(p):
    p.R(100, 65, 300, 335, r=20, wd=16)
    for i, y in enumerate((130, 200, 270)):
        p.L(135, y, 150, y + 15, 175, y - 15, wd=10)
        p.L(195, y, 265, y, wd=10)


@art("pencil")
def _(p):
    p.P(*p.rot(200, 200, [(172, 70), (228, 70), (228, 265), (200, 320), (172, 265)], 40))
    p.L(*p.rot(200, 200, [(172, 105), (228, 105)], 40), wd=8, col=p.c)


@art("scissors")
def _(p):
    p.L(135, 275, 285, 90, wd=16)
    p.L(265, 275, 115, 90, wd=16)
    p.E(85, 255, 150, 320, wd=14)
    p.E(250, 255, 315, 320, wd=14)


@art("hammer")
def _(p):
    p.L(115, 320, 250, 165, wd=28)
    p.P(*p.rot(265, 125, [(190, 85), (340, 85), (340, 165), (190, 165)], 45))


@art("ladder")
def _(p):
    p.L(135, 65, 135, 335, wd=16)
    p.L(265, 65, 265, 335, wd=16)
    for y in range(105, 330, 50):
        p.L(135, y, 265, y, wd=14)


@art("tent")
def _(p):
    p.P((200, 75), (345, 315), (55, 315))
    p.P((200, 195), (255, 315), (145, 315), col=p.c)


@art("road")
def _(p):
    p.P((165, 65), (235, 65), (340, 335), (60, 335))
    for y0 in (90, 160, 240):
        p.L(200, y0, 200, y0 + 30 + (y0 - 90) // 8, wd=10 + (y0 - 90) // 14, col=p.c)


@art("trafficlight")
def _(p):
    p.R(135, 55, 265, 345, r=34, wd=16)
    for y in (115, 200, 285):
        _dot(p, 200, y, 30)


@art("bicycle")
def _(p):
    p.E(55, 205, 165, 315, wd=14)
    p.E(235, 205, 345, 315, wd=14)
    p.L(110, 260, 175, 150, 250, 260, wd=12)
    p.L(175, 150, 245, 150, wd=12)
    p.L(240, 150, 290, 260, wd=12)
    p.L(240, 150, 270, 120, wd=12)


@art("bus")
def _(p):
    p.R(65, 95, 335, 290, r=26, wd=16)
    p.L(65, 205, 335, 205, wd=12)
    for x in (90, 160, 230, 290):
        p.d.rectangle([x, 125, x + 45, 180], fill=p.w)
    _dot(p, 120, 300, 22)
    _dot(p, 280, 300, 22)


@art("wheat")
def _(p):
    p.L(200, 335, 200, 85, wd=10)
    for i in range(5):
        y = 125 + i * 42
        p.ell(170, y + 10, 14, 30, -35, f=p.w)
        p.ell(230, y + 10, 14, 30, 35, f=p.w)
    p.ell(200, 80, 13, 30, 0, f=p.w)


@art("apple")
def _(p):
    p.ell(158, 225, 68, 88, 0, f=p.w)
    p.ell(242, 225, 68, 88, 0, f=p.w)
    p.L(200, 150, 212, 90, wd=12)
    p.ell(250, 105, 42, 16, -25, f=p.w)


@art("cup")
def _(p):
    p.O([(115, 85), (285, 85), (262, 325), (138, 325)], wd=16)
    p.P((125, 175), (275, 175), (260, 315), (140, 315))


@art("barrel")
def _(p):
    p.R(115, 70, 285, 335, r=34, wd=16)
    p.L(115, 145, 285, 145, wd=12)
    p.L(115, 260, 285, 260, wd=12)


@art("radiation")
def _(p):
    for a in (30, 150, 270):
        p.d.pieslice([80, 80, 320, 320], a, a + 60, fill=p.w)
    p.E(155, 155, 245, 245, f=p.c, wd=14)
    _dot(p, 200, 200, 22)


@art("stopwatch")
def _(p):
    p.E(90, 110, 310, 330, wd=16)
    p.L(200, 220, 200, 155, wd=12)
    p.L(200, 220, 245, 245, wd=12)
    p.L(165, 75, 235, 75, wd=20)
    p.L(200, 75, 200, 112, wd=14)


@art("fingerprint")
def _(p):
    for r in (30, 62, 94, 126):
        _arc(p, [200 - r, 200 - r, 200 + r, 200 + r], 180, 360, wd=12)
    p.L(74, 200, 74, 290, wd=12)
    p.L(326, 200, 326, 290, wd=12)
    p.L(106, 200, 106, 320, wd=12)
    p.L(294, 200, 294, 320, wd=12)
    p.L(200, 200, 200, 335, wd=12)


@art("chromosome")
def _(p):
    p.L(135, 75, 265, 325, wd=42)
    p.L(265, 75, 135, 325, wd=42)
    p.E(168, 168, 232, 232, f=p.c, wd=14)


@art("bloodcell")
def _(p):
    p.E(75, 75, 325, 325, f=p.w, wd=1)
    p.ell(200, 200, 70, 36, 0, f=p.c)


@art("bacteria")
def _(p):
    p.R(95, 140, 275, 260, r=60, wd=16)
    for x, y in ((140, 200), (185, 180), (225, 215)):
        _dot(p, x, y, 11)
    for i in range(5):
        y = 160 + i * 20
        p.L(95, y, 65, y - 8, wd=7)
        p.L(275, y, 305, y - 8, wd=7)
    p.L(*[(275 + i * 9, 200 + 14 * math.sin(i)) for i in range(8)], wd=8)


@art("storm")
def _(p):
    p.ell(150, 120, 66, 48, 0, f=p.w)
    p.ell(240, 130, 64, 46, 0, f=p.w)
    p.d.rectangle([140, 140, 250, 175], fill=p.w)
    p.P((215, 185), (165, 255), (200, 255), (180, 335), (265, 225), (225, 225), (250, 185))


@art("sunrise")
def _(p):
    p.d.pieslice([120, 175, 280, 335], 180, 360, fill=p.w)
    for a in range(200, 350, 30):
        c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 105 * c, 255 + 105 * s, 200 + 140 * c, 255 + 140 * s, wd=12)
    p.L(60, 270, 340, 270, wd=14)


@art("ruler")
def _(p):
    p.R(55, 150, 345, 250, r=12, wd=16)
    for i, x in enumerate(range(95, 330, 30)):
        p.L(x, 150, x, 185 if i % 2 == 0 else 172, wd=8)


@art("compass")
def _(p):
    p.E(75, 75, 325, 325, wd=16)
    p.P((200, 105), (228, 200), (172, 200))
    p.O([(200, 295), (228, 200), (172, 200)], wd=8)


@art("protractor")
def _(p):
    _arc(p, [65, 125, 335, 395], 180, 360, wd=16)
    p.L(65, 260, 335, 260, wd=16)
    for a in range(200, 350, 20):
        c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200 + 120 * c, 260 + 120 * s, 200 + 100 * c, 260 + 100 * s, wd=7)


@art("paperplane")
def _(p):
    p.P((55, 190), (345, 75), (255, 325), (195, 245))
    p.L(195, 245, 345, 75, wd=8, col=p.c)


@art("bell")
def _(p):
    p.d.pieslice([130, 80, 270, 230], 180, 360, fill=p.w)
    p.P((130, 155), (270, 155), (315, 275), (85, 275))
    _dot(p, 200, 305, 26)


@art("share")
def _(p):
    p.L(110, 200, 290, 110, wd=12)
    p.L(110, 200, 290, 290, wd=12)
    for x, y in ((110, 200), (290, 110), (290, 290)):
        _dot(p, x, y, 38)


@art("smile")
def _(p):
    p.E(75, 75, 325, 325, wd=16)
    _dot(p, 155, 165, 15)
    _dot(p, 245, 165, 15)
    _arc(p, [130, 160, 270, 270], 20, 160, wd=16)


@art("link")
def _(p):
    p.R(55, 155, 215, 245, r=45, wd=22)
    p.R(185, 155, 345, 245, r=45, wd=22)
    p.L(165, 200, 235, 200, wd=22)


@art("xmark")
def _(p):
    p.L(115, 115, 285, 285, wd=34)
    p.L(285, 115, 115, 285, wd=34)


@art("plus")
def _(p):
    p.L(200, 95, 200, 305, wd=36)
    p.L(95, 200, 305, 200, wd=36)


@art("arrow_right")
def _(p):
    p.L(70, 200, 265, 200, wd=34)
    p.P((250, 130), (345, 200), (250, 270))


@art("refresh")
def _(p):
    _arc(p, [95, 95, 305, 305], -40, 250, wd=26)
    p.P((115, 85), (115, 165), (195, 125))


@art("mushroom")
def _(p):
    p.d.pieslice([70, 80, 330, 290], 180, 360, fill=p.w)
    p.R(160, 185, 240, 330, r=22, f=p.w, wd=1)
    for x, y, r in ((140, 150, 16), (210, 125, 20), (265, 165, 14)):
        _dot(p, x, y, r, p.c)


@art("neuron")
def _(p):
    for a in (200, 250, 300, 340, 20, 70, 140):
        c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
        p.L(200, 200, 200 + 120 * c, 200 + 120 * s, 200 + 150 * c + 10, 200 + 150 * s, wd=9)
    _dot(p, 200, 200, 44)
    _dot(p, 200, 200, 14, p.c)



BASE_SHAPES = ("tank", "tower", "pipe", "pump", "compressor", "valve", "filter", "exchanger", "flame", "cold", "gauge", "gear", "bolt", "drop", "chip", "lens", "antenna", "battery", "motor", "fan", "magnet", "wave", "heart", "shield", "grid", "recycle")
SHAPES = BASE_SHAPES + tuple(k for k in EXTRA if k not in BASE_SHAPES)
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


def upload_doc(chat, path, caption=""):
    with open(path, "rb") as f:
        tg("sendDocument", files={"document": f}, chat_id=chat, caption=caption[:1000])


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
                             "shape": shp if shp in SHAPES else "",
                             "color": str(p.get("color") or "#4fc3f7")}})
    if len(chs) < 4:
        raise RuntimeError("Outline too short / invalid")
    title = str(sc.get("title") or topic or "-")
    return {"title": title, "topic": str(sc.get("topic") or topic or title), "chapters": chs[:25]}


# Max spoken words per normal chapter (~140 words/min -> 65 words is about 28 seconds).
MAX_CH_WORDS = int(os.environ.get("MAX_CH_WORDS", "65"))
LONG_URL = os.environ.get("LONG_VIDEO_URL", "")

# Closing call-to-action added to the last chapter ("" disables it).
CTA_TEXT = "watch the full video linked under the channel name (Related video) to see the complete build"


OUTLINE_JSON = ('{"topic": str (short subject), "title": str, "chapters": [{"title": str (max 6 words), '
                '"brief": str, "part": {"label": str (max 3 words), '
                '"shape": "' + "|".join(SHAPES) + '", "color": "#RRGGBB"}}]}')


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
For each part choose the icon (shape) that best matches its real function, and do not repeat an icon.
TITLE RULES: the video "title" must create curiosity or show stakes (for example "X will not work without this
part" or "the one part that gives X its life"), never a flat "how is X made". Chapter titles are short
ACTION steps phrased as an instruction to the viewer who is building the device with us (for example "ركّب البطارية",
"وصّل الهوائي"), in {LANG}.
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
    if not last:
        words = min(words, MAX_CH_WORDS)
        goal += (" Cover ONE single idea only and keep it tight, no filler. The LAST sentence must be one short "
                 "open question (max 10 words) that makes the viewer curious about the next part, which is: "
                 f"{chs[i + 1]['title']}. Do not answer that question.")
    goal += (" BUILD-ALONG STYLE: talk to the viewer as if they are assembling the device right now with their own "
             "hands: use direct action verbs like 'ركّب', 'وصّل', 'حط', 'شغّل' and describe what changes the moment "
             "this part clicks into place.")
    if i == 0:
        goal += (" OPENING RULE: the very first sentence must be a hook that grabs attention within 3 seconds: "
                 "start with the surprising end result or a curiosity question. NEVER start with a greeting or "
                 "a welcome such as 'أهلا بكم' or 'welcome', and never announce what the video is about. "
                 "Go straight to the idea.")
    else:
        goal += " Do not greet or welcome the viewer; continue straight into the idea."
    if last and CTA_TEXT:
        goal += f" End the chapter with one short sentence calling the viewer to: {CTA_TEXT}"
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


PALETTE = ("#4f8fea", "#7cc142", "#e5533d", "#f2a93b", "#9b4dff", "#16b3a6", "#ec4899", "#8d6e63",
           "#3fb6e8", "#f26b38", "#6c7ae0", "#c0a020")
CAP_H = 120


def style_parts(parts):
    """Every part gets its own icon and colour (no repeats until the library runs out)."""
    used, out = set(), []
    for i, p in enumerate(parts):
        k = p.get("shape")
        if k not in SHAPES or k in used:
            k = next((x for x in SHAPES if x not in used), SHAPES[i % len(SHAPES)])
        used.add(k)
        out.append(dict(p, shape=k, color=PALETTE[i % len(PALETTE)]))
    return out


def icon(kind, col, size):
    """Coloured badge with a white symbol, drawn big then downscaled (smooth edges)."""
    S = 400
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = hexa(col, 255)
    w = (255, 255, 255, 255)
    d.ellipse([8, 8, S - 8, S - 8], fill=c, outline=w, width=10)

    def L(*p, wd=18): d.line(p, fill=w, width=wd, joint="curve")
    def R(*b, r=14, f=None): d.rounded_rectangle(b, r, fill=f, outline=w, width=16)
    def E(*b, f=None): d.ellipse(b, fill=f, outline=w, width=16)
    def P(*p): d.polygon(p, fill=w)

    if kind in EXTRA:
        EXTRA[kind](Pen(d, c, w))
    elif kind == "tank": R(115, 100, 285, 310, r=45); d.rectangle([132, 210, 268, 290], fill=w)
    elif kind == "tower":
        R(145, 70, 255, 330, r=50)
        for y in (145, 200, 255): L(145, y, 255, y)
    elif kind == "pipe": L(80, 150, 230, 150, 230, 310, wd=55); P((60, 115), (100, 115), (100, 185), (60, 185))
    elif kind == "pump": E(100, 110, 290, 300); P((165, 155), (165, 255), (250, 205)); L(195, 110, 320, 110, wd=30)
    elif kind == "compressor": d.polygon([(95, 90), (305, 145), (305, 255), (95, 310)], outline=w, width=18); L(150, 200, 250, 200)
    elif kind == "valve": P((80, 150), (200, 220), (80, 290)); P((320, 150), (200, 220), (320, 290)); L(200, 220, 200, 110); L(145, 110, 255, 110)
    elif kind == "filter": d.polygon([(85, 100), (315, 100), (225, 210), (225, 310), (175, 280), (175, 210)], outline=w, width=18)
    elif kind == "exchanger": E(85, 85, 315, 315); L(60, 200, 130, 200, 165, 140, 235, 260, 270, 200, 340, 200)
    elif kind == "flame": P((200, 70), (270, 180), (285, 260), (245, 320), (155, 320), (115, 260), (135, 175), (170, 210))
    elif kind == "cold":
        for a in range(0, 180, 60):
            x, y = math.cos(math.radians(a)) * 125, math.sin(math.radians(a)) * 125
            L(200 - x, 200 - y, 200 + x, 200 + y, wd=24)
        E(170, 170, 230, 230, f=w)
    elif kind == "gauge": d.arc([80, 100, 320, 340], 180, 360, fill=w, width=26); L(200, 220, 270, 150); E(175, 195, 225, 245, f=w); L(100, 260, 300, 260)
    elif kind == "gear":
        for a in range(0, 360, 45):
            x, y = math.cos(math.radians(a)), math.sin(math.radians(a))
            L(200 + 80 * x, 200 + 80 * y, 200 + 135 * x, 200 + 135 * y, wd=42)
        d.ellipse([105, 105, 295, 295], fill=w); d.ellipse([165, 165, 235, 235], fill=c)
    elif kind == "bolt": P((225, 55), (110, 225), (190, 225), (165, 345), (295, 165), (210, 165))
    elif kind == "drop": P((200, 60), (290, 225), (110, 225)); d.ellipse([105, 150, 295, 340], fill=w)
    elif kind == "chip":
        R(125, 125, 275, 275)
        for v in (160, 200, 240): L(v, 70, v, 125); L(v, 275, v, 330); L(70, v, 125, v); L(275, v, 330, v)
    elif kind == "lens": E(85, 85, 260, 260); L(240, 240, 320, 320, wd=36)
    elif kind == "antenna":
        L(200, 180, 150, 330); L(200, 180, 250, 330); E(180, 140, 220, 180, f=w)
        for r in (65, 110): d.arc([200 - r, 160 - r, 200 + r, 160 + r], 200, 340, fill=w, width=18)
    elif kind == "battery": R(90, 140, 290, 260); d.rectangle([290, 175, 320, 225], fill=w); d.rectangle([120, 170, 205, 230], fill=w)
    elif kind == "motor": R(90, 135, 265, 275); L(265, 205, 340, 205, wd=30); L(120, 320, 235, 320); L(145, 135, 145, 90, 215, 90, 215, 135)
    elif kind == "fan":
        for a in (0, 120, 240): d.pieslice([80, 80, 320, 320], a, a + 60, fill=w)
        d.ellipse([170, 170, 230, 230], fill=c, outline=w, width=12)
    elif kind == "magnet": d.arc([100, 100, 300, 300], 0, 180, fill=w, width=60); L(130, 200, 130, 90, wd=60); L(270, 200, 270, 90, wd=60)
    elif kind == "wave":
        for off in (-65, 0, 65): L(*[(x, 200 + off + 28 * math.sin(x / 25)) for x in range(80, 321, 8)])
    elif kind == "heart": d.ellipse([85, 105, 210, 230], fill=w); d.ellipse([190, 105, 315, 230], fill=w); P((95, 200), (305, 200), (200, 320))
    elif kind == "shield": d.polygon([(200, 65), (310, 110), (290, 240), (200, 335), (110, 240), (90, 110)], outline=w, width=18); L(150, 195, 190, 240, 260, 150)
    elif kind == "grid":
        for v in (100, 167, 233, 300): L(v, 100, v, 300); L(100, v, 300, v)
    else:  # recycle
        d.arc([95, 95, 305, 305], 20, 160, fill=w, width=30); d.arc([95, 95, 305, 305], 200, 340, fill=w, width=30)
        P((60, 215), (150, 215), (105, 160)); P((340, 185), (250, 185), (295, 240))
    out = im.resize((size, size), Image.LANCZOS)
    im.close()
    return out


def center_text(d, x, y, text, size, fill, maxw=W - 100):
    t = ar(text)
    while True:
        f = font(size)
        w = d.textlength(t, font=f, **TXT_KW)
        if w <= maxw or size <= 12:
            break
        size -= 2
    d.text((x - w / 2, y), t, font=f, fill=fill, **TXT_KW)


def paste(img, p, x, y, size, alpha=255):
    ic = icon(p["shape"], p["color"], size)
    if alpha < 255:
        ic.putalpha(ic.getchannel("A").point(lambda a: a * alpha // 255))
    img.alpha_composite(ic, (int(x - size / 2), int(y - size / 2)))
    ic.close()


def base_hud(title, ctitle, step, total):
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    h = ImageDraw.Draw(im)
    center_text(h, W / 2, 10, title, 30, (180, 220, 255, 255))
    h.rounded_rectangle([240, 62, 1040, 72], 5, fill=(255, 255, 255, 40))
    h.rounded_rectangle([1040 - 800 * step / total, 62, 1040, 72], 5, fill=(255, 196, 60, 255))  # fills right to left
    center_text(h, W / 2, 84, ctitle, 38, (255, 255, 255, 255))
    center_text(h, 1160, 44, f"الجزء {step} من {total}", 24, (255, 214, 90, 255), maxw=200)
    return im


# ---------------------------------------------------------------- backgrounds (a different pattern per chapter)
BG_STYLES = ("dots", "hex", "circuit", "stars", "bubbles", "rays", "blueprint", "waves")
BG_FORCE = os.environ.get("BG_STYLE", "auto").lower()   # auto = rotate by chapter, or force one style


def pick_bg_style(idx):
    if BG_FORCE in BG_STYLES:
        return BG_FORCE
    return "stars" if idx is None else BG_STYLES[idx % len(BG_STYLES)]


def bg_pattern(bg, style, rnd, ink):
    g = ImageDraw.Draw(bg)
    dim = tuple(int(a * .6 + b * .4) for a, b in zip(ink, (7, 12, 34)))
    if style == "hex":
        r = 48
        for col in range(-1, int(W / (1.5 * r)) + 2):
            for row in range(-1, int(H / (r * 1.732)) + 2):
                cx, cy = col * 1.5 * r, row * r * 1.732 + (r * .866 if col % 2 else 0)
                g.polygon([(cx + r * math.cos(math.radians(60 * k)), cy + r * math.sin(math.radians(60 * k)))
                           for k in range(6)], outline=dim)
    elif style == "circuit":
        for _ in range(30):
            x, y, horiz = rnd.randrange(0, W, 40), rnd.randrange(0, H, 40), rnd.random() < .5
            for _s in range(rnd.randint(2, 4)):
                ln = rnd.randrange(60, 260, 40) * rnd.choice((-1, 1))
                nx, ny = (x + ln, y) if horiz else (x, y + ln)
                nx, ny = max(0, min(W, nx)), max(0, min(H, ny))
                g.line([(x, y), (nx, ny)], fill=dim, width=3)
                g.ellipse([x - 4, y - 4, x + 4, y + 4], fill=ink)
                x, y, horiz = nx, ny, not horiz
            g.ellipse([x - 8, y - 8, x + 8, y + 8], outline=ink, width=3)
    elif style == "stars":
        for _ in range(170):
            x, y, b, r = rnd.randrange(W), rnd.randrange(H), rnd.randint(70, 170), rnd.choice((1, 1, 1, 2))
            g.ellipse([x - r, y - r, x + r, y + r], fill=(b, b + 10, min(255, b + 40)))
        for _ in range(14):
            x, y = rnd.randrange(W), rnd.randrange(H)
            g.line([(x - 8, y), (x + 8, y)], fill=(190, 205, 240), width=2)
            g.line([(x, y - 8), (x, y + 8)], fill=(190, 205, 240), width=2)
    elif style in ("bubbles", "rays"):
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        o = ImageDraw.Draw(ov)
        if style == "bubbles":
            for _ in range(28):
                r, x, y = rnd.randint(12, 70), rnd.randrange(W), rnd.randrange(H)
                o.ellipse([x - r, y - r, x + r, y + r], outline=tuple(ink) + (110,), width=2)
                o.arc([x - r + 6, y - r + 6, x + r - 6, y + r - 6], 200, 260, fill=(255, 255, 255, 70), width=3)
        else:
            ox, oy = W * .5, -80
            for _ in range(16):
                a1 = math.radians(rnd.uniform(35, 145))
                a2 = a1 + math.radians(rnd.uniform(1.5, 5))
                o.polygon([(ox, oy), (ox + 1600 * math.cos(a1), oy + 1600 * math.sin(a1)),
                           (ox + 1600 * math.cos(a2), oy + 1600 * math.sin(a2))], fill=tuple(ink) + (45,))
        bg.paste(ov, (0, 0), ov)
        ov.close()
    elif style == "blueprint":
        for x in range(0, W, 30):
            g.line([(x, 0), (x, H)], fill=ink if x % 150 == 0 else dim, width=1)
        for y in range(0, H, 30):
            g.line([(0, y), (W, y)], fill=ink if y % 150 == 0 else dim, width=1)
    elif style == "waves":
        for k in range(9):
            y0, ph = 40 + k * 85, rnd.uniform(0, 6)
            g.line([(x, y0 + 16 * math.sin(x / 95 + ph) + 8 * math.sin(x / 31 + ph)) for x in range(0, W + 1, 8)],
                   fill=dim, width=2)
    else:  # dots
        for gx in range(0, W, 60):
            for gy in range(0, H, 60):
                g.ellipse([gx - 1, gy - 1, gx + 1, gy + 1], fill=ink)


def make_bg(tint, style, seed):
    bg = Image.new("RGB", (W, H))
    g = ImageDraw.Draw(bg)
    for yy in range(H):
        k = yy / H * .22
        g.line([(0, yy), (W, yy)], fill=tuple(int(a * (1 - k) + b * k) for a, b in zip((7, 12, 34), tint)))
    ink = tuple(int(a * .8 + b * .2) for a, b in zip((60, 80, 120), tint[:3]))
    bg_pattern(bg, style, random.Random(seed), ink)
    return bg


def render(parts, idx, title, ctitle, step, total, d):
    """Writes bg.png plus either the focus view (stage.png, hero.png) or the recap frames (r0.png...)."""
    parts = style_parts(parts)
    n = len(parts)
    tint = hexa(parts[idx]["color"], 255) if idx is not None else (40, 70, 140, 255)
    bg = make_bg(tint, pick_bg_style(idx), zlib.crc32(f"{title}{idx}".encode()))
    bg.save(f"{d}/bg.png")
    bg.close()

    if idx is None:  # recap: the whole system, parts light up one after another
        cols = 4 if n <= 12 else 6
        rows = math.ceil(n / cols)
        dx, dy = 1180 / cols, 430 / rows
        size = int(min(110, dy - 34))
        pts = []
        for i in range(n):
            r, c = divmod(i, cols)
            c = c if r % 2 else cols - 1 - c  # snake, starting from the right
            pts.append((640 + (c - (cols - 1) / 2) * dx, 145 + r * dy + size / 2))
        for hl in range(n):
            im = base_hud(title, ctitle, step, total)
            dr = ImageDraw.Draw(im)
            if hl == n - 1:  # the device is complete: everything glows, "power on"
                gl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                gd = ImageDraw.Draw(gl)
                for i, p in enumerate(parts):
                    x, y = pts[i]
                    gd.ellipse([x - size * .8, y - size * .8, x + size * .8, y + size * .8], fill=hexa(p["color"], 170))
                im.alpha_composite(gl.filter(ImageFilter.GaussianBlur(26)))
                gl.close()
            for i in range(1, n):
                dr.line([pts[i - 1], pts[i]], fill=(200, 220, 255, 230 if i <= hl else 60), width=6)
            for i, p in enumerate(parts):
                x, y = pts[i]
                big = int(size * 1.2) if i == hl else size
                paste(im, p, x, y, big, 255 if i <= hl else 90)
                center_text(dr, x, y + size / 2 + 6, p.get("label", ""), 20,
                            (255, 220, 120, 255) if i == hl else (255, 255, 255, 220), maxw=dx - 12)
            im.save(f"{d}/r{hl}.png")
            im.close()
        return n

    st_ = base_hud(title, ctitle, step, total)
    s = ImageDraw.Draw(st_)
    if idx > 0:  # previous part on the right (Arabic reading order)
        s.line([(780, 300), (1030, 300)], fill=(200, 220, 255, 90), width=10)
        paste(st_, parts[idx - 1], 1090, 300, 130, 210)
        center_text(s, 1090, 375, parts[idx - 1].get("label", ""), 24, (200, 215, 240, 255), maxw=280)
    if idx < n - 1:  # teaser for the next part
        s.line([(250, 300), (500, 300)], fill=(200, 220, 255, 40), width=10)
        s.ellipse([130, 240, 250, 360], outline=(255, 255, 255, 90), width=4)
        center_text(s, 190, 265, "؟", 54, (255, 255, 255, 150))
    gap = min(96, 1180 / n)  # build board: ghost slots for the whole device, filled up to the current part
    xs = [640 + ((n - 1) / 2 - i) * gap for i in range(n)]
    s.line([(xs[n - 1], 540), (xs[0], 540)], fill=(200, 220, 255, 45), width=6)
    s.line([(xs[idx], 540), (xs[0], 540)], fill=(255, 214, 90, 200), width=6)
    for i in range(idx + 1, n):
        r_ = gap * .3
        s.ellipse([xs[i] - r_, 540 - r_, xs[i] + r_, 540 + r_], fill=(10, 16, 40, 255),
                  outline=(200, 220, 255, 110), width=3)
        center_text(s, xs[i], 540 - r_ * .9, "؟", int(gap * .38), (200, 220, 255, 110), maxw=gap)
    gl = Image.new("RGBA", (W, H), (0, 0, 0, 0))   # glow under the newest slot = "this one just clicked in"
    ImageDraw.Draw(gl).ellipse([xs[idx] - gap * .6, 540 - gap * .6, xs[idx] + gap * .6, 540 + gap * .6],
                               fill=hexa(parts[idx]["color"], 150))
    st_.alpha_composite(gl.filter(ImageFilter.GaussianBlur(14)))
    gl.close()
    for i in range(idx + 1):
        x = 640 + ((n - 1) / 2 - i) * gap
        paste(st_, parts[i], x, 540, int(gap * (.92 if i == idx else .7)), 255 if i == idx else 170)
    st_.save(f"{d}/stage.png")
    st_.close()

    ring = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    rc = hexa(parts[idx]["color"], 255)
    rd.ellipse([40, 40, 360, 360], outline=(255, 255, 255, 255), width=14)
    rd.ellipse([62, 62, 338, 338], outline=rc, width=10)
    for a_ in range(0, 360, 30):  # sparks
        cs, sn = math.cos(math.radians(a_)), math.sin(math.radians(a_))
        rd.line([200 + 150 * cs, 200 + 150 * sn, 200 + 196 * cs, 200 + 196 * sn], fill=(255, 226, 120, 255), width=10)
    ring.save(f"{d}/ring.png")
    ring.close()

    hero = Image.new("RGBA", (520, 390), (0, 0, 0, 0))
    gl = Image.new("RGBA", (520, 390), (0, 0, 0, 0))
    ImageDraw.Draw(gl).ellipse([120, 20, 400, 300], fill=hexa(parts[idx]["color"], 190))
    hero.alpha_composite(gl.filter(ImageFilter.GaussianBlur(35)))
    gl.close()
    paste(hero, parts[idx], 260, 160, 240)
    center_text(ImageDraw.Draw(hero), 260, 305, parts[idx].get("label", ""), 42, (255, 255, 255, 255), maxw=500)
    hero.save(f"{d}/hero.png")
    hero.close()
    dot = Image.new("RGBA", (22, 22), (0, 0, 0, 0))
    ImageDraw.Draw(dot).ellipse([0, 0, 21, 21], fill=(255, 214, 90, 255))
    dot.save(f"{d}/dot.png")
    dot.close()
    return 0


def render_hook(parts, idx, text, d):
    """First ~2 seconds: the finished system plus the hook line, so the viewer sees the payoff immediately."""
    parts = style_parts(parts)
    n = len(parts)
    im = Image.new("RGBA", (W, H), (6, 10, 28, 235))
    dr = ImageDraw.Draw(im)
    cols = min(n, 6)
    rows = math.ceil(n / cols)
    size = int(min(150, 760 / cols - 20, 330 / rows))
    gx = size + 28
    for k, p in enumerate(parts):
        r, c = divmod(k, cols)
        in_row = min(cols, n - r * cols)
        x = 640 + (c - (in_row - 1) / 2) * gx
        y = 235 + r * (size + 30)
        paste(im, p, x, y, size, 255 if k <= idx else 120)
    center_text(dr, W / 2, 470 + max(0, rows - 1) * 20, text, 62, (255, 214, 90, 255), maxw=1100)
    im.save(f"{d}/hook.png")
    im.close()


# ---------------------------------------------------------------- captions (synced with the voice)
def caption_chunks(vtt, narration, total):
    """[(start, end, text)] of ~7 words, timed from edge-tts subtitles (sentence or word level)."""
    cues = []
    if os.path.exists(vtt):
        with open(vtt, encoding="utf8") as f:
            for block in re.split(r"\n\s*\n", f.read().replace("\r", "")):
                m = re.search(r"(\d+):(\d+):(\d+)[.,](\d+) --> (\d+):(\d+):(\d+)[.,](\d+)[^\n]*\n(.+)", block, re.S)
                if m:
                    v = [int(x) for x in m.groups()[:8]]
                    a = v[0] * 3600 + v[1] * 60 + v[2] + v[3] / 1000
                    b = v[4] * 3600 + v[5] * 60 + v[6] + v[7] / 1000
                    cues.append((a, b, m.group(9)))
    if not cues:
        cues = [(0, total - 0.6, narration)]
    words = []
    for a, b, text in cues:
        ws = text.split()
        size = sum(len(x) + 1 for x in ws) or 1
        for x in ws:
            e = a + (b - a) * (len(x) + 1) / size
            words.append((a, e, x))
            a = e
    out, cur = [], []
    for i, wd in enumerate(words):
        cur.append(wd)
        if len(cur) >= 7 or (len(cur) >= 3 and wd[2][-1] in ".!?؟،؛,") or i == len(words) - 1:
            out.append((cur[0][0], cur[-1][1], " ".join(c[2] for c in cur)))
            cur = []
    return out


def concat_list(path, items):
    """Image slideshow for ffmpeg: one input, very little RAM."""
    with open(path, "w") as f:
        for name, sec in items:
            f.write(f"file '{name}'\nduration {sec:.3f}\n")
        f.write(f"file '{items[-1][0]}'\n")


def render_captions(chunks, total, d):
    items = []
    for i, (a, _, text) in enumerate([(0, 0, "")] + chunks):
        end = chunks[i][0] if i < len(chunks) else total  # stays until the next chunk
        start = 0 if i == 0 else a
        im = Image.new("RGBA", (W, CAP_H), (0, 0, 0, 165))
        if text:
            center_text(ImageDraw.Draw(im), W / 2, 32, text, 42, (255, 255, 255, 255), maxw=W - 80)
        im.save(f"{d}/c{i}.png")
        im.close()
        items.append((f"c{i}.png", max(end - start, 0.05)))
    concat_list(f"{d}/cap.txt", items)


# ---------------------------------------------------------------- temporary explainer cards
CARD_Y, CARD_H = 135, 450


def make_beats(ch):
    """Ask Gemini what to SHOW while each idea of the narration is being said."""
    try:
        res = gemini(f"""Voice-over of one chapter of an explainer video:
{ch["narration"]}
Design 4 or 5 short visual cards that appear while it is spoken, each explaining ONE idea of it visually.
Card text language: {LANG}. Keep every text very short (max 4 words). Use a different kind for each card when possible.
kind: "flow" (items = 2-4 stages in order), "compare" (items = 2 names, values = 2 numbers),
"stat" (items = [the number with its unit]; only a number that is in the voice-over),
"squeeze" (particles get pushed together: compression, collecting), "spread" (particles move apart or heat up),
"points" (items = 2-3 key points),
"cycle" (items = 3-5 stages that repeat in a loop, e.g. a refrigeration or water cycle),
"pie" (items = 2-4 parts of a whole, values = their shares),
"bars" (items = 3-5 names, values = their numbers),
"meter" (items = [label such as "85%"], values = [a number 0-100]: efficiency, level, speed),
"thermo" (items = [label] or [label, short note], values = [level 0-100]: temperature, heat),
"orbit" (items = [label]: things circling a centre such as electrons or planets),
"wave" (items = [name] or [slow name, fast name]: sound, light, signals, vibration),
"layers" (items = 3-4 layers from top to bottom: structure, stack, levels).
"timeline" (items = 3-5 events or steps in time order),
"pyramid" (items = 3-4 levels, the base first),
"funnel" (items = 3-4 stages narrowing from input to result),
"network" (items = 3-5: the centre first, then what connects to it),
"matrix" (items = exactly 4 categories),
"rings" (items = 3-4 layers from the outer shell to the core).
Vary the layouts: avoid plain "points" when another kind fits.
Use numbers only when they make sense for the voice-over.
"quote" = the first 3 words, copied exactly from the voice-over, where the card should appear.
Return ONLY JSON: {{"cards": [{{"quote": str, "kind": str, "title": str, "items": [str], "values": [number]}}]}}""", temp=0.6)
        if isinstance(res, list):
            res = res[0] if res and "cards" in res[0] else {"cards": res}
        return [c for c in res["cards"] if isinstance(c, dict)][:5]
    except Exception:
        traceback.print_exc()
        return []


# ---------------------------------------------------------------- extra explainer-card kinds
# Each one returns False when the data is not enough, and the card then falls back to the plain "points" list.
SEG = [None, (255, 214, 90, 255), (130, 150, 190, 255), (120, 220, 160, 255), (240, 120, 150, 255)]
INK = (12, 20, 48, 255)
WHITE = (255, 255, 255, 255)


def beat_nums(beat):
    out = []
    for x in (beat.get("values") or []):
        try:
            out.append(abs(float(x)))
        except (TypeError, ValueError):
            pass
    return out


def frac_of(v):
    return min(v if v <= 1 else (v / 100 if v <= 100 else 1.0), 1.0)


def card_cycle(d, items, vals, p, c):
    n = min(len(items), 5)
    if n < 3:
        return False
    cx, cy, R = W / 2, 262, 105
    step = 360 / n
    ang = [-90 + i * step for i in range(n)]
    pos = [(cx + R * math.cos(math.radians(a)), cy + R * math.sin(math.radians(a))) for a in ang]
    shown = min(n, int(p * n) + 1)
    for i in range(n):  # arrows: node i -> node i+1 (the closing arrow appears at the very end)
        if i + 1 < shown or (i == n - 1 and p > .98):
            a0, a1 = ang[i] + 20, ang[i] + step - 20
            d.arc([cx - R, cy - R, cx + R, cy + R], a0, a1, fill=WHITE, width=6)
            e = math.radians(a1)
            tx, ty = cx + R * math.cos(e), cy + R * math.sin(e)
            t, r = (-math.sin(e), math.cos(e)), (math.cos(e), math.sin(e))
            d.polygon([(tx + t[0] * 14, ty + t[1] * 14),
                       (tx - t[0] * 4 + r[0] * 11, ty - t[1] * 4 + r[1] * 11),
                       (tx - t[0] * 4 - r[0] * 11, ty - t[1] * 4 - r[1] * 11)], fill=WHITE)
    for i in range(shown):
        x, y = pos[i]
        d.ellipse([x - 34, y - 34, x + 34, y + 34], fill=c, outline=WHITE, width=4)
        center_text(d, x, y - 24, str(i + 1), 36, WHITE)
        t = items[i]
        w = min(d.textlength(ar(t), font=font(32), **TXT_KW), 330)
        side = 1 if x >= cx - 5 else -1
        center_text(d, x + side * (52 + w / 2), y - 20, t, 32, WHITE, maxw=330)
    return True


def card_pie(d, items, vals, p, c):
    n = min(len(items), len(vals), 4)
    if n < 2:
        return False
    v = vals[:n]
    tot = sum(v) or 1
    cx, cy, r = 850, 268, 142
    box = [cx - r, cy - r, cx + r, cy + r]
    cum = 0.0
    for i in range(n):
        sweep = 360 * v[i] / tot
        a0, a1 = -90 + cum, -90 + min(cum + sweep, 360 * p)
        col = c if i == 0 else SEG[i]
        if a1 > a0 + .1:
            d.pieslice(box, a0, a1, fill=col, outline=INK, width=4)
        if p > .9 and sweep > 25:
            m = math.radians(-90 + cum + sweep / 2)
            center_text(d, cx + .62 * r * math.cos(m), cy + .62 * r * math.sin(m) - 16,
                        f"{v[i] / tot * 100:.0f}%", 30, WHITE if i == 0 else INK, maxw=90)
        cum += sweep
        y = 150 + i * 66
        d.rounded_rectangle([560, y, 596, y + 36], 8, fill=col)
        center_text(d, 360, y - 2, items[i], 34, WHITE, maxw=380)
    return True


def card_bars(d, items, vals, p, c):
    n = min(len(items), len(vals), 5)
    if n < 3:
        return False
    v = vals[:n]
    mx = max(v) or 1
    step = min(200, 900 / n)
    d.line([(150, 347), (1130, 347)], fill=(255, 255, 255, 90), width=3)
    for i in range(n):
        x = W / 2 + ((n - 1) / 2 - i) * step
        h = max(205 * v[i] / mx * p, 6)
        d.rounded_rectangle([x - 48, 345 - h, x + 48, 345], 12, fill=SEG[1] if v[i] == mx else c)
        center_text(d, x, 345 - h - 40, f"{v[i]:g}", 30, WHITE, maxw=150)
        center_text(d, x, 356, items[i], 30, WHITE, maxw=step - 12)
    return True


def card_meter(d, items, vals, p, c):
    if not vals:
        return False
    fr = frac_of(vals[0])
    cx, cy, R = W / 2, 335, 175
    for a0, col in ((180, SEG[3]), (240, SEG[1]), (300, (230, 90, 80, 255))):
        d.arc([cx - R, cy - R, cx + R, cy + R], a0, a0 + 60, fill=col, width=34)
    ang = math.radians(180 + 180 * fr * p)
    d.line([(cx, cy), (cx + 150 * math.cos(ang), cy + 150 * math.sin(ang))], fill=WHITE, width=10)
    d.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], fill=WHITE)
    center_text(d, cx, 360, items[0] if items else f"{vals[0]:g}", 44, WHITE, maxw=700)
    return True


def card_thermo(d, items, vals, p, c):
    if not vals:
        return False
    fr = frac_of(vals[0]) * p
    x = 430
    d.rounded_rectangle([x - 30, 105, x + 30, 345], 30, fill=WHITE)
    d.ellipse([x - 55, 290, x + 55, 400], fill=WHITE)
    d.rounded_rectangle([x - 24, 111, x + 24, 345], 24, fill=INK)
    d.ellipse([x - 49, 296, x + 49, 394], fill=INK)
    col = tuple(int(c[k] * (1 - fr) + (235, 80, 60)[k] * fr) for k in range(3)) + (255,)
    d.ellipse([x - 38, 305, x + 38, 383], fill=col)
    d.rectangle([x - 13, 335 - 215 * fr, x + 13, 345], fill=col)
    for k in range(6):
        y = 335 - 43 * k
        d.line([(x + 40, y), (x + (70 if k % 2 == 0 else 58), y)], fill=WHITE, width=4)
    center_text(d, 800, 175, items[0] if items else f"{vals[0]:g}", 70, WHITE, maxw=500)
    if len(items) > 1:
        center_text(d, 800, 270, items[1], 34, (200, 215, 240, 255), maxw=500)
    return True


def card_orbit(d, items, vals, p, c):
    cx, cy = W / 2, 245
    for k, deg in enumerate((0, 60, 120)):
        a = math.radians(deg)
        pts = []
        for i in range(73):
            t = math.radians(i * 5)
            x, y = 160 * math.cos(t), 55 * math.sin(t)
            pts.append((cx + x * math.cos(a) - y * math.sin(a), cy + x * math.sin(a) + y * math.cos(a)))
        d.line(pts, fill=(255, 255, 255, 120), width=4, joint="curve")
        t = p * math.pi * 4 + k * 2.1
        x, y = 160 * math.cos(t), 55 * math.sin(t)
        ex, ey = cx + x * math.cos(a) - y * math.sin(a), cy + x * math.sin(a) + y * math.cos(a)
        d.ellipse([ex - 13, ey - 13, ex + 13, ey + 13], fill=SEG[1], outline=WHITE, width=2)
    d.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=c, outline=WHITE, width=4)
    if items:
        center_text(d, cx, 396, items[0], 30, WHITE, maxw=800)
    return True


def card_wave(d, items, vals, p, c):
    two = len(items) >= 2
    rows = ([(items[0], 195, 45, 2, c), (items[1], 335, 45, 6, SEG[1])] if two
            else [(items[0] if items else "", 270, 85, 3, c)])
    for label, cy, A, f, col in rows:
        n = max(2, int(940 * p / 6))
        d.line([(170 + 6 * i, cy - A * math.sin(2 * math.pi * f * 6 * i / 940)) for i in range(n + 1)],
               fill=col, width=8, joint="curve")
        if label:
            center_text(d, W / 2, cy - A - 42 if two else cy + A + 12, label, 30, WHITE, maxw=800)
    return True


def card_layers(d, items, vals, p, c):
    n = min(len(items), 4)
    if n < 3:
        return False
    for i in range(n):
        if p * n < i:
            break
        k = min(1.0, (p * n - i) * 2)
        w_ = 400 + i * (440 / (n - 1))
        y, shade = 100 + i * 84, 1 - .16 * i
        col = tuple(int(c[j] * shade + 12 * (1 - shade)) for j in range(3)) + (255,)
        off = (1 - k) * 120
        d.rounded_rectangle([W / 2 - w_ / 2 + off, y, W / 2 + w_ / 2 + off, y + 72], 16, fill=col, outline=WHITE, width=3)
        center_text(d, W / 2 + off, y + 16, items[i], 34, WHITE, maxw=w_ - 40)
    return True


# ---- more layouts: timeline, pyramid, funnel, network, matrix, rings
def _shown(n, p):
    return min(n, int(p * n) + 1)


def card_timeline(d, items, vals, p, c):
    n = len(items)
    if n < 3:
        return False
    step = 820 / (n - 1)
    d.line([(230, 260), (1050, 260)], fill=(130, 150, 190, 255), width=6)
    for i in range(_shown(n, p)):
        x, up = 1050 - i * step, i % 2 == 0          # right to left, labels zigzag
        ty = 140 if up else 340
        d.line([(x, 260), (x, ty + (50 if up else 0))], fill=WHITE, width=3)
        d.ellipse([x - 24, 236, x + 24, 284], fill=c, outline=WHITE, width=4)
        center_text(d, x, ty, items[i], 30, WHITE, maxw=min(step * 1.6, 220))
    return True


def card_pyramid(d, items, vals, p, c):
    n = min(len(items), 4)
    if n < 3:
        return False
    h = 320 / n
    for i in range(_shown(n, p)):                    # built from the base (first item) upwards
        lv = n - 1 - i
        y0, y1 = 100 + lv * h, 100 + (lv + 1) * h - 6
        w0, w1 = 250 + lv * (600 / n), 250 + (lv + 1) * (600 / n)
        col = tuple(int(c[j] * (.55 + .45 * i / n)) for j in range(3)) + (255,)
        d.polygon([(640 - w0 / 2, y0), (640 + w0 / 2, y0), (640 + w1 / 2, y1), (640 - w1 / 2, y1)],
                  fill=col, outline=WHITE)
        center_text(d, 640, y0 + h / 2 - 24, items[i], 30, WHITE, maxw=w0 - 20)
    return True


def card_funnel(d, items, vals, p, c):
    n = min(len(items), 4)
    if n < 3:
        return False
    h = 310 / n
    for i in range(_shown(n, p)):                    # wide input on top, narrow result at the bottom
        y0, y1 = 100 + i * h, 100 + (i + 1) * h - 8
        w0, w1 = 900 - i * (600 / n), 900 - (i + 1) * (600 / n)
        d.polygon([(640 - w0 / 2, y0), (640 + w0 / 2, y0), (640 + w1 / 2, y1), (640 - w1 / 2, y1)],
                  fill=c if i == n - 1 else (50, 70, 120, 255), outline=WHITE)
        center_text(d, 640, y0 + h / 2 - 25, items[i], 30, WHITE, maxw=w1 - 20)
    return True


def card_network(d, items, vals, p, c):
    if len(items) < 3:
        return False
    spots = ((910, 150), (370, 150), (910, 360), (370, 360))
    leaves = items[1:5]                              # first item = centre hub
    for i in range(_shown(len(leaves), p)):
        x, y = spots[i]
        d.line([(640, 255), (x, y)], fill=WHITE, width=5)
        d.rounded_rectangle([x - 150, y - 38, x + 150, y + 38], 38, fill=(40, 60, 110, 255), outline=c, width=5)
        center_text(d, x, y - 25, leaves[i], 32, WHITE, maxw=270)
    d.ellipse([540, 155, 740, 355], fill=c, outline=WHITE, width=6)
    center_text(d, 640, 228, items[0], 36, WHITE, maxw=180)
    return True


def card_matrix(d, items, vals, p, c):
    if len(items) < 4:
        return False
    for i in range(_shown(4, p)):
        r, k = divmod(i, 2)
        x, y = 650 - k * 430, 100 + r * 165          # right to left
        d.rounded_rectangle([x, y, x + 410, y + 150], 22, fill=c if i in (0, 3) else (50, 70, 120, 255),
                            outline=WHITE, width=3)
        center_text(d, x + 205, y + 50, items[i], 36, WHITE, maxw=370)
    return True


def card_rings(d, items, vals, p, c):
    n = min(len(items), 4)
    if n < 3:
        return False
    cx, cy = 450, 265
    for i in range(_shown(n, p)):                    # cut-away view: outer shell first, core last
        r = 165 - i * (130 / (n - 1))
        col = tuple(int(c[j] * (.35 + .65 * i / (n - 1))) for j in range(3)) + (255,)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col, outline=WHITE, width=3)
        ly = 125 + i * 85
        d.line([(cx, cy - r + 14), (690, ly + 22)], fill=(255, 214, 90, 255), width=3)
        center_text(d, 880, ly, items[i], 34, WHITE, maxw=360)
    return True


CARD_ART = {"timeline": card_timeline, "pyramid": card_pyramid, "funnel": card_funnel,
            "network": card_network, "matrix": card_matrix, "rings": card_rings,
            "cycle": card_cycle, "pie": card_pie, "bars": card_bars, "meter": card_meter,
            "thermo": card_thermo, "orbit": card_orbit, "wave": card_wave, "layers": card_layers}


def draw_card(beat, p, col):
    """Card frame drawn over a fully opaque panel, so nothing behind it shows through."""
    raw = _draw_card_raw(beat, p, col)
    back = Image.new("RGBA", raw.size, (0, 0, 0, 0))
    ImageDraw.Draw(back).rounded_rectangle([110, 8, W - 110, CARD_H - 8], 30, fill=(12, 20, 48, 255))
    back.alpha_composite(raw)
    return back


def _draw_card_raw(beat, p, col):
    """One frame of a card; p goes 0 -> 1 while the idea builds up."""
    im = Image.new("RGBA", (W, CARD_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c, white = hexa(col, 255), (255, 255, 255, 255)
    d.rounded_rectangle([110, 8, W - 110, CARD_H - 8], 30, fill=(12, 20, 48, 255), outline=c, width=5)
    center_text(d, W / 2, 26, str(beat.get("title") or ""), 40, (255, 214, 90, 255), maxw=1000)
    kind = beat.get("kind")
    items = [str(x) for x in (beat.get("items") or []) if str(x).strip()][:5]
    if kind == "flow" and len(items) >= 2:
        step = 1000 / len(items)
        for i, t in enumerate(items):
            if p * len(items) < i:
                break
            x = W / 2 + ((len(items) - 1) / 2 - i) * step  # right to left
            d.ellipse([x - 70, 150, x + 70, 290], fill=c, outline=white, width=5)
            center_text(d, x, 188, str(i + 1), 54, white)
            center_text(d, x, 315, t, 34, white, maxw=step - 20)
            if i:
                a = x + step - 82
                d.line([(a, 220), (x + 100, 220)], fill=white, width=8)
                d.polygon([(x + 80, 220), (x + 108, 204), (x + 108, 236)], fill=white)
    elif kind == "compare" and len(items) >= 2:
        try:
            v = [abs(float(x)) for x in beat["values"][:2]]
            assert len(v) == 2 and max(v) > 0
        except Exception:
            v = [1, 2]
        for i in range(2):
            x = 820 - i * 360
            h = max(230 * v[i] / max(v) * p, 8)
            d.rounded_rectangle([x - 80, 350 - h, x + 80, 350], 12, fill=c if i else (130, 150, 190, 255))
            center_text(d, x, 368, items[i], 34, white, maxw=320)
    elif kind == "stat" and items:
        center_text(d, W / 2, 140, items[0], int(40 + 90 * p), white, maxw=900)
        d.arc([W / 2 - 220, 300, W / 2 + 220, 380], 0, int(360 * p), fill=c, width=14)
    elif kind in ("squeeze", "spread"):
        q = p if kind == "squeeze" else 1 - p
        half_w, half_h = 450 - 310 * q, 150 - 60 * q
        d.rounded_rectangle([W / 2 - half_w, 250 - half_h, W / 2 + half_w, 250 + half_h], 24, outline=white, width=6)
        for i in range(48):
            x = W / 2 + ((i % 12) - 5.5) / 6 * (half_w - 14)
            y = 250 + ((i // 12) - 1.5) / 2 * (half_h - 14) + (8 if i % 2 else -8)
            d.ellipse([x - 11, y - 11, x + 11, y + 11], fill=c if i % 3 else (255, 214, 90, 255))
        if items:
            center_text(d, W / 2, 405, items[0], 30, white, maxw=900)
    elif kind in CARD_ART and CARD_ART[kind](d, items, beat_nums(beat), p, c):
        pass
    else:
        for i, t in enumerate(items[:3]):
            if p * len(items[:3]) < i:
                break
            y = 120 + i * 100
            d.rounded_rectangle([240, y, 1040, y + 78], 18, fill=(255, 255, 255, 30))
            d.ellipse([975, y + 17, 1019, y + 61], fill=c)
            center_text(d, 610, y + 14, t, 38, white, maxw=680)
    return im


def render_cards(beats, narration, chunks, col, total, d):
    """Timeline of transparent frames and card frames -> cards.txt"""
    Image.new("RGBA", (W, CARD_H), (0, 0, 0, 0)).save(f"{d}/k_blank.png")
    starts = []
    for j, b in enumerate(beats):
        even = 2.0 + j * max(total - 3, 1) / len(beats)
        at = narration.find(str(b.get("quote") or "").strip()) if b.get("quote") else -1
        if at >= 0:  # time of the quoted words, taken from the voice timing
            words = len(narration[:at].split())
            for a, e, text in chunks:
                n = len(text.split())
                if words < n:
                    even = a + (e - a) * words / n
                    break
                words -= n
        starts.append((even, j))
    starts.sort()
    items, now, k = [], 0.0, 0
    for m, (at, j) in enumerate(starts):
        at = max(at, now + 0.8, 2.0)  # the main view is visible between cards
        end = min(starts[m + 1][0] - 0.8 if m + 1 < len(starts) else total - 0.8, at + 6)
        end = max(end, at + 2.5)
        if at + 2 > total:
            break
        items.append(("k_blank.png", at - now))
        frames = 12
        for f in range(frames):
            p = (f + 1) / frames
            im = draw_card(beats[j], p, col)
            if f < 4:  # pop-in
                z = .7 + .075 * (f + 1)
                small = im.resize((int(W * z), int(CARD_H * z)), Image.BILINEAR)
                im = Image.new("RGBA", (W, CARD_H), (0, 0, 0, 0))
                im.paste(small, ((W - small.width) // 2, (CARD_H - small.height) // 2))
            im.save(f"{d}/k{k}.png")
            im.close()
            items.append((f"k{k}.png", end - at - 1.1 if f == frames - 1 else 0.1))
            k += 1
        now = end
    items.append(("k_blank.png", max(total - now, 0.1)))
    concat_list(f"{d}/cards.txt", items)


# ---------------------------------------------------------------- ffmpeg
def dur(p):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", p]).decode().strip())


HERO_T0 = 1.9          # the new part enters right after the 2-second hook screen
ENTRANCES = 6          # slide-left, slide-right, drop, rise, zoom-pop, spin-in


def make_fc(ow, oh, fps, recap, style=0):
    """Filter graph at output size. Inputs: 0 bg, 1 stage, 2 captions, 3 hero, 4 dot, 5 cards, 6 hook, 7 ring."""
    k = ow / W
    bw, bh = int(ow * 1.1) // 2 * 2, int(oh * 1.1) // 2 * 2
    fc = (f"[0:v]scale={bw}:{bh},crop={ow}:{oh}:'{(bw - ow) / 2:.1f}+sin(t*0.5)*{(bw - ow) / 2 * .8:.1f}'"
          f":'{(bh - oh) / 2:.1f}+cos(t*0.4)*{(bh - oh) / 2 * .8:.1f}'[bg];"
          f"[1:v]fps={fps},scale={ow}:{oh},format=rgba[stage];"
          f"[2:v]fps={fps},scale={ow}:-2,format=rgba[cap];"
          f"[bg][stage]overlay=0:0[a];")
    last = "a"
    if not recap:
        t0 = HERO_T0
        u = f"max(0,t-{t0})"
        e = f"pow(max(0,1-({u})/0.8),3)"              # 1 -> 0 (ease-out) over 0.8s after the hook
        fl = f"sin(t*2)*{7 * k:.1f}"                  # gentle float
        chain = f"scale={int(520 * k)}:-2,format=rgba,fade=t=in:st={t0}:d=0.5:alpha=1"
        cx, cy = f"{640 * k:.1f}", f"{335 * k:.1f}"   # centre of the hero picture when it has landed
        st_ = style % ENTRANCES
        if st_ == 0:
            hx, hy = f"{380 * k:.1f}-{420 * k:.1f}*{e}", f"{140 * k:.1f}+{fl}"
        elif st_ == 1:
            hx, hy = f"{380 * k:.1f}+{420 * k:.1f}*{e}", f"{140 * k:.1f}+{fl}"
        elif st_ == 2:
            hx, hy = f"{380 * k:.1f}", f"{140 * k:.1f}-{330 * k:.1f}*{e}+{fl}"
        elif st_ == 3:
            hx, hy = f"{380 * k:.1f}", f"{140 * k:.1f}+{330 * k:.1f}*{e}+{fl}"
        elif st_ == 4:   # zoom-pop with a small overshoot
            a_ = f"min(1,({u})/0.7)"
            sc = f"(sin({a_}*1.5708)+0.15*sin({a_}*3.1416))"
            chain += (f",scale=w='2*trunc(max(2,{520 * k:.1f}*{sc})/2)':h='2*trunc(max(2,{390 * k:.1f}*{sc})/2)'"
                      f":eval=frame")
            hx, hy = f"{cx}-overlay_w/2", f"{cy}-overlay_h/2+{fl}"
        else:            # spin-in
            chain += (f",rotate=a='(1-min(1,({u})/0.8))*6.2832':ow='2*trunc(hypot(iw,ih)/2)':oh='2*trunc(hypot(iw,ih)/2)'"
                      f":c=none")
            hx, hy = f"{cx}-overlay_w/2", f"{cy}-overlay_h/2+{fl}"
        dw = max(int(22 * k), 4)
        fc += (f"[3:v]{chain}[hero];"
               f"[4:v]scale={dw}:{dw},format=rgba,split=3[d0][d1][d2];")
        for j in range(3):  # energy dots flowing from the previous part into the new one
            fc += (f"[{last}][d{j}]overlay=x='{1020 * k:.1f}-mod(t*{150 * k:.1f}+{j * 80 * k:.1f},{240 * k:.1f})'"
                   f":y={300 * k - dw / 2:.1f}:enable='gt(t,{t0 + 0.6})'[f{j}];")
            last = f"f{j}"
        fc += f"[{last}][hero]overlay=x='{hx}':y='{hy}'[h0];"
        # "snap" shockwave where the part lands
        tl = t0 + 0.75
        fc += (f"[7:v]format=rgba,fade=t=out:st={tl + 0.15:.2f}:d=0.5:alpha=1,"
               f"scale=w='2*trunc(({60 * k:.1f}+{420 * k:.1f}*min(1,max(0,t-{tl})/0.7))/2)':h=ow:eval=frame[ring];"
               f"[h0][ring]overlay=x='{640 * k:.1f}-overlay_w/2':y='{300 * k:.1f}-overlay_h/2'"
               f":enable='between(t,{tl},{tl + 0.7})'[h];")
        fc += f"[6:v]scale={ow}:{oh},format=rgba,fade=t=out:st=1.7:d=0.4:alpha=1[hk];"
        # temporary explainer cards on top of the stage
        fc += f"[5:v]fps={fps},scale={ow}:-2,format=rgba[card];[h][card]overlay=0:{CARD_Y * k:.1f}[m0];"
        fc += "[m0][hk]overlay=0:0:enable='lt(t,2.1)'[m];"
        last = "m"
    return fc + f"[{last}][cap]overlay=0:main_h-overlay_h,format=yuv420p[v]"


def tts(txt, mp3, vtt):
    for _ in range(3):
        try:
            subprocess.run([sys.executable, "-m", "edge_tts", "--voice", VOICE, "--file", txt,
                            "--write-media", mp3, "--write-subtitles", vtt], check=True, timeout=300)
            if os.path.exists(mp3) and os.path.getsize(mp3) > 0:
                return
        except Exception:
            time.sleep(3)
    raise RuntimeError("edge-tts failed")


def shrink_inputs(d, ow, oh):
    """ffmpeg RAM fix: write copies of the scene images already at OUTPUT size.
    Before, ffmpeg decoded/buffered 1280x720 RGBA frames for 8 inputs (~200 MB no matter how small the
    output was, so the 'lower quality' retries died too). With small inputs the peak is about half."""
    k = ow / W
    sd = f"{d}/s{ow}"
    shutil.rmtree(sd, ignore_errors=True)
    os.makedirs(sd)
    for f in os.listdir(d):
        if f in ("cap.txt", "rec.txt", "cards.txt"):
            shutil.copy(f"{d}/{f}", f"{sd}/{f}")
        elif f.endswith(".png") and f not in ("hero.png", "dot.png", "ring.png"):
            with Image.open(f"{d}/{f}") as im:
                if f == "bg.png":   # same size make_fc scales the background to
                    size = (int(ow * 1.1) // 2 * 2, int(oh * 1.1) // 2 * 2)
                else:
                    size = (max(2, round(im.width * k)), max(2, round(im.height * k)))
                im.resize(size, Image.LANCZOS).save(f"{sd}/{f}")
    return sd


def make_scene(ch, parts, idx, title, i, total, d, out):
    txt, mp3, vtt = f"{d}/t.txt", f"{d}/a.mp3", f"{d}/a.vtt"
    with open(txt, "w", encoding="utf8") as f:
        f.write(ch["narration"])
    if os.path.exists(vtt):
        os.remove(vtt)
    tts(txt, mp3, vtt)
    t = dur(mp3) + 0.6
    nr = render(parts, idx, title, ch["title"], i + 1, total, d)
    recap = idx is None
    chunks = caption_chunks(vtt, ch["narration"], t)
    render_captions(chunks, t, d)
    if not recap:
        if not ch.get("beats"):
            ch["beats"] = make_beats(ch)
        col = style_parts(parts)[idx]["color"]
        render_cards(ch["beats"], ch["narration"], chunks, col, t, d)
        render_hook(parts, idx, title if i == 0 else ch["title"], d)
    if recap:
        concat_list(f"{d}/rec.txt", [(f"r{j}.png", t / nr) for j in range(nr)])
    # try the configured size first; if the OS kills ffmpeg (out of memory, SIGKILL) retry smaller
    attempts = [(OUT_W, OUT_H, FPS), (640, 360, 10), (480, 270, 8), (384, 216, 6)]
    for n, (ow, oh, fps) in enumerate(attempts):
        gc.collect()
        sd = shrink_inputs(d, ow, oh)
        loop = ["-loop", "1", "-framerate", str(fps), "-t", f"{t:.2f}", "-i"]
        slides = ["-f", "concat", "-safe", "0", "-i"]
        cmd = ["ffmpeg", "-y", "-v", "error", "-filter_threads", "1", *loop, f"{sd}/bg.png"]
        cmd += [*slides, f"{sd}/rec.txt"] if recap else [*loop, f"{sd}/stage.png"]
        cmd += [*slides, f"{sd}/cap.txt"]
        if not recap:
            cmd += [*loop, f"{d}/hero.png", *loop, f"{d}/dot.png", *slides, f"{sd}/cards.txt", *loop, f"{sd}/hook.png", *loop, f"{d}/ring.png"]
        audio = 3 if recap else 8
        cmd += ["-i", mp3, "-filter_complex_threads", "1", "-filter_complex", make_fc(ow, oh, fps, recap, (zlib.crc32(title.encode()) + i) % ENTRANCES),
                "-map", "[v]", "-map", f"{audio}:a", "-af", "apad", "-r", str(fps),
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
        finally:
            shutil.rmtree(sd, ignore_errors=True)
    for f in os.listdir(d):  # temporary scene files
        if re.fullmatch(r"(t\.txt|a\.mp3|a\.vtt|cap\.txt|rec\.txt|cards\.txt|(bg|stage|hero|dot|hook|ring|k_blank|[crk]\d+)\.png)", f):
            os.remove(f"{d}/{f}")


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


# ---------------------------------------------------------------- teaser Short (vertical hook for the full episode)
TW, TH = 720, 1280
TEASER_CTA = os.environ.get("TEASER_CTA", "الإجابة كاملة في الحلقة، اضغط على الفيديو المرتبط تحت.")
teaser_lock = threading.Lock()


def wrap_text(d, y, text, size, fill, maxw=600, gap=1.45):
    lines, cur = [], ""
    for w_ in text.split():
        t = (cur + " " + w_).strip()
        if cur and d.textlength(ar(t), font=font(size), **TXT_KW) > maxw:
            lines.append(cur)
            cur = w_
        else:
            cur = t
    lines.append(cur)
    for k, line in enumerate(lines):
        center_text(d, TW / 2, y + k * int(size * gap), line, size, fill, maxw=maxw)


def teaser_script(topic, title, chs):
    plan = "; ".join(f"{c['title']}: {c['brief']}" for c in chs[:-1])
    for _ in range(3):
        res = gemini(f"""Write a YouTube Shorts TEASER for a long episode titled "{title}" about {topic}.
Language: {LANG}. Its only job is to make the viewer want the full episode.
Episode content: {plan}
narration: 45-65 words, spoken style. First sentence: a shocking or curious hook under 10 words, no greeting.
Then raise the stakes with 2 short intriguing clues, and end with an open question. NEVER reveal the answer
or explain the full build. Stay factual, no false claims. Do not add a call to action.
headline: max 5 words shown big on screen, creates curiosity.
Return ONLY JSON: {{"headline": str, "narration": str}}""")
        if isinstance(res, list) and res:
            res = res[0]
        if isinstance(res, dict) and len(str(res.get("narration", "")).split()) >= 20:
            return str(res.get("headline") or title), str(res["narration"]).strip()
    raise RuntimeError("teaser script too short")


def teaser_frame(path, bg, parts, shown, headline, text, cta):
    im = bg.copy()
    d = ImageDraw.Draw(im)
    wrap_text(d, 130, headline, 62, (255, 214, 90, 255))
    if cta:
        wrap_text(d, 500, "الحلقة كاملة على القناة", 68, (255, 255, 255, 255))
        wrap_text(d, 780, "اضغط على الفيديو المرتبط تحت", 44, (255, 214, 90, 255))
    else:
        p = parts[shown % len(parts)]
        paste(im, p, TW / 2, 570, 340)
        center_text(d, TW / 2, 760, p.get("label", ""), 40, (200, 220, 255, 255), maxw=600)
        d.rounded_rectangle([40, 845, 680, 1045], 24, fill=(0, 0, 0, 190))
        wrap_text(d, 870, text, 46, (255, 255, 255, 255))
    im.convert("RGB").save(path)
    im.close()


def make_teaser(topic, title, chs):
    """Builds a ~30s 9:16 Short and sends it to the output group."""
    with teaser_lock:
        d = os.path.join(CACHE, "teaser")
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        try:
            headline, narration = teaser_script(topic, title, chs)
            txt, mp3, vtt, out = f"{d}/t.txt", f"{d}/a.mp3", f"{d}/a.vtt", f"{d}/short.mp4"
            spoken = f"{narration} {TEASER_CTA}"
            with open(txt, "w", encoding="utf8") as f:
                f.write(spoken)
            tts(txt, mp3, vtt)
            total = dur(mp3) + 1.5
            chunks = caption_chunks(vtt, spoken, total)
            # time where the call to action starts in the voice
            left, cta_at = len(narration.split()), total - 4
            for a, e, text in chunks:
                n = len(text.split())
                if left < n:
                    cta_at = a + (e - a) * left / n
                    break
                left -= n
            # only the first 3 parts are revealed: the rest stays a mystery
            parts = style_parts([c["part"] for c in chs[:-1]])[:3]
            bg = make_bg((90, 40, 150), "rays", zlib.crc32(title.encode())).resize((TW, TH)).convert("RGBA")
            caps, seen_words = [], 0
            for a, _, text in chunks:
                words = text.split()
                keep = max(len(narration.split()) - seen_words, 0)
                seen_words += len(words)
                if a < cta_at and keep:
                    caps.append((a, " ".join(words[:keep])))
            starts = [0.0] + [a for a, _ in caps[1:]] + [cta_at]
            items = []
            for i, (_, text) in enumerate(caps):
                teaser_frame(f"{d}/f{i}.png", bg, parts, i * len(parts) // len(caps), headline, text, False)
                items.append((f"f{i}.png", max(starts[i + 1] - starts[i], 0.05)))
            teaser_frame(f"{d}/cta.png", bg, parts, 0, headline, "", True)
            items.append(("cta.png", max(total - cta_at, 1.0)))
            bg.close()
            concat_list(f"{d}/list.txt", items)
            vf = ("fps=15,scale=756:1344,crop=720:1280:'18+14*sin(t*0.7)':'32+24*cos(t*0.5)',format=yuv420p")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-filter_threads", "1",
                            "-f", "concat", "-safe", "0", "-i", f"{d}/list.txt", "-i", mp3,
                            "-vf", vf, "-af", "apad", "-map", "0:v", "-map", "1:a",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-threads", "1",
                            "-x264-params", "rc-lookahead=0:ref=1:bframes=0:sync-lookahead=0",
                            "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-t", f"{total:.2f}",
                            "-movflags", "+faststart", out], check=True, timeout=900)
            shrink(out)
            upload(OUTPUT, out, f"📱 شورت تشويقي\n{headline} | {title} #shorts\n\n"
                                f"وانت بترفعه: من Related video اختار الحلقة الكاملة.")
        finally:
            shutil.rmtree(d, ignore_errors=True)


def try_teaser(ep):
    try:
        say("📱 بجهّز الشورت التشويقي...")
        make_teaser(ep["topic"], ep["title"], ep["chapters"])
        say("✅ الشورت اتبعت في جروب الإخراج.")
    except Exception as e:
        traceback.print_exc()
        say(f"⚠️ الشورت فشل: {str(e)[:200]}\nجرّب /short تاني.")


# ---------------------------------------------------------------- production
def fmt(sec):
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def pinned_comments(title, chs):
    """One ready-to-paste pinned comment per chapter (links in a Short's description are not clickable)."""
    n = len(chs)
    link = LONG_URL or "(حط رابط الفيديو الكامل هنا)"
    out = [f"{title}\n"]
    for i, c in enumerate(chs):
        lines = [f"[{i + 1}/{n}] {c['title']}"]
        if i < n - 1:
            lines.append(f"الجزء التالي: {chs[i + 1]['title']} 👈 تابع القناة عشان يوصلك")
        lines.append(f"الفيديو كامل: {link}")
        out.append("\n".join(lines))
    return "\n\n".join(out) + "\n"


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
        try:
            pc = f"{d}/pinned_comments.txt"
            with open(pc, "w", encoding="utf8") as f:
                f.write(pinned_comments(title, chs))
            upload_doc(OUTPUT, pc, "📌 تعليقات مثبتة جاهزة لكل جزء (انسخ وثبّت)")
        except Exception:
            traceback.print_exc()
        rec = {"topic": topic, "title": title, "final": fid, "scenes": ids, "seconds": int(total)}
        with lock:
            st["done"].append(rec)
            st["job"] = None
            st["last"] = {"topic": topic, "title": title,      # kept so /short can rebuild the teaser
                          "chapters": [{k: c[k] for k in ("title", "brief", "part")} for c in chs]}
            save()
        backup_state()
        say("LOG " + json.dumps(rec, ensure_ascii=False), STORAGE)
        try_teaser(st["last"])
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
        [("⏹ إيقاف الحالي", "st"), ("📱 شورت تشويقي", "sh")],
        [("🖼 الرسومات", "ic"), ("📦 حزمة PNG", "pk")]]
CB_CMDS = {"mk": "/make", "stat": "/status", "pa": "/pause", "re": "/resume", "st": "/stop", "ic": "/icons", "pk": "/pack", "sh": "/short"}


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
        "/short  شورت تشويقي لآخر حلقة\n/minutes N  (المدة الافتراضية 1-15)\n/icons  صورة بكل الأيقونات | /pack  ZIP بكل الرسومات PNG\n/pause /resume /stop /status /clear")


def parse_item(s):
    m = re.match(r"^(\d{1,2})\s+(.+)$", s.strip())
    if m and 1 <= int(m.group(1)) <= 15:
        return m.group(2).strip(), int(m.group(1))
    return s.strip(), st.get("minutes", DEFAULT_MIN)


# ---- graphics library: preview sheet + downloadable PNG pack
def icons_sheet(path):
    names = list(SHAPES)
    cols, cell, ic = 10, 128, 100
    rows = math.ceil(len(names) / cols)
    sheet = Image.new("RGB", (cols * cell, rows * (cell + 8) + 10), (10, 16, 40))
    sd = ImageDraw.Draw(sheet)
    try:
        lf = ImageFont.load_default(size=13)
    except TypeError:
        lf = ImageFont.load_default()
    for i, n in enumerate(names):
        x, y = (i % cols) * cell, (i // cols) * (cell + 8) + 10
        im = icon(n, PALETTE[i % len(PALETTE)], ic)
        sheet.paste(im, (x + (cell - ic) // 2, y), im)
        im.close()
        sd.text((x + cell / 2, y + ic + 8), n, font=lf, fill=(220, 230, 255), anchor="mm")
    sheet.save(path)
    sheet.close()


def send_icons():
    try:
        path = os.path.join(CACHE, "icons.png")
        icons_sheet(path)
        with open(path, "rb") as f:
            tg("sendPhoto", files={"photo": f}, chat_id=CONTROL,
               caption=f"🖼 {len(SHAPES)} أيقونة متاحة للفيديوهات (الاسم تحت كل أيقونة). /pack يبعتهم PNG شفاف.")
        os.remove(path)
    except Exception as e:
        say(f"❌ ما قدرتش أجهز الأيقونات: {str(e)[:200]}")


def send_pack():
    """ZIP: every icon as a transparent 512px PNG + every background style as 1280x720 PNG."""
    import io
    path = os.path.join(CACHE, "graphics_pack.zip")
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, n in enumerate(SHAPES):
                im = icon(n, PALETTE[i % len(PALETTE)], 512)
                buf = io.BytesIO()
                im.save(buf, "PNG")
                im.close()
                zf.writestr(f"icons/{n}.png", buf.getvalue())
            for s in BG_STYLES:
                im = make_bg((40, 70, 140, 255), s, 7)
                buf = io.BytesIO()
                im.save(buf, "PNG")
                im.close()
                zf.writestr(f"backgrounds/{s}.png", buf.getvalue())
        with open(path, "rb") as f:
            tg("sendDocument", files={"document": f}, chat_id=CONTROL,
               caption=f"📦 {len(SHAPES)} أيقونة (PNG شفاف 512px) + {len(BG_STYLES)} خلفية 1280x720")
    except Exception as e:
        say(f"❌ ما قدرتش أجهز الحزمة: {str(e)[:200]}")
    finally:
        if os.path.exists(path):
            os.remove(path)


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
    elif cmd == "/short":
        if busy.is_set():
            say("استنى الحلقة الحالية تخلص، الشورت بتاعها هيتبعت لوحده.")
        elif not st.get("last"):
            say("مفيش حلقة محفوظة لسه. اعمل حلقة جديدة والشورت هيتبعت معاها.")
        else:
            threading.Thread(target=try_teaser, args=(st["last"],), daemon=True).start()
    elif cmd == "/icons":
        say("🖼 بجهّز صورة بكل الأيقونات...")
        threading.Thread(target=send_icons, daemon=True).start()
    elif cmd == "/pack":
        say("📦 بجهّز حزمة الرسومات (PNG شفاف)...")
        threading.Thread(target=send_pack, daemon=True).start()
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
