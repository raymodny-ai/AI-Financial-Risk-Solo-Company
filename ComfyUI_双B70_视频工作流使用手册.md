# 局域网 AI 服务器 ComfyUI 视频工作流使用手册

> 适用环境：`ai-server`（`192.168.1.208` · Ubuntu 24.04 · 128 GB RAM · 2×Intel Arc Pro B60 48GB + 2×Intel Arc Pro B70 64GB）  
> 核心架构：**双 B60 专跑本地无审查 Qwen4 编排大脑 + 双 B70 专跑 ComfyUI 全离线视频工坊（Wan 2.2 主力 + MiniMax H3 补充）**

---

## 一、系统架构与访问入口

```mermaid
flowchart LR
    subgraph B60["双 Arc Pro B60 (48GB VRAM · card0/card2)"]
        LLM["Qwen4-35B-A3B Abliterated<br/>端口 :8000 · 支持 Vision 识图<br/>256K 上下文 · 零冷专家"]
    end

    subgraph B70["双 Arc Pro B70 (64GB VRAM · card1/card3) + ~115GB 空闲内存"]
        ROUTER["无感单入口智能路由器 :8188<br/>自动分发空闲卡 · 合并 WS/队列/历史"]
        W0["Worker 0: card1 (:18188)"]
        W1["Worker 1: card3 (:18189)"]
        ROUTER --> W0 & W1
    end

    LLM -- "LocalQwen4PromptDirector<br/>中文扩写 / Vision 识图" --> ROUTER
    PANEL["独立监控面板 :8092<br/>四卡遥测 · 双队列 · 一键切换"] -.-> B60 & B70
```

### 常用地址一览

| 服务 | 访问地址 | 用途说明 |
| :--- | :--- | :--- |
| **ComfyUI 视频工坊** | `http://192.168.1.208:8188` | 核心出图、图生视频、超分与工作流编排界面 |
| **独立 ComfyUI 运维面板** | `http://192.168.1.208:8092` | 查看四卡显存/温度/功耗、队列、日志、启停 ComfyUI 与一键切换双栈模式 |
| **本地 Qwen4 API** | `http://192.168.1.208:8000` | OpenAI 兼容接口（模型名 `qwen4-35b-a3b`），供 ComfyUI 自动扩写与识图 |
| **原 LLM 监控面板** | `http://192.168.1.208:8090` | 原有面板（保持零改动，用于切换 4 卡 LLM 时使用） |

---

## 二、标准四步生产流程（日常操作指南）

打开 `http://192.168.1.208:8188`，点击左侧边栏 **Workflows（工作流）** 即可直接加载预置的 3 套 JSON 模板。

### 第一步：生成高可控首帧（`01_LLM_to_T2I_Realistic_2.5D_Keyframe.json` + `01B_FaceLock_InstantID_Keyframe.json`）

> 视频生成最稳的工业范式是 **“先定妆（工作流 01 锁角色卡抽 1 张标准正脸）→ 再换景锁脸（工作流 01B 用 InstantID 无限换场景且 100% 同一张脸）→ 最后做图生视频（工作流 02）”**，彻底解决人种/脸型在日本人与西方人之间随机漂移的问题。

#### 1A. 定妆与防跑偏首帧（`01_LLM_to_T2I_Realistic_2.5D_Keyframe.json`）
1. **固定角色卡 + 低温扩写**：节点 `1. 双 B60 Qwen4` 已升级为**双槽位输入**：
   - `fixed_character_card`（固定角色卡）：写死你想要的人种、年龄、发色、眼色与脸型锚点（默认已锁为中国/东亚写实美女 `(Chinese woman, East Asian face:1.25)...`），每次换场景时**保持不动**；
   - `user_idea`（动态场景槽）：每次只改服装、姿势、背景与光线，Qwen4 在低温 `temperature = 0.2` 下只扩写场景词，绝不篡改人种和五官。
