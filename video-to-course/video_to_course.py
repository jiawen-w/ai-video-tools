"""
视频 → 100MB切片 → 知识点 → 出题 → 视频+文档学习包
==================================================================
完整流程（全程缓存，重复输入同一链接不重复下载/转录/分析）：
  1. 下载视频（YouTube/B站，JS解密+浏览器cookie+重试）
  2. 按 100MB 切片（ffmpeg -c copy，无损快切）
  3. 每个切片 Whisper 转录（带全局时间戳）
  4. AI 切知识点（覆盖全片，均匀分布）
  5. 每个知识点出题（选择/判断/应用题，难度递进）
  6. 生成知识点笔记（简洁、含实现方法）
  7. 输出完整学习文档（Markdown，含切片信息+视频跳转+笔记+题目+答案）

依赖:
    pip install yt-dlp faster-whisper anthropic
    brew install ffmpeg          # macOS / Linux: apt install ffmpeg

用法:
    # 必填：AI 接口 key（OpenAI 兼容，默认配火山引擎/DeepSeek）
    export AI_API_KEY=你的key
    python video_to_course.py https://www.youtube.com/watch?v=BuwPnrMmhzQ
    python video_to_course.py BVxxxxxx --max-mb 80 --browser chrome
"""

import os
import re
import sys
import json
import math
import time
import argparse
import subprocess
from pathlib import Path


# ── 配置 ───────────────────────────────────────────────────────────────────────

# AI 接口（火山引擎，与 bili_to_tutorial 一致）
AI_BASE_URL         = os.environ.get("AI_BASE_URL", "https://ark.cn-beijing.volces.com/api/coding")
AI_API_KEY          = os.environ.get("AI_API_KEY", "")
AI_MODEL            = os.environ.get("AI_MODEL", "deepseek-v3.2")   # 文本分析/出题/写笔记
OUTPUT_BASE         = os.environ.get("OUTPUT_BASE", os.path.expanduser("~/Downloads/yt_quiz"))
WHISPER_MODEL       = os.environ.get("WHISPER_MODEL", "medium")  # tiny/small/medium/large
DEFAULT_MAX_MB      = 100
QUESTIONS_PER_POINT = int(os.environ.get("QUESTIONS_PER_POINT", "4"))
BROWSER             = os.environ.get("BROWSER", "chrome")
COOKIE_FILE         = os.environ.get("COOKIE_FILE", "")
BURN_SUB            = os.environ.get("BURN_SUB", "1") not in ("0", "false", "no", "")  # 给切片硬烧中文字幕


# ── Prompt 模板 ────────────────────────────────────────────────────────────────

KEYPOINT_PROMPT = """\
你是教育内容专家。下面是一段视频的字幕（带时间戳，单位秒）。
视频总时长约 {duration_min} 分钟，请提取恰好 {n} 个关键知识点，均匀覆盖整段内容。

要求：
1. 严格 {n} 个，每个是独立的可学习单元
2. 选「讲到重点」的时刻，跳过开场白/广告/口水话
3. timestamp_sec 取该知识点刚开始讲的那一秒（用字幕里的真实秒数）

输出 JSON 数组，每项：
- timestamp_sec: 整数秒
- title: 知识点标题，12字以内
- summary: 这段讲了什么，60字以内
- core_concept: 最核心的一句话结论，25字以内

只输出 JSON。

视频标题：{title}

字幕（[开始秒-结束秒] 文字）：
{transcript}
"""

NOTE_PROMPT = """\
你是教程作者。根据字幕内容，为这个知识点写一段学习笔记，目标是让人看完能真正记住、会用。

知识点：{title}
核心：{core_concept}
字幕原文：
{context}

要求：
- 4~6 条要点，bullet（-）列表，每条 2~3 句，语言简洁不啰嗦
- 重要概念**加粗**，工具名/命令/代码用 `代码块`
- 如果讲到了具体的实现方法/操作步骤/代码，用有序列表（1. 2. 3.）完整写出来
- 不要写「本视频」「总而言之」这类废话，直接给干货
- 总字数 250~450 字
- 直接输出内容，不要加标题
"""

QUIZ_PROMPT = """\
你是出题老师。根据知识点出 {n} 道题，检验是否真正理解，由易到难。

知识点：{title}
核心：{core_concept}
字幕原文：
{context}

出题要求：
- 共 {n} 道，覆盖不同认知层次：先「记住/理解」，再「应用/分析」
- 题型至少包含：选择题、判断题、应用题各一道；剩余题目可以是选择题、填空题或应用题
- 题目要紧扣这个知识点的实际内容，不要出宽泛的常识题
- 如果知识点讲到了具体方法/步骤/工具，应用题就考"在某场景下怎么用"

输出 JSON 数组，每题：
- type: "choice" | "truefalse" | "fill" | "apply"
- question: 题目（填空题用 ___ 表示空）
- options: 选项列表（仅 choice，["A. ...","B. ...","C. ...","D. ..."]）
- answer: 正确答案（choice:"A"~"D"；truefalse:"True"/"False"；fill:填空内容；apply:参考答案要点）
- explanation: 解析，为什么这答案对，2-3句
- hint: 答错提示，引导思考不直接给答案，1句

只输出 JSON。
"""

