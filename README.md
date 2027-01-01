# ha-voice-baby-note

> 对小爱说一句话，Home Assistant 自动记下育儿数据；到点还会主动提醒你该喂奶了。
>
> **零 App、零手动输入、纯语音。**

---

## 这是什么

半夜喂奶手忙脚乱，谁还记得刚才几点喂的、喂了多少？

这套系统让你**说一句话就完事**：

```
你：  「喂奶一百二」
小爱：「好的」
      ↓
HA 解析后经本地桥写进飞书多维表格，写一条：
      10-07 03:15 🍼 喂奶 120ml｜喂奶一百二
```

还可以：

```
你：  「补记，昨天下午三点喂了 90」 → 补一条昨天的记录，不改「上次喂奶」基准
你：  「上次什么时候喂的」     → 小爱播报答案（数据取自飞书）
自动：距上次喂奶超过 3 小时 且 在 8:00–20:00  → 每小时整点检查，主动播报
```

**所有记录都在飞书多维表格里**，手机、平板、家庭屏都能看，还能直接改和导出。

---

## 架构

![架构图](images/architecture.png)

两条语音入口，一条链路，数据落在飞书多维表格：

```
小爱家庭屏（自由说话）              86 智能面板（固定口令）
        │                                  │
        └──────────────┬───────────────────┘
                       ▼
   Home Assistant（容器 ha-baby :8123）
   ① 监听对话传感器：按时间戳去重 + 主语闸门（每句须带「悦悦/宝宝」）
   ② Jinja 解析：类别 / 数量 / 时间 / 侧别，并缓存上下文（接续半句 20 秒）
   ③ 记录 → POST 桥 /record ；问句 → POST 桥 /ask
                       ▼
   本地桥 feishu_bridge.py（127.0.0.1:8735，launchd 常驻）
   · 写飞书 / 去重 / 全表缓存 / 生成回答话术
                       ▼
   飞书 Base「悦悦喂养日记」
   喂奶 · 辅食&喝水 · 吐奶 · 排泄 · 睡眠 · 生长 · 吸奶（7 张表）
   仪表盘「一周看板」：13 个组件（今日 4 卡 + 近 7 天 6 图 + 吸奶 3 块）
                       ▼
   桥返回话术 → HA → 小爱音箱播报（就近设备）
```

---

## 功能清单

| # | 功能 | 触发方式 |
|---|---|---|
| F1 | 自由说话记录 | 对家庭屏说「宝宝喂奶一百二」「宝宝拉屎了」|
| F2 | 吸奶记录 | 说「妈妈泵奶一百二，双侧，十五分钟」（侧别/时长可省）|
| F3 | 固定口令记录 | 对 86 面板说「喂奶」|
| F4 | 补记过去时间 | 说「补记，昨天下午三点喂了 90」|
| F5 | 问句播报 | 「今天总共吸了多少奶」「上次泵了多少奶」「上次什么时候喂的」 |
| F6 | 到点提醒 | 超 180 分钟自动播报（8:00–20:00 才响，每小时最多一次）|
| F7 | 全部记录可查 | 飞书 Base（手机端也能看、能改、能导出）|
| F8 | 可视化 | 飞书仪表盘「一周看板」，今日按 0 点切 |
| F9 | 睡眠自动时长 | 只说「宝宝睡了」「宝宝醒了」，两头一减自动算时长并播报；忘说醒 6 小时后会问一句 |
| F10 | 实时时间轴 | 浏览器打开 `http://<Mac IP>:8735/`，24 小时 × N 天：睡眠绿条 + 喂养/便便点，2 分钟自动刷新 |

支持记录的类别：**喂奶（含侧别）/ 吸奶 / 辅食 / 喝水 / 尿尿 / 便便 / 睡眠 / 体温 / 体重 / 身高**（可扩展）。

---

## 两套语音入口（并行）

同一份飞书数据，两个「嘴」：

