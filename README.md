# CTF Agent

Autonomous CTF (Capture The Flag) solver that races multiple AI models against challenges in parallel. Built in a weekend, we used it to solve all 52/52 challenges and win **1st place at BSidesSF 2026 CTF**.

Built by [Veria Labs](https://verialabs.com), founded by members of [.;,;.](https://ctftime.org/team/222911) (smiley), the [#1 US CTF team on CTFTime in 2024 and 2025](https://ctftime.org/stats/2024/US). We build AI agents that find and exploit real security vulnerabilities for large enterprises.

## クイックスタート（日本語 / WSL環境）

WSL環境上で、ローカルモードにて自律エージェントの動作確認を行う手順です。

### 1. 事前準備
1. **WSL環境の準備**: WSLを起動し、プロジェクトのルートディレクトリに移動します。

2. **DockerとWSL of 連携**: WSL上で `docker ps` が通ることを確認します。権限エラーが発生する場合は、以下を実行してソケットファイルに権限を付与してください。
   ```bash
   sudo chmod 666 /var/run/docker.sock
   ```
3. **`uv`（パッケージマネージャー）のインストールと同期**:
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   source $HOME/.local/bin/env
   uv sync
   ```
4. **サンドボックス用Dockerイメージのビルド**:
   ```bash
   docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .
   ```
5. **APIキーの設定（2通りの方法）**:
   利用するLLMのAPIキーを設定します。以下のいずれかの方法で行ってください。

   * **方法1: `.env` ファイルに記述する（推奨・永続的）**
     プロジェクトのルートに `.env` ファイルを作成し、使用するキーを入力します。
     ```bash
     cp .env.example .env
     ```
     `.env` ファイルを開き、キーを記述します。
     （例: `GEMINI_API_KEY=AIzaSy...`, `OPENAI_API_KEY=sk-...`, `ANTHROPIC_API_KEY=sk-ant-...` 等）
   
   * **方法2: 実行時に直接コマンドラインから渡す（一時的）**
     実行コマンドの前に直接環境変数を記述して渡します（詳細は次のステップを参照）。

### 2. ローカルでのテスト実行方法
ローカルに配置した問題（例: `challenges/test-easy`）に対して、特定のモデルを指定して実行します。APIキーの設定方法に合わせてコマンドを選択してください。

* **方法1: `.env` ファイルを使用する場合**
  ```bash
  uv run ctf-solve --local --challenge challenges/test-easy --models google/gemini-3-flash-preview -v
  ```

* **方法2: コマンドラインで直接APIキーを渡す場合**
  ```bash
  GEMINI_API_KEY="あなたのAPIキー" uv run ctf-solve --local --challenge challenges/test-easy --models google/gemini-3-flash-preview -v
  ```
  *(※OpenAIの場合は `OPENAI_API_KEY="sk-..."`、Anthropicの場合は `ANTHROPIC_API_KEY="sk-..."` に置き換えてください)*
* **注意点**: 
  * スペースを含むディレクトリ名（例: `template copy`）を指定する場合は、`--challenge "challenges/template copy"` のようにダブルクォーテーションで囲んでください。
  * エージェントは大量のAPIリクエストを連続で送信するため、無料枠（Free Tier）のAPIキーではすぐに **429（ RESOURCE_EXHAUSTED）** 等の制限エラーに達する場合があります。その際は有料プラン（従量課金設定）のキーを使用するか、別プロバイダのモデルへの切り替えを検討してください。

## Results

| Competition | Challenges Solved | Result |
|-------------|:-:|--------|
| **BSidesSF 2026** | 52/52 (100%) | **1st place ($1,500)** |

The agent solves challenges across all categories — pwn, rev, crypto, forensics, web, and misc.

## How It Works

A **coordinator** LLM manages the competition while **solver swarms** attack individual challenges. Each swarm runs multiple models simultaneously — the first to find the flag wins.

```
                        +-----------------+
                        |  CTFd Platform  |
                        +--------+--------+
                                 |
                        +--------v--------+
                        |  Poller (5s)    |
                        +--------+--------+
                                 |
                        +--------v--------+
                        | Coordinator LLM |
                        | (Claude/Codex)  |
                        +--------+--------+
                                 |
              +------------------+------------------+
              |                  |                  |
     +--------v--------+ +------v---------+ +------v---------+
     | Swarm:          | | Swarm:         | | Swarm:         |
     | challenge-1     | | challenge-2    | | challenge-N    |
     |                 | |                | |                |
     |  Opus (med)     | |  Opus (med)    | |                |
     |  Opus (max)     | |  Opus (max)    | |     ...        |
     |  GPT-5.4        | |  GPT-5.4       | |                |
     |  GPT-5.4-mini   | |  GPT-5.4-mini  | |                |
     |  GPT-5.3-codex  | |  GPT-5.3-codex | |                |
     +--------+--------+ +--------+-------+ +----------------+
              |                    |
     +--------v--------+  +-------v--------+
     | Docker Sandbox  |  | Docker Sandbox |
     | (isolated)      |  | (isolated)     |
     |                 |  |                |
     | pwntools, r2,   |  | pwntools, r2,  |
     | gdb, python...  |  | gdb, python... |
     +-----------------+  +----------------+
```

Each solver runs in an isolated Docker container with CTF tools pre-installed. Solvers never give up — they keep trying different approaches until the flag is found.

## Quick Start

```bash
# Install
uv sync

# Build sandbox image
docker build -f sandbox/Dockerfile.sandbox -t ctf-sandbox .

# Configure credentials
cp .env.example .env
# Edit .env with your API keys and CTFd token

# Run against a CTFd instance
uv run ctf-solve \
  --ctfd-url https://ctf.example.com \
  --ctfd-token ctfd_your_token \
  --challenges-dir challenges \
  --max-challenges 10 \
  -v
```

## Coordinator Backends

```bash
# Claude SDK coordinator (default)
uv run ctf-solve --coordinator claude ...

# Codex coordinator (GPT-5.4 via JSON-RPC)
uv run ctf-solve --coordinator codex ...
```

## Solver Models

Default model lineup (configurable in `backend/models.py`):

| Model | Provider | Notes |
|-------|----------|-------|
| Claude Opus 4.6 (medium) | Claude SDK | Balanced speed/quality |
| Claude Opus 4.6 (max) | Claude SDK | Deep reasoning |
| GPT-5.4 | Codex | Best overall solver |
| GPT-5.4-mini | Codex | Fast, good for easy challenges |
| GPT-5.3-codex | Codex | Reasoning model (xhigh effort) |

## Sandbox Tooling

Each solver gets an isolated Docker container pre-loaded with CTF tools:

| Category | Tools |
|----------|-------|
| **Binary** | radare2, GDB, objdump, binwalk, strings, readelf |
| **Pwn** | pwntools, ROPgadget, angr, unicorn, capstone |
| **Crypto** | SageMath, RsaCtfTool, z3, gmpy2, pycryptodome, cado-nfs |
| **Forensics** | volatility3, Sleuthkit (mmls/fls/icat), foremost, exiftool |
| **Stego** | steghide, stegseek, zsteg, ImageMagick, tesseract OCR |
| **Web** | curl, nmap, Python requests, flask |
| **Misc** | ffmpeg, sox, Pillow, numpy, scipy, PyTorch, podman |

## Features

- **Multi-model racing** — multiple AI models attack each challenge simultaneously
- **Auto-spawn** — new challenges detected and attacked automatically
- **Coordinator LLM** — reads solver traces, crafts targeted technical guidance
- **Cross-solver insights** — findings shared between models via message bus
- **Docker sandboxes** — isolated containers with full CTF tooling
- **Operator messaging** — send hints to running solvers mid-competition

## Configuration

Copy `.env.example` to `.env` and fill in your keys:

```bash
cp .env.example .env
```

```env
CTFD_URL=https://ctf.example.com
CTFD_TOKEN=ctfd_your_token
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...
GEMINI_API_KEY=...
```

All settings can also be passed as environment variables or CLI flags.

## Requirements

- Python 3.14+
- Docker
- API keys for at least one provider (Anthropic, OpenAI, Google)
- `codex` CLI (for Codex solver/coordinator)
- `claude` CLI (bundled with claude-agent-sdk)

## Acknowledgements

- [es3n1n/Eruditus](https://github.com/es3n1n/Eruditus) — CTFd interaction and HTML helpers in `pull_challenges.py`
