# Tone of Mo

**百张，一调定。**

为拍照后想尝试 AI 后期的人做的开源修图 Agent：不用学修图，整批照片一次定调，简单易上手。

我是摄影师 momo（MO 是我的个人标记）。这个项目把我日常定版的个人修图流程，整理成一个 Agent 工作流——不是商业软件，免费开源分享，想验证"个人工作流 Agent 化"能不能推广给更多拍照后想尝试 AI 后期的人：它主打效率与简单易上手，拍完照就能用，不必先学会修图。

## 它怎么工作

流程由一个确定性状态机编排，五步串行。核心数据结构有 JSON 契约（见 `contracts/`，含作业状态、选片清单、预设、交付清单四份），其余产物由代码内校验：

1. **选片** — 选片引擎按连拍折叠分组，读取用户在选片软件里勾选的结果，单批上限 10 张
2. **定预设** — 从整批的最大场景组抽 1 张代表图，AI 看图理解内容与氛围，定出一套统一的调色参数（六个数值：曝光、对比、饱和、色温、色调、暗角）。模型调用失败时自动降级为全零参数，并在产物 `preset.json` 中如实标记 `source: "fallback"`、`degraded: true`，不会假装调过色
3. **批量预览** — 本地引擎按参数批量渲染预览（长边 1024 的 JPG）
4. **人工审片** — 流程停在待审状态，用户看完整批预览后整批签收（批准或不批准）；可以关掉进程、之后再恢复完成签收。这是必经闸门，AI 不能替人拍板
5. **交付** — 入选原片逐字节复制 + 预设 + 交付清单，原片只读、从不修改

**阶段边界**：本仓库是阶段 03 的代码快照。阶段 03 的交付口径是内部交接（原片副本 + 预设 + 清单）；面向用户的全分辨率 JPG 成片导出在阶段 04（中控台）闭环，本快照尚未包含。

## 架构要点

- **大模型只有"看图定调"一项工作**：它看 1 张代表图、输出参数 JSON，不直接处理像素。它的工具权限仅限读取那一张代表图，写文件、命令执行、联网全部禁用——非确定性的审美判断被关进确定性状态机与六维可逆参数里
- **高分原片不出本地，渲染全程在本地执行**：只有整批的低清代表图会送给模型看
- **零样本冷启动**：定预设不需要拿几千张旧照片预先训练个人风格。完整运行依赖三个本地外部工具（见"运行"），缺了它们可以先用 `--dry-run` 跑通编排、用单元测试验证逻辑
- **模型接入现状**：当前通过 agy CLI 子进程调用模型，依赖 agy 自身的登录态，模型名可经 agy 切换；编排层只认参数契约，替换成其他模型通道需要改适配层，是后续阶段的工作
- **全程可复核**：关键步有定版超时（选片 60s / 定预设 95s / 单张预览 20s / 整批 120s，在 `config.yaml` 中），每次运行落盘状态、事件与清单，交付物带哈希可验

## 当前状态

- 阶段 03 已封板：全链跑通，67 项单元测试通过；连续 3 次全链彩排（每批 9 张 CR3 隔离样本）纯机时约 88–101 秒，三次均为模型定预设、零降级
- `verification/` 附有一次真实运行的六份产物清单（已脱敏），可对照各步产物结构
- 中控台网页（阶段 04）开发中，尚未包含在本快照
- 2026 浦客松黑客松 Agent 赛道参赛项目

## 运行

需要 Python 3.11+，先装依赖：

```powershell
pip install -r requirements.txt
```

完整运行还需要本机已安装三个外部工具：Momo 选片引擎、PixelCake CLI、agy CLI（Google Antigravity 命令行）。三个工具的路径通过命令行参数传入；`config.yaml` 提供运行参数（注意：该文件名为 .yaml，内容是 JSON 语法，填写 Windows 路径时请用正斜杠或双反斜杠）。

```powershell
# 一次完整运行：选片 → 定预设 → 批量预览，停在待审片
python -B workflow.py --config config.yaml --stage03 --input-dir '<照片目录>' --selector '<选片引擎目录>' --pixelcake-cli '<PixelCake CLI 路径>' --agy-cli '<agy CLI 路径>'

# 审片后批准交付（新进程恢复）
python -B workflow.py --config config.yaml --resume '<run_id>' --approve-review

# 只演练编排（不调用外部工具）
python -B workflow.py --config config.yaml --dry-run --step-seconds 2.1

# 跑测试
python -B -m unittest discover -s tests -v
```

## 目录

| 路径 | 内容 |
| --- | --- |
| `workflow.py` | 编排入口（状态机驱动五步） |
| `stage03_pipeline.py` / `stage03_delivery.py` / `stage03_resume.py` | 预览批处理、交付打包、断批恢复 |
| `selection_cli.py` | 选片引擎调用适配 |
| `pixelcake_basic.py` | PixelCake CLI 调用适配（六参数契约） |
| `agy_preset.py` | 模型定预设调用（看图 → 参数 JSON） |
| `process_runner.py` | 子进程运行器（超时、锁、事件流） |
| `contract_validation.py` + `contracts/` | 四份 JSON 契约与校验 |
| `prompts/preset_vision.txt` | 定预设的视觉提示词 |
| `tests/` | 67 项单元测试 |
| `verification/` | 彩排脚本 + 一次真实运行的产物清单样例（已脱敏） |
| `verify_pixelcake.py` | 显影引擎能力探针（需真实 CR3 与 Windows 环境） |

## 依赖与说明

- 显影引擎 PixelCake 基于开源项目 [pixel-cake](https://github.com/hifn123p/pixel-cake)，本仓库只含我写的 CLI 适配层，不含引擎本体
- 选片引擎为作者的本地选片工具，本仓库含其调用适配
- 仓库内不含任何密钥、真实照片与运行日志；`verification/` 中的清单来自一次隔离测试运行，已脱敏

## License

MIT
