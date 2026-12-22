# 通信契約(Android ↔ PC)— Source of Truth

PC 受信側(本リポジトリ)と将来の Android 送信側が共有する**唯一の仕様**。
両者はこのファイルに従う。変更時は `version` を上げ、双方を更新する。

- 契約バージョン: **1**
- 文字エンコード: UTF-8 / JSON
- 役割: **PC = サーバ(受信)**、**Android = クライアント(送信)**

## 到達(ネットワーク)
- Android は **自宅 LAN または WireGuard 経由**で PC の **IP:port** へ直接接続する。
- 外出先からは WireGuard のトンネル内を通す。**ブリッジのポートはインターネットへ公開しない**。
- PC 側 bind は `network_mode`(`local`=127.0.0.1 / `lan`=0.0.0.0 / `custom`=指定IP)で切替。
- TLS はアプリ層では行わない。アプリは平文 HTTP/WS(暗号化されるのは WireGuard のトンネル内のみ。
  LAN 内は平文なので、信頼できるネットワークで使う)。

## 認証
- 共有トークンによる多層防御。WS / HTTP とも:
  - ヘッダ `Authorization: Bearer <BRIDGE_TOKEN>`(推奨)
  - 補助として WS は `?token=<...>` クエリも許可
- 不一致は **拒否**(HTTP 401 / WS は close)。
- PC 側の `BRIDGE_TOKEN` が未設定(空)の場合は、**全て拒否**する(認証不要の `/ping` を除く)。

## ソース識別(重要)
- すべての presence は **`source_id`(必須)** を伴う。論理 stream の安定 ID。
  - 例: `"phone-music"`, `"phone-game"`, `"tasker-status"`。
  - **同一クライアントでも別 stream は別 `source_id`** にする(PC 側で個別に on/off・優先度管理される)。
- `source_name`(任意): GUI 表示名。未指定なら `source_id` を表示に使う。
- 1 つの WS 接続から **複数の `source_id`** を送ってよい。
- `source_id` 未指定時のフォールバック: `source_name` → 接続由来 ID。

> PC は受信した複数ソースから **1 つだけを Discord に表示**する(Discord は 1 プレゼンス枠)。
> どれを表示するかは PC 側の調停(優先度/pin)で決まる。詳細は [`DESIGN.md`](DESIGN.md)。

## 表示期限(`expires_at_ms`、任意)
- envelope の最上位に置く任意項目(`data` の中ではない)。エポック ms。WS / HTTP 共通。
- 指定した時刻まで、**再送なしで表示を保つ**。端末のスリープ等で再送が止まる場合に使う。
- 未指定なら、最後の受信から TTL(`ttl_seconds`、既定 30 秒)で失効する。
- TTL より短い値(過去の時刻を含む)は TTL まで延ばす。上限は受信から **3 時間**。
- 期限前でも、WS の切断や `clear` では**即失効**する。
- 期限は受信ごとに計算し直す。延長中に送る更新にも毎回付ける。
- 後方互換の任意項目のため、契約バージョンは 1 のまま。

---

## WebSocket(主経路)
エンドポイント: `GET /ws`(双方向・push 更新・切断検知で該当ソース失効)。

### Client → Server
```jsonc
// プレゼンス更新
{ "op": "presence", "kind": "generic" | "music",
  "source_id": "phone-music", "source_name": "Phone • Music",
  "seq": 12, "expires_at_ms": 1767225600000, // どちらも任意
  "data": { /* kind に対応する data。下記スキーマ参照 */ } }

// クリア(source_id 省略 = この接続の全ソース)
{ "op": "clear", "source_id": "phone-music" }

// キープアライブ
{ "op": "ping" }
```

### Server → Client
```jsonc
{ "op": "ready" }                       // 接続+認証 OK
{ "op": "ack", "seq": 12 }              // presence 受理
{ "op": "pong" }                        // ping 応答
{ "op": "error", "message": "reason" }  // 検証/認証エラー等
```

---

## HTTP(補助経路 / 単発更新)
すべて `Authorization: Bearer <token>` 必須。

