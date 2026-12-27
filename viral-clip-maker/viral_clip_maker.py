#!/usr/bin/env python3
"""
Viral Clip Maker v2 — 英文科技访谈 → 国内爆款短视频全自动切片工具

核心流程：
  1. YouTube 下载（视频 + 优先直取官方/自动英文字幕 + 章节/热度曲线，也支持本地视频）
  2. 字幕解析（秒级解析 VTT/JSON3/SRT 并自动去重断句；无字幕时降级 mlx-whisper / faster-whisper / whisper）
  3. LLM 全文高光精选（直接从完整时间轴挑出语义完整、有钩子、反共识的片段，拒绝机械腰斩）
  4. 科技语境精翻（仅翻译入选 Top N 片段，保留 AI/Agent/GPU/Token 等专词，生成自然口语中文）
  5. 竖屏 9:16 排版渲染（默认「居中横屏 + 高斯模糊底 + 顶部大标题 + 底部中英双语字幕」，完美适配双人访谈与 PPT）
  6. 输出成品 MP4 + 可直接复制的《发布文案.md》与 clips_meta.json
"""

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple


# ============================================================
# 自动加载同目录下的 .env 文件
# ============================================================
def _load_dotenv() -> None:
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv()

try:
    import httpx
except ImportError:
    sys.exit("缺少依赖 httpx，请运行: pip install httpx")


# ============================================================
# 默认参数
# ============================================================
DEFAULT_OUTPUT_DIR = "./output_shorts"
DEFAULT_MAX_CLIPS = 5
DEFAULT_MIN_DUR = 35.0
DEFAULT_MAX_DUR = 95.0
DEFAULT_LAYOUT = "letterbox-blur"  # letterbox-blur | letterbox-dark | crop-center | landscape
DEFAULT_SUB_MODE = "bilingual"     # bilingual | zh | en
DEFAULT_WHISPER_MODEL = "medium"
DEFAULT_LLM_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")


@dataclass
class TranscriptCue:
    start: float
    end: float
    text: str
    zh: str = ""


@dataclass
class ClipCandidate:
    start: float
    end: float
    score: float
    reason: str
    hook_title: str
    subtitle_tag: str = ""
    social_title: str = ""
    hashtags: List[str] = field(default_factory=list)


# ============================================================
# 工具函数
# ============================================================
def _session_cache_path(output_dir: str) -> str:
    return os.path.join(output_dir, "_work", "session.json")


