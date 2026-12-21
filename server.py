# -*- coding: utf-8 -*-
"""
AALTS TTS Bridge  ——  给在线听力工具 AALTS 用的本地 TTS 桥
============================================================
一个零框架依赖的本地 HTTP 服务（只用 Python 标准库 + 可选 edge-tts / pywin32），
把「高音质神经语音」变成浏览器可直接调用的接口，并附带一个 speechSynthesis 补丁，
让 https://creativelearn.netlify.app/app/aalts/ 这类纯前端页面**不改一行源码**就用上：

  * edge 引擎：edge-tts（微软 Edge 在线神经语音，支持语速 / 音调 / 音量）
  * sapi 引擎：Windows SAPI5（可用 NaturalVoiceSAPIAdapter 暴露的 Azure/Edge 自然语音，
                也可用系统本地离线语音 Huihui / Zira）

语音之外，服务端只做「逐句合成」，语速/音调在合成时生效，停顿由前端拼装层精确插入。

启动：  python server.py            # 默认 http://127.0.0.1:8765
        python server.py --port 9000
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import mimetypes
import os
import random
import re
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# 云端 / 容器环境：平台会注入 PORT，并且文件系统常常只读。
# 本地运行时 PORT / AALTS_TTS_PORT 都没设置 → 走原来的 127.0.0.1:8765。
_ENV_PORT = os.environ.get("PORT") or os.environ.get("AALTS_TTS_PORT")
IS_CLOUD = bool(os.environ.get("PORT"))


def _pick_dir(preferred: str, env_key: str, sub: str) -> str:
    """优先用环境变量指定的目录；不可写就退到系统临时目录，保证云端也能跑。"""
    cand = os.environ.get(env_key) or preferred
    for path in (cand, os.path.join(tempfile.gettempdir(), "aalts-tts", sub)):
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".w")
            with open(probe, "w") as f:
                f.write("1")
            os.remove(probe)
            if path != cand:
                log_hint = "[warn] %s 不可写，改用 %s" % (cand, path)
                print(log_hint, file=sys.stderr, flush=True)
            return path
        except Exception:
            continue
    return tempfile.mkdtemp(prefix="aalts-" + sub + "-")


CACHE_DIR = _pick_dir(os.path.join(BASE_DIR, "cache"), "AALTS_TTS_CACHE", "cache")
DEBUG_DIR = _pick_dir(os.path.join(BASE_DIR, "debug"), "AALTS_TTS_DEBUG", "debug")

HOST = os.environ.get("AALTS_TTS_HOST") or ("0.0.0.0" if _ENV_PORT else "127.0.0.1")
PORT = int(_ENV_PORT or 8765)
def _read_version():
    try:
        with open(os.path.join(BASE_DIR, "VERSION"), encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v
    except Exception:
        pass
    return "12.20"


VERSION = _read_version()

# ----------------------------------------------------------------------------
# 工具
# ----------------------------------------------------------------------------


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def clamp(v, lo, hi, default=0.0):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def sha1(*parts) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update(str(p).encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


def strip_tags(text: str) -> str:
    """去掉 SSML 标签，只留可朗读文本（edge 引擎不接受标记）。"""
    text = re.sub(r"<break[^>]*>", " ， ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return re.sub(r"[ \t]+", " ", text).strip()


def wav_info(path: str):
    try:
        with wave.open(path) as f:
            return {
                "rate": f.getframerate(),
                "frames": f.getnframes(),
                "seconds": round(f.getnframes() / float(f.getframerate()), 3),
            }
    except Exception:
        return {}


def wav_concat(parts, out_path, gap_ms=0):
    """把多个同格式 WAV 拼成一个，句间插入精确静音。"""
    if not parts:
        return None
    with wave.open(parts[0]) as p0:
        params = p0.getparams()
    total_gap = int(params.framerate * gap_ms / 1000.0)
    silence = b"\x00" * (total_gap * params.sampwidth * params.nchannels)
    with wave.open(out_path, "wb") as out:
        out.setparams(params)
        for i, p in enumerate(parts):
            with wave.open(p) as f:
                out.writeframes(f.readframes(f.getnframes()))
            if silence and i != len(parts) - 1:
                out.writeframes(silence)
    return wav_info(out_path)


# ----------------------------------------------------------------------------
# 引擎：Edge TTS（在线神经语音）
# ----------------------------------------------------------------------------


class EdgeEngine:
    id = "edge"
    label = "Edge 在线神经语音（edge-tts）"

    def __init__(self):
        self.ok = False
        self.note = ""
        try:
            import edge_tts  # noqa

            self._edge_tts = edge_tts
            self.ok = True
            self.note = "需联网；支持语速/音调/音量，音质最好"
        except Exception as e:  # pragma: no cover
            self.note = f"未安装 edge-tts：{e}。执行  pip install edge-tts  后重启"
        self._voices = None
        self._lock = threading.Lock()

    # -- 语音表 ------------------------------------------------------------
    def voices(self):
        if not self.ok:
            return []
        with self._lock:
            if self._voices is None:
                try:
                    import asyncio

                    self._voices = asyncio.run(self._edge_tts.list_voices())
                except Exception as e:
                    log("拉取 Edge 语音表失败:", e)
                    self._voices = []
                    return []
            out = []
            for v in self._voices:
                short = v.get("ShortName", "")
                loc = v.get("Locale", "")
                out.append(
                    {
                        "id": "edge:" + short,
                        "engine": "edge",
                        "short": short,
                        "name": v.get("FriendlyName", short),  # 已含 Microsoft/Online(Natural)，AALTS 正则能识别
                        "lang": loc,
                        "gender": v.get("Gender", ""),
                        "online": True,
                        "pitch": True,
                        "rate": True,
                    }
                )
            return out

    # -- 合成 --------------------------------------------------------------
    def synth(self, text: str, voice: str, rate: float, pitch_semitone: float, volume: float):
        import asyncio

        short = voice.split(":", 1)[1] if voice.startswith("edge:") else voice
        rate_pct = int(round((rate - 1.0) * 100))
        rate_pct = int(max(-60, min(150, rate_pct)))
        pitch_hz = int(round(pitch_semitone * 12))  # 半音 → Hz（近似，12Hz≈1 半音）
        pitch_hz = int(max(-120, min(120, pitch_hz)))
        vol_pct = int(round((volume - 1.0) * 100))
        vol_pct = int(max(-80, min(60, vol_pct)))

        async def _run():
            c = self._edge_tts.Communicate(
                strip_tags(text),
                short,
                rate=f"{rate_pct:+d}%",
                pitch=f"{pitch_hz:+d}Hz",
                volume=f"{vol_pct:+d}%",
            )
            buf = bytearray()
            async for ch in c.stream():
                if ch.get("type") == "audio":
                    buf += ch["data"]
            return bytes(buf)

        data = asyncio.run(_run())
        if not data:
            raise RuntimeError("Edge TTS 返回空音频（可能网络被拦或语音名无效）")
        return data, "audio/mpeg", "mp3"


# ----------------------------------------------------------------------------
# 引擎：Windows SAPI5（可对接 NaturalVoiceSAPIAdapter）
# ----------------------------------------------------------------------------

LCID_LANG = {
    "804": "zh-CN",
    "404": "zh-TW",
    "c04": "zh-HK",
    "409": "en-US",
    "809": "en-GB",
    "40c": "fr-FR",
    "411": "ja-JP",
    "412": "ko-KR",
    "40a": "es-ES",
    "419": "ru-RU",
    "407": "de-DE",
}


class SapiEngine:
    id = "sapi"
    label = "Windows SAPI5（NaturalVoiceSAPIAdapter / 本地语音）"

    def __init__(self):
        self.ok = False
        self.note = ""
        self._local = threading.local()
        try:
            import win32com.client  # noqa
            import pythoncom  # noqa

            self._win32 = win32com.client
            self._pythoncom = pythoncom
            self.ok = True
            self.note = "调用系统 SAPI5；装了 NaturalVoiceSAPIAdapter 就能用 Yunyang/Ava 等自然语音"
        except Exception as e:
            self.note = f"仅 Windows 可用（缺少 pywin32）：{e}"
        self._voices = None
        self._lock = threading.Lock()

    def _voice(self):
        """每个线程一个 SpVoice（COM 单元线程要求）。"""
        v = getattr(self._local, "voice", None)
        if v is None:
            self._pythoncom.CoInitialize()
            v = self._win32.Dispatch("SAPI.SpVoice")
            self._local.voice = v
        return v

    def voices(self):
        if not self.ok:
            return []
        with self._lock:
            if self._voices is not None:
                return self._voices
            try:
                sp = self._voice()
                col = sp.GetVoices()
                out = []
                for i in range(col.Count):
                    vo = col.Item(i)
                    desc = vo.GetDescription()
                    lcid = ""
                    lang = "en-US"
                    gender = ""
                    try:
                        lcid = str(vo.GetAttribute("Language")).lower()
                        lang = LCID_LANG.get(lcid, "en-US")
                        gender = vo.GetAttribute("Gender")
                    except Exception:
                        pass
                    out.append(
                        {
                            "id": "sapi:" + desc,
                            "engine": "sapi",
                            "short": desc,
                            "name": desc,
                            "lang": lang,
                            # NaturalVoiceSAPIAdapter 的自然语音描述里带 Online (Natural)
                            "gender": "Female" if "female" in lcid else gender,
                            "online": "online" in desc.lower(),
                            "pitch": False,  # SAPI 自然语音会忽略 prosody pitch，实测无效
                            "rate": True,
                        }
                    )
                self._voices = out
            except Exception as e:
                log("枚举 SAPI 语音失败:", e)
                self._voices = []
            return self._voices

    def synth(self, text, voice, rate, pitch_semitone, volume):
        desc = voice.split(":", 1)[1] if voice.startswith("sapi:") else voice
        sp = self._voice()
        col = sp.GetVoices()
        idx = -1
        for i in range(col.Count):
            if col.Item(i).GetDescription() == desc:
                idx = i
                break
        if idx < 0:
            raise RuntimeError(f"找不到 SAPI 语音：{desc}")

        rate_pct = int(round((rate - 1.0) * 100))
        rate_pct = int(max(-90, min(200, rate_pct)))
        vol = int(round(clamp(volume, 0, 1, 1.0) * 100))
        lang = "zh-CN" if desc.lower().find("chinese") >= 0 or "zh" in desc.lower() else "en-US"

        # SAPI 的 <break>/<pitch> 在自然语音下不可靠，停顿交给前端拼装层，这里只调速与音量
        ssml = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="%s">'
            '<prosody rate="%+d%%" volume="%d">%s</prosody></speak>'
            % (lang, rate_pct, vol, _xml_escape(strip_tags(text)))
        )
        out = os.path.join(CACHE_DIR, "_sapi_%s_%s.wav" % (os.getpid(), threading.get_ident()))
        fs = self._win32.Dispatch("SAPI.SpFileStream")
        try:
            fs.Open(out, 3)  # SSFMCreateForWrite
            sp.Voice = col.Item(idx)
            sp.AudioOutputStream = fs
            sp.Speak(ssml, 8)  # SVSFIsXML
        finally:
            try:
                fs.Close()
            except Exception:
                pass
            try:
                sp.AudioOutputStream = None
            except Exception:
                pass
        with open(out, "rb") as f:
            data = f.read()
        try:
            os.remove(out)
        except OSError:
            pass
        return data, "audio/wav", "wav"


def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


ENGINES = {}


def init_engines():
    for cls in (EdgeEngine, SapiEngine):
        try:
            e = cls()
        except Exception as ex:  # pragma: no cover
            log("引擎初始化失败", cls.id, ex)
            continue
        ENGINES[e.id] = e
    for e in ENGINES.values():
        log(f"引擎 {e.id}: {'OK' if e.ok else '不可用'} — {e.note}")


def get_engine(vid: str):
    if ":" in vid:
        eid = vid.split(":", 1)[0]
    elif vid.lower().startswith("microsoft"):
        eid = "sapi"
    else:
        eid = "edge"
    eng = ENGINES.get(eid)
    if not eng or not eng.ok:
        # 优雅回退：sapi 挂了就用 edge
        for alt in ENGINES.values():
            if alt.ok:
                return alt
        raise RuntimeError("没有任何可用 TTS 引擎")
    return eng


# ----------------------------------------------------------------------------
# 合成 + 缓存
# ----------------------------------------------------------------------------

_mem_cache: dict[str, tuple[bytes, str, str]] = {}
_mem_lock = threading.Lock()
_synth_lock = threading.Lock()  # SAPI 输出文件互斥，简单稳妥


def synthesize(text: str, voice: str, rate=1.0, pitch=0.0, volume=1.0):
    text = (text or "").strip()
    if not text:
        raise ValueError("text 为空")
    rate = clamp(rate, 0.3, 3.0, 1.0)
    pitch = clamp(pitch, -8.0, 8.0, 0.0)
    volume = clamp(volume, 0.0, 1.0, 1.0)

    key = sha1(voice, round(rate, 3), round(pitch, 3), round(volume, 3), text)
    with _mem_lock:
        hit = _mem_cache.get(key)
    if hit:
        return hit

    # 磁盘缓存
    for ext, mime in (("mp3", "audio/mpeg"), ("wav", "audio/wav")):
        p = os.path.join(CACHE_DIR, key + "." + ext)
        if os.path.exists(p) and os.path.getsize(p) > 0:
            with open(p, "rb") as f:
                data = f.read()
            with _mem_lock:
                _mem_cache[key] = (data, mime, ext)
            return data, mime, ext + "-disk"

    eng = get_engine(voice)
    if eng.id == "sapi":
        # SAPI 走 COM，共用会话与临时文件，必须串行
        with _synth_lock:
            data, mime, ext = eng.synth(text, voice, rate, pitch, volume)
    else:
        # Edge 是纯网络 IO，并发安全；不加锁才能让 /export/zip 并发预合成真正生效
        data, mime, ext = eng.synth(text, voice, rate, pitch, volume)
    p = os.path.join(CACHE_DIR, key + "." + ext)
    with open(p, "wb") as f:
        f.write(data)
    with _mem_lock:
        _mem_cache[key] = (data, mime, ext)
        if len(_mem_cache) > 400:
            _mem_cache.pop(next(iter(_mem_cache)))
    return data, mime, ext


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------

# edge-tts 输出：MPEG-2 Layer III / 48kbps / 24kHz / mono / CBR，
# 每帧 144 字节 = 576 samples = 24ms，且没有 ID3/Xing 头。
# 同参数的帧流可直接首尾相接；「帧头 + 全 0 载荷」就是一帧静音。
_SILENCE_MP3_FRAME = bytes.fromhex("fff364c4") + bytes(140)

SHIM_CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Range",
    "Access-Control-Allow-Private-Network": "true",
    "Access-Control-Max-Age": "86400",
}


# ---------- AI 生成听力长对话（服务端代理 Netlify 的 ai-proxy，密钥不落本地） ----------
AI_PROXY_URL = "https://creativelearn.netlify.app/api/ai-proxy"
# 难度等级与 AALTS（creativelearner.org/app/aalts）保持一致；默认 CET-4。
# lang=zh 出中文对话（问题用「问题N：」），lang=en 出英文对话（问题用「Question N.」）。
LISTENING_LEVELS = {
    "HSK3 汉语":       {"lang": "zh", "words": "80–120 字",  "desc": "HSK3 初级，简单日常短句"},
    "HSK4 汉语":       {"lang": "zh", "words": "120–180 字", "desc": "HSK4 初中级，日常交流"},
    "HSK5 汉语":       {"lang": "zh", "words": "180–250 字", "desc": "HSK5 中级，表达较连贯"},
    "HSK6 汉语":       {"lang": "zh", "words": "250–320 字", "desc": "HSK6 中高级，语义较复杂"},
    "HSK 七—九级":     {"lang": "zh", "words": "300–400 字", "desc": "HSK 七至九级，高级汉语"},
    "MHK 三级":        {"lang": "zh", "words": "150–220 字", "desc": "MHK 三级，少数民族汉语中级"},
    "MHK 四级":        {"lang": "zh", "words": "220–300 字", "desc": "MHK 四级，少数民族汉语高级"},
    "中考英语":        {"lang": "en", "words": "120–180",    "desc": "中考英语，初中难度"},
    "高考英语":        {"lang": "en", "words": "180–240",    "desc": "高考英语，高中难度"},
    "CET-4":           {"lang": "en", "words": "200–260",    "desc": "大学英语四级"},
    "CET-6":           {"lang": "en", "words": "220–320",    "desc": "大学英语六级"},
    "考研英语 / 复试": {"lang": "en", "words": "250–330",    "desc": "考研英语含复试，较高难度"},
    "TEM-4 专四":      {"lang": "en", "words": "250–330",    "desc": "英语专业四级"},
    "TEM-8 专八":      {"lang": "en", "words": "300–400",    "desc": "英语专业八级，高难度"},
    "雅思听力":        {"lang": "en", "words": "280–380",    "desc": "IELTS 听力，真实生活场景"},
    "托福听力":        {"lang": "en", "words": "300–420",    "desc": "TOEFL 听力，学术场景"},
}
# 中英文题材池，随机抽一个让每次生成不重样
LISTENING_TOPICS_ZH = [
    "在公园讨论周末计划", "逛超市买东西", "在学校图书馆借书", "问路与交通方式",
    "在医院看病与预约", "在餐厅点餐与订位", "租房咨询（租金、押金）", "在银行办理业务",
    "购物退换货与客服沟通", "讨论天气与季节", "介绍家乡与旅行见闻", "校园里讨论课程与考试",
]
# 英文题材必须用英文写：否则提示词里「中文题材 + 全部用英文」会让模型把中文词搬进英文句子
# （实例：题材「机场值机与航班改签」→ 模型输出 "Go to the改签柜台 at Gate 5"）。
LISTENING_TOPICS_EN = [
    "two students discussing course selection and semester plans",
    "borrowing and renewing books at a library", "a job interview Q&A",
    "renting an apartment (rent, deposit, transportation)", "airport check-in and flight rebooking",
    "seeing a doctor and making an appointment", "restaurant reservation and ordering food",
    "returns, exchanges and customer service", "travel planning and sightseeing inquiries",
    "gym membership and class schedules", "an advisor and a student discussing a thesis topic",
    "package delivery and address changes", "club recruitment and event planning",
    "bargaining over a used car", "opening a bank account and banking services",
]

# CET 真题体裁（用户 2026-12-14 定：短对话/长对话/新闻/篇章/讲座五种）。
# mono=True 为单人独白（新闻/篇章/讲座），False 为男女对话（长对话/短对话）。问题一律开放式无选项 + 10 秒停顿。
# multi=True 为「多篇独立材料+各1题」（短对话4段各1题），与其余「一篇材料+4题」骨架不同。
# 声音分工：独白正文 [男]、问题 [女]；对话正文男女交替、问题统一 [女]（考官提问）。
GENRE_META = {
    "short":   {"label": "短对话",   "en": "Short Conversations", "mono": False, "multi": True,
                "zh_req": "4 段彼此独立的简短男女对话，每段 2 至 4 轮、题材各不相同，每段后跟 1 个理解问题",
                "en_req": "4 short independent conversations, each 2-4 turns between a man [男] and a woman [女] on different everyday topics, each followed by one comprehension question"},
    "convo":   {"label": "长对话",   "en": "Long Conversation", "mono": False,
                "zh_req": "两人长对话，男声 [男] 与女声 [女] 交替，围绕同一话题多轮交流",
                "en_req": "a long conversation between a man [男] and a woman [女], taking turns over several rounds on one topic"},
    "news":    {"label": "短篇新闻", "en": "News Report",       "mono": True,
                "zh_req": "短篇新闻播报，主播独白口吻（只用 [男]），含时间、地点、事件等新闻要点",
                "en_req": "a short news report in a single anchor's voice ([男] only), covering time, place and key facts"},
    "passage": {"label": "听力篇章", "en": "Passage",           "mono": True,
                "zh_req": "单人独白篇章（只用 [男]），围绕一个主题叙述或说明，结构完整",
                "en_req": "a single-speaker passage ([男] only), narrating or explaining one topic with a clear structure"},
    "lecture": {"label": "讲座/讲话", "en": "Lecture / Talk",     "mono": True,
                "zh_req": "学术讲座或讲话独白（只用 [男]），观点明确、论证层次清晰",
                "en_req": "a short academic lecture or talk ([男] only), with a clear point and well-organized argument"},
}
# 各难度配套体裁。中文考试五种全开（用户 2026-12-14 定），英语按真题板块配套且都含短对话。首项为默认（保持长对话）。
LEVEL_GENRE_MAP = {
    "HSK3 汉语": ["convo", "short", "passage", "news", "lecture"],
    "HSK4 汉语": ["convo", "short", "passage", "news", "lecture"],
    "HSK5 汉语": ["convo", "short", "passage", "news", "lecture"],
    "HSK6 汉语": ["convo", "short", "passage", "news", "lecture"],
    "HSK 七—九级": ["convo", "short", "lecture", "passage", "news"],
    "MHK 三级": ["convo", "short", "passage", "news", "lecture"],
    "MHK 四级": ["convo", "short", "passage", "news", "lecture"],
    "中考英语": ["short", "convo", "passage"], "高考英语": ["short", "convo", "passage", "news"],
    "CET-4": ["convo", "short", "news", "passage"], "CET-6": ["convo", "short", "passage", "lecture"],
    "考研英语 / 复试": ["convo", "short", "lecture", "passage"],
    "TEM-4 专四": ["news", "short", "convo", "passage"], "TEM-8 专八": ["lecture", "short", "convo", "passage"],
    "雅思听力": ["convo", "short", "passage", "lecture"], "托福听力": ["lecture", "short", "convo", "passage"],
}


def _clean_question_text(q):
    """剥离模型在问题文本里重复带上的 问题：/问题N：/Question:/Question N. 前缀。
    编号与前缀已由代码统一拼装（问题N：/Question N.），这里反复清掉 q 内残留的重复前缀，
    防止出现「问题1：问题：这位男士…」这种双重前缀。"""
    q = (q or "").strip()
    pat = re.compile(r"^(?:问题|Question)\s*(?:\d+\s*)?[.．:：、]\s*", re.I)
    for _ in range(4):
        nq = pat.sub("", q, count=1).strip()
        if nq == q:
            break
        q = nq
    return q


def _build_short_script(text, label, zh, gcfg, used_topic):
    """短对话：4 段独立对话 + 各 1 题。按【对话N】/[Cn]/Conversation N 分段；
    每段末尾留 3 秒，问题由 [女] 考官朗读 + [停顿10秒]。返回 [(dialogue_lines, question), ...]。"""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    seg_re = re.compile(
        r"^(?:【\s*对话\s*[1-4]\s*】|\[\s*C\s*[1-4]\s*\]|"
        r"(?:Short\s+)?Conversation\s*[1-4]\s*[.．:：]?|对话\s*[1-4]\s*[.．:：]?)$", re.I)
    # 先按显式段标记切；模型没写标记则整篇算一段（后续靠问题行兜底）
    groups, cur = [], None
    for ln in lines:
        if seg_re.match(ln):
            cur = []
            groups.append(cur)
        elif cur is not None:
            cur.append(ln)
    if not groups:
        groups = [lines]
    segs = []
    for g in groups:
        dlg, qs = [], []
        for ln in g:
            plain = re.sub(r"^\[(?:男|女)\]\s*", "", ln).strip()
            qp = re.match(r"^(?:问题|Question)\s*[:：.．]?\s*(.+)$", plain, re.I)
            mt = re.match(r"^\[(男|女)\]\s*(.+)$", ln)
            if qp:                                   # 明确的问题前缀
                qs.append(_clean_question_text(qp.group(1)))
            elif mt:                                 # 带角色标记 → 对话行
                dlg.append("[%s] %s" % (mt.group(1), mt.group(2).strip()))
            elif re.search(r"[?？]\s*$", plain) and dlg:  # 无标记但以问号结尾 → 问题
                qs.append(_clean_question_text(plain))
            elif dlg:
                dlg.append(plain)
        if dlg:
            segs.append((dlg, qs[0] if qs else ""))
    return segs


def ai_generate_listening(topic=None, focus=None, level=None, genre=None, _retry=0):
    """调用 Netlify 上的 GLM-4-9B-0414，按指定难度 + 体裁生成听力稿 + 问题（无选项）。
    返回 (text, used_topic)。密钥只存在 Netlify 环境变量。
    单篇体裁(convo/news/passage/lecture)：一篇材料 + 4 题；短对话(short)：4 段独立对话 + 各 1 题。
    声音分工：独白正文 [男] / 对话正文 [男][女] 交替；问题统一 [女]（考官），每题后 [停顿10秒]。"""
    level = (level or "CET-4").strip()
    cfg = LISTENING_LEVELS.get(level) or LISTENING_LEVELS["CET-4"]
    label = level if level in LISTENING_LEVELS else "CET-4"
    zh = cfg["lang"] == "zh"
    allowed = LEVEL_GENRE_MAP.get(label) or LEVEL_GENRE_MAP["CET-4"]
    genre = (genre or "").strip()
    if genre not in GENRE_META or genre not in allowed:
        genre = allowed[0]
    gcfg = GENRE_META[genre]
    mono = gcfg["mono"]
    multi = gcfg.get("multi", False)
    used_topic = topic or random.choice(LISTENING_TOPICS_ZH if zh else LISTENING_TOPICS_EN)
    focus = (focus or "").strip()
    focus_line = ("\n用户额外要求（必须融入，但不得违反上面的格式）：" + focus) if focus else ""
    g_req = gcfg["zh_req"] if zh else gcfg["en_req"]

    if multi:
        # 短对话：4 段独立小对话，每段 2-4 轮 + 1 个问题。让 AI 用「【对话N】」分段，代码统一加编号/停顿/考官标记。
        qfmt = "「问题：问题内容」" if zh else '"Question: question text"'
        prompt = (
            ("你是汉语听力命题专家。" if zh else "你是英语听力命题专家。")
            + "请编写「" + label + "」难度的 4 段独立短对话（short conversations）听力文字稿。\n"
            "硬性要求：\n"
            + ("1. 全部用中文，不要英文说明、不要翻译。\n" if zh
               else "1. Output EVERYTHING in English. NEVER use any Chinese character anywhere "
                    "(except inside the role tag [男]). No translation, no Chinese explanation.\n")
            + "2. 题材：" + used_topic + "。4 段对话场景各不相同，都是简短日常交流。\n"
            + ("3. 恰好写 4 段。每段开头独占一行写分隔标记【对话1】【对话2】【对话3】【对话4】。\n"
               "4. 每段是男女两人对话，交替用 [男] 和 [女]，每句单独成行、行首写角色标记；每段 2 至 4 轮。\n"
               "5. 每段最后另起一行写 1 个理解问题，格式严格为 " + qfmt
               + "；疑问词开头、开放式作答，不要选项、不要答案；问题从考官视角针对该段考点设计，"
                 "不要照抄对话里的原话，每个问题只写一个问句。\n"
               if zh else
               "3. Write EXACTLY 4 conversations. Start each with its own line marker [C1], [C2], [C3], [C4].\n"
               "4. Each conversation is between a man [男] and a woman [女], alternating, each sentence on its own "
               "line starting with the role tag; 2 to 4 turns per conversation.\n"
               "5. After each conversation write ONE comprehension question on its own line, format " + qfmt
               + "; start with a wh-word, open-ended, no options, no answers. Design each question from an "
                 "examiner's perspective to test comprehension — NEVER copy any line spoken in the conversation. "
                 "Write only ONE question sentence per item (no dialogue filler like 'That sounds great.').\n")
            + "6. 每行末尾都不要写任何 [停顿...] 标记；也不要写标题、Directions、说明、编号列表、"
              "markdown 或代码块。"
            + focus_line + "\n"
            "现在直接输出文稿："
        )
    else:
        qfmt = "「问题N：问题内容」（N 为 1 到 4）" if zh else '"Question N. question text" (N = 1 to 4)'
        if mono:
            r3 = ("3. 这是独白体裁，只用 [男] 一个角色标记（不要 [女]、不要 [男1] 等）。"
                  "每一句单独成行，行首写 [男]，例如：[男] 今天天气真好。\n") if zh else (
                  "3. This is a monologue. Use ONLY the [男] role tag (never [女], never [男1]). "
                  "Put each sentence on its own line starting with [男], e.g. [男] Good morning, everyone.\n")
            r4 = "4. 全文 " if zh else "4. Total "
            r4 += ("6 至 10 句，总字数 " if zh else "8 to 12 sentences, total ") + cfg["words"] + ("。\n" if zh else " words.\n")
        else:
            r3 = ("3. 只有两位角色，一律交替使用角色标记 [男] 和 [女]（不要 [男1][女1] 等）。"
                  "每个角色的每一句话单独成行，行首写角色标记，例如：[男] 今天天气真好。\n") if zh else (
                  "3. Only two speakers. Use [男] and [女] alternately (never [男1][女1]). "
                  "Put each speaker's every sentence on its own line starting with the tag, e.g. [男] Hello, how are you?\n")
            r4 = "4. 对话 " if zh else "4. "
            r4 += ("6 至 10 轮，总字数 " if zh else "8 to 12 turns, total ") + cfg["words"] + ("。\n" if zh else " words.\n")
        role_rule = r3 + r4
        prompt = (
            ("你是汉语听力命题专家。" if zh else "你是英语听力命题专家。")
            + "请编写一篇「" + label + "」难度、「" + gcfg["label"] + "」体裁的听力文字稿。\n"
            "硬性要求：\n"
            + ("1. 全部用中文，不要英文说明、不要翻译。\n" if zh
               else "1. Output EVERYTHING in English. NEVER use any Chinese character anywhere "
                    "(except inside the role tag [男]). No translation, no Chinese explanation.\n")
            + "2. 体裁：" + g_req + "。题材：" + used_topic + "。\n"
            + role_rule
            + "5. 正文结束后另起一段，写 4 个理解问题；每个问题单独成行，格式严格为 " + qfmt
            + "；问题用疑问词开头，开放式作答，绝不要给出任何选项（不要 A/B/C/D）、不要答案。"
              "问题从考官视角针对全文考点重新设计，绝不可照搬正文里角色说过的任何句子（包括其中的提问）；"
              "每个问题只写一个问句，不要加 'That sounds great.' 之类对话回应前缀。\n"
            + "6. 每行末尾都不要写任何 [停顿...] 标记；也不要写标题、Directions、说明、编号列表、"
              "markdown 或代码块。只输出「带角色标记的正文」+「4 个问题」两部分，中间空一行。"
            + focus_line + "\n"
            "现在直接输出文稿："
        )
    payload = json.dumps({
        "model": "THUDM/GLM-4-9B-0414",
        "provider": "siliconflow",
        "messages": [{"role": "user", "content": prompt}],
        "maxTokens": 1600,
        "forceJson": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        AI_PROXY_URL, data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise RuntimeError("AI 服务返回错误 %s：%s" % (e.code, detail))
    except Exception as e:
        raise RuntimeError("无法连接 AI 服务：" + str(e))

    # 上游是 SSE 流：逐行取 data: 里的 delta.content 拼回全文
    chunks = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except Exception:
            continue
        delta = (obj.get("choices") or [{}])[0].get("delta") or {}
        if delta.get("content"):
            chunks.append(delta["content"])
    text = "".join(chunks).strip()
    if not text:
        raise RuntimeError("AI 服务返回了空内容，请稍后重试")

    # 清洗模型常见的多余包装：```markdown 代码围栏、开头寒暄
    text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text).strip()
    text = re.sub(r"^(好的|以下是|Here is|Sure)[^\n]*\n+", "", text, flags=re.I).strip()
    if not re.search(r"\[(男|女)\]", text):
        raise RuntimeError("AI 返回内容缺少角色标记，请重试")
    # 防中英混杂：剥掉角色标记后，英文稿不该出现任何中文字符（实例：Go to the改签柜台）。
    # 命中就换题材重试一次（9B 偶发，重试基本能出纯英文）。中文稿反过来：不该出现成段英文单词。
    body_probe = re.sub(r"\[(?:男|女|停顿[^\]]*)\]", "", text)
    mixed = bool(re.search(r"[\u4e00-\u9fff]", body_probe)) if not zh else bool(re.search(r"[A-Za-z]{4,}\s+[A-Za-z]{4,}\s+[A-Za-z]{4,}", body_probe))
    if mixed and _retry < 1:
        return ai_generate_listening(None, focus, level, genre, _retry=1)  # 换题材重试，保留用户 focus/体裁

    # ---------- 短对话：4 段独立对话 + 各 1 题，骨架单独拼装 ----------
    if multi:
        segs = _build_short_script(text, label, zh, gcfg, used_topic)
        # 模型偶尔少写一段：不足 4 段则重试一次（换题材）
        if len(segs) < 4 and _retry < 1:
            return ai_generate_listening(None, focus, level, genre, _retry=1)
        if len(segs) < 4:
            raise RuntimeError("AI 只返回了 %d 段短对话（应为 4 段），请重试" % len(segs))
        segs = segs[:4]
        now = time.strftime("%Y/%m/%d %H:%M:%S")
        head = [
            "CreativeLearner · AALTS 录音文字稿",
            "难度：%s    生成时间：%s" % (label, now),
            "说明：[男]/[女] 为角色标签，问题由女声朗读；[停顿N秒] 为停顿符号，可直接导入 CreativeLearner TTS 软件生成 MP3。",
            "",
        ]
        g_en = gcfg["en"]
        if zh:
            body = [label, "第一大题：" + gcfg["label"]]
        else:
            body = [
                "Section One. " + g_en,
                "Directions: In this section, you will hear 4 short conversations. At the end of each conversation, "
                "one question will be asked about what was said. Both the conversation and the question will be "
                "spoken only once. After each question, you will have 10 seconds to answer.",
            ]
        for i, (dlg, q) in enumerate(segs):
            d = list(dlg)
            d[-1] += " [停顿3秒]"            # 每段对话末尾留 3 秒
            body += ["", ("第%d段" % (i + 1) if zh else g_en + " %d" % (i + 1))] + d
            if not q:                          # 兜底问题，保证每段都有题
                q = ("这段话主要讲了什么？" if zh else "What is the conversation mainly about?")
            body.append(("[女] 问题%d：%s [停顿10秒]" if zh else "[女] Question %d. %s [停顿10秒]") % (i + 1, q))
        body += ["", ("本部分测试结束。" if zh else "This is the End of the Test.")]
        return "\n".join(head + body), used_topic

    # 把模型原文拆成「对话行」与「4 个问题」两部分。格式骨架与停顿标记一律由代码拼装，
    # 不再指望 9B 模型自己写对 Question N. / 问题N： / [停顿10秒]。
    qre = re.compile(r"^(?:问题|Question)\s*(\d+)\s*[.．:：、]?\s*(.+)$", re.I)
    rre = re.compile(r"^\[(男|女)\]\s*(.+)$")
    # 独白体裁模型常把整篇写成一段：要么多个 [男] 连写，要么只在开头写一个 [男]。
    # 两种情况都先规范化：按角色标记切开；若某段只有一个标记却含多句，按句末标点切开并各补 [男]。
    lines = []
    for ln in text.splitlines():
        parts = re.split(r"(?=\[(?:男|女)\])", ln.strip()) if re.search(r"\[(?:男|女)\]", ln) else [ln.strip()]
        for p in parts:
            p = p.strip()
            if not p:
                continue
            tagm = re.match(r"^\[(男|女)\]\s*(.+)$", p, re.S)
            if tagm and mono:
                # 独白：把这一段里的多句切开，每句补同一个角色标记
                subs = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+", tagm.group(2)) if s.strip()]
                lines.extend("[%s] %s" % (tagm.group(1), s) for s in subs) if len(subs) > 1 else lines.append(p)
            else:
                lines.append(p)
    dialogue, questions, in_q = [], [], False
    for ln in lines:
        if not ln:
            continue
        m = rre.match(ln)
        if m and not in_q:
            dialogue.append("[%s] %s" % (m.group(1), m.group(2).strip()))
            continue
        ln = re.sub(r"^\[(?:男|女)\]\s*", "", ln)  # 兼容模型给问题也加了角色标记
        m = qre.match(ln)
        if m:
            questions.append(m.group(2).strip())
            in_q = True
        elif in_q and questions:
            questions[-1] += ln  # 问题换行续接
        elif not in_q:
            dialogue.append(ln)  # 对话里模型偶尔漏写角色标记，也收进来
    questions = [_clean_question_text(re.sub(r"\[停顿[^\]]*\]", "", q)) for q in questions[:4]]
    # 模型没按 Question N. 格式写时，退一步：问题段里带 ? / ？ 的行也算
    if len(questions) < 4:
        tail = [l.strip() for l in text.splitlines() if l.strip() and re.search(r"[?？]$", l.strip())]
        questions = [_clean_question_text(re.sub(r"^\[(?:男|女)\]\s*", "", q)) for q in tail[-4:]]
    if len(dialogue) < 4 or len(questions) < 4:
        raise RuntimeError("AI 返回内容不完整（对话 %d 行 / 问题 %d 个），请重试"
                           % (len(dialogue), len(questions)))

    # 对话最后一句后留 3 秒，与 AALTS 录音稿一致
    dialogue[-1] += " [停顿3秒]"
    n = len(questions)
    now = time.strftime("%Y/%m/%d %H:%M:%S")
    head = [
        "CreativeLearner · AALTS 录音文字稿",
        "难度：%s    生成时间：%s" % (label, now),
        "说明：[男]/[女] 为角色标签，正文按体裁朗读、问题由女声朗读；[停顿N秒] 为停顿符号，可直接导入 CreativeLearner TTS 软件生成 MP3。",
        "",
    ]
    g_label, g_en = gcfg["label"], gcfg["en"]
    if zh:
        body = [label, "第一大题：" + g_label, "第一篇"] + dialogue + [
            "", "第 1 至 %d 题基于你刚听到的材料。" % n,
        ] + ["[女] 问题%d： %s [停顿10秒]" % (i + 1, q) for i, q in enumerate(questions)]
    else:
        body = [
            "Section One. " + g_en,
            "Directions: In this section, you will hear 1 " + g_en.lower() + " followed by %d questions. "
            "The recording and the questions will be spoken only once. "
            "After each question, you will have 10 seconds to answer." % n,
            g_en + " 1",
        ] + dialogue + [
            "", "Questions 1 to %d are based on the material you have just heard." % n,
        ] + ["[女] Question %d. %s [停顿10秒]" % (i + 1, q) for i, q in enumerate(questions)]
    body += ["", "This is the End of the Test."]
    return "\n".join(head + body), used_topic


def probe_net():
    """部署自检：云端 IP 常被微软挡，这里先测 443 连通性再真合成一句。"""
    out = {
        "ok": True,
        "cloud_mode": IS_CLOUD,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "cache_dir": CACHE_DIR,
        "checks": [],
    }
    tcp_ms = None
    for host in ("speech.platform.bing.com", "api.msedgeservices.com"):
        t0 = time.time()
        try:
            with socket.create_connection((host, 443), timeout=8):
                tcp_ms = int((time.time() - t0) * 1000)
            out["checks"].append({"name": "tcp:" + host, "ok": True, "ms": tcp_ms})
        except Exception as e:
            out["checks"].append({"name": "tcp:" + host, "ok": False, "error": str(e)})
            out["ok"] = False

    t0 = time.time()
    try:
        data, mime, ext = synthesize("部署自检。", "edge:zh-CN-YunyangNeural", 1.0, 0.0, 1.0)
        out["checks"].append(
            {
                "name": "synthesize",
                "ok": len(data) > 1000,
                "ms": int((time.time() - t0) * 1000),
                "bytes": len(data),
                "mime": mime,
            }
        )
        if len(data) <= 1000:
            out["ok"] = False
    except Exception as e:
        out["checks"].append({"name": "synthesize", "ok": False, "error": str(e), "ms": int((time.time() - t0) * 1000)})
        out["ok"] = False

    out["engines"] = {k: bool(v.ok) for k, v in ENGINES.items()}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "AALTSTTSBridge/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认日志
        pass

    # ---------- 基础 ----------
    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None, cache=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SHIM_CORS.items():
            self.send_header(k, v)
        if cache:
            self.send_header("Cache-Control", cache)
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _read_raw(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return b""
        return self.rfile.read(n)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法 JSON")

    def do_OPTIONS(self):
        self._send(204)

    def do_HEAD(self):
        self.do_GET()

    # ---------- 路由 ----------
    def do_GET(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

            if path in ("/", "/studio", "/index.html"):
                return self._serve_file(os.path.join(STATIC_DIR, "index.html"))
            if path == "/bridge.js":
                return self._serve_file(os.path.join(STATIC_DIR, "aalts-bridge.js"), "application/javascript; charset=utf-8")
            if path == "/bookmarklet.js":
                return self._serve_file(os.path.join(STATIC_DIR, "bookmarklet.js"), "application/javascript; charset=utf-8")
            if path.startswith("/static/"):
                return self._serve_file(os.path.join(STATIC_DIR, os.path.basename(path)))
            if path == "/version":
                return self._json({"ok": True, "version": VERSION})
            if path == "/health":
                return self._json(
                    {
                        "ok": True,
                        "version": VERSION,
                        "port": self.server.server_address[1],
                        "engines": {k: bool(v.ok) for k, v in ENGINES.items()},
                        "cache_files": len(os.listdir(CACHE_DIR)),
                    }
                )
            if path == "/voices":
                return self._json(self._voices_payload())
            if path == "/debug/net":
                return self._json(probe_net())
            if path == "/tts":  # 方便浏览器/朗读女直接 GET
                text = (qs.get("text") or [""])[0]
                voice = (qs.get("voice") or ["edge:zh-CN-YunyangNeural"])[0]
                rate = clamp((qs.get("rate") or ["1"])[0], 0.3, 3.0, 1.0)
                pitch = clamp((qs.get("pitch") or ["0"])[0], -8, 8, 0.0)
                vol = clamp((qs.get("volume") or ["1"])[0], 0, 1, 1.0)
                return self._tts_response(text, voice, rate, pitch, vol, qs)
            return self._send(404, "404 Not Found: " + path)
        except Exception as e:
            log("GET 出错:", e)
            traceback.print_exc()
            return self._json({"ok": False, "error": str(e)}, 500)

    def do_POST(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if path == "/tts":
                body = self._read_json()
                text = body.get("text", "")
                voice = body.get("voice") or "edge:zh-CN-YunyangNeural"
                rate = clamp(body.get("rate", 1.0), 0.3, 3.0, 1.0)
                pitch = clamp(body.get("pitch", 0.0), -8, 8, 0.0)
                vol = clamp(body.get("volume", 1.0), 0, 1, 1.0)
                return self._tts_response(text, voice, rate, pitch, vol, {})
            if path == "/voices":
                return self._json(self._voices_payload())  # 允许 POST 便于跨域预检省事
            if path == "/api/ai-generate":
                body = self._read_json()
                text, topic = ai_generate_listening(body.get("topic"), body.get("focus"), body.get("level"), body.get("genre"))
                return self._json({"ok": True, "text": text, "topic": topic})
            if path == "/export/zip":
                return self._export_zip(self._read_json())
            if path == "/export/mp3":
                return self._export_mp3(self._read_json())
            if path == "/debug/save":
                # 诊断用：把浏览器里生成的二进制原样落盘，便于用 ffprobe 验证是否可播
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name = os.path.basename((qs.get("name") or ["out.bin"])[0]) or "out.bin"
                raw = self._read_raw()
                fp = os.path.join(DEBUG_DIR, name)
                with open(fp, "wb") as f:
                    f.write(raw)
                log("debug/save %s %d bytes" % (name, len(raw)))
                return self._json({"ok": True, "bytes": len(raw), "path": fp})
            if path == "/debug/log":
                raw = self._read_raw().decode("utf-8", "replace")
                with open(os.path.join(DEBUG_DIR, "client.log"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%H:%M:%S ") + raw + "\n")
                return self._json({"ok": True})
            return self._send(404, "404 Not Found: " + path)
        except ValueError as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        except Exception as e:
            log("POST 出错:", e)
            traceback.print_exc()
            return self._json({"ok": False, "error": str(e)}, 500)

    # ---------- 具体实现 ----------
    def _voices_payload(self):
        out = {"ok": True, "version": VERSION, "engines": [], "voices": []}
        for e in ENGINES.values():
            vs = e.voices() if e.ok else []
            out["engines"].append(
                {"id": e.id, "label": e.label, "ok": bool(e.ok), "note": e.note, "count": len(vs)}
            )
            out["voices"].extend(vs)
        return out

    def _tts_response(self, text, voice, rate, pitch, vol, qs):
        t0 = time.time()
        try:
            data, mime, ext = synthesize(text, voice, rate, pitch, vol)
        except Exception as e:
            log("合成失败:", e)
            return self._json({"ok": False, "error": str(e), "voice": voice}, 500)
        extra = {
            "X-TTS-Engine": get_engine(voice).id,
            "X-TTS-Voice": voice,
            "X-TTS-Ms": str(int((time.time() - t0) * 1000)),
            "X-TTS-Ext": ext.split("-")[0],
        }
        if qs.get("download"):
            name = (qs.get("filename") or ["aaltstts"])[0]
            extra["Content-Disposition"] = "attachment; filename*=UTF-8''" + urllib.parse.quote(name + "." + ext)
        self._send(200, data, mime, extra, cache="public, max-age=604800")

    def _export_zip(self, body):
        """整篇导出：逐句音频 + 停顿计划 + SRT + 纯文本稿。"""
        segs = body.get("segments") or []
        voice = body.get("voice") or "edge:zh-CN-YunyangNeural"
        rate = clamp(body.get("rate", 1.0), 0.3, 3.0, 1.0)
        pitch = clamp(body.get("pitch", 0.0), -8, 8, 0.0)
        vol = clamp(body.get("volume", 1.0), 0, 1, 1.0)
        gap_ms = int(clamp(body.get("gapMs", 350), 0, 10000, 350))
        name = (body.get("name") or "听力材料").strip() or "听力材料"

        buf = io.BytesIO()
        plan = []
        srt = []
        cursor = 0.0
        wav_parts = []

        # 并发预合成：串行 8 段 ×2s 在线上一撞反向代理超时就整包失败
        jobs = []
        for i, s in enumerate(segs):
            text = (s.get("text") or "").strip()
            if not text:
                continue
            jobs.append(
                (
                    i,
                    text,
                    s.get("voice") or voice,
                    clamp(s.get("rate", rate), 0.3, 3.0, rate),
                    clamp(s.get("pitch", pitch), -8, 8, pitch),
                )
            )
        pre = {}
        if jobs:
            def _one(job):
                i, text, v, r, p = job
                try:
                    return i, synthesize(text, v, r, p, vol)
                except Exception as e:  # 单段失败不影响整包
                    return i, e

            with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
                for i, res in ex.map(_one, jobs):
                    pre[i] = res

        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for i, s in enumerate(segs):
                text = (s.get("text") or "").strip()
                if not text:
                    # 纯停顿段（录音稿里的 [停顿10秒] 单独成段时走这里）
                    pause = int(clamp(s.get("pauseAfter", gap_ms), 0, 60000, gap_ms))
                    if pause > 0:
                        plan.append(
                            {
                                "index": i,
                                "file": None,
                                "text": "",
                                "start": round(cursor, 3),
                                "duration": 0,
                                "pauseAfter": pause,
                            }
                        )
                        cursor += pause / 1000.0
                    continue
                v = s.get("voice") or voice
                r = clamp(s.get("rate", rate), 0.3, 3.0, rate)
                p = clamp(s.get("pitch", pitch), -8, 8, pitch)
                res = pre.get(i)
                if res is None or isinstance(res, Exception):
                    plan.append({"index": i, "text": text, "error": str(res) if res else "missing"})
                    continue
                data, mime, ext = res
                fn = "seg_%03d.%s" % (i + 1, ext)
                z.writestr(fn, data)
                dur = _dur_guess(data, ext)
                if ext == "wav":
                    tmp = os.path.join(CACHE_DIR, "_zip_%s_%d.wav" % (os.getpid(), i))
                    with open(tmp, "wb") as f:
                        f.write(data)
                    wav_parts.append(tmp)
                pause = int(clamp(s.get("pauseAfter", gap_ms), 0, 60000, gap_ms))
                plan.append(
                    {
                        "index": i,
                        "file": fn,
                        "text": text,
                        "voice": v,
                        "rate": r,
                        "pitch": p,
                        "start": round(cursor, 3),
                        "duration": round(dur, 3),
                        "pauseAfter": pause,
                    }
                )
                srt.append(
                    "%d\n%s --> %s\n%s\n"
                    % (len(srt) + 1, _srt_time(cursor), _srt_time(cursor + dur), text)
                )
                cursor += dur + pause / 1000.0

            # SAPI 引擎全是 WAV 时，顺手给一个已拼好停顿的整篇 WAV
            if wav_parts and all(p["file"].endswith(".wav") for p in plan if p.get("file")):
                merged = os.path.join(CACHE_DIR, "_zip_merged_%s.wav" % os.getpid())
                try:
                    wav_concat(wav_parts, merged, gap_ms)
                    with open(merged, "rb") as f:
                        z.writestr("merged_with_pauses.wav", f.read())
                    os.remove(merged)
                except Exception as e:
                    log("合并 WAV 失败:", e)
                finally:
                    for t in wav_parts:
                        try:
                            os.remove(t)
                        except OSError:
                            pass

            z.writestr("plan.json", json.dumps(plan, ensure_ascii=False, indent=2))
            z.writestr("subtitles.srt", "\n".join(srt))
            z.writestr("script.txt", "\n".join(s.get("text", "") for s in segs))
            z.writestr(
                "README.txt",
                "AALTS TTS Bridge 导出包\n语音: %s\n语速: %.2fx  音调: %+.1f 半音  句间停顿: %d ms\n"
                "seg_*.{mp3,wav} 是逐句音频，plan.json 里有每句起止时间与停顿，subtitles.srt 可直接当字幕。\n"
                % (voice, rate, pitch, gap_ms),
            )
        data = buf.getvalue()
        self._send(
            200,
            data,
            "application/zip",
            {
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + urllib.parse.quote(name + "_TTS.zip")
            },
        )

    def _export_mp3(self, body):
        """整篇合成**一个** MP3：并发合成 + 帧流拼接 + 注入静音帧，零外部依赖。"""
        segs = body.get("segments") or []
        if not segs:
            return self._json({"ok": False, "error": "没有可导出的段落"}, 400)
        voice = body.get("voice") or "edge:zh-CN-YunyangNeural"
        rate = clamp(body.get("rate", 1.0), 0.3, 3.0, 1.0)
        pitch = clamp(body.get("pitch", 0.0), -8, 8, 0.0)
        vol = clamp(body.get("volume", 1.0), 0, 1, 1.0)
        gap_ms = int(clamp(body.get("gapMs", 350), 0, 10000, 350))
        name = (body.get("name") or "听力材料").strip() or "听力材料"

        jobs = []
        for i, s in enumerate(segs):
            text = (s.get("text") or "").strip()
            if not text:
                continue
            jobs.append(
                (
                    i,
                    text,
                    s.get("voice") or voice,
                    clamp(s.get("rate", rate), 0.3, 3.0, rate),
                    clamp(s.get("pitch", pitch), -8, 8, pitch),
                )
            )
        pre = {}
        if jobs:
            def _one(job):
                i, text, v, r, p = job
                try:
                    return i, synthesize(text, v, r, p, vol)
                except Exception as e:
                    return i, e

            with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as ex:
                for i, res in ex.map(_one, jobs):
                    pre[i] = res

        def silence(ms):
            return _SILENCE_MP3_FRAME * max(0, int(round(ms / 24.0)))

        out = bytearray()
        for i, s in enumerate(segs):
            text = (s.get("text") or "").strip()
            pause = int(clamp(s.get("pauseAfter", gap_ms), 0, 60000, gap_ms))
            if not text:
                out += silence(pause)
                continue
            res = pre.get(i)
            if res is None or isinstance(res, Exception):
                continue
            data, mime, ext = res
            if ext != "mp3":
                return self._json(
                    {
                        "ok": False,
                        "error": "第 %d 段是 %s（SAPI 只能输出 WAV），请改用 Edge 音色后再导出 MP3" % (i + 1, ext),
                    },
                    400,
                )
            out += data
            out += silence(pause)
        if not out:
            return self._json({"ok": False, "error": "合成结果为空"}, 500)

        data = bytes(out)
        self._send(
            200,
            data,
            "audio/mpeg",
            {
                "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(name + ".mp3"),
                "X-TTS-Frames": str(len(data) // 144),
            },
        )

    def _serve_file(self, path, ctype=None):
        if not os.path.isfile(path):
            return self._send(404, "404 Not Found")
        if ctype is None:
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            if path.endswith(".js"):
                ctype = "application/javascript; charset=utf-8"
            elif path.endswith(".html"):
                ctype = "text/html; charset=utf-8"
            elif path.endswith(".css"):
                ctype = "text/css; charset=utf-8"
        with open(path, "rb") as f:
            data = f.read()
        self._send(200, data, ctype, cache="no-cache")


def _dur_guess(data: bytes, ext: str) -> float:
    if ext == "wav":
        try:
            with wave.open(io.BytesIO(data)) as f:
                return f.getnframes() / float(f.getframerate())
        except Exception:
            return 0.0
    # edge-tts 固定 48kbps CBR MP3：时长 ≈ 字节*8/48000
    return round(len(data) * 8 / 48000.0, 3)


def _srt_time(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        s, ms = s + 1, 0
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


# ----------------------------------------------------------------------------
# 启动
# ----------------------------------------------------------------------------


def find_port(preferred: int, tries=12) -> int:
    for p in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((HOST, p))
                return p
            except OSError:
                continue
    raise SystemExit("端口都被占用了，用 --port 换一个")


def main():
    global HOST
    ap = argparse.ArgumentParser(description="AALTS TTS Bridge")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--strict-port", action="store_true", help="端口被占用就报错退出，不自动加号（云端反向代理要求固定端口）")
    args = ap.parse_args()

    HOST = args.host
    init_engines()
    # 云端必须固定端口：反向代理只认注入的 PORT，跳号会 502
    if args.strict_port or IS_CLOUD:
        port = args.port
    else:
        port = find_port(args.port)
    srv = ThreadingHTTPServer((HOST, port), Handler)
    srv.daemon_threads = True

    show_host = "127.0.0.1" if HOST in ("0.0.0.0", "::") else HOST
    url = f"http://{show_host}:{port}/"
    log("=" * 62)
    log(f"  AALTS TTS Bridge v{VERSION} 已启动" + ("  [云端模式]" if IS_CLOUD else ""))
    log(f"  监听                        : {HOST}:{port}")
    log(f"  控制台（调速/调音/停顿/导出）: {url}")
    log(f"  给 AALTS 用的补丁脚本      : {url}bridge.js")
    log(f"  语音列表                    : {url}voices")
    log(f"  缓存目录                    : {CACHE_DIR}")
    for e in ENGINES.values():
        log(f"  引擎 {e.id:<5}: {'可用' if e.ok else '不可用'}  {e.note}")
    log("=" * 62)

    if not args.no_browser and not IS_CLOUD:
        def _open():
            time.sleep(0.8)
            try:
                os.startfile(url)  # type: ignore[attr-defined]
            except Exception:
                import webbrowser

                webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("正在退出…")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
