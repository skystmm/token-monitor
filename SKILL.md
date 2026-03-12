---
name: token-monitor
description: |
  📊 OpenClaw Token 监控系统 — 可视化 Token 用量及使用分布！
  支持 Token 使用统计、模型分布、每日趋势、Agent 使用分析。
  触发词: token监控、token统计、模型使用、用量分析、token monitor。
---

# 📊 OpenClaw Token Monitor

OpenClaw Token 使用监控系统，可视化展示 Token 用量和使用分布。

## ✨ 核心功能

- 📈 **统计仪表盘** - 总请求数、总 Token、今日/本周统计
- 📊 **每日趋势图** - 30 天 Token 使用趋势
- 🥧 **模型分布** - 各模型使用占比饼图
- 🤖 **Agent 统计** - 各 Agent 的使用情况
- 📋 **最近记录** - 实时请求列表
- 🔐 **Token 认证** - 支持 URL 参数和登录验证

## 🚀 快速开始

### 方式一：直接运行

```bash
cd ~/.openclaw/skills/token-monitor
./start.sh
```

### 方式二：后台服务

```bash
cd ~/.openclaw/skills/token-monitor
source venv/bin/activate
gunicorn --bind 0.0.0.0:5060 --workers 2 --daemon app:app
```

## 📁 目录结构

```
token-monitor/
├── SKILL.md          # 本文件
├── _meta.json        # Skill 元数据
├── app.py            # Flask 应用
├── start.sh          # 启动脚本
├── templates/
│   ├── index.html    # 主页面
│   └── login.html    # 登录页面
├── scripts/
│   └── sync.py       # 数据同步脚本（可选）
└── venv/             # Python 虚拟环境
```

## 📊 数据来源

系统自动解析 OpenClaw Agent 的 transcript 文件：
- 位置: `~/.openclaw/agents/*/sessions/*.jsonl`
- 解析助手消息中的 `usage` 字段
- 提取 input/output/cache tokens 和 cost 数据

## 🔧 配置

### 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `TOKEN_MONITOR_TOKEN` | 访问 Token | `token2026` |
| `SECRET_KEY` | Flask 密钥 | 随机生成 |

### API 路由

遵循 API URI 规约：`/api/token-monitor/xxx`

| 路由 | 说明 |
|------|------|
| `/api/token-monitor/stats` | 统计数据 |
| `/api/token-monitor/by-model` | 按模型分组 |
| `/api/token-monitor/by-agent` | 按 Agent 分组 |
| `/api/token-monitor/daily` | 每日使用量 |
| `/api/token-monitor/hourly` | 每小时使用量 |
| `/api/token-monitor/recent` | 最近记录 |
| `/api/token-monitor/sessions` | Session 列表 |
| `/api/token-monitor/sync` | 同步数据 |

## 🌐 Nginx 配置

```nginx
# Token Monitor API
location /api/token-monitor/ {
    proxy_pass http://127.0.0.1:5060;
    proxy_set_header Host $host;
}

# Token Monitor Page
location /token-monitor/ {
    proxy_pass http://127.0.0.1:5060/;
}
```

## 📋 使用示例

### 查看统计数据

```bash
curl "http://localhost:5060/api/token-monitor/stats?token=token2026"
```

### 同步最新数据

```bash
curl -X POST "http://localhost:5060/api/token-monitor/sync?token=token2026"
```

## 🔐 认证方式

支持三种认证方式：

1. **URL 参数**: `?token=xxx`
2. **登录页面**: 输入 Token 登录
3. **Authorization Header**: `Bearer xxx`

## ⚙️ 定时同步

建议配置 cron 定时同步：

```bash
# 每小时同步一次
0 * * * * curl -s -X POST "http://localhost:5060/api/token-monitor/sync?token=token2026"
```

---

## 📊 统计指标

| 指标 | 说明 |
|------|------|
| `total_requests` | 总请求数 |
| `total_tokens` | 总 Token 数 |
| `total_input_tokens` | 总输入 Token |
| `total_output_tokens` | 总输出 Token |
| `total_cache_read` | 缓存读取 Token |
| `total_cost` | 总成本 |

---

Made with ❤️ for OpenClaw