- **小爱版（现行）**：小爱音箱 → 小米云转写 → HA 自动化规则解析 → 桥 → 飞书。规则硬、不用联网账号，但同音字要手工补词表。
- **小智版（新增）**：小智设备 → 小智云端大模型做意图识别 → MCP 工具调用 → 桥 → 飞书。自然语言容错高、能追问，接入方式见 [`docs/小智部署.md`](docs/小智部署.md)。

两套共用一套写入、去重与提醒；`来源` 字段区分「小爱 / 小智」，小智记录不会触发小爱播报。

播报通路可配置（`bridge_config.json` 的 `xiaozhi.say_mode`）：`xiaozhi` = 小智自己念；`xiaomi` = 小智闭嘴、所有回复交小爱播报（`say_hours` 内生效）。任何模式下都能让小智喊一句「让小爱说，……」做一次性播报；播报模式本身也能语音切换（「切到小爱播报」「切回你自己说」）。

## 前置条件

### 硬件

| 设备 | 必需 | 作用 |
|---|---|---|
| Home Assistant | ✅ | 大脑 |
| 小爱家庭屏（带屏音箱）| ✅ | **语音入口 + 播报出口**（唯一能拿到「对话原文」的设备）|
| 86 智能面板 | ⭕ | 卧室语音入口（需配中枢网关）|
| 小米中枢网关 | ⭕ | **用 86 面板才需要**，提供「虚拟事件」|
| 手机 | ⭕ | 收通知（可选）|

### 集成

| 集成 | 必需 | 作用 |
|---|---|---|
| **Xiaomi MIoT**（HACS 第三方）| ✅ | 把家庭屏对话原文暴露成 `sensor.*_conversation` |
| **Xiaomi Home**（小米官方）| ✅ | 提供 `notify.*_play_text`（播报）|
| Mobile App | ⭕ | 手机推送 |

> ⚠️ **没有 Xiaomi MIoT，自由说话这条路完全用不了。**
> 因为它依赖一个「对话原文」传感器，官方集成不提供。

---

## 快速开始

### 🚀 方法一：让 AI 帮你搭（推荐）

如果你用 Claude / GPT / DSH 这类 AI Agent，**只需要给它一份 `agent.md`**：

```
把这个仓库的 agent.md 发给你的 AI，它就能按步骤在
你的 Home Assistant 上从零搭起来。
```

`agent.md` 里包含：
- 必须向用户收集的信息清单（占位符）
- 每一步的验证命令
- 常见失败模式
- 敏感信息替换规则
- 交付检查表

### 方法二：手动搭建

按顺序做：

```
1. 装集成
   - HACS 装 Xiaomi MIoT → 重启 → 添加集成
   - 添加 Xiaomi Home 集成
   - 验证：存在 sensor.*_conversation 和 notify.*_play_text

2. 建辅助实体（configuration.template.yaml 里已给全）
   - input_datetime.last_feed / baby_ctx
   - input_number.last_feed_amt / last_temp / last_weight / last_height
   - input_text.conv_buffer / last_heard
   - todo.bao_bao_ji_lu（宝宝记录清单，兜底用）
   - 4 个模板助手（见 ha/helpers.md）

3. 合并 YAML
   - ha/configuration.template.yaml → configuration.yaml（含 rest_command，桥的两个入口）
   - ha/automations.template.yaml   → automations.yaml
   - 建桥：cp bridge_config.example.json bridge_config.json 并填好，bash scripts/run-local.sh
   - 替换所有 YOUR_XXX_ID 占位符（实体 id 换成你自己设备那套）

4. 重启 HA，按 docs/实现说明.md 的「验收清单」逐项测试
```

---

## 部署与迁移

三种场景，详细步骤见 **[`docs/部署与迁移.md`](docs/部署与迁移.md)**：

| 场景 | 怎么做 |
|---|---|
| **换台电脑开发** | `git clone` 就行，代码不依赖本机路径；桥的配置按 `--config` / 环境变量 / 同目录顺序查找 |
| **搬到家用服务器（推荐）** | Ubuntu/Debian 装 Docker → `cp bridge_config.example.json bridge_config.json` 填好 → `docker compose up -d` |
| **裸机跑** | Linux：`bash scripts/install-systemd.sh`；macOS：`bash scripts/install-launchd.sh` |
| **在这台 Mac 上跑 compose** | `docker compose -f docker-compose.mac.yml up -d`（只跑 HA，桥用 launchd；mac 没有 host 网络） |

