# 📖 ShadowBuyer 核心人机协作 SOP (Vault 范式)

> **版本**: v5.0 (Obsidian Local MVP 版)
> **基调**: 抛弃繁琐脚本，以 Markdown 文件的物理状态作为全系统的唯一真相来源 (Single Source of Truth)。

## 一、 角色与权限总纲

在这个 F:\Project_Core\shadowBuyer 文件夹中，有三个“活物”在工作：

1. **龙驹 (Human / 总设计师)**
   - **核心职责**: 提出直觉，手动触发 `main.py` 进行物理测试，对重大技术路线进行拍板（如：决定退回本地算力）。
   - **领地**: 绝对控制 `00_System_Brain/00_RAW.md`。

2. **Gemini (CTO / 架构师)**
   - **核心职责**: 审查龙驹的 `00_RAW`，进行防腐推演，将模糊需求翻译为高精度的英文手术刀指令。
   - **领地**: 负责产出 `00_System_Brain/CLAUDE_Directives.md`。

3. **Claude (Coder / 盲目的执行者)**
   - **核心职责**: 读取 CTO 指令，不带感情地修改代码。
   - **领地**: 负责覆写 `main.py`，并**强制要求**其在每次修改后更新 `02_Log/DASHBOARD_State.md`。禁止其篡改 00 和 01 目录下的顶层设计。

---

## 二、 文件夹拓扑与物理意义

```text
F:\Project_Core\shadowBuyer\
├── 00_System_Brain/
│   ├── 00_RAW.md                  ← [起手式] 你在这里用大白话写痛点和直觉。
│   └── CLAUDE_Directives.md       ← [神经递质] Gemini 翻译后的精准英文指令。
├── 01_Architecture/
│   ├── ShadowBuyer_Architecture.md← 核心业务逻辑图（防 Claude 走偏）。
│   └── SOP_Human_AI_Collab.md     ← 本文件（协作宪法）。
├── 02_Log/
│   └── DASHBOARD_State.md         ← [系统心跳] Claude 每次改完代码必须来这里打卡登记。
├── 03_Decisions/
│   └── DECISION_xxx.md            ← 记录我们放弃了什么（如放弃云端 Docker）。
└── main.py                        ← 最终执行的物理代码。