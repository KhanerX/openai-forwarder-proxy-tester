#!/usr/bin/env python3
import argparse
import json
import os
import socket
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests


@dataclass
class CallResult:
    ok: bool
    status_code: int | None
    seconds: float
    error: str | None
    extra: dict


@dataclass
class NetSample:
    t_monotonic: float
    ok: bool
    rtt_ms: float | None
    error: str | None


@dataclass
class NetSummary:
    kind: str
    samples: int
    ok: int
    fail: int
    loss_pct: float
    rtt_min_ms: float | None
    rtt_avg_ms: float | None
    rtt_p50_ms: float | None
    rtt_p90_ms: float | None
    rtt_max_ms: float | None
    rtt_std_ms: float | None
    max_consecutive_failures: int
    out_path: str | None


def _now_tag() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def _headers(secret: str, api_key: str | None) -> dict:
    h = {
        "x-forwarder-secret": secret,
    }
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if p <= 0:
        return float(sorted_vals[0])
    if p >= 100:
        return float(sorted_vals[-1])
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return float(sorted_vals[f])
    d0 = sorted_vals[f] * (c - k)
    d1 = sorted_vals[c] * (k - f)
    return float(d0 + d1)


def _summarize_samples(kind: str, samples: list[NetSample], out_path: Path | None) -> NetSummary:
    ok = sum(1 for s in samples if s.ok)
    fail = len(samples) - ok
    loss_pct = (fail / len(samples) * 100.0) if samples else 100.0

    rtts = [float(s.rtt_ms) for s in samples if s.ok and s.rtt_ms is not None]
    rtts_sorted = sorted(rtts)
    rtt_min = min(rtts_sorted) if rtts_sorted else None
    rtt_max = max(rtts_sorted) if rtts_sorted else None
    rtt_avg = (sum(rtts_sorted) / len(rtts_sorted)) if rtts_sorted else None
    rtt_p50 = _percentile(rtts_sorted, 50) if rtts_sorted else None
    rtt_p90 = _percentile(rtts_sorted, 90) if rtts_sorted else None
    rtt_std = statistics.pstdev(rtts_sorted) if len(rtts_sorted) >= 2 else None

    max_consec = 0
    cur = 0
    for s in samples:
        if s.ok:
            cur = 0
        else:
            cur += 1
            if cur > max_consec:
                max_consec = cur

    return NetSummary(
        kind=kind,
        samples=len(samples),
        ok=ok,
        fail=fail,
        loss_pct=loss_pct,
        rtt_min_ms=rtt_min,
        rtt_avg_ms=rtt_avg,
        rtt_p50_ms=rtt_p50,
        rtt_p90_ms=rtt_p90,
        rtt_max_ms=rtt_max,
        rtt_std_ms=rtt_std,
        max_consecutive_failures=max_consec,
        out_path=str(out_path) if out_path else None,
    )


class TcpProbeMonitor:
    def __init__(self, host: str, port: int, interval_s: float, timeout_s: float, out_dir: Path):
        self._host = host
        self._port = port
        self._interval_s = interval_s
        self._timeout_s = timeout_s
        self._stop = threading.Event()
        self._samples: list[NetSample] = []
        self._lock = threading.Lock()
        self._out_dir = out_dir
        self._out_path = out_dir / f"net_tcp_{_now_tag()}.jsonl"
        self._thread = threading.Thread(target=self._run, name="tcp-probe-monitor", daemon=True)

    def start(self) -> None:
        self._out_dir.mkdir(parents=True, exist_ok=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=max(1.0, self._timeout_s))

    def samples(self) -> list[NetSample]:
        with self._lock:
            return list(self._samples)

    def out_path(self) -> Path:
        return self._out_path

    def _append(self, s: NetSample) -> None:
        with self._lock:
            self._samples.append(s)
        with self._out_path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "t_monotonic": s.t_monotonic,
                        "ok": s.ok,
                        "rtt_ms": s.rtt_ms,
                        "error": s.error,
                    },
                    ensure_ascii=True,
                )
                + "\n"
            )

    def _run(self) -> None:
        next_t = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            if now < next_t:
                time.sleep(min(0.2, next_t - now))
                continue

            t0 = time.monotonic()
            try:
                sock = socket.create_connection((self._host, self._port), timeout=self._timeout_s)
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                sock.close()
                rtt_ms = (time.monotonic() - t0) * 1000.0
                self._append(NetSample(t_monotonic=t0, ok=True, rtt_ms=rtt_ms, error=None))
            except Exception as e:
                self._append(NetSample(t_monotonic=t0, ok=False, rtt_ms=None, error=str(e)))

            next_t = next_t + self._interval_s