一条命令起全部（HA + 桥）：

```bash
cp bridge_config.example.json bridge_config.json   # 填 app_id / app_secret / 表 id
mkdir -p ha-config                                 # 首次为空，HA 自己生成
docker compose up -d
curl -s http://127.0.0.1:8735/health               # {"ok": true, ...}
```

硬性前提：**小爱音箱、HA、桥必须在同一局域网**，所以要常开的那台机器放家里；
可以到处跑的是开发，不是运行。迁移要带走的东西（HA 的 `config` 目录、`bridge_config.json`）见文档第 6 节。

### 开机自启与掉线自愈（macOS）

Mac 重启后最容易出问题的不是桥，而是 **HA 容器**（Docker Desktop 没起来，或容器没跟着起）。
桥本身在 launchd 里已有 `KeepAlive`，容器没有，所以补一个看门狗：

```bash
bash scripts/install-launchd.sh     # 桥：开机自启 + 崩溃自动拉起（只需跑一次）
bash scripts/install-watchdog.sh    # 看门狗：每 2 分钟检查桥和 HA 容器
```

看门狗做的事：桥不响应 → `kickstart`；Docker 守护进程没起 → `open -a Docker` 等它就绪；
`ha-baby` 容器不在 → `docker compose -f docker-compose.mac.yml up -d`；恢复/失败都会弹一条静音系统通知。
日志在 `.watchdog.log`。

**还需要手动一件事**：系统设置 → 用户与群组 → **自动以此身份登录**。macOS 的 LaunchAgent 挂在
用户图形会话下，重启后停在登录界面的话，桥和看门狗都不会加载——这是"重启后记不上"最常见的原因。

---

## 文件说明

| 文件 | 说明 |
|---|---|
| **`agent.md`** | ⭐ **AI 构建指南** —— 丢给 AI Agent 就能自动搭建 |
| `README.md` | 本文件 |
| `docs/实现说明.md` | **详细实现说明**：为什么这么设计、链路拆解、踩过的坑 |
| `ha/configuration.template.yaml` | `input_datetime` + 模板传感器 |
| `ha/automations.template.yaml` | 9 条自动化（解析、吸奶、计时器、提醒、问答、播报）|
| `ha/helpers.md` | 4 个 UI 模板助手的建法（小爱原话、时间戳、上次喂奶、距上次喂奶） |
| `ha/helpers.md` | 4 个 UI 模板助手的配置 |
| `images/architecture.png` | 架构图 |
| `feishu_bridge.py` | **本地桥**：HA ↔ 飞书 Base，负责写记录、问答播报、数据回流、时间轴取数 |
| `timeline.html` | **实时时间轴页面**：桥在 `:8735/` 直接提供，手机/电脑/iPad 都能开 |
| `diag_feishu_perm.py` | 飞书应用权限自检（逐接口打印 code / msg） |
| **`xiaozhi_mcp.py`** | **小智版入口**：连小智 MCP 接入点，11 个工具转调本地桥（与小爱并行，不改小爱链路） |
| `xiaozhi_ws.py` | 极简 WebSocket（纯标准库），小智服务与本地假接入点共用 |
| `scripts/xiaozhi_mock.py` | 假的「小智云端」，本地端到端自检（`initialize → tools/list → 15 条 tools/call`） |
| `scripts/install-xiaozhi-mac.sh` | 把小智 MCP 服务装成 launchd 常驻 |
| `docs/小智部署.md` | **小智版部署手册**：接入点、智能体提示词、验收、排错、回滚 |
| `docs/小智说话指令卡.md` | 对小智说的指令（按类列出） |
| `docs/小爱说话指令卡.md` | 说话指令卡（现行版本，含泵奶章节） |
| `docs/指令卡-冰箱.html` | 冰箱图卡源文件（2480×3508），改完用 headless Chrome 重出图 |
| `docs/指令卡-冰箱.png` / `-A4打印.pdf` | 图卡成品（300dpi，可直接打印） |
| `docker-compose.yml` | **一键部署**：HA + 桥 两个容器，host 网络，开机自启 |
| `bridge_config.example.json` | 桥配置模板（复制成 `bridge_config.json` 后填密钥与表 id） |
| `.env.example` | compose 用：镜像源 / 时区（复制成 `.env`） |
| `scripts/install-systemd.sh` / `install-launchd.sh` | Linux / macOS 把桥装成常驻服务 |
| `scripts/run-local.sh` | 前台跑桥，调试用 |
| `docs/部署与迁移.md` | **部署与迁移手册**：换电脑、上服务器、迁移数据、验收、排错 |
| `archive/` | 归档目录：代码备份、文档备份、旧版图卡、一次性脚本、个人数据、历史文档（不进 git） |