2. **负面提示词已内置防跑偏过滤**：自动压制 `western, caucasian, blonde hair, blue eyes, anime, 2d` 等导致漂移的特征词。
3. **切换写实 / 2.5D 风格**：在节点 `2. 切换底模` 中按需下拉切换：

| 风格方向 | 预装底模文件名 | 推荐分辨率 | 推荐步数 / CFG | 采样器 / 调度器 |
| :--- | :--- | :--- | :--- | :--- |
| **写实系** | `RealVisXL_V5.0_fp16.safetensors` | 竖屏 `832×1216` / 横屏 `1216×832` / 视频比例 `832×480` | `25–30` 步 / CFG `5.0–5.5` | `dpmpp_2m_sde` / `karras` |
| **2.5D / 半写实系** | `WAI_realistic_2.5D_NSFW-illustrious-SDXL_v16_v2.safetensors` | 竖屏 `832×1216` / 方形 `1024×1024` / 横屏 `1216×832` | `24–28` 步 / CFG `5.5–7.0` | `euler_ancestral` 或 `dpmpp_2m` / `karras` |

4. **挂载自定义角色 / 画风 LoRA**：在 `CheckpointLoaderSimple` 和 `KSampler` 之间右键添加 `Loaders → LoraLoader`，把 `MODEL` 和 `CLIP` 串联进去即可（新 LoRA 放入 `/data/comfyui/models/loras/` 后在页面按 `R` 键刷新即可选到）。

#### 1B. 单图锁脸无限换场景（`01B_FaceLock_InstantID_Keyframe.json`）
当你从 1A 挑出 **1 张最满意的清晰正脸定妆照** 后，切换到 `01B` 工作流：
1. 在节点 `1. 上传参考定妆照`（`LoadImage`）上传这张定妆照。
2. 在节点 `2. 双 B60 Qwen4` 的 `user_idea` 里随便写新场景、新服装、新光线。
3. 节点 `4. InstantID 单图锁脸` 参数调节技巧：
   - **`weight = 0.75–0.85`**：强锁脸（最像同一人）；想换更大角度/侧面姿态时可降到 `0.60–0.70`。
   - **采样器 `CFG` 建议保持 `4.0–4.8`**（InstantID 搭配高 CFG 容易过饱和/塑料感）。
   - 已内置针对 Intel XPU 的 `CrossAttentionPatch.py` FP32 安全注意力补丁，单张 `832×1024` 约 25–30 秒直出且零黑图。
4. 结果保存在 `/data/comfyui/output/facelock_out_*.png`，直接拖进工作流 `02` 做 Wan 2.2 图生视频即可保持整部视频主角脸型高度统一。

---

### 第二步：图生视频主力生成（`02_I2V_Wan22_14B_Complete_Pipeline.json` · 低离散稳态版）

> 主力引擎：**Wan 2.2 14B High/Low Noise FP8 + LightX2V LoRA + 双路 `ModelSamplingSD3(shift=5.0)` + 6 步稳态调度**。配合 `:8188` 无感双 B70 路由器，右上角把 **Batch Count 设为 `2`（或连点 2 次 Queue）** 即可双卡同时并行出 2 条视频，吞吐翻倍。

