# book-video · AI 动画讲书视频生成器

输入一本书名，自动产出一支 **5~8 分钟的三幕式动画讲书视频**（适合 B 站知识区），并附带封面图和发布文案。

只讲透书里**最值得可视化的一个核心概念**，而不是泛泛地做全书摘要。配音、动画、字幕、合成全自动，配乐自带人声闪避。

> 本项目是 [concept-video](https://github.com/jiawen-w/concept-video)（概念动画讲解）的"讲书"分支，复用了它的 Manim 渲染管线，仓库内已打包 `concept_video.py`，可独立运行。

## 它能做什么

- **⓪ 策划**：让大模型从书里选准一个反直觉、能画出来、和生活相关的核心概念，并规划三幕结构（为什么 → 是什么 → 怎么用）、金句、片尾互动问题。
- **① 分镜脚本**：按幕分别生成旁白 + 画面设计。
- **② 配音**：Edge-TTS 免费合成（沉稳男声），并记录词级时间戳用于字幕对齐。
- **③ 动画**：片头/章节卡/金句卡/片尾走确定性模板；正片场景由大模型生成 Manim 代码并沙箱渲染，失败自动重试 / 兜底文字卡。
- **④ 字幕**：用 TTS 时间戳对齐生成 SRT。
- **⑤ 合成**：音画对齐 → 拼接 →（随机）配乐 → 烧字幕。默认 1080p30 横版，可选同时输出 3:4 和 9:16 竖版。
- **⑥ 发布素材**：自动生成封面图（横版 + 竖版）和 `bilibili.txt`（标题 / 带章节时间轴的简介 / 标签）。

### 抓眼球的细节

- **黄金三秒**：片头第 0 秒就有口播钩子 + 大字同步砸入，第一幕不插静音卡。
- **人声闪避配乐**：旁白一开口背景音乐自动压低（sidechain ducking），停顿时再缓缓浮起，永不盖人声。
- **构图纪律**：针对大模型生成 Manim 易"字压图 / 图出框"的问题，加了一层强约束（收紧安全区、标签贴边、带框文字用 `SurroundingRectangle`、切场先清场）。

## 安装

```bash
# 1. 系统依赖
brew install ffmpeg            # macOS；manim 还需 cairo / pango，详见 manim 官方文档

# 2. Python 依赖（建议用虚拟环境）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 3. 配置密钥
cp config_local.example.py config_local.py
# 编辑 config_local.py，填入你的大模型 base_url / api_key / model，以及频道名
```

支持任何兼容 Anthropic SDK 的大模型接口（示例用的是火山方舟/豆包）。

## 用法

```bash
# 交互模式（直接回车用默认值）
python book_video.py

# 指定书名
python book_video.py "思考，快与慢"

# 指定切入角度、时长、画质，并同时输出竖版（3:4 + 9:16）
python book_video.py "反脆弱" --angle "杠铃策略" --minutes 6 --quality b --vertical

# 批量
python book_video.py "原则" "穷查理宝典" "影响力"
```

| 参数 | 说明 |
|---|---|
| `--angle` | 指定切入角度（仅单本时生效），不填则 AI 自选 |
| `--minutes` | 目标时长（分钟，4~9），默认 6 |
| `--quality` | `l`=480p15 / `m`=720p30 / `b`=1080p30（推荐）/ `h`=1080p60 |
| `--bgm` | 留空=曲库随机；`none`=不配乐；或指定 mp3 路径 |
| `--vertical` | 同时输出 3:4 和 9:16 竖版及对应封面 |

输出在 `~/Downloads/book_video/<书名>_<时间戳>/`：成片、封面、`bilibili.txt`、`script.json` 及中间产物。

> 第一次建议先用 `--quality l` 跑通整条流程，确认脚本和动画质量后再上 1080p。一支 6 分钟视频约调用大模型数十次、渲染数十个场景，耗时较长。

## 配乐与署名

不指定 `--bgm` 时，会从 [Kevin MacLeod (incompetech.com)](https://incompetech.com/) 自动下载几首曲子随机配乐，**协议为 CC BY 4.0（可商用，但必须署名）**。程序已自动把署名写进 `bilibili.txt`，发布时请保留在简介中。

## 致谢

- 渲染：[Manim Community](https://www.manim.community/)
- 配音：[edge-tts](https://github.com/rany2/edge-tts)
- 配乐：Kevin MacLeod — incompetech.com，CC BY 4.0

## License

MIT，见 [LICENSE](LICENSE)。
