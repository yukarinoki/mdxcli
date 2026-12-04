# mdxcli

mdx I の REST API を操作するコマンドラインツール（`mdx` コマンド）。
研究室での共同利用を前提に、他人の VM を誤って操作しない仕組みを備える。

```
mdx configure
mdx vm list            # 自分の VM ＋ プロジェクト全体の台数・稼働数
mdx vm shutdown shindo-gpu01 --wait
```

- 仕様書: [docs/SPEC.md](docs/SPEC.md)
- AI エージェント向けガイド: [docs/AI_USAGE.md](docs/AI_USAGE.md)

## インストール

```
uv venv && uv pip install -e '.[dev]'    # または: pip install -e .
.venv/bin/mdx --help
```

## テスト

```
.venv/bin/pytest
```

テストは偽の mdx API（`tests/conftest.py`）に対して動く。本物の API には接続しない。

状態: v1〜v3 をざっくり実装済み。本物の API での動作は未確認（SPEC.md §9）。
