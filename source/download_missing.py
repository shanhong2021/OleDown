"""从 olevod/olelive 接口下载《兰香如故》缺失集数到 F:\\视频照片\\兰香如故。"""
from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import requests

from adcut.ffmpeg_utils import duration, get_ffmpeg

SRC_DIR = Path(r"F:\视频照片\兰香如故")
DETAIL_JSON = Path("tests/olevod_detail_play.json")
UA = ("User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36\r\n"
      "Referer: https://www.olevod.com/\r\n")
WORKERS = 4
MIN_DURATION = 2400.0  # 40 分钟，低于此视为下载不完整


def ep_number(path: Path) -> int | None:
    m = re.search(r"EP(\d{1,2})", path.name, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"兰香如故\s*(\d{1,2})", path.name)
    if m:
        return int(m.group(1))
    return None


def get_urls() -> dict[int, str]:
    if DETAIL_JSON.exists():
        data = json.loads(DETAIL_JSON.read_text(encoding="utf-8"))
    else:
        import tests.olevod_api as api
        st, j = api.api_get("/v1/pub/vod/detail/84001/true")
        if st != 200 or not isinstance(j, dict) or j.get("code") != 0:
            raise RuntimeError(f"详情接口失败: {st} {j}")
        data = j["data"]
        DETAIL_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {int(x["index"]): x["url"] for x in data["urls"] if x.get("url")}


def download_one(ep: int, url: str, exe: str) -> str:
    dst = SRC_DIR / f"兰香如故{ep:02d}.mp4"
    tmp = SRC_DIR / f"兰香如故{ep:02d}.part.mp4"
    if dst.exists() and dst.stat().st_size > 50 * 1024 * 1024:
        d = duration(str(dst))
        if d >= MIN_DURATION:
            return f"第{ep:02d}集 已存在 {d:.0f}s"
        dst.unlink()
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-y",
           "-headers", UA, "-i", url, "-c", "copy", "-movflags", "+faststart", str(tmp)]
    for attempt in range(1, 4):
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 50 * 1024 * 1024:
            d = duration(str(tmp))
            if d >= MIN_DURATION:
                size_mb = tmp.stat().st_size / 1048576
                tmp.replace(dst)
                return (f"第{ep:02d}集 完成 用{time.time() - t0:.0f}s "
                        f"大小{size_mb:.0f}MB 时长{d:.1f}s")
            err = f"时长不足 {d:.1f}s"
        else:
            err = r.stderr[-200:].strip()
        print(f"第{ep:02d}集 第{attempt}次失败: {err}", flush=True)
        time.sleep(2)
    return f"第{ep:02d}集 失败: {err}"


def main() -> None:
    SRC_DIR.mkdir(parents=True, exist_ok=True)
    urls = get_urls()
    have = {ep_number(p) for p in SRC_DIR.glob("*.mp4")
            if "_去广告" not in p.name and "_广告报告" not in p.name and ".part." not in p.name}
    todo = sorted(ep for ep in urls if ep not in have)
    print(f"共 {len(urls)} 集，已有 {len(have & set(urls))} 集，待下载 {len(todo)} 集: {todo}", flush=True)
    exe = get_ffmpeg()
    failed: list[int] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = {pool.submit(download_one, ep, urls[ep], exe): ep for ep in todo}
        for fut in concurrent.futures.as_completed(futs):
            ep = futs[fut]
            try:
                msg = fut.result()
            except Exception as exc:  # noqa: BLE001
                msg = f"第{ep:02d}集 异常: {exc}"
                failed.append(ep)
            if "失败" in msg:
                failed.append(ep)
            print(msg, flush=True)
    print(f"下载结束，失败: {sorted(set(failed))}", flush=True)


if __name__ == "__main__":
    main()
