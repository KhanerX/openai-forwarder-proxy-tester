# OpenAI Forwarder Proxy Tester

Tiny Python script to benchmark an OpenAI-compatible forwarder/proxy by calling:

- STT: `POST /v1/audio/transcriptions` using `gpt-4o-transcribe`
- TTS: `POST /v1/audio/speech` using `gpt-4o-mini-tts`

It reports whether each call succeeded and how long it took.

Also collects network stability metrics while the test runs:

- ICMP ping packet loss + RTT stats (if `ping` is available and ICMP is allowed)
- TCP connect “loss” (connection failure rate) + RTT stats to `ip:port`

## Setup

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## Usage

Put your OpenAI key in the environment (optional if your forwarder injects it):

```bash
export OPENAI_API_KEY="..."
```

Run against your forwarder:

```bash
python proxy_test.py \
  --ip 1.2.3.4 \
  --port 19001 \
  --secret "YOUR_FORWARDER_SECRET" \
  --audio ./test.mp3
```

If your forwarder uses HTTPS:

```bash
python proxy_test.py --ip 1.2.3.4 --port 19001 --secret "..." --audio ./test.mp3 --scheme https
```

Tune network sampling interval (default 1s):

```bash
python proxy_test.py --ip 1.2.3.4 --port 19001 --secret "..." --audio ./test.mp3 --net-interval 0.5
```

## Notes

- Your `--audio` file should be at least ~2 minutes.
- Outputs a TTS MP3 to `./out/tts_<timestamp>.mp3`.
- Writes network time series logs to `./out/net_*_<timestamp>.jsonl`.
