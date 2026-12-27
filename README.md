# ai-video-tools

Python 音视频自动化剪辑、切片、讲书与课程生成脚本合集。原 6 个独立脚本仓库已统一收拢至此仓库的独立子目录中，各工具保留原有依赖配置与完整说明。

## 包含工具

| 目录 | 功能简介 | 核心栈 |
| :--- | :--- | :--- |
| [`viral-clip-maker`](viral-clip-maker) | 英文科技访谈与播客自动切条：LLM 精选高光片段 + 双语字幕 + 9:16 竖屏成片 | Python, LLM, Whisper, FFmpeg |
| [`viral-mashup`](viral-mashup) | 参考爆款自动剪辑：参考视频拆镜头 + 素材库视觉匹配 + 自动配音 + 生成剪映草稿 | Python, 视觉匹配, 剪映草稿 |
| [`smart-clip`](smart-clip) | B站 / YouTube 自适应视频剪辑：自适应抽帧 + Whisper 转录 + 豆包 Vision 自主选题 | Python, Whisper, Vision |
| [`book-video`](book-video) | AI 动画讲书与 Manim 概念讲解视频生成器（含 `book_video.py` 与 `concept_video.py`） | Python, Manim, Edge-TTS |
| [`video-to-course`](video-to-course) | 视频与合集自动转学习包：按知识点切片、烧录中文字幕、自动出题并生成 Markdown 文档 | Python, Whisper, FFmpeg |
| [`movie-auto-edit`](movie-auto-edit) | 自动识别电影主角画面，按背景音乐节拍生成混剪视频 | Python, 视觉识别, 节拍对齐 |

## 使用方式

进入对应工具子目录，按照各自的 `README.md` 安装依赖并运行即可：

```bash
git clone https://github.com/jiawen-w/ai-video-tools.git
cd ai-video-tools/viral-clip-maker
```

## 相关独立视频项目

- [content-to-video](https://github.com/jiawen-w/content-to-video)：图文转视频统一管线（文章、书单、教程三合一）
- [universal-downloader](https://github.com/jiawen-w/universal-downloader)：20+ 平台通用视频与字幕下载器
- [clipfree-studio](https://github.com/jiawen-w/clipfree-studio)：浏览器本地运行的免费剪辑辅助工作站
- [xueba-notes](https://github.com/jiawen-w/xueba-notes)：B站视频转图文教程与在线阅读笔记

## License

MIT
