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