---

## 七条链路

详细说明见 [`docs/实现说明.md`](docs/实现说明.md)。

| 链路 | 触发 | 关键点 |
|---|---|---|
| **1. 说话解析** | 家庭屏对话传感器变化 | 缓冲拼碎句 + 按 `timestamp` 去重 + **主语闸门**（须带「悦悦/宝宝」）+ 问句过滤 |
| **2. 泵奶解析** | 「泵奶/吸奶/挤奶」词族 | 走独立分支，**不要求宝宝主语**；与亲喂（含宝宝主语）严格分开 |
| **3. 接续半句** | 上一句有数据信号 20 秒内 | 用 `input_datetime.baby_ctx` 记住上一句类别，只说「一百二」也能接上 |
| **4. 写飞书** | 解析成功 | POST 桥 `/record`，桥按去重键写表（喂奶/辅食&喝水/吐奶/排泄/睡眠/生长/吸奶）|
| **5. 问句播报** | 语音问句（疑问词）| POST 桥 `/ask`，桥读全表缓存组话术 → HA 播报；吸奶问句只报次数/总量/上次 |
| **6. 睡眠自动时长** | 「睡了」+「醒了」 | 一行一段睡眠：入睡时开行，醒来时 PUT 回填结束时间与时长并播报 |
| **7. 到点提醒** | 每小时整点 | 超 180 分钟 + 时段（8:00–20:00）+ 1 小时冷却，三重条件 |

---

## 踩过的坑（精华）

### ❶ `event` 域实体不能用 `platform: event` 监听

```yaml
# ❌ 这样收不到任何事件
trigger:
  - platform: event
    event_type: xiaomi_cn_XXX_hub1_virtual_event_e_4_1

# ✅ 正确：监听状态变化，再读属性
trigger:
  - trigger: state
    entity_id: event.xiaomi_cn_XXX_hub1_virtual_event_e_4_1
conditions:
  - condition: template
    value_template: "{{ '喂奶' in state_attr('event.xiaomi_cn_XXX_hub1_virtual_event_e_4_1','事件名称') }}"
```

### ❷ 直接监听对话传感器会重复触发

必须用「时间戳」判断这条对话是否已处理过，否则一次说话会记录好几遍。

### ❸ 一定要过滤问句

`什么时候` / `多久` / `几点` / `上次` / `?` …… 这些是**查询**，不是**记录**。

### ❹ 飞书多维表格当数据库，比 `todo` 清单好用

- 一部手机就能看、能改、能导出，不用进 HA
- 桥按「去重键」写入，天然幂等，不会重复记
- 公式字段能在表内算「记录日期 / 近7天」，仪表盘直接用
- 早期版本用 `todo.bao_bao_ji_lu` 兜底，现在只作为遗留清单保留