1. **导入首帧（横竖屏自动保比例，不再拉扁变形）**：在节点 `1. 输入首帧图片` 上传工作流 `01` / `01B` 产出的锁脸首帧；节点 `ImageResizeKJv2` 会自动按 `832×480` 总像素预算保持原图长宽比并对齐 16 像素（竖屏自动输出竖屏、横屏自动输出横屏），直接把 `(IMAGE, width, height)` 传给 `WanImageToVideo`。
2. **低离散 Qwen4 Vision 运镜约束**：节点 `2` 温度已锁定为 **`0.15`**，强制只输出 1–2 句克制的物理动作与平稳镜头描述，严禁脑补切镜头、剧烈推拉或新增人物（避免 Wan 2.2 画面乱飘）。
3. **核心稳态参数说明（为什么能大幅降离散）**：
   - **双路 `ModelSamplingSD3 (shift = 5.0)`**：已串联在 High Noise 和 Low Noise 之后，精确对齐 Wan 2.2 Flow-Matching 噪声时间表，显著抑制崩脸与帧间跳变（跑 720p 时可调到 `7.0–8.0`）。
   - **6 步稳态调度（`steps = 6`，`cfg = 1.0`，`euler / simple`）**：
     - `5A. High Noise`：`0 → 3` 步（确定整体动作骨架）
     - `5B. Low Noise`：`3 → 6` 步（锁死五官与纹理细节）
     - *进阶稳态*：若追求极致画质且不急出片，可把两个 LightX2V LoRA 强度改为 `0`，改为 `steps = 16–20`、`cfg = 3.5`、`High 0→8 / Low 8→16`。
   - **帧数（`length`）**：必须为 `4n + 1`（`33` 帧≈2秒抽卡、`49` 帧≈3秒、`81` 帧≈5秒标准单镜）。
4. **叠加自定义 Wan 2.2 动作 / 风格 LoRA**：
   - 在 `LightX2V LoRA` 与 `ModelSamplingSD3` 之间串联你的自定义 `LoraLoaderModelOnly`（强度建议 `0.6–0.85`）。
5. **双 B70 并行抽卡用法**：
   - 在 ComfyUI 顶部 **Run 按钮旁的次数框改为 `2` 或 `4`**，或者连续提交不同首帧/不同种子，`:8188` 路由器会自动把任务 50%/50% 分给 `card1` 与 `card3` 同步渲染，结果统一汇总回当前页面。

---

### 第三步：高清超分与补帧精修（`03_PostProcess_Upscale_RIFE_MP4.json`）

> 建议工作习惯：**先用 480p 批量抽卡挑动作，挑中最佳片段后再走本工作流精修放大**，效率最高。

1. 在节点 `1. VHS_LoadVideo` 选择第二步生成的满意视频文件（位于 `/data/comfyui/output/`）。
2. 节点 `2` 与 `3` 使用预装的 `4x-UltraSharp.pth` 对每帧增强纹理细节，节点 `4`（`ImageScaleBy = 0.5`）将其收回到精致的 2× 目标分辨率（如 `832×480 → 1664×960`），兼顾清晰度与文件体积。
3. **可选平滑补帧（16fps → 32fps）**：
   - 在节点 `4` 与节点 `5` 之间右键插入 `ComfyUI-Frame-Interpolation → VFI → RIFE VFI`（`multiplier = 2`），同时把节点 `5. VHS_VideoCombine` 的 `frame_rate` 从 `16` 改为 `32` 即可获得丝滑高帧率成片。
4. 导出文件位于 `/data/comfyui/output/upscaled_hd_*.mp4`（默认 H.264 `yuv420p`、`crf = 16` 高画质）。

---

### 第四步：MiniMax H3 全家桶（`04` 极速 + `04B` 20 步 CacheDiT 精修 + `04C` Ref2VA 多参考图锁脸）

你服务器上已配齐 MiniMax H3 完整双任务权重（**`fl2va`** + **`ref2va`**），全部共用同一个 **无审查 Qwen3-VL-32B 视觉编码器** 与 **原生立体声双 VAE**，按场景直接从左侧 Workflows 选择对应模板开箱即跑：

| 模板文件名 | 核心引擎与加速方式 | 适用场景 | 单卡实测速度 |
| :--- | :--- | :--- | :--- |
| **`04_MiniMax_H3_Abliterated_AudioVideo.json`** | `fl2va` FP8 + **4 步 Turbo LoRA** | 首帧图生视频（I2V）/ 文生视频（T2V）快速抽卡 + 原生立体声 | ~55 秒（冷启） |
| **`04B_MiniMax_H3_20Step_CacheDiT_HQ.json`** | `fl2va` FP8（无 Turbo LoRA）+ **20 步 + `CacheDiT` 跳块加速** | 电影级精细画质终版出片，无加速 LoRA 画质衰减 | **~30 秒（16 步实测）** |
| **`04C_MiniMax_H3_Ref2VA_MultiRef.json`** | `ref2va` FP8 + **4 步 Ref2V Turbo**（内置可切换 `CacheDiT`） | **多参考图原生锁脸**（喂 1–3 张定妆图，无需先画首帧，直接生成同角色新场景/新机位音画视频） | ~35–55 秒 |

