# 表4的复现与续跑

在仓库根目录打开可见的 PowerShell，依次执行以下命令。第一条读取表2的七个混合实例，正式输出目录为 `JMS-version/results/table4_objectives_20261201`。第二条独立恢复 D3 的 300 秒单线程工期搜索。第三条校对 SCIP 终止日志并将 D3 证据写入表4账本。

```powershell
& .\JMS-version\.solver_env\Scripts\python.exe -B -u .\JMS-version\experiments\table4_front_first_20261201\run.py
& .\JMS-version\.solver_env\Scripts\python.exe -B -u .\JMS-version\experiments\table4_front_first_20261201\d3_full.py
& .\JMS-version\.solver_env\Scripts\python.exe -B .\JMS-version\experiments\table4_front_first_20261201\publish_d3.py
```

两个运行器均在终端与各自的 `status.json` 显示完成数和剩余时间。重复启动会识别已完成阶段和仍在计算的工作进程。已完成阶段保留结果。SCIP 搜索中断后，以已保存的可行解和剩余预算重新建立搜索树。两次独立恢复检查分别保存在两个正式结果目录的 `recovery_test` 下。

`endpoints.csv` 包含七个实例的35行结果，`verified.json` 包含表2参照、四种方法、排程哈希、工艺指标分解和验证记录。工期与工艺单目标从各自模板保留离散选择，对全部连续时刻重新求解，只设置一个优化目标。D3额外开放所有可能缩短当前工期的离散选择。两个二阶段方法使用同一工期排程，均有18秒求解预算。

D3 的 300 秒原始日志、终止 API 记录和原模型回放保存在 `JMS-version/results/table4_D3_free_primary_20261201`。冻结协议里的代码哈希对应 `source_at_launch/d3_full.py`。在核查中发现，中间事件的临时边界与终止时的原始模型边界存在差异。正式引用的边界取自可核验的输入证书和已结束求解的原始模型终止记录，并与 `solver.log` 逐项核对。启动版本的代码和更正前汇总均随原始记录保留。
