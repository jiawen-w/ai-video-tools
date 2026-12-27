# video-to-course

把一个视频（或整个合集）自动加工成「**切片视频 + 学习文档**」的学习包。

输入一个 YouTube / 哔哩哔哩 链接，全自动完成：

```
下载 → 转写 → AI 切知识点 → 按知识点切片 → 每片烧中文字幕 → 出题 → 生成 Markdown 学习文档
```

适合把网课、讲座、技术分享沉淀成可复习、可做题、带字幕的学习资料。

## ✨ 特性

- **YouTube / B 站** 双支持，自动识别单集还是合集（合集可选「全部 / 1-10 / 1,3,5」）
- **按知识点切片**：AI 把视频切成若干知识点，每个知识点一个视频切片（自动控制每片 ≤100MB）
- **中文字幕硬烧**：Whisper 转写 → AI 翻译 → ffmpeg 把中文字幕直接烧进每个切片（默认开启）
- **自动出题**：每个知识点生成选择/判断/应用题，难度递进，带答案
- **全程缓存**：下载、转写、翻译、分析都缓存，重复跑同一链接不会重复劳动
- **绕过 B 站 412 风控**：自动用浏览器 cookie + TLS 指纹（impersonate）

## 📦 安装

```bash
# 1. Python 依赖
pip install -r requirements.txt

# 2. ffmpeg（切片 / 烧字幕 / 抽音频都要用）
brew install ffmpeg          # macOS
# sudo apt install ffmpeg    # Linux
```

> 首次运行会自动下载 Whisper 模型（默认 `medium`，约 1.5GB）。

## ⚙️ 配置

通过环境变量配置（**API key 必填**，其余有默认值）：

| 变量 | 说明 | 默认 |
|------|------|------|
| `AI_API_KEY` | AI 接口 key（**必填**） | — |
| `AI_BASE_URL` | OpenAI 兼容接口地址 | 火山引擎 ark |
| `AI_MODEL` | 文本分析/出题/翻译用的模型 | `deepseek-v3.2` |
| `WHISPER_MODEL` | 转写模型 `tiny/small/medium/large` | `medium` |
| `OUTPUT_BASE` | 输出目录 | `~/Downloads/yt_quiz` |
| `BURN_SUB` | 是否给切片烧中文字幕（`0` 关闭） | `1` |
| `BROWSER` | 读取 cookie 的浏览器 | `chrome` |
| `COOKIE_FILE` | 改用 cookie 文件（Netscape 格式） | — |

默认接的是火山引擎/DeepSeek，换任意 OpenAI 兼容服务只需改 `AI_BASE_URL` + `AI_MODEL` + `AI_API_KEY`。

## 🚀 用法

```bash
export AI_API_KEY=你的key

# 直接传链接
python video_to_course.py "https://www.youtube.com/watch?v=xxxx"

# B 站 / 合集（运行后按提示选集数）
python video_to_course.py "https://www.bilibili.com/video/BVxxxx"

# 也可以不带参数，运行后粘贴链接
python video_to_course.py

# 常用选项
python video_to_course.py <url> --max-mb 80      # 每片最大体积
python video_to_course.py <url> --browser safari # 换浏览器读 cookie
python video_to_course.py <url> --no-subtitle    # 不烧中文字幕
```

## 📁 输出结构

```
yt_quiz/<视频标题>/
├─ source.mp4         原视频
├─ subtitle.srt       英文字幕
├─ subtitle.zh.srt    中文字幕
├─ parts/             按知识点切的视频切片（已烧中文字幕）
│  └─ manifest.json
├─ course.json        知识点 + 题目数据
└─ 学习文档.md         📖 完整学习文档（在这里学）
```

合集模式下，每集一个子目录，外加一个 `00_系列总目录.md` 串起全系列。

## 🐛 常见问题

- **B 站 `HTTP Error 412`**：需要 ① 浏览器登录过 B 站（用于读 cookie）② 安装 `curl_cffi==0.14.0`（提供 TLS 指纹）。脚本已自动处理，确保依赖装好即可。
- **macOS 读不到浏览器 cookie**：Chrome 运行时会锁 cookie 库。可改用 `COOKIE_FILE`（用浏览器扩展 “Get cookies.txt LOCALLY” 导出）。
- **字幕没显示中文**：确认 ffmpeg 带 libass（`ffmpeg -filters | grep subtitles`），系统需有中文字体（macOS 自带 PingFang SC）。

## 📄 License

MIT
