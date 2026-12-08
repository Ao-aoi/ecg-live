# kokolog リアルタイム モニタ (live_app)

PCのBluetoothからkokologに直接つなぎ、複数台の心拍・RiRを同時に逐次表示するアプリ。iPhoneは使わない。
`kokolog_live.exe` を1つ置いてダブルクリックするだけで動く(Python不要)。

## 使い方
1. 本体の電源を入れ、電極を付ける。他のアプリ(iPhoneの中継アプリ等)は閉じる(本体につなげるのは1つのプログラムだけ)
2. 「探す」(約8秒)。見つかった本体が左の一覧に出る
3. 「見つかった全台につなぐ」または、台を選んで「選んだ台につなぐ」。つなぐのは1台ずつ順番に行う
4. 台ごとに上=心拍(HR)、下=RiR。タイトルの色が状態(緑=受信中、橙=受信なし、赤=切断/失敗)。クリックで詳細(心電・HR・RiR・La)
5. 切れたら自動で再接続する。終了は右上の×(全台を切断してから終わる。強制終了すると本体が見えなくなり、電源の入れ直しが必要)
6. 「解析結果をCSV保存…」で台ごとのCSV(経過秒・RRI・HR・RiR・ΣRiR・La)を保存。生の心電は `%LOCALAPPDATA%\kokolog_live\data\` に自動保存(.raw: 8バイト時計+uint16×50 の繰り返し)

## 画面だけの確認(Bluetooth不要)
`kokolog_live.exe --demo 14` で合成データ14台を流す(`--speed 30` で30倍速)。

## 解析
RiR/ΣRiR/Laは 非公開リポジトリ ecg_test の `20260901_viewer.py` の UnevenFilter / MovAveFilter / FatigueEstimator をそのまま呼ぶ(無改変)。
R波検出と前処理は、直近10秒の窓で毎秒検出し約0.6秒遅れで確定する因果的な方式(①センサー瞬断の除外 ②短すぎる偽ピーク除去 ③異常RRIは直前の正常値を保持)。
既定は int_span=180 / valid_span=120 / sumrir_span=120 / hr0=60(従来ビューアと同じ)。

## 通信
心電(0011)の通知を受けるだけ。本体への書き込み(0041)は行わない。パケットは105バイト(先頭4バイト=本体時計[時][分][秒][1/256秒]+50点)。
時計の飛びで取りこぼしを検出し、そのぶん時間を進める(拍の時刻がずれない)。

## exe化
GitHub Actions `live-exe`(Windows)。PyInstaller版(速い)とNuitka版(約1時間)の両方を作る。
ビルド時だけ、非公開リポジトリ `Ao-aoi/ecg_test` の `20260901_viewer.py` を取り込み、`viewer_core.py` として無改変コピーして同梱する(このリポジトリには解析部のコードを置かない)。
取り込みには、ecg_test を読める fine-grained PAT(Contents: Read-only)をこのリポジトリの Secret `ECG_TEST_TOKEN` に登録する。
注意: 作ったexeには解析部が入る。公開リポジトリの Actions の成果物(artifact)は誰でも取得できるため、配布先を限りたい場合は exe をここに置かず、手元で `build_live.bat` で作って渡す。
