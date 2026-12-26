#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DLNA 音乐中控（原 ZUK 音乐中控）
- 待播放 / 收藏 + 各自回收站（四列表）
- 音量、播放模式、定时停止、歌词
- B站 扫码 / 粘贴 Cookie 登录 -> 高音质
纯标准库，无第三方依赖。
"""
import http.server, urllib.request, urllib.parse, urllib.error
import http.cookiejar
import json, os, re, sys, time, threading, socket, select, random, hashlib
import subprocess, shutil

BASE = os.environ.get("DLNA_HOME") or os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, "cache")
EQDIR = os.path.join(CACHE, "eq")   # 均衡器转码产物（独立子目录，不参与缓存 LRU 计数）
DATA = os.path.join(BASE, "data.json")
DEVCACHE = os.path.join(BASE, "device.json")
AUTH = os.path.join(BASE, "auth.json")
QRJS = os.path.join(BASE, "qrcode.js")
CONFIG = os.path.join(BASE, "config.json")


def load_config():
    """可选配置：device_ip 手动指定投放设备，device_name 名称提示，port 端口"""
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


CFG = load_config()
PORT = int(os.environ.get("DLNA_PORT") or CFG.get("port") or 18085)
UA_PC = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")

os.makedirs(CACHE, exist_ok=True)
os.makedirs(EQDIR, exist_ok=True)
LOCK = threading.RLock()

ENG = {
    "queue": [],
    "favs": [],
    "qtrash": [],
    "ftrash": [],
    "index": -1,
    "mode": "list",          # list | single | shuffle | once
    "playing": False,
    "paused": False,
    "cur_pos": "00:00:00",
    "cur_dur": 0,
    "volume": None,
    "msg": "",
    "device": "",
    "uname": "",
    "quality": "auto",       # auto | high | std
    "push": "download",      # download(先存再投) | direct(直链直投)
    "eq": {"preset": "off"},  # 均衡器 off|bass|vocal|pop|custom（custom 用 bass/mid/treble dB）
    "dl": None,              # 下载进度 {got,tot}
    "cache": {"mode": "lru", "n": 12, "cap": 3000},   # keep|after|lru|cap
    "keepalive": {"mode": "auto", "idle": 120},         # auto|always|off
}

AUTHD = {"SESSDATA": "", "bili_jct": "", "DedeUserID": ""}
QR = {"key": "", "ts": 0}


# ---------------------------------------------------------------- 持久化
def load():
    try:
        with open(DATA, "r", encoding="utf-8") as f:
            d = json.load(f)
        ENG["queue"] = d.get("queue") or d.get("items") or []
        ENG["favs"] = d.get("favs") or []
        ENG["qtrash"] = d.get("qtrash") or []
        ENG["ftrash"] = d.get("ftrash") or []
        ENG["mode"] = d.get("mode", "list")
        ENG["index"] = d.get("index", -1)
        ENG["quality"] = d.get("quality", "auto")
        ENG["cache"] = d.get("cache") or {"mode": "lru", "n": 12, "cap": 3000}
        ENG["keepalive"] = d.get("keepalive") or {"mode": "auto", "idle": 120}
        ENG["push"] = d.get("push") or "download"
        ENG["eq"] = d.get("eq") or {"preset": "off"}
        ENG["ondemand"] = d.get("ondemand") or {"on": False, "idle": 900}
    except Exception:
        pass
    try:
        with open(AUTH, "r", encoding="utf-8") as f:
            AUTHD.update(json.load(f))
    except Exception:
        pass


def save():
    with LOCK:
        d = {"queue": ENG["queue"], "favs": ENG["favs"],
             "qtrash": ENG["qtrash"], "ftrash": ENG["ftrash"],
             "mode": ENG["mode"], "index": ENG["index"], "quality": ENG["quality"],
             "cache": ENG.get("cache") or {},
             "keepalive": ENG.get("keepalive") or {},
             "push": ENG.get("push") or "download",
             "eq": ENG.get("eq") or {},
             "ondemand": ENG.get("ondemand") or {}}
        tmp = DATA + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DATA)


def save_auth():
    try:
        with open(AUTH, "w", encoding="utf-8") as f:
            json.dump(AUTHD, f, ensure_ascii=False)
        os.chmod(AUTH, 0o600)
    except Exception:
        pass


def clear_cache():
    try:
        for fn in os.listdir(CACHE):
            if fn.endswith(".mp4") or fn.endswith(".part"):
                try:
                    os.remove(os.path.join(CACHE, fn))
                except Exception:
                    pass
    except Exception:
        pass
    try:
        for fn in os.listdir(EQDIR):
            try:
                os.remove(os.path.join(EQDIR, fn))
            except Exception:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------- 回收站
def _keep_index():
    """列表增删后，让 index 仍然指向原来那首歌（按 id 而不是按位置）"""
    try:
        idx = ENG["index"]
        cur = ENG["queue"][idx] if 0 <= idx < len(ENG["queue"]) else None
        if cur:
            ENG["index"] = next(n for n, x in enumerate(ENG["queue"]) if x["id"] == cur["id"])
        elif ENG["queue"]:
            ENG["index"] = min(max(idx, 0), len(ENG["queue"]) - 1)
        else:
            ENG["index"] = -1
    except Exception:
        ENG["index"] = -1


def body_ids(body):
    v = body.get("ids")
    if isinstance(v, list) and v:
        try:
            return [int(x) for x in v]
        except Exception:
            return []
    i = body.get("id")
    try:
        return [int(i)] if i not in (None, "") else []
    except Exception:
        return []


def move_to_trash(listname, ids):
    src, dst = ("queue", "qtrash") if listname == "queue" else ("favs", "ftrash")
    ids = set(ids)
    if not ids:
        return 0
    with LOCK:
        moved = [x for x in ENG[src] if x["id"] in ids]
        ENG[src] = [x for x in ENG[src] if x["id"] not in ids]
        ENG[dst] = moved + ENG[dst]
        if src == "queue":
            _keep_index()
    save()
    return len(moved)


def trash_restore(listname, ids):
    src, dst = ("queue", "qtrash") if listname == "queue" else ("favs", "ftrash")
    ids = set(ids)
    n = 0
    with LOCK:
        back = []
        for x in ENG[dst]:
            if x["id"] in ids and not any(y["bvid"] == x["bvid"] and y["cid"] == x["cid"] for y in ENG[src]):
                back.append(x); n += 1
        ENG[dst] = [x for x in ENG[dst] if not any(y["id"] == x["id"] for y in back)]
        ENG[src] = back + ENG[src]
        if src == "queue" and ENG["index"] < 0 and ENG["queue"]:
            ENG["index"] = 0
    save()
    return n


def trash_purge(listname, ids=None):
    dst = "qtrash" if listname == "queue" else "ftrash"
    with LOCK:
        if ids:
            ids = set(ids)
            n = len([x for x in ENG[dst] if x["id"] in ids])
            ENG[dst] = [x for x in ENG[dst] if x["id"] not in ids]
        else:
            n = len(ENG[dst]); ENG[dst] = []
    save()
    return n


def cookie_header():
    parts = []
    for k in ("SESSDATA", "bili_jct", "DedeUserID"):
        if AUTHD.get(k):
            parts.append("%s=%s" % (k, AUTHD[k]))
    return "; ".join(parts)


def logged_in():
    return bool(AUTHD.get("SESSDATA"))


# ---------------------------------------------------------------- HTTP 基础
def http_get(url, referer="https://www.bilibili.com", ua=UA_PC, timeout=15, with_cookie=False):
    h = {"User-Agent": ua, "Referer": referer}
    if with_cookie:
        ck = cookie_header()
        if ck:
            h["Cookie"] = ck
    r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
    return json.loads(r.read().decode("utf-8", "replace"))


def resolve_input(text):
    t = text.strip()
    if "douyin.com" in t or "iesdouyin.com" in t:          # 抖音：分享页解析，免登录
        return ("dy", t)
    if re.fullmatch(r"\d{17,20}", t):                      # 裸视频 id
        return ("dy", t)
    m = re.search(r"(BV[0-9A-Za-z]{10})", t)
    if m:
        return ("bvid", m.group(1))
    m = re.search(r"b23\.tv/([0-9A-Za-z]+)", t)
    if m:
        try:
            r = urllib.request.urlopen(urllib.request.Request(
                "https://b23.tv/" + m.group(1), headers={"User-Agent": UA_MOBILE}), timeout=15)
            m2 = re.search(r"(BV[0-9A-Za-z]{10})", r.geturl())
            if m2:
                return ("bvid", m2.group(1))
        except Exception:
            pass
    m = re.search(r"av(\d+)", t, re.I)
    if m:
        return ("aid", m.group(1))
    if "163.com" in t:                                  # 网易云：歌单先判，避免 id 抢走
        m = re.search(r"playlist\?id=(\d+)", t) or re.search(r"music\.163\.com/(?:#/)?playlist/(\d+)", t)
        if m:
            return ("ne_list", m.group(1))
        m = re.search(r"[?&]id=(\d+)", t) or re.search(r"music\.163\.com/(?:#/)?song/(\d+)", t)
        if m:
            return ("ne_song", m.group(1))
        return (None, None)
    m = re.search(r"https?://\S+?\.(mp3|m4a|aac|flac|ogg|wav)(?:\?\S*)?\b", t, re.I)
    if m:
        return ("audio", m.group(0))
    if "douyin.com" in t or "iesdouyin.com" in t:              # 抖音：走分享页解析，无需登录
        return ("dy", t.strip())
    m = re.search(r"https?://[^\s，。、）)]+", t)          # 其余站点统一交给 yt-dlp
    if m:
        return ("site", m.group(0))
    return (None, None)


def _dy_follow(u, maxhop=6):
    """跟一轮跳转，把每一跳 Location 都扒一遍找视频 id
    （v.douyin.com 短链常常一跳就到首页，直接 urlopen 的 geturl() 会把中间的 video id 丢掉）"""
    from urllib.request import build_opener, HTTPRedirectHandler, Request

    class _NR(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    op = build_opener(_NR)
    cur = u
    for _ in range(maxhop):
        try:
            r = op.open(Request(cur, headers={"User-Agent": UA_MOBILE}), timeout=20)
            body = r.read(6000).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") or ""
            m = (re.search(r"video/(\d{6,})", loc) or re.search(r"modal_id=(\d{6,})", loc)
                 or re.search(r"/(\d{17,})", loc))
            if m:
                return m.group(1)
            if not loc:
                return ""
            cur = urllib.parse.urljoin(cur, loc)
            continue
        except Exception:
            return ""
        try:
            fin = r.geturl() or ""
        except Exception:
            fin = ""
        m = (re.search(r"/video/(\d{6,})", fin) or re.search(r"modal_id=(\d{6,})", fin))
        if m:
            return m.group(1)
        blob = body                       # 正文只认 _ROUTER_DATA，避免抓到推荐流里别人的视频
        rd = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", body, re.S)
        if rd:
            blob = rd.group(1)
        m = (re.search(r'"aweme_id"\s*:\s*"(\d{6,})"', blob)
             or re.search(r"video/(\d{6,})", blob)
             or re.search(r"modal_id=(\d{6,})", blob))
        return m.group(1) if m else ""
    return ""


def dy_id(u):
    """抖音链接 / 分享文本 / 裸 id -> 视频 id"""
    u = (u or "").strip()
    m = re.search(r"(?<!\d)(\d{17,20})(?!\d)", u)          # 裸 id 直接认
    if m and "douyin" not in u:
        return m.group(1)
    m = re.search(r"(?:douyin\.com/(?:video|note|share/video)/|modal_id=|/)(\d{17,20})", u)
    if m:
        return m.group(1)
    m = re.search(r"(https?://)?(?:v\.douyin\.com/\S+|(?:www\.|m\.)?douyin\.com/\S+)", u)
    if not m:
        return ""
    link = m.group(0)
    if not link.startswith("http"):
        link = "https://" + link
    return _dy_follow(link)


def dy_info(vid, want_url=True):
    """抖音分享页 -> (标题, 秒, 无水印 mp4 直链)。不需要登录、不需要 cookie。"""
    u = "https://www.iesdouyin.com/share/video/%s/" % vid
    b = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA_MOBILE}),
                               timeout=25).read().decode("utf-8", "ignore")
    m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", b, re.S)
    if not m:
        raise RuntimeError("抖音分享页没解析到数据（可能是图文或已删除）")
    d = json.loads(m.group(1))
    page = (d.get("loaderData") or {}).get("video_(id)/page") or {}
    res = page.get("videoInfoRes") or {}
    lst = res.get("item_list") or []
    if not lst:
        raise RuntimeError("抖音没返回视频信息（需登录/私密/图文）")
    it = lst[0]
    v = it.get("video") or {}
    pa = (v.get("play_addr") or {}).get("url_list") or []
    mp4 = (pa[0].replace("playwm", "play") if pa else "")
    if want_url and not mp4:
        raise RuntimeError("抖音没给播放地址")
    return (it.get("desc") or "抖音视频")[:60], int((v.get("duration") or 0) / 1000), mp4


def ne_song(sid):
    """网易云单曲信息 -> (标题, 秒)"""
    d = _http_json("https://music.163.com/api/song/detail?ids=[%s]" % sid,
                   headers={"Referer": "https://music.163.com/"})
    s = (d.get("songs") or [{}])[0]
    name = s.get("name") or ("网易云 " + str(sid))
    ar = "、".join(a.get("name", "") for a in (s.get("artists") or []) if a.get("name"))
    return (name + (" - " + ar if ar else ""), int((s.get("duration") or 0) / 1000))


def ne_playlist(pid, limit=100):
    """网易云歌单曲目 -> [(标题, 秒, song_id)]"""
    d = _http_json("https://music.163.com/api/v6/playlist/detail?id=%s" % pid,
                   headers={"Referer": "https://music.163.com/"})
    pl = d.get("playlist") or {}
    out = []
    track_ids = [t.get("id") for t in (pl.get("trackIds") or []) if t.get("id")][:limit]
    if not track_ids:
        track_ids = [t.get("id") for t in (pl.get("tracks") or []) if t.get("id")][:limit]
    tracks = {}
    need = list(track_ids)                      # 一律补详情：歌单列表里的曲目常缺时长/歌手
    for i in range(0, len(need), 50):          # 分批补全曲目详情
        chunk = need[i:i + 50]
        try:
            dd = _http_json("https://music.163.com/api/song/detail?ids=[%s]"
                            % ",".join(str(x) for x in chunk),
                            headers={"Referer": "https://music.163.com/"})
            for s in dd.get("songs") or []:
                tracks[s.get("id")] = s
        except Exception:
            pass
    for tid in track_ids:
        s = tracks.get(tid) or {}
        name = s.get("name") or ("网易云 " + str(tid))
        ar = "、".join(a.get("name", "") for a in (s.get("artists") or []) if a.get("name"))
        out.append((name + (" - " + ar if ar else ""), int((s.get("duration") or 0) / 1000), tid,
                    (s.get("al") or {}).get("name") or ""))
    return out


def video_meta(bv=None, aid=None):
    q = ("bvid=%s" % bv) if bv else ("aid=%s" % aid)
    d = http_get("https://api.bilibili.com/x/web-interface/view?" + q, with_cookie=True)
    return d.get("data") or {}


def pagelist(bv=None, aid=None):
    q = ("bvid=%s" % bv) if bv else ("aid=%s" % aid)
    d = http_get("https://api.bilibili.com/x/player/pagelist?" + q)
    return d.get("data") or []


# ---------------------------------------------------------------- 取流
def stream_candidates(item):
    """返回 [(url, kind, bw)]，按优先级：高码率mp4(已验证容器) → dash音频 → 标准mp4 → html5"""
    if item.get("src") == "url":
        return [(item.get("url"), "url", 0)]
    if item.get("src") == "dy":
        return [(dy_info(item.get("vid") or "")[2], "video", 0)]
    if item.get("src") == "site":                     # 通用站点：交给 yt-dlp 取音频直链
        return [(ytdlp_url(item.get("url")), "url", 0)]
    bv, cid = item["bvid"], item["cid"]
    out = []
    # 1) 高码率 mp4（登录后 qn=80；与已验证可播容器一致）
    if logged_in():
        try:
            d = http_get("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&qn=80"
                         "&fnval=0&fourk=1&high_quality=1" % (bv, cid), with_cookie=True)
            du = (d.get("data") or {}).get("durl") or []
            if du:
                out.append((du[0]["url"], "mp4", 0))
        except Exception:
            pass
    # 2) dash 音频轨（码率最高，容器为 fMP4 音频）
    if logged_in():
        try:
            d = http_get("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s"
                         "&fnval=4048&fourk=1&qn=127" % (bv, cid), with_cookie=True)
            dash = (d.get("data") or {}).get("dash") or {}
            best = None
            for a in (dash.get("audio") or []):
                if not best or a.get("bandwidth", 0) > best.get("bandwidth", 0):
                    best = a
            if best:
                u = best.get("baseUrl") or best.get("base_url")
                if u:
                    out.append((u, "m4s", best.get("bandwidth", 0)))
        except Exception:
            pass
    # 3) 标准 mp4
    try:
        d = http_get("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&qn=16"
                     "&fnval=0&high_quality=1" % (bv, cid), with_cookie=True)
        du = (d.get("data") or {}).get("durl") or []
        if du:
            out.append((du[0]["url"], "mp4", 0))
    except Exception:
        pass
    # 4) 匿名兜底
    if not out:
        d = http_get("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&qn=16"
                     "&fnval=0&platform=html5&high_quality=1" % (bv, cid))
        du = (d.get("data") or {}).get("durl") or []
        if du:
            out.append((du[0]["url"], "mp4", 0))
    return out


def cache_path(item):
    if item.get("src") == "url":
        h = hashlib.md5((str(item.get("url")) or "").encode()).hexdigest()[:16]
        return os.path.join(CACHE, h + ".bin")
    h = hashlib.md5(("%s_%s_%s_%d" % (item["bvid"], item["cid"], ENG.get("quality"),
                                      1 if logged_in() else 0)).encode()).hexdigest()[:16]
    return os.path.join(CACHE, h + ".mp4")   # 统一 mp4 扩展，容器内是 audio/mp4


def ensure_file(item):
    p = cache_path(item)
    if os.path.exists(p) and os.path.getsize(p) > 10240:
        return p
    last = None
    for url, kind, bw in stream_candidates(item):
        tmp = p + ".part"
        try:
            h = {"User-Agent": UA_PC, "Referer": "https://www.bilibili.com"}
            if item.get("src") == "dy" or "aweme.snssdk.com" in url or "douyin" in url:
                h = {"User-Agent": UA_MOBILE, "Referer": "https://www.douyin.com/"}
            elif "163.com" in url or "126.net" in url:
                h["Referer"] = "https://music.163.com/"
                h["User-Agent"] = UA_PC
            else:
                ck = cookie_header()
                if ck:
                    h["Cookie"] = ck
            r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30)
            ct = (r.headers.get("Content-Type") or "").lower()
            if kind == "url" and "audio" not in ct and "octet-stream" not in ct:
                try:
                    r.close()
                except Exception:
                    pass
                last = "该曲目无版权或需登录（%s）" % (ct or "未知类型")
                if os.path.exists(tmp):
                    os.remove(tmp)
                continue
            tot = 0
            try:
                tot = int(r.headers.get("Content-Length") or 0)
            except Exception:
                tot = 0
            got = 0
            ENG["dl"] = {"got": 0, "tot": tot}
            with open(tmp, "wb") as f:
                while True:
                    c = r.read(131072)
                    if not c:
                        break
                    f.write(c)
                    got += len(c)
                    if got % 2097152 < 131072:
                        ENG["dl"] = {"got": got, "tot": tot}
            if os.path.getsize(tmp) < 40960:
                os.remove(tmp)
                last = "文件过小(%d)" % os.path.getsize(tmp)
                continue
            ENG["dl"] = None
            os.replace(tmp, p)
            return p
        except Exception as e:
            ENG["dl"] = None
            last = str(e)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
    raise RuntimeError("下载失败：%s" % (last or "无可用线路"))


# ---------------------------------------------------------------- 均衡器（调音）
EQ_PRESETS = {"off": (0, 0, 0), "bass": (5, 0, 1), "vocal": (-1, 4, 2), "pop": (2, 1, 3)}


def eq_ffmpeg():
    """ffmpeg 可执行文件：PATH 或程序目录下自带；没有返回空串。"""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    local = os.path.join(BASE, "ffmpeg")
    return local if os.path.isfile(local) and os.access(local, os.X_OK) else ""


def eq_cfg(src=None):
    """返回归一化后的均衡器设置：{preset,bass,mid,treble}。"""
    if src is None:
        src = ENG.get("eq") or {}
    p = src.get("preset")
    if p not in EQ_PRESETS and p != "custom":
        p = "off"

    def clamp(v):
        try:
            v = int(round(float(v)))
        except Exception:
            v = 0
        return max(-10, min(10, v))

    if p == "custom":
        b, m, t = clamp(src.get("bass", 0)), clamp(src.get("mid", 0)), clamp(src.get("treble", 0))
    else:
        b, m, t = EQ_PRESETS[p]
    return {"preset": p, "bass": b, "mid": m, "treble": t}


def eq_filter():
    """把设置翻成 ffmpeg 滤镜串；关闭或全 0 返回空串。"""
    c = eq_cfg()
    parts = []
    for freq, width, gain in ((100, "2.5", c["bass"]), (1000, "2.0", c["mid"]), (8000, "2.0", c["treble"])):
        if gain:
            parts.append("equalizer=f=%d:t=o:w=%s:g=%d" % (freq, width, gain))
    return ",".join(parts)


def eq_tag():
    flt = eq_filter()
    return hashlib.md5(flt.encode()).hexdigest()[:10] if flt else ""


def eq_path(item):
    base = os.path.splitext(os.path.basename(cache_path(item)))[0]
    return os.path.join(EQDIR, base + ".eq" + eq_tag() + ".mp4")


def eq_active():
    return bool(eq_filter())


def ensure_eq(item):
    """把已下载的原文件按当前均衡器设置转成 AAC/mp4 派生文件，返回路径；关闭时返回 None。"""
    flt = eq_filter()
    if not flt:
        return None
    exe = eq_ffmpeg()
    if not exe:
        raise RuntimeError("服务器未安装 ffmpeg")
    src = ensure_file(item)
    dst = eq_path(item)
    if os.path.exists(dst) and os.path.getsize(dst) > 10240:
        return dst
    os.makedirs(EQDIR, exist_ok=True)
    tmp = dst + ".part"
    try:
        r = subprocess.run([exe, "-y", "-hide_banner", "-loglevel", "error", "-i", src, "-vn",
                            "-af", flt, "-c:a", "aac", "-b:a", "192k",
                            "-movflags", "+faststart", "-f", "mp4", tmp],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900)
        if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 10240:
            err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(err[-1] if err else ("ffmpeg 退出码 %s" % r.returncode))
        os.replace(tmp, dst)
        return dst
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise


# ---------------------------------------------------------------- 设备发现（DLNA）
DEV = {"ip": None, "name": ""}


def _load_dev():
    try:
        with open(DEVCACHE, "r", encoding="utf-8") as f:
            DEV.update(json.load(f))
    except Exception:
        pass


def _save_dev():
    try:
        with open(DEVCACHE, "w", encoding="utf-8") as f:
            json.dump(DEV, f, ensure_ascii=False)
    except Exception:
        pass


def _fill_devctl():
    """老配置里只有 ip/name、没有控制地址：扫一次补上（扫不到就继续用 9999 老路径兜底）"""
    if not DEV.get("ip") or DEV.get("avt"):
        return
    try:
        for c in ssdp_find(3.0):
            if c["ip"] == DEV["ip"]:
                DEV.update({"loc": c.get("loc") or "", "avt": c.get("avt") or "",
                            "rcv": c.get("rcv") or "", "udn": c.get("udn") or "",
                            "model": c.get("model") or DEV.get("model") or ""})
                _save_dev()
                break
    except Exception:
        pass


def ssdp_find(timeout=3.0):
    """嗅探局域网里的 DLNA 渲染器，返回带控制地址的字典列表。
    控制地址取自设备描述 XML 的 serviceList（AVTransport / RenderingControl），
    这样 9999 端口的小爱和各路电视盒/电视（通常是 80 端口）都能控。"""
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
           'MAN: "ssdp:discover"\r\nMX: 2\r\n'
           "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n").encode()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(timeout)
    try:
        s.sendto(msg, ("239.255.255.250", 1900))
    except Exception:
        return []
    seen, out = set(), []
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            data, addr = s.recvfrom(4096)
        except Exception:
            break
        loc = None
        txt = data.decode("utf-8", "replace")
        for line in txt.split("\r\n"):
            if line.lower().startswith("location:"):
                loc = line.split(":", 1)[1].strip()
        if not loc:
            continue
        if loc in seen:
            continue
        seen.add(loc)
        d = {"ip": addr[0], "name": "?", "model": "", "loc": loc, "avt": "", "rcv": "", "udn": ""}
        try:
            desc = urllib.request.urlopen(loc, timeout=3).read().decode("utf-8", "replace")
            fn = re.search(r"<friendlyName>(.*?)</friendlyName>", desc)
            mn = re.search(r"<modelName>(.*?)</modelName>", desc)
            ud = re.search(r"<UDN>(.*?)</UDN>", desc)
            d["name"] = fn.group(1) if fn else "?"
            d["model"] = mn.group(1) if mn else ""
            d["udn"] = ud.group(1) if ud else ""
            for m in re.finditer(r"<service>(.*?)</service>", desc, re.S):
                blk = m.group(1)
                st = re.search(r"<serviceType>(.*?)</serviceType>", blk)
                cu = re.search(r"<controlURL>(.*?)</controlURL>", blk)
                if not (st and cu):
                    continue
                ty, url = st.group(1), urllib.parse.urljoin(loc, cu.group(1).strip())
                if "AVTransport" in ty:
                    d["avt"] = url
                elif "RenderingControl" in ty:
                    d["rcv"] = url
        except Exception:
            pass
        out.append(d)
    s.close()
    return out


# ------------------------------------------------ 歌词（lrclib 优先，网易云兜底）
LYRICFILE = os.path.join(BASE, "lyric.json")
T2SFILE = os.path.join(BASE, "t2s.json")
try:
    with open(T2SFILE, "r", encoding="utf-8") as _f:
        T2S = json.load(_f)
except Exception:
    T2S = {}


def to_simplified(s):
    """繁体 -> 简体（用 OpenCC 的 TSCharacters 表，缺表则原样返回）"""
    if not T2S or not s:
        return s
    return "".join(T2S.get(ch, ch) for ch in s)


YTDLP_LIB = os.path.join(BASE, "pylibs")     # 解压安装的 yt-dlp 模块目录


def _yt(args, timeout=150):
    env = dict(os.environ)
    if os.path.isdir(YTDLP_LIB):
        env["PYTHONPATH"] = YTDLP_LIB + ((":" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    exe = shutil.which("yt-dlp")
    cmd = ([exe] if exe else [sys.executable, "-m", "yt_dlp"]) + args
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def ytdlp_meta(url):
    """通用站点解析（yt-dlp）：返回 (标题, 秒)"""
    p = _yt(["-J", "--no-playlist", "--no-warnings", "-q", url], 120)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "解析失败").strip().splitlines()[-1][:120])
    d = json.loads(p.stdout)
    return (d.get("title") or "未知标题"), int(d.get("duration") or 0)


def ytdlp_url(url):
    """通用站点取音频直链"""
    p = _yt(["-f", "bestaudio/best", "-g", "--no-playlist", "--no-warnings", "-q", url])
    if p.returncode != 0:
        raise RuntimeError((p.stderr or "取流失败").strip().splitlines()[-1][:120])
    for line in p.stdout.splitlines():
        if line.startswith("http"):
            return line.strip()
    raise RuntimeError("yt-dlp 没返回可用的流地址")


def _lyric_load():
    try:
        with open(LYRICFILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _lyric_save(d):
    try:
        if len(d) > 400:
            for k in list(d.keys())[:len(d) - 400]:
                d.pop(k, None)
        with open(LYRICFILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


def _split_title(raw):
    """B站标题 -> (歌名, 歌手或空)"""
    t = raw or ""
    t = re.sub(r"^[\s\d０-９]{1,3}[\.、,\s]+", "", t)          # 去掉 "001. "
    t = re.sub(r"[（(【\[].*?[）)】\]]", " ", t)                  # 去掉括号内容
    noise = r"(4K|8K|1080P|720P|MV|Official|官方|高清|完整版|无损|动态歌词|歌词版|字幕版|HQ|HiRes|高音质|原唱|翻唱|纯音乐|伴奏)"
    t = re.sub(noise, " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -_|·")
    for sep in (" - ", "－", "–", "—", "|"):
        if sep in t:
            a, b = t.split(sep, 1)
            if a.strip() and b.strip():
                return a.strip(), b.strip()
    return t.strip(), ""


# ------------------------------------------------ 歌手名（标题解析 / 网易云兜底）
_NESEARCH_CACHE = {}
_NE_BLOCK_UNTIL = [0.0]          # 网易云 405 限流后暂停联网，直到这个时间点


def ne_search_songs(q, limit=6):
    """网易云按歌名搜 -> [(歌名, 歌手, 秒)]（同一关键词只查一次）"""
    key = (q, limit)
    if key in _NESEARCH_CACHE:
        return _NESEARCH_CACHE[key]
    if time.time() < _NE_BLOCK_UNTIL[0]:
        return []
    try:
        url = ("https://music.163.com/api/search/get/web?s=%s&type=1&limit=%d"
               % (urllib.parse.quote(q), limit))
        d = _http_json(url, timeout=10, headers={"Referer": "https://music.163.com/"})
    except Exception:
        return []
    if d.get("code") == 405:                 # 操作频繁：歇 90 秒再联网
        _NE_BLOCK_UNTIL[0] = time.time() + 90
        return []
    out = []
    for s in ((d.get("result") or {}).get("songs") or []):
        ar = "、".join(a.get("name", "") for a in (s.get("artists") or []) if a.get("name"))
        out.append((s.get("name") or "", ar, int((s.get("duration") or 0) / 1000)))
    _NESEARCH_CACHE[key] = out
    return out


def _norm_name(s):
    return re.sub(r"[\s\-_·、,，.。!！?？()（）\[\]【】'\"“”]", "", (s or "").lower())


_QQ_CACHE = {}


def qq_search_songs(q, limit=6):
    """QQ 音乐按歌名搜 -> [(歌名, 歌手, 秒)]（不用登录、基本不限流，主用这个）"""
    key = (q, limit)
    if key in _QQ_CACHE:
        return _QQ_CACHE[key]
    try:
        url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp?w=%s&format=json&n=%d&p=1"
               % (urllib.parse.quote(q), limit))
        d = _http_json(url, timeout=10, headers={"Referer": "https://y.qq.com/"})
    except Exception:
        return []
    out = []
    for s in ((((d.get("data") or {}).get("song")) or {}).get("list") or []):
        ar = "、".join(x.get("name", "") for x in (s.get("singer") or []) if x.get("name"))
        out.append((s.get("songname") or "", ar, int(s.get("interval") or 0)))
    _QQ_CACHE[key] = out
    return out


def _best_from(name, dur, songs):
    """把 name 当歌名跟候选列表比。排序优先级：名称完全相等 > 候选名含查询名 > 查询名含候选名；
    同级里面选时长最接近的，再不行看搜索排名（QQ 的排名就是相关度）。
    返回 (歌手, 置信分)，分越小越可信，找不到返回 ("", 大数)。"""
    nn = _norm_name(name)
    if not nn:
        return "", 1e9
    best = None
    for idx, (cname, car, cdur) in enumerate(songs):
        if not car:
            continue
        cn = _norm_name(cname)
        if cn == nn:
            tier = 0
        elif len(nn) >= 2 and nn in cn:
            tier = 1
        elif len(cn) >= 3 and cn in nn:
            tier = 2
        else:
            continue
        d = abs(cdur - dur) if (dur and cdur) else 0
        if dur and cdur:
            if d > 150:
                continue
            if tier == 0 and len(nn) == 1 and d > 10:   # 单字歌名（满/痒/默）要求更严
                continue
        key = (tier, d, idx, len(cn))
        if best is None or key < best[0]:
            best = (key, car)
    if best is None:
        return "", 1e9
    k = best[0]
    return best[1], k[0] * 10000 + min(k[1], 999) * 10 + min(k[2], 9)


def _ne_best(name, dur=0):
    return _best_from(name, dur, ne_search_songs(name))


def _search_artist(name, dur=0):
    """单段歌名找歌手：QQ 优先，查不到再网易云"""
    for srch in (qq_search_songs, ne_search_songs):
        ar, sc = _best_from(name, dur, srch(name))
        if ar:
            return ar
    return ""


_BAD_ART = re.compile(r"(www\.|\.com|\.cn\b|https?://|公众号|微信|QQ群|群号|抖音号|快手号|关注|订阅|下载|app)", re.I)


def _artist_ok(a):
    """歌手名合法性检查：挡掉网址/公众号/整段文案这类垃圾"""
    a = (a or "").strip()
    if not a or len(a) > 24:
        return False
    if _BAD_ART.search(a):
        return False
    if not re.search(r"[A-Za-z\u4e00-\u9fa5]", a):
        return False
    return True


def _clean_artist(a):
    """去掉歌手名前面的序号前缀（「0004.张玮伽」-> 「张玮伽」），别误伤 3 Doors Down 这种"""
    a = (a or "").strip()
    m = re.match(r"^\d{1,4}[.、,]\s*(.+)$", a)
    if m and re.search(r"[A-Za-z\u4e00-\u9fa5]", m.group(1)):
        return m.group(1).strip()
    return a


def _artist_offline(title):
    """不联网按标题取歌手。两种常见命名：
    「79.79 王力宏 - 奇遇的起点」是"序号 歌手 - 歌名"（序号带小数点）；
    「47发如雪 - 周杰伦」是"序号歌名 - 歌手"。"""
    t = (title or "").strip()
    m = re.match(r"^\s*\d+\.\d+\s+(.+?)\s+[-－–—|]\s+(.+)$", t)
    if m:
        cand = m.group(1).strip()
        return cand if _artist_ok(cand) else ""
    core = re.sub(r"^[\s\d０-９.、,]+", "", t).strip()
    for sep in (" - ", "－", "–", "—", "|"):
        if sep in core:
            a, b = core.split(sep, 1)
            if a.strip() and b.strip():
                cand = b.strip()
                return cand if _artist_ok(cand) else ""
    return ""


def _pick_artist(title, dur=0):
    """取歌手：先按标题格式本地解析（快、准），解析不出的再让 QQ 音乐/网易云判哪段是歌名。"""
    ar = _clean_artist(_pick_artist_raw(title, dur))
    return ar if _artist_ok(ar) else ""


def _pick_artist_raw(title, dur=0):
    off = _artist_offline(title)
    if off:
        return off
    core = re.sub(r"^[\s\d０-９.、,]+", "", (title or "")).strip()
    if not core:
        return ""
    a = b = ""
    for sep in (" - ", "－", "–", "—", "|"):
        if sep in core:
            a, b = core.split(sep, 1)
            break
    if not (a.strip() and b.strip()):
        return _search_artist(core, dur)
    for srch in (qq_search_songs, ne_search_songs):
        ar_a, sc_a = _best_from(a, dur, srch(a))     # a 是歌名 -> b 就是歌手
        ar_b, sc_b = _best_from(b, dur, srch(b))     # b 是歌名 -> a 就是歌手
        if sc_a < 1e9 and sc_b < 1e9:
            return (b.strip() or ar_a) if sc_a <= sc_b else (a.strip() or ar_b)
        if sc_a < 1e9:
            return b.strip() or ar_a
        if sc_b < 1e9:
            return a.strip() or ar_b
    return ""


def _item_artist(it):
    """取一首歌的歌手：已有字段 > 标题「 - 」后段"""
    return (it.get("artist") or "").strip() or _split_title(it.get("title") or "")[1]


def backfill_artists(force=False):
    """给缺歌手的歌补 artist：先全量按标题本地解析（秒级），剩下的再联网查。
    force=True 时清空重算（换过判定逻辑后用）"""
    lyr = _lyric_load()
    with LOCK:
        items = [x for ln in ("queue", "favs") for x in ENG[ln]]
        if force:
            for it in items:
                it.pop("artist", None)
    total = len(items)
    done = found = 0
    ENG["bf"] = {"done": 0, "total": total, "found": 0, "running": True}
    # 第一遍：纯本地，立刻完成（已有但不像人名的先清掉重算）
    for it in items:
        if it.get("artist") and not _artist_ok(it["artist"]):
            it.pop("artist", None)
        if not it.get("artist"):
            it["artist"] = _artist_offline(it.get("title") or "")
        if it.get("artist"):
            found += 1
    ENG["bf"] = {"done": total, "total": total, "found": found, "running": True}
    save()
    # 第二遍：只处理还没歌手的，先联网查（QQ 音乐为主），联网也没结果才翻歌词缓存兜底
    skipped = 0
    for it in items:
        if it.get("artist"):
            continue
        if not it.get("artist"):
            try:
                it["artist"] = _pick_artist(it.get("title") or "", it.get("dur") or 0)
            except Exception:
                pass
        if not it.get("artist"):
            nm = _split_title(it.get("title") or "")[0]
            if nm:
                for v in lyr.values():
                    if (isinstance(v, dict) and v.get("artist") and _artist_ok(v["artist"])
                            and _norm_name(v.get("name")) == _norm_name(nm)):
                        it["artist"] = _clean_artist(v["artist"])
                        break
        if it.get("artist"):
            found += 1
        ENG["bf"] = {"done": total, "total": total, "found": found, "running": True}
        time.sleep(0.3)
    ENG["bf"] = {"done": total, "total": total, "found": found, "running": False,
                 "skipped": skipped}
    ENG["msg"] = "歌手名已补：%d / %d 首" % (found, total)
    save()


def _lrc_parse(text):
    """LRC / 纯文本 -> [[秒, 行]]"""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.findall(r"\[(\d{1,2}):(\d{1,2})(?:[\.:](\d{1,3}))?\]", line)
        body = re.sub(r"\[\d{1,2}:\d{1,2}(?:[\.:]\d{1,3})?\]", "", line).strip()
        if not m:
            continue
        if not body:
            continue
        for mm, ss, ms in m:
            sec = int(mm) * 60 + int(ss) + (int((ms or "0").ljust(3, "0")) / 1000.0)
            out.append([round(sec, 2), body])
    out.sort(key=lambda x: x[0])
    return out


def _http_json(url, timeout=12, headers=None):
    h = {"User-Agent": UA_PC, "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace"))


def lyric_get(bvid, cid, title, netid="", src="auto", refresh=False):
    key = ("ne:%s" % netid) if netid else ("%s:%s" % (bvid or "", cid or "0"))
    db = _lyric_load()
    if refresh:                       # 校准：丢掉这首歌的本地缓存，强制重新拉
        try:
            db.pop(key, None)
            _lyric_save(db)
        except Exception:
            pass
    if key in db and src in ("auto", db[key].get("source", "")):
        r = dict(db[key])
        r["lines"] = [[t, to_simplified(x)] for t, x in r.get("lines", [])]
        r["ok"] = True
        r["cached"] = True
        return r
    name, artist = _split_title(title)
    res = {"ok": False, "lines": [], "source": "", "name": name, "artist": artist}
    def _fin(lines, source):
        lines = [[t, to_simplified(x)] for t, x in lines]
        db[key] = {"lines": lines, "source": source, "name": name, "artist": artist}
        _lyric_save(db)
        res.update(ok=True, lines=lines, source=source)
        return res

    if netid and src in ("auto", "netease"):     # 网易云条目：直接按 id 取歌词，最准
        try:
            d = _http_json("https://music.163.com/api/song/lyric?os=pc&id=%s&lv=-1&kv=-1&tv=-1" % netid,
                           headers={"Referer": "https://music.163.com/"})
            lines = _lrc_parse((d.get("lrc") or {}).get("lyric") or "")
            if lines:
                return _fin(lines, "netease")
        except Exception:
            pass
    # 1) lrclib（开源库，免密钥）
    tries = []
    if name and artist:
        tries.append({"track_name": name, "artist_name": artist})
        tries.append({"q": "%s %s" % (name, artist)})
    if name:
        tries.append({"track_name": name})
        tries.append({"q": name})
    if src in ("auto", "lrclib"):
      for qs in tries:
        try:
            u = "https://lrclib.net/api/search?" + urllib.parse.urlencode(qs)
            for hit in _http_json(u)[:5]:
                lrc = hit.get("syncedLyrics") or ""
                lines = _lrc_parse(lrc)
                if lines:
                    name = hit.get("trackName") or name
                    artist = hit.get("artistName") or artist
                    return _fin(lines, "lrclib")
        except Exception:
            pass
    # 2) 网易云兜底
    if not res["ok"] and name:
        try:
            q = urllib.parse.quote("%s %s" % (name, artist))
            s = _http_json("https://music.163.com/api/search/get/web?s=%s&type=1&limit=5" % q,
                           headers={"Referer": "https://music.163.com/"})
            for song in (s.get("result") or {}).get("songs") or []:
                sid = song.get("id")
                d = _http_json("https://music.163.com/api/song/lyric?os=pc&id=%s&lv=-1&kv=-1&tv=-1" % sid,
                               headers={"Referer": "https://music.163.com/"})
                lines = _lrc_parse((d.get("lrc") or {}).get("lyric") or "")
                if len(lines) >= 5:            # 少于 5 行多半是搜索匹配错歌（只剩作曲/作词行）
                    res.update(ok=True, lines=lines, source="netease",
                               name=song.get("name") or name, artist=artist)
                    break
        except Exception:
            pass
    if res["ok"]:
        db[key] = {"lines": res["lines"], "source": res["source"],
                   "name": res["name"], "artist": res["artist"]}
        _lyric_save(db)
    return res


def _use_device(d):
    """把探测到（或手工指定）的设备设为当前投放目标，连控制地址一起落盘"""
    DEV["ip"] = d.get("ip") or DEV.get("ip")
    DEV["name"] = d.get("name") or d.get("ip") or ""
    DEV["model"] = d.get("model") or ""
    DEV["loc"] = d.get("loc") or ""
    DEV["avt"] = d.get("avt") or ""
    DEV["rcv"] = d.get("rcv") or ""
    DEV["udn"] = d.get("udn") or ""
    _save_dev()
    ENG["device"] = "%s (%s)" % (DEV["name"], DEV["ip"])
    return DEV


def discover(force=False):
    """找可投放的 DLNA 渲染器：手动配置优先，否则 SSDP 嗅探"""
    if DEV["ip"] and not force:
        return DEV["ip"]
    if CFG.get("device_ip") and not force:
        DEV["ip"] = CFG["device_ip"]
        DEV["name"] = CFG.get("device_name") or CFG["device_ip"]
        ENG["device"] = "%s (%s)" % (DEV["name"], DEV["ip"])
        return DEV["ip"]
    cands = ssdp_find()
    pick = None
    want = (CFG.get("device_name") or "").lower()
    if want:
        for c in cands:
            if want in (c["name"] or "").lower():
                pick = c
                break
    if not pick:                            # 上次用过的那台还在，就继续用它
        for c in cands:
            if DEV.get("udn") and c.get("udn") == DEV["udn"]:
                pick = c
                break
    if not pick:
        for c in cands:                     # 认识的名字优先，其余直接取第一个
            nm = (c["name"] or "").lower()
            if "小爱" in c["name"] or "xiaoai" in nm or "speaker" in nm or "sound" in nm:
                pick = c
                break
    if not pick and cands:
        pick = cands[0]
    if pick:
        _use_device(pick)
        return DEV["ip"]
    raise RuntimeError("没找到可投放的 DLNA 设备")


_DEVLIST_AT = 0.0
_DEVLIST = []


def devices_payload(force=False, timeout=4.0):
    """扫描到的可投放设备清单（10 秒内复用，避免每次开面板都干等 SSDP）"""
    global _DEVLIST_AT, _DEVLIST
    if force or not _DEVLIST or time.time() - _DEVLIST_AT > 10:
        _DEVLIST = ssdp_find(timeout)
        _DEVLIST_AT = time.time()
    cur = {"ip": DEV.get("ip") or "", "name": DEV.get("name") or "", "model": DEV.get("model") or ""}
    out, seen = [], set()
    for d in _DEVLIST:
        out.append({"ip": d["ip"], "name": d["name"], "model": d["model"],
                    "avt": bool(d.get("avt")), "cur": bool(cur["ip"]) and d["ip"] == cur["ip"]})
        seen.add(d["ip"])
    if cur["ip"] and cur["ip"] not in seen:      # 当前这台这次没应答也列出来，否则用户以为丢了
        out.insert(0, {"ip": cur["ip"], "name": cur["name"], "model": cur["model"],
                       "avt": bool(DEV.get("avt")), "cur": True, "stale": True})
    return {"ok": True, "cur": cur, "list": out}


def soap(action, body="", sid="AVTransport", to=8):
    ip = discover()
    mt = "urn:schemas-upnp-org:service:%s:1" % sid
    url = DEV.get("avt") if sid == "AVTransport" else (
        DEV.get("rcv") if sid == "RenderingControl" else "")
    if not url:                             # 老配置没存控制地址：按小米音箱的老路径兜底
        url = "http://%s:9999/%s/control" % (ip, sid)
    xml = ('<?xml version="1.0"?><s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" '
           'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><u:%s xmlns:u="%s">%s</u:%s>'
           '</s:Body></s:Envelope>' % (action, mt, body, action))
    req = urllib.request.Request(url, data=xml.encode("utf-8"),
                                 headers={"Content-Type": 'text/xml; charset="utf-8"',
                                          "SOAPAction": '"%s#%s"' % (mt, action)})
    try:
        return urllib.request.urlopen(req, timeout=to).read().decode("utf-8", "replace")
    except urllib.error.URLError:
        DEV["ip"] = None
        raise


def get_volume():
    try:
        r = soap("GetVolume", "<InstanceID>0</InstanceID><Channel>Master</Channel>",
                 sid="RenderingControl")
        m = re.search(r"<CurrentVolume>(\d+)</CurrentVolume>", r)
        if m:
            ENG["volume"] = int(m.group(1))
            return ENG["volume"]
    except Exception:
        pass
    return ENG["volume"]


def set_volume(v):
    v = max(0, min(100, int(v)))
    soap("SetVolume", "<InstanceID>0</InstanceID><Channel>Master</Channel>"
                      "<DesiredVolume>%d</DesiredVolume>" % v, sid="RenderingControl")
    ENG["volume"] = v
    return v


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def xml_esc(s):
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&apos;"))


def media_url(item):
    return "http://%s:%d/f/%s" % (local_ip(), PORT, os.path.basename(cache_path(item)))


def direct_url(item):
    """试拉 2 字节：不带 Referer/Cookie 也能拿到 200/206 的源才适合直投（音箱不会带这些头）。"""
    last = None
    try:
        cands = stream_candidates(item)
    except Exception as e:
        ENG["msg"] = "取直链失败：%s" % e
        return ""
    for u, kind, bw in cands:
        if not u:
            continue
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Linux/5.10 UPnP/1.0 DLNADOC/1.50"})
            req.add_header("Range", "bytes=0-1")
            r = urllib.request.urlopen(req, timeout=10)
            code = r.getcode(); r.close()
            if code in (200, 206):
                return u
        except Exception as e:
            last = e
    if last is not None:
        ENG["msg"] = "这个源不让直投（要鉴权头），自动改走下载"
    return ""


def play_item(item, bust=False):
    url = ""
    eqon = eq_active()
    if not eqon and (ENG.get("push") or "download") == "direct":
        url = direct_url(item)
    if not url:
        if eqon:
            try:
                eqp = ensure_eq(item)
                if eqp:
                    url = "http://%s:%d/fe/%s" % (local_ip(), PORT, os.path.basename(eqp))
            except Exception as e:
                ENG["msg"] = "均衡器处理失败，改放原音：%s" % e
        if not url:
            ensure_file(item)
            url = media_url(item)
    if bust:
        url += "?t=%d" % int(time.time())
    didl = ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="1" parentID="0" restricted="1"><dc:title>%s</dc:title>'
            '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
            '<res protocolInfo="http-get:*:audio/mp4:*">%s</res></item></DIDL-Lite>'
            % (xml_esc(item["title"]), xml_esc(url)))
    soap("Stop", "<InstanceID>0</InstanceID>")
    soap("SetAVTransportURI", "<InstanceID>0</InstanceID><CurrentURI>%s</CurrentURI>"
         "<CurrentURIMetaData>%s</CurrentURIMetaData>" % (xml_esc(url), xml_esc(didl)))
    soap("Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    ENG["resume_pos"] = ""


def get_pos():
    r = soap("GetPositionInfo", "<InstanceID>0</InstanceID>")
    rel = re.search(r"<RelTime>(.*?)</RelTime>", r)
    dur = re.search(r"<TrackDuration>(.*?)</TrackDuration>", r)
    return (rel.group(1) if rel else "", dur.group(1) if dur else "")


def get_state_remote():
    r = soap("GetTransportInfo", "<InstanceID>0</InstanceID>")
    m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", r)
    return m.group(1) if m else "?"


def hms2s(v):
    try:
        p = [int(x) for x in v.split(":")]
        return p[0] * 3600 + p[1] * 60 + p[2]
    except Exception:
        return 0


def fmt(s):
    s = int(max(0, s))
    return "%d:%02d" % (s // 60, s % 60)


CCDEF = {"mode": "lru", "n": 12, "cap": 3000}
CC_MODES = ("keep", "lru", "after", "cap")


def cc_cfg():
    """缓存策略：keep 全留 | lru 留最近 n 首 | after 播完即删 | cap 超 cap(MB) 删旧的"""
    c = dict(CCDEF)
    src = ENG.get("cache") or {}
    if src.get("mode") in CC_MODES:
        c["mode"] = src["mode"]
    for k, lo, hi in (("n", 1, 300), ("cap", 200, 40000)):
        try:
            c[k] = max(lo, min(hi, int(src.get(k))))
        except Exception:
            pass
    return c


# ---------------------------------------------------------------- 保活（按需唤醒锁）
# 判据只用实测信号：/f/ 有请求 = 真在供流；ENG.dl 非空 = 真在下载。
# 两者都没有、或已过 idle 秒没人拉流 -> 立刻释放，绝不常驻。
KL_NAME = os.environ.get("MUSIC_KL_NAME", "zuk-music")
KL_LOCK = "/sys/power/wake_lock"
KL_UNLOCK = "/sys/power/wake_unlock"
KLDEF = {"mode": "auto", "idle": 120}          # auto 按需 | always 常开 | off 关闭
KL = {"on": False, "since": 0.0, "last_stream": 0.0, "on_count": 0, "err": "", "why": ""}


def kl_cfg():
    c = dict(KLDEF)
    src = ENG.get("keepalive") or {}
    if src.get("mode") in ("auto", "always", "off"):
        c["mode"] = src["mode"]
    try:
        c["idle"] = max(30, min(3600, int(src.get("idle"))))
    except Exception:
        pass
    return c


def kl_avail():
    if os.name == "nt":
        return True                      # Windows：走 SetThreadExecutionState
    try:
        return os.access(KL_LOCK, os.W_OK) and os.access(KL_UNLOCK, os.W_OK)
    except Exception:
        return False


def _win_keep_awake(on):
    """Windows：阻止系统睡眠/息屏（SetThreadExecutionState 是本线程生效，故由引擎线程调）"""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


def kl_apply(on, why=""):
    """写 wake_lock/wake_unlock；幂等；失败只记 err 不抛"""
    if on == KL["on"]:
        if why:
            KL["why"] = why
        return KL["on"]
    try:
        if os.name == "nt":
            if not _win_keep_awake(on):
                raise OSError("SetThreadExecutionState 失败")
        else:
            with open(KL_LOCK if on else KL_UNLOCK, "w") as f:
                f.write(KL_NAME + "\n")
        KL["on"] = on
        KL["since"] = time.time() if on else 0.0
        if on:
            KL["on_count"] += 1
        KL["err"] = ""
        KL["why"] = why
    except Exception as e:
        KL["err"] = str(e)[:90]
    return KL["on"]


def kl_mark_stream():
    KL["last_stream"] = time.time()


def kl_state():
    c = kl_cfg()
    now = time.time()
    return {"mode": c["mode"], "idle": c["idle"], "on": KL["on"],
            "held_s": int(now - KL["since"]) if (KL["on"] and KL["since"]) else 0,
            "idle_s": int(now - KL["last_stream"]) if KL["last_stream"] else -1,
            "plays": KL["on_count"], "why": KL["why"],
            "available": kl_avail(), "lock": KL_NAME, "err": KL["err"]}


def kl_tick():
    """每秒一次：只在需要时持有，不需要立刻释放"""
    c = kl_cfg()
    if c["mode"] == "off":
        kl_apply(False, "已关闭")
        return
    if c["mode"] == "always":
        kl_apply(True, "常开")
        return
    if not kl_avail():
        return
    now = time.time()
    if ENG.get("dl"):
        kl_apply(True, "下载中")
        return
    if ENG.get("playing") and KL["last_stream"] and (now - KL["last_stream"] <= c["idle"]):
        kl_apply(True, "推流中")
        return
    kl_apply(False, "音箱已停" if ENG.get("playing") else "未播放")


def cache_files():
    """缓存里的成品文件，按最近使用(mtime)从新到旧"""
    out = []
    try:
        for fn in os.listdir(CACHE):
            if not (fn.endswith(".mp4") or fn.endswith(".bin")):
                continue
            p = os.path.join(CACHE, fn)
            try:
                st = os.stat(p)
            except Exception:
                continue
            out.append((fn, p, st.st_mtime, st.st_size))
    except Exception:
        pass
    out.sort(key=lambda x: x[2], reverse=True)
    return out


def cache_stats():
    fs = cache_files()
    mb = round(sum(x[3] for x in fs) / 1048576.0, 1)
    free = None
    try:
        free = round(shutil.disk_usage(CACHE).free / 1048576.0, 0)
    except Exception:
        pass
    return {"ok": True, "files": len(fs), "mb": mb, "free_mb": free, "cfg": cc_cfg()}


def gc_cache(prev=None):
    """按当前策略清理缓存。prev=刚播完那首的文件名；正在放/下一首永远不删。"""
    c = cc_cfg()
    protect = set()
    with LOCK:
        q, idx = ENG["queue"], ENG.get("index", -1)
        if 0 <= idx < len(q):
            try:
                protect.add(os.path.basename(cache_path(q[idx])))
            except Exception:
                pass
            if ENG.get("mode") != "single" and idx + 1 < len(q):
                try:
                    protect.add(os.path.basename(cache_path(q[idx + 1])))
                except Exception:
                    pass
    fs = cache_files()
    removed, freed = 0, 0

    def rm(p):
        nonlocal removed, freed
        try:
            sz = os.path.getsize(p)
        except Exception:
            sz = 0
        try:
            os.remove(p)
            removed += 1
            freed += sz
        except Exception:
            pass
        try:
            base = os.path.splitext(os.path.basename(p))[0]
            for fn in os.listdir(EQDIR):
                if fn.startswith(base + ".eq"):
                    try:
                        os.remove(os.path.join(EQDIR, fn))
                    except Exception:
                        pass
        except Exception:
            pass

    # 半截文件：超过 1 小时没人动的 .part
    try:
        for fn in os.listdir(CACHE):
            if fn.endswith(".part"):
                p = os.path.join(CACHE, fn)
                try:
                    if time.time() - os.path.getmtime(p) > 3600:
                        rm(p)
                except Exception:
                    pass
    except Exception:
        pass

    # 正在放/下一首刷新 mtime，让"最近使用"排序准
    for fn, p, mt, sz in fs:
        if fn in protect:
            try:
                os.utime(p, None)
            except Exception:
                pass

    if c["mode"] == "after":
        for fn, p, mt, sz in fs:
            if fn not in protect:
                rm(p)
    elif c["mode"] == "lru":
        kept = [x for x in fs if x[0] in protect]
        rest = [x for x in fs if x[0] not in protect]
        room = max(0, int(c["n"]) - len(kept))
        for fn, p, mt, sz in rest[room:]:
            rm(p)
    elif c["mode"] == "cap":
        total = sum(x[3] for x in fs) / 1048576.0
        cap = float(c["cap"])
        for fn, p, mt, sz in fs:
            if total <= cap:
                break
            if fn in protect:
                continue
            rm(p)
            total -= sz / 1048576.0
    # keep：只清半截文件，成品一个不删

    out = cache_stats()
    out.update({"removed": removed, "freed_mb": round(freed / 1048576.0, 1)})
    return out


# ---------------------------------------------------------------- 扫码登录
def login_start():
    d = http_get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
                 "?source=main-fe-site-header")
    if d.get("code") != 0:
        raise RuntimeError("生成二维码失败：%s" % d.get("message"))
    QR["key"] = d["data"]["qrcode_key"]
    QR["ts"] = time.time()
    return {"url": d["data"]["url"], "key": QR["key"]}


def login_poll(key):
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    url = ("https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
           "?qrcode_key=%s&source=main-fe-site-header" % urllib.parse.quote(key))
    r = op.open(urllib.request.Request(url, headers={
        "User-Agent": UA_PC, "Referer": "https://www.bilibili.com/"}), timeout=15)
    d = json.loads(r.read().decode("utf-8", "replace"))
    data = d.get("data") or {}
    code = data.get("code")
    if code == 0:
        got = {}
        for c in cj:
            if c.name in ("SESSDATA", "bili_jct", "DedeUserID"):
                got[c.name] = c.value
        if not got.get("SESSDATA"):
            # 从 Set-Cookie 原始头里再抠一次
            for raw in r.headers.get_all("Set-Cookie") or []:
                m = re.search(r"SESSDATA=([^;]+)", raw)
                if m:
                    got["SESSDATA"] = urllib.parse.unquote(m.group(1))
                for k in ("bili_jct", "DedeUserID"):
                    m2 = re.search(k + r"=([^;]+)", raw)
                    if m2:
                        got[k] = m2.group(1)
        if got.get("SESSDATA"):
            AUTHD.update(got)
            save_auth()
            for fn in os.listdir(CACHE):
                if fn.endswith(".mp4") or fn.endswith(".part"):
                    try:
                        os.remove(os.path.join(CACHE, fn))
                    except Exception:
                        pass
            try:
                nav = http_get("https://api.bilibili.com/x/web-interface/nav", with_cookie=True)
                ENG["uname"] = (nav.get("data") or {}).get("uname") or "已登录"
            except Exception:
                ENG["uname"] = "已登录"
            return {"ok": True, "uname": ENG["uname"]}
        return {"ok": False, "code": -1, "msg": "登录成功但没拿到 Cookie"}
    msgmap = {86101: "等待扫码", 86090: "已扫码，请在手机上确认", 86038: "二维码已过期"}
    return {"ok": False, "code": code, "msg": msgmap.get(code, "状态 %s" % code)}


# ---------------------------------------------------------------- 引擎
# ---------------------------------------------------------------- 预下载（提前拉到缓存，点播放不等）
def prefetch_queue(n=1, from_current=False):
    """把接下来的 n 首提前下载进缓存；已缓存好的自动跳过。
    默认从下一首算起（没在播放就从队列第一首），from_current=True 时含当前曲。"""
    with LOCK:
        q = ENG.get("queue") or []
        if not q:
            return {"ok": False, "error": "待播放列表是空的"}
        if (ENG.get("pf") or {}).get("running"):
            return {"ok": True, "running": True, "pf": ENG.get("pf")}
        try:
            n = max(1, min(5, int(n or 1)))
        except Exception:
            n = 1
        idx = ENG.get("index", -1)
        if from_current and 0 <= idx < len(q):
            start = idx
        elif 0 <= idx < len(q):
            start = (idx + 1) % len(q)
        else:
            start = 0
        items = [dict(q[(start + i) % len(q)]) for i in range(min(n, len(q)))]
    todo = []
    for it in items:
        try:
            cp = cache_path(it)
            if (os.path.exists(cp) and os.path.getsize(cp) > 10240
                    and (not eq_active() or os.path.exists(eq_path(it)))):
                continue
        except Exception:
            pass
        todo.append(it)
    ENG["pf"] = {"running": bool(todo), "done": 0, "total": len(todo),
                 "title": (todo[0].get("title") if todo else ""), "err": ""}
    if not todo:
        ENG["msg"] = "接下来 %d 首都已经在缓存里了" % len(items)
        save()
        return {"ok": True, "done": 0, "total": 0, "cached": len(items)}

    def _go():
        done, err = 0, ""
        for it in todo:
            ENG["pf"]["title"] = it.get("title", "")
            try:
                ensure_file(it)
                if eq_active():
                    ensure_eq(it)
                done += 1
            except Exception as e:
                err = ("%s：%s" % (it.get("title", ""), e))[:120]
            ENG["pf"]["done"] = done
            ENG["pf"]["err"] = err
        ENG["pf"]["running"] = False
        ENG["pf"]["title"] = ""
        ENG["msg"] = ("预下载完成：%d / %d 首" % (done, len(todo))) if not err else ("预下载出错：%s" % err)
        save()
    threading.Thread(target=_go, daemon=True).start()
    return {"ok": True, "started": True, "total": len(todo), "cached": len(items) - len(todo),
            "titles": [x.get("title") for x in todo]}


class Engine(threading.Thread):
    daemon = True

    def __init__(self):
        super().__init__()
        self.cmds = []
        self.cv = threading.Condition()
        self.started_at = 0.0

    def push(self, name, **kw):
        with self.cv:
            self.cmds.append((name, kw))
            self.cv.notify()

    def run(self):
        while True:
            with self.cv:
                if not self.cmds:
                    self.cv.wait(1.0)
                batch, self.cmds = self.cmds, []
            for name, kw in batch:
                try:
                    getattr(self, "do_" + name)(**kw)
                except Exception as e:
                    ENG["msg"] = "出错：%s" % e
            if True:
                try:
                    self.monitor()
                except Exception as e:
                    ENG["msg"] = "监控异常：%s" % e
            try:
                kl_tick()
            except Exception:
                pass

    def do_play_index(self, index=None):
        with LOCK:
            if index is None:
                index = ENG["index"]
            if not ENG["queue"]:
                ENG["msg"] = "待播放歌单是空的"
                return
            index = max(0, min(len(ENG["queue"]) - 1, index))
            prevfn = None
            if 0 <= ENG["index"] < len(ENG["queue"]) and ENG["index"] != index:
                try:
                    prevfn = os.path.basename(cache_path(ENG["queue"][ENG["index"]]))
                except Exception:
                    prevfn = None
            ENG["index"] = index
            item = dict(ENG["queue"][index])
        ENG["msg"] = "正在准备：%s" % item["title"]
        ENG["playing"] = False
        try:
            play_item(item)
        except Exception as e:
            ENG["msg"] = "推送失败：%s" % e
            return
        ENG["playing"] = True
        ENG["paused"] = False
        self.started_at = time.time()
        ENG["cur_pos"] = "00:00:00"
        ENG["cur_dur"] = item.get("dur", 0)
        ENG["msg"] = ""
        save()
        if (ENG.get("push") or "download") == "download":   # 直投不预下载
            self.do_prefetch()
        try:
            gc_cache(prev=prevfn)
        except Exception:
            pass

    def do_next(self):
        with LOCK:
            if not ENG["queue"]:
                return
            idx, mode, n = ENG["index"], ENG["mode"], len(ENG["queue"])
            if mode == "single":
                nxt = idx
            elif mode == "shuffle":
                nxt = random.randrange(n) if n > 1 else idx
            else:
                nxt = idx + 1
                if nxt >= n:
                    if mode == "once":
                        ENG["playing"] = False
                        ENG["msg"] = "歌单播完了"
                        return
                    nxt = 0
        self.do_play_index(index=nxt)

    def do_prev(self):
        with LOCK:
            if not ENG["queue"]:
                return
            nxt = ENG["index"] - 1
            if nxt < 0:
                nxt = len(ENG["queue"]) - 1
        self.do_play_index(index=nxt)

    def do_pause(self):
        try:
            soap("Pause", "<InstanceID>0</InstanceID>")
        except Exception as e:
            ENG["msg"] = "暂停失败：%s" % e
        ENG["playing"] = False
        ENG["paused"] = True
        ENG["resume_pos"] = ENG.get("cur_pos") or ENG.get("resume_pos") or "00:00:00"

    def do_resume(self):
        """小爱 Pause 的真相（2026-12-19 实测，别再改回去）：
        Pause 后设备转 STOPPED、单发 Play 完全不动，
        **但只要发一个 Seek 到当前秒数，它就真的接着播**——不重推、不重新缓冲、不从头上重播。
        所以「继续」= Seek(cur+1) + 把监控恢复，1 秒内出声。"""
        if not (0 <= ENG["index"] < len(ENG["queue"])):
            ENG["msg"] = "没有可继续的曲目"
            return
        base = hms2s(ENG.get("resume_pos") or ENG.get("cur_pos") or "00:00:00")
        if base < 1:
            base = hms2s(ENG.get("cur_pos") or "00:00:00")
        print("[resume] base=%s idx=%s" % (base, ENG["index"]), flush=True)
        ok = False
        for _ in range(3):
            try:
                soap("Seek", "<InstanceID>0</InstanceID><Unit>REL_TIME</Unit>"
                             "<Target>%s</Target>" % time.strftime("%H:%M:%S", time.gmtime(int(base) + 1)))
                print("[resume] seek->%s" % (int(base) + 1), flush=True)
            except Exception:
                pass
            for _ in range(3):
                time.sleep(0.5)
                try:
                    p1 = hms2s(get_pos()[0])
                    print("[resume] pos %s (target base %s)" % (p1, base), flush=True)
                    if p1 >= base:                 # 位置已跳到目标附近即算继续成功
                        ok = True
                        break
                except Exception as e:
                    print("[resume] err %r" % e, flush=True)
            if ok:
                break
        self.started_at = time.time() - base
        ENG["playing"] = True
        ENG["paused"] = False
        ENG["cur_pos"] = time.strftime("%H:%M:%S", time.gmtime(int(base)))
        ENG["resume_pos"] = ""
        ENG["msg"] = "" if ok else "小爱没响应，请再点一次继续"

    def do_stop(self):
        ENG["playing"] = False
        ENG["paused"] = False
        try:
            soap("Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass
        ENG["msg"] = "已停止"

    def do_prefetch(self):
        """播放时顺手把下一首备好（真正的下载在后台线程，不阻塞切歌）"""
        try:
            prefetch_queue(1, from_current=False)
        except Exception:
            pass

    def monitor(self):
        with LOCK:
            if not ENG["queue"] or ENG["index"] < 0:
                return
            item = ENG["queue"][ENG["index"]]
        dur = item.get("dur") or 0
        elapsed = time.time() - self.started_at
        pos = int(elapsed)
        try:
            rel, d = get_pos()
            if rel:
                ENG["cur_pos"] = rel
                pos = hms2s(rel)
            if d and hms2s(d) > 0:
                dur = hms2s(d)
        except Exception:
            pass
        ENG["cur_dur"] = dur
        su = ENG.get("sleep_until") or 0
        if su and time.time() >= su:
            with LOCK:
                ENG["sleep_until"] = 0
                ENG["sleep_min"] = 0
            try:
                ENGINE.do_pause()
            except Exception:
                pass
            ENG["playing"] = False
            ENG["paused"] = True
            ENG["msg"] = "定时停止：已暂停播放"
            save()
        if ENG["playing"] and dur > 0 and (pos >= dur - 2 or elapsed >= dur + 4):
            ENG["playing"] = False
            self.do_next()



# ---------------------------------------------------------------- 按需唤醒
# 设计：小监听器握着 18085 的 listening socket 等连接；一有连接就把该 socket
# 原样交给主服务（不 accept、不代理，零额外延迟）；主服务闲置超时再把 socket 交回监听器。
OD_LAST = [time.time()]
OD_STREAM = [0]
OD_STREAM_TS = [0.0]       # 最近一次流有真实进展的时间（防长连接挂着让服务永不休眠）
OD_LOCK = threading.Lock()
SRV_SOCK = None


def od_cfg():
    try:
        with LOCK:
            c = dict(ENG.get("ondemand") or {})
    except Exception:
        c = {}
    return {"on": bool(c.get("on")), "idle": int(c.get("idle") or 900)}


def od_on():
    return od_cfg()["on"] or os.environ.get("DLNA_ONDEMAND") == "1"


def od_touch():
    OD_LAST[0] = time.time()


def od_stream(delta):
    with OD_LOCK:
        OD_STREAM[0] = max(0, OD_STREAM[0] + delta)
        OD_STREAM_TS[0] = time.time()
        OD_LAST[0] = time.time()


def od_busy():
    """正在放歌、下载、或在给音箱吐文件时不许睡。
    流判据带心跳：连接挂着但连续 60 秒没在真传数据（<2KB/s），就不算忙（防僵尸长连接挡住休眠）。"""
    if OD_STREAM[0] > 0 and time.time() - OD_STREAM_TS[0] < 60:
        return True
    if ENG.get("playing") or ENG.get("dl") or (ENG.get("pf") or {}).get("running"):
        return True
    return False


def od_state():
    c = od_cfg()
    return {"on": bool(c["on"] or os.environ.get("DLNA_ONDEMAND") == "1"),
            "idle": c["idle"], "serving": True, "streams": OD_STREAM[0],
            "last_req": int(time.time() - OD_LAST[0])}


def go_sleep():
    """把监听 socket 交给一个新的休眠监听器，自己退出"""
    save()
    s = SRV_SOCK
    if s is None:
        return
    fd = s.fileno()
    env = dict(os.environ)
    env.pop("LISTEN_FD", None)
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--sleep", "--fd", str(fd)],
                     env=env, pass_fds=(fd,), close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    time.sleep(0.6)
    sys.stderr.write("闲置 %ds 无访问 → 转休眠监听器\n" % od_cfg()["idle"])
    os._exit(0)


def od_tick():
    while True:
        time.sleep(15)
        try:
            if not od_on():
                continue
            if od_busy():
                od_touch()
                continue
            if time.time() - OD_LAST[0] < od_cfg()["idle"]:
                continue
            go_sleep()
        except Exception as e:
            sys.stderr.write("休眠失败：%s\n" % e)


def sleep_main(fd=None):
    """休眠态：只占端口，不加载引擎"""
    if fd is None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        while True:
            try:
                s.bind(("0.0.0.0", PORT))
                s.listen(32)
                break
            except OSError as e:
                sys.stderr.write("监听器 bind 重试：%s\n" % e)
                time.sleep(3)
    else:
        s = socket.socket(fileno=fd)
        try:
            s.listen(32)
        except Exception:
            pass
    sys.stderr.write("sleeping %d\n" % PORT)
    while True:
        try:
            r, _, _ = select.select([s], [], [])
        except Exception:
            time.sleep(0.5)
            continue
        if r:
            break
    env = dict(os.environ)
    env["LISTEN_FD"] = str(s.fileno())
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve"],
                         env=env, pass_fds=(s.fileno(),), close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr,
                         start_new_session=True)
    except Exception as e:
        sys.stderr.write("唤醒失败：%s\n" % e)
        time.sleep(3)
        return
    time.sleep(0.5)
    os._exit(0)


# ---------------------------------------------------------------- HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ZUKMusic/2.0"

    def log_message(self, fmt_, *args):
        od_touch()
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt_ % args))

    def _send(self, body, ctype, code=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", code,
                   {"Access-Control-Allow-Origin": "*"})

    def _file(self, path, ctype="audio/mp4"):
        od_stream(1)
        try:
            self._file_inner(path, ctype)
        finally:
            od_stream(-1)

    def _file_inner(self, path, ctype="audio/mp4"):
        if not os.path.isfile(path):
            self.send_error(404)
            return
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end, code = 0, size - 1, 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = int(m.group(2))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(131072, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                    od_stream(0)                     # 心跳：告诉休眠判据「还在真传数据」
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def _state(self):
        with LOCK:
            q = [dict(x) for x in ENG["queue"]]
            fv = [dict(x) for x in ENG["favs"]]
            qt = [dict(x) for x in ENG["qtrash"]]
            ft = [dict(x) for x in ENG["ftrash"]]
            idx = ENG["index"]
        cur = q[idx] if 0 <= idx < len(q) else None
        return {
            "queue": q, "favs": fv, "qtrash": qt, "ftrash": ft,
            "index": idx, "mode": ENG["mode"],
            "playing": ENG["playing"], "paused": ENG["paused"],
            "pos": ENG["cur_pos"], "pos_sec": hms2s(ENG["cur_pos"]), "pos_ts": time.time(),
            "dur": fmt(ENG["cur_dur"]) if ENG["cur_dur"] else "0:00",
            "msg": ENG["msg"], "device": DEV["name"] or ENG["device"],
            "host": local_ip(), "cur": cur,
            "devip": DEV.get("ip") or "",
            "devname": (DEV.get("name") or "").strip(),
            "devmodel": (DEV.get("model") or "").strip(),
            "devctl": bool(DEV.get("avt")),
            "bf": ENG.get("bf") or {},
            "sleep_left": max(0, int(ENG.get("sleep_until", 0) - time.time())) if ENG.get("sleep_until") else 0,
            "sleep_min": ENG.get("sleep_min", 0),
            "volume": ENG["volume"], "logged": logged_in(), "uname": ENG["uname"],
            "quality": ENG["quality"], "dl": ENG.get("dl"), "cache": cc_cfg(), "od": od_state(),
            "pf": ENG.get("pf") or {},
            "keepalive": kl_state(), "push": ENG.get("push") or "download",
            "eq": eq_cfg(), "eq_ffmpeg": eq_ffmpeg(),
        }

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path
        if p in ("/", "/index.html"):
            self._send(PAGE, "text/html; charset=utf-8")
            return
        if p == "/qrcode.js":
            if os.path.isfile(QRJS):
                self._file(QRJS, "application/javascript; charset=utf-8")
            else:
                self.send_error(404)
            return
        if p == "/api/lyric":
            q = urllib.parse.parse_qs(u.query)
            try:
                self._json(lyric_get((q.get("bvid") or [""])[0],
                                     (q.get("cid") or ["0"])[0],
                                     (q.get("title") or [""])[0],
                                     (q.get("netid") or [""])[0],
                                     (q.get("src") or ["auto"])[0],
                                     (q.get("refresh") or ["0"])[0] in ("1", "true")))
            except Exception as e:
                self._json({"ok": False, "lines": [], "error": str(e)})
            return
        if p == "/api/state":
            try:
                get_volume()
            except Exception:
                pass
            self._json(self._state())
            return
        if p == "/api/login/poll":
            q = urllib.parse.parse_qs(u.query)
            key = (q.get("key") or [QR["key"]])[0]
            try:
                self._json(login_poll(key))
            except Exception as e:
                self._json({"ok": False, "msg": "轮询失败：%s" % e})
            return
        if p.startswith("/fe/"):
            kl_mark_stream()
            self._file(os.path.join(EQDIR, os.path.basename(p[4:])), "audio/mp4")
            return
        if p.startswith("/f/") and p.endswith(".bin"):
            kl_mark_stream()
            self._file(os.path.join(CACHE, os.path.basename(p)), "audio/mpeg")
            return
        if p.startswith("/f/"):
            kl_mark_stream()
            self._file(os.path.join(CACHE, os.path.basename(p[3:])), "audio/mp4")
            return
        if p == "/api/keepalive":
            self._json(kl_state())
            return
        if p == "/api/cache":
            try:
                self._json(cache_stats())
            except Exception as e:
                self._json({"ok": False, "error": str(e)})
            return
        if p == "/api/device":
            self._json({"cands": [{"ip": c["ip"], "name": c["name"]} for c in ssdp_find(2.5)]})
            return
        if p == "/api/devices":
            self._json(devices_payload(force=("fresh=1" in (self.path or ""))))
            return
        self.send_error(404)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}
        p = u.path
        try:
            if p == "/api/auth/import":
                got = {k: (body.get(k) or "") for k in ("SESSDATA", "bili_jct", "DedeUserID")}
                if not got.get("SESSDATA"):
                    self._json({"ok": False, "error": "缺 SESSDATA"}); return
                AUTHD.update(got)
                save_auth()
                clear_cache()
                try:
                    nav = http_get("https://api.bilibili.com/x/web-interface/nav", with_cookie=True)
                    d = nav.get("data") or {}
                    if d.get("isLogin"):
                        ENG["uname"] = d.get("uname") or "已登录"
                        self._json({"ok": True, "uname": ENG["uname"]})
                    else:
                        self._json({"ok": False, "error": "Cookie 无效或已过期"})
                except Exception as e:
                    self._json({"ok": False, "error": "校验失败：%s" % e})
                return
            if p == "/api/auth/paste":
                txt = (body.get("text") or "").strip()
                if not txt:
                    self._json({"ok": False, "error": "内容是空的"}); return
                got = {}
                for k in ("SESSDATA", "bili_jct", "DedeUserID"):
                    m = re.search(k + r'\s*[=:]\s*"?([^";\s&]+)', txt)
                    if m:
                        got[k] = m.group(1).strip()
                if not got.get("SESSDATA"):
                    # 只贴了一个裸值
                    if "=" not in txt and ";" not in txt:
                        got["SESSDATA"] = txt.strip()
                    else:
                        self._json({"ok": False, "error": "没找到 SESSDATA"}); return
                ok_uname = None
                for variant in (got["SESSDATA"], urllib.parse.quote(got["SESSDATA"], safe="")):
                    saved = dict(got)
                    saved["SESSDATA"] = variant
                    AUTHD.update(saved)
                    try:
                        nav = http_get("https://api.bilibili.com/x/web-interface/nav", with_cookie=True)
                        d = nav.get("data") or {}
                        if d.get("isLogin"):
                            ok_uname = d.get("uname") or "已登录"
                            got["SESSDATA"] = variant
                            break
                    except Exception:
                        pass
                if not ok_uname:
                    AUTHD.update({"SESSDATA": "", "bili_jct": "", "DedeUserID": ""})
                    save_auth()
                    self._json({"ok": False, "error": "Cookie 无效或已过期，请重新复制"}); return
                AUTHD.update(got); save_auth(); clear_cache()
                ENG["uname"] = ok_uname
                self._json({"ok": True, "uname": ok_uname})
                return
            if p == "/api/add":
                r = add_from_text(body.get("text", ""), body.get("target", "queue"))
                try:
                    if r.get("ok") and (ENG.get("push") or "download") == "download":
                        # 加完歌顺手把下一首要放的备到本机，点播放就不用等
                        r["pf"] = prefetch_queue(1)
                except Exception:
                    pass
                self._json(r)
                return
            if p == "/api/prefetch":
                try:
                    n = int(body.get("n") or 1)
                except Exception:
                    n = 1
                self._json(prefetch_queue(n, from_current=bool(body.get("cur"))))
                return
            if p in ("/api/queue/remove", "/api/favs/remove"):
                ln = "queue" if p.startswith("/api/queue") else "favs"
                n = move_to_trash(ln, body_ids(body))
                self._json({"ok": True, "moved": n,
                            "trash": len(ENG["qtrash"] if ln == "queue" else ENG["ftrash"])})
                return
            if p == "/api/trash/restore":
                n = trash_restore(body.get("list") or "queue", body_ids(body))
                self._json({"ok": True, "restored": n}); return
            if p == "/api/trash/purge":
                ln = body.get("list") or "queue"
                ids = body_ids(body)
                n = trash_purge(ln, ids if ids else None)
                self._json({"ok": True, "purged": n}); return
            if p == "/api/bulk":
                ln = body.get("list") or "queue"
                act = body.get("action")
                ids = set(body_ids(body))
                n = 0
                if act == "fav" and ln == "queue":
                    with LOCK:
                        for x in ENG["queue"]:
                            if x["id"] in ids and not any(f["bvid"] == x["bvid"] and f["cid"] == x["cid"]
                                                          for f in ENG["favs"]):
                                f = dict(x)
                                f["id"] = int(time.time() * 1000) % 900000000 + len(ENG["favs"])
                                ENG["favs"].append(f); n += 1
                    save(); self._json({"ok": True, "n": n}); return
                if act == "play" and ln == "favs":
                    pos = None
                    with LOCK:
                        for x in ENG["favs"]:
                            if x["id"] not in ids:
                                continue
                            got = next((q for q in ENG["queue"]
                                        if q["bvid"] == x["bvid"] and q["cid"] == x["cid"]), None)
                            if not got:
                                got = dict(x)
                                got["id"] = int(time.time() * 1000) % 900000000 + len(ENG["queue"])
                                ENG["queue"].append(got); n += 1
                            if pos is None:
                                pos = next(i for i, q in enumerate(ENG["queue"]) if q["id"] == got["id"])
                    save()
                    if pos is not None:
                        ENGINE.push("play_index", index=pos)
                    self._json({"ok": True, "n": n, "playing": pos}); return
                self._json({"ok": False, "error": "未知批量动作"}); return
            if p == "/api/sort":
                ln = "favs" if (body.get("list") == "favs") else "queue"
                ids = body_ids(body)
                with LOCK:
                    arr = ENG[ln]
                    if ids:
                        cur = None
                        if ln == "queue" and 0 <= ENG["index"] < len(arr):
                            cur = arr[ENG["index"]].get("id")
                        pos = {i: n for n, i in enumerate(ids)}
                        tail = len(ids)
                        arr[:] = sorted(arr, key=lambda x: pos.get(x.get("id"), tail))
                        if cur is not None:      # 正在播放的那首跟着走，别串台
                            for n, x in enumerate(arr):
                                if x.get("id") == cur:
                                    ENG["index"] = n
                                    break
                _keep_index(); save()
                self._json({"ok": True, "n": len(ENG[ln]), "index": ENG["index"]}); return
            if p == "/api/queue/star":
                i = int(body.get("id") or 0)
                with LOCK:
                    it = next((x for x in ENG["queue"] if x["id"] == i), None)
                    if it and not any(f["bvid"] == it["bvid"] and f["cid"] == it["cid"] for f in ENG["favs"]):
                        f = dict(it); f["id"] = int(time.time() * 1000) % 900000000 + len(ENG["favs"])
                        ENG["favs"].append(f)
                save(); self._json({"ok": True}); return
            if p == "/api/favs/toqueue":
                i = int(body.get("id") or 0)
                with LOCK:
                    it = next((x for x in ENG["favs"] if x["id"] == i), None)
                    if it and not any(q["bvid"] == it["bvid"] and q["cid"] == it["cid"] for q in ENG["queue"]):
                        q = dict(it); q["id"] = int(time.time() * 1000) % 900000000 + len(ENG["queue"])
                        ENG["queue"].append(q)
                        if ENG["index"] < 0:
                            ENG["index"] = 0
                save(); self._json({"ok": True}); return
            if p == "/api/favs/play":
                i = int(body.get("id") or 0)
                with LOCK:
                    it = next((x for x in ENG["favs"] if x["id"] == i), None)
                    if it and not any(q["bvid"] == it["bvid"] and q["cid"] == it["cid"] for q in ENG["queue"]):
                        q = dict(it); q["id"] = int(time.time() * 1000) % 900000000 + len(ENG["queue"])
                        ENG["queue"].append(q)
                    pos = next((n for n, q in enumerate(ENG["queue"])
                                if it and q["bvid"] == it["bvid"] and q["cid"] == it["cid"]), None)
                if pos is None:
                    self._json({"ok": False, "error": "没找到这首"}); return
                ENGINE.push("play_index", index=pos)
                self._json({"ok": True}); return
            if p in ("/api/queue/clear", "/api/favs/clear"):
                ln = "queue" if p.startswith("/api/queue") else "favs"
                src = ENG[ln]
                with LOCK:
                    n = len(src)
                move_to_trash(ln, [x["id"] for x in src])
                self._json({"ok": True, "moved": n}); return
            if p == "/api/cache":
                c = cc_cfg()
                if body.get("mode") in CC_MODES:
                    c["mode"] = body["mode"]
                for k in ("n", "cap"):
                    if body.get(k) is not None:
                        try:
                            c[k] = int(body[k])
                        except Exception:
                            pass
                with LOCK:
                    ENG["cache"] = c
                save()
                try:
                    self._json(gc_cache())
                except Exception as e:
                    self._json({"ok": False, "error": str(e)})
                return
            if p == "/api/keepalive":
                c = kl_cfg()
                if body.get("mode") in ("auto", "always", "off"):
                    c["mode"] = body["mode"]
                if body.get("idle") is not None:
                    try:
                        c["idle"] = int(body["idle"])
                    except Exception:
                        pass
                with LOCK:
                    ENG["keepalive"] = c
                save()
                kl_tick()
                self._json(kl_state()); return
            if p == "/api/ondemand":
                c = od_cfg()
                if body.get("on") is not None:
                    c["on"] = bool(body["on"])
                if body.get("idle") is not None:
                    try:
                        c["idle"] = max(60, int(body["idle"]))
                    except Exception:
                        pass
                with LOCK:
                    ENG["ondemand"] = c
                save()
                od_touch()
                self._json(od_state())
                return
            if p == "/api/mode":
                m = body.get("mode")
                if m in ("list", "single", "shuffle", "once"):
                    ENG["mode"] = m; save()
                self._json({"ok": True, "mode": ENG["mode"]}); return
            if p == "/api/eq":
                cur = dict(ENG.get("eq") or {})
                preset = body.get("preset")
                if preset in EQ_PRESETS or preset == "custom":
                    cur["preset"] = preset
                for k in ("bass", "mid", "treble"):
                    if body.get(k) is not None:
                        try:
                            cur[k] = max(-10, min(10, int(float(body[k]))))
                        except Exception:
                            pass
                with LOCK:
                    ENG["eq"] = eq_cfg(cur)
                save()
                self._json({"ok": True, "eq": eq_cfg(), "ffmpeg": eq_ffmpeg()}); return
            if p == "/api/push":
                pm = body.get("push")
                if pm in ("download", "direct"):
                    ENG["push"] = pm; save()
                self._json({"ok": True, "push": ENG.get("push")}); return
            if p == "/api/quality":
                q = body.get("quality")
                if q in ("auto", "high", "std"):
                    ENG["quality"] = q; save()
                self._json({"ok": True, "quality": ENG["quality"]}); return
            if p == "/api/seek":
                try:
                    sec = max(0, int(float(body.get("sec") or 0)))
                except Exception:
                    sec = 0
                try:
                    soap("Seek", "<InstanceID>0</InstanceID><Unit>REL_TIME</Unit>"
                                "<Target>%02d:%02d:%02d</Target>" % (sec // 3600, (sec % 3600) // 60, sec % 60))
                    ENG["cur_pos"] = fmt(sec)
                    ENG["elapsed"] = time.time()
                    ENG["msg"] = "已跳到 " + fmt(sec)
                except Exception as e:
                    ENG["msg"] = "跳转失败：%s" % e
                self._json({"ok": True, "sec": sec}); return
            if p == "/api/sleep":
                try:
                    m = int(body.get("min") or 0)
                except Exception:
                    m = 0
                m = max(0, min(600, m))
                with LOCK:
                    ENG["sleep_min"] = m
                    ENG["sleep_until"] = (time.time() + m * 60) if m > 0 else 0
                save()
                self._json({"ok": True, "min": m}); return
            if p == "/api/vol":
                self._json({"ok": True, "volume": set_volume(int(body.get("v") or 0))}); return
            if p == "/api/play":
                idx = body.get("index")
                ENGINE.push("play_index", index=(int(idx) if idx is not None else None))
                self._json({"ok": True}); return
            for name in ("next", "prev", "pause", "resume", "stop"):
                if p == "/api/" + name:
                    ENGINE.push(name); self._json({"ok": True}); return
            if p == "/api/artist/backfill":
                if (ENG.get("bf") or {}).get("running"):
                    self._json({"ok": True, "running": True}); return
                force = bool(body.get("force"))
                threading.Thread(target=backfill_artists, kwargs={"force": force}, daemon=True).start()
                self._json({"ok": True, "started": True, "force": force}); return
            if p == "/api/devices":          # 前端 api() 一律走 POST
                self._json(devices_payload(force=("fresh=1" in (self.path or "")) or bool(body.get("fresh"))))
                return
            if p == "/api/device/use":
                ip = (body.get("ip") or "").strip()
                if not ip:
                    self._json({"ok": False, "error": "没指定要切到哪台设备"}); return
                d = next((x for x in _DEVLIST if x["ip"] == ip), None)
                if d is None:
                    try:
                        d = next((x for x in ssdp_find(3.0) if x["ip"] == ip), None)
                    except Exception:
                        d = None
                if d is None:
                    self._json({"ok": False, "error": "这台设备现在没应答（关机、或在别的 WiFi）"}); return
                old = DEV.get("ip")
                same = bool(old) and old == ip
                if old and not same:         # 先把老设备停掉，免得两边同时出声
                    try:
                        soap("Stop", "<InstanceID>0</InstanceID>", to=3)
                    except Exception:
                        pass
                with LOCK:
                    _use_device(d)
                    if not same:             # 换了输出：当前这首在旧设备上的状态作废
                        ENG["playing"] = False
                        ENG["paused"] = False
                        ENG["cur"] = None
                        ENG["cur_dur"] = 0
                        ENG["cur_pos"] = "0:00"
                    ENG["msg"] = "已切换到 " + (DEV["name"] or ip)
                probe, err = True, ""
                try:                          # 探测只是提示，设备不支持也算切成功
                    soap("GetTransportInfo", "<InstanceID>0</InstanceID>", to=4)
                except Exception as e:
                    probe, err = False, str(e)[:90]
                save()
                self._json({"ok": True, "probe": probe, "error": err,
                            "device": DEV["name"], "ip": DEV["ip"]}); return
            if p == "/api/find":
                discover(force=True)
                self._json({"ok": True, "device": DEV["name"], "ip": DEV["ip"]}); return
            if p == "/api/login/start":
                self._json(login_start()); return
            if p == "/api/logout":
                AUTHD.update({"SESSDATA": "", "bili_jct": "", "DedeUserID": ""})
                ENG["uname"] = ""
                save_auth(); self._json({"ok": True}); return
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)
            return
        self.send_error(404)


def add_from_text(text, target="queue"):
    kind, val = resolve_input(text)
    if not kind:
        return {"ok": False, "error": "没识别出链接（支持 B站 / 网易云单曲·歌单 / 音频直链 / 其他站点走 yt-dlp）"}
    if kind == "dy":
        try:
            vid = dy_id(val)
            if not vid:
                return {"ok": False, "error": "没认出抖音视频 id：短链可能过期或被截断，换完整链接或直接粘视频页链接"}
            title, dur, mp4 = dy_info(vid)
        except Exception as e:
            return {"ok": False, "error": "抖音解析失败：%s" % e}
        with LOCK:
            bucket = ENG["favs"] if target == "favs" else ENG["queue"]
            base = int(time.time() * 1000) % 900000000
            bucket.append({"id": base + len(bucket), "src": "dy", "vid": vid, "url": mp4,
                           "bvid": "", "cid": 0, "title": title, "dur": dur,
                           "artist": _pick_artist(title, dur)})
            if target != "favs" and ENG["index"] < 0:
                ENG["index"] = 0
            total = len(bucket)
        save()
        return {"ok": True, "added": 1, "total": total, "video": title, "target": target}
    if kind == "site":
        try:
            title, dur = ytdlp_meta(val)
        except Exception as e:
            return {"ok": False, "error": "yt-dlp 解析失败：%s" % e}
        with LOCK:
            bucket = ENG["favs"] if target == "favs" else ENG["queue"]
            base = int(time.time() * 1000) % 900000000
            bucket.append({"id": base + len(bucket), "src": "site", "url": val,
                           "bvid": "", "cid": 0, "title": title, "dur": dur,
                           "artist": _pick_artist(title, dur)})
            if target != "favs" and ENG["index"] < 0:
                ENG["index"] = 0
            total = len(bucket)
        save()
        return {"ok": True, "added": 1, "total": total, "video": title, "target": target}
    if kind == "audio":
        val = val or ""
        with LOCK:
            bucket = ENG["favs"] if target == "favs" else ENG["queue"]
            base = int(time.time() * 1000) % 900000000
            name = urllib.parse.unquote(val.rsplit("/", 1)[-1].split("?")[0]) or "直链音频"
            bucket.append({"id": base + len(bucket), "src": "url", "url": val,
                           "bvid": "", "cid": 0, "title": name, "dur": 0,
                           "artist": _split_title(name)[1]})
            if target != "favs" and ENG["index"] < 0:
                ENG["index"] = 0
            total = len(bucket)
        save()
        return {"ok": True, "added": 1, "total": total, "video": name, "target": target}
    if kind in ("ne_song", "ne_list"):
        rows = []
        try:
            if kind == "ne_song":
                title, dur = ne_song(val)
                rows = [(title, dur, val, "")]
            else:
                rows = ne_playlist(val)
        except Exception as e:
            return {"ok": False, "error": "网易云解析失败：%s" % e}
        if not rows:
            return {"ok": False, "error": "这个歌单没有可播放曲目"}
        with LOCK:
            bucket = ENG["favs"] if target == "favs" else ENG["queue"]
            have = {x.get("netid") for x in bucket}
            base = int(time.time() * 1000) % 900000000
            added = 0
            for title, dur, sid, alb in rows:
                if sid in have:
                    continue
                bucket.append({"id": base + added + len(bucket), "src": "url", "netid": str(sid),
                               "url": "https://music.163.com/song/media/outer/url?id=%s.mp3" % sid,
                               "bvid": "", "cid": 0, "title": title, "dur": int(dur or 0),
                               "artist": _split_title(title)[1] or alb})
                added += 1
            if target != "favs" and added and ENG["index"] < 0:
                ENG["index"] = 0
            total = len(bucket)
        save()
        return {"ok": True, "added": added, "total": total,
                "video": "网易云" + ("歌单 %s" % val if kind == "ne_list" else "单曲"), "target": target}
    try:
        meta = video_meta(bv=val) if kind == "bvid" else video_meta(aid=val)
        bv = meta.get("bvid") or val
        pages = pagelist(bv=bv)
    except Exception as e:
        return {"ok": False, "error": "解析失败：%s" % e}
    if not pages:
        return {"ok": False, "error": "这个视频没有可播放的分P"}
    with LOCK:
        bucket = ENG["favs"] if target == "favs" else ENG["queue"]
        have = {(x["bvid"], x["cid"]) for x in bucket}
        added, base = 0, int(time.time() * 1000) % 900000000
        for pg in pages:
            if (bv, pg.get("cid")) in have:
                continue
            title = pg.get("part") or meta.get("title") or "未命名"
            if len(pages) == 1:
                title = meta.get("title") or title
            ar = _split_title(title)[1]
            if not ar and len(pages) == 1:      # 单曲才联网查歌手，整张分P不逐首查
                ar = _pick_artist(title, int(pg.get("duration") or 0))
            bucket.append({"id": base + added + len(bucket), "bvid": bv, "page": pg.get("page", 1),
                           "cid": pg.get("cid"), "title": title,
                           "dur": int(pg.get("duration") or 0), "artist": ar})
            added += 1
        if target != "favs" and added and ENG["index"] < 0:
            ENG["index"] = 0
        total = len(bucket)
    save()
    return {"ok": True, "added": added, "total": total, "video": meta.get("title", bv),
            "target": target}


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<meta name="theme-color" content="#8C1F28">
<title>DLNA 音乐中控</title>
<style>
:root{--ink:#1c1a17;--paper:#f4efe6;--red:#8c1f28;--gold:#b8945f;--grey:#8a8378;--line:#e0d7c6}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--paper);color:var(--ink);
 font:15px/1.5 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
 padding-bottom:28px;padding-right:20px}
#rail{position:fixed;right:3px;top:26%;bottom:26%;width:17px;z-index:80;touch-action:none;
 border-radius:9px;background:rgba(140,31,40,.09);border:1px solid #e3d8c5;
 display:flex;align-items:center;justify-content:center}
#thumb{width:13px;height:44px;border-radius:7px;
 background:linear-gradient(180deg,#c8a468,#8c1f28);box-shadow:0 2px 8px rgba(140,31,40,.3);
 transition:transform .13s ease-out;position:relative}
#thumb::after{content:"";position:absolute;left:50%;top:50%;width:3px;height:26px;
 margin:-13px 0 0 -1.5px;border-radius:2px;background:rgba(255,255,255,.55)}
#rail.live #thumb{transition:none;box-shadow:0 0 0 3px rgba(184,148,95,.28)}
#rail .hint{display:none}
header{background:linear-gradient(160deg,#8c1f28,#6b151d);color:#f7f2e8;padding:13px 16px 11px}
header h1{margin:0;font-size:17px;font-weight:600;letter-spacing:.5px}
header .sub{font-size:11.5px;opacity:.75;margin-top:3px}
.wrap{padding:11px 13px}
.card{background:#fffdf8;border:1px solid var(--line);border-radius:12px;padding:12px;margin-bottom:11px;
 box-shadow:0 1px 3px rgba(140,31,40,.06)}
.now{background:linear-gradient(150deg,#8c1f28,#701620);color:#f7f2e8;border:0}
.now .t{font-size:15px;font-weight:600;line-height:1.35;min-height:20px;word-break:break-all}
.now .p{font-size:11.5px;opacity:.75;margin-top:4px}
.bar{height:4px;background:rgba(255,255,255,.22);border-radius:2px;margin:9px 0 3px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--gold);width:0;transition:width .9s linear}
.times{display:flex;justify-content:space-between;font-size:11px;opacity:.72}
.ctrl{display:flex;gap:8px;margin-top:10px}
.ctrl button{flex:1;border:0;border-radius:9px;padding:10px 0;font-size:14px;
 background:rgba(255,255,255,.16);color:#fff;font-weight:500}
.ctrl button:active{background:rgba(255,255,255,.3)}
.ctrl .main{background:var(--gold);color:#3a1b06;font-weight:700;flex:1.25}
.vol{display:flex;align-items:center;gap:9px;margin-top:12px}
.vol span{font-size:12px;opacity:.8;flex:none}
input[type=range]{-webkit-appearance:none;flex:1;height:4px;border-radius:2px;
 background:rgba(255,255,255,.28);outline:none}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:24px;height:24px;
 border-radius:50%;background:var(--gold);border:2px solid #fff8ec;box-shadow:0 1px 4px rgba(0,0,0,.25)}
input[type=text]{width:100%;padding:11px 12px;border:1px solid #d8cfbd;border-radius:9px;
 font-size:14px;background:#fff;color:var(--ink);outline:none}
input[type=text]:focus{border-color:var(--red)}
.row{display:flex;gap:8px;margin-top:8px}
.btn{border:0;border-radius:9px;padding:10px 14px;background:var(--red);color:#fff;
 font-size:13.5px;font-weight:600;white-space:nowrap}
.btn.ghost{background:#fff;color:var(--red);border:1px solid #d8cfbd;font-weight:500}
.btn.mini{padding:8px 11px;font-size:12.5px}
.modes{display:flex;gap:6px;flex-wrap:wrap}
.modes button{flex:1;min-width:70px;padding:8px 2px;font-size:12.5px;border-radius:8px;
 border:1px solid #d8cfbd;background:#fff;color:var(--grey)}
.modes button.on{background:var(--red);color:#fff;border-color:var(--red);font-weight:600}
.ccf{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:#6b665c;white-space:nowrap}
.ccf input{width:62px;padding:5px 8px;font-size:12.5px;border:1px solid #d8cfbd;border-radius:8px;
 background:#fffdf8;color:#4a4034;outline:none;-webkit-appearance:none}
.tabs{display:flex;gap:8px;margin-bottom:9px}
.tabs button{flex:1;padding:9px 0;border-radius:9px;border:1px solid #d8cfbd;background:#fff;
 color:var(--grey);font-size:13.5px;font-weight:600}
.tabs button.on{background:var(--red);color:#fff;border-color:var(--red)}
ul{list-style:none;margin:0;padding:0}
li{display:flex;align-items:center;gap:8px;padding:10px 2px;border-bottom:1px solid #f0e9db}
li:last-child{border-bottom:0}
li .no{width:20px;font-size:11px;color:var(--grey);text-align:center;flex:none}
li.on .no{color:var(--red);font-weight:700}
li .ti{flex:1;font-size:13.5px;line-height:1.32;word-break:break-all}
li .ti .ar{display:block;font-size:11px;color:#a89c86;font-weight:400;font-style:normal;margin-top:2px}
li.on .ti{color:var(--red);font-weight:600}
li .du{font-size:11px;color:var(--grey);flex:none}
li .ckbox{flex:none;width:26px;height:34px;display:flex;align-items:center;justify-content:center;
 font-size:17px;color:transparent;border:1.5px solid #d8ccb4;border-radius:7px;background:#fffdf8;
 margin-right:6px}
li .ckbox.on{color:#8c1f28;border-color:#8c1f28;background:#fdf1ec;font-weight:700}
li .op{display:flex;gap:5px;flex:none}
li .op button{width:34px;height:34px;border-radius:9px;border:1px solid #e6dcc9;background:#fbf6ec;
 font-size:17px;line-height:1;padding:0;color:var(--grey);display:flex;align-items:center;justify-content:center}
li .op button:active{background:#f0e5cf}
li .op button.gold{color:var(--gold);background:#fdf3e0;border-color:#e8d3a8}
.tip{font-size:12px;color:var(--grey);margin-top:7px;line-height:1.5}
/* 列表工具条 */
.lbar{display:flex;align-items:center;gap:6px;margin:0 0 8px;position:relative}
.lbar .sel{font-size:12.5px;padding:6px 12px;border:1px solid #d8cfbd;background:#fbf6ec;
 color:#6b665c;border-radius:9px;flex:none}
.lbar .sel.on{background:#8c1f28;color:#fff;border-color:#8c1f28}
.lbar .mid{display:none}
/* ---- v14 工具条：模式下拉 + 窄搜索 ---- */
.lbar .sel{flex:0 0 auto}
.mbtn{flex:0 0 auto;font-size:11.5px;line-height:1;padding:6px 7px;border:1px solid #d8cfbd;border-radius:8px;background:#fbf6ec;color:#5a4a3a;white-space:nowrap}
#modes.mpop{position:absolute;top:calc(100% + 4px);left:0;z-index:70;display:none;flex-direction:column;gap:3px;background:#fffaf0;border:1px solid #d8cfbd;border-radius:10px;padding:5px;box-shadow:0 6px 18px rgba(60,40,20,.16);min-width:104px}
#modes.mpop.open{display:flex}
#modes.mpop button{font-size:12px;line-height:1.2;padding:7px 10px;border:1px solid transparent;background:transparent;border-radius:7px;text-align:left;white-space:nowrap;color:#4a4034}
#modes.mpop button.on{background:#8c1f28;color:#fff6ea}
#setbtn{margin-left:auto;font-size:11.5px;line-height:1;padding:5px 9px;border:1px solid #d8cfbd;border-radius:8px;background:#fffaf0;color:#5a4a3a}
.card h2.hdrow{display:flex;align-items:center;gap:8px}
.sheet{position:fixed;inset:0;z-index:150;background:rgba(40,30,20,.36);display:flex;align-items:flex-end}
.sheet.hide{display:none}
.sheet .panel{width:100%;max-height:84vh;overflow-y:auto;background:#fdf8ef;border-radius:16px 16px 0 0;padding:12px 12px 24px;box-shadow:0 -8px 24px rgba(0,0,0,.2)}
.sheet .ph{display:flex;align-items:center;justify-content:space-between;margin:2px 2px 10px}
.sheet .ph b{font-size:14px;color:#4a4034}
.sheet .ph button{font-size:12px;padding:5px 11px;border:1px solid #d8cfbd;border-radius:8px;background:#fffaf0}
.lbar .srchgrp{margin-left:auto;display:flex;align-items:center;gap:5px;position:relative}
.lbar .srch{flex:0 0 58px;width:58px;text-align:center;font-size:12.5px;padding:6px 8px;border:1px solid #d8cfbd;
 background:#fffdf8;border-radius:9px;color:#4a4034;outline:none;-webkit-appearance:none}
#sorts.mpop{position:absolute;top:calc(100% + 4px);right:0;left:auto;z-index:70;display:none;flex-direction:column;gap:3px;background:#fffaf0;border:1px solid #d8cfbd;border-radius:10px;padding:5px;box-shadow:0 6px 18px rgba(60,40,20,.16);min-width:118px}
#sorts.mpop.open{display:flex}
#sorts.mpop button{font-size:12px;line-height:1.2;padding:7px 10px;border:1px solid transparent;background:transparent;border-radius:7px;text-align:left;white-space:nowrap;color:#4a4034}
#sorts.mpop button:active{background:#f0e5cf}
/* 悬浮批量操作条 */
.floatbar{position:sticky;top:6px;z-index:30;display:flex;gap:12px;justify-content:center;
 padding:9px;margin:0 0 8px;background:rgba(255,253,248,.97);border:1px solid #ece3d2;
 border-radius:12px;box-shadow:0 6px 18px rgba(28,26,23,.16)}
.floatbar button{min-width:104px;padding:10px 18px;border-radius:9px;border:0;
 font-size:14px;font-weight:600}
.floatbar .del{background:#8c1f28;color:#fff}
.floatbar .fav{background:#fdf3e0;color:#8a6a2f;border:1px solid #e8d3a8}
.floatbar .play{background:#2f6b5e;color:#fff}
.floatbar .res{background:#4a7c59;color:#fff}
/* 可滑动条目 */
li.sw{position:relative;overflow:hidden;display:block;padding:0;border:0}
li.sw .swl{position:absolute;top:0;bottom:0;display:flex;align-items:center;font-size:12.5px;
 font-weight:600;padding:0 18px;color:#fff;opacity:0}
li.sw .swl.l{left:0}
li.sw .swl.r{right:0}
li.sw .swl.gold{background:#a9863f}
li.sw .swl.green{background:#2f6b5e}
li.sw .swl.red{background:#8c1f28}
li.sw .swc{position:relative;background:var(--paper);display:flex;align-items:center;gap:8px;
 padding:10px 2px;border-bottom:1px solid #f0e9db;transition:transform .16s ease-out;
 touch-action:pan-y;will-change:transform}
li.sw.drag .swc{transition:none}
li.sw .swc .ck{width:22px;flex:none;font-size:17px;color:#c9c0ae;text-align:center;line-height:1}
li.sw .swc .ck.on{color:var(--red)}
li.sw .toast{position:absolute;left:0;right:0;bottom:0;text-align:center;font-size:11.5px;
 padding:3px 0;color:#fff;font-weight:600}
li.sw .toast.gold{background:#a9863f}
li.sw .toast.green{background:#2f6b5e}
li.sw .toast.red{background:#8c1f28}
.msg{font-size:12px;color:var(--red);margin-top:6px;min-height:15px}
h2{font-size:13px;margin:0 0 9px;color:var(--grey);font-weight:600;letter-spacing:.4px}
#qrbox{text-align:center;padding:8px 0}
#qrbox img{width:190px;height:190px;image-rendering:pixelated;border-radius:8px;background:#fff}
.hide{display:none}
.badge{display:inline-block;font-size:11px;padding:1px 7px;border-radius:8px;
 background:rgba(184,148,95,.18);color:#8a6a2f;margin-left:6px}
/* ---- v6 ---- */
.barwrap{padding:11px 0;margin:-7px 0;cursor:pointer;touch-action:none}
.sleep .lb{color:#b8860b;font-weight:600}
.sleep input{width:58px;font-size:12px;padding:4px 6px;border-radius:7px;border:1px solid #e2d7c2;
 background:#fffdf7;color:#4a4034;font-family:inherit;text-align:center}
.sleep .ok{background:#8c1f28;color:#fff6ea;border-color:#8c1f28}
.sleep .off{background:#fffdf7;color:#8a7c66}
.sleep button{padding:4px 11px}
.lyr .lyrline{cursor:pointer}
#lyrmode.on{background:#8c1f28;color:#fff6ea;border-color:#8c1f28}
/* ---- v5 ---- */
header h1{font-size:21px;letter-spacing:.5px}
header .sub{font-size:12px;color:#8a7c66}
.sleep{display:flex;align-items:center;gap:5px;margin-top:11px;flex-wrap:wrap;
 padding-top:9px;border-top:1px dashed #ece3d2}
.sleep .lb{font-size:12px;color:#8a7c66;margin-right:2px}
.sleep button{font-size:12px;padding:4px 9px;border-radius:7px;border:1px solid #e2d7c2;
 background:#fffdf7;color:#6b5c47;font-family:inherit}
.sleep button.on{background:#8c1f28;color:#fff6ea;border-color:#8c1f28}
.sleep .left{font-size:12px;color:#8c1f28;font-variant-numeric:tabular-nums}
.lyrhead{display:flex;align-items:center;justify-content:space-between;margin-bottom:2px}
.lyr{max-height:120px;overflow-y:auto;text-align:center;line-height:2.0;font-size:13px;
 color:#a2957f;scroll-behavior:smooth}
.lyr .lyrline{padding:1px 4px}
.lyr .lyrline.on{color:#8c1f28;font-weight:700;font-size:calc(var(--ls,15px) + 3px)}
li .ckbox{width:30px;height:34px;border:0;background:transparent;margin-right:2px}
li .ckbox b{display:flex;align-items:center;justify-content:center;width:17px;height:17px;
 border:1.5px solid #d9cdb6;border-radius:5px;background:#fffdf8;color:transparent;
 font-size:11px;line-height:1}
li .ckbox.on b{color:#8c1f28;border-color:#8c1f28;background:#fdf1ec}
#floatbar button{font-size:13px;padding:6px 15px;border-radius:9px}
.tip{margin:6px 0 0;line-height:1.65}
#logintip{margin-top:5px}
/* ---- v7 ---- */
header .sub{line-height:1.42}
header .sub .d1{display:block;font-size:12.5px;color:#5f5341}
header .sub .d1 b{color:#3d352a;font-weight:700}
header .sub .d1 .devchip{color:#8c1f28;border-bottom:1px dashed #c9a98a;cursor:pointer}
header .sub .d1 .devsw{font-size:10.5px;color:#a89c86;margin-left:5px}
/* 投放设备面板 */
.devrow{display:flex;align-items:center;gap:8px;padding:11px 12px;border:1px solid #ece3d2;
 border-radius:11px;background:#fffdf8;margin-bottom:7px}
.devrow.on{border-color:#8c1f28;background:#fdf3ee}
.devrow .dl{flex:1;min-width:0}
.devrow .dn{font-size:13.5px;color:#3d352a;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.devrow .di{font-size:10.5px;color:#a89c86;margin-top:1px;font-variant-numeric:tabular-nums}
.devrow .dtag{font-size:10.5px;color:#8c1f28;border:1px solid #e2c3b8;border-radius:6px;padding:2px 6px;white-space:nowrap}
.devrow .dtag.off{color:#a89c86;border-color:#e3dccc}
header .sub .d2{display:block;font-size:10.5px;color:#a89c86;margin-top:1px;
 font-variant-numeric:tabular-nums}
.lyrhead{display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:nowrap}
.lyrhead h2{cursor:pointer;user-select:none}
.lyrhead h2 i{font-style:normal;font-size:10px;color:#a89c86;margin-right:4px;vertical-align:1px}
.lyrsrc{display:flex;align-items:center;gap:3px;flex-shrink:0}
.lyrsrc b{font-size:10px;color:#b6ab97;font-weight:400;margin-right:1px}
.lyrsrc button{font-size:10.5px;line-height:1;padding:3px 6px;border-radius:6px;
 border:1px solid #e2d7c2;background:#fffdf7;color:#7d7160;font-family:inherit}
.lyrsrc button.on{background:var(--red);color:#fff6ea;border-color:var(--red)}
.bar{overflow:visible;position:relative}
.bar i{position:relative}
.bar i::after{content:'';position:absolute;right:-5px;top:50%;margin-top:-5px;
 width:10px;height:10px;border-radius:50%;background:#fffaf0;
 box-shadow:0 1px 3px rgba(0,0,0,.4)}
input[type=range]::-webkit-slider-thumb{width:14px;height:14px;border-width:1.5px}
/* ---- v7 end ---- */
/* ---- v8 歌词设置面板 ---- */
#pop{display:none;position:fixed;z-index:60;min-width:186px;background:#fffdf8;
 border:1px solid #e4d9c4;border-radius:12px;box-shadow:0 10px 26px rgba(90,70,40,.18);
 padding:8px;font-size:12px}
#pop.on{display:block}
.popt{font-size:11px;color:#a89c86;margin:2px 4px 6px}
.popi{display:block;width:100%;text-align:left;font-family:inherit;font-size:12.5px;
 padding:7px 9px;border:0;background:transparent;color:#4a4034;border-radius:8px;cursor:pointer}
.popi:hover{background:#f4ecdc}
.popi.on{background:#8c1f28;color:#fff6ea}
.popr{display:flex;align-items:center;gap:7px;padding:5px 4px}
.popr span{font-size:11.5px;color:#8a7c66;min-width:26px}
.popr b{font-size:11.5px;color:#8a7c66;min-width:16px;text-align:right}
.popr input[type=range]{flex:1;height:14px}
.popb{font-family:inherit;font-size:11.5px;padding:3px 8px;border-radius:7px;
 border:1px solid #e2d7c2;background:#fffdf7;color:#7d7160}
.popb.on{background:#8c1f28;color:#fff6ea;border-color:#8c1f28}
.swatch{display:inline-block;width:16px;height:16px;border-radius:50%;cursor:pointer;
 border:1px solid #cfc3ab;box-sizing:border-box}
.swatch.on{outline:2px solid #8c1f28;outline-offset:1px}
.lyr{position:relative}
.lyrline{font-size:var(--ls,15px);font-weight:var(--lw,400);color:var(--lc,#4a4034);opacity:.6}
.lyrline.on{opacity:1;font-size:calc(var(--ls,15px) + 3px)}
/* ---- v8 end ---- */
</style></head><body>
<header style="position:relative">
 <h1>DLNA 音乐中控</h1>
 <div class="sub" id="dev">正在找音响…</div>
</header>
<div class="wrap">

<div class="card now">
  <div class="t" id="nowt">未播放</div>
  <div class="p" id="nowp"></div>
  <div class="barwrap" id="barwrap"><div class="bar"><i id="bar"></i></div></div>
  <div class="times"><span id="tp">0:00</span><span id="td">0:00</span></div>
  <div class="ctrl">
    <button onclick="act('prev')">上一首</button>
    <button class="main" id="pp" onclick="toggle()">播放</button>
    <button onclick="act('next')">下一首</button>
  </div>
  <div class="vol">
    <span>音量</span>
    <input type="range" id="vol" min="0" max="100" step="1" value="50"
      oninput="document.getElementById('volv').textContent=this.value"
      onchange="setvol(this.value)">
    <span id="volv" style="width:26px;text-align:right">50</span>
  </div>
  <div class="sleep">
    <span class="lb">定时停止</span>
    <input id="sleepin" type="number" min="0" max="600" inputmode="numeric" placeholder="分钟">
    <span class="left" id="sleepleft"></span>
  </div>
</div>

<div class="card">
  <div class="lyrhead">
    <h2 id="lyrh" onclick="lyrToggle()"><i id="lyrcaret">▾</i>歌词</h2>
    <span class="lyrsrc">
      <button id="lyrmode" onclick="lyrMode()" title="歌词滚动：自动跟随 / 手动">自动</button>
      <button id="lyrsrcbtn" onclick="lyrMenu(event)">源</button>
      <button id="lyrsetbtn" onclick="lyrSet(event)">设置</button>
      <button id="lyrcal" onclick="lyrCal()" title="歌词不对？清缓存重新拉一次">校准</button>
    </span>
  </div>
  <div class="lyr" id="lyr"><div class="lyrline">播放后自动加载歌词</div></div>
</div>
<div class="pop" id="pop"></div>

<div class="card">
  <h2 class="hdrow">添加音乐<button id="setbtn" onclick="sheetOpen()" title="投送方式 / 缓存 / 保活 / 音质">设置</button></h2>
  <input type="text" id="inp" placeholder="粘贴 B站 / 抖音 链接或分享文本">
  <div class="row">
    <button class="btn" style="flex:1" onclick="add('queue')">加入待播放</button>
    <button class="btn ghost" style="flex:1" onclick="add('favs')">加入收藏</button>
  </div>
  <div class="row">
    <button class="btn ghost mini" style="flex:1" onclick="loginui()">B站 登录（扫码/粘贴）</button>
    <button class="btn ghost mini" onclick="devPop()">切换设备</button>
  </div>
  <div class="msg" id="msg"></div>
  <div class="tip" id="logintip"></div>
</div>

<div class="card hide" id="logincard">
  <h2>用 B站 App 扫码登录</h2>
  <div id="qrbox"></div>
  <div class="msg" id="qrmsg" style="text-align:center"></div>
  <div style="text-align:center;color:#b3a894;font-size:11.5px;margin:14px 0 8px">— 或者不用扫码，粘贴登录信息 —</div>
  <input type="text" id="ckin" placeholder="粘贴 SESSDATA 的值（或整条 Cookie）">
  <div class="row"><button class="btn" style="flex:1" onclick="pasteLogin()">用粘贴的内容登录</button></div>
  <div class="tip">电脑浏览器登录 B站 后按 F12 → Application（应用）→ Cookies → https://www.bilibili.com →
  找到 <b>SESSDATA</b>，复制它的 Value 粘到上面。有效期一般几个月，过期再粘一次。</div>
  <div class="row"><button class="btn ghost" style="flex:1" onclick="hideq()">关闭</button></div>
</div>


<div class="card">
  <div class="tabs">
    <button id="tb_queue" class="on" onclick="tab('queue')">待播放 <span id="nq"></span></button>
    <button id="tb_favs" onclick="tab('favs')">收藏 <span id="nf"></span></button>
  </div>
  <div class="lbar">
    <button class="sel" id="allbtn" onclick="selAll()">全选</button>
    <button class="mbtn" id="mbtn" onclick="modePop(event)">列表循环 ▾</button>
    <div class="modes mpop" id="modes">
      <button data-m="list">列表循环</button>
      <button data-m="single">单曲循环</button>
      <button data-m="shuffle">随机</button>
      <button data-m="once">顺序一次</button>
    </div>
    <div class="srchgrp">
      <input id="srch" class="srch" placeholder="搜歌名" oninput="SRCH=this.value.trim();renderList()">
      <button class="mbtn" id="sortbtn" onclick="sortPop(event)">排序 ▾</button>
      <div class="mpop" id="sorts">
        <button data-s="title">歌名 A→Z</button>
        <button data-s="artist">歌手 A→Z</button>
        <button data-s="dur">时长 短→长</button>
        <button data-s="dur_desc">时长 长→短</button>
        <button data-s="reverse">倒序（首尾对调）</button>
      </div>
    </div>
  </div>
  <div class="floatbar hide" id="floatbar">
    <button id="fbA" class="del">删除</button>
    <button id="fbB" class="fav">收藏</button>
  </div>
  <ul id="list"></ul>
  <div class="row"><button class="btn ghost" style="flex:1" id="trashbtn" onclick="trashView()">回收站</button></div>
</div>

</div>
<div class="sheet hide" id="devsheet" onclick="if(event.target===this)devClose()">
  <div class="panel">
    <div class="ph"><b>投放设备</b><button onclick="devClose()">关闭</button></div>
    <div class="tip" id="devtip" style="margin-bottom:8px">扫描中…</div>
    <div id="devlist"></div>
    <div class="row"><button class="btn ghost" style="flex:1" onclick="devScan(true)">重新扫描</button></div>
    <div class="tip">电视盒 / 电视要先打开「投屏 · DLNA · 多屏互动」，并且和这台机器同一个 WiFi 才能扫到。切过去会把原来那台停掉。</div>
  </div>
</div>
<div class="sheet hide" id="sheet" onclick="if(event.target===this)sheetClose()">
  <div class="panel">
    <div class="ph"><b>设置</b><button onclick="sheetClose()">关闭</button></div>
    <div class="tip" style="margin-bottom:4px">投送方式</div>
    <div class="modes" id="pushmodes">
      <button data-p="download">下载投</button>
      <button data-p="direct">直投</button>
    </div>
    <div class="tip" id="pushtip"></div>
    <div class="tip" style="margin-bottom:4px">当前音质：<span class="badge" id="qbadge"></span></div>
<div class="card">
  <h2>缓存（本机文件） <span class="badge" id="ccbadge"></span></h2>
  <div class="modes" id="ccmodes">
    <button data-c="lru">留最近N首</button>
    <button data-c="after">播完即删</button>
    <button data-c="cap">容量上限</button>
    <button data-c="keep">全部保留</button>
  </div>
  <div class="row" style="margin-top:8px;gap:8px;align-items:center;flex-wrap:wrap">
    <span class="ccf">留 <input id="ccn" type="number" min="1" max="300" inputmode="numeric"> 首</span>
    <span class="ccf">上限 <input id="cccap" type="number" min="200" max="40000" step="100" inputmode="numeric"> MB</span>
    <button class="btn ghost mini" onclick="ccSave()">保存并清理</button>
  </div>
  <div class="tip" id="cctip"></div>
</div>

<div class="card">
  <h2>保活（防音箱播到一半掉线） <span class="badge" id="klbadge"></span></h2>
  <div class="modes" id="klmodes">
    <button data-k="auto">按需</button>
    <button data-k="always">常开</button>
    <button data-k="off">关闭</button>
  </div>
  <div class="tip" id="kltip"></div>
</div>

<div class="card">
  <h2>闲置休眠（不常用就省着） <span class="badge" id="odbadge"></span></h2>
  <div class="modes" id="odmodes">
    <button data-o="1">开</button>
    <button data-o="0">关</button>
  </div>
  <div class="row" style="margin-top:8px;gap:8px;align-items:center;flex-wrap:wrap">
    <span class="ccf">闲置 <input id="odmin" type="number" min="1" max="240" inputmode="numeric"> 分钟后休眠</span>
    <button class="btn ghost mini" onclick="odIdle()">保存</button>
  </div>
  <div class="tip" id="odtip"></div>
</div>

<div class="card">
  <h2>预下载（点播放就不用等） <span class="badge" id="pfbadge"></span></h2>
  <div class="row" style="gap:8px;flex-wrap:wrap">
    <button class="btn ghost mini" style="flex:1" onclick="pfGo(1)">预下载下一首</button>
    <button class="btn ghost mini" onclick="pfGo(3)">再来 3 首</button>
  </div>
  <div class="tip" id="pftip">提前把接下来的歌下到本机，点播放立刻出声（已经缓存好的自动跳过）。添加歌曲后会自动备好下一首。</div>
</div>

<div class="card">
  <h2>歌手名 <span class="badge" id="arbadge"></span></h2>
  <div class="row"><button class="btn ghost mini" style="flex:1" onclick="artBackfill()">补齐歌手名</button></div>
  <div class="tip" id="artip">添加歌曲时会自动带上歌手：标题里「歌名 - 歌手」的直接取，没有的按歌名去网易云查。旧歌点一次补齐，几百首约一两分钟，跑的时候可以正常听歌。</div>
</div>

<div class="card">
  <h2>均衡器（调音） <span class="badge" id="eqbadge"></span></h2>
  <div class="modes" id="eqmodes">
    <button data-e="off">关闭</button>
    <button data-e="bass">重低音</button>
    <button data-e="vocal">人声</button>
    <button data-e="pop">流行</button>
    <button data-e="custom">自定义</button>
  </div>
  <div class="row" style="margin-top:8px;gap:8px;align-items:center;flex-wrap:wrap">
    <span class="ccf">低音 <input id="eqb" type="range" min="-10" max="10" step="1" value="0" oninput="eqDrag()"> <b id="eqbv">0</b></span>
    <span class="ccf">中音 <input id="eqm" type="range" min="-10" max="10" step="1" value="0" oninput="eqDrag()"> <b id="eqmv">0</b></span>
    <span class="ccf">高音 <input id="eqt" type="range" min="-10" max="10" step="1" value="0" oninput="eqDrag()"> <b id="eqtv">0</b></span>
  </div>
  <div class="tip" id="eqtip"></div>
</div>
  </div>
</div>
<div id="rail"><div id="thumb"></div><div class="hint">上下拖</div></div>
<script src="/qrcode.js"></script>
<script>
let S={queue:[],favs:[],qtrash:[],ftrash:[],index:-1,mode:'list',playing:false,paused:false,pos:'00:00:00',dur:'0:00'};
let TAB='queue', volTouched=false, SWIPING=false, SRCH='';
const VIEWS={queue:{n:'待播放',empty:'还没有待播放的歌'},favs:{n:'收藏',empty:'收藏夹是空的'},
 qtrash:{n:'待播放回收站',empty:'待播放回收站是空的'},ftrash:{n:'收藏回收站',empty:'收藏回收站是空的'}};
/* 滑动动作：right=手指从左往右划，left=从右往左划 */
const SWIPE={
 queue:{right:{act:'fav',text:'加入收藏',cls:'gold'}, left:{act:'del',text:'删除',cls:'red'}},
 favs: {right:{act:'del',text:'删除',cls:'red'},  left:{act:'play',text:'加入播放',cls:'green'}},
 qtrash:{right:{act:'restore',text:'恢复',cls:'green'}, left:{act:'purge',text:'彻底删除',cls:'red'}},
 ftrash:{right:{act:'restore',text:'恢复',cls:'green'}, left:{act:'purge',text:'彻底删除',cls:'red'}}};
let SEL={queue:new Set(),favs:new Set(),qtrash:new Set(),ftrash:new Set()};
let clrArm=0;
let TOAST={id:null,text:'',cls:'',until:0};
function arrOf(k){return k==='queue'?S.queue:k==='favs'?S.favs:k==='qtrash'?S.qtrash:S.ftrash}
function tid(k){return (k==='queue'||k==='qtrash')?'queue':'favs'}
function api(p,b){return fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(b||{})}).then(r=>r.json())}
function act(a){api('/api/'+a)}
function toggle(){api(S.playing?'/api/pause':'/api/resume')}
function setvol(v){api('/api/vol',{v:parseInt(v)}).then(()=>{volTouched=true})}
function add(t){
  const el=document.getElementById('inp'), v=el.value.trim();
  if(!v){return}
  document.getElementById('msg').textContent='解析中…';
  api('/api/add',{text:v,target:t}).then(r=>{
    if(r.ok){document.getElementById('msg').textContent='已加入 '+(t==='favs'?'收藏':'待播放')+' '+r.added+' 首';
      el.value=''; TAB=(t==='favs'?'favs':'queue'); load()}
    else{document.getElementById('msg').textContent=r.error||'失败'}
  }).catch(()=>{document.getElementById('msg').textContent='网络错误'})
}
function tab(t){TAB=t;SEL[t]=SEL[t]||new Set();render()}
function trashView(){
  if(TAB==='queue')TAB='qtrash';
  else if(TAB==='favs')TAB='ftrash';
  else if(TAB==='qtrash')TAB='queue';
  else TAB='favs';
  render();
}
function toggleSel(k,id){const s=SEL[k]; s.has(id)?s.delete(id):s.add(id); render()}
function visOf(k){
  const arr=arrOf(k), Q=(typeof SRCH==='string'?SRCH:'').toLowerCase();
  return Q?arr.filter(x=>((x.title||'')+' '+(x.up||'')).toLowerCase().includes(Q)):arr;
}
function selAll(){const k=TAB,a=visOf(k),s=SEL[k];
  const all=a.length&&a.every(x=>s.has(x.id));
  if(all)a.forEach(x=>s.delete(x.id)); else a.forEach(x=>s.add(x.id));
  render()}
function clearList(){
  const k=TAB, a=arrOf(k); if(!a.length)return;
  const ids=a.map(x=>x.id);
  if(k==='qtrash'||k==='ftrash'){
    if(!clrArm){clrArm=1; render();
      setTimeout(()=>{if(clrArm){clrArm=0; render()}} ,3000); return;}
    clrArm=0; render();
    api('/api/trash/purge',{list:tid(k),ids:ids}).then(()=>{SEL[k].clear();load()});
    return;
  }
  api(k==='queue'?'/api/queue/remove':'/api/favs/remove',{ids:ids})
    .then(()=>{SEL[k].clear();load()});
}
function toast(it,text,cls){TOAST={id:it.id,text:text,cls:cls,until:Date.now()+1600}}
function rowAct(k,it,a){
  const id=it.id;
  if(a==='tap'){
    if(k==='queue'){const n=arrOf('queue').findIndex(x=>x.id===id); if(n>=0)api('/api/play',{index:n}).then(load)}
    else if(k==='favs')api('/api/favs/play',{id:id}).then(load);
    return;
  }
  if(a==='fav'){api('/api/queue/star',{id:id}).then(()=>{toast(it,'加入收藏','gold');load()})}
  else if(a==='play'){api('/api/favs/play',{id:id}).then(()=>{toast(it,'加入播放','green');load()})}
  else if(a==='del'){const ln=(k==='queue')?'queue':'favs';
    api('/api/'+ln+'/remove',{id:id}).then(()=>{toast(it,'已移入回收站','red');load()})}
  else if(a==='restore'){api('/api/trash/restore',{list:tid(k),ids:[id]}).then(()=>{toast(it,'已恢复','green');load()})}
  else if(a==='purge'){api('/api/trash/purge',{list:tid(k),ids:[id]}).then(()=>{toast(it,'已彻底删除','red');load()})}
}
function swipeAct(k,it,dir){
  const sp=SWIPE[k][dir], id=it.id;
  const done=()=>{toast(it,sp.text,sp.cls);load()};
  if(sp.act==='fav')api('/api/queue/star',{id:id}).then(done);
  else if(sp.act==='play')api('/api/favs/play',{id:id}).then(done);
  else if(sp.act==='del')api('/api/'+(k==='queue'?'queue':'favs')+'/remove',{id:id}).then(done);
  else if(sp.act==='restore')api('/api/trash/restore',{list:tid(k),ids:[id]}).then(done);
  else if(sp.act==='purge')api('/api/trash/purge',{list:tid(k),ids:[id]}).then(done);
}
function bulk(a){
  const k=TAB, ids=Array.from(SEL[k]); if(!ids.length)return;
  let p,b;
  if(a==='del'&&(k==='queue'||k==='favs')){p='/api/'+k+'/remove'; b={ids:ids}}
  else if(a==='fav'){p='/api/bulk'; b={list:'queue',action:'fav',ids:ids}}
  else if(a==='play'){p='/api/bulk'; b={list:'favs',action:'play',ids:ids}}
  else if(a==='restore'){p='/api/trash/restore'; b={list:tid(k),ids:ids}}
  else if(a==='purge'){p='/api/trash/purge'; b={list:tid(k),ids:ids}}
  else return;
  api(p,b).then(()=>{SEL[k].clear();load()});
}
function attachSwipe(li,k,it){
  const c=li.querySelector('.swc'), L=li.querySelector('.swl.l'), R=li.querySelector('.swl.r');
  let x0=0,y0=0,dx=0,lock=null;
  li.addEventListener('pointerdown',e=>{
    if(e.target.closest('button'))return;
    x0=e.clientX;y0=e.clientY;dx=0;lock=null;
  });
  li.addEventListener('pointermove',e=>{
    if(!x0)return;
    const mx=e.clientX-x0,my=e.clientY-y0;
    if(!lock){
      if(Math.abs(mx)<10)return;
      if(Math.abs(mx)>Math.abs(my)*1.3){lock='x';SWIPING=true;li.classList.add('drag')}
      else{lock='y';return}
    }
    if(lock!=='x')return;
    if(e.cancelable)e.preventDefault();
    dx=Math.max(-120,Math.min(120,mx));
    c.style.transform='translateX('+dx+'px)';
    const t=Math.min(1,Math.abs(dx)/90);
    if(dx>0){L.style.opacity=t;R.style.opacity=0}else{R.style.opacity=t;L.style.opacity=0}
  },{passive:false});
  function end(){
    if(!x0)return;
    const moved=dx; x0=0; li.classList.remove('drag');
    c.style.transform=''; L.style.opacity=0; R.style.opacity=0;
    setTimeout(()=>{SWIPING=false},80);
    if(Math.abs(moved)>64)swipeAct(k,it,moved>0?'right':'left');
  }
  li.addEventListener('pointerup',end);
  li.addEventListener('pointercancel',end);
}
/* ---- 投放设备切换（顶部「设备 xxxx 切换 ▾」或「切换设备」按钮）---- */
function devPop(){const d=document.getElementById('devsheet');if(!d)return;d.classList.remove('hide');devScan(false)}
function devClose(){const d=document.getElementById('devsheet');if(d)d.classList.add('hide')}
function devScan(fresh){
  const tip=document.getElementById('devtip'), box=document.getElementById('devlist');
  tip.textContent='扫描局域网里的投放设备…'; if(fresh)box.innerHTML='';
  api('/api/devices'+(fresh?'?fresh=1':'')).then(r=>{
    const list=(r&&r.list)||[];
    if(!list.length){tip.textContent='没扫到设备：确认电视/音箱和本机在同一 WiFi，且已打开投屏/DLNA';box.innerHTML='';return}
    tip.textContent='点一台切过去（当前：'+((r.cur&&r.cur.name)||'未连接')+'）';
    box.innerHTML=list.map(d=>{
      const tag=d.cur?'<span class="dtag">当前</span>'
        :(d.stale?'<span class="dtag off">失联</span>':(d.avt?'':'<span class="dtag off">无控制</span>'));
      return '<div class="devrow'+(d.cur?' on':'')+'" onclick="devUse(\''+d.ip+'\')">'
        +'<div class="dl"><div class="dn">'+(d.model?d.model+' ':'')+d.name+'</div>'
        +'<div class="di">'+d.ip+'</div></div>'+tag+'</div>'
    }).join('')
  }).catch(()=>{tip.textContent='扫描失败：网络错误'})
}
function devUse(ip){
  const tip=document.getElementById('devtip');
  tip.textContent='正在切换…';
  api('/api/device/use',{ip:ip}).then(r=>{
    if(!r||!r.ok){tip.textContent=(r&&r.error)||'切换失败';return}
    tip.textContent=r.probe?('已切到 '+(r.device||ip))
      :('已切到 '+(r.device||ip)+'，但设备没应答这个控制接口（放一首试试）');
    load();
    setTimeout(devClose, r.probe?900:2200);
  }).catch(()=>{tip.textContent='切换失败：网络错误'})
}
function play(i){api('/api/play',{index:i}).then(load)}
function pasteLogin(){
  const el=document.getElementById('ckin'), v=el.value.trim();
  const msg=document.getElementById('qrmsg');
  if(!v){msg.textContent='先粘贴 SESSDATA 再点';return}
  msg.textContent='校验中…';
  api('/api/auth/paste',{text:v}).then(r=>{
    if(r.ok){msg.textContent='登录成功：'+r.uname; el.value='';
      if(qrt){clearInterval(qrt);qrt=null}
      setTimeout(()=>{hideq();load()},1200)}
    else{msg.textContent=r.error||'失败'}
  }).catch(()=>{msg.textContent='网络错误'})
}
function hms(v){const p=(v||'0:0').split(':').map(Number);return p.length===3?p[0]*3600+p[1]*60+p[2]:p[0]*60+p[1]}
function fm(s){s=Math.max(0,Math.round(s));return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')}
function render(){
  if(SWIPING)return;            // 手指正在滑动时不要重建 DOM
  const nm=S.devname||S.device||'未连接';
  document.getElementById('dev').innerHTML=
    '<span class="d1">设备 <b class="devchip" onclick="devPop()">'+(S.devmodel?S.devmodel+' ':'')+nm
      +'</b><span class="devsw">切换 ▾</span></span>'
    +'<span class="d2">本机 '+(S.host||'—')+'　·　设备 '+(S.devip||'—')+(S.devctl?'':'　（无控制地址）')+'</span>';
  const sl=S.sleep_left||0;
  document.getElementById('sleepleft').textContent=sl>0?('剩余 '+fm(sl)):'';
  const c=S.cur;
  document.getElementById('nowt').textContent=c?c.title:'未播放';
  document.getElementById('nowp').textContent=S.playing?'播放中':(S.paused?'已暂停':'已停止');
  const p=hms(S.pos), d=S.cur?(S.cur.dur||0):0;
  document.getElementById('bar').style.width=(d?Math.min(100,p/d*100):0)+'%';
  document.getElementById('tp').textContent=fm(p);
  document.getElementById('td').textContent=fm(d);
  document.getElementById('pp').textContent=S.playing?'暂停':(S.paused?'继续':'播放');
  (function(){
    const d=S.dl, el=document.getElementById('msg');
    if(d&&(d.got||d.tot)){
      el.textContent='下载中 '+(d.tot?Math.round(d.got/d.tot*100)+'%　':'')
        +Math.round(d.got/1048576)+(d.tot?' / '+Math.round(d.tot/1048576):'')+' MB';
    } else el.textContent=S.msg||'';
  })();
  if(S.volume!=null&&!volTouched){document.getElementById('vol').value=S.volume;
    document.getElementById('volv').textContent=S.volume}
  document.getElementById('logintip').textContent=S.logged?
    ('已登录：'+S.uname+'　音质：高'):'未登录，当前标准音质。建议登录（扫码或粘贴），登录后自动换高音质。';
  document.getElementById('qbadge').textContent=S.logged?'高音质':'标准音质';
  document.querySelectorAll('#modes button').forEach(b=>b.classList.toggle('on',b.dataset.m===S.mode));
  modeLabel();
  pushShow();
  eqShow(S);
  artShow();
  pfShow();
  klShow();
  odShow();
  renderList();
}
function renderList(){
  const k=TAB, arr=arrOf(k), sel=SEL[k], inTrash=(k==='qtrash'||k==='ftrash');
  const base=inTrash?(k==='qtrash'?'queue':'favs'):k;
  document.getElementById('tb_queue').classList.toggle('on',base==='queue');
  document.getElementById('tb_favs').classList.toggle('on',base==='favs');
  document.getElementById('nq').textContent='('+(S.queue||[]).length+')';
  document.getElementById('nf').textContent='('+(S.favs||[]).length+')';
  const _ab=document.getElementById('allbtn');
  if(_ab){const _all=visOf(k), _allOn=_all.length&&_all.every(x=>sel.has(x.id));
    _ab.textContent=sel.size?(_allOn?'取消全选':('全选 '+sel.size)):'全选';
    _ab.classList.toggle('on',sel.size>0)}
  const Q=(typeof SRCH==='string'?SRCH:'').toLowerCase();
  const vis=Q?arr.filter(x=>((x.title||'')+' '+(x.up||'')).toLowerCase().includes(Q)):arr;
  document.getElementById('allbtn').classList.toggle('on',vis.length>0&&vis.every(x=>sel.has(x.id)));
  document.getElementById('trashbtn').textContent
    =inTrash?('← 返回'+(k==='qtrash'?'待播放':'收藏')+'列表')
    :('回收站 ('+(k==='queue'?(S.qtrash||[]).length:(S.ftrash||[]).length)+')');
  const fb=document.getElementById('floatbar'), A=document.getElementById('fbA'), B=document.getElementById('fbB');
  const _sb=document.getElementById('sortbtn');
  if(_sb)_sb.classList.toggle('hide',inTrash);
  if(sel.size){
    fb.classList.remove('hide');
    if(k==='queue'){A.className='del';A.textContent='删除';B.className='fav';B.textContent='收藏';
      A.onclick=()=>bulk('del');B.onclick=()=>bulk('fav')}
    else if(k==='favs'){A.className='play';A.textContent='播放';B.className='del';B.textContent='删除';
      A.onclick=()=>bulk('play');B.onclick=()=>bulk('del')}
    else{A.className='del';A.textContent='删除';B.className='res';B.textContent='恢复';
      A.onclick=()=>bulk('purge');B.onclick=()=>bulk('restore')}
  }else fb.classList.add('hide');
  const ul=document.getElementById('list');ul.innerHTML='';
  if(!vis.length){
    ul.innerHTML='<li style="justify-content:center;color:#8a8378;font-size:13px;padding:18px 0">'
      +(Q?'没有匹配「'+SRCH+'」的歌':VIEWS[k].empty)+'</li>';
    return;
  }
  for(let n=0;n<vis.length;n++)ul.appendChild(buildRow(vis[n],n,k));
  loadLyric(); tickLyr();
}

/* ---------- 定时停止 ---------- */
let SLEEPT=null;
function sleepApply(){
  const el=document.getElementById('sleepin');
  const raw=((el&&el.value)||'').trim();
  const m=raw===''?0:(parseInt(raw,10)||0);      // 留空或 0 = 不定时
  api('/api/sleep',{min:Math.max(0,Math.min(600,m))}).then(load);
}
function bindSleep(){
  const el=document.getElementById('sleepin');
  if(!el)return;
  el.addEventListener('input',()=>{clearTimeout(SLEEPT);SLEEPT=setTimeout(sleepApply,900)});
  el.addEventListener('change',()=>{clearTimeout(SLEEPT);sleepApply()});
}

/* ---------- 进度条拖动跳转 ---------- */
let BARDRAG=false;
function bindBar(){
  const w=document.getElementById('barwrap');
  if(!w)return;
  const go=e=>{
    const r=w.getBoundingClientRect();
    const ratio=Math.max(0,Math.min(1,(e.clientX-r.left)/(r.width||1)));
    const total=hms(S.dur);
    if(total>0)api('/api/seek',{sec:Math.round(ratio*total)}).then(()=>load());
  };
  w.addEventListener('pointerdown',e=>{BARDRAG=true;go(e)});
  w.addEventListener('pointermove',e=>{if(BARDRAG)go(e)});
  window.addEventListener('pointerup',()=>{BARDRAG=false});
  window.addEventListener('pointercancel',()=>{BARDRAG=false});
}

/* ---------- 歌词 ---------- */
let LYR=[], LYKEY='', LYRBOX_HIDE=false, LYRAUTO=true;
function lyrMode(){
  LYRAUTO=!LYRAUTO;
  const b=document.getElementById('lyrmode');
  if(b){b.textContent=LYRAUTO?'自动':'手动';b.classList.toggle('on',!LYRAUTO)}
  if(LYRAUTO)tickLyr(true);
}
function lyrToggle(){
  LYRBOX_HIDE=!LYRBOX_HIDE;
  document.getElementById('lyr').classList.toggle('hide',LYRBOX_HIDE);
  const c=document.getElementById('lyrcaret');
  if(c)c.textContent=LYRBOX_HIDE?'▸':'▾';
}
let LYRSRC='auto', LYRSTYLE={size:15,weight:400,color:'#4a4034'};
try{const o=JSON.parse(localStorage.getItem('lyrstyle')||'{}');LYRSTYLE=Object.assign(LYRSTYLE,o)}catch(e){}
function applyLyrStyle(){
  const b=document.getElementById('lyr');
  if(!b)return;
  b.style.setProperty('--ls',LYRSTYLE.size+'px');
  b.style.setProperty('--lw',String(LYRSTYLE.weight));
  b.style.setProperty('--lc',LYRSTYLE.color);
}
function saveLyrStyle(){try{localStorage.setItem('lyrstyle',JSON.stringify(LYRSTYLE))}catch(e){};applyLyrStyle()}
let POPARM=false;
function popOpen(ev,html){
  ev=ev||window.event;
  const p=document.getElementById('pop');
  p.innerHTML=html;p.classList.add('on');
  const r=(ev.currentTarget||ev.target).getBoundingClientRect();
  p.style.top=(r.bottom+6)+'px';
  p.style.right=Math.max(8,window.innerWidth-r.right)+'px';
  setTimeout(()=>document.addEventListener('pointerdown',popAway),0);
}
function popClose(){const p=document.getElementById('pop');p.classList.remove('on');
  document.removeEventListener('pointerdown',popAway)}
function popAway(e){
  const p=document.getElementById('pop');
  if(p.contains(e.target))return;
  if(e.target.id==='lyrsrcbtn'||e.target.id==='lyrsetbtn')return;
  popClose();
}
function lyrMenu(ev){
  const rows=[['auto','自动（先 lrclib 再网易云）'],['netease','网易云'],['lrclib','lrclib']];
  popOpen(ev,'<div class="popt">歌词源</div>'+rows.map(r=>
    '<button class="popi'+(LYRSRC===r[0]?' on':'')+'" onclick="lyrSrc(\''+r[0]+'\')">'+r[1]+'</button>').join(''));
}
function lyrSet(ev){
  const cols=[['#4a4034','墨'],['#8c1f28','绛'],['#1f5c3d','苍'],['#2b4a72','靛'],['#ffffff','雪']];
  popOpen(ev,'<div class="popt">歌词显示</div>'
   +'<div class="popr"><span>字号</span><input type="range" id="lsize" min="11" max="24" step="1" value="'+LYRSTYLE.size+'"><b id="lsizev">'+LYRSTYLE.size+'</b></div>'
   +'<div class="popr"><span>粗细</span>'
     +[[400,'细'],[600,'中'],[700,'粗']].map(w=>'<button class="popb'+(LYRSTYLE.weight===w[0]?' on':'')+'" data-w="'+w[0]+'">'+w[1]+'</button>').join('')+'</div>'
   +'<div class="popr"><span>颜色</span>'+cols.map(c=>'<i class="swatch'+(LYRSTYLE.color===c[0]?' on':'')+'" data-c="'+c[0]+'" style="background:'+c[0]+'" title="'+c[1]+'"></i>').join('')+'</div>');
  const s=document.getElementById('lsize');
  s.oninput=()=>{LYRSTYLE.size=parseInt(s.value,10);document.getElementById('lsizev').textContent=s.value;applyLyrStyle()};
  s.onchange=saveLyrStyle;
  document.querySelectorAll('#pop .popb').forEach(b=>b.onclick=()=>{
    LYRSTYLE.weight=parseInt(b.dataset.w,10);saveLyrStyle();
    document.querySelectorAll('#pop .popb').forEach(x=>x.classList.toggle('on',x===b));});
  document.querySelectorAll('#pop .swatch').forEach(i=>i.onclick=()=>{
    LYRSTYLE.color=i.dataset.c;saveLyrStyle();
    document.querySelectorAll('#pop .swatch').forEach(x=>x.classList.toggle('on',x===i));});
}
function lyrSrc(s){
  LYRSRC=s; LYKEY='';popClose();
  document.querySelectorAll('#lyrsrc button').forEach(b=>b.classList.toggle('on',b.dataset.s===s));
  loadLyric();
}
function loadLyric(){
  const c=S.cur;
  if(!c||!c.bvid){LYR=[];LYKEY='';return}
  const key=(c.netid?('ne:'+c.netid):(c.bvid+':'+(c.cid||0)));
  if(key===LYKEY)return;
  LYKEY=key; LYR=[];
  document.getElementById('lyr').innerHTML='<div class="lyrline">找歌词中…</div>';
  fetch('/api/lyric?src='+LYRSRC+'&bvid='+encodeURIComponent(c.bvid||'')+'&cid='+(c.cid||0)
    +'&netid='+encodeURIComponent(c.netid||'')+'&title='+encodeURIComponent(c.title||''))
    .then(r=>r.json()).then(r=>{LYR=r.lines||[];paintLyr()}).catch(()=>{});
}
function lyrCal(){
  const c=S.cur;
  if(!c){document.getElementById('lyr').innerHTML='<div class="lyrline">还没有在播放的歌</div>';return}
  LYKEY=''; LYR=[];
  document.getElementById('lyr').innerHTML='<div class="lyrline">重新加载歌词…</div>';
  fetch('/api/lyric?refresh=1&src='+(LYRSRC||'auto')+'&bvid='+encodeURIComponent(c.bvid||'')
    +'&cid='+(c.cid||0)+'&netid='+encodeURIComponent(c.netid||'')+'&title='+encodeURIComponent(c.title||''))
    .then(r=>r.json()).then(r=>{
      LYKEY=(c.netid?('ne:'+c.netid):((c.bvid||'')+':'+(c.cid||0)));
      LYR=r.lines||[]; paintLyr();
      const box=document.getElementById('lyr');
      if(!LYR.length)box.innerHTML='<div class="lyrline">这首歌还是没找到歌词</div>';
    }).catch(()=>{document.getElementById('lyr').innerHTML='<div class="lyrline">加载失败，稍后再试</div>'});
}
function paintLyr(){
  const box=document.getElementById('lyr');
  if(!LYR.length){
    box.innerHTML='<div class="lyrline">'+(LYKEY?'没找到这首歌的歌词':'播放后自动加载歌词')+'</div>';
    return;
  }
  box.innerHTML=LYR.map(l=>'<div class="lyrline" data-t="'+l[0]+'">'+(l[1]||'·')+'</div>').join('');
  if(box.querySelectorAll){
    box.querySelectorAll('.lyrline').forEach(d=>{
      d.onclick=()=>{
        const t=parseFloat(d.dataset.t)||0;
        api('/api/seek',{sec:Math.round(t)}).then(()=>load());
      };
    });
  }
  box.dataset.cur='';
  tickLyr(true);
}
let LASTLOAD=0;
function curSec(){
  let base=(S.pos_sec!==undefined&&S.pos_sec!==null)?S.pos_sec:hms(S.pos);
  if(S.playing&&!S.paused&&LASTLOAD) base+=(Date.now()-LASTLOAD)/1000;
  return base;
}
const LYRLEAD=2;          // 歌词提前量（秒）
function tickLyr(force){
  const box=document.getElementById('lyr');
  if(!LYR.length||(!LYRAUTO&&!force))return;
  const t=curSec()+LYRLEAD;
  let k=-1;
  for(let i=0;i<LYR.length;i++){if(LYR[i][0]<=t)k=i;else break}
  if(!force&&String(k)===box.dataset.cur)return;
  box.dataset.cur=String(k);
  const lines=box.querySelectorAll('.lyrline');
  lines.forEach((d,i)=>d.classList.toggle('on',i===k));
  if(lines[k]){
    const top=(lines[k].offsetTop||0);   // .lyr 已 position:relative，这个值就是相对容器
    const mid=top-box.clientHeight/2+(lines[k].offsetHeight||0)/2;
    box.scrollTo?box.scrollTo({top:Math.max(0,mid),behavior:'smooth'}):0;
  }
}
function buildRow(it,n,k){
  const sp=SWIPE[k], sel=SEL[k].has(it.id);
  const li=document.createElement('li');
  li.className='sw'+(k==='queue'&&n===S.index?' on':'');
  li.dataset.id=it.id;
  let ops, no;
  if(k==='queue'){no=String(n+1);
    ops='<button data-a="fav" title="收藏">★</button><button data-a="del" title="删除">✕</button>'}
  else if(k==='favs'){no='♪';
    ops='<button data-a="play" class="gold" title="加入播放">▶</button><button data-a="del" title="删除">✕</button>'}
  else{no='♻';
    ops='<button data-a="purge" title="彻底删除">🗑</button><button data-a="restore" class="gold" title="恢复">↺</button>'}
  li.innerHTML=
    '<div class="swl l '+sp.right.cls+'">'+sp.right.text+'</div>'+
    '<div class="swl r '+sp.left.cls+'">'+sp.left.text+'</div>'+
    '<div class="swc"><span class="ckbox'+(sel?' on':'')+'" data-a="ck"><b>'+(sel?'✓':'')+'</b></span>'+
      '<span class="no">'+no+'</span><span class="ti">'+(it.title||'')
        +((it.artist&&!(it.title||'').includes(it.artist))?'<i class="ar">'+it.artist+'</i>':'')+'</span>'+
      '<span class="du">'+fm(it.dur||0)+'</span><span class="op">'+ops+'</span></div>'+
    (TOAST.id===it.id&&Date.now()<TOAST.until
      ?'<div class="toast '+TOAST.cls+'">'+TOAST.text+'</div>':'');
  li.querySelectorAll('.op button').forEach(b=>{
    b.onclick=e=>{e.stopPropagation();rowAct(k,it,b.dataset.a)};
  });
  const ck=li.querySelector('.ckbox');
  if(ck)ck.onclick=e=>{e.stopPropagation();toggleSel(k,it.id)};
  li.onclick=()=>rowAct(k,it,'tap');
  attachSwipe(li,k,it);
  return li;
}
function load(){fetch('/api/state').then(r=>r.json()).then(s=>{S=s;LASTLOAD=Date.now();render()})}
document.querySelectorAll('#modes button').forEach(b=>{
  b.onclick=()=>{modePopClose();api('/api/mode',{mode:b.dataset.m}).then(load)}});
const MODEN={list:'列表循环',single:'单曲循环',shuffle:'随机',once:'顺序一次'};
function modeLabel(){
  const b=document.getElementById('mbtn'); if(!b)return;
  b.textContent=(MODEN[S.mode]||'列表循环')+' ▾';
}
function modePop(e){
  if(e)e.stopPropagation();
  const p=document.getElementById('modes'); if(!p)return;
  p.classList.toggle('open'); modeLabel();
}
function modePopClose(){const p=document.getElementById('modes'); if(p)p.classList.remove('open')}
/* ---- 列表排序（搜索框右边的按钮）：按当前列表重排并落库 ---- */
function sortPop(e){
  if(e)e.stopPropagation();
  modePopClose();
  const p=document.getElementById('sorts'); if(p)p.classList.toggle('open');
}
function sortClose(){const p=document.getElementById('sorts'); if(p)p.classList.remove('open')}
document.addEventListener('click',e=>{
  const p=document.getElementById('sorts');
  if(p&&p.classList.contains('open')&&!p.contains(e.target)&&e.target.id!=='sortbtn')sortClose();
});
function _nameKey(t){const s=String(t==null?'':t).replace(/^[\s\d.、_()（）\-]+/,'').trim();return s||String(t==null?'':t)}
function _artistOf(t){const s=String(t==null?'':t);const i=s.lastIndexOf(' - ');return i<0?'':s.slice(i+3)}
function _zh(a,b){try{return a.localeCompare(b,'zh-Hans-CN',{numeric:true,sensitivity:'base'})}catch(e){return a<b?-1:(a>b?1:0)}}
function sortApply(by){
  sortClose();
  const k=(TAB==='qtrash'||TAB==='ftrash')?(TAB==='qtrash'?'queue':'favs'):TAB;
  const arr=arrOf(k).slice();
  if(arr.length<2)return;
  if(by==='title')arr.sort((a,b)=>_zh(_nameKey(a.title),_nameKey(b.title)));
  else if(by==='artist')arr.sort((a,b)=>{const x=a.artist||_artistOf(a.title),y=b.artist||_artistOf(b.title);
    if(!x&&y)return 1; if(x&&!y)return -1; return _zh(x||'',y||'')||_zh(_nameKey(a.title),_nameKey(b.title))});
  else if(by==='dur')arr.sort((a,b)=>(a.dur||0)-(b.dur||0));
  else if(by==='dur_desc')arr.sort((a,b)=>(b.dur||0)-(a.dur||0));
  else if(by==='reverse')arr.reverse();
  else return;
  api('/api/sort',{list:k,ids:arr.map(x=>x.id)}).then(r=>{
    const btn=document.getElementById('sortbtn');
    if(btn){btn.textContent=(r&&r.ok)?('已重排 '+arr.length):'失败';setTimeout(()=>{btn.textContent='排序 ▾'},1600)}
    load();
  }).catch(()=>{const btn=document.getElementById('sortbtn');
    if(btn){btn.textContent='失败';setTimeout(()=>{btn.textContent='排序 ▾'},1600)}});
}
document.querySelectorAll('#sorts button').forEach(b=>{b.onclick=()=>sortApply(b.dataset.s)});
document.addEventListener('click',e=>{
  const p=document.getElementById('modes');
  if(p&&p.classList.contains('open')&&!p.contains(e.target)&&e.target.id!=='mbtn')modePopClose();
});
function pushShow(){
  const m=S.push||'download';
  document.querySelectorAll('#pushmodes button').forEach(b=>b.classList.toggle('on',b.dataset.p===m));
  const t=document.getElementById('pushtip');
  if(t)t.textContent = m==='direct'
    ? '直投：把平台直链直接交给音箱，几秒出声、不占磁盘；B站这类要鉴权头的源会自动退回下载。'
    : '下载投：先存本机再放，断网也能放、可任意跳转，首响要等下载完。';
}
document.querySelectorAll('#pushmodes button').forEach(b=>{
  b.onclick=()=>api('/api/push',{push:b.dataset.p}).then(load)});

function artShow(){
  const b=S.bf||{}, bd=document.getElementById('arbadge'), t=document.getElementById('artip');
  if(bd)bd.textContent=b.running?((b.done||0)+' / '+(b.total||0)+' 首'):(b.total?((b.found||0)+' / '+b.total+' 首'):'');
  if(!t)return;
  if(b.running)t.textContent='正在补：'+(b.done||0)+' / '+(b.total||0)+'（已认出 '+(b.found||0)+' 首）';
  else if(b.total&&!b.running)t.textContent='上次：'+b.total+' 首里 '+(b.found||0)+' 首有歌手名'
    +(b.skipped?('，'+b.skipped+' 首被网易云限流跳过，过一会儿再点一次「补齐歌手名」'):'；剩下的网易云也查不到，就先空着');
}
function artBackfill(){
  const t=document.getElementById('artip');
  if(t)t.textContent='正在启动（会重新判定所有歌，几分钟，跑的时候能正常听歌）…';
  api('/api/artist/backfill',{force:true}).then(r=>{
    if(t)t.textContent=r&&r.running?'已经在补了，等它跑完':(r.force?'开始重算全部歌手名，可以继续听歌':'开始补齐，可以继续听歌');
    load();
  }).catch(()=>{if(t)t.textContent='启动失败：网络错误'});
}
function pfShow(){
  const p=S.pf||{}, bd=document.getElementById('pfbadge'), t=document.getElementById('pftip');
  if(bd)bd.textContent=p.running?((p.done||0)+'/'+(p.total||0)):'';
  if(!t)return;
  if(p.running)t.textContent='正在下载：'+(p.title||'')+'（'+(p.done||0)+' / '+(p.total||0)+'）'
    +(p.err?('　出错：'+p.err):'');
  else if(p.err)t.textContent='上次预下载出错：'+p.err;
}
function pfGo(n){
  const t=document.getElementById('pftip');
  if(t)t.textContent='正在启动…';
  api('/api/prefetch',{n:n}).then(r=>{
    if(t)t.textContent=r&&r.running?'已经在预下载了':(r&&r.ok===false?r.error:(r&&r.total
      ?('开始预下载 '+r.total+' 首：'+((r.titles||[]).join('、')))
      :(r&&r.cached?('这 '+r.cached+' 首已经缓存好了，点播放直接出声'):'没有要下载的')));
    load();
  }).catch(()=>{if(t)t.textContent='启动失败：网络错误'});
}
const EQN={off:'关闭',bass:'重低音',vocal:'人声',pop:'流行',custom:'自定义'};
function eqShow(st){
  const e=(st&&st.eq)||S.eq||{preset:'off',bass:0,mid:0,treble:0};
  document.querySelectorAll('#eqmodes button').forEach(b=>b.classList.toggle('on',b.dataset.e===e.preset));
  const set=(id,v)=>{const el=document.getElementById(id); if(el&&document.activeElement!==el)el.value=v;};
  set('eqb',e.bass); set('eqm',e.mid); set('eqt',e.treble);
  const lbl=(id,v)=>{const el=document.getElementById(id); if(el)el.textContent=(v>0?'+':'')+v;};
  lbl('eqbv',e.bass); lbl('eqmv',e.mid); lbl('eqtv',e.treble);
  const hasF=(st&&st.eq_ffmpeg!==undefined)?!!st.eq_ffmpeg:!!S.eq_ffmpeg;
  const bd=document.getElementById('eqbadge'); if(bd)bd.textContent=EQN[e.preset]||'关闭';
  const tp=document.getElementById('eqtip'); if(tp)tp.textContent=hasF
    ?'均衡器在下载投（本机转码）时生效；直投会自动改走下载；切换后重新播放当前曲目生效。'
    :'服务器未安装 ffmpeg，均衡器不可用（在服务器上 apk add ffmpeg 一次即可）。';
}
let eqTimer=null;
function eqSet(preset){
  api('/api/eq',{preset}).then(st=>{S.eq=st.eq;S.eq_ffmpeg=st.ffmpeg;eqShow(S)}).catch(()=>{});
}
function eqDrag(){
  const b=parseInt(document.getElementById('eqb').value)||0;
  const m=parseInt(document.getElementById('eqm').value)||0;
  const t=parseInt(document.getElementById('eqt').value)||0;
  const lbl=(id,v)=>{const el=document.getElementById(id); if(el)el.textContent=(v>0?'+':'')+v;};
  lbl('eqbv',b); lbl('eqmv',m); lbl('eqtv',t);
  clearTimeout(eqTimer);
  eqTimer=setTimeout(()=>{api('/api/eq',{preset:'custom',bass:b,mid:m,treble:t})
    .then(st=>{S.eq=st.eq;S.eq_ffmpeg=st.ffmpeg;eqShow(S)}).catch(()=>{})},250);
}
document.querySelectorAll('#eqmodes button').forEach(b=>{b.onclick=()=>eqSet(b.dataset.e)});
eqShow(S);
function sheetOpen(){const d=document.getElementById('sheet'); if(d)d.classList.remove('hide')}
function sheetClose(){const d=document.getElementById('sheet'); if(d)d.classList.add('hide')}
const CCTXT={keep:'全部保留：永不自动删，缓存会一直变大',
 lru:'只留最近用的 N 首，正在放和下一首永远保留（推荐）',
 after:'每首播完就删掉它的文件，再听得重新下载',
 cap:'总量超过上限就删最久没用的，直到降到上限以下'};
function ccShow(st){
  const c=(st&&st.cfg)||S.cache||{mode:'lru',n:12,cap:3000};
  document.querySelectorAll('#ccmodes button').forEach(b=>b.classList.toggle('on',b.dataset.c===c.mode));
  document.getElementById('ccn').value=c.n||12;
  document.getElementById('cccap').value=c.cap||3000;
  document.getElementById('ccbadge').textContent=st?((st.files||0)+' 个 / '+(st.mb||0)+' MB'):'';
  document.getElementById('cctip').textContent=(CCTXT[c.mode]||'')
    +(st&&st.free_mb!=null?('　剩余 '+st.free_mb+' MB'):'')
    +(st&&st.removed?('　已清理 '+st.removed+' 个 / '+st.freed_mb+' MB'):'');
}
function ccLoad(){fetch('/api/cache').then(r=>r.json()).then(st=>{S.cache=st.cfg;ccShow(st)})}
function ccSet(m){api('/api/cache',{mode:m}).then(st=>{S.cache=st.cfg;ccShow(st)})}
function ccSave(){api('/api/cache',{n:parseInt(document.getElementById('ccn').value)||12,
 cap:parseInt(document.getElementById('cccap').value)||3000}).then(st=>{S.cache=st.cfg;ccShow(st)})}
document.querySelectorAll('#ccmodes button').forEach(b=>{b.onclick=()=>ccSet(b.dataset.c)});
function klShow(st){
  const k=(st&&st.keepalive)||S.keepalive||{mode:'auto'};
  document.querySelectorAll('#klmodes button').forEach(b=>b.classList.toggle('on',b.dataset.k===k.mode));
  document.getElementById('klbadge').textContent=k.available?(k.on?'保活中':'待机'):'不可用';
  document.getElementById('kltip').textContent=({auto:'只在推流/下载时持有，停播自动释放（推荐）',
    always:'一直持有，最稳但耗电高',off:'完全不保活，待机可能断流'}[k.mode]||'')
    +(k.on&&k.held_s!=null?('　已保活 '+fm(k.held_s)):(k.idle_s>=0?('　上次拉流 '+fm(k.idle_s)+' 前'):''))
    +(k.err?('　错误：'+k.err):'');
}
function klSet(m){api('/api/keepalive',{mode:m}).then(st=>{S.keepalive=st;klShow(st)})}
document.querySelectorAll('#klmodes button').forEach(b=>{b.onclick=()=>klSet(b.dataset.k)});
klShow();
function odShow(src){
  const o=(src&&src.od)||S.od||{on:false,idle:900,serving:true};
  document.querySelectorAll('#odmodes button').forEach(b=>b.classList.toggle('on',(b.dataset.o==='1')===!!o.on));
  document.getElementById('odbadge').textContent=o.serving?'主服务在跑':'小监听器待命';
  const el=document.getElementById('odmin');
  if(document.activeElement!==el)el.value=Math.round((o.idle||900)/60);
  document.getElementById('odtip').textContent=o.on
    ?('闲置 '+Math.round((o.idle||900)/60)+' 分钟没访问就退回监听器（内存 22.7MB，CPU 归零），下次打开自动唤醒约 1.8 秒')
    :'关：服务一直常驻（25.8MB，空闲约占单核 1%）';
}
function odSet(on){api('/api/ondemand',{on:!!on}).then(st=>{S.od=st;odShow({od:st})})}
function odIdle(){api('/api/ondemand',{idle:(parseInt(document.getElementById('odmin').value)||15)*60}).then(st=>{S.od=st;odShow({od:st})})}
document.querySelectorAll('#odmodes button').forEach(b=>{b.onclick=()=>odSet(b.dataset.o==='1')});
odShow();
ccLoad();
document.getElementById('inp').addEventListener('keydown',e=>{if(e.key==='Enter')add('queue')});
bindSleep();
let qrt=null;
function hideq(){document.getElementById('logincard').classList.add('hide');
  if(qrt){clearInterval(qrt);qrt=null}}
function loginui(){
  if(S.logged){if(confirm('已登录 '+S.uname+'。要退出登录吗？')){
    api('/api/logout').then(()=>load())}return}
  api('/api/login/start').then(r=>{
    if(!r.url){alert('生成二维码失败');return}
    const box=document.getElementById('qrbox');
    try{
      const qr=qrcode(0,'M');qr.addData(r.url);qr.make();
      box.innerHTML=qr.createImgTag(6,4);
    }catch(e){box.textContent='二维码生成失败'}
    document.getElementById('logincard').classList.remove('hide');
    document.getElementById('qrmsg').textContent='请用 B站 App 扫一扫';
    document.getElementById('logincard').scrollIntoView({behavior:'smooth'});
    if(qrt)clearInterval(qrt);
    qrt=setInterval(()=>{
      fetch('/api/login/poll?key='+encodeURIComponent(r.key)).then(x=>x.json()).then(p=>{
        document.getElementById('qrmsg').textContent=p.msg||'';
        if(p.ok){clearInterval(qrt);qrt=null;
          document.getElementById('qrmsg').textContent='登录成功：'+p.uname;
          setTimeout(()=>{hideq();load()},1200)}
      }).catch(()=>{})
    },2000);
  })
}
// ===== 触摸板式惯性滑动（按住上下拖：离原位越远滚越快，越近越慢）=====
const rail=document.getElementById('rail'), thumb=document.getElementById('thumb');
let padOn=false, py0=0, pdy=0, raf=null;
const LIM=140;            // 最大位移
function padLoop(){
  if(Math.abs(pdy)>2){
    const n=Math.min(1, Math.abs(pdy)/LIM);
    window.scrollBy(0, Math.sign(pdy)*Math.pow(n,1.55)*70);
    raf=requestAnimationFrame(padLoop);
  } else { raf=null; }
}
rail.addEventListener('pointerdown',e=>{
  padOn=true; py0=e.clientY; pdy=0; rail.classList.add('live');
  try{rail.setPointerCapture(e.pointerId)}catch(_){}
  e.preventDefault();
});
rail.addEventListener('pointermove',e=>{
  if(!padOn) return; e.preventDefault();
  pdy=e.clientY-py0;
  const d=Math.max(-LIM, Math.min(LIM, pdy));
  thumb.style.transform='translateY('+d+'px)';
  if(!raf) raf=requestAnimationFrame(padLoop);
});
function padEnd(){
  padOn=false; pdy=0; rail.classList.remove('live');
  thumb.style.transform='translateY(0)';
  if(raf){cancelAnimationFrame(raf); raf=null;}
}
rail.addEventListener('pointerup',padEnd);
rail.addEventListener('pointercancel',padEnd);
rail.addEventListener('pointerleave',padEnd);

bindBar();applyLyrStyle();if(typeof LYRAUTO!=='undefined'){const mb=document.getElementById('lyrmode');if(mb)mb.textContent=LYRAUTO?'自动':'手动'}
load();setInterval(load,2000);setInterval(()=>tickLyr(false),250);
</script></body></html>
"""


