# mdxcli

mdx I の REST API を操作するコマンドラインツール（`mdx` コマンド）。
研究室での共同利用を前提に、他人の VM を誤って操作しない仕組みを備える。

```
mdx configure                        # 最初に 1 回。トークンとプロジェクトを設定する

mdx vm create                        # 質問に答えて VM を作る
mdx vm login suzuki-gpu01            # SSH でログイン（必要なら起動し、DNAT と ACL も作る）
mdx vm ssh-configure suzuki-gpu01    # SSH の準備だけをして、ssh コマンドを表示
mdx vm init suzuki-gpu01             # 自分の初期設定スクリプト（~/.mdxcli/init.sh）を VM で実行
mdx vm alias suzuki-gpu01 train      # 自分だけの名前を付ける

mdx vm up suzuki-gpu01               # 起動
mdx vm down suzuki-gpu01             # 停止して CPU・GPU とグローバル IP を解放（ディスクは残る）
mdx vm destroy suzuki-gpu01          # VM をディスクごと削除

mdx vm list                          # 自分の VM とプロジェクト全体の台数（--all で全員の VM）
mdx project points                   # 残りポイントと残り時間
mdx project users                    # プロジェクトのメンバー
```

ほかのコマンドは `mdx --help` と `mdx vm --help` で見られる。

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

To complete commands and VM names with Tab (bash, zsh, fish):

```
mdx completion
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

状態: 読み取り、VM の作成・起動・再起動・停止・休止、SSH でのログイン、初期設定は本物の mdx で確認済み。質問形式での作成、GPU の VM、クローン、削除などは未確認（[SPEC.md](docs/SPEC.md) §9）。

## License

[MIT](LICENSE)
