# 研究环境（qlib / RD-Agent）

## 已安装

| 包 | 版本 | 位置 |
|---|---|---|
| pyqlib | 0.9.7 | `D:/Users/da/venvs/rdagent` |
| rdagent | 1.0.0 | 同上 |
| Python | 3.12.11（uv venv） | |

安装命令（国内镜像）：

```bash
uv venv D:/Users/da/venvs/rdagent --python 3.12
uv pip install --python D:/Users/da/venvs/rdagent/Scripts/python.exe \
  --index-url https://pypi.tuna.tsinghua.edu.cn/simple pyqlib rdagent
```

验证：

```bash
D:/Users/da/venvs/rdagent/Scripts/python.exe -c "import qlib; print(qlib.__version__)"
D:/Users/da/venvs/rdagent/Scripts/python.exe -c "from qlib.contrib.data.loader import Alpha158DL; print(len(Alpha158DL.get_feature_config()[0]))"
D:/Users/da/venvs/rdagent/Scripts/rdagent.exe --help
```

## RD-Agent 当前可用命令

`fin_factor`、`fin_model`、`fin_quant`、`general_model`、`data_science` 等已安装。

## 尚未跑通 `fin_factor` 的原因

1. **Docker 未安装**：`docker --version` → not found；RD-Agent 的因子执行环境默认走 Docker。
2. **缺少 LLM/Embedding 配置**：`rdagent health_check` 在 `embedding_model` 处报 UnboundLocalError。
3. **缺少 qlib 二进制数据集**：`fin_factor` 需要 qlib 格式的行情与 universe（默认 A 股 CSI300），
   加密 15m 数据需要先用 `qlib/scripts/dump_bin.py` 转成 qlib binary 并配置 calendar/instruments。

## 下一轮启用步骤

```bash
# 1) 安装 Docker Desktop / WSL2 并启动
# 2) 写入 LLM 配置（示例，键从 W:/rdagent-crypto-SMC/env 读取，勿提交）
export CHAT_MODEL=deepseek/deepseek-chat
export CHAT_API_KEY=...
export CHAT_API_BASE=https://api.deepseek.com/v1
export EMBEDDING_MODEL=...

# 3) 构建 qlib 数据集（4 symbols, 15m）
#    qlib/scripts/dump_bin.py dump_all --csv_path ... --qlib_dir ... --include_fields open,high,low,close,volume

# 4) 单步试跑
rdagent fin_factor --step-n 1 --loop-n 1 --path <workspace>
```

> 本轮的新因子挖掘先用 qlib Alpha158 的 158 个表达式定义（`alpha158_expressions.json`）
> 作为因子模板，在本地 pandas 引擎上完成 IS/OOS 评估；结果见 `mining_report.md`。
