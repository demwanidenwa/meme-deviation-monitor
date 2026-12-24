# meme-deviation-monitor

Hyperliquid のメインPerps 120銘柄（monitor.py の COINS 参照。2026-12-23時点の24時間出来高上位100銘柄に、2026-12-25 03:48 JST時点で24時間出来高 $100,000 以上の追加銘柄を出来高上位から20銘柄追加）について、
**15分足MA5** からの乖離率を監視し、条件を満たしたらシグナルをWebhookへ送るだけのモニターです（売買は行いません）。

## ルール（2026-12-23〜：15分足・5%戻り確認型）

- ライブMA5 = (直近4本の確定15分足終値 + 現在値 allMids) / 5、乖離率 dev = (現在値 - MA5) / MA5 × 100
- エントリー（反転確認型・ノーポジ時）
  - dev > +5% でショート準備（armed_short）、dev < -5% でロング準備（armed_long）
  - armed_short の状態で +1% < dev <= +5% に戻ったら open_short
  - armed_long の状態で -5% <= dev < -1% に戻ったら open_long
  - armed のまま ±1% 以内（利確圏）まで一気に戻ったらエントリーせず armed を解除
  - PONS はロングのみ（open_short はスキップ）
- 利確: |dev| <= 1.0% で close_tp ／ 損切り: 約定価格から5%逆行で close_sl
- 起動時に直前の確定15分足の乖離が ±5% 超なら armed を初期セット（ジョブ切替直後の取りこぼし防止）

## 動作

- 起動時に120銘柄の直近15分足を candleSnapshot で取得（約3分、WeightBudget で API 制限内に制御）。
- 以降は allMids を5秒おきに取得して全銘柄を判定。15分足の切り替わり時は直前の最終 mid を確定終値として採用。
- clearinghouseState を30秒おきに取得して実建玉と同期。
- GitHub Actions で動作。1回あたり約55分ループして終了し、開始直後に次の1本を workflow_dispatch で待機列に入れる。
- ポジション状態はHyperliquidから読み取ります（状態ファイルなし）。
- Python標準ライブラリのみ。

## Webhook ペイロード

`{"coin", "signal", "price", "ma5", "dev_pct", "ts", "timeframe": "15m", "armed_peak_dev"}`
（armed_peak_dev は戻り確認エントリー時のピーク乖離率、それ以外は null）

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
python3 test_reversal.py
```
