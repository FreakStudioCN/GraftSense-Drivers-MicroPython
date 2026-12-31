# Python env   : CPython 3.10+ / PC
# -*- coding: utf-8 -*-
# @Time    : 2026/11/06
# @Author  : 赵岩松
# @File    : pc_live_plot.py
# @Description : PC端四路实时曲线、指标统计与安全退出录屏工具
# @License : MIT

"""Standalone PC recorder for Python 3.10+. Install matplotlib numpy pillow pyserial mpremote.
Requires FFmpeg with libx264 on PATH.
Uploads the library and selected single-file experiment; explicit --run moves motors."""

__version__ = "1.1.0"
__author__ = "赵岩松"
__license__ = "MIT"
__platform__ = "CPython 3.10+ / PC"

# ======================================== 导入相关模块 ========================================
import argparse
import hashlib
import csv
import json
import queue
import subprocess
import threading
import time
from pathlib import Path
import matplotlib.pyplot as plt
import numpy as np
from PIL import Image
from statistics import mean, pstdev
from contextlib import contextmanager

# ======================================== 全局变量 ========================================
ROOT = Path(__file__).resolve().parents[1]
COLUMNS = ["phase", "period_ms", "elapsed_ms"] + [f"target{i}" for i in range(1, 5)] + [f"rpm{i}" for i in range(1, 5)]
COLUMNS += [f"pwm{i}" for i in range(1, 5)] + ["voltage", "loop_us", "i2c_us", "pid_us", "previous_print_us", "control_dt_ms"]


# ======================================== 功能函数 ========================================
def response_metrics(rows: list, motor: int) -> dict:
    active = [row for row in rows if row[3 + motor] != 0]
    if not active:
        return {}
    target = active[0][3 + motor]
    if any(row[3 + motor] != target for row in active):
        raise ValueError("Expected one step from zero to a constant target")
    times = [(row[2] - active[0][2]) / 1000 for row in active]
    values = [row[7 + motor] for row in active]
    band = abs(target) * 0.05
    outside = [i for i, value in enumerate(values) if abs(value - target) > band]
    candidate = outside[-1] + 1 if outside else 0
    settling = times[candidate] if candidate < len(times) and times[-1] - times[candidate] >= 1 else None
    direction = 1 if target > 0 else -1
    tail = [value for t, value in zip(times, values) if t >= max(0, times[-1] - 2)]
    return dict(
        target=float(target),
        overshoot_pct=round(max(0, max(direction * v for v in values) - abs(target)) / abs(target) * 100, 2),
        settling_s=settling,
        mean_tail_rpm=round(mean(tail), 3),
        std_tail_rpm=round(pstdev(tail), 3),
        band_rpm=band,
    )


def last_reference_segment(rows: list, motor: int) -> list:
    """Select the latest contiguous constant-reference segment for step metrics."""
    if not rows:
        return []
    target = rows[-1][3 + motor]
    if not target:
        return []
    start = len(rows) - 1
    while start > 0 and rows[start - 1][3 + motor] == target:
        start -= 1
    return rows[start:]


@contextmanager
def capture_cleanup(
    cancelled: object,
    worker: object,
    recorder: object,
    close_plot: callable,
    interrupt: callable,
    errors: list,
    status_path: Path,
    join_timeout: float = 5,
) -> object:
    """Request stop on every exit; preserve a primary exception over cleanup errors.

    A joined worker only confirms host cleanup finished, not physical motor state.
    Serial disconnection or cleanup failure must remain visible in errors/status.
    """
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        cancelled.set()
        try:
            interrupt()
        except Exception as exc:
            errors.append("Stop notification: " + str(exc))
        try:
            if worker.ident is not None:
                worker.join(join_timeout)
        except Exception as exc:
            errors.append("Worker join: " + str(exc))
        joined = not worker.is_alive()
        if not joined:
            errors.append("Worker stop cleanup timed out; device stop is unconfirmed")
        try:
            if recorder.stdin is not None:
                recorder.stdin.close()
        except Exception as exc:
            errors.append("Video pipe close: " + str(exc))
        try:
            if recorder.wait(timeout=5) != 0:
                errors.append("Video encoder failed")
        except subprocess.TimeoutExpired:
            try:
                recorder.terminate()
                recorder.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    recorder.kill()
                    recorder.wait(timeout=2)
                except Exception as exc:
                    errors.append("Video kill: " + str(exc))
            except Exception as exc:
                errors.append("Video terminate: " + str(exc))
        except Exception as exc:
            errors.append("Video shutdown: " + str(exc))
        finally:
            try:
                close_plot()
            except Exception as exc:
                errors.append("Plot shutdown: " + str(exc))
            try:
                status_path.write_text(json.dumps(dict(cancel_requested=True, worker_joined=joined, errors=list(errors)), indent=2), encoding="utf-8")
            except Exception as exc:
                errors.append("Shutdown status write: " + str(exc))
        if errors and not failed:
            raise RuntimeError(errors)


