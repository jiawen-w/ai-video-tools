# -*- coding: utf-8 -*-
"""
book_video.py —— 读书动画讲解视频生成工具（B站 5~8 分钟）

输入一本书名（如"思考，快与慢"），自动生成带旁白和字幕的三幕式动画讲书视频。
只讲透书中最值得可视化的「一个核心概念」，不做全书摘要。

Pipeline:
    书名 → ⓪ LLM 策划（选概念/三幕结构/金句/互动问题）
         → ① 按幕生成分镜脚本（每幕一次 LLM 调用，质量稳）
         → ② Edge-TTS 旁白（沉稳男声，免费）
         → ③ Manim 渲染（正片场景走 LLM；片头/章节卡/金句卡/片尾走确定性模板）
         → ④ 字幕对齐(SRT) → ⑤ ffmpeg 合成 1080p 16:9
         → ⑥ B站封面图(1146×717) + 标题/简介(带章节时间轴)/tags 文案

用法:
    .venv/bin/python book_video.py "思考，快与慢"
    .venv/bin/python book_video.py "反脆弱" --angle "杠铃策略" --minutes 6 --quality b
    .venv/bin/python book_video.py                      # 交互模式

依赖与 concept_video.py 相同（anthropic / edge-tts / manim / ffmpeg / PIL）。
输出: ~/Downloads/book_video/<书名>_<时间戳>/
"""

import argparse
import asyncio
import glob
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

# 复用 concept_video 里已验证过的工具函数与 Manim 提示词（不改动原文件）
from concept_video import (
    ai_call, extract_json, extract_code, check_code_safety,
    ffprobe_duration, run_ffmpeg, log, wrap_cn, step4_build_srt,
    MANIM_PROMPT, MANIM_FIX_PROMPT, FALLBACK_SCENE_TPL,
)

# 讲书视频构图更挑剔（横屏画面还要塞进竖版上半区），在原规则上再叠一层硬约束，
# 专治"字压图形 / 图形出边框"。不含 {} 占位符，所以追加后仍可正常 .format()。
BOOK_LAYOUT_RULES = """

【讲书视频额外构图铁律——专治字压图、图出框，逐条照做】
A. 安全区再收紧：所有可见元素必须完全落在 x ∈ [-6.2, 6.2]、y ∈ [-2.3, 3.1] 内
   （底部 y < -2.4 是字幕带，任何元素含其最低点都不许进入）。每建好一个较大的图形或文字组，
   立刻自检：width > 12 就 .scale_to_fit_width(11.5)，height > 5.2 就 .scale_to_fit_height(5.0)，
   再 .move_to 到画面中上部，绝不让任何部分出界。
B. 文字绝不压图形：给图形配的标签一律 .next_to(目标, 方向, buff=0.4) 放在图形外侧，
   严禁用 .move_to / .shift 把文字搬到图形所在的坐标上。任意两个元素的外接框都不许相交。
C. 带框文字只许这样：先建 Text，再 SurroundingRectangle(text, corner_radius=0.12, buff=0.28) 让框贴字。
   严禁先画固定大小的 Rectangle/RoundedRectangle 再塞 Text（字必出框）。
   非要把字放进已有形状内部时，先 text.scale_to_fit_width(形状.width * 0.62) 再居中。
D. 长文字必折行：超过 11 个汉字的句子，建 Text 时就用换行符折成 2~3 行，或建好后 .scale_to_fit_width(11)，
   禁止一行长文字顶到画面两边。
E. 切换内容先清场：每讲一个新要点，先 self.play(FadeOut(上一组全部元素)) 再画新的，
   保证同一时刻屏上只有一组内容，杜绝新旧元素叠在一起。
F. 分区构图：标题 .to_edge(UP, buff=0.5)；主图形居中略偏上；配套文字在主图形下方但不低于 y=-2.2。
"""
BOOK_MANIM_PROMPT = MANIM_PROMPT + BOOK_LAYOUT_RULES

# ============================================================
# 1. 配置常量
# ============================================================

OUTPUT_ROOT = Path.home() / "Downloads" / "book_video"

# 片尾关注引导显示的频道名。改成你自己的：在 config_local.py 里写 CHANNEL_NAME = "你的频道"
CHANNEL_NAME = "你的频道名"
try:
    from config_local import CHANNEL_NAME  # noqa: F811
except ImportError:
    pass

BGM_DIR = OUTPUT_ROOT / "bgm"      # 本地曲库：不指定 --bgm 时每条视频从这里随机选一首
BGM_LIBRARY = {                    # Kevin MacLeod (incompetech.com)，CC BY 4.0：可商用，需署名
    "Wholesome": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Wholesome.mp3",
    "Deliberate Thought": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Deliberate%20Thought.mp3",
    "Thinking Music": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Thinking%20Music.mp3",
    "Dreams Become Real": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Dreams%20Become%20Real.mp3",
    "Carefree": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Carefree.mp3",
    "Meditation Impromptu 02": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Meditation%20Impromptu%2002.mp3",
}

TTS_VOICE = "zh-CN-YunjianNeural"  # 沉稳男声，讲书比讲算法更需要"娓娓道来"
TTS_RATE  = "+5%"                  # 比 concept_video 略慢，留出回味感
CHARS_PER_SEC = 5.4                # +5% 语速实测（字/秒），用于估算字数预算

