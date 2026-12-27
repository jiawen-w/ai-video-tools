# Viral Clip Maker v2（英文科技访谈国内切片版）

输入一条 YouTube 英文科技访谈链接（或本地视频），自动筛选高光片段、科技语境精翻、排版为 9:16 竖屏双语短视频，并生成可直接复制的《发布文案.md》，适配抖音 / 视频号 / 小红书 / B站。

## 流程

```
YouTube 链接（或本地视频）
    ↓
① yt-dlp 下载 1080p 视频 + 直取官方/自动英文字幕 + 章节与高重播热度峰
    ↓
② 秒级解析 VTT/SRT 字幕并去重断句（无字幕时自动降级 mlx-whisper / faster-whisper / whisper）
    ↓
③ LLM 全文高光精选（长视频自动 20 分钟滑动窗口分块，直接选语义完整的起止时间，不腰斩）
    ↓
④ 仅对入选 Top N 片段做科技语境精翻（保留 AI / Agent / GPU / Token 等专词，去翻译腔）
    ↓
⑤ ffmpeg 9:16 排版 + 音频响度标准化（-16 LUFS）+ 顶部大标题 + 底部中英双语字幕烧录
    ↓
输出：short_01_score9.2_标题.mp4 + 发布文案.md + clips_meta.json
```

## 依赖安装

核心流程仅需 `yt-dlp`、`httpx` 和带 `libass` 的 `ffmpeg`（无需安装 PyTorch / Whisper 即可直接处理绝大多数带字幕的 YouTube 英文访谈）：

```bash
pip install yt-dlp httpx
```

如果偶尔需要切**完全无字幕的本地视频**，再按需装一个本地 Whisper（Apple Silicon Mac 推荐 `mlx-whisper`）：

```bash
pip install mlx-whisper      # Mac M1/M2/M3/M4 最快
# 或 pip install faster-whisper
```

## 配置 API Key

```bash
cp .env.example .env
```

支持 Claude 官方 API 或火山引擎/豆包 Coding Plan：

```env
ANTHROPIC_BASE_URL=https://ark.cn-beijing.volces.com/api/coding
ANTHROPIC_AUTH_TOKEN=your_token_here
ANTHROPIC_MODEL=doubao-seed-2.1-pro
```

## 使用方式

```bash
# 最简用法（默认：9:16 高斯模糊底 + 居中原画 + 顶部大标题 + 底部中英双语字幕）
python3 viral_clip_maker.py "https://www.youtube.com/watch?v=xxxxx"

# 本地视频 + 本地字幕
python3 viral_clip_maker.py ./interview.mp4 --srt ./interview.en.srt

# 常用参数
python3 viral_clip_maker.py "链接" \
  -o ./output_shorts \       # 输出目录
  -n 5 \                     # 输出条数（默认 5）
  --min-dur 35 --max-dur 95 \ # 单条时长范围（秒）
  --layout letterbox-blur \  # letterbox-blur | letterbox-dark | crop-center | landscape
  --sub-mode bilingual \     # bilingual（中上英下）| zh（纯中文）| en（纯英文）
  --rescore                  # 忽略选段缓存，重新让 AI 挑片段
```

## 4 种画面排版模式

| 模式 | 适用场景 |
| :--- | :--- |
| `letterbox-blur`（默认） | 双人科技访谈、播客、带 PPT/代码演示的视频（16:9 原画居中不裁人 + 上下高斯模糊底 + 顶部大标题 + 底部双语字幕） |
| `letterbox-dark` | 同上，极简深炭黑底（`#0E1015`），渲染速度更快 |
| `crop-center` | 单人正面近景口播，全屏 9:16 居中裁切 |
| `landscape` | 保持 16:9 原横屏 + 底部双语字幕，适合 B站 / YouTube / X |

## 缓存机制

重复运行同一视频（例如换排版 `--layout` 或换字幕模式 `--sub-mode`）时，以下步骤自动复用缓存：

- 下载的视频与元信息：`output_shorts/_work/session.json`
- 解析后的字幕：`视频.mp4.transcript.json`
- AI 高光选段结果：`output_shorts/_work/highlights.json`（加 `--rescore` 可重选）
- 入选片段中文翻译：`output_shorts/_work/trans_*.json`
