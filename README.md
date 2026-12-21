# meme-deviation-monitor

Hyperliquid の34銘柄（ミーム15銘柄＋ZEC［2026-12-21に上場廃止のPNUTと入れ替え］＋XMR/PONS/NEAR/LIT/PUMP/ONDO/UNI/EIGEN＋TAO/UMA/JUP/ETHFI/JTO/STX/MET/BIO/BSV/IO）について、5分足MA5からの乖離率を監視し、
条件を満たしたらシグナルをWebhookへ送るだけのモニターです（売買は行いません）。

- エントリー: 乖離率 ±3.0% 以上（逆張り）／利確: ±1.0% 以内／損切り: 約定価格から5%（2026-12-21に8%から変更）
- GitHub Actions で動作。`monitor.yml` は15分ごとに起動し、1回あたり約55分ループ（40秒周期）して終了します。`concurrency` で次の実行が待機するため、ほぼ連続で動きます。
- ポジション状態はHyperliquidから毎周期読み取ります（状態ファイルなし）。
- `keepalive.yml` が月1回空コミットを作り、60日無活動によるスケジュール停止を防ぎます。
- Python標準ライブラリのみ。

## 設定（Repository secrets）

| 名前 | 内容 |
|---|---|
| `WEBHOOK_URL` | シグナルの送信先URL |
| `WEBHOOK_SECRET` | Webhookの認証トークン（Bearer） |
| `HL_USER` | ポジションを読み取るHyperliquidアドレス |

秘密情報はコードに含めていません。

## ローカルでの確認

```
HL_USER=0x... WEBHOOK_URL=dummy python3 monitor.py --once --dry-run
```