VIDEO_W, VIDEO_H = 1920, 1080      # B站主战场：1080p 横版
SCENE_GAP = 0.7                    # 场景间留白比短视频稍长
MAX_CODE_RETRY = 3

BG_COLOR = "#0e1520"
CN_FONT  = "PingFang SC"

# 渲染质量: 参数 → (manim flags, 输出子目录)。b = 1080p30，B站最优性价比
QUALITY = {
    "l": (["-ql"], "480p15"),
    "m": (["-qm"], "720p30"),
    "b": (["-r", "1920,1080", "--fps", "30"], "1080p30"),
    "h": (["-qh"], "1080p60"),
}

# 三幕的旁白字数占比：第二幕"是什么"是动画主战场，给最大篇幅
ACT_WEIGHTS = (0.30, 0.45, 0.25)
ACT_LABELS = ("第一幕 · 为什么", "第二幕 · 是什么", "第三幕 · 怎么用")

# ============================================================
# 2. Prompt 模板
# ============================================================

PLAN_PROMPT = """你是一位顶级读书博主的内容策划（选题眼光像樊登，可视化思维像 3Blue1Brown）。
请为书籍《{book}》策划一支约 {minutes} 分钟的动画讲书视频。
{angle_line}
策划铁律：
1. 严禁做全书摘要！全片只讲透这本书里「最值得用动画可视化的一个核心概念/思维模型」，宁深勿广。
   选概念的标准：反直觉、能画出来（有过程/对比/结构）、和普通人的生活强相关。
2. 三幕结构：
   - 第一幕「为什么」：观众熟悉的痛点场景切入，说明这个概念为什么反直觉/重要；
   - 第二幕「是什么」：核心机制拆解，这是全片重头，要点要能转成动画过程；
   - 第三幕「怎么用」：1~2 个可立即执行的应用方法 + 一个常见误用。
3. 每幕给出 outline（3~5 个要点）和 examples（书中的故事/实验/数据，注明出处章节可虚略）。
4. golden_quote：书中能代表这个概念的金句原文，30 字以内，必须像是书里真实写过的话。
5. interact_question：片尾互动问题，观众能在评论区用一句话回答。
6. spoken_hook：片头口播开场白，25~40 字，会被配音在视频第 0 秒念出来。
   第一句必须在 3 秒内抛出最戳人的反常识/痛点（黄金三秒），像爆款短视频的开头。
   要求：口语、有冲击力、能勾出"凭什么"的好奇；不要和 hook 大字逐字重复，而是把它展开成完整的一两句话；
   严禁"大家好""今天我们来聊"这类自我介绍式开场。

只输出 JSON，不要任何其他文字：
{{
  "book": "{book}",
  "author": "作者名",
  "concept": "本片要讲透的核心概念（10字内）",
  "title": "视频内部标题（12字内）",
  "hook": "片头悬念大字（8~14字，反常识式，如：努力越多死得越快）",
  "spoken_hook": "片头口播开场白（25~40字，第0秒就抓住人）",
  "golden_quote": "书中金句原文",
  "interact_question": "片尾互动问题",
  "acts": [
    {{"name": "本幕小标题（6字内）", "outline": ["要点1", "要点2"], "examples": ["书中例子描述"]}},
    {{"name": "...", "outline": [], "examples": []}},
    {{"name": "...", "outline": [], "examples": []}}
  ]
}}"""

ACT_SCRIPT_PROMPT = """你是一位极擅长讲书的视频编导（风格类似 3Blue1Brown / 罗翔讲故事的节奏）。
这是《{book}》（{author}）讲书视频的第 {act_no}/3 幕「{act_name}」，全片只讲一个核心概念：{concept}。

本幕要点：{outline}
书中可用的例子：{examples}
{prev_line}
硬性要求：
1. 本幕拆成 {n_scenes} 个场景，每个场景旁白 70~90 个汉字（约 13~17 秒语音），少于 70 字不合格。
2. 旁白用讲故事、打比方的方式，口语化；提到书名用《{book}》，提到作者用"{author}"。
   禁止"本书认为""综上所述"这类书面腔，要像跟朋友聊天。
3. {opening_rule}
4. {closing_rule}
5. 本幕旁白总字数约 {act_chars} 字。
6. 每个场景给 visual_plan：具体描述画面画什么、怎么动
   （元素限定：坐标轴曲线、移动的小球/点、箭头、几何图形、简笔小人、文字标注、分屏对比、
    天平/杠杆/漏斗等 2D 扁平示意——之后用 Manim 渲染，描述必须具体可画）。

只输出 JSON：
{{
  "scenes": [
    {{"name": "场景小标题", "narration": "旁白……", "visual_plan": "先画…然后…最后…"}}
  ]
}}"""

BILI_COPY_PROMPT = """你是 B 站知识区爆款标题专家。我做了一支动画讲书视频，请写发布文案。

书籍：《{book}》（{author}）
核心概念：{concept}
片头钩子：{hook}
内容简述：{summary}

要求：
1. title：B站标题，≤25 字，必须含《{book}》，用"悬念/反常识/数字"句式，
   参考爆款风格："为什么越努力越焦虑？《XX》早就讲透了"。
2. desc：简介开头 2~3 句（80字内），口语化点出视频解决什么问题，结尾带互动引导。
3. tags：8~10 个标签词（不带#），混合：书名、作者、概念词、"读书""书单""知识区"等区站词。

只输出 JSON：{{"title": "...", "desc": "...", "tags": ["...", "..."]}}"""