def _load_json(path: str, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def _save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _fmt_mmss(seconds: float) -> str:
    seconds = max(0.0, seconds)
    m = int(seconds // 60)
    s = int(seconds % 60)
    return f"{m:02d}:{s:02d}"


def _parse_timestamp(ts) -> float:
    """支持 float/int 秒数，以及 'MM:SS' / 'HH:MM:SS.mmm' 字符串。"""
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts).strip().replace(",", ".")
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        pass
    return 0.0


def _slugify(text: str, max_len: int = 24) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", text.strip())
    cleaned = cleaned.strip("_")
    return cleaned[:max_len] if cleaned else "clip"


def _detect_video_info(video_path: str) -> Tuple[int, int, float]:
    """用 ffprobe 获取视频宽、高、时长。"""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json",
        video_path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return 1920, 1080, 0.0
    data = json.loads(r.stdout)
    stream = (data.get("streams") or [{}])[0]
    w = int(stream.get("width", 1920))
    h = int(stream.get("height", 1080))
    dur = float((data.get("format") or {}).get("duration", 0.0))
    return w, h, dur


# ============================================================
# Step 1: 下载 YouTube 视频 + 字幕 + 元信息（或读取本地视频）
# ============================================================
def acquire_media(
    source: str,
    work_dir: str,
    session: dict,
    explicit_srt: Optional[str] = None,
) -> dict:
    """返回 media dict: {source, video_path, subtitle_path, title, uploader, duration, chapters, heatmap}"""
    # 1) 本地文件模式
    if os.path.exists(source) and os.path.isfile(source):
        abs_path = os.path.abspath(source)
        _, _, dur = _detect_video_info(abs_path)
        sub_path = explicit_srt
        if not sub_path:
            base = os.path.splitext(abs_path)[0]
            for ext in (".en.vtt", ".vtt", ".en.srt", ".srt", ".en.json3"):
                if os.path.exists(base + ext):
                    sub_path = base + ext
                    break
        print(f"[Step 1] 使用本地视频: {os.path.basename(abs_path)} ({_fmt_mmss(dur)})")
        if sub_path:
            print(f"  → 发现本地字幕: {os.path.basename(sub_path)}")
        return {
            "source": abs_path,
            "video_path": abs_path,
            "subtitle_path": sub_path,
            "title": os.path.splitext(os.path.basename(abs_path))[0],
            "uploader": "",
            "duration": dur,
            "chapters": [],
            "heatmap": [],
        }

    # 2) YouTube 链接模式（命中缓存直接复用）
    if (
        session.get("source") == source
        and session.get("video_path")
        and os.path.exists(session["video_path"])
    ):
        print(f"[Step 1] 复用已下载视频: {os.path.basename(session['video_path'])}")
        if explicit_srt:
            session["subtitle_path"] = explicit_srt
        elif not session.get("subtitle_path") or not os.path.exists(session["subtitle_path"]):
            session["subtitle_path"] = _find_downloaded_subtitle(work_dir, session["video_path"])
        return session

    try:
        import yt_dlp
    except ImportError:
        sys.exit("下载 YouTube 需要 yt-dlp，请运行: pip install yt-dlp")

    os.makedirs(work_dir, exist_ok=True)
    ydl_opts = {
        "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": os.path.join(work_dir, "%(id)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["en", "en-US", "en-GB", "en-orig"],
        "subtitlesformat": "vtt/srt/best",
    }

    print(f"[Step 1] 下载 YouTube 视频与英文字幕: {source}")
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(source, download=True)
        vid = info.get("id", "video")
        filename = os.path.join(work_dir, f"{vid}.mp4")
        if not os.path.exists(filename):
            prepared = ydl.prepare_filename(info)
            alt = os.path.splitext(prepared)[0] + ".mp4"
            if os.path.exists(alt):
                filename = alt

    if not os.path.exists(filename):
        mp4s = [os.path.join(work_dir, f) for f in os.listdir(work_dir) if f.endswith(".mp4")]
        if not mp4s:
            sys.exit("下载失败：未找到 mp4 文件")
        filename = max(mp4s, key=os.path.getmtime)

    sub_path = explicit_srt or _find_downloaded_subtitle(work_dir, filename)
    chapters = [
        {
            "title": c.get("title", ""),
            "start": float(c.get("start_time", 0)),
            "end": float(c.get("end_time", 0)),
        }
        for c in (info.get("chapters") or [])
    ]
    # 提取 YouTube Most Replayed 热度峰值（value >= 0.7）
    raw_heatmap = info.get("heatmap") or []
    heatmap_peaks = [
        {"start": round(h["start_time"], 1), "end": round(h["end_time"], 1), "value": round(h["value"], 2)}
        for h in raw_heatmap
        if h.get("value", 0) >= 0.7
    ][:12]

    media = {
        "source": source,
        "video_path": filename,
        "subtitle_path": sub_path,
        "title": info.get("title", os.path.basename(filename)),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": float(info.get("duration") or _detect_video_info(filename)[2]),
        "chapters": chapters,
        "heatmap": heatmap_peaks,
    }
    print(f"  → 视频: {media['title']} ({_fmt_mmss(media['duration'])})")
    if sub_path:
        print(f"  → 字幕: {os.path.basename(sub_path)}（已直取，跳过 Whisper）")
    if heatmap_peaks:
        print(f"  → 捕获到 {len(heatmap_peaks)} 处 YouTube 高重播热度峰")
    return media


def _find_downloaded_subtitle(work_dir: str, video_path: str) -> Optional[str]:
    stem = os.path.splitext(os.path.basename(video_path))[0]
    preferred_exts = (".en.vtt", ".en-US.vtt", ".en-GB.vtt", ".en-orig.vtt", ".en.srt", ".vtt", ".srt")
    for ext in preferred_exts:
        cand = os.path.join(work_dir, stem + ext)
        if os.path.exists(cand):
            return cand
    for fname in sorted(os.listdir(work_dir)):
        if fname.startswith(stem) and fname.endswith((".vtt", ".srt")):
            return os.path.join(work_dir, fname)
    return None


# ============================================================
# Step 2: 字幕解析（优先直解 YouTube VTT/SRT，无字幕时降级 Whisper）
# ============================================================
_TAG_RE = re.compile(r"<[^>]+>")


def _clean_sub_text(text: str) -> str:
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"\[(?:Music|Applause|Laughter|音乐|掌声)\]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_vtt_or_srt(sub_path: str) -> List[TranscriptCue]:
    """解析 VTT/SRT，自动清理 YouTube 滚动自动字幕的重复行，并按自然短句合并。"""
    with open(sub_path, "r", encoding="utf-8", errors="ignore") as f:
        content = f.read()

    raw_cues: List[Tuple[float, float, str]] = []
    time_re = re.compile(
        r"(\d{1,2}:\d{2}:\d{2}[.,]\d{3}|\d{1,2}:\d{2}[.,]\d{3})\s*-->\s*"
        r"(\d{1,2}:\d{2}:\d{2}[.,]\d{3}|\d{1,2}:\d{2}[.,]\d{3})"
    )

    blocks = re.split(r"\n\s*\n", content.replace("\r\n", "\n"))
    for block in blocks:
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        ts_idx = -1
        m = None
        for idx, ln in enumerate(lines):
            m = time_re.search(ln)
            if m:
                ts_idx = idx
                break
        if ts_idx == -1 or m is None:
            continue
        start = _parse_timestamp(m.group(1))
        end = _parse_timestamp(m.group(2))
        if end <= start:
            continue
        text_lines = [_clean_sub_text(ln) for ln in lines[ts_idx + 1 :]]
        text_lines = [ln for ln in text_lines if ln]
        if not text_lines:
            continue
        raw_cues.append((start, end, " ".join(text_lines)))

    # 去除 YouTube 自动字幕特有的双行滚动重复前缀
    deduped: List[TranscriptCue] = []
    for start, end, text in raw_cues:
        if not deduped:
            deduped.append(TranscriptCue(start=start, end=end, text=text))
            continue
        prev = deduped[-1]
        if text == prev.text:
            prev.end = max(prev.end, end)
            continue
        if text.startswith(prev.text) and len(text) > len(prev.text):
            # YouTube rolling caption 展开，直接保留新增部分或替换极短前段
            if prev.end - prev.start < 0.25:
                prev.text = text
                prev.end = end
                continue
            delta = text[len(prev.text) :].strip()
            if delta:
                deduped.append(TranscriptCue(start=max(start, prev.end), end=end, text=delta))
            continue
        # 检查末尾词重叠（常见于 2-line rolling VTT）
        prev_words = prev.text.split()
        curr_words = text.split()
        overlap = 0
        max_ov = min(len(prev_words), len(curr_words), 12)
        for k in range(max_ov, 0, -1):
            if [w.lower() for w in prev_words[-k:]] == [w.lower() for w in curr_words[:k]]:
                overlap = k
                break
        if overlap > 0:
            remaining = " ".join(curr_words[overlap:]).strip()
            if not remaining:
                prev.end = max(prev.end, end)
                continue
            text = remaining
        deduped.append(TranscriptCue(start=start, end=end, text=text))

    # 合并过碎的短句（目标每条字幕 2.2s - 5.5s，约 8-18 个英文词，便于翻译和竖屏阅读）
    merged: List[TranscriptCue] = []
    for cue in deduped:
        if not cue.text:
            continue
        if not merged:
            merged.append(cue)
            continue
        prev = merged[-1]
        gap = cue.start - prev.end
        combined_dur = cue.end - prev.start
        combined_words = len((prev.text + " " + cue.text).split())
        prev_ends_sentence = bool(re.search(r'[.?!。？！]["\']?$', prev.text))

        if (
            not prev_ends_sentence
            and gap < 0.6
            and combined_dur <= 5.5
            and combined_words <= 18
        ):
            prev.end = cue.end
            prev.text = (prev.text + " " + cue.text).strip()
        else:
            merged.append(cue)

    return merged


def transcribe_with_whisper(video_path: str, model_size: str) -> List[TranscriptCue]:
    """依次尝试 mlx-whisper（Mac Apple Silicon 最快）→ faster-whisper → openai-whisper。"""
    # 1. mlx-whisper
    try:
        import mlx_whisper
        repo_map = {
            "tiny": "mlx-community/whisper-tiny-mlx",
            "base": "mlx-community/whisper-base-mlx",
            "small": "mlx-community/whisper-small-mlx",
            "medium": "mlx-community/whisper-medium-mlx",
            "large": "mlx-community/whisper-large-v3-turbo",
        }
        repo = repo_map.get(model_size, "mlx-community/whisper-medium-mlx")
        print(f"[Step 2] 使用 mlx-whisper 转录（{repo}）...")
        res = mlx_whisper.transcribe(video_path, path_or_hf_repo=repo)
        return [
            TranscriptCue(start=float(s["start"]), end=float(s["end"]), text=s["text"].strip())
            for s in res.get("segments", [])
            if s.get("text", "").strip()
        ]
    except ImportError:
        pass

    # 2. faster-whisper
    try:
        from faster_whisper import WhisperModel
        print(f"[Step 2] 使用 faster-whisper 转录（模型: {model_size}）...")
        model = WhisperModel(model_size, device="auto", compute_type="int8")
        segs, _ = model.transcribe(video_path, vad_filter=True)
        return [
            TranscriptCue(start=float(s.start), end=float(s.end), text=s.text.strip())
            for s in segs
            if s.text.strip()
        ]
    except ImportError:
        pass

    # 3. openai-whisper
    try:
        import whisper
        print(f"[Step 2] 使用 openai-whisper 转录（模型: {model_size}）...")
        model = whisper.load_model(model_size)
        res = model.transcribe(video_path, verbose=False)
        return [
            TranscriptCue(start=float(s["start"]), end=float(s["end"]), text=s["text"].strip())
            for s in res.get("segments", [])
            if s.get("text", "").strip()
        ]
    except ImportError:
        sys.exit(
            "未检测到可用字幕，且未安装 Whisper。\n"
            "请任选其一：\n"
            "  1) 传入本地字幕：--srt your_sub.srt\n"
            "  2) 安装 Apple Silicon 极速版：pip install mlx-whisper\n"
            "  3) 或安装通用版：pip install faster-whisper"
        )


def get_transcript(
    media: dict,
    whisper_model: str,
    force_whisper: bool = False,
) -> List[TranscriptCue]:
    cache_path = media["video_path"] + ".transcript.json"
    if os.path.exists(cache_path) and not force_whisper:
        cached = _load_json(cache_path, None)
        if cached and cached.get("cues"):
            cues = [TranscriptCue(**c) for c in cached["cues"]]
            print(f"[Step 2] 读取字幕缓存: {len(cues)} 条（来源: {cached.get('source', 'cache')}）")
            return cues

    sub_path = media.get("subtitle_path")
    if sub_path and os.path.exists(sub_path) and not force_whisper:
        print(f"[Step 2] 解析字幕文件: {os.path.basename(sub_path)}...")
        cues = parse_vtt_or_srt(sub_path)
        source_tag = "youtube_sub"
    else:
        cues = transcribe_with_whisper(media["video_path"], whisper_model)
        source_tag = f"whisper_{whisper_model}"

    if not cues:
        sys.exit("未能提取到任何字幕文本，无法继续切片。")

    _save_json(cache_path, {"source": source_tag, "cues": [asdict(c) for c in cues]})
    print(f"  → 共整理出 {len(cues)} 条字幕句（已缓存）")
    return cues


# ============================================================
# 统一 LLM 调用（纯 httpx，零 SDK 依赖）
# ============================================================
def _call_llm(prompt: str, model: str, api_key: Optional[str] = None, max_tokens: int = 4096) -> str:
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
    token = (
        api_key
        or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        or os.environ.get("ANTHROPIC_API_KEY")
    )
    if not token:
        sys.exit(
            "未找到 API Key。请配置 .env 中的 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN，"
            "或通过 --api-key 传入。"
        )

    url = f"{base_url}/v1/messages" if not base_url.endswith("/v1/messages") else base_url
    headers = {
        "x-api-key": token,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    r = httpx.post(url, headers=headers, json=body, timeout=180)
    if r.status_code >= 400:
        raise RuntimeError(f"LLM API 请求失败 ({r.status_code}): {r.text[:500]}")
    data = r.json()
    blocks = data.get("content", [])
    texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
    return "\n".join(texts).strip()


def _extract_json_array(raw: str) -> list:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.MULTILINE)
    m = re.search(r"\[.*\]", cleaned, re.DOTALL)
    if not m:
        raise ValueError(f"AI 未返回合法 JSON 数组:\n{raw[:400]}")
    return json.loads(m.group())


# ============================================================
# Step 3: LLM 全文高光精选（带长视频滑动窗口 + 热度提示）
# ============================================================
HIGHLIGHT_PROMPT = """\
你是国内头部 AI/科技短视频账号的总编（主攻抖音、视频号、小红书），专门把海外英文科技访谈/播客切成中文爆款短切片。

视频标题：{video_title}
频道/嘉宾：{uploader}
{hints_block}

请从下面的英文带时间戳字幕中，精选出最适合在国内传播的 {target_n} 个高光片段。

选段硬标准：
1. **时长严格控制在 {min_dur:.0f}–{max_dur:.0f} 秒之间**（不要过短没展开，也不要过长拖沓）。
2. **开头 3 秒必须有强钩子**：直接从抛观点、反共识暴论、惊人数据或尖锐提问起切，不要把主持人寒暄切进去。
3. **语义必须有头有尾**：起止时间必须落在完整句子的开头和结尾，绝不能把核心结论腰斩。
4. **国内观众视角优先**：优先挑 AI 趋势预判、大模型/算力内幕、硅谷大厂竞争、职场/创业机会、反常识洞见。
5. **标题去 AI 味、去营销腔**：`hook_title` 是印在视频顶部的 10–18 个汉字大标题，要求直给结论或冲突，不要感叹号，不要“震惊/颠覆/赋能”。

只返回合法 JSON 数组，不要输出任何额外解释。格式如下：
[
  {{
    "start": "MM:SS",
    "end": "MM:SS",
    "score": 9.2,
    "reason": "一句话说明为什么这段在国内容易爆（不含双引号）",
    "hook_title": "10-18字顶部大标题，直给核心观点",
    "subtitle_tag": "嘉宾名 · 主题短标签（8-14字）",
    "social_title": "适合抖音/视频号/小红书的发布标题（20-35字）",
    "hashtags": ["AI前沿", "硅谷访谈", "科技洞察"]
  }}
]

字幕全文：
{transcript_text}
"""


def _chunk_cues(cues: List[TranscriptCue], window_s: float = 1200.0, overlap_s: float = 120.0) -> List[List[TranscriptCue]]:
    """长视频按 20 分钟滑动窗口分块（2 分钟重叠），防止超长访谈截断故事或撑爆上下文。"""
    if not cues:
        return []
    total_end = cues[-1].end
    if total_end <= window_s + 180.0:
        return [cues]

    chunks: List[List[TranscriptCue]] = []
    win_start = 0.0
    step = window_s - overlap_s
    while win_start < total_end:
        win_end = win_start + window_s
        sub = [c for c in cues if c.end > win_start and c.start < win_end]
        if sub:
            chunks.append(sub)
        if win_end >= total_end:
            break
        win_start += step
    return chunks


def _snap_to_cue_boundaries(
    start_s: float,
    end_s: float,
    cues: List[TranscriptCue],
    min_dur: float,
    max_dur: float,
) -> Tuple[float, float]:
    """把 LLM 给出的粗略时间吸附到最近的字幕起止点，并留 0.25s 呼吸缓冲。"""
    if not cues:
        return start_s, end_s
    best_start = min(cues, key=lambda c: abs(c.start - start_s)).start
    best_end = min(cues, key=lambda c: abs(c.end - end_s)).end

    if best_end <= best_start:
        best_start, best_end = start_s, end_s

    dur = best_end - best_start
    if dur < min_dur:
        # 向后顺延至满足最小时长
        for c in cues:
            if c.end - best_start >= min_dur:
                best_end = c.end
                break
    elif dur > max_dur + 10.0:
        # 截断到最接近 max_dur 的句尾
        within = [c for c in cues if c.start >= best_start and c.end - best_start <= max_dur]
        if within:
            best_end = within[-1].end

    return max(0.0, best_start - 0.2), best_end + 0.3


def _overlaps(a: ClipCandidate, b: ClipCandidate, ratio_threshold: float = 0.4) -> bool:
    inter = min(a.end, b.end) - max(a.start, b.start)
    if inter <= 0:
        return False
    min_len = min(a.end - a.start, b.end - b.start)
    return (inter / max(min_len, 1.0)) >= ratio_threshold


def select_highlights(
    cues: List[TranscriptCue],
    media: dict,
    work_dir: str,
    num_clips: int,
    min_dur: float,
    max_dur: float,
    model: str,
    api_key: Optional[str],
    force_rescore: bool = False,
) -> List[ClipCandidate]:
    cache_path = os.path.join(work_dir, "highlights.json")
    if os.path.exists(cache_path) and not force_rescore:
        cached = _load_json(cache_path, [])
        if cached:
            clips = [ClipCandidate(**item) for item in cached]
            print(f"[Step 3] 读取高光选段缓存: 共 {len(clips)} 个候选片段")
            return clips

    chunks = _chunk_cues(cues)
    print(f"[Step 3] AI 全文高光精选（共 {len(chunks)} 个时间窗口，模型: {model}）...")

    hints_lines = []
    if media.get("chapters"):
        ch_str = " / ".join(f"[{_fmt_mmss(c['start'])}] {c['title']}" for c in media["chapters"][:15])
        hints_lines.append(f"视频章节：{ch_str}")
    if media.get("heatmap"):
        hm_str = ", ".join(f"{_fmt_mmss(h['start'])}-{_fmt_mmss(h['end'])}" for h in media["heatmap"][:8])
        hints_lines.append(f"YouTube 观众高重播时段（参考）：{hm_str}")
    hints_block = "\n".join(hints_lines)

    per_chunk_target = max(num_clips, 4) if len(chunks) == 1 else max(3, (num_clips + 2) // len(chunks) + 1)
    all_clips: List[ClipCandidate] = []

    for idx, chunk in enumerate(chunks, 1):
        lines = [f"[{_fmt_mmss(c.start)}] {c.text}" for c in chunk]
        transcript_text = "\n".join(lines)
        if len(chunks) > 1:
            print(f"  → 分析窗口 {idx}/{len(chunks)} ({_fmt_mmss(chunk[0].start)} - {_fmt_mmss(chunk[-1].end)})...")

        prompt = HIGHLIGHT_PROMPT.format(
            video_title=media.get("title", "Tech Interview"),
            uploader=media.get("uploader", "未知"),
            hints_block=hints_block,
            target_n=per_chunk_target,
            min_dur=min_dur,
            max_dur=max_dur,
            transcript_text=transcript_text,
        )
        raw = _call_llm(prompt, model=model, api_key=api_key, max_tokens=4096)
        items = _extract_json_array(raw)

        for it in items:
            s = _parse_timestamp(it.get("start", 0))
            e = _parse_timestamp(it.get("end", 0))
            if e <= s:
                continue
            s, e = _snap_to_cue_boundaries(s, e, cues, min_dur, max_dur)
            if e - s < max(15.0, min_dur * 0.6):
                continue
            all_clips.append(
                ClipCandidate(
                    start=round(s, 2),
                    end=round(e, 2),
                    score=float(it.get("score", 7.0)),
                    reason=str(it.get("reason", "")).strip(),
                    hook_title=str(it.get("hook_title", "")).strip() or media.get("title", "")[:16],
                    subtitle_tag=str(it.get("subtitle_tag", "")).strip(),
                    social_title=str(it.get("social_title", "")).strip(),
                    hashtags=[str(h).lstrip("#").strip() for h in (it.get("hashtags") or [])][:5],
                )
            )

    # 按分数降序排序并去重（过滤滑动窗口的重叠选段）
    all_clips.sort(key=lambda x: x.score, reverse=True)
    deduped: List[ClipCandidate] = []
    for cand in all_clips:
        if not any(_overlaps(cand, kept) for kept in deduped):
            deduped.append(cand)

    if not deduped:
        sys.exit("[错误] AI 未能选出有效高光片段，请检查字幕质量或调小 --min-dur。")

    _save_json(cache_path, [asdict(c) for c in deduped])
    print("  → Top 高光片段:")
    for c in deduped[:num_clips]:
        print(
            f"    [{c.score:.1f}分] {_fmt_mmss(c.start)}-{_fmt_mmss(c.end)} "
            f"({c.end - c.start:.0f}s) | {c.hook_title} — {c.reason}"
        )
    return deduped


# ============================================================
# Step 4: 科技语境精翻（仅翻译入选 Top N 片段，省 Token 且高准度）
# ============================================================
TRANSLATE_PROMPT = """\
你是资深科技媒体视频字幕翻译（类似极客公园/晚点视频字幕风格），请将下面这段英文科技访谈字幕翻译为自然、利落的口语中文。

翻译硬要求：
1. **严格 1 对 1 对应每一条 id**，不要合并或遗漏任何一条。
2. **保留国内科技圈通用的英文专词**：如 AI、Agent、LLM、GPU、Token、OpenAI、Transformer、Scaling Law、Coding、API 等，不要生硬直译。
3. **口语化、短平快**：去掉“事实上/作为一个/某种程度上”等翻译腔，每条中文尽量控制在 18 个汉字以内，适合竖屏短视频快速阅读。
4. 结合上下文准确翻译代词和专业概念（片段主题：{hook_title}）。

只返回合法 JSON 数组，不要有任何多余文字：
[{{"id": 0, "zh": "对应中文翻译"}}, ...]

待翻译字幕：
{items_json}
"""


def get_clip_cues_with_translation(
    all_cues: List[TranscriptCue],
    clip: ClipCandidate,
    clip_idx: int,
    work_dir: str,
    sub_mode: str,
    model: str,
    api_key: Optional[str],
) -> List[TranscriptCue]:
    """提取片段内字幕；若需要中文（bilingual / zh），则调用 LLM 精翻并缓存。"""
    clip_cues = [
        TranscriptCue(
            start=max(c.start, clip.start) - clip.start,
            end=min(c.end, clip.end) - clip.start,
            text=c.text,
            zh=c.zh,
        )
        for c in all_cues
        if c.end > clip.start and c.start < clip.end and c.text.strip()
    ]
    clip_cues = [c for c in clip_cues if c.end > c.start + 0.05]
    if sub_mode == "en" or not clip_cues:
        return clip_cues

    cache_path = os.path.join(work_dir, f"trans_{clip_idx:02d}_{int(clip.start)}_{int(clip.end)}.json")
    if os.path.exists(cache_path):
        cached = _load_json(cache_path, [])
        if len(cached) == len(clip_cues):
            for c, zh in zip(clip_cues, cached):
                c.zh = zh
            return clip_cues

    print(f"  [翻译 {clip_idx+1}] 科技语境精翻 {len(clip_cues)} 句字幕...")
    payload = [{"id": i, "en": c.text} for i, c in enumerate(clip_cues)]
    prompt = TRANSLATE_PROMPT.format(
        hook_title=clip.hook_title,
        items_json=json.dumps(payload, ensure_ascii=False, indent=2),
    )
    raw = _call_llm(prompt, model=model, api_key=api_key, max_tokens=4096)
    items = _extract_json_array(raw)
    zh_map: Dict[int, str] = {int(it["id"]): str(it.get("zh", "")).strip() for it in items if "id" in it}

    zh_list = []
    for i, c in enumerate(clip_cues):
        c.zh = zh_map.get(i, "")
        zh_list.append(c.zh)
    _save_json(cache_path, zh_list)
    return clip_cues


# ============================================================
# Step 5: 生成 ASS 字幕（含顶部大标题 + 副标签 + 中英双语字幕）
# ============================================================
def _ass_time(s: float) -> str:
    s = max(0.0, s)
    h = int(s // 3600)
    m = int((s % 3600) // 60)
    sec = s % 60
    return f"{h}:{m:02d}:{sec:05.2f}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def _visual_width(text: str) -> float:
    return sum(1.0 if ord(ch) > 127 else 0.55 for ch in text)


def _balanced_wrap_zh(text: str, max_visual: float) -> str:
    """按中英文视觉宽度均衡折行（最多 2 行），避免把英文词截断。"""
    text = text.strip()
    if _visual_width(text) <= max_visual:
        return text
    total_w = _visual_width(text)
    target = total_w / 2.0

    # 优先在标点或空格处断行，其次在汉字边界断行（绝不劈开英文单词）
    best_idx = -1
    best_score = 1e9
    acc = 0.0
    for i, ch in enumerate(text):
        acc += 1.0 if ord(ch) > 127 else 0.55
        if i < 2 or i >= len(text) - 2:
            continue
        is_punct = ch in "，。：；、？！ "
        next_ch = text[i + 1]
        splits_ascii_word = ch.isascii() and ch.isalnum() and next_ch.isascii() and next_ch.isalnum()
        if splits_ascii_word:
            continue
        dist = abs(acc - target) - (4.0 if is_punct else 0.0)
        if dist < best_score:
            best_score = dist
            best_idx = i + 1

    if best_idx != -1:
        return text[:best_idx].strip() + "\\N" + text[best_idx:].strip()
    return text


def _wrap_zh_title(title: str, max_chars: int = 11) -> str:
    """将顶部大标题均衡折行（最多 2 行），适配 1080px 竖屏安全区。"""
    return _balanced_wrap_zh(title, float(max_chars))


def _wrap_zh_sub(text: str, max_chars: int = 16) -> str:
    return _balanced_wrap_zh(text, float(max_chars))


def _wrap_en_sub(text: str, max_chars: int = 44) -> str:
    lines = textwrap.wrap(text.strip(), width=max_chars)
    return "\\N".join(lines[:2])


def write_bilingual_ass(
    clip_cues: List[TranscriptCue],
    clip: ClipCandidate,
    ass_path: str,
    layout: str,
    sub_mode: str,
) -> None:
    duration = clip.end - clip.start
    is_vertical = layout != "landscape"
    play_x, play_y = (1080, 1920) if is_vertical else (1920, 1080)

    # macOS 上 libass 直接识别 PingFang SC；Linux/Windows 自动回退 Noto Sans CJK / Arial
    zh_font = "PingFang SC"
    en_font = "Helvetica Neue"

    if is_vertical:
        # 竖屏布局坐标：
        # 顶部标题区：y ≈ 260-470（Alignment=8 顶部居中）
        # 中间视频区：16:9 letterbox 位于 y ≈ 640-1248
        # 底部字幕区：中文 y ≈ 1340-1480，英文紧跟下方（Alignment=2 底部居中）
        zh_margin_v = 430 if layout.startswith("letterbox") else 300
        en_margin_v = 335 if layout.startswith("letterbox") else 210
        header = f"""\
[Script Info]
ScriptType: v4.00+
PlayResX: {play_x}
PlayResY: {play_y}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: HookTitle,{zh_font},74,&H00FFFFFF,&H000000FF,&H00121212,&H64000000,-1,0,0,0,100,100,2,0,1,4,2,8,72,72,275,1
Style: SubTag,{zh_font},38,&H0038D0FF,&H000000FF,&H00121212,&H64000000,-1,0,0,0,100,100,1,0,1,3,1,8,72,72,475,1
Style: ZhSub,{zh_font},56,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,4,2,2,64,64,{zh_margin_v},1
Style: EnSub,{en_font},33,&H00D8DDE6,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,64,64,{en_margin_v},1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    else:
        header = f"""\
[Script Info]
ScriptType: v4.00+
PlayResX: {play_x}
PlayResY: {play_y}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: ZhSub,{zh_font},62,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,4,2,2,80,80,105,1
Style: EnSub,{en_font},36,&H00D8DDE6,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,1,2,80,80,45,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""

    lines = [header]

    # 竖屏顶部常驻标题与出处标签
    if is_vertical and clip.hook_title:
        title_txt = _wrap_zh_title(_ass_escape(clip.hook_title))
        lines.append(f"Dialogue: 1,0:00:00.00,{_ass_time(duration)},HookTitle,,0,0,0,,{title_txt}")
        if clip.subtitle_tag:
            tag_txt = _ass_escape(clip.subtitle_tag)
            lines.append(f"Dialogue: 1,0:00:00.00,{_ass_time(duration)},SubTag,,0,0,0,,{tag_txt}")

    for c in clip_cues:
        t0, t1 = _ass_time(c.start), _ass_time(c.end)
        if sub_mode in ("bilingual", "zh") and c.zh:
            zh_txt = _wrap_zh_sub(_ass_escape(c.zh))
            lines.append(f"Dialogue: 0,{t0},{t1},ZhSub,,0,0,0,,{zh_txt}")
        if sub_mode in ("bilingual", "en") and c.text:
            en_txt = _wrap_en_sub(_ass_escape(c.text))
            lines.append(f"Dialogue: 0,{t0},{t1},EnSub,,0,0,0,,{en_txt}")

    with open(ass_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# ============================================================
# Step 6: ffmpeg 竖屏排版 + 音量响度标准化 + 双语字幕烧录
# ============================================================
def _build_filter_complex(layout: str, tmp_ass_path: str) -> str:
    # 转义路径供 libass 使用
    escaped_ass = tmp_ass_path.replace("\\", "\\\\").replace(":", "\\:")

    if layout == "letterbox-blur":
        # 16:9 原画居中（1080x608 放 y=640），背景先缩到 270x480 模糊再放大（视觉一致且提速 10x+）
        return (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=270:480:force_original_aspect_ratio=increase,"
            "crop=270:480,gblur=sigma=10,scale=1080:1920:flags=bilinear,"
            "eq=brightness=-0.22:saturation=0.85[bg_blur];"
            "[fg]scale=1080:-2:flags=lanczos[fg_scaled];"
            "[bg_blur][fg_scaled]overlay=(W-w)/2:640[comp];"
            f"[comp]ass={escaped_ass}[vout]"
        )
    if layout == "letterbox-dark":
        # 极简深炭黑底（#0E1015），渲染速度比高斯模糊快一倍，科技感克制耐看
        return (
            "color=c=0x0E1015:s=1080x1920[bg];"
            "[0:v]scale=1080:-2:flags=lanczos[fg];"
            "[bg][fg]overlay=(W-w)/2:640:shortest=1[comp];"
            f"[comp]ass={escaped_ass}[vout]"
        )
    if layout == "crop-center":
        # 全屏 9:16 居中裁剪（适合单人特写口播）
        return (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            f"crop=1080:1920,ass={escaped_ass}[vout]"
        )
    # landscape: 保持原横屏（适合 B站 / YouTube / X）
    return f"[0:v]scale=1920:-2:flags=lanczos,ass={escaped_ass}[vout]"


def export_clip(
    video_path: str,
    clip: ClipCandidate,
    clip_cues: List[TranscriptCue],
    out_path: str,
    clip_idx: int,
    work_dir: str,
    layout: str,
    sub_mode: str,
    normalize_audio: bool = True,
) -> bool:
    duration = clip.end - clip.start
    ass_path = os.path.join(work_dir, f"clip_{clip_idx+1:02d}.ass")
    write_bilingual_ass(clip_cues, clip, ass_path, layout=layout, sub_mode=sub_mode)

    tmp_ass = f"/tmp/viral_clip_v2_{clip_idx+1:02d}.ass"
    shutil.copy2(ass_path, tmp_ass)
    fc = _build_filter_complex(layout, tmp_ass)

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{clip.start:.3f}",
        "-t", f"{duration:.3f}",
        "-i", video_path,
        "-filter_complex", fc,
        "-map", "[vout]",
        "-map", "0:a?",
        "-c:v", "libx264", "-preset", "fast", "-crf", "21",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
    ]
    if normalize_audio:
        cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    cmd.append(out_path)

    print(
        f"  [渲染 {clip_idx+1}] {_fmt_mmss(clip.start)}→{_fmt_mmss(clip.end)} "
        f"({duration:.0f}s) | {layout} | {clip.hook_title}"
    )
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"    [ffmpeg 失败]\n{r.stderr[-800:]}")
        return False

    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"    → {os.path.basename(out_path)} ({size_mb:.1f} MB)")
    return True


# ============================================================
# Step 7: 输出发布物料（clips_meta.json + 发布文案.md）
# ============================================================
def write_publish_kit(
    output_dir: str,
    media: dict,
    exported: List[dict],
) -> None:
    meta_path = os.path.join(output_dir, "clips_meta.json")
    _save_json(meta_path, {"source": media.get("source"), "title": media.get("title"), "clips": exported})

    md_lines = [
        f"# 切片发布文案 — {media.get('title', '')}",
        "",
        f"- 来源：{media.get('source', '')}",
        f"- 频道：{media.get('uploader', '') or '未知'}",
        f"- 共生成：{len(exported)} 条短视频",
        "",
    ]
    for idx, item in enumerate(exported, 1):
        tags = " ".join(f"#{t}" for t in item.get("hashtags", []))
        md_lines += [
            f"## {idx}. {item['hook_title']}",
            f"- **文件**：`{item['file']}`",
            f"- **时间段**：`{_fmt_mmss(item['start'])} - {_fmt_mmss(item['end'])}`（{item['end'] - item['start']:.0f}s）｜评分：**{item['score']:.1f}**",
            f"- **入选理由**：{item['reason']}",
            f"- **推荐发布标题**：{item.get('social_title') or item['hook_title']}",
            f"- **话题标签**：{tags}",
            "",
        ]
    md_path = os.path.join(output_dir, "发布文案.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines))


# ============================================================
# 主流程
# ============================================================
def main() -> None:
    parser = argparse.ArgumentParser(
        description="英文科技访谈 → 国内爆款短视频自动切片工具 (v2)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("source", nargs="?", help="YouTube 链接或本地视频文件路径（不填则交互输入）")
    parser.add_argument("-o", "--output", default=DEFAULT_OUTPUT_DIR, help="输出目录")
    parser.add_argument("-n", "--num-clips", type=int, default=DEFAULT_MAX_CLIPS, help="输出短视频数量")
    parser.add_argument("--min-dur", type=float, default=DEFAULT_MIN_DUR, help="单条切片最短秒数")
    parser.add_argument("--max-dur", type=float, default=DEFAULT_MAX_DUR, help="单条切片最长秒数")
    parser.add_argument(
        "--layout",
        default=DEFAULT_LAYOUT,
        choices=["letterbox-blur", "letterbox-dark", "crop-center", "landscape"],
        help="画面排版：letterbox-blur（访谈/PPT 推荐）/ letterbox-dark / crop-center / landscape",
    )
    parser.add_argument(
        "--sub-mode",
        default=DEFAULT_SUB_MODE,
        choices=["bilingual", "zh", "en"],
        help="字幕模式：bilingual（中上英下）/ zh（纯中文）/ en（纯英文）",
    )
    parser.add_argument("--srt", help="手动指定本地字幕文件（.vtt / .srt）")
    parser.add_argument(
        "-w", "--whisper-model",
        default=DEFAULT_WHISPER_MODEL,
        choices=["tiny", "base", "small", "medium", "large"],
        help="无 YouTube 字幕时降级使用的 Whisper 模型",
    )
    parser.add_argument("--force-whisper", action="store_true", help="强制使用本地 Whisper 重新转录")
    parser.add_argument("--rescore", action="store_true", help="忽略选段缓存，重新让 AI 挑选高光")
    parser.add_argument("--no-loudnorm", action="store_true", help="关闭音频响度标准化")
    parser.add_argument("--model", default=DEFAULT_LLM_MODEL, help="LLM 模型名")
    parser.add_argument("--api-key", help="API Key（默认读取 .env 中的 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY）")
    args = parser.parse_args()

    os.makedirs(args.output, exist_ok=True)
    work_dir = os.path.join(args.output, "_work")
    os.makedirs(work_dir, exist_ok=True)

    print("\n" + "=" * 56)
    print("  Viral Clip Maker v2 — 英文科技访谈国内切片版")
    print("=" * 56)

    session = _load_json(_session_cache_path(args.output), {})
    source = args.source
    if not source:
        last = session.get("source", "")
        prompt = f"\n请输入 YouTube 链接或本地视频路径（直接回车复用上次: {last}）: " if last else "\n请输入 YouTube 链接或本地视频路径: "
        source = input(prompt).strip() or last
    if not source:
        sys.exit("未输入视频来源，退出。")

    # Step 1: 下载 / 读取视频与字幕
    media = acquire_media(source, work_dir, session, explicit_srt=args.srt)
    _save_json(_session_cache_path(args.output), media)

    # Step 2: 字幕提取
    all_cues = get_transcript(media, args.whisper_model, force_whisper=args.force_whisper)

    # Step 3: LLM 全文高光精选
    ranked = select_highlights(
        cues=all_cues,
        media=media,
        work_dir=work_dir,
        num_clips=args.num_clips,
        min_dur=args.min_dur,
        max_dur=args.max_dur,
        model=args.model,
        api_key=args.api_key,
        force_rescore=args.rescore,
    )

    # Step 4-6: 逐条翻译 + 排版渲染
    top = ranked[: args.num_clips]
    print(f"\n[Step 4-6] 开始翻译并渲染 Top {len(top)} 条短视频（排版: {args.layout} / 字幕: {args.sub_mode}）...")
    exported = []
    for i, clip in enumerate(top):
        clip_cues = get_clip_cues_with_translation(
            all_cues=all_cues,
            clip=clip,
            clip_idx=i,
            work_dir=work_dir,
            sub_mode=args.sub_mode,
            model=args.model,
            api_key=args.api_key,
        )
        slug = _slugify(clip.hook_title)
        fname = f"short_{i+1:02d}_score{clip.score:.1f}_{slug}.mp4"
        out_path = os.path.join(args.output, fname)
        ok = export_clip(
            video_path=media["video_path"],
            clip=clip,
            clip_cues=clip_cues,
            out_path=out_path,
            clip_idx=i,
            work_dir=work_dir,
            layout=args.layout,
            sub_mode=args.sub_mode,
            normalize_audio=not args.no_loudnorm,
        )
        if ok:
            item = asdict(clip)
            item["file"] = fname
            exported.append(item)

    # Step 7: 输出发布文案包
    write_publish_kit(args.output, media, exported)

    print("\n" + "=" * 56)
    print(f"  完成！共输出 {len(exported)}/{len(top)} 条短视频 + 发布文案.md")
    print(f"  目录: {os.path.abspath(args.output)}")
    print("=" * 56)


if __name__ == "__main__":
    main()