class IcmpPingMonitor:
    def __init__(self, host: str, interval_s: float, out_dir: Path):
        self._host = host
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._samples: list[NetSample] = []
        self._lock = threading.Lock()
        self._out_dir = out_dir
        self._out_path = out_dir / f"net_icmp_{_now_tag()}.jsonl"
        self._thread = threading.Thread(target=self._run, name="icmp-ping-monitor", daemon=True)
        self._enabled: bool = True
        self._disabled_reason: str | None = None

    def start(self) -> None:
        self._out_dir.mkdir(parents=True, exist_ok=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def enabled(self) -> bool:
        return self._enabled

    def disabled_reason(self) -> str | None:
        return self._disabled_reason

    def samples(self) -> list[NetSample]:
        with self._lock:
            return list(self._samples)

    def out_path(self) -> Path:
        return self._out_path

    def _append(self, s: NetSample) -> None:
        with self._lock:
            self._samples.append(s)
        with self._out_path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "t_monotonic": s.t_monotonic,
                        "ok": s.ok,
                        "rtt_ms": s.rtt_ms,
                        "error": s.error,
                    },
                    ensure_ascii=True,
                )
                + "\n"
            )

    def _run(self) -> None:
        cmd = [
            "ping",
            "-O",
            "-i",
            str(self._interval_s),
            self._host,
        ]

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as e:
            self._enabled = False
            self._disabled_reason = f"failed to start ping: {e}"
            return

        assert proc.stdout is not None
        try:
            while not self._stop.is_set():
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue

                t0 = time.monotonic()
                s = line.strip()

                if " time=" in s:
                    # e.g. "64 bytes from 1.2.3.4: icmp_seq=1 ttl=... time=23.4 ms"
                    try:
                        part = s.split(" time=", 1)[1]
                        num = part.split(" ", 1)[0]
                        rtt_ms = float(num)
                        self._append(NetSample(t_monotonic=t0, ok=True, rtt_ms=rtt_ms, error=None))
                    except Exception:
                        self._append(NetSample(t_monotonic=t0, ok=True, rtt_ms=None, error=None))
                elif "no answer yet" in s or "Destination Host Unreachable" in s:
                    self._append(NetSample(t_monotonic=t0, ok=False, rtt_ms=None, error=s))

        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass


def test_transcribe(
    *,
    base_url: str,
    secret: str,
    api_key: str | None,
    audio_path: Path,
    timeout_s: float,
    verify_tls: bool,
) -> CallResult:
    url = f"{base_url}/audio/transcriptions"
    headers = _headers(secret, api_key)

    t0 = time.monotonic()
    try:
        with audio_path.open("rb") as f:
            files = {
                "file": (audio_path.name, f, "audio/mpeg"),
            }
            data = {
                "model": "gpt-4o-transcribe",
            }
            resp = requests.post(
                url,
                headers=headers,
                data=data,
                files=files,
                timeout=(10, timeout_s),
                verify=verify_tls,
            )
        dt = time.monotonic() - t0

        extra: dict = {"url": url}
        if resp.headers.get("content-type", "").startswith("application/json"):
            try:
                payload = resp.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                text = payload.get("text")
                if isinstance(text, str):
                    extra["text_preview"] = text[:200]
                extra["json_keys"] = sorted(payload.keys())
                if not resp.ok:
                    extra["error_json"] = payload

        if resp.ok:
            return CallResult(ok=True, status_code=resp.status_code, seconds=dt, error=None, extra=extra)

        return CallResult(
            ok=False,
            status_code=resp.status_code,
            seconds=dt,
            error=f"HTTP {resp.status_code}: {resp.text[:500]}",
            extra=extra,
        )

    except Exception as e:
        dt = time.monotonic() - t0
        return CallResult(ok=False, status_code=None, seconds=dt, error=str(e), extra={"url": url})


