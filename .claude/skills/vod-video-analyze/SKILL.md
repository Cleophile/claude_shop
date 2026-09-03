# vod-video-analyze

分析 vidhub 类影视站(苹果CMS)的视频内容,全本地 GPU 流水线,不依赖任何云 API。

**适用场景**:用户给出 `vidhub*.cc/vodplay/...` 类链接,想要该剧集的剧情分析、内容摘要、字幕转录等。

## 流水线

```
vodplay 页 → 提取 m3u8 → yt-dlp 下载(≈230MB/集) → ffmpeg 重封装 mp4
→ 抽关键帧(默认每 30s 一帧) + 抽 16kHz 音轨
→ faster-whisper large-v3(CUDA)转录 → srt/txt/json
→ llama-server + Gemma 4 E4B 视觉逐帧标注 → vision.jsonl
→ Claude 汇总转录 + 视觉标注 → 分析报告
```

## 使用方式

```bash
# 一键全流程(约 30-60 分钟/集,取决于转录与抽帧密度)
python3 .claude/skills/vod-video-analyze/scripts/vod.py run \
  "https://vidhub1.cc/vodplay/216099-1-1.html" vod_data/glory_s2e01 --interval 30

# 或分步执行:url → download → frames → transcribe → vision
python3 .claude/skills/vod-video-analyze/scripts/vod.py url "<vodplay链接>"
```

分步命令见 `vod.py --help`。

## 环境事实(勿改)

- **llama-server 启动参数禁忌**(踩坑记录):不能加 `--no-jinja`(报 "custom template is not supported" 500 错)、不能加 `--chat-template gemma`(输出日期垃圾循环)。保持 `ensure_server()` 里的默认参数即可。
- **页面结构**:vodplay 页 → iframe `/player/?u=<加密参数>` → 播放器页 config JSON 直接含 m3u8 地址(`v.lzcdn26.com` 域名),裸 curl + Referer 即可,无 CF 挑战。改版时先跑 `vod.py url` 验证。
- ffmpeg:`~/.local/ffmpeg/usr/bin/ffmpeg`(deb 解包,依赖 `LD_LIBRARY_PATH=~/.local/ffmpeg/usr/lib/x86_64-linux-gnu`,脚本已处理)
- Python 环境:`~/anaconda3/envs/vod/bin/python`(yt-dlp、faster-whisper、ctranslate2 CUDA)
- whisper 模型:`vod_data/whisper-large-v3`;补下载用 `HF_ENDPOINT=https://hf-mirror.com HF_HUB_DISABLE_XET=1`
- llama-server:端口 8087;请求**必须**带 `"chat_template_kwargs": {"enable_thinking": false}`,否则 content 为空(思考通道吃满 token)
- 模型:`--model e4b`(默认,全卡)/ `--model 12b`(部分 CPU 卸载,慢 3-5 倍但更强)

## 注意事项

- 显存只有 8GB,whisper 转录与 Gemma 视觉**串行执行**(脚本已保证)
- 下载走 yt-dlp 原生 HLS 下载器,产出裸 TS 需重封装,勿用 pip 版 imageio-ffmpeg(本机段错误)
- 视频站页面结构变化时,先跑 `vod.py url` 验证 m3u8 提取是否仍有效