# ---- 确定性模板（不走 LLM，保证能渲染）----

# 片头卡：钩子大字「砸」进画面 + 蓝线扫过 + 书名，配 spoken_hook 口播（黄金三秒）
INTRO_TPL = '''from manim import *

class Scene{sid:02d}(Scene):
    def construct(self):
        self.camera.background_color = "{bg}"
        hook = Text({hook!r}, font="{font}", font_size=80, color="#FFD166", weight=BOLD)
        hook.scale_to_fit_width(min(hook.width, 12.5))
        hook.move_to(UP * 0.55)
        line = Line(LEFT * 3.2, RIGHT * 3.2, color="#4EA8DE", stroke_width=5)
        line.next_to(hook, DOWN, buff=0.5)
        book = Text({book!r}, font="{font}", font_size=34, color=WHITE)
        book.next_to(line, DOWN, buff=0.45)
        tag = Text("一本书 · 讲透一个概念", font="{font}", font_size=24, color="#8a97a3")
        tag.next_to(book, DOWN, buff=0.3)
        self.play(FadeIn(hook, scale=1.25), run_time=0.4)          # 0.4s 砸字，配音同步开口
        self.play(Create(line), run_time=0.4)
        self.play(FadeIn(book, shift=UP * 0.15), FadeIn(tag), run_time=0.5)
        self.wait(0.6)                                              # 之后末帧冻结，撑满口播时长
'''

# 章节卡：第X幕 + 幕名
CHAPTER_TPL = '''from manim import *

class Scene{sid:02d}(Scene):
    def construct(self):
        self.camera.background_color = "{bg}"
        label = Text({label!r}, font="{font}", font_size=32, color="#4EA8DE")
        name = Text({name!r}, font="{font}", font_size=58, color="#FFD166", weight=BOLD)
        name.scale_to_fit_width(min(name.width, 11))
        group = VGroup(label, name).arrange(DOWN, buff=0.5).move_to(ORIGIN)
        line = Line(LEFT * 2.2, RIGHT * 2.2, color=WHITE, stroke_width=2)
        line.next_to(group, DOWN, buff=0.55)
        self.play(FadeIn(label), run_time=0.35)
        self.play(FadeIn(name, shift=UP * 0.2), run_time=0.45)
        self.play(Create(line), run_time=0.4)
        self.wait(0.75)
        self.play(FadeOut(group), FadeOut(line), run_time=0.25)
'''

# 金句卡：书中原文金句，配 TTS 朗读
QUOTE_TPL = '''from manim import *

class Scene{sid:02d}(Scene):
    def construct(self):
        self.camera.background_color = "{bg}"
        mark = Text("“", font="{font}", font_size=130, color="#FFD166")
        mark.move_to(UP * 2.6 + LEFT * 5)
        quote = Text({quote!r}, font="{font}", font_size=42, line_spacing=1.5, color=WHITE)
        quote.scale_to_fit_width(min(quote.width, 11))
        quote.move_to(UP * 0.4)
        src = Text({src!r}, font="{font}", font_size=27, color="#4EA8DE")
        src.next_to(quote, DOWN, buff=0.75)
        self.play(FadeIn(mark), run_time=0.5)
        self.play(Write(quote), run_time=2.2)
        self.play(FadeIn(src), run_time=0.5)
        self.wait({wait:.2f})
'''

# 片尾卡：互动问题 + 关注引导
ENDING_TPL = '''from manim import *

class Scene{sid:02d}(Scene):
    def construct(self):
        self.camera.background_color = "{bg}"
        q = Text({question!r}, font="{font}", font_size=40, color=WHITE, line_spacing=1.3)
        q.scale_to_fit_width(min(q.width, 12))
        hint = Text("评论区告诉我 · 下一本由你定", font="{font}", font_size=28, color="#FFD166")
        follow = Text("关注「{channel}」· 每两周讲透一本书", font="{font}", font_size=26, color="#4EA8DE")
        group = VGroup(q, hint, follow).arrange(DOWN, buff=0.6).move_to(ORIGIN)
        self.play(FadeIn(q, shift=UP * 0.2), run_time=0.5)
        self.play(FadeIn(hint), run_time=0.4)
        self.play(FadeIn(follow), run_time=0.4)
        self.wait(1.7)
'''

# ============================================================
# 3. 步骤函数
# ============================================================

def step0_plan(book: str, angle: str, minutes: float) -> dict:
    """⓪ 策划：选准一个核心概念 + 三幕结构 + 金句 + 互动问题。"""
    log(f"⓪ 策划《{book}》（目标 {minutes:g} 分钟{'，切入角度：' + angle if angle else ''}）…")
    angle_line = f"本期指定切入角度：{angle}，核心概念必须围绕它选。" if angle else ""
    prompt = PLAN_PROMPT.format(book=book, minutes=minutes, angle_line=angle_line)
    for attempt in range(3):
        try:
            plan = extract_json(ai_call(prompt))
            assert len(plan.get("acts", [])) == 3, "acts 必须是 3 幕"
            for key in ("concept", "hook", "spoken_hook", "golden_quote",
                        "interact_question", "author"):
                assert plan.get(key), f"缺 {key}"
            log(f"   策划完成：概念「{plan['concept']}」，钩子「{plan['hook']}」")
            return plan
        except Exception as e:
            log(f"   策划 JSON 解析失败（第 {attempt + 1} 次）：{e}")
    raise RuntimeError("策划连续失败，请检查网络/API")


