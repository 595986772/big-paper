# 写作与实验依据

## 接着哪一版写

本次基线为 2026 年 11 月 26 日的 94 页《面向异构边缘环境的低时延任务调度方法研究》。第三章以 [HERA 录用版](../papers/HERA_Computing_录用版.pdf) 为依据，第四章以 [TCOP 投稿版](../papers/TCOP_ICCC2026_投稿版.pdf) 为依据。正文修改同步到对应 Word 章稿和 LaTeX 章节；以 LaTeX 输出检查目录、交叉引用和分页。正文插图采用已引用的原生 PDF，Word 使用对应的矢量预览。

11 月 25—26 日的修订已体现在交付版。第四章分别说明训练收敛曲线与冻结评估，主环境尾部指标已改为“平均场景 P95”。中英文摘要已写明 HERA 按请求紧迫度与队列压力筛选动作。第三章交代实测性能剖面、RTX 3060 共置实验及 Azure 轨迹驱动仿真。第四章开头从预部署模型的独立请求过渡到服务缓存受限的 DAG 应用。后续引用 11 月 24 日的评阅意见时，先与这版正文核对。

## 从数据核对正文

在仓库根目录执行 `python research/check_results.py`，只需 Python 3 标准库。脚本重算 HERA 相对 FCFS 的六个百分比、TCOP 的主环境完成时间和平均场景 P95，并检查 TCOP 十个种子各自的关键路径分量之和。

| 正文位置 | 对应资料 | 核对方式 |
| --- | --- | --- |
| 第三章静态、随机切换、公开轨迹和分模型实验（图 3.3—3.6） | [作图汇总](hera/figure-data/plotted_statistics.csv)和[种子记录](hera/figure-data/seed_records_and_usage.csv) | 按原图键 `fig_5_1`、`fig_5_2`、`fig_public_trace`、`fig_5_3` 查找。这四组共 294 个统计点，保留原表相应行。静态结果对八档负载等权平均。 |
| 第三章硬件标定、环境和方法 | [36 组实测剖面](hera/environment/data/microbatch/profiles/m3_rtx3060_multidnn_unified_20260714.csv)、[原配置](hera/environment/configs/final_ours_config_portable.json)、[方法实现](hera/method/collab_batching/) | 剖面含三种 DNN、两种设备、六种批大小。方法目录摘自 2026 年 10 月返修实验代码快照，可查时延预测器、风险门控、历史编码及动作评分。 |
| 第四章主环境比较（图 4.4） | [方法汇总](tcop/formal_main_results.csv) | 原始标签 `OUR / lean_our` 对应 TCOP。0.2668 s 是平均应用完成时间，0.4336 s 是各场景内先求 P95 再汇总的结果。 |
| 第四章关键路径分解（图 4.8） | [各方法分量](tcop/critical_path_method_summary.csv)和[逐种子结果](tcop/critical_path_seed_summary.csv) | TCOP 服务加载、等待、计算分别约为 201.4、25.7、39.5 ms。逐项相加时还应计入依赖传输及初始输入传输。 |

HERA 的环境包保留了 7 月归档的清单、依赖和自检入口。要单独运行，使用 Python 3.9 环境，在 `research/hera/environment` 下按 [环境包说明](hera/environment/README.md) 执行。该包可运行调度仿真；10 月的方法源码摘录用于核对实现。完整训练需另备策略、实验入口与相应记录。[HERA 核心环境原始仓库](https://github.com/595986772/dnn-/tree/38ca44b5e53983269b41270ac6a14eb488619e2e/核心代码/paper_core_environment_20260729)

TCOP 的完整实验代码、数据集配置、正式结果快照和上游基线见 [workflow 固定版本](https://github.com/595986772/workflow/tree/392110abf524cf0c63344b03832f5b2214bae493)。若需复跑，使用该版本的环境与入口。[实验复现说明](https://github.com/595986772/workflow/blob/392110abf524cf0c63344b03832f5b2214bae493/reproducible_code/REPRODUCE_CN.md)

## 后续核查的证据

- 图 4.3 使用作者说明的三次独立训练，每次 26,000 回合，按 100 回合向后滑动平均。若需要从原始日志重建此图，应取得对应三次训练的种子、逐回合记录和作图脚本。公开实验仓库另存历史训练汇总和固定场景验证预览，前者带有自己的种子数，后者包含水平参考延长段。[历史训练汇总](https://github.com/595986772/workflow/blob/392110abf524cf0c63344b03832f5b2214bae493/experiment_evidence/locked_snapshot_20260825/results/pegasus_pscale/p9_common_horizon_26k/analysis/online_training_curves_source.csv) · [历史验证图说明](https://github.com/595986772/workflow/blob/392110abf524cf0c63344b03832f5b2214bae493/paper_assets/previews/validation_20260908_v3/README.md)
- 图 4.4 和图 4.8 的汇总数据可核对指标与分解数值。若核查冻结评估是否统一使用第 26,000 回合模型，或 DCC 从何时起固定缓存，应把评估种子、实际载入的检查点和缓存配置对应到同一批次的日志。
- HERA 后续若需补写实验可复现细节，优先核对本次结果对应的参数快照和记录，尤其是消融中是否分别重新训练、各方法可用观测、随机负载构造及轨迹窗口标识。
