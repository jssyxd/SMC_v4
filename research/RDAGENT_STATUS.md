# RD-Agent / qlib 单步状态（2026-12-13）

## 已完成

| 项 | 状态 | 证据 |
|---|---|---|
| Docker（WSL2 Ubuntu 24.04） | 运行中，29.1.3 | `docker ps` 正常 |
| Docker TCP 2375 | 已开放，Windows 可连 | `docker.from_env().version()` → 29.1.3 |
| qlib | 0.9.7 | `Alpha158DL` 158 条表达式 |
| RD-Agent | 1.0.0 | `rdagent fin_factor --help` 可用 |
| LLM chat（MiniMax M3.1 Flash） | 200 | 直接调用 `/chat/completions` 通过 |
| Embedding（Gemini gemini-embedding-001） | 200 | `/embeddings` 通过 |
| qlib 数据集 | 每日 4 标的，1077 天 | `C:/Users/da/.qlib/qlib_data/crypto4` |
| qlib 读取 | calendar/features 可读 | `D.calendar` 正常 |

## 阻塞 `fin_factor` 单步的原因

1. **Windows ↔ WSL Docker 路径不兼容**：RD-Agent 在 Windows 上把 `C:\...`、`W:\...`
   作为 bind mount 传给 WSL 内的 dockerd；Linux 守护进程只认 `/mnt/c`、`/mnt/w`。
   结果 workspace/qlib 数据挂载失败。
2. **qlib 镜像**：`local_qlib` 的 Dockerfile 基于
   `pytorch/pytorch:2.2.1-cuda12.1` 并从源码编译 qlib，体积/构建时间过大。
3. **AlphaGPT 无法拉取**：本机到 github.com TLS 握手被重置（`schannel` / `ConnectionReset`），
   `git clone` 与 zip 下载均失败。

## 下一步（可直接执行）

```bash
# 1) 在 WSL 内安装 RD-Agent（避免 Windows 路径映射）
wsl -d Ubuntu-24.04 -u root
apt-get install -y python3-pip python3-venv
python3 -m venv /opt/rdagent && . /opt/rdagent/bin/activate
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pyqlib rdagent

# 2) 让容器内 qlib 数据可见
mkdir -p /root/.qlib/qlib_data
ln -sfn /mnt/c/Users/da/.qlib/qlib_data/crypto4 /root/.qlib/qlib_data/cn_data

# 3) 轻量 qlib 镜像（替代 CUDA 基础镜像）
docker build -t qlib_local:latest - <<'DOCKER'
FROM python:3.12-slim
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple pyqlib lightgbm pandas pyarrow
DOCKER
export QLIB_DOCKER_image=qlib_local:latest
export QLIB_DOCKER_build_from_dockerfile=false

# 4) 单步
rdagent fin_factor --step-n 1 --loop-n 1
```

模板（`scenarios/qlib/experiment/factor_template/conf_*.yaml`）需改为：
`market: crypto4`、`benchmark: BTCUSDT`、`topk: 2`、`n_drop: 1`、`limit_threshold: 1.0`、
`open_cost/close_cost: 0.0005`、`min_cost: 0`。

## AlphaGPT

网络恢复后：

```bash
git clone https://github.com/imbue-bit/AlphaGPT
# 读取其 prompts/因子表达式格式，把输出 JSON 接入 research/factor_mining.py 的表达式评估器
```

当前已用 qlib Alpha158 的 158 条表达式作为因子模板完成一轮本地挖掘；
结果：仅 `VMA5` 通过 IS 初筛，OOS AUC 0.499，IS/OOS 55/55 门禁 FAIL。

---

## 2026-12-13 实际跑通记录（WSL）

- `fin_factor --step-n 1`：**通过**。RD-Agent 生成 5 个候选因子，CoSTEER 编码/执行/评审，
  `parkinson_volatility_20d_annualized` 获得 5/5 通过。
- `fin_factor --loop-n 1`：**端到端完成**。流程：
  hypothesis → factor coding → qrun（qlib）→ LGBM 训练 → backtest → feedback。
  - 因子集（20 个 Alpha158 表达式）：RESI5/WVMA5/RSQR5/KLEN/RSQR10/CORR5/CORD5/CORR10/ROC60/
    RESI10/VSTD5/RSQR60/CORR60/WVMA60/STD5/RSQR20/CORD60/CORD10/CORR20/KLOW。
  - 回测（2025-07-01 → 2026-12-10，crypto4 日线）：
    - IC / RankIC = **nan**（LGBM 预测为常数，无有效截面信号）；
    - 超额收益（含成本）年化 **+12.87%**，IR **0.789**，最大回撤 **-19.87%**；
    - 基准 BTCUSDT 年化 **-30.42%**，最大回撤 **-93.99%**。
- `fin_factor --loop-n 3`：已在 WSL 后台启动（`/opt/rdrun_auto/auto.log`），全自动多轮挖掘。
- AlphaGPT：GitHub TLS 被重置，未能克隆，未参与本轮。

### 运行方式（WSL，无 Docker）
- 使用 `LocalEnv` + conda stub（`/usr/local/bin/conda`）绕过 Docker Hub 不可达；
- qlib 数据：`/root/.qlib/qlib_data/cn_data -> /mnt/c/Users/da/.qlib/qlib_data/crypto4`；
- 模板：`market: crypto4`、`benchmark: BTCUSDT`、`topk: 2`；
- LLM：MiniMax M3.1 Flash（chat）；embedding 用本地 stub（Gemini/OpenRouter 在 WSL 代理下 TLS 被 reset）。

---

## 2026-12-13 截面信号修复与 55/55 门禁

### 修复
- 去掉 `CSZScoreNorm`（4 标的截面 z-score 会把 label 压成噪声）；
- LGBM 从 `depth=8/leaves=210/l2=580` 改为 `depth=4/leaves=15/l2=1`。
- 结果：预测不再恒定，**IC=0.0218，Rank IC=0.0200**（修复前为 nan）。

### 55/55 门禁（RD-Agent 20 因子复合）
- 基线：IS 40.15% / OOS 39.67%
- 因子过滤：IS 39.93% / OOS 43.24%
- **55/55：FAIL**

### 自动挖掘
- `fin_factor --loop-n 3` 正在 WSL 后台运行（PID 9257，日志 `/opt/rdrun_auto2/auto.log`）。
- 每轮完成后可用 `scripts/gate_rdagent.py` 替换因子表达式重新过门禁。

### AlphaGPT
- 已通过 `https://ghfast.top/https://github.com/imbue-bit/AlphaGPT.git` 克隆到 `/opt/AlphaGPT`。
- 依赖（torch 等）正在 `/opt/alphagpt` 安装；尚未运行。

### AlphaGPT 安装完成（2026-12-13）
- 克隆：`https://ghfast.top/https://github.com/imbue-bit/AlphaGPT.git` → `/opt/AlphaGPT`。
- 依赖：`/opt/alphagpt`，torch **2.15.0**（CPU 可用）、numpy/pandas/loguru 等。
- 验证：`from model_core import factors, ops, vm` 导入成功。
- 限制：AlphaGPT 主流程依赖 Postgres/Birdeye/Solana RPC/Jupiter，且需 `best_meme_strategy.json`；
  当前只完成安装与模块导入，未接链上数据管线。