def test_tts(
    *,
    base_url: str,
    secret: str,
    api_key: str | None,
    out_dir: Path,
    timeout_s: float,
    verify_tls: bool,
) -> CallResult:
    url = f"{base_url}/audio/speech"
    headers = _headers(secret, api_key)
    headers["Content-Type"] = "application/json"

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"tts_{_now_tag()}.mp3"

    payload = {
        "model": "gpt-4o-mini-tts",
        "voice": "alloy",
        "format": "mp3",
        "input": "This is a proxy latency test for text to speech.",
    }

    t0 = time.monotonic()
    try:
        with requests.post(
            url,
            headers=headers,
            data=json.dumps(payload),
            timeout=(10, timeout_s),
            verify=verify_tls,
            stream=True,
        ) as resp:
            dt_headers = time.monotonic() - t0

            if not resp.ok:
                body = resp.text
                dt = time.monotonic() - t0
                return CallResult(
                    ok=False,
                    status_code=resp.status_code,
                    seconds=dt,
                    error=f"HTTP {resp.status_code}: {body[:500]}",
                    extra={"url": url, "time_to_headers_s": dt_headers},
                )

            nbytes = 0
            with out_path.open("wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 64):
                    if not chunk:
                        continue
                    f.write(chunk)
                    nbytes += len(chunk)

        dt = time.monotonic() - t0
        return CallResult(
            ok=True,
            status_code=200,
            seconds=dt,
            error=None,
            extra={
                "url": url,
                "time_to_headers_s": dt_headers,
                "out_path": str(out_path),
                "bytes": nbytes,
            },
        )

    except Exception as e:
        dt = time.monotonic() - t0
        return CallResult(ok=False, status_code=None, seconds=dt, error=str(e), extra={"url": url})


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Benchmark an OpenAI forwarder/proxy (STT + TTS).")
    p.add_argument("--ip", required=True, help="Forwarder IP or hostname")
    p.add_argument("--port", required=True, type=int, help="Forwarder port")
    p.add_argument("--scheme", default="http", choices=["http", "https"], help="http or https")
    p.add_argument("--secret", required=True, help="Value for header x-forwarder-secret")
    p.add_argument("--audio", required=True, help="Path to an audio file (mp3 recommended; >= ~2 minutes)")
    p.add_argument(
        "--api-key",
        default=None,
        help="OpenAI API key (optional; defaults to env OPENAI_API_KEY if set)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Read timeout seconds for each request (default: 300)",
    )
    p.add_argument(
        "--net-interval",
        type=float,
        default=1.0,
        help="Seconds between network samples (default: 1.0)",
    )
    p.add_argument(
        "--no-verify-tls",
        action="store_true",
        help="Disable TLS certificate verification (https only)",
    )
    args = p.parse_args(argv)

    audio_path = Path(args.audio).expanduser().resolve()
    if not audio_path.exists():
        print(f"ERROR: audio file not found: {audio_path}", file=sys.stderr)
        return 2

    api_key = args.api_key or os.getenv("OPENAI_API_KEY")
    base_url = f"{args.scheme}://{args.ip}:{args.port}/v1"
    verify_tls = not args.no_verify_tls

    out_dir = Path("out")

    tcp_mon = TcpProbeMonitor(
        host=args.ip,
        port=args.port,
        interval_s=args.net_interval,
        timeout_s=3.0,
        out_dir=out_dir,
    )
    icmp_mon = IcmpPingMonitor(
        host=args.ip,
        interval_s=args.net_interval,
        out_dir=out_dir,
    )

    tcp_mon.start()
    icmp_mon.start()

    print("Target")
    print(f"  base_url: {base_url}")
    print(f"  audio:    {audio_path}")
    print(f"  auth:     {'OPENAI_API_KEY set' if api_key else 'no Authorization header'}")
    print("")

    stt = test_transcribe(
        base_url=base_url,
        secret=args.secret,
        api_key=api_key,
        audio_path=audio_path,
        timeout_s=args.timeout,
        verify_tls=verify_tls,
    )
    print("STT (gpt-4o-transcribe)")
    print(f"  ok:     {stt.ok}")
    print(f"  status: {stt.status_code}")
    print(f"  time_s: {stt.seconds:.3f}")
    if stt.extra.get("text_preview"):
        print(f"  text:   {stt.extra['text_preview']}")
    if stt.error:
        print(f"  error:  {stt.error}")
    print("")

    tts = test_tts(
        base_url=base_url,
        secret=args.secret,
        api_key=api_key,
        out_dir=out_dir,
        timeout_s=args.timeout,
        verify_tls=verify_tls,
    )
    print("TTS (gpt-4o-mini-tts)")
    print(f"  ok:     {tts.ok}")
    print(f"  status: {tts.status_code}")
    print(f"  time_s: {tts.seconds:.3f}")
    if "time_to_headers_s" in tts.extra:
        print(f"  ttfb_s: {float(tts.extra['time_to_headers_s']):.3f}")
    if tts.extra.get("out_path"):
        print(f"  file:   {tts.extra['out_path']} ({tts.extra.get('bytes')} bytes)")
    if tts.error:
        print(f"  error:  {tts.error}")

    icmp_mon.stop()
    tcp_mon.stop()

    icmp_samples = icmp_mon.samples() if icmp_mon.enabled() else []
    tcp_samples = tcp_mon.samples()
    icmp_summary = _summarize_samples("icmp_ping", icmp_samples, icmp_mon.out_path() if icmp_samples else None)
    tcp_summary = _summarize_samples("tcp_connect", tcp_samples, tcp_mon.out_path() if tcp_samples else None)

    print("")
    print("Network")
    if icmp_mon.enabled():
        print(f"  icmp_loss_pct: {icmp_summary.loss_pct:.1f} ({icmp_summary.fail}/{icmp_summary.samples})")
        if icmp_summary.rtt_avg_ms is not None:
            print(
                f"  icmp_rtt_ms:   avg={icmp_summary.rtt_avg_ms:.1f} p50={icmp_summary.rtt_p50_ms:.1f} p90={icmp_summary.rtt_p90_ms:.1f} std={icmp_summary.rtt_std_ms:.1f}"
            )
        print(f"  icmp_log:      {icmp_summary.out_path or 'n/a'}")
    else:
        print(f"  icmp_ping:     disabled ({icmp_mon.disabled_reason()})")

    print(f"  tcp_loss_pct:  {tcp_summary.loss_pct:.1f} ({tcp_summary.fail}/{tcp_summary.samples})")
    if tcp_summary.rtt_avg_ms is not None:
        print(
            f"  tcp_rtt_ms:    avg={tcp_summary.rtt_avg_ms:.1f} p50={tcp_summary.rtt_p50_ms:.1f} p90={tcp_summary.rtt_p90_ms:.1f} std={tcp_summary.rtt_std_ms:.1f}"
        )
    print(f"  tcp_max_fail:  {tcp_summary.max_consecutive_failures}")
    print(f"  tcp_log:       {tcp_summary.out_path or 'n/a'}")

    return 0 if (stt.ok and tts.ok) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