INTRO_PROMPT = """\
你是课程策划。根据下列信息生成课程介绍。

标题：{title}
时长：{duration}
知识点：
{keypoints}

输出 JSON（只输出 JSON）：
{{
  "tagline": "1~2句课程摘要，说清核心价值，让人想学",
  "description": "3~4句客观描述：讲什么、适合谁、学完能掌握什么"
}}
"""

TRANSLATE_PROMPT = """\
你是专业字幕翻译。把下面 {n} 行字幕逐行翻译成简体中文。
要求：
- 只输出译文，保持原序号一一对应（格式「序号. 译文」）
- 一行对一行，不要合并、拆分或漏行
- 口语化、简洁通顺，专业术语保留通用译法
- 不要加任何解释、注释或原文

{lines}
"""


# ── yt-dlp 下载参数（移植自 bili_to_tutorial_local）─────────────────────────────

def _is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def _ydl_opts(url: str, browser: str = BROWSER, extra: dict = None) -> dict:
    base = {
        "socket_timeout": 60,
        "retries": 10,
        "fragment_retries": 10,
        "retry_sleep_functions": {"http": lambda n: min(4 ** n, 60)},
        "http_chunk_size": 10 * 1024 * 1024,
    }
    if _is_youtube(url):
        base["remote_components"] = ["ejs:github"]   # JS 解密，否则 403
        if browser:
            base["cookiesfrombrowser"] = (browser,)
    elif "bilibili.com" in url or "b23.tv" in url:
        # B 站风控：必须 ① 真实登录 cookie ② 浏览器 TLS 指纹(impersonate)，否则 412
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            base["impersonate"] = ImpersonateTarget("chrome")
        except Exception:
            pass
        if COOKIE_FILE and os.path.exists(COOKIE_FILE):
            base["cookiefile"] = COOKIE_FILE
        elif browser:
            base["cookiesfrombrowser"] = (browser,)
    elif COOKIE_FILE and os.path.exists(COOKIE_FILE):
        base["cookiefile"] = COOKIE_FILE
    else:
        base["cookiesfrombrowser"] = (browser,)
    if extra:
        base.update(extra)
    return base


# ── 工具函数 ───────────────────────────────────────────────────────────────────

def ensure(pkg: str, imp: str = None):
    import importlib
    try:
        importlib.import_module(imp or pkg)
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s).strip()[:50]


def file_mb(p: str) -> float:
    return os.path.getsize(p) / (1024 * 1024)


def get_duration(p: str) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", p],
        capture_output=True, text=True,
    )
    return float(json.loads(r.stdout)["format"]["duration"])


def hms(sec: float) -> str:
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h:02}:{m:02}:{s:02}"


def srt_ts(sec: float) -> str:
    ms = int((sec % 1) * 1000)
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def save_json(data, path: str):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_json(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ── AI 调用 ─────────────────────────────────────────────────────────────────────

def ai_text(prompt: str, max_tokens: int = 3000) -> str:
    ensure("anthropic")
    import anthropic
    client = anthropic.Anthropic(api_key=AI_API_KEY, base_url=AI_BASE_URL)
    msg = client.messages.create(
        model=AI_MODEL, max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return next((b.text for b in msg.content if hasattr(b, "text")), "")


def extract_json(raw: str, is_list: bool = True):
    pattern = r'\[.*\]' if is_list else r'\{.*\}'
    m = re.search(pattern, raw, re.DOTALL)
    if not m:
        return [] if is_list else {}
    try:
        return json.loads(m.group(0))
    except Exception:
        return [] if is_list else {}


# ── 字幕段 ──────────────────────────────────────────────────────────────────────

class Segment:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


def segs_to_timed_text(segs: list) -> str:
    return "\n".join(f"[{int(s.start)}-{int(s.end)}] {s.text}" for s in segs)


def context_around(segs: list, ts: float, window: float = 45.0) -> str:
    lo, hi = max(0, ts - window), ts + window
    return " ".join(s.text for s in segs if lo <= s.start <= hi)


def save_srt(segs: list, path: str):
    lines = [f"{i}\n{srt_ts(s.start)} --> {srt_ts(s.end)}\n{s.text}\n"
             for i, s in enumerate(segs, 1)]
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def load_srt(path: str) -> list:
    segs = []
    for block in re.split(r"\n\n+", Path(path).read_text(encoding="utf-8").strip()):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+) --> (\d+):(\d+):(\d+)[,.](\d+)", lines[1])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0]*3600 + g[1]*60 + g[2] + g[3]/1000
        end   = g[4]*3600 + g[5]*60 + g[6] + g[7]/1000
        segs.append(Segment(start, end, " ".join(lines[2:])))
    return segs


def translate_segs(segs: list, batch: int = 40) -> list:
    """逐段把字幕翻译成简体中文，时间轴不变。返回新的 Segment 列表。"""
    zh = []
    for i in range(0, len(segs), batch):
        chunk = segs[i:i + batch]
        numbered = "\n".join(f"{j+1}. {s.text}" for j, s in enumerate(chunk))
        raw = ai_text(TRANSLATE_PROMPT.format(n=len(chunk), lines=numbered), max_tokens=4000)
        trans = {}
        for line in raw.splitlines():
            mt = re.match(r"\s*(\d+)\s*[.、:：]\s*(.+)", line)
            if mt:
                trans[int(mt.group(1))] = mt.group(2).strip()
        for j, s in enumerate(chunk):
            zh.append(Segment(s.start, s.end, trans.get(j + 1, s.text)))
        print(f"    翻译 {min(i + batch, len(segs))}/{len(segs)} 段")
    return zh


def write_window_srt(zh_segs: list, start: float, end: float, path: str) -> bool:
    """把落在 [start, end) 内的字幕写成 0 基准（局部时间轴）的 srt，供单个切片烧录。"""
    sel = []
    for s in zh_segs:
        if s.end <= start or s.start >= end:
            continue
        ls = max(0.0, s.start - start)
        le = min(end, s.end) - start
        if le <= ls:
            le = ls + 0.5
        sel.append(Segment(ls, le, s.text))
    if not sel:
        return False
    save_srt(sel, path)
    return True


# ══════════════════════════════════════════════════════════════════════════════
#  Step 1: 下载（缓存）
# ══════════════════════════════════════════════════════════════════════════════

def download(url: str, work_dir: str, browser: str) -> tuple[str, str, float]:
    ensure("yt_dlp", "yt_dlp")
    import yt_dlp
    os.makedirs(work_dir, exist_ok=True)

    with yt_dlp.YoutubeDL({"quiet": True, **_ydl_opts(url, browser)}) as ydl:
        info = ydl.extract_info(url, download=False)
    title = info.get("title", "video")
    duration = info.get("duration", 0) or 0
    print(f"  标题：{title}")
    print(f"  时长：{int(duration//60)}分{int(duration%60)}秒")

    opts = {
        "format": (
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]"
            "/bestvideo[height<=720]+bestaudio/bestvideo+bestaudio/best"
        ),
        "outtmpl": os.path.join(work_dir, "source.%(ext)s"),
        "noplaylist": True,
        "merge_output_format": "mp4",
        **_ydl_opts(url, browser),
    }
    print("  下载中…")
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    video_path = os.path.join(work_dir, "source.mp4")
    if not os.path.exists(video_path):
        mp4s = [f for f in os.listdir(work_dir) if f.endswith(".mp4")]
        if not mp4s:
            raise FileNotFoundError("下载失败")
        video_path = os.path.join(work_dir, mp4s[0])
    print(f"  ✓ {file_mb(video_path):.1f} MB")
    if not duration:
        duration = get_duration(video_path)
    return video_path, title, duration


