#!/usr/bin/env python3
"""1 秒ごとにメモリと cgroup v2 のユニット別統計を読み、最後に集計結果を表示する。

読み取り専用で動作し、root 権限は不要。ファイルの作成や外部コマンドの実行は行わない。
IP アドレス、ホスト名、コマンドライン引数は表示しない。
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import sys
import time

DEFAULT_SECONDS = 600
MIN_SECONDS = 1
MAX_SECONDS = 86400
TOP_UNITS = 15
MEMINFO_PATH = "/proc/meminfo"
SYSTEM_SLICE_PATH = "/sys/fs/cgroup/system.slice"
MIB = 1024.0


def parse_args(argv: list[str]) -> int:
    if len(argv) == 0:
        return DEFAULT_SECONDS
    if len(argv) == 1 and argv[0] in ("-h", "--help"):
        print("Usage: python3 -I watch-memory.py [seconds (1..86400, default 600)]")
        sys.exit(0)
    if len(argv) != 1:
        print(
            "Error: 引数は秒数を 1 つだけ指定してください（1〜86400、省略時は 600）。",
            file=sys.stderr,
        )
        sys.exit(2)
    raw = argv[0]
    if not raw.isascii() or not raw.isdigit():
        print(
            "Error: 秒数は 1〜86400 の整数で指定してください。",
            file=sys.stderr,
        )
        sys.exit(2)
    seconds = int(raw)
    if seconds < MIN_SECONDS or seconds > MAX_SECONDS:
        print(
            f"Error: 秒数は {MIN_SECONDS}〜{MAX_SECONDS} の範囲で指定してください。",
            file=sys.stderr,
        )
        sys.exit(2)
    return seconds


def read_meminfo() -> dict[str, int]:
    targets = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    values: dict[str, int] = {}
    with open(MEMINFO_PATH, "r", encoding="ascii", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                key = parts[0][:-1]
                if key in targets:
                    try:
                        values[key] = int(parts[1])
                    except ValueError:
                        continue
    return values


def read_kv_file(path: str, target_key: str) -> int | None:
    try:
        with open(path, "r", encoding="ascii", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] == target_key:
                    return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def scan_service_cgroups() -> dict[str, tuple[str, int | None, int | None]]:
    """system.slice 配下の *.service（system-*.slice 配下も含む）を読む。

    戻り値は {相対パス: (ユニット名, anon バイト数, oom_kill 累計値)}。
    """
    results: dict[str, tuple[str, int | None, int | None]] = {}
    if not os.path.isdir(SYSTEM_SLICE_PATH):
        return results

    def on_error(_err: OSError) -> None:
        return None

    for dirpath, dirnames, _filenames in os.walk(SYSTEM_SLICE_PATH, onerror=on_error):
        # 計測中にディレクトリが消えてもエラーにしない。
        service_dirs = [d for d in dirnames if d.endswith(".service")]
        if service_dirs:
            for d in service_dirs:
                full = os.path.join(dirpath, d)
                rel = os.path.relpath(full, SYSTEM_SLICE_PATH)
                anon = read_kv_file(os.path.join(full, "memory.stat"), "anon")
                oom_kill = read_kv_file(os.path.join(full, "memory.events"), "oom_kill")
                if anon is not None or oom_kill is not None:
                    results[rel] = (d, anon, oom_kill)
            # *.service の配下には降りない。
            dirnames[:] = [d for d in dirnames if not d.endswith(".service")]
    return results


def format_mib_from_kb(kb: int | None) -> str:
    if kb is None:
        return "不明"
    return f"{kb / MIB:.1f} MiB"


def format_mib_from_bytes(b: int) -> str:
    return f"{b / (MIB * MIB):.2f} MiB"


def format_utc(ts: datetime | None) -> str:
    if ts is None:
        return "不明"
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    duration = parse_args(sys.argv[1:])

    mem_total_kb: int | None = None
    start_avail_kb: int | None = None
    end_avail_kb: int | None = None
    min_avail_kb: int | None = None
    min_avail_time: datetime | None = None
    max_swap_used_kb = 0
    swap_seen = False

    max_anon_bytes: dict[str, int] = {}
    oom_delta_totals: dict[str, int] = {}
    prev_oom: dict[str, int] = {}
    samples = 0
    interrupted = False

    start_mono = time.monotonic()

    def take_sample(is_initial: bool) -> None:
        nonlocal mem_total_kb, start_avail_kb, end_avail_kb
        nonlocal min_avail_kb, min_avail_time
        nonlocal max_swap_used_kb, swap_seen
        nonlocal prev_oom, samples

        now_utc = datetime.now(timezone.utc)
        mem = read_meminfo()
        if mem_total_kb is None and "MemTotal" in mem:
            mem_total_kb = mem["MemTotal"]

        avail = mem.get("MemAvailable")
        if avail is not None:
            if start_avail_kb is None:
                start_avail_kb = avail
            end_avail_kb = avail
            if min_avail_kb is None or avail < min_avail_kb:
                min_avail_kb = avail
                min_avail_time = now_utc

        swap_total = mem.get("SwapTotal")
        swap_free = mem.get("SwapFree")
        if swap_total is not None and swap_free is not None:
            swap_seen = True
            swap_used = max(0, swap_total - swap_free)
            if swap_used > max_swap_used_kb:
                max_swap_used_kb = swap_used

        cgroups = scan_service_cgroups()
        current_oom: dict[str, int] = {}
        for rel, (unit_name, anon, oom_kill) in cgroups.items():
            if anon is not None:
                prev_max = max_anon_bytes.get(unit_name)
                if prev_max is None or anon > prev_max:
                    max_anon_bytes[unit_name] = anon
            if oom_kill is not None:
                current_oom[rel] = oom_kill
                if not is_initial:
                    prev_val = prev_oom.get(rel, 0)
                    # 前より小さい値になったら作り直されたとみなし、その値をそのまま足す。
                    delta = oom_kill - prev_val if oom_kill >= prev_val else oom_kill
                    if delta > 0:
                        oom_delta_totals[unit_name] = oom_delta_totals.get(unit_name, 0) + delta

        prev_oom = current_oom
        samples += 1

    try:
        take_sample(is_initial=True)
        end_mono = start_mono + duration
        next_tick = start_mono + 1.0
        while True:
            now_mono = time.monotonic()
            if now_mono >= end_mono:
                break
            sleep_for = min(next_tick, end_mono) - now_mono
            if sleep_for > 0:
                time.sleep(sleep_for)
            take_sample(is_initial=False)
            next_tick += 1.0
            # 読み取りに 1 秒以上かかったときも、続けて読まずに 1 秒待つ。
            now_mono = time.monotonic()
            if next_tick <= now_mono:
                next_tick = now_mono + 1.0
    except KeyboardInterrupt:
        interrupted = True

    elapsed = max(0.0, time.monotonic() - start_mono)

    if samples == 0:
        print("計測結果を取得できませんでした。")
        return 130 if interrupted else 1

    print("=== メモリ監視の結果 ===")
    suffix = "（Ctrl+C で中断）" if interrupted else ""
    print(f"計測した秒数: {elapsed:.1f} 秒（取得回数: {samples} 回）{suffix}")
    print(f"メモリの合計 (MemTotal): {format_mib_from_kb(mem_total_kb)}")
    print(
        f"空きの最小 (MemAvailable): {format_mib_from_kb(min_avail_kb)} "
        f"({format_utc(min_avail_time)})"
    )
    print(f"開始時の空き (MemAvailable): {format_mib_from_kb(start_avail_kb)}")
    print(f"終了時の空き (MemAvailable): {format_mib_from_kb(end_avail_kb)}")
    if swap_seen:
        print(f"スワップ使用量の最大: {format_mib_from_kb(max_swap_used_kb)}")
    else:
        print("スワップ使用量の最大: 不明")
    print()

    print(f"=== anon の最大が大きいユニット（上位 {TOP_UNITS} 件） ===")
    top_anon = sorted(max_anon_bytes.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_UNITS]
    if top_anon:
        for unit_name, anon_bytes in top_anon:
            print(f"{format_mib_from_bytes(anon_bytes):>12}  {unit_name}")
    else:
        print("取得できませんでした")
    print()

    print("=== 計測中に強制終了（oom_kill）があったユニット ===")
    killed = sorted(oom_delta_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    if killed:
        for unit_name, count in killed:
            print(f"{count:>6} 回  {unit_name}")
    else:
        print("なし")

    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
