# 当前工作目录清理审计（2026-11-15）

范围：E:\02_code\01_dev\dev。只读检查，没有删除文件。容量不含 .git 与 .venv；未对这两个目录做删除建议。

## A. 可确认清理（不保留旧故障诊断时）

以下不属于应用运行所需源码/行情/配置。清理日志与转储会丢失旧诊断记录；缓存可自动重建。三个脚本为旧路径的一次性辅助脚本，没有在已检查的主程序、配置或脚本中找到调用。

| 路径 | 大小 | 判断依据 |
|---|---:|---|
| `20261108135840475.dmp` | 1077.9 KiB | 旧崩溃转储，非运行依赖 |
| `20261108135915743.dmp` | 1038.7 KiB | 旧崩溃转储，非运行依赖 |
| `debug_download.log` | 571.3 KiB | 旧调试日志；没有发现当前代码写入该路径 |
| `_append_excel_entry.py` | 6.8 KiB | 一次性旧路径脚本；不是业务入口 |
| `_append_sim.py` | 8.3 KiB | 一次性旧路径脚本；不是业务入口 |
| `reports/_inspect_latest.py` | 1.0 KiB | 一次性旧路径脚本；不是业务入口 |
| `.tgitconfig` | 0.0 KiB | 空文件，无配置内容 |
| `skill/__MACOSX` | 8.7 KiB | macOS 解压资源叉文件，不是 Python 源码 |
| `__pycache__` | 26.9 KiB | Python 字节码缓存，可重建 |
| `BackTest/__pycache__` | 761.9 KiB | Python 字节码缓存，可重建 |
| `BackTest/adapters/__pycache__` | 2.5 KiB | Python 字节码缓存，可重建 |
| `BackTest/engines/__pycache__` | 8.7 KiB | Python 字节码缓存，可重建 |
| `InnerStrategy/__pycache__` | 36.1 KiB | Python 字节码缓存，可重建 |
| `InnerStrategy/factors/__pycache__` | 6.1 KiB | Python 字节码缓存，可重建 |
| `InnerStrategy/strategies/__pycache__` | 82.4 KiB | Python 字节码缓存，可重建 |
| `Prepare/__pycache__` | 71.4 KiB | Python 字节码缓存，可重建 |
| `quant/__pycache__` | 0.2 KiB | Python 字节码缓存，可重建 |
| `quant/data/__pycache__` | 102.5 KiB | Python 字节码缓存，可重建 |
| `quant/engine/__pycache__` | 18.9 KiB | Python 字节码缓存，可重建 |
| `quant/report/__pycache__` | 26.7 KiB | Python 字节码缓存，可重建 |
| `quant/research/__pycache__` | 10.5 KiB | Python 字节码缓存，可重建 |
| `quant/research/daily_ridge/__pycache__` | 42.4 KiB | Python 字节码缓存，可重建 |
| `quant/strategy/__pycache__` | 23.1 KiB | Python 字节码缓存，可重建 |
| `quant/strategy/adapters/__pycache__` | 14.1 KiB | Python 字节码缓存，可重建 |
| `scripts/__pycache__` | 6.5 KiB | Python 字节码缓存，可重建 |
| `tests/__pycache__` | 220.2 KiB | Python 字节码缓存，可重建 |
| `tests/integration/__pycache__` | 15.5 KiB | Python 字节码缓存，可重建 |
| `tests/unit/__pycache__` | 58.6 KiB | Python 字节码缓存，可重建 |

本组共 4.15 MiB。

## B. 先确认用途再删/移出工作区

| 路径 | 建议与证据 |
|---|---|
| `OuterStrategies/` | 16 文件，约 64.7 KiB；包说明明确为不参与主工程 import 的备用归档。未找到当前应用导入；如不再向 VeighNa 复制，可移出主工程。与 InnerStrategy 不完全相同，不能称为完全重复。 |
| `Outerhelp/` | 10008 文件，约 102.43 MiB；外部策略参考库。当前策略源码有来源说明；主应用搜索未发现导入。建议移到独立资料库，保留来源/授权信息，不认定其内容没有价值。 |
| `downloads/xtquant_230825b.rar` | 约 16.12 MiB，安装包归档，当前代码未见读取；若无需离线重装可删。 |
| `logs/download_progress.log` | 约 1.06 MiB，Prepare/main_window_log.py 正在使用的日志；程序退出后可清空旧内容，不删除日志功能。 |
| `reports/document_preview/` | 约 4.73 MiB，含 PNG、PDF、DOCX；可删预览，但 DOCX/PDF 是否唯一版本需确认，不能整目录无条件清理。 |
| `reports/strategy_doc/` | 约 4.35 MiB，混有排版脚本、图像、文档备份，不是全部临时文件；页面截图可优先清理，文档版本保留。 |
| `reports/document_backups/` | 2 份策略文档备份，约 99.8 KiB；用户备份，不按缓存处理。 |
| `reports/model_coefficients_preview.png`、`reports/single_stock_chart_preview.png`、`reports/strategy_analysis_preview.png` | 检查用截图，可在无需保留视觉记录时删除。 |
| `requirements_backup.txt` | 是另一份依赖环境快照，与 requirements.txt 不同；可归档，不建议当完全重复文件直接删除。 |

## C. 暂不删除

- `reports/runs/`：104 个回测目录，约 1.91 GiB；其中 features.csv 合计约 1.81 GiB（104 份）。它们是可复盘运行产物。参数/敏感性结果引用 report.xlsx；不要整体删除。后续应按运行引用、数据版本和保留政策制定专项清理，而非凭文件名判断。
- `reports/training/`：约 136.67 MiB，含训练模型、原始样本与结果；配置可能绑定模型路径。
- `Config/strategy_analysis/`：参数列表、运行记录、敏感性缓存和断点；删除会直接损失最近添加的持久化能力。
- `BackTest/parameter_sensitivity.py` 和相关未跟踪测试：现有功能实际使用；Git 未跟踪不代表临时。
- `MinQmtRun/QiXingGaoZhao.py`、`QmtRunStrategy/download_etf_pool.py`：文件说明为在 QMT 中单独运行的脚本；未被 main.py 导入不能证明无用。
- `AlphaLocal/`：InnerStrategy/factors/alpha_101.py 与 alpha_158.py 明确依赖。
- `InnerStrategy/strategies/`：注册机制涉及自动发现，不以静态 import 数量认定死代码。
- `Config/` 与 `configs/`：不同配置用途，不是仅大小写不同的重复目录。
- `.agents/skills/` 与 `.cursor/skills/`：两个 SKILL.md 字节完全相同，但服务于不同工具；继续使用 Cursor 时保留。
- `.venv/`、`.git/`、tests/、GUI/：环境、版本历史、验证和界面资源，不做无差别清理。

## 附：附带发现

- start_tiger.bat 优先使用 .venv311，回退地址为另一用户的 Conda；当前实际验证使用 .venv。应修正启动器，不应直接删掉启动入口。
- 多个日志、转储、安装包已被 Git 跟踪。删除工作区文件只能减少工作区大小，不会自动缩减 .git 历史。
- 未进行实际删除、Git 提交或历史重写；未运行策略或交易程序。静态未引用只作为候选依据，不等同整个系统永不使用。