def make_server():
    fd = os.environ.get("LISTEN_FD")
    if fd:
        try:
            sock = socket.socket(fileno=int(fd))
            srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler, bind_and_activate=False)
            try:
                srv.socket.close()
            except Exception:
                pass
            srv.socket = sock
            srv.server_address = sock.getsockname()
            srv.server_name, srv.server_port = srv.server_address[0], srv.server_address[1]
            return srv
        except Exception as e:
            sys.stderr.write("接管监听 socket 失败：%s（改为自己 bind）\n" % e)
    return http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)


def main():
    argv = sys.argv[1:]
    if "--sleep" in argv:
        fd = None
        if "--fd" in argv:
            try:
                fd = int(argv[argv.index("--fd") + 1])
            except Exception:
                fd = None
        sleep_main(fd)
        return
    load(); _load_dev()
    _fill_devctl()                       # 老配置只有 ip/name：启动补一次控制地址
    global ENGINE, SRV_SOCK
    ENGINE = Engine(); ENGINE.start()
    try:
        discover(force=not bool(DEV.get("model")))   # 首次或缺型号时重新嗅探，拿真型号
    except Exception:
        pass
    try:
        get_volume()
    except Exception:
        pass
    if logged_in():
        try:
            nav = http_get("https://api.bilibili.com/x/web-interface/nav", with_cookie=True)
            ENG["uname"] = (nav.get("data") or {}).get("uname") or ""
        except Exception:
            pass
    srv = make_server()
    SRV_SOCK = srv.socket
    od_touch()
    print("DLNA 音乐中控: http://%s:%d" % (local_ip(), PORT))
    sys.stderr.write("listening %d\n" % PORT)
    if od_on():
        threading.Thread(target=od_tick, daemon=True).start()
        sys.stderr.write("ondemand: 闲置 %ds 转休眠\n" % od_cfg()["idle"])
    srv.serve_forever()


ENGINE = None
if __name__ == "__main__":
    main()
