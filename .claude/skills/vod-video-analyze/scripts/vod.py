#!/usr/bin/env python3
"""vod.py — vidhub 类影视站视频分析流水线(全本地 GPU)

链路:vodplay 页 → player 页提取 m3u8 → yt-dlp 下载 → ffmpeg 重封装/抽帧/抽音轨
      → faster-whisper(CUDA) 转录 → llama-server + Gemma 4 视觉标注

子命令:
  url  <vodplay_url>                    提取真实 m3u8 地址
  download <m3u8_url> <out.mp4>         下载并重封装为 mp4
  frames <mp4> <outdir> [--interval N]  抽取关键帧(默认每 30 秒)
  audio <mp4> <out.wav>                 抽取 16kHz 单声道音轨(供转录)
  transcribe <mp4|wav> <out_dir>        语音转录,输出 srt/txt/json
  vision <frames_dir> <out.jsonl>       逐帧视觉标注(--model 12b 切换大模型)
  run <vodplay_url> <workdir>           一键全流程
"""
import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
# scripts/vod.py → 上溯 5 层:.claude/skills/vod-video-analyze/scripts → 仓库根
PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
ENV_PY = f"{HOME}/anaconda3/envs/vod/bin/python"
FFMPEG = f"{HOME}/.local/ffmpeg/usr/bin/ffmpeg"
FF_LIB = f"{HOME}/.local/ffmpeg/usr/lib/x86_64-linux-gnu"
LLAMA_SERVER = f"{HOME}/.local/bin/llama-server"
MODEL_DIR = f"{HOME}/local_llm_models"
WHISPER_MODEL = os.path.join(PROJECT, "vod_data", "whisper-large-v3")
LLAMA_PORT = 8087

