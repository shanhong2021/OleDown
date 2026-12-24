"""批量处理新下载集数（01/02/04/25-47）：检测广告并精确同步剪辑到 F:\\兰香如故无广告版。"""
from __future__ import annotations

import concurrent.futures
import json
import time
from pathlib import Path

from adcut.cutter_seg import cut_accurate_segments
from adcut.detector import detect
from adcut.features import extract
from adcut.ffmpeg_utils import duration

SRC_DIR = Path(r"F:\视频照片\兰香如故")
OUT_DIR = Path(r"F:\兰香如故无广告版")
NEW_EPS = [1, 2, 4] + list(range(25, 48))
WORKERS = 2


def process_one(ep: int) -> str:
    src = SRC_DIR / f"兰香如故{ep:02d}.mp4"
    dst = OUT_DIR / f"兰香如故{ep:02d}_去广告.mp4"
    t0 = time.time()
    try:
        f = extract(str(src))
        res = detect(f, threshold=0.5, min_ad=10.0)
        ratio = res.stats["removed_ratio"]
        if ratio > 0.15 or len(res.ads) > 12:
            return f"第{ep:02d}集 跳过待人工核对：删除占比 {ratio:.1%}，{len(res.ads)} 段"
        cut_accurate_segments(src, res.keeps, dst)
        rep = {
            "input": str(src),
            "duration": round(res.duration, 2),
            "mode": "accurate",
            "output": str(dst),
            "stats": res.stats,
            "ads": [
                {"start": a.start, "end": a.end, "length": round(a.length, 2),
                 "confidence": a.confidence, "reasons": a.reasons}
                for a in res.ads
            ],
            "keeps": [{"start": k.start, "end": k.end} for k in res.keeps],
        }
        for p in (src.with_name(f"兰香如故{ep:02d}_广告报告.json"),
                  dst.with_name(f"兰香如故{ep:02d}_广告报告.json")):
            p.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        return (f"第{ep:02d}集 完成 用{time.time() - t0:.0f}s 输出{duration(str(dst)):.1f}s "
                f"删除{len(res.ads)}段 占比{ratio:.1%}")
    except Exception as exc:  # noqa: BLE001
        return f"第{ep:02d}集 失败: {exc}"


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pending = [ep for ep in NEW_EPS if not (OUT_DIR / f"兰香如故{ep:02d}_去广告.mp4").exists()]
    print(f"待处理 {len(pending)} 集: {pending}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(process_one, ep): ep for ep in pending}
        for fut in concurrent.futures.as_completed(futs):
            print(fut.result(), flush=True)
    print("新下载集数批量结束", flush=True)


if __name__ == "__main__":
    main()
