# ベンチマークとプロファイルの計算キャッシュ修正案

実装状況：benchmark と tracing に適用済み。sampling は、準備処理をサンプルから除外する方式の検証と実装が残っている。

## 測定条件

同じケース列を繰り返すと、前の反復で保存された手牌分解結果を次の反復が利用できる。修正後は、**各計測バッチの最初のケース**で手牌分解キャッシュが空であり、各ケースが新しく構築した入力を受け取ることを測定条件とする。同じバッチ内で自然に発生するキャッシュヒットは計測に含める。

[参照ツール](../references/benchmark/run.py) に合わせ、計算を実行するプロセス内で、対象バッチの前に次を行う。

1. 現在の依存版で LRU キャッシュを持つ `HandDivider._divide_hand_impl` の `cache_clear()` を呼ぶ。この非公開 API への依存は validator 内の一か所に置く。
2. 選択済みケースから `prepare_calls` で入力を構築し直す。これで、以前使った `Meld` などのインスタンスに保存された計算結果も持ち越さずに済む。
3. `gc.collect()` を実行した後に計測を始める。入力構築、キャッシュクリア、GC は計算時間から除外する。

## 経路別の修正箇所

| 経路 | 現在の動作 | 修正内容 |
| --- | --- | --- |
| [benchmark_worker.py](../packages/validator/src/validator/benchmark_worker.py) | サンプルごとに新しいプロセスを使うが、同じケースでウォームアップしてから、プロセス内のキャッシュを保持したまま計時する。入力は既に再構築している。 | ウォームアップ用と計時用の両バッチで上記の準備を行う。計時用の準備を終えてから既存の `measure_batch` に渡す。 |
| [profiling.py](../packages/validator/src/validator/profiling.py) の tracing | 事前検証と同じプロセスで入力を再構築するため、検証で温まった手牌分解キャッシュが残る。 | 検証成功後に上記の準備を行い、その後で `_collect_tracing` を呼ぶ。準備処理を経過時間にも `profile.pstats` にも含めない。 |
| [sampling_worker.py](../packages/validator/src/validator/sampling_worker.py) の sampling | ウォームアップと入力安定性チェックに使った呼び出しを、指定時間に達するまで繰り返す。入力と手牌分解キャッシュの両方が再利用される。 | 選択済みケースを反復側に渡し、**2回目以降も毎回**上記の準備を行う。各 `run_batch` の経過時間だけを合算し、その合計で `--min-seconds` 到達を判定する。入力を反復間で再利用しなくなるので、その再利用のための安定性チェックも見直す。 |

### sampling の収集範囲

[sampling_profile.py](../packages/validator/src/validator/sampling_profile.py) はワーカーの準備完了後に Tachyon をアタッチし、終了まで連続収集する。このため、ワーカーのタイマーを区切るだけでは、2回目以降の入力構築や GC も HTML のサンプルに入る。計算バッチ専用のフレームを設け、そのフレームを含むスタックだけを出力対象にする方法を検討する。採用前に、使用中の Tachyon でスタックを選別して HTML を生成できることを確認する。選別できない場合は、バッチごとに収集区間を分けて集約する方式を検証する。`sample_count` には最終出力に含めたサンプル数を記録する。

## 結果への記録と検証

- [benchmark.py](../packages/validator/src/validator/benchmark.py) と [profiling.py](../packages/validator/src/validator/profiling.py) の `summary.json` で、`settings.cache` にバッチ開始前のクリアを明記する。sampling の `reuse_inputs` と `warmup_batches` も実際の動作に合わせる。`gc_enabled` は自動 GC の状態なので、明示的な収集の有無とは区別する。[仕様](reference.md) と [CLI の README](../packages/validator/README.md) に測定条件を記載し、旧結果と新結果を識別できるようにする。
- [ベンチマークテスト](../packages/validator/tests/test_benchmark.py) と [プロファイルテスト](../packages/validator/tests/test_profiling.py) では、ウォームアップまたは事前検証でキャッシュに載る小さな scoring ケースを使う。計測バッチの入口でキャッシュが空であること、同一バッチ内ではクリアされないこと、準備が計時・トレースの外で終わることを確認する。速度差を合否条件にしない。
- [sampling ワーカーのテスト](../packages/validator/tests/test_sampling_worker.py) では、時計を制御して少なくとも2バッチを実行する。各回の入力が新しく、キャッシュが空で始まり、準備時間が終了判定に加算されないことを確認する。収集側では計算・準備の両スタックを含む例を用い、HTML とサンプル数が計算区間に対応することを確認する。