#### 关键使用要点
1. **无审查编码器（必用 `CLIPLoaderGGUF`）**：全部 3 套 H3 模板均已绑定 `CLIPLoaderGGUF` + `MiniMax-H3-TextEncoder-Qwen3VL-32B-abliterated-13.6G_vis.gguf`（`type = minimax`），切勿换成普通 `CLIPLoader`。
2. **`04C` 多参考图提示词写法**：在提示词中用 **`<Picture 1>`** 指代 `1A` 上传的角色正脸定妆照、**`<Picture 2>`** 指代 `1B` 上传的辅助参考图（服装/侧脸/场景，不用时直接断开 `ref_image_1` 即可）；`ref_image_size` 默认 `match` 速度快，追求极限脸部还原可切为 `max`。
3. **帧数规则（24fps）**：H3 的 `length` 必须符合 **`17k + 5`**（`56` 帧≈2.3 秒、`73` 帧≈3.0 秒、`107` 帧≈4.5 秒、`124` 帧≈5.2 秒）。
4. **音频控制**：在节点 `2. Qwen4 音画导演` 的 `user_idea` 中同时描述动作和想要的声音氛围，节点会自动生成带 `Audio:` 段落的双模态提示词，经 `VAEDecodeAudio` 直接封装 32kHz 立体声 MP4。

---

## 三、模型、LoRA 与素材管理规范

### 1. 服务器目录映射表（`/data/comfyui/`）

| 宿主机目录 | 存放内容 | 生效方式 |
| :--- | :--- | :--- |
| `/data/comfyui/models/checkpoints/` | 写实 / 2.5D / SDXL / Illustrious 底模（`.safetensors`） | 放进去后在浏览器按 `R` 刷新 |
| `/data/comfyui/models/diffusion_models/` | Wan 2.2 / MiniMax H3 / Flux 等 DiT 主模型 | 按 `R` 刷新 |
| `/data/comfyui/models/loras/` | 人物 LoRA、画风 LoRA、动作 LoRA、加速 LoRA | 按 `R` 刷新 |
| `/data/comfyui/models/text_encoders/` | UMT5-XXL、Qwen3-VL GGUF 等文本编码器 | 按 `R` 刷新 |
| `/data/comfyui/models/vae/` | 视频 / 图像 / 音频 VAE | 按 `R` 刷新 |
| `/data/comfyui/models/upscale_models/` | 超分模型（`4x-UltraSharp.pth` 等） | 按 `R` 刷新 |
| `/data/comfyui/input/` | 首帧图片 / 待处理视频输入目录 | 网页上传会自动存这里 |
| `/data/comfyui/output/` | 生成的图片与 MP4 视频成片目录 | 可在网页预览或直接 `scp` 拉回本机 |
| `/data/comfyui/user/default/workflows/` | 保存的工作流 JSON 模板 | 网页左侧 Workflows 面板同步读取 |

### 2. 从本机 Windows 快速上传 LoRA 或拉回成片

本机已配好 SSH 别名 `ai-server`，在 Windows PowerShell 中直接执行：

```powershell
# 上传新 LoRA 到服务器
scp .\my_style_lora.safetensors ai-server:/data/comfyui/models/loras/

# 上传新底模（Checkpoint）
scp .\my_25d_model.safetensors ai-server:/data/comfyui/models/checkpoints/

# 把生成的 MP4 视频成片拉回本机当前目录
scp ai-server:/data/comfyui/output/*.mp4 .\
```