MODELS = {
    "e4b": {
        "gguf": f"{MODEL_DIR}/gemma-4-E4B_q4_0-it.gguf",
        "mmproj": f"{MODEL_DIR}/gemma-4-E4B-it-mmproj.gguf",
        "n_gpu_layers": 99,
    },
    "12b": {
        "gguf": f"{MODEL_DIR}/gemma-4-12b-it-qat-q4_0.gguf",
        "mmproj": f"{MODEL_DIR}/mmproj-gemma-4-12b-it-qat-q4_0.gguf",
        "n_gpu_layers": 35,  # 8GB 显存放不下 12B,部分层走 CPU
    },
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def http_get(url, referer=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Referer": referer or ""})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def sh(cmd, **kw):
    """带 LD_LIBRARY_PATH 跑 ffmpeg 系命令"""
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = FF_LIB
    subprocess.run(cmd, check=True, env=env, **kw)


def whisper_env():
    """ctranslate2 需要 CUDA 运行库(本机无系统 CUDA,pip 装的 nvidia 包提供)"""
    env = dict(os.environ)
    nv = glob.glob(f"{HOME}/anaconda3/envs/vod/lib/python3.11/site-packages/nvidia/*/lib")
    env["LD_LIBRARY_PATH"] = os.pathsep.join(nv + [env.get("LD_LIBRARY_PATH", "")])
    return env


# ---------- 1. 提取 m3u8 ----------
def extract_m3u8(vodplay_url):
    page = http_get(vodplay_url)
    m = re.search(r'<iframe[^>]+src="(/player/[^"]+)"', page)
    if not m:
        sys.exit("未找到 player iframe")
    player_path = m.group(1).replace("&amp;", "&")
    base = vodplay_url.split("/vodplay")[0]
    player_page = http_get(base + player_path, referer=vodplay_url)
    # config 是 JSON 转义格式,斜杠被写成 \/(需容忍并反转义)
    m = re.search(r'"url":"(https?:\\?/\\?/[^"]+\.m3u8)"', player_page)
    if not m:
        sys.exit("播放器页未找到 m3u8 地址")
    return m.group(1).replace("\\/", "/")


# ---------- 2. 下载 ----------
def download(m3u8_url, out_mp4, referer="https://vidhub1.cc/"):
    raw = out_mp4 + ".raw.ts"
    subprocess.run([ENV_PY, "-m", "yt_dlp", "--no-warnings",
                    "--concurrent-fragments", "4",
                    "--add-header", f"Referer:{referer}",
                    "--add-header", f"User-Agent:{UA}",
                    "-o", raw, m3u8_url], check=True)
    # yt-dlp 原生下载器产出裸 TS,需 ffmpeg 重封装
    sh([FFMPEG, "-y", "-loglevel", "error", "-i", raw,
        "-c", "copy", "-movflags", "+faststart", out_mp4])
    os.remove(raw)
    print(f"已下载: {out_mp4}")


# ---------- 3. 抽帧 / 抽音轨 ----------
def extract_frames(mp4, outdir, interval):
    os.makedirs(outdir, exist_ok=True)
    sh([FFMPEG, "-y", "-loglevel", "error", "-i", mp4,
        "-vf", f"fps=1/{interval},scale=512:-1",
        os.path.join(outdir, "f_%06d.jpg")])
    print(f"关键帧已抽取到 {outdir}")


def extract_audio(mp4, out_wav):
    sh([FFMPEG, "-y", "-loglevel", "error", "-i", mp4,
        "-vn", "-ac", "1", "-ar", "16000", out_wav])
    print(f"音轨已抽取: {out_wav}")


# ---------- 4. 转录 ----------
def transcribe(mp4, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    out_dir = os.path.abspath(out_dir)
    wav = os.path.join(out_dir, "audio.wav")
    extract_audio(mp4, wav)
    script = f"""
import json, os, sys
from faster_whisper import WhisperModel
model = WhisperModel({WHISPER_MODEL!r}, device="cuda", compute_type="int8_float16")
segments, info = model.transcribe({wav!r}, vad_filter=True, beam_size=5)
lang = info.language
lines = []
for seg in segments:
    lines.append({{"start": round(seg.start, 2), "end": round(seg.end, 2),
                   "text": seg.text.strip()}})
out = {out_dir!r}
with open(os.path.join(out, 'transcript.json'), 'w', encoding='utf-8') as f:
    json.dump({{"language": lang, "segments": lines}}, f, ensure_ascii=False, indent=1)
with open(os.path.join(out, 'transcript.txt'), 'w', encoding='utf-8') as f:
    for s in lines:
        f.write(f"[{{s['start']:.1f}}-{{s['end']:.1f}}] {{s['text']}}\\n")
def ts(t):
    h, m = int(t//3600), int(t%3600//60)
    s = t % 60
    return f"{{h:02d}}:{{m:02d}}:{{s:06.3f}}".replace('.', ',')
with open(os.path.join(out, 'transcript.srt'), 'w', encoding='utf-8') as f:
    for i, s in enumerate(lines, 1):
        f.write(f"{{i}}\\n{{ts(s['start'])}} --> {{ts(s['end'])}}\\n{{s['text']}}\\n\\n")
print(f"语言: {{lang}}, 段落数: {{len(lines)}}")
"""
    subprocess.run([ENV_PY, "-c", script], check=True, env=whisper_env())
    print(f"转录完成: {out_dir}")


# ---------- 5. 视觉标注 ----------
DEFAULT_VISION_PROMPT = (
    "这是影视剧的一帧画面。用中文简洁描述:出现了哪些人物(外貌/服饰/情绪)、"
    "场景地点、正在发生什么、画面中可见的文字信息。不超过120字。")


def ensure_server(model_size):
    """确保 llama-server 运行在 LLAMA_PORT,未运行则启动"""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{LLAMA_PORT}/health", timeout=2)
        return
    except Exception:
        pass
    cfg = MODELS[model_size]
    log = open("/tmp/llama_server_vod.log", "w")
    subprocess.Popen([LLAMA_SERVER, "-m", cfg["gguf"], "--mmproj", cfg["mmproj"],
                      "--port", str(LLAMA_PORT), "--n-gpu-layers", str(cfg["n_gpu_layers"]),
                      "--host", "127.0.0.1"], stdout=log, stderr=log)
    for _ in range(120):  # 等模型加载(最长 2 分钟)
        time.sleep(1)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{LLAMA_PORT}/health", timeout=2)
            return
        except Exception:
            pass
    sys.exit("llama-server 启动超时,查看 /tmp/llama_server_vod.log")


def vision(frames_dir, out_jsonl, prompt=DEFAULT_VISION_PROMPT, model_size="e4b"):
    ensure_server(model_size)
    import base64
    frames = sorted(f for f in os.listdir(frames_dir) if f.endswith(".jpg"))
    with open(out_jsonl, "w", encoding="utf-8") as out:
        for i, fname in enumerate(frames):
            img = base64.b64encode(
                open(os.path.join(frames_dir, fname), "rb").read()).decode()
            payload = {
                "model": "gemma",
                "messages": [{"role": "user", "content": [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{img}"}},
                    {"type": "text", "text": prompt}]}],
                "max_tokens": 200,
                "temperature": 0.1,
                # 关键:gemma4 默认开思考通道,不关则 content 永远为空
                "chat_template_kwargs": {"enable_thinking": False},
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{LLAMA_PORT}/v1/chat/completions",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            r = json.loads(urllib.request.urlopen(req, timeout=300).read())
            content = r["choices"][0]["message"]["content"]
            out.write(json.dumps({"frame": fname, "desc": content},
                                 ensure_ascii=False) + "\n")
            out.flush()
            print(f"[{i+1}/{len(frames)}] {fname}: {content[:60]}...")
    print(f"视觉标注完成: {out_jsonl}")


# ---------- 6. 一键全流程 ----------
def run(vodplay_url, workdir, interval, model_size):
    os.makedirs(workdir, exist_ok=True)
    m3u8 = extract_m3u8(vodplay_url)
    print(f"m3u8: {m3u8}")
    mp4 = os.path.join(workdir, "video.mp4")
    if not os.path.exists(mp4):
        download(m3u8, mp4)
    else:
        print("视频已存在,跳过下载")
    extract_frames(mp4, os.path.join(workdir, "frames"), interval)
    transcribe(mp4, os.path.join(workdir, "transcript"))
    vision(os.path.join(workdir, "frames"),
           os.path.join(workdir, "vision.jsonl"), model_size=model_size)
    print(f"\n全部完成,数据在 {workdir}/")


def main():
    ap = argparse.ArgumentParser(description="vidhub 类影视站视频分析流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("url")
    p.add_argument("vodplay_url")

    p = sub.add_parser("download")
    p.add_argument("m3u8_url")
    p.add_argument("out_mp4")

    p = sub.add_parser("frames")
    p.add_argument("mp4")
    p.add_argument("outdir")
    p.add_argument("--interval", type=int, default=30)

    p = sub.add_parser("audio")
    p.add_argument("mp4")
    p.add_argument("out_wav")

    p = sub.add_parser("transcribe")
    p.add_argument("mp4")
    p.add_argument("out_dir")

    p = sub.add_parser("vision")
    p.add_argument("frames_dir")
    p.add_argument("out_jsonl")
    p.add_argument("--prompt", default=DEFAULT_VISION_PROMPT)
    p.add_argument("--model", choices=["e4b", "12b"], default="e4b")

    p = sub.add_parser("run")
    p.add_argument("vodplay_url")
    p.add_argument("workdir")
    p.add_argument("--interval", type=int, default=30)
    p.add_argument("--model", choices=["e4b", "12b"], default="e4b")

    args = ap.parse_args()
    if args.cmd == "url":
        print(extract_m3u8(args.vodplay_url))
    elif args.cmd == "download":
        download(args.m3u8_url, args.out_mp4)
    elif args.cmd == "frames":
        extract_frames(args.mp4, args.outdir, args.interval)
    elif args.cmd == "audio":
        extract_audio(args.mp4, args.out_wav)
    elif args.cmd == "transcribe":
        transcribe(args.mp4, args.out_dir)
    elif args.cmd == "vision":
        vision(args.frames_dir, args.out_jsonl, args.prompt, args.model)
    elif args.cmd == "run":
        run(args.vodplay_url, args.workdir, args.interval, args.model)


if __name__ == "__main__":
    main()