# ══════════════════════════════════════════════════════════════════════════════
#  切片（缓存）—— 按知识点时间边界切，每片对应一个知识点
# ══════════════════════════════════════════════════════════════════════════════

_SUB_STYLE = "FontName=PingFang SC,FontSize=16,Outline=1,Shadow=0,MarginV=20"


def _ffmpeg_cut(video_path: str, start: float, duration: float, out: str,
                sub_name: str = None):
    """切片。sub_name 给定时硬烧字幕（需重编码）；sub_name 是 out 所在目录下的 srt 文件名。"""
    if os.path.exists(out):
        return
    if sub_name:
        # 硬烧字幕：用 cwd=切片目录 + 相对文件名，避开 subtitles 滤镜的路径转义问题
        subprocess.run([
            "ffmpeg", "-y", "-ss", str(start), "-i", os.path.abspath(video_path),
            "-t", str(duration),
            "-vf", f"subtitles={sub_name}:force_style='{_SUB_STYLE}'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k", os.path.basename(out),
        ], cwd=os.path.dirname(out), capture_output=True, check=True)
    else:
        subprocess.run([
            "ffmpeg", "-y", "-ss", str(start), "-i", video_path,
            "-t", str(duration), "-c", "copy",
            "-avoid_negative_ts", "make_zero", out,
        ], capture_output=True, check=True)


def split_by_keypoints(video_path: str, keypoints: list[dict], parts_dir: str,
                       max_mb: float, zh_segs: list = None) -> list[dict]:
    """
    按知识点时间边界切片：第 i 片 = [知识点i 起点, 知识点i+1 起点)。
    若某片超过 max_mb，则把这一片再等分成几个子片（保证不超）。
    返回 parts，每个 part 带 kp_index 指明它属于哪个知识点。
    """
    os.makedirs(parts_dir, exist_ok=True)
    total_sec  = get_duration(video_path)
    total_mb   = file_mb(video_path)
    bits_per_sec = (os.path.getsize(video_path) * 8) / total_sec
    max_part_sec  = (max_mb * 0.95 * 1024 * 1024 * 8) / bits_per_sec  # 100MB 对应多少秒

    # 按知识点时间戳排序，算出每个知识点的边界
    kps = sorted(keypoints, key=lambda k: k["timestamp_sec"])
    boundaries = []
    for i, kp in enumerate(kps):
        start = kp["timestamp_sec"] if i > 0 else 0   # 第一片从0开始，不漏开头
        end = kps[i + 1]["timestamp_sec"] if i + 1 < len(kps) else total_sec
        boundaries.append((start, end, kp))

    print(f"  {total_mb:.0f}MB / {hms(total_sec)} → 按 {len(boundaries)} 个知识点切片")

    parts = []
    part_idx = 0
    for kp_i, (start, end, kp) in enumerate(boundaries, 1):
        seg_dur = end - start
        if seg_dur <= 0:
            continue

        # 这个知识点片段是否超过 100MB？超了就内部等分
        n_sub = max(1, math.ceil(seg_dur / max_part_sec))
        sub_dur = seg_dur / n_sub

        for s in range(n_sub):
            part_idx += 1
            sub_start = start + s * sub_dur
            d = min(sub_dur, total_sec - sub_start)
            if d <= 0:
                break
            fname = f"part{part_idx:02d}.mp4"
            out = os.path.join(parts_dir, fname)
            sub_name = None
            if zh_segs:
                srt_tmp = f"_sub{part_idx:02d}.srt"
                if write_window_srt(zh_segs, sub_start, sub_start + d,
                                    os.path.join(parts_dir, srt_tmp)):
                    sub_name = srt_tmp
            _ffmpeg_cut(video_path, sub_start, d, out, sub_name=sub_name)
            if sub_name:
                try:
                    os.remove(os.path.join(parts_dir, sub_name))
                except OSError:
                    pass
            actual_dur = get_duration(out)
            tag = kp["title"] if n_sub == 1 else f"{kp['title']}（{s+1}/{n_sub}）"
            print(f"  [{part_idx:02d}] {hms(sub_start)}~{hms(sub_start+actual_dur)}  "
                  f"{file_mb(out):.1f}MB  {tag}")
            parts.append({
                "index": part_idx,
                "filename": fname,
                "kp_index": kp_i,                 # 属于第几个知识点
                "kp_title": kp["title"],
                "start_sec": round(sub_start, 1),
                "end_sec": round(sub_start + actual_dur, 1),
                "duration_sec": round(actual_dur, 1),
                "size_mb": round(file_mb(out), 1),
                "subtitled": bool(sub_name),
            })
    return parts