更多坑见 [`docs/实现说明.md`](docs/实现说明.md#五踩过的坑关键)。

---

## 验证清单

搭完后逐项测：

- [ ] 说「宝宝喂奶一百二」→ 5 秒内飞书「喂奶」表多一条（时间/毫升/原话齐全）
- [ ] 连说两次同一句 → **不会重复记录**
- [ ] 说「妈妈泵奶一百二」→ 飞书「吸奶」表多一条
- [ ] 说「上次什么时候喂的」→ **不会**被记成一次喂养，且会播报答案
- [ ] 说「今天总共吸了多少奶」→ 播报吸奶次数 + 总量
- [ ] 说「补记，昨天下午三点喂了 90」→ 补进喂奶表，且 `last_feed` 不被拉回昨天
- [ ] 距上次喂奶超 3 小时且在 8:00–20:00 → 整点自动播报

---

## 常见问题

**Q：没有家庭屏，只有普通小爱音箱能用吗？**

A：不行。普通小爱音箱**不提供对话原文**，只有带屏的家庭屏才行（因为要实现「看懂用户在说什么」）。

**Q：没有 86 面板能用吗？**

A：可以。只走「链路 1 说话解析」，跳过面板相关配置。

**Q：用官方 Xiaomi Home 集成不行吗？**

A：**必须装 HACS 的 Xiaomi MIoT**。官方集成只提供播报，不提供对话原文。

**Q：记录存在哪？**

A：存在飞书多维表格「悦悦喂养日记」里（喂奶/辅食&喝水/吐奶/排泄/睡眠/生长/吸奶 7 张表），HA 的 `todo.bao_bao_ji_lu` 只是早期版本留下的兜底清单。

**Q：能同步到美柚之类的 App 吗？**

A：可以自己做（飞书表格支持导出 + API），但本仓库不包含这部分。

**Q：时间轴链接发给别人，对方能改我的数据吗？**

A：不能。`:8735` 上只有 `/`（时间轴页面）和 `/timeline`（只读取数）对网络开放；`/record`、`/ask` 两个写接口在配置了 `write_key` 后，非本机来源一律返回 403，所以转发出去的是纯只读页面。详见 [`docs/部署与迁移.md`](docs/部署与迁移.md#7-bridge_configjson-每个键是什么)。

---

## 目录结构

```
ha-voice-baby-note/
├── README.md                          # 本文件
├── agent.md                           # ⭐ AI 构建指南
├── LICENSE
├── docker-compose.yml                 # 一键部署：HA + 桥（host 网络）
├── bridge_config.example.json          # 桥配置模板（真实配置不进 git）
├── .env.example                        # 镜像源 / 时区
├── feishu_bridge.py                   # 本地桥：HA ↔ 飞书 Base（写记录 / 问答 / 时间轴 / 回流）
├── timeline.html                      # 实时时间轴页面（24 小时 × N 天）
├── diag_feishu_perm.py                # 飞书应用权限自检
├── docs/
│   ├── 小爱说话指令卡.md                # 说话指令卡（现行）
│   ├── 指令卡-冰箱.html                # 图卡源文件（2480×3508）
│   ├── 指令卡-冰箱.png                 # 图卡成品（300dpi）
│   ├── 指令卡-冰箱-A4打印.pdf           # A4 打印版
│   ├── 实现说明.md                     # 详细实现文档
│   └── 部署与迁移.md                   # 换电脑 / 上服务器 / 迁移 / 排错
├── scripts/                            # 部署与启动脚本
│   ├── run-local.sh                    # 前台调试
│   ├── install-systemd.sh              # Linux 常驻
│   ├── install-launchd.sh              # macOS 常驻
│   ├── bridge.service                  # systemd 模板
│   └── com.baby.feishu-bridge.plist.template
├── ha/
│   ├── configuration.template.yaml    # input_datetime + 模板传感器
│   ├── automations.template.yaml      # 自动化（解析、记录、提醒、问答，含吸奶）
│   └── helpers.md                     # UI 模板助手
├── images/
│   └── architecture.png               # 架构图
└── archive/                           # 归档（不进 git）
    ├── 代码备份/                       # *.bak* 旧版代码
    ├── 文档备份/                       # 文档/图卡旧稿
    ├── 旧版图卡/                       # v1 PNG/PDF
    ├── 一次性脚本/                     # 建表、拆表、旧 Base 同步等一次性脚本
    ├── 历史文档/                       # 需求确认、接入状态快照
    └── 个人数据/                       # 宝宝记录.xlsx
```

---

## License

[MIT](LICENSE)
