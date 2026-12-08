# mdxcli

mdx I の REST API を操作するコマンドラインツール（`mdx` コマンド）。
研究室での共同利用を前提に、他人の VM を誤って操作しない仕組みを備える。

```
mdx configure
mdx vm login shindo-gpu01   # SSH でログイン（必要なら起動し、DNAT と ACL も作る）
mdx vm alias shindo-gpu01 train   # 自分だけの名前を付ける
mdx vm create          # 質問に答えて VM を作る
mdx vm init shindo-gpu01    # 自分の初期設定スクリプト（~/.mdxcli/init.sh）を VM で実行
mdx project points     # 残りポイントと残り時間
mdx vm list            # 自分の VM ＋ プロジェクト全体の台数・稼働数
mdx vm up shindo-gpu01      # 起動
mdx vm down shindo-gpu01    # 停止して CPU・GPU を解放（ディスクは残る）
```

- 仕様書: [docs/SPEC.md](docs/SPEC.md)
- AI エージェント向けガイド: [docs/AI_USAGE.md](docs/AI_USAGE.md)

## Installation

Requires Python 3.10+ and Git. Works on Linux, macOS and WSL (native Windows is not supported).

Install with [uv](https://docs.astral.sh/uv/):

```
uv tool install git+https://github.com/yukarinoki/mdxcli
```

Then set up your token:

```
mdx configure
```

If `mdx` is not found, run `uv tool update-shell` and reopen your terminal.

To upgrade or uninstall:

```
uv tool upgrade mdxcli
uv tool uninstall mdxcli    # keeps your settings and token in ~/.mdxcli/
```

[pipx](https://pipx.pypa.io/) users can run `pipx install git+https://github.com/yukarinoki/mdxcli` instead.

## 開発

```
git clone https://github.com/yukarinoki/mdxcli && cd mdxcli
uv venv && uv pip install -e '.[dev]'
uv tool install --editable .    # 手元のコードを mdx コマンドとして使う
.venv/bin/pytest
```

テストは偽の mdx API（`tests/conftest.py`）に対して動く。本物の API には接続しない。

状態: 読み取りと、VM の作成・起動・再起動・停止は本物の API で確認済み。クローンと削除は未確認（SPEC.md §9）。