# ══════════════════════════════════════════════════════════════════════════════
#  转录（缓存）—— 直接转录整段视频，得到全局时间轴
# ══════════════════════════════════════════════════════════════════════════════

def transcribe_video(video_path: str, work_dir: str) -> list:
    """转录整段视频，返回带全局时间戳的字幕段"""
    ensure("faster-whisper", "faster_whisper")
    from faster_whisper import WhisperModel

    print(f"  加载 Whisper（{WHISPER_MODEL}）…")
    model = WhisperModel(WHISPER_MODEL, device="auto", compute_type="auto")

    audio = os.path.join(work_dir, "_audio.mp3")
    subprocess.run(["ffmpeg", "-y", "-i", video_path, "-vn", "-ar", "16000",
                    "-ac", "1", "-b:a", "64k", audio], capture_output=True, check=True)
    print("  转录中…")
    segments, info = model.transcribe(audio, beam_size=5, vad_filter=True)
    all_segs = [Segment(s.start, s.end, s.text.strip()) for s in segments]
    os.remove(audio)

    print(f"  ✓ {info.language} / 共 {len(all_segs)} 个字幕段")
    return all_segs


# ══════════════════════════════════════════════════════════════════════════════
#  Step 4-6: 知识点 + 笔记 + 出题
# ══════════════════════════════════════════════════════════════════════════════

