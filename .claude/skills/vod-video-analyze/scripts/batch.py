#!/usr/bin/env python3
"""batch.py — 批量分析剧集:下载→探测时长→转录→视觉标注,输出进度日志

用法: python3 batch.py <show_id> <season> <start_ep> <end_ep>
日志: vod_data/<season>/batch_log.txt,每集一行(含时长、关键词命中)
"""
import json
import os
import re
import subprocess
import sys
import time

SKILL_DIR = os.path.dirname(os.path.abspath(__file__))
VOD = os.path.join(SKILL_DIR, "vod.py")
# 与 vod.py 相同的公式:scripts/batch.py → 上溯 5 层 → 仓库根
PROJECT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
FFPROBE = os.path.expanduser("~/.local/ffmpeg/usr/bin/ffprobe")
FF_LIB = os.path.expanduser("~/.local/ffmpeg/usr/lib/x86_64-linux-gnu")

# 转录关键词(韩语)与视觉关键词(中文字幕)
TX_KEYS = re.compile(
    r"블라디보스톡|블라디보스토크|여행사|비행기표|항공권|러시아|출국", re.I)
VISION_KEYS = re.compile(r"旅行社|机票|机场|售票|符拉迪沃斯托克|海参崴|俄罗斯")


def run(cmd, **kw):
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = FF_LIB
    subprocess.run(cmd, check=True, env=env, **kw)


def stop_llama():
    """释放显存:8GB 显卡放不下 whisper 和 Gemma 同时运行,必须串行"""
    # 锚定 ^ 避免匹配到调用方自己的命令行
    subprocess.run(["pkill", "-f", "^/home/tim_wang/.local/bin/llama-server"],
                   capture_output=True)
    time.sleep(2)


def probe_duration(mp4):
    out = subprocess.run([FFPROBE, "-v", "quiet", "-show_entries",
                          "format=duration", "-of", "csv=p=0", mp4],
                         capture_output=True, text=True,
                         env={"LD_LIBRARY_PATH": FF_LIB})
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def search_file(path, pattern):
    hits = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if pattern.search(line):
                    hits.append(line.strip()[:150])
    except FileNotFoundError:
        pass
    return hits


def main():
    show_id, season, start_ep, end_ep = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    season_dir = os.path.join(PROJECT, "vod_data", season)
    os.makedirs(season_dir, exist_ok=True)
    log_path = os.path.join(season_dir, "batch_log.txt")
    log = open(log_path, "a", encoding="utf-8")

    for ep in range(start_ep, end_ep + 1):
        workdir = os.path.join(season_dir, f"e{ep:02d}")
        mp4 = os.path.join(workdir, "video.mp4")
        url = f"https://vidhub1.cc/vodplay/{show_id}-1-{ep}.html"
        t0 = time.time()
        try:
            # 提取 m3u8(失败重试 3 次,间隔 60s;仍失败视为空集/限流,跳过)
            m3u8 = ""
            for attempt in range(3):
                r = subprocess.run(["python3", VOD, "url", url],
                                   capture_output=True, text=True)
                m3u8 = r.stdout.strip()
                if m3u8.startswith("http"):
                    break
                err = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "无输出"
                if "未找到 player iframe" in err or attempt == 2:
                    break
                print(f"  e{ep:02d} 提取重试 {attempt+1}/3 ({err[:40]})", flush=True)
                time.sleep(60)
            if not m3u8.startswith("http"):
                line = (f"[{time.strftime('%H:%M:%S')}] e{ep:02d} SKIP "
                        f"(无片源或提取失败)")
                print(line, flush=True)
                log.write(line + "\n")
                log.flush()
                time.sleep(30)  # 节流:礼貌间隔
                continue
            if not os.path.exists(mp4):
                subprocess.run(["python3", VOD, "download", m3u8, mp4], check=True)
            dur = probe_duration(mp4)
            # 转录前释放显存(上一集的 vision 会留下 llama-server)
            stop_llama()
            tx_dir = os.path.join(workdir, "transcript")
            if not os.path.exists(os.path.join(tx_dir, "transcript.json")):
                subprocess.run(["python3", VOD, "transcribe", mp4, tx_dir], check=True)
            # 抽帧 + 视觉标注(已存在则跳过)
            frames = os.path.join(workdir, "frames")
            vis = os.path.join(workdir, "vision.jsonl")
            if not os.path.exists(vis):
                if not os.path.isdir(frames):
                    subprocess.run(["python3", VOD, "frames", mp4, frames,
                                    "--interval", "30"], check=True)
                subprocess.run(["python3", VOD, "vision", frames, vis], check=True)
                # 视觉完成后立刻释放显存,给下一集转录腾地方
                stop_llama()
            # 关键词搜索
            tx_hits = search_file(os.path.join(tx_dir, "transcript.txt"), TX_KEYS)
            vis_hits = search_file(vis, VISION_KEYS)
            line = (f"[{time.strftime('%H:%M:%S')}] e{ep:02d} OK "
                    f"dur={dur/60:.1f}min t={time.time()-t0:.0f}s "
                    f"tx_hits={len(tx_hits)} vis_hits={len(vis_hits)}")
            print(line, flush=True)
            log.write(line + "\n")
            for h in tx_hits[:5]:
                log.write("  TX: " + h + "\n")
            for h in vis_hits[:5]:
                log.write("  VISION: " + h + "\n")
            log.flush()
            if tx_hits or vis_hits:
                print("  >>> 关键词命中! 见 batch_log.txt")
            time.sleep(30)  # 节流:礼貌间隔
        except Exception as e:
            line = f"[{time.strftime('%H:%M:%S')}] e{ep:02d} FAIL {e}"
            print(line, flush=True)
            log.write(line + "\n")
            log.flush()
    log.close()
    print(f"批次完成: {season} e{start_ep}-e{end_ep}")


if __name__ == "__main__":
    main()
