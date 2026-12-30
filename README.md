# search-scrape-server

DuckDuckGo を用いて検索し、取得したページの本文を Markdown として返すシンプルなスクレイプサーバーです。

* FastAPI ベースの HTTP API
* Playwright による JS 必須ページ対応（オプション）
* 同一ドメイン並列制限
* Bot / rate limit / 非200レスポンスの一時キャッシュ
* Docker + uv によるシンプルな起動

---

# 機能

* 検索 → ページ取得 → 本文抽出 → Markdown 変換
* POST `/search` で検索と本文取得を一括実行
* POST `/list` で検索結果の一覧のみ取得
* POST `/page` で指定URLの本文のみ取得
* DuckDuckGo 検索
* HTTP fetch → 必要に応じて Playwright 昇格（薄いHTML・Markdownに加え、403なども再取得）
* 本文抽出に trafilatura のMarkdown出力を直接使用し、失敗時はヒューリスティックにフォールバック
* JavaScript必須のシェルページしか取れなかった場合はエラー扱い
* Playwright のブラウザプロセスと context を再利用し、Cookie等を永続化
* Bot / 429 / 503 などは一時キャッシュして再アクセスしない
* 同一ドメインの並列アクセス制限

対象:

* テキストページのみ
* PDF / 動画 / 画像は扱いません
* 本文中のリンクは Markdown に保持しますが、リンクを辿るクロールはしません

# Docker 起動

## build

```bash
docker build -t search-scrape-server .
```

## run

```bash
docker run --rm -p 8000:8000 search-scrape-server
```

---

# API

## POST /search

クエリで検索し、取得した各ページの本文を Markdown で返します。

### request

```json
{
  "q": "python httpx tutorial",
  "k": 5,
  "region": "jp-jp",
  "language": "en",
  "time_range": "m",
  "enable_browser": true
}
```

| field          | type   | description                           |
| -------------- | ------ | ------------------------------------- |
| q              | string | 検索クエリ                                 |
| k              | int    | 取得件数（1–50）                            |
| region         | string | DuckDuckGo region（default: `jp-jp`）    |
| language       | string | 言語ヒント（エンジン依存、省略可）                     |
| time_range     | string | any / d / w / m / y                   |
| enable_browser | bool   | Playwright 昇格を許可（default: `true`）       |

---

### response

```json
{
  "query": "python httpx tutorial",
  "k": 5,
  "docs": [
    {
      "url": "https://example.com/...",
      "title": "Example",
      "markdown": "# ..."
    }
  ]
}
```

* `docs`: 取得に成功したページの本文（Markdown）
* 取得できなかったページは結果に含まれません
* 取得対象のページが1件も取得できなかった場合は HTTP 500（検索結果自体が0件の場合は空の `docs` を返します）

---

## POST /list

検索結果の一覧（URL・タイトル・スニペット）のみを返します。
`/search` からページ本文の取得を除いたエンドポイントです。

### request

```json
{
  "q": "python httpx tutorial",
  "k": 5,
  "region": "jp-jp",
  "language": "en",
  "time_range": "m"
}
```

| field      | type   | description                        |
| ---------- | ------ | ---------------------------------- |
| q          | string | 検索クエリ                              |
| k          | int    | 取得件数（1–50）                         |
| region     | string | DuckDuckGo region（default: `jp-jp`） |
| language   | string | 言語ヒント（エンジン依存、省略可）                  |
| time_range | string | any / d / w / m / y                |

---

### response

```json
{
  "query": "python httpx tutorial",
  "k": 5,
  "results": [
    {
      "rank": 1,
      "title": "Example",
      "url": "https://example.com/...",
      "snippet": "...",
      "published_date": "2026-12-01"
    }
  ]
}
```

| field          | type          | description                            |
| -------------- | ------------- | -------------------------------------- |
| rank           | int           | 検索結果の順位                                |
| title          | string        | ページタイトル                                |
| url            | string        | ページURL                                 |
| snippet        | string \| null | スニペット（取得できない場合は `null`）                 |
| published_date | string \| null | 公開日（取得できない場合は `null`）                  |

検索先への送信回数が上限を超えた場合は HTTP 429、`Retry-After` ヘッダー、
`{"detail": {"code": "SEARCH_LOCAL_RATE_LIMITED", "message": "..."}}` を返します。
この上限は `/list` と `/search` で共有されます。

---

## POST /page

URL を直接指定してページの本文を取得し、Markdown で返します。
複数の URL はカンマ区切りで指定できます。

### request

```json
{
  "urls": "https://example.com/a,https://example.com/b"
}
```

| field | type   | description                     |
| ----- | ------ | ------------------------------- |
| urls  | string | 取得するURL（カンマ区切りで複数指定可）            |

---

### response

一部の URL が取得できなかった場合も HTTP 200 を返し、
成功した本文を `docs`、失敗した内容を `errors` に返します。

```json
{
  "docs": [
    {
      "url": "https://example.com/a",
      "title": "Example",
      "markdown": "# ..."
    }
  ],
  "errors": [
    {
      "url": "https://example.com/b",
      "code": "UPSTREAM_ACCESS_DENIED",
      "status_code": 403,
      "message": "access denied (upstream may be blocking automated access)"
    }
  ]
}
```

| field           | type   | description                                                |
| --------------- | ------ | ---------------------------------------------------------- |
| docs            | array  | 取得に成功したページ（`url`, `title`, `markdown`）                       |
| errors          | array  | 取得に失敗したページ（`url`, `code`, `status_code`, `message`）        |
| errors[].code   | string | 失敗理由のコード（例: `PAGE_NOT_FOUND`, `UPSTREAM_ACCESS_DENIED`）      |

すべての URL の取得に失敗した場合は、HTTP エラーステータスと以下の形式で返します。