def analyze_keypoints(title: str, segs: list, duration_sec: float) -> list[dict]:
    dur_min = max(1, int(duration_sec / 60))
    if dur_min < 10:
        n = 3
    elif dur_min < 20:
        n = 4
    elif dur_min < 40:
        n = 6
    else:
        n = min(10, dur_min // 6)

    text = segs_to_timed_text(segs)
    if len(text) > 50000:
        half = 25000
        text = text[:half] + "\n...(中间略)...\n" + text[-half:]

    print(f"  AI 切知识点（目标 {n} 个）…")
    raw = ai_text(KEYPOINT_PROMPT.format(n=n, duration_min=dur_min, title=title, transcript=text))
    kps = extract_json(raw, is_list=True) or []
    result = []
    for kp in kps:
        result.append({
            "timestamp_sec": int(kp.get("timestamp_sec") or kp.get("timestamp") or 0),
            "title": str(kp.get("title") or "未知").strip(),
            "summary": str(kp.get("summary") or "").strip(),
            "core_concept": str(kp.get("core_concept") or kp.get("summary") or "").strip(),
            "note": "",
            "questions": [],
        })
    print(f"  ✓ {len(result)} 个知识点")
    return result


def build_note(kp: dict, segs: list) -> str:
    ctx = context_around(segs, kp["timestamp_sec"], window=45.0) or "（无字幕）"
    return ai_text(NOTE_PROMPT.format(
        title=kp["title"], core_concept=kp["core_concept"], context=ctx)).strip()


def build_questions(kp: dict, segs: list) -> list:
    ctx = context_around(segs, kp["timestamp_sec"], window=45.0) or "（无字幕）"
    raw = ai_text(QUIZ_PROMPT.format(
        n=QUESTIONS_PER_POINT, title=kp["title"],
        core_concept=kp["core_concept"], context=ctx))
    return extract_json(raw, is_list=True) or []


def which_part(ts: float, parts: list[dict]) -> dict:
    """某个时间戳落在哪个切片里"""
    for p in parts:
        if p["start_sec"] <= ts < p["end_sec"]:
            return p
    return parts[-1]


def parts_of_kp(kp_index: int, parts: list[dict]) -> list[dict]:
    """找出属于第 kp_index 个知识点的所有切片（一个知识点可能切成多片）"""
    matched = [p for p in parts if p.get("kp_index") == kp_index]
    return matched


# ══════════════════════════════════════════════════════════════════════════════
#  Step 7: 输出完整文档
# ══════════════════════════════════════════════════════════════════════════════

TYPE_CN = {"choice": "选择题", "truefalse": "判断题", "fill": "填空题", "apply": "应用题"}


def generate_document(title, url, tagline, description, duration_str,
                      parts, keypoints, output_path):
    L = []
    L.append(f"# {title}\n")
    if tagline:
        L.append(f"> {tagline}\n")
    L.append(f"📺 **来源视频：** [{title}]({url})  ｜  ⏱ 时长 {duration_str}  ｜  📦 共 {len(parts)} 个切片\n")
    if description:
        L.append(f"## 课程简介\n\n{description}\n")
    L.append("---\n")

    # 视频切片清单
    L.append("## 📦 视频切片\n")
    L.append("| # | 时间段 | 时长 | 大小 | 文件 |")
    L.append("|---|--------|------|------|------|")
    for p in parts:
        L.append(f"| {p['index']:02d} | {hms(p['start_sec'])} ~ {hms(p['end_sec'])} "
                 f"| {p['duration_sec']:.0f}s | {p['size_mb']:.1f}MB | `parts/{p['filename']}` |")
    L.append("")

    # 目录
    L.append("## 📑 知识点目录\n")
    for i, kp in enumerate(keypoints, 1):
        kp_parts = parts_of_kp(i, parts)
        if kp_parts:
            pid = "、".join(f"{p['index']:02d}" for p in kp_parts)
            L.append(f"{i}. **{kp['title']}** — {hms(kp['timestamp_sec'])}（切片 {pid}）")
        else:
            L.append(f"{i}. **{kp['title']}** — {hms(kp['timestamp_sec'])}")
    L.append("\n---\n")

    # 各知识点
    for i, kp in enumerate(keypoints, 1):
        ts = kp["timestamp_sec"]
        kp_parts = parts_of_kp(i, parts)
        jump = f"{url}{'&' if '?' in url else '?'}t={ts}"

        L.append(f"## {i}. {kp['title']}\n")
        L.append(f"> {kp['summary']}\n")
        if kp_parts:
            files = "、".join(f"`parts/{p['filename']}`" for p in kp_parts)
            L.append(f"🎬 **对应视频切片：** {files} "
                     f"｜ 原视频 [{hms(ts)} 处]({jump})\n")
        else:
            L.append(f"🎬 **视频定位：** 原视频 [{hms(ts)} 处]({jump})\n")

        # 笔记
        L.append("### 📖 知识点笔记\n")
        L.append(kp["note"].replace("本视频", "本节") + "\n")

        # 题目
        if kp["questions"]:
            L.append("### ✏️ 练习题\n")
            for j, q in enumerate(kp["questions"], 1):
                qtype = TYPE_CN.get(q.get("type", ""), "题目")
                L.append(f"**第 {j} 题（{qtype}）** {q.get('question', '')}\n")
                if q.get("type") == "choice" and q.get("options"):
                    for opt in q["options"]:
                        L.append(f"- {opt}")
                    L.append("")
                # 折叠答案
                L.append("<details><summary>👉 查看答案与解析</summary>\n")
                L.append(f"**答案：** {q.get('answer', '')}\n")
                L.append(f"**解析：** {q.get('explanation', '')}\n")
                if q.get("hint"):
                    L.append(f"**提示：** {q.get('hint', '')}\n")
                L.append("</details>\n")
        L.append("---\n")

    L.append(f"\n*本学习包由 video_to_course.py 自动生成 ｜ {time.strftime('%Y-%m-%d')}*\n")

    Path(output_path).write_text("\n".join(L), encoding="utf-8")
    print(f"  ✓ 文档已生成：{output_path}")


# ══════════════════════════════════════════════════════════════════════════════
#  缓存管理
# ══════════════════════════════════════════════════════════════════════════════

class Cache:
    def __init__(self, d):
        self.d = d
        self.parts_dir = os.path.join(d, "parts")

    def video(self):
        p = os.path.join(self.d, "source.mp4")
        return p if os.path.exists(p) else None

    def manifest(self):
        p = os.path.join(self.parts_dir, "manifest.json")
        return load_json(p) if os.path.exists(p) else None

    def srt(self):
        p = os.path.join(self.d, "subtitle.srt")
        return p if os.path.exists(p) else None

    def course(self):
        p = os.path.join(self.d, "course.json")
        return load_json(p) if os.path.exists(p) else None


def unique_work_dir(base: str, url: str) -> str:
    """同名标题不同视频自动加后缀，靠 .source_url 区分"""
    url = url.strip()
    cand = base
    for i in range(1, 100):
        if i > 1:
            cand = f"{base}_{i}"
        src = os.path.join(cand, ".source_url")
        if not os.path.exists(cand):
            return cand
        if os.path.exists(src) and Path(src).read_text(encoding="utf-8").strip() == url:
            return cand
        if os.path.isdir(cand) and not any(os.scandir(cand)):
            return cand
    return f"{base}_{os.urandom(3).hex()}"


# ══════════════════════════════════════════════════════════════════════════════
#  主流程
# ══════════════════════════════════════════════════════════════════════════════

def run(url: str, max_mb: float = DEFAULT_MAX_MB, browser: str = BROWSER,
        series_dir: str = None, prefix: str = ""):
    """
    series_dir: 系列模式下，本集学习包放到这个目录下（而非按标题各自建目录）
    prefix:     打印前缀，如 "[2/5] "
    """
    url = url.strip()
    if url.startswith("BV"):
        url = f"https://www.bilibili.com/video/{url}/"

    print("\n" + "═" * 64)
    print(f"  {prefix}视频 → 切片 → 知识点 → 出题 → 学习文档")
    print("═" * 64)

    # 先拿标题确定目录（用于缓存判断）
    print("\n[1/7] 获取视频信息…")
    ensure("yt_dlp", "yt_dlp")
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, **_ydl_opts(url, browser)}) as ydl:
        info = ydl.extract_info(url, download=False)
    title = info.get("title", "未命名视频")
    duration_sec = info.get("duration", 0) or 0
    h, r = divmod(int(duration_sec), 3600)
    m, s = divmod(r, 60)
    dur_str = f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"
    print(f"  ✓ {title}（{dur_str}）")

    if series_dir:
        # 系列模式：本集目录放在系列目录下，仍按标题命名以便辨认
        base = os.path.join(series_dir, safe_name(title))
    else:
        base = os.path.join(OUTPUT_BASE, safe_name(title))
    work_dir = unique_work_dir(base, url)
    os.makedirs(work_dir, exist_ok=True)
    Path(os.path.join(work_dir, ".source_url")).write_text(url, encoding="utf-8")
    cache = Cache(work_dir)
    parts_dir = os.path.join(work_dir, "parts")

    # ── 下载（缓存）
    cached_video = cache.video()
    if cached_video:
        print(f"\n[2/7] ⏩ 跳过下载（缓存命中）")
        video_path = cached_video
    else:
        print("\n[2/7] 下载视频…")
        video_path, title, duration_sec = download(url, work_dir, browser)

    # ── 转录整段（缓存）
    cached_srt = cache.srt()
    if cached_srt:
        print(f"\n[3/7] ⏩ 跳过转录（缓存命中）")
        segs = load_srt(cached_srt)
        print(f"  读取 {len(segs)} 个字幕段")
    else:
        print("\n[3/7] 转录整段视频…")
        segs = transcribe_video(video_path, work_dir)
        save_srt(segs, os.path.join(work_dir, "subtitle.srt"))

    # ── 翻译中文字幕（缓存为 subtitle.zh.srt）
    zh_segs = None
    if BURN_SUB:
        zh_path = os.path.join(work_dir, "subtitle.zh.srt")
        if os.path.exists(zh_path):
            zh_segs = load_srt(zh_path)
            print(f"  ⏩ 中文字幕缓存命中（{len(zh_segs)} 段）")
        else:
            print("  翻译中文字幕…")
            zh_segs = translate_segs(segs)
            save_srt(zh_segs, zh_path)

    # ── AI 切知识点（缓存）
    cached_course = cache.course()
    if cached_course:
        print(f"\n[4/7] ⏩ 跳过分析（缓存命中）：{len(cached_course['keypoints'])} 个知识点")
        keypoints = cached_course["keypoints"]
        tagline = cached_course.get("tagline", "")
        description = cached_course.get("description", "")
    else:
        print("\n[4/7] AI 切知识点…")
        keypoints = analyze_keypoints(title, segs, duration_sec)

    # ── 按知识点边界切片（缓存）
    cached_manifest = cache.manifest()
    # 旧格式 manifest 没有 kp_index 字段，或切片数与知识点数不匹配 → 重切
    is_old_format = (cached_manifest and cached_manifest["parts"]
                     and "kp_index" not in cached_manifest["parts"][0])
    # 需要中文字幕但缓存切片还没烧字幕 → 重切
    need_sub = (BURN_SUB and cached_manifest and cached_manifest["parts"]
                and not cached_manifest["parts"][0].get("subtitled"))
    if cached_manifest and not is_old_format and not need_sub:
        print(f"\n[5/7] ⏩ 跳过切片（缓存命中）：{len(cached_manifest['parts'])} 片")
        parts = cached_manifest["parts"]
    else:
        if need_sub:
            print(f"\n[5/7] 给切片补烧中文字幕，重新切片（每片≤{max_mb}MB）…")
        elif is_old_format:
            print(f"\n[5/7] 检测到旧版切片，按知识点重新切片（每片≤{max_mb}MB）…")
        else:
            print(f"\n[5/7] 按知识点切片（每片≤{max_mb}MB）…")
        if is_old_format or need_sub:
            # 清掉旧切片文件
            for f in os.listdir(parts_dir) if os.path.isdir(parts_dir) else []:
                if f.startswith("part") and f.endswith(".mp4"):
                    os.remove(os.path.join(parts_dir, f))
        parts = split_by_keypoints(video_path, keypoints, parts_dir, max_mb, zh_segs=zh_segs)
        save_json({"source_url": url, "parts": parts}, os.path.join(parts_dir, "manifest.json"))

    # ── 笔记 + 出题（缓存，与 course 一起）
    if cached_course:
        print(f"\n[6/7] ⏩ 跳过笔记+出题（缓存命中）")
    else:
        print("\n[6/7] 生成笔记 + 出题…")
        for i, kp in enumerate(keypoints, 1):
            print(f"  [{i}/{len(keypoints)}] {kp['title']}")
            kp["note"] = build_note(kp, segs)
            kp["questions"] = build_questions(kp, segs)

        print("  生成课程简介…")
        kp_list = "\n".join(f"- {kp['title']}：{kp['summary']}" for kp in keypoints)
        intro = extract_json(ai_text(INTRO_PROMPT.format(
            title=title, duration=dur_str, keypoints=kp_list)), is_list=False)
        tagline = intro.get("tagline", "")
        description = intro.get("description", "")

        save_json({"title": title, "url": url, "tagline": tagline,
                   "description": description, "keypoints": keypoints},
                  os.path.join(work_dir, "course.json"))

    # ── 输出单集文档
    print("\n[7/7] 生成学习文档…")
    doc_path = os.path.join(work_dir, "学习文档.md")
    generate_document(title, url, tagline, description, dur_str,
                      parts, keypoints, doc_path)

    print("\n" + "═" * 64)
    print(f"  ✅ 完成！")
    print(f"  📁 学习包目录：{work_dir}")
    sub_note = "（已烧中文字幕）" if (BURN_SUB and parts and parts[0].get("subtitled")) else ""
    print(f"     ├─ source.mp4         原视频")
    print(f"     ├─ parts/             {len(parts)} 个切片（按知识点切，每片≤{max_mb}MB）{sub_note}")
    print(f"     ├─ subtitle.srt       英文字幕" + ("（+ subtitle.zh.srt 中文）" if BURN_SUB else ""))
    print(f"     ├─ course.json        知识点+题目数据")
    print(f"     └─ 学习文档.md         📖 完整文档（在这里学）")
    print("═" * 64)

    # 返回结果供系列汇总
    return {
        "title": title,
        "url": url,
        "duration_str": dur_str,
        "tagline": tagline,
        "description": description,
        "work_dir": work_dir,
        "doc_path": doc_path,
        "parts": parts,
        "keypoints": keypoints,
        "keypoint_count": len(keypoints),
        "question_count": sum(len(kp.get("questions", [])) for kp in keypoints),
    }


