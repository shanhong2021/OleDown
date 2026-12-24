"""批量处理《兰香如故》其余剧集：自动检测广告并精确同步剪辑到 F:\\兰香如故无广告版。"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

from adcut.cutter import cut_accurate
from adcut.detector import detect
from adcut.features import extract
from adcut.ffmpeg_utils import duration

SRC_DIR = Path(r"F:\视频照片\兰香如故")
OUT_DIR = Path(r"F:\兰香如故无广告版")
DONE = {13, 14, 15}


def ep_number(path: Path) -> int | None:
    m = re.search(r"EP(\d{1,2})", path.name, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"兰香如故\s*(\d{1,2})", path.name)
    if m:
        return int(m.group(1))
    return None


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    todo: list[tuple[int, Path]] = []
    for p in sorted(SRC_DIR.glob("*.mp4")):
        if "_去广告" in p.name:
            continue
        ep = ep_number(p)
        if ep is None or ep in DONE:
            continue
        if (OUT_DIR / f"兰香如故{ep:02d}_去广告.mp4").exists():
            continue
        todo.append((ep, p))
    todo.sort()
    print(f"待处理 {len(todo)} 集: {[ep for ep, _ in todo]}", flush=True)

    failed: list[int] = []
    for ep, src in todo:
        dst = OUT_DIR / f"兰香如故{ep:02d}_去广告.mp4"
        t0 = time.time()
        try:
            f = extract(str(src))
            res = detect(f, threshold=0.5, min_ad=10.0)
            ratio = res.stats["removed_ratio"]
            # 安全护栏：删除占比过高或广告段过多时跳过，避免误删正片
            if ratio > 0.15 or len(res.ads) > 12:
                print(f"第{ep:02d}集 跳过待人工核对：删除占比 {ratio:.1%}，{len(res.ads)} 段", flush=True)
                failed.append(ep)
                continue
            cut_accurate(src, res.keeps, dst)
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
            (dst.with_name(f"兰香如故{ep:02d}_广告报告.json")).write_text(
                json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(
                f"第{ep:02d}集 完成 用{time.time() - t0:.0f}s 输出{round(duration(str(dst)), 1)}s "
                f"删除{len(res.ads)}段 占比{ratio:.1%}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"第{ep:02d}集 失败: {exc}", flush=True)
            failed.append(ep)
    print(f"批量结束，待核对/失败: {failed}", flush=True)


if __name__ == "__main__":
    main()
