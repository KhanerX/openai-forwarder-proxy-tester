#!/usr/bin/env python3
import argparse
import json
import os
import sys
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


def _now_tag() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def _headers(secret: str, api_key: str | None) -> dict:
    h = {
        "x-forwarder-secret": secret,
    }
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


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
        out_dir=Path("out"),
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

    return 0 if (stt.ok and tts.ok) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