def step1_act_scripts(plan: dict, minutes: float) -> list:
    """① 按幕生成分镜脚本（每幕一次调用），返回拍平的正片场景列表。"""
    budget = int(minutes * 60 * CHARS_PER_SEC)
    scenes, prev_tail = [], ""
    for i, act in enumerate(plan["acts"], 1):
        act_chars = int(budget * ACT_WEIGHTS[i - 1])
        n_scenes = max(4, min(9, round(act_chars / 80)))
        log(f"① 第 {i}/3 幕「{act['name']}」生成 {n_scenes} 个场景（约 {act_chars} 字）…")
        opening_rule = (
            f"片头已经用一句钩子口播开场了：「{plan['spoken_hook']}」。"
            "本幕第一个场景顺着这句钩子往下讲，把它展开成一个观众熟悉的具体痛点场景，"
            "不要重复钩子原话，也严禁“大家好”“今天我们来讲”这类自我介绍。"
            if i == 1 else
            "本幕第一个场景要自然承接上一幕结尾，不要重新自我介绍。")
        closing_rule = (
            f"本幕最后一个场景必须以这个互动问题收尾：{plan['interact_question']}"
            if i == 3 else
            "本幕最后一个场景结尾要留一个小悬念，引出下一幕。")
        prev_line = f"上一幕结尾的旁白（用于衔接）：…{prev_tail}" if prev_tail else ""
        prompt = ACT_SCRIPT_PROMPT.format(
            book=plan["book"], author=plan["author"], act_no=i, act_name=act["name"],
            concept=plan["concept"], outline="；".join(act.get("outline", [])),
            examples="；".join(act.get("examples", [])) or "可自行从书中选取",
            prev_line=prev_line, n_scenes=n_scenes, act_chars=act_chars,
            opening_rule=opening_rule, closing_rule=closing_rule)
        feedback = ""
        for attempt in range(3):
            try:
                data = extract_json(ai_call(prompt + feedback))
                act_scenes = data["scenes"]
                assert act_scenes, "scenes 为空"
                for sc in act_scenes:
                    assert sc.get("narration"), "场景缺 narration"
                    sc.setdefault("name", act["name"])
                    sc.setdefault("visual_plan", sc["narration"])
                    sc["act"] = i
                total = sum(len(s["narration"]) for s in act_scenes)
                if total < act_chars * 0.7 and attempt < 2:
                    feedback = (f"\n\n上一版旁白总共只有 {total} 字，远低于 {act_chars} 字要求。"
                                f"请把每个场景旁白扩充到 75~90 字再输出。")
                    log(f"   本幕旁白仅 {total} 字（目标 {act_chars}），要求扩写重试…")
                    continue
                prev_tail = act_scenes[-1]["narration"][-40:]
                scenes.extend(act_scenes)
                log(f"   第 {i} 幕完成：{len(act_scenes)} 个场景，{total} 字")
                break
            except Exception as e:
                log(f"   第 {i} 幕脚本失败（第 {attempt + 1} 次）：{e}")
        else:
            raise RuntimeError(f"第 {i} 幕脚本连续失败")
    return scenes


def build_timeline(plan: dict, content_scenes: list) -> list:
    """把正片场景 + 各种卡片按播放顺序组装，统一编号。

    顺序：片头卡(口播钩子) → 第一幕场景... → [章节卡 → 本幕场景...]×2
          （金句卡插在第二幕末尾）→ 片尾卡。
    黄金三秒：片头卡带 spoken_hook 口播、第一幕不插静音章节卡，确保第 0 秒就有声音。
    kind: intro/chapter/quote/ending 走确定性模板，scene 走 LLM。"""
    # 片头卡现在带口播钩子，时长由配音驱动（不再是静音固定卡）
    items = [{"kind": "intro", "name": "片头", "narration": plan["spoken_hook"]}]
    for i in (1, 2, 3):
        if i != 1:  # 第一幕承接片头口播，直接进正片，不插静音章节卡（保住黄金三秒）
            items.append({"kind": "chapter", "name": plan["acts"][i - 1]["name"],
                          "narration": "", "fixed_dur": 2.3, "act": i})
        items.extend(sc | {"kind": "scene"} for sc in content_scenes if sc["act"] == i)
        if i == 2:
            items.append({
                "kind": "quote", "name": "金句",
                "narration": f"书里有句话，我印象很深：{plan['golden_quote']}"})
    items.append({"kind": "ending", "name": "片尾", "narration": "",
                  "fixed_dur": 3.6})
    for idx, it in enumerate(items):
        it["id"] = idx
    return items