def ensure_lib(transport: object) -> None:
    if not transport.fs_exists("/lib"):
        transport.fs_mkdir("/lib")
    elif not transport.fs_isdir("/lib"):
        raise NotADirectoryError("Device /lib exists but is not a directory")


# ======================================== 自定义类 ========================================
# ======================================== 初始化配置 ========================================
# ======================================== 主程序 ========================================
def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile",
        choices=(
            "performance_profile",
            "tuning_profile",
            "realtime_audit",
            "i2c_benchmark",
            "switch_benchmark",
            "single_motor_pid_demo",
            "four_motor_pid_demo",
        ),
        default="performance_profile",
    )
    parser.add_argument("--reuse", action="store_true", help="reuse already verified device libraries; upload experiment scripts only")
    parser.add_argument("--port", default="COM8")
    parser.add_argument("--baud", type=int, default=921600)
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--out", type=Path, default=Path("pid-results"))
    parser.add_argument("--run", action="store_true", help="deploy and move motors; required")
    args = parser.parse_args()
    public_example = args.profile in ("single_motor_pid_demo", "four_motor_pid_demo")
    minimum = 10 if args.profile in ("i2c_benchmark", "switch_benchmark") else 5
    if not minimum <= args.seconds <= 20:
        parser.error(f"Duration must be {minimum}..20 seconds")
    if not args.run:
        parser.error("Use --run only after preparing the connected motor bench")
    args.out.mkdir(parents=True, exist_ok=False)
    events = queue.Queue()
    done = threading.Event()
    cancelled = threading.Event()
    errors = []
    rows = []
    device_stats = {}
    configs = {}
    motor_configs = {}
    encoder_config = {}
    startup_i = {}
    bus_configs = {}
    active_transport = {}

    def worker_body() -> None:
        from mpremote.transport_serial import SerialTransport

        transport = None
        pending = bytearray()
        with (args.out / "serial.log").open("wb") as log:

            def consume(chunk: bytes) -> None:
                log.write(chunk)
                log.flush()
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _, rest = pending.partition(b"\n")
                    pending[:] = rest
                    text = line.decode(errors="replace").strip("\r\x04")
                    if text.startswith("D,"):
                        values = list(map(float, text[2:].split(",")))
                        if len(values) == len(COLUMNS):
                            events.put(values)
                    elif text:
                        if text.startswith("META,motor_shaft_ppr="):
                            encoder_config.update(dict(field.split("=", 1) for field in text.split(",")[1:] if "=" in field))
                        if text.startswith("BUS_CONFIG,"):
                            fields = text.split(",")
                            bus_configs[int(fields[1])] = dict(frequency=int(fields[2]), mode=fields[3])
                        if text.startswith("STARTUP_I,"):
                            fields = text.split(",")
                            startup_i[int(fields[1])] = float(fields[2])
                        if text.startswith("MOTOR_CONFIG,") and text.count(",") == 6:
                            config = list(map(float, text.split(",")[1:]))
                            motor_configs.setdefault(int(config[0]), {})[int(config[1])] = config[2:]
                        if text.startswith("CONFIG,"):
                            config = list(map(float, text.split(",")[1:]))
                            configs[int(config[0])] = config[1:]
                        if text.startswith("TIMING,"):
                            data = list(map(int, text.split(",")[1:]))
                            device_stats[data[0]] = data[1:]
                        if not text.startswith("OBS,"):
                            print(text, flush=True)
                if cancelled.is_set():
                    raise KeyboardInterrupt("Plot closed")

            try:
                transport = SerialTransport(args.port, baudrate=args.baud)
                transport.serial.write_timeout = 1
                transport.enter_raw_repl(soft_reset=False)
                ensure_lib(transport)
                backup = args.out / "device-backup"
                backup.mkdir()
                uploaded = args.out / "uploaded-source"
                uploaded.mkdir()
                sources = ([] if args.reuse else list((ROOT / "code").glob("*.py"))) + [ROOT / "examples" / (args.profile + ".py")]
                for source in sources:
                    if cancelled.is_set():
                        raise KeyboardInterrupt("Upload cancelled")
                    if source.name == "main.py":
                        continue
                    dest = "/lib/" + source.name
                    if transport.fs_exists(dest):
                        (backup / source.name).write_bytes(transport.fs_readfile(dest))
                    (uploaded / source.name).write_bytes(source.read_bytes())
                    transport.fs_writefile(dest, source.read_bytes())
                    if transport.fs_readfile(dest) != source.read_bytes():
                        raise RuntimeError("Upload verify failed: " + source.name)
                commit = None
                try:
                    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
                    if revision.returncode == 0:
                        commit = revision.stdout.strip()
                except OSError:
                    pass  # 独立下载示例时无需安装Git；仍保留逐文件上传散列。
                manifest = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in uploaded.glob("*.py")}
                (args.out / "source-manifest.json").write_text(json.dumps({"commit": commit, "uploaded_sha256": manifest}, indent=2))
                print("Upload verified. Starting in 15 seconds.", flush=True)
                if cancelled.wait(15):
                    raise KeyboardInterrupt("Plot closed before motion")
                code = "import sys\n"
                code += "for n in ('single_motor_pid_demo','four_motor_pid_demo','switch_benchmark','direction_switch','i2c_strategies','i2c_benchmark','board_setup','performance_profile','tuning_profile','realtime_audit','realtime_audit_light','timing_audit','pca9685','motor','encoder','pid','motor_controller','voltage_monitor','bus_dc_motor'):\n if n in sys.modules: del sys.modules[n]\n if n in globals(): del globals()[n]\n"
                code += "import gc; gc.collect()\n"
                code += f"import {args.profile}\n{args.profile}.run(True,{args.seconds})\n"
                # 先登记串口，发送阻塞时主线程也能请求中断。
                active_transport["running"] = transport
                if cancelled.is_set():
                    raise KeyboardInterrupt("Plot closed before command dispatch")
                transport.exec_raw_no_follow(code)
                if cancelled.is_set():
                    raise KeyboardInterrupt("Plot closed during command dispatch")
                _, error = transport.follow(timeout=10, data_consumer=consume)
                if error:
                    raise RuntimeError(error.decode(errors="replace"))
            except BaseException as exc:
                errors.append(str(exc))
            finally:
                active_transport.pop("running", None)
                if transport is not None:
                    try:
                        transport.serial.write(b"\x03\x03")
                        transport.enter_raw_repl(soft_reset=False)
                        transport.exec(
                            "from machine import I2C,Pin\ni=I2C(0,scl=Pin(9),sda=Pin(10),freq=400000)\ntry:\n i.writeto_mem(0x4f,0,b'\\x20')\n for c in range(8): i.writeto_mem(0x4f,6+4*c,b'\\x00\\x00\\x00\\x10')\n off=i.readfrom_mem(0x4f,6,32)==b'\\x00\\x00\\x00\\x10'*8\n print('OUTPUTS_OFF_READBACK',off)\n if not off: raise RuntimeError('Motor output readback mismatch')\nfinally:\n if hasattr(i,'deinit'): i.deinit()",
                            data_consumer=lambda b: log.write(b),
                        )
                    except BaseException as exc:
                        errors.append("Emergency stop: " + str(exc))
                    finally:
                        transport.close()
                done.set()

    def worker() -> None:
        try:
            worker_body()
        except BaseException as exc:
            errors.append("Worker: " + str(exc))
        finally:
            done.set()

    def interrupt() -> None:
        transport = active_transport.get("running")
        if transport is not None:
            transport.serial.write(b"\x03\x03")

    plt.rcParams.update({"font.size": 11})
    fig, axes = plt.subplots(2, 2, figsize=(14, 9), dpi=100)
    fig.canvas.mpl_connect("close_event", lambda event: cancelled.set())
    fig.canvas.manager.set_window_title("Motor PID - live measured response")
    fig.subplots_adjust(top=0.87, bottom=0.16, hspace=0.35, wspace=0.23)
    info = fig.text(0.05, 0.04, "Uploading and verifying current device modules...", fontsize=11)
    lines = []
    labels = []
    for i, ax in enumerate(axes.flat):
        ax.set(title=f"M{i + 1}: target vs measured", xlabel="Time in phase (s)", ylabel="RPM", ylim=(-100, 100), xlim=(0, args.seconds + 1))
        ax.grid(alpha=0.25)
        (target,) = ax.plot([], [], "--", color="#e17c20", label="Target")
        (actual,) = ax.plot([], [], color="#147eb8", lw=1.3, label="Measured (raw)")
        ax.legend(loc="lower right")
        lines.append((target, actual))
        labels.append(ax.text(0.02, 0.96, "Waiting for data", transform=ax.transAxes, va="top", fontsize=10))
    title = fig.suptitle("4-motor PID: live serial plot | gains only roughly adjusted", fontsize=15)
    recorder = subprocess.Popen(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-s",
            "1400x900",
            "-r",
            "5",
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(args.out / "live-plot.mp4"),
        ],
        stdin=subprocess.PIPE,
    )
    worker_thread = threading.Thread(target=worker, daemon=True)
    with capture_cleanup(cancelled, worker_thread, recorder, lambda: plt.close(fig), interrupt, errors, args.out / "shutdown.json"):
        worker_thread.start()
        plt.show(block=False)
        count = 0
        record_start = time.monotonic()
        with (args.out / "samples.csv").open("w", newline="") as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(COLUMNS)
            while not done.is_set() or not events.empty():
                tick = time.monotonic()
                while not events.empty():
                    row = events.get_nowait()
                    rows.append(row)
                    writer.writerow(row)
                csvfile.flush()
                if not plt.fignum_exists(fig.number):
                    # 立即进入 capture_cleanup，由它通知停机并限时等待工作线程。
                    raise KeyboardInterrupt("Plot closed")
                if rows:
                    phase = rows[-1][0]
                    selected = [r for r in rows if r[0] == phase]
                    a = np.asarray(selected)
                    mode = (
                        "cached PWM + explicit 80 ms speed window"
                        if phase == 5
                        else ("cached repeated PWM writes" if phase == 4 else "original PWM writes")
                    )
                    if public_example:
                        title.set_text(f"BusDCMotor public example: {args.profile} | stage {int(phase)}")
                    elif args.profile == "performance_profile":
                        title.set_text(f"Phase {int(phase)}/5 | {a[-1, 1]:.0f} ms control | {mode}")
                    elif args.profile in ("i2c_benchmark", "switch_benchmark"):
                        title.set_text(f"I2C case {int(phase)} | {bus_configs.get(int(phase), 'Bus configuration unavailable')}")
                    else:
                        title.set_text(f"Per-motor PI tuning: phase {int(phase)} | see gains in each panel")
                    for i, (target, actual) in enumerate(lines):
                        target.set_data(a[:, 2] / 1000, a[:, 3 + i])
                        actual.set_data(a[:, 2] / 1000, a[:, 7 + i])
                        gains = motor_configs.get(int(phase), {}).get(i + 1)
                        if public_example:
                            actual.set_label(f"Measured (raw, {a[-1, 1]:.0f} ms period)")
                        elif args.profile == "performance_profile":
                            actual.set_label("Measured (80ms window)" if phase == 5 else "Measured (raw)")
                        elif gains:
                            actual.set_label(f"Measured ({gains[3]:.0f}ms window)")
                        else:
                            actual.set_label("Measured (window unavailable)")
                        axes.flat[i].get_legend().get_texts()[1].set_text(actual.get_label())
                        m = response_metrics(last_reference_segment(selected, i), i)
                        if m:
                            steady = f"{m['settling_s']:.2f}s" if m["settling_s"] is not None else "not settled in +/-5% band"
                            labels[i].set_text(
                                f"Observed overshoot: {m['overshoot_pct']:.1f}%\nSettling: {steady}\n"
                                + (
                                    ("P/I/D/period (ms): " if public_example else "P/I/D/window (ms): ") + str(gains)
                                    if gains
                                    else "Motor configuration unavailable"
                                )
                            )
                        else:
                            labels[i].set_text("Zero target: overshoot and settling not applicable")
                    costs = np.mean(a[-min(50, len(a)) :, 16:20], axis=0) / 1000
                    prints = a[-50:, 19]
                    prints = prints[prints >= 0]
                    print_time = f"{np.mean(prints) / 1000:.3f} ms" if prints.size else "N/A"
                    feedback_note = (
                        "Phase 5 uses an explicit 80ms speed window; phases 1-4 use raw feedback. Timing includes profiling overhead."
                        if args.profile == "performance_profile"
                        else "Tuning uses the explicitly labelled speed window in every phase."
                    )
                    info.set_text(
                        f"USB serial requested: {args.baud} | I2C: see case title | Gains: see panel configuration\n"
                        f"4-loop update {costs[0]:.3f} ms | I2C {costs[1]:.3f} ms | PID {costs[2]:.3f} ms | previous serial print {print_time}\n"
                        + feedback_note
                    )
                    if public_example:
                        info.set_text(
                            f"Public BusDCMotor.update wall time {costs[0]:.3f} ms | previous print {print_time} | requested baud {args.baud}\n"
                            f"Raw feedback at {a[-1, 1]:.0f} ms nominal period; I2C/PID not separately profiled (-1 in CSV means unmeasured).\n"
                            "Online target reversal preserves motion between stages; zero/explicit-stop stages are separate cases."
                        )
                fig.canvas.draw()
                w, h = fig.canvas.get_width_height(physical=True)
                frame = Image.frombuffer("RGBA", (w, h), fig.canvas.buffer_rgba(), "raw", "RGBA", 0, 1)
                payload = frame.resize((1400, 900)).tobytes()
                target_frames = max(count + 1, int((time.monotonic() - record_start) * 5))
                for _ in range(target_frames - count):
                    recorder.stdin.write(payload)
                count = target_frames
                plt.pause(max(0.001, 0.2 - (time.monotonic() - tick)))
        summary = {}
        for phase in sorted({int(r[0]) for r in rows}):
            selected = [r for r in rows if r[0] == phase]
            a = np.asarray(selected)
            summary[phase] = dict(
                period_ms=a[-1, 1], samples=len(a), motors=[response_metrics(last_reference_segment(selected, i), i) for i in range(4)]
            )
            summary[phase]["timing_ms"] = {}
            for col, name in enumerate(COLUMNS[16:20], 16):
                values = a[a[:, col] >= 0, col] / 1000
                summary[phase]["timing_ms"][name.removesuffix("_us") + "_ms"] = (
                    dict(mean=float(np.mean(values)), p95=float(np.percentile(values, 95)), max=float(np.max(values)))
                    if values.size
                    else None
                )
            dt = a[a[:, 20] >= 0, 20]
            summary[phase]["actual_period_ms"] = (
                dict(mean=float(np.mean(dt)), p95=float(np.percentile(dt, 95)), max=float(np.max(dt))) if dt.size else None
            )
            if phase in device_stats:
                st = device_stats[phase]
                summary[phase]["all_control_cycles"] = dict(
                    count=st[0],
                    loop_mean_ms=st[1] / st[0] / 1000,
                    i2c_mean_ms=st[2] / st[0] / 1000,
                    pid_mean_ms=st[3] / st[0] / 1000,
                    loop_max_ms=st[4] / 1000,
                    i2c_max_ms=st[5] / 1000,
                    pid_max_ms=st[6] / 1000,
                    actual_period_mean_ms=st[7] / st[0],
                    actual_period_max_ms=st[8],
                    late_cycles_over_2ms=st[9],
                    print_mean_ms=st[10] / max(1, st[12]) / 1000,
                    print_max_ms=st[11] / 1000,
                )
        (args.out / "summary.json").write_text(
            json.dumps(
                dict(
                    phases=summary,
                    configs=configs,
                    bus_configs=bus_configs,
                    response_metrics_scope="latest_constant_reference_segment",
                    motor_configs=motor_configs,
                    encoder_config=encoder_config,
                    startup_i_percent=startup_i,
                    errors=errors,
                    video_frames=count,
                ),
                indent=2,
            ),
            encoding="utf-8",
        )
        fig.savefig(args.out / "last-phase.png")
        print(json.dumps(summary), flush=True)
        if errors:
            raise RuntimeError(errors)


if __name__ == "__main__":
    main()