---

## 四、独立运维面板（`:8092`）与模式切换指南

访问 **`http://192.168.1.208:8092`** 即可管理整套双栈视频环境，不干扰原 `:8090` 面板。

### 1. 两种工作模式的安全切换规范

> **重要铁律**：4 卡大模型（`xenithium-uncensored`）会占满全部 4 张卡，不能与双 B70 ComfyUI 同时运行。

- **从「4 卡 LLM 模式」切到「双栈视频模式（B60 Qwen4 + B70 ComfyUI）」**：
  - 打开 `http://192.168.1.208:8092`，直接点击右上角绿色按钮 **「一键双栈模式 (B60+B70)」**，面板会自动停掉 4 卡 LLM、拉起双 B60 Qwen4 和双 B70 ComfyUI。
- **从「双栈视频模式」临时切回「4 卡 LLM 模式」**：
  1. 先在 `http://192.168.1.208:8092` 点击 **「停止 ComfyUI」**（确认两张 B70 显存归零）；
  2. 再去原 `http://192.168.1.208:8090` 面板切换到 4 卡 `xenithium-uncensored` 即可。

### 2. 常用 SSH 命令行速查

```bash
# 登录 AI 服务器
ssh ai-server

# 查看核心服务状态（双 B60 Qwen4 + 双 B70 Worker + 8188 路由器 + 8092 面板）
systemctl --user status xenithium-qwen4.service comfyui-b70-0.service comfyui-b70-1.service comfyui-router.service comfyui-panel.service

# 实时查看双 B70 Worker 运行日志
journalctl --user -u comfyui-b70-0.service -u comfyui-b70-1.service -f

# 重启整套双 B70 ComfyUI（如新装了带 Python 依赖的自定义节点后）
systemctl --user restart comfyui-b70-0.service comfyui-b70-1.service comfyui-router.service

# 检查模型盘 /data 剩余空间
df -h / /data
```

---

## 五、常见问题排查（FAQ）

| 现象 | 常见原因 | 解决办法 |
| :--- | :--- | :--- |
| **点击「启动 ComfyUI」提示冲突报错** | 4 卡 `xenithium-uncensored` 正在占用两张 B70 | 在 `:8092` 面板点 **「一键双栈模式 (B60+B70)」** 自动释放并切换。 |
| **首次运行某个新模型/新分辨率卡顿 1–3 分钟** | Intel XPU 首次针对新张量形状做 SYCL JIT 内核编译 | 耐心等待首次完成；编译结果已持久化到 `/data/sycl-cache`，第二次起会直接秒过。 |
| **`LocalQwen4PromptDirector` 报错 `Connection refused`** | 双 B60 的 `xenithium-qwen4.service` 未运行或正在启动中 | 在 `:8092` 面板确认「Qwen4 编排大脑」显示 **双 B60 就绪**，或执行 `systemctl --user start xenithium-qwen4.service`。 |
| **Wan 2.2 4 步出片画面过曝或崩坏** | 开启 LightX2V 4 步 LoRA 时误把 `CFG` 调高了 | 使用 LightX2V 4 步 LoRA 时，High/Low 两个采样器的 **`CFG` 必须设为 `1.0`**，`steps = 4`，调度器 `simple`。 |
| **生成 720p 长视频时出现显存紧张** | 单卡 B70 同时缓存了上一步的 SDXL 与大模型 | 在 ComfyUI 顶部点一下 **Unload Models（卸载显存）** 再跑，或用 `MultiGPU` 节点把 UMT5/VAE 放到 `xpu:1`。 |
| **想在容器内安装某个新自定义节点的 pip 依赖** | 新拉取的插件有额外 `requirements.txt` | 执行 `podman exec -it comfyui-omni pip install -r /llm/ComfyUI/custom_nodes/<插件名>/requirements.txt` 后重启 `comfyui-omni.service`。 |