```json
{
  "detail": {
    "code": "PAGE_FETCH_FAILED",
    "message": "Failed to fetch 1 of 1 requested page(s).",
    "errors": [
      {
        "url": "https://example.com/b",
        "code": "PAGE_NOT_FOUND",
        "status_code": 404,
        "message": "not found"
      }
    ]
  }
}
```

---

# curl examples

```bash
curl -X POST http://localhost:8000/search \
  -H "content-type: application/json" \
  -d '{
    "q": "python httpx tutorial",
    "k": 5
  }'
```

```bash
curl -X POST http://localhost:8000/list \
  -H "content-type: application/json" \
  -d '{
    "q": "python httpx tutorial",
    "k": 5
  }'
```

```bash
curl -X POST http://localhost:8000/page \
  -H "content-type: application/json" \
  -d '{
    "urls": "https://example.com/a,https://example.com/b"
  }'
```

---

# 環境変数

任意。

| variable               | default   | description   |
| ---------------------- | --------- | ------------- |
| GLOBAL_CONCURRENCY     | 8         | 全体並列数         |
| PER_DOMAIN_CONCURRENCY | 2         | 同一ドメイン並列数     |
| NEG_CACHE_DIR          | .negcache | 非200キャッシュ保存先  |
| NEG_CACHE_TTL_S        | 1800      | キャッシュ有効時間     |
| FETCH_TIMEOUT_S        | 20        | fetch timeout |
| MIN_MARKDOWN_CHARS     | 400       | 最低本文サイズ       |
| MIN_HTML_CHARS_FOR_ESCALATION | 2000 | Playwrightへ昇格するHTML文字数の閾値 |
| USER_AGENT             | Chrome相当 | HTTP取得・ブラウザ共通のUser-Agent |
| ACCEPT_LANGUAGE        | ja,en-US;q=0.9,en;q=0.8 | HTTP取得・ブラウザ共通のAccept-Language |
| BROWSER_LOCALE         | ja-JP     | ブラウザのlocale |
| BROWSER_WAIT_UNTIL     | domcontentloaded | ページ読み込み待機条件（commit / domcontentloaded / load / networkidle） |
| BROWSER_NETWORK_IDLE_TIMEOUT_MS | 3000 | networkidleを待つ上限（ミリ秒） |
| BROWSER_WAIT_SELECTOR  | article, main, [role='main'] | 本文コンテナを待つセレクタ（空で無効） |
| BROWSER_WAIT_SELECTOR_TIMEOUT_MS | 2000 | 本文コンテナを待つ上限（ミリ秒） |
| BROWSER_EXTRA_WAIT_MS  | 250       | 読み込み後の追加待機（ミリ秒） |
| BROWSER_ESCALATE_STATUSES | 403     | このHTTPステータスはPlaywrightで再取得（カンマ区切り、空で無効） |
| BROWSER_STATE_PATH     | .browser-state.json | Playwrightのstorage state（Cookie等）保存先（空で無効） |
| EXTRACT_INCLUDE_LINKS  | true      | 本文中のリンクをMarkdownに残すか |
| BRAVE_SEARCH_API_KEY   | 未設定    | DuckDuckGo 失敗時に使用する Brave Search API キー |
| SEARCH_REQUESTS_PER_MINUTE | 30 | 検索先への送信回数の上限（1分間、1以上） |

`BROWSER_STATE_PATH` に保存される storage state には Cookie や localStorage が含まれます。取り扱いには注意してください。
`BROWSER_ESCALATE_STATUSES` の既定値は `403` です。429 はレート制限なので対象外にしていますが、Cloudflare の 503 なども試したい場合は `403,503` のように指定できます。

`BRAVE_SEARCH_API_KEY` は環境変数、または起動ディレクトリの `.env` に設定できます（`.env.example` 参照）。
既存の環境変数が `.env` より優先されます。Docker では `--env-file .env` を指定してください。
DuckDuckGo が失敗した場合、キーが設定されていれば Brave にフォールバックします。
Brave の検索は1回につき最大20件で、`k` が20を超えても最大20件です。
Brave API の利用にはアカウントと利用料金の確認が必要です。
検索先への送信回数は `/list` と `/search` で共有し、DuckDuckGo と Brave への各リクエストをそれぞれ1回と数えます。
上限を超えた場合は HTTP 429 と `SEARCH_LOCAL_RATE_LIMITED`、再試行までの秒数を示す `Retry-After` ヘッダーを返します。
制限はプロセス内で管理されるため、複数ワーカーや複数コンテナ間では共有されません。

例:

```bash
docker run -p 8000:8000 \
  -e GLOBAL_CONCURRENCY=4 \
  -e PER_DOMAIN_CONCURRENCY=1 \
  search-scrape-server
```

---

# ローカル実行（Dockerなし）

uv を使用します。

## uv install

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## install dependencies

```bash
uv sync
uv run playwright install
```

## run

```bash
uv run uvicorn main:app --reload
```

---

# 動作概要

```
client
  ↓ POST /search : 検索 → 本文取得
  ↓ POST /list   : 検索のみ
  ↓ POST /page   : 指定URLの本文取得
server
  ↓ DuckDuckGo search          (/search, /list)
  ↓ fetch (httpx)              (/search, /page)
     ↓ 403など → playwrightで再取得
     ↓ bot / non-200 → cache → skip
     ↓ HTML ok → extract
     ↓ small → playwright escalation
  ↓ markdown convert
  ↓ response
```

---

# キャッシュ

以下がキャッシュされます:

* 429
* 503
* 403（Playwright再取得も失敗した場合）/ bot detection
* network error

保存先:

```
.negcache/
```

TTL 経過後は再アクセス可能になります。一部の URL だけ失敗した場合も、失敗した URL はこの対象になります。