async def _tts_async(text: str, mp3_path: Path) -> list:
    """Edge-TTS（讲书声线），返回词级时间戳。"""
    import edge_tts
    comm = edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE,
                                boundary="WordBoundary")
    boundaries = []
    with open(mp3_path, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                boundaries.append((start, start + chunk["duration"] / 1e7, chunk["text"]))
    return boundaries


def step2_tts(items: list, audio_dir: Path):
    """② 有旁白的条目逐个合成；无旁白卡片只占时间轴。"""
    log("② Edge-TTS 合成旁白…")
    for it in items:
        if not it["narration"]:
            it.update(audio=None, words=[], audio_dur=0.0,
                      video_dur=it["fixed_dur"])
            continue
        mp3 = audio_dir / f"scene{it['id']:02d}.mp3"
        for attempt in range(3):
            try:
                it["words"] = asyncio.run(_tts_async(it["narration"], mp3))
                break
            except Exception as e:
                log(f"   场景{it['id']} TTS 失败（第 {attempt + 1} 次）：{e}")
                time.sleep(2)
        else:
            raise RuntimeError(f"场景{it['id']} TTS 连续失败")
        it["audio"] = str(mp3)
        it["audio_dur"] = ffprobe_duration(mp3)
        it["video_dur"] = it["audio_dur"] + SCENE_GAP
    total = sum(it["video_dur"] for it in items)
    log(f"   旁白合成完毕，预计成片 {int(total // 60)}:{int(total % 60):02d}")


def _render_manim(code: str, sid: int, work_dir: Path, quality: str) -> Path:
    """写盘并调 manim CLI 渲染（支持自定义分辨率档位）。"""
    q_flags, q_dir = QUALITY[quality]
    py_file = work_dir / f"scene{sid:02d}.py"
    py_file.write_text(code, encoding="utf-8")
    media_dir = work_dir / "media"
    cmd = [sys.executable, "-m", "manim", "render", *q_flags, "--disable_caching",
           "--media_dir", str(media_dir), "-o", f"scene{sid:02d}.mp4",
           str(py_file), f"Scene{sid:02d}"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=420)
    except subprocess.TimeoutExpired:
        raise RuntimeError("渲染超时(420s)：动画太重了。请减少元素数量、缩短 updater/"
                           "ValueTracker 动画时长，避免每帧重建大量对象。")
    pattern = str(media_dir / "videos" / f"scene{sid:02d}" / q_dir / f"scene{sid:02d}.mp4")
    hits = glob.glob(pattern)
    if res.returncode != 0 or not hits:
        raise RuntimeError((res.stderr or res.stdout)[-3000:])
    return Path(hits[0])


def step3_render(items: list, plan: dict, work_dir: Path, quality: str):
    """③ 渲染全部条目：卡片走模板，正片场景走 LLM（失败重试→兜底）。"""
    n_llm = sum(1 for it in items if it["kind"] == "scene")
    done_llm = 0
    for it in items:
        sid, dur = it["id"], it["video_dur"]
        if it["kind"] == "intro":
            code = INTRO_TPL.format(sid=sid, bg=BG_COLOR, font=CN_FONT,
                                    hook=plan["hook"], book=f"《{plan['book']}》")
        elif it["kind"] == "chapter":
            code = CHAPTER_TPL.format(sid=sid, bg=BG_COLOR, font=CN_FONT,
                                      label=ACT_LABELS[it["act"] - 1], name=it["name"])
        elif it["kind"] == "quote":
            code = QUOTE_TPL.format(sid=sid, bg=BG_COLOR, font=CN_FONT,
                                    quote=wrap_cn(plan["golden_quote"], 12),
                                    src=f"——《{plan['book']}》",
                                    wait=max(dur - 3.7, 0.5))
        elif it["kind"] == "ending":
            code = ENDING_TPL.format(sid=sid, bg=BG_COLOR, font=CN_FONT,
                                     question=plan["interact_question"],
                                     channel=CHANNEL_NAME)
        else:
            done_llm += 1
            log(f"③ 场景{sid}《{it['name']}》生成动画 {done_llm}/{n_llm}（目标 {dur:.1f}s）…")
            it["scene_mp4"] = str(_render_llm_scene(it, plan, n_llm, work_dir, quality))
            continue
        log(f"③ 渲染{it['name']}卡（场景{sid}）…")
        it["scene_mp4"] = str(_render_manim(code, sid, work_dir, quality))


def _render_llm_scene(it: dict, plan: dict, total: int, work_dir: Path,
                      quality: str) -> Path:
    """正片场景：LLM 生成 Manim 代码 → 渲染；报错回喂修复；多次失败用兜底卡。"""
    sid, dur = it["id"], it["video_dur"]
    code, last_err = "", ""
    for attempt in range(1, MAX_CODE_RETRY + 1):
        try:
            if attempt == 1:
                reply = ai_call(BOOK_MANIM_PROMPT.format(
                    title=plan.get("title", plan["book"]),
                    concept=f"《{plan['book']}》·{plan['concept']}",
                    sid=sid, total=total, name=it["name"],
                    narration=it["narration"], visual_plan=it["visual_plan"],
                    duration=dur, font=CN_FONT, bg=BG_COLOR))
            else:
                reply = ai_call(MANIM_FIX_PROMPT.format(
                    error=last_err[-1500:], code=code, sid=sid,
                    duration=dur, font=CN_FONT))
            code = extract_code(reply)
            check_code_safety(code)
            mp4 = _render_manim(code, sid, work_dir, quality)
            log(f"   场景{sid} 渲染成功（第 {attempt} 次尝试）")
            return mp4
        except Exception as e:
            last_err = str(e)
            log(f"   场景{sid} 第 {attempt} 次失败：{last_err.splitlines()[-1][:150]}")
    log(f"   场景{sid} 改用兜底文字卡片")
    fallback = FALLBACK_SCENE_TPL.format(
        sid=sid, bg=BG_COLOR, font=CN_FONT, name=it["name"],
        wrapped=wrap_cn(it["narration"]), wait=max(dur - 2.0, 0.5))
    return _render_manim(fallback, sid, work_dir, quality)


def ensure_bgm_library() -> list:
    """曲库为空时自动从 incompetech 下载（CC BY 4.0），返回可用曲目列表。"""
    BGM_DIR.mkdir(parents=True, exist_ok=True)
    tracks = sorted(BGM_DIR.glob("*.mp3"))
    if tracks:
        return tracks
    log("   本地曲库为空，自动下载 BGM（Kevin MacLeod，CC BY 4.0）…")
    import urllib.request
    for name, url in BGM_LIBRARY.items():
        dst = BGM_DIR / f"{name}.mp3"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            dst.write_bytes(urllib.request.urlopen(req, timeout=60).read())
            log(f"   ↓ {name}")
        except Exception as e:
            log(f"   ↓ {name} 下载失败：{e}")
    return sorted(BGM_DIR.glob("*.mp3"))


def pick_bgm(bgm_arg: str):
    """解析 BGM 参数：none=不配乐；mp3 路径=指定；空=曲库随机。返回 (路径|None, 署名)。"""
    if bgm_arg and bgm_arg.lower() == "none":
        return None, ""
    if bgm_arg:
        return bgm_arg, ""
    tracks = ensure_bgm_library()
    if not tracks:
        log("   ⚠️ 曲库不可用，本片不配 BGM")
        return None, ""
    t = random.choice(tracks)
    log(f"   随机配乐：{t.stem}")
    return str(t), f"{t.stem} — Kevin MacLeod (incompetech.com)，CC BY 4.0"


def step5_compose(items: list, srt_path: Path, build_dir: Path, out_mp4: Path,
                  bgm: str = None, vertical: bool = False):
    """⑤ 音画对齐 → concat →（可选BGM）→ 烧字幕成片（16:9 必出，9:16 可选）。"""
    log("⑤ 合成视频…")
    parts = []
    for it in items:
        part = build_dir / f"part{it['id']:02d}.mp4"
        dur = it["video_dur"]
        if it["audio"]:
            audio_in = ["-i", it["audio"]]
        else:
            audio_in = ["-f", "lavfi", "-t", f"{dur:.3f}",
                        "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
        run_ffmpeg([
            "-i", it["scene_mp4"], *audio_in,
            "-vf", (f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
                    f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2:color={BG_COLOR},"
                    f"tpad=stop_mode=clone:stop_duration=10,fps=30"),
            "-af", "apad", "-t", f"{dur:.3f}",
            "-c:v", "libx264", "-preset", "fast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "44100", "-ac", "2",
            str(part)], f"场景{it['id']}音画对齐")
        parts.append(part)
    log(f"   {len(parts)} 个场景音画对齐完成")

    concat_list = build_dir / "concat.txt"
    concat_list.write_text(
        "".join(f"file '{p.resolve()}'\n" for p in parts), encoding="utf-8")
    merged = build_dir / "merged.mp4"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c", "copy", str(merged)], "拼接")

    if bgm and Path(bgm).exists():
        merged_bgm = build_dir / "merged_bgm.mp4"
        # 旁白作侧链触发压缩（ducking）：说话时音乐自动压低，停顿时再缓缓浮起，永不盖人声
        run_ffmpeg(["-i", str(merged), "-stream_loop", "-1", "-i", bgm,
                    "-filter_complex",
                    ("[0:a]asplit=2[voice][sc];"
                     "[1:a]volume=0.30,afade=t=in:d=2[bg];"
                     "[bg][sc]sidechaincompress=threshold=0.04:ratio=10:attack=80:release=600[duck];"
                     "[voice][duck]amix=inputs=2:duration=first:dropout_transition=0[a]"),
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy",
                    "-c:a", "aac", "-ar", "44100", str(merged_bgm)], "混入BGM(人声闪避)")
        merged = merged_bgm
        log("   已混入背景音乐（人声闪避模式）")

    srt_escaped = str(srt_path.resolve()).replace("'", r"\'").replace(":", r"\:")
    base_style = ("PrimaryColour=&HFFFFFF,OutlineColour=&H80000000,"
                  "BorderStyle=1,Outline=1,Shadow=0")

    # 16:9 B站主版本：画面缩到上方 1632x918，底部 162px 字幕专属带
    style = f"FontName={CN_FONT},FontSize=13,MarginV=10,{base_style}"
    run_ffmpeg(["-i", str(merged),
                "-vf", (f"scale=1632:918,pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:0:color={BG_COLOR},"
                        f"subtitles='{srt_escaped}':force_style='{style}'"),
                "-c:v", "libx264", "-preset", "fast", "-crf", "19",
                "-c:a", "copy", str(out_mp4)], "烧录字幕(16:9)")
    log(f"   16:9 B站版 → {out_mp4}")

    if vertical:  # 竖版同时出 3:4（小红书）和 9:16（抖音/视频号）
        # 3:4 竖版（1080x1440）：16:9 画面置于上部，字幕落在画面正下方的留白区
        out_34 = out_mp4.with_name(out_mp4.stem + "_3x4.mp4")
        style34 = f"FontName={CN_FONT},FontSize=11,MarginV=55,{base_style}"
        run_ffmpeg(["-i", str(merged),
                    "-vf", (f"scale=1080:-2,pad=1080:1440:0:300:color={BG_COLOR},"
                            f"subtitles='{srt_escaped}':force_style='{style34}'"),
                    "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                    "-c:a", "copy", str(out_34)], "烧录字幕(3:4)")
        log(f"   3:4 竖版 → {out_34}")

        # 9:16 竖版（1080x1920）：画面中上部，手机端大字幕
        out_916 = out_mp4.with_name(out_mp4.stem + "_9x16.mp4")
        style916 = f"FontName={CN_FONT},FontSize=10,MarginV=42,{base_style}"
        run_ffmpeg(["-i", str(merged),
                    "-vf", (f"scale=1080:-2,pad=1080:1920:0:420:color={BG_COLOR},"
                            f"subtitles='{srt_escaped}':force_style='{style916}'"),
                    "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                    "-c:a", "copy", str(out_916)], "烧录字幕(9:16)")
        log(f"   9:16 竖版 → {out_916}")


def make_cover(plan: dict, out_path: Path, W: int, H: int) -> Path:
    """⑥ 封面：钩子大字 + 书名概念 + 栏目条，PIL 直接画。W×H 任意画幅（横/竖通用）。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (W, H), BG_COLOR)
    draw = ImageDraw.Draw(img)

    def load_font(size, bold=False):
        for path, idx in [("/System/Library/Fonts/PingFang.ttc", 1 if bold else 2),
                          ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0)]:
            try:
                return ImageFont.truetype(path, size, index=idx)
            except Exception:
                continue
        return ImageFont.load_default(size)

    hook = plan["hook"]
    per_line = 5 if len(hook) <= 10 else 7
    lines = [hook[i:i + per_line] for i in range(0, len(hook), per_line)]
    font_size = min(190, int(W * 0.88 / per_line))
    f_hook = load_font(font_size, bold=True)
    line_h = int(font_size * 1.22)
    y = (H - line_h * len(lines)) // 2 - int(H * 0.07)   # 略偏上，给副标题留位（按画幅自适应）
    for ln in lines:
        w = draw.textlength(ln, font=f_hook)
        draw.text(((W - w) / 2, y), ln, font=f_hook, fill="#FFD166")
        y += line_h

    sub_size = max(34, int(W * 0.046))
    sub = f"《{plan['book']}》动画讲透「{plan['concept']}」"
    f_sub = load_font(sub_size)
    while draw.textlength(sub, font=f_sub) > W * 0.9 and sub_size > 24:  # 过长就缩，不顶边
        sub_size -= 4
        f_sub = load_font(sub_size)
    w = draw.textlength(sub, font=f_sub)
    sub_y = y + int(H * 0.025)
    draw.text(((W - w) / 2, sub_y), sub, font=f_sub, fill="#FFFFFF")
    bar_w = min(int(W * 0.32), 360)
    bar_y = sub_y + sub_size + 30
    draw.rounded_rectangle([(W - bar_w) / 2, bar_y, (W + bar_w) / 2, bar_y + 11],
                           radius=6, fill="#4EA8DE")
    img.save(out_path, "JPEG", quality=92)
    log(f"   封面 → {out_path.name}（{W}×{H}）")
    return out_path


def make_bili_copy(plan: dict, items: list, out_path: Path):
    """⑥ B站标题/简介/tags；简介自动附章节时间轴（B站识别为进度条分段）。"""
    summary = "".join(it["narration"] for it in items if it["kind"] == "scene")[:500]
    try:
        copy = extract_json(ai_call(BILI_COPY_PROMPT.format(
            book=plan["book"], author=plan["author"], concept=plan["concept"],
            hook=plan["hook"], summary=summary)))
        assert copy.get("title") and copy.get("desc")
    except Exception as e:
        log(f"   B站文案生成失败，用兜底：{e}")
        copy = {"title": f"{plan['hook']}？《{plan['book']}》早就讲透了",
                "desc": f"用动画讲透《{plan['book']}》里最重要的概念：{plan['concept']}。",
                "tags": [plan["book"], plan["author"], plan["concept"],
                         "读书", "书单", "知识区"]}

    # 章节时间轴：mm:ss 必须从 00:00 开始才会被 B 站识别
    stamps, t = [("00:00", "开场")], 0.0
    for it in items:
        if it["kind"] == "chapter":
            stamps.append((f"{int(t // 60):02d}:{int(t % 60):02d}",
                           ACT_LABELS[it["act"] - 1].split(" · ")[1] + " " + it["name"]))
        elif it["kind"] == "quote":
            stamps.append((f"{int(t // 60):02d}:{int(t % 60):02d}", "书中金句"))
        t += it["video_dur"]
    timeline = "\n".join(f"{ts} {name}" for ts, name in stamps)

    credit = f"BGM：{plan['bgm_credit']}\n" if plan.get("bgm_credit") else ""
    text = (f"【标题】\n{copy['title'][:25]}\n\n"
            f"【简介】\n{copy['desc']}\n\n{timeline}\n\n"
            f"本期书目：《{plan['book']}》（{plan['author']}）\n"
            f"互动：{plan['interact_question']}\n{credit}\n"
            f"【标签】\n{'，'.join(copy.get('tags', [])[:10])}\n")
    out_path.write_text(text, encoding="utf-8")
    log(f"   B站文案 → {out_path.name}")

# ============================================================
# 4. 主流程
# ============================================================

def run(book: str, angle: str = "", minutes: float = 6.0, quality: str = "b",
        bgm: str = "", vertical: bool = False) -> Path:
    safe_name = re.sub(r"[^\w一-鿿-]+", "_", book)[:30]
    out_dir = OUTPUT_ROOT / f"{safe_name}_{time.strftime('%m%d_%H%M%S')}"
    audio_dir, work_dir, build_dir = out_dir / "audio", out_dir / "scenes", out_dir / "build"
    for d in (audio_dir, work_dir, build_dir):
        d.mkdir(parents=True, exist_ok=True)
    log(f"输出目录：{out_dir}")

    bgm_path, bgm_credit = pick_bgm(bgm or "")
    plan = step0_plan(book, angle, minutes)
    plan["bgm_credit"] = bgm_credit
    content_scenes = step1_act_scripts(plan, minutes)
    items = build_timeline(plan, content_scenes)
    plan["scenes"] = [{k: v for k, v in it.items() if k != "words"} for it in items]
    (out_dir / "script.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    step2_tts(items, audio_dir)
    step3_render(items, plan, work_dir, quality)

    srt_path = out_dir / f"{safe_name}.srt"
    step4_build_srt(items, srt_path)

    out_mp4 = out_dir / f"{safe_name}.mp4"
    step5_compose(items, srt_path, build_dir, out_mp4, bgm=bgm_path, vertical=vertical)

    log("⑥ 生成 B 站发布素材…")
    make_cover(plan, out_dir / "cover.jpg", 1146, 717)        # 16:9 B站横版封面
    if vertical:                                              # 竖版配套封面
        make_cover(plan, out_dir / "cover_3x4.jpg", 1080, 1440)   # 小红书
        make_cover(plan, out_dir / "cover_9x16.jpg", 1080, 1920)  # 抖音/视频号
    make_bili_copy(plan, items, out_dir / "bilibili.txt")

    total = sum(it["video_dur"] for it in items)
    log(f"✅ 完成！《{plan['book']}》·{plan['concept']} "
        f"时长 {int(total // 60)}:{int(total % 60):02d}")
    return out_mp4


def run_batch(books: list, angle: str = "", minutes: float = 6.0, quality: str = "b",
              bgm: str = "", vertical: bool = False):
    results = []
    for i, book in enumerate(books, 1):
        log(f"━━━━━ 批量 {i}/{len(books)}：《{book}》 ━━━━━")
        try:
            out = run(book, angle if len(books) == 1 else "", minutes,
                      quality, bgm, vertical)
            results.append((book, f"✅ {out}"))
        except Exception as e:
            log(f"❌ 《{book}》生成失败：{e}")
            results.append((book, f"❌ {e}"))
    log("━━━━━ 批量汇总 ━━━━━")
    for name, status in results:
        log(f"  {name}: {status}")
    return results


def interactive():
    print("=" * 46)
    print("  读书动画讲解视频生成器（B站 5~8 分钟）")
    print("  （直接回车 = 使用默认值）")
    print("=" * 46)
    while True:
        books = []
        while not books:
            raw = input("\n书名（多本用逗号分隔，如：思考快与慢，反脆弱）：").strip()
            books = [b for b in re.split(r"[，,、;；]+", raw) if b.strip()]
        angle = ""
        if len(books) == 1:
            angle = input("切入角度（可选，如“杠铃策略”，回车=AI 自选）：").strip()
        minutes = input("目标时长（分钟 4~9）[默认6]：").strip()
        try:
            minutes = min(max(float(minutes), 4.0), 9.0)
        except ValueError:
            minutes = 6.0
        q = input("渲染质量 l=480p(快) m=720p b=1080p30(B站推荐) h=1080p60 [默认b]：").strip()
        quality = q if q in QUALITY else "b"
        bgm = input("背景音乐（回车=曲库随机 / none=不配乐 / 或 mp3 路径）：").strip().strip("'\"")
        vertical = input("同时输出 9:16 竖版？(y/N)：").strip().lower() in ("y", "yes")
        print(f"\n→ {len(books)} 本书：{'、'.join(books)} | {minutes:g} 分钟 | "
              f"{QUALITY[quality][1]}{' | 含竖版' if vertical else ''}，开始生成…\n")
        try:
            run_batch(books, angle, minutes, quality, bgm, vertical)
        except Exception as e:
            print(f"\n❌ 批量执行出错：{e}")
        if input("\n再来一批？(y/N)：").strip().lower() not in ("y", "yes"):
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="读书动画讲解视频生成工具（不带参数=交互模式）")
    parser.add_argument("books", nargs="*", help="书名，可多本（批量）；省略则进入交互模式")
    parser.add_argument("--angle", default="", help="切入角度（仅单本时生效，如“杠铃策略”）")
    parser.add_argument("--minutes", type=float, default=6.0, help="目标时长（分钟，4~9）")
    parser.add_argument("--quality", default="b", choices=list(QUALITY),
                        help="渲染质量 l=480p15 m=720p30 b=1080p30(B站推荐) h=1080p60")
    parser.add_argument("--bgm", default="",
                        help="背景音乐：留空=曲库随机（人声闪避混音）；none=不配乐；或指定 mp3 路径")
    parser.add_argument("--vertical", action="store_true", help="同时输出 9:16 竖版")
    args = parser.parse_args()
    if args.books:
        run_batch(args.books, args.angle, min(max(args.minutes, 4.0), 9.0),
                  args.quality, args.bgm, args.vertical)
    else:
        try:
            interactive()
        except (KeyboardInterrupt, EOFError):
            print("\n已退出")