# ══════════════════════════════════════════════════════════════════════════════
#  合集展开（移植自 bili_to_tutorial_local）
# ══════════════════════════════════════════════════════════════════════════════

def probe_playlist(url: str, browser: str = BROWSER) -> dict | None:
    """
    探测链接是否为合集/播放列表。
    返回 {"title": str, "entries": [{"index", "url", "title"}]}；单视频返回 None。
    """
    ensure("yt_dlp", "yt_dlp")
    import yt_dlp

    # YouTube 的 watch?v=X&list=Y 默认会被当单集解析，要换成纯播放列表 URL 才能展开
    probe_url = url
    if _is_youtube(url):
        m = re.search(r"[?&]list=([^&]+)", url)
        if m and not m.group(1).startswith(("RD", "UL")):  # 跳过 Mix/自动列表
            probe_url = f"https://www.youtube.com/playlist?list={m.group(1)}"

    opts = {
        "quiet": True, "extract_flat": True,
        "noplaylist": False, "ignoreerrors": True,
        **_ydl_opts(probe_url, browser),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(probe_url, download=False)
    except Exception as e:
        print(f"  ⚠ 合集探测失败（{e}），当单视频处理")
        return None

    if not info or info.get("_type") != "playlist":
        return None
    entries = info.get("entries") or []
    if len(entries) <= 1:
        return None

    result = []
    for i, e in enumerate(entries, 1):
        if e is None:
            continue
        entry_url = e.get("url") or e.get("webpage_url") or ""
        if not entry_url.startswith("http"):
            # B站多P：补全
            bv = re.search(r"BV\w+", url)
            if bv:
                entry_url = f"https://www.bilibili.com/video/{bv.group(0)}?p={i}"
        result.append({"index": i, "url": entry_url, "title": e.get("title") or f"第{i}集"})
    if not result:
        return None
    return {"title": info.get("title", "合集"), "entries": result}


def parse_range_spec(spec: str, total: int) -> list[int]:
    """解析集数选择：all / 1,3,5 / 1-10 / 1-5,8,10-15"""
    spec = spec.strip().lower()
    if spec in ("all", "全部", ""):
        return list(range(1, total + 1))
    idx = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, _, b = part.partition("-")
            try:
                idx.update(range(int(a), int(b) + 1))
            except ValueError:
                pass
        else:
            try:
                idx.add(int(part))
            except ValueError:
                pass
    return sorted(i for i in idx if 1 <= i <= total)


def expand_url(raw_url: str, browser: str = BROWSER) -> tuple[str, list[dict]]:
    """
    展开链接。返回 (系列标题, [{index, url, title}, ...])
    单视频 → 系列标题为空，列表里 1 项
    """
    raw_url = raw_url.strip()
    if raw_url.startswith("BV"):
        raw_url = f"https://www.bilibili.com/video/{raw_url}/"

    print(f"\n探测链接类型…")
    playlist = probe_playlist(raw_url, browser)

    if playlist is None:
        print("  → 单集视频")
        return "", [{"index": 1, "url": raw_url, "title": ""}]

    total = len(playlist["entries"])
    print(f"  → 合集《{playlist['title']}》，共 {total} 集\n")
    entries = playlist["entries"]
    preview = entries if total <= 30 else entries[:10] + [None] + entries[-5:]
    for e in preview:
        print("    ..." if e is None else f"    [{e['index']:>3}] {e['title']}")

    print("\n选择要处理的集数（all=全部 / 1-10 / 1,3,5 / 2-5,8）")
    spec = input("  集数：").strip() or "all"
    selected = parse_range_spec(spec, total)
    if not selected:
        print("  未选择，退出")
        return playlist["title"], []
    print(f"  已选 {len(selected)} 集")
    return playlist["title"], [entries[i - 1] for i in selected]


# ══════════════════════════════════════════════════════════════════════════════
#  系列汇总文档
# ══════════════════════════════════════════════════════════════════════════════

def generate_series_index(series_title: str, results: list[dict], series_dir: str):
    """生成整个系列的总目录文档，串起每一集"""
    L = []
    L.append(f"# 📚 {series_title}\n")

    total_eps = len(results)
    total_kp  = sum(r["keypoint_count"] for r in results)
    total_q   = sum(r["question_count"] for r in results)
    L.append(f"> 系列课程 ｜ 共 **{total_eps}** 集 ｜ **{total_kp}** 个知识点 ｜ **{total_q}** 道练习题\n")
    L.append("---\n")

    # 系列总览表
    L.append("## 📋 课程总览\n")
    L.append("| 集 | 标题 | 时长 | 知识点 | 题目 | 文档 |")
    L.append("|----|------|------|--------|------|------|")
    for i, r in enumerate(results, 1):
        rel = os.path.relpath(r["doc_path"], series_dir)
        L.append(f"| {i:02d} | {r['title']} | {r['duration_str']} "
                 f"| {r['keypoint_count']} | {r['question_count']} "
                 f"| [打开]({rel}) |")
    L.append("")

    # 每集的知识点速览
    L.append("## 🗂 各集知识点速览\n")
    for i, r in enumerate(results, 1):
        rel = os.path.relpath(r["doc_path"], series_dir)
        L.append(f"### 第 {i:02d} 集　[{r['title']}]({rel})\n")
        if r.get("tagline"):
            L.append(f"> {r['tagline']}\n")
        for j, kp in enumerate(r["keypoints"], 1):
            L.append(f"{j}. **{kp['title']}** — {kp['summary']}")
        L.append("")
    L.append("---\n")
    L.append(f"*本系列学习包由 video_to_course.py 自动生成 ｜ {time.strftime('%Y-%m-%d')}*\n")

    index_path = os.path.join(series_dir, "00_系列总目录.md")
    Path(index_path).write_text("\n".join(L), encoding="utf-8")
    return index_path


# ══════════════════════════════════════════════════════════════════════════════
#  系列运行器
# ══════════════════════════════════════════════════════════════════════════════

def run_series(raw_url: str, max_mb: float, browser: str):
    series_title, episodes = expand_url(raw_url, browser)

    if not episodes:
        print("没有要处理的视频，退出。")
        return

    # 单视频：直接走单集流程，不建系列目录
    if not series_title:
        run(episodes[0]["url"], max_mb=max_mb, browser=browser)
        return

    # 系列：建一个系列总目录
    series_dir = os.path.join(OUTPUT_BASE, safe_name(series_title) + "_系列")
    os.makedirs(series_dir, exist_ok=True)
    print(f"\n📚 系列目录：{series_dir}")

    total = len(episodes)
    results = []
    failed = []

    for n, ep in enumerate(episodes, 1):
        prefix = f"[第{n}/{total}集] "
        try:
            result = run(ep["url"], max_mb=max_mb, browser=browser,
                         series_dir=series_dir, prefix=prefix)
            results.append(result)
        except Exception as e:
            print(f"\n✗ 第 {n} 集处理失败：{e}")
            failed.append((ep["url"], str(e)))

    # 生成系列总目录
    if results:
        index_path = generate_series_index(series_title, results, series_dir)
        print("\n" + "═" * 64)
        print(f"  ✅ 系列完成！{len(results)}/{total} 集成功")
        print(f"  📚 系列目录：{series_dir}")
        print(f"  📖 总目录文档：{index_path}")
        if failed:
            print(f"\n  ⚠ {len(failed)} 集失败：")
            for u, err in failed:
                print(f"    ✗ {u}  （{err[:60]}）")
        print("═" * 64)


def main():
    parser = argparse.ArgumentParser(description="视频/合集 → 切片 → 知识点 → 出题 → 系列学习文档")
    parser.add_argument("url", nargs="?", help="视频链接 / 合集链接 / BV 号")
    parser.add_argument("--max-mb", type=float, default=DEFAULT_MAX_MB)
    parser.add_argument("--browser", default=BROWSER)
    parser.add_argument("--no-subtitle", action="store_true",
                        help="不给切片烧中文字幕（默认会烧）")
    args = parser.parse_args()

    global BURN_SUB
    if args.no_subtitle:
        BURN_SUB = False

    if not AI_API_KEY:
        print("⚠ 请先设置 AI_API_KEY（火山引擎）：export AI_API_KEY=你的key")
        sys.exit(1)

    url = args.url or input("请输入视频链接 / 合集链接：").strip()
    if not url:
        sys.exit(0)
    run_series(url, max_mb=args.max_mb, browser=args.browser)


if __name__ == "__main__":
    main()