| Method | Path | Body | 応答 |
|---|---|---|---|
| POST | `/presence` | `{ "kind", "source_id", "source_name"?, "expires_at_ms"?, "data" }` | `200 { "ok": true }` |
| POST | `/clear` | `{ "source_id"? }`(省略=全) | `200 { "ok": true }` |
| GET | `/health` | — | `{ "status":"ok", "discord":"connected"|"disconnected", "active_source": str|null }` |
| GET | `/ping` | —(**認証不要**) | `200 { "pong": true }` — 到達確認専用。状態情報は返さない |

---

## data スキーマ

### kind = "generic"(全フィールド任意、`details` か `state` のいずれかは必須)
| フィールド | 型 | 備考 / 制限 |
|---|---|---|
| `details` | string | 1行目。**≤128 文字**。1文字の値は PC 側で見えない文字を補って送る |
| `state` | string | 2行目。**≤128 文字**。1文字の値の扱いは `details` と同じ |
| `activity_type` | enum | `"playing"`(既定)/`"listening"`/`"watching"`/`"competing"` |
| `large_image` | string | アセットキー or 外部 https URL |
| `large_text` | string | ≤128 文字 |
| `small_image` | string | **アセットキー推奨**(URL 直渡しは不安定) |
| `small_text` | string | ≤128 文字 |
| `start_ms` | number | エポック ms。経過時間表示に使用 |
| `end_ms` | number | エポック ms。残り時間表示に使用 |
| `buttons` | array | `[{ "label": string(≤32), "url": "http(s)://..." }]`、**最大2** |
| `party` | object | `{ "size": int, "max": int }` |

### kind = "music"(音楽プリセット。PC 側が listening + 進捗バーへ整形)
| フィールド | 型 | 備考 |
|---|---|---|
| `title` | string | → `details` |
| `artist` | string | → `state` |
| `album` | string | → `large_text` |
| `artwork_url` | string | → `large_image`(外部 URL) |
| `duration_ms` | number | 曲の長さ |
| `position_ms` | number | 現在位置。`start=now-position`,`end=start+duration` を算出し**進捗バー**化 |
| `paused` | bool | true で timestamps 除去 / 一時停止アイコン |
| `app_name` | string | 送信元(任意) |
| `source_url` | string | 任意(ボタン等に利用可) |

> **進捗の更新方針**: 毎秒送らない。`start/end` を一度送れば Discord が経過を描画する。
> 曲変更・再生/一時停止・シーク時に送る。加えて、表示を保つには TTL(既定 30 秒)より短い間隔で
> 同じ内容を再送する(`ping` では延びない)。PC は内容が同じなら Discord へ送り直さない。

### 手動(manual)モードについて
`kind="manual"` は **PC 内部のソース**(GUI で編集)であり、**ネットワーク契約には現れない**。
Android からは送らない。詳細は [`DESIGN.md`](DESIGN.md) の「マッピング」を参照。

---

## エラー / 受理ルール
- 文字数超過: PC 側で切詰 or 拒否(実装方針は DESIGN 準拠)。`buttons` は **厳格検証**
  (個数 >2、`label`>32、URL が http(s) 以外は拒否)。
- レート: PC は **最小 15s 間隔**で Discord へ反映(超過分は合体)。送信側は高頻度送信を避ける。
- 切断: WS が切れると、その接続が供給したソースは失効(設定により即時 clear / TTL 経過で clear)。

## 送信例

WebSocket(音楽):
```json
{ "op": "presence", "kind": "music", "source_id": "phone-music",
  "source_name": "Phone • Music", "seq": 1,
  "data": { "title": "Strobe", "artist": "deadmau5", "album": "For Lack of a Better Name",
            "artwork_url": "https://example.com/art.jpg",
            "duration_ms": 634000, "position_ms": 42000, "paused": false } }
```

HTTP(汎用):
```bash
curl -X POST http://<PC-IP>:<port>/presence \
  -H "Authorization: Bearer <BRIDGE_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{ "kind": "generic", "source_id": "tasker-status",
        "data": { "details": "Working", "state": "Focus mode",
                  "activity_type": "playing", "large_image": "logo" } }'
```
