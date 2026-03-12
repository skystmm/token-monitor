# Token Monitor - OpenClaw Token 监控系统

一个可视化的 OpenClaw Token 使用监控系统，支持 Token 估算和 Embedding 监控。

## 功能特性

- 📊 **统计仪表盘** - 总请求数、总 Token、今日/本周统计
- 📈 **每日趋势图** - 30 天 Token 使用趋势
- 🥧 **模型分布** - 各模型使用占比饼图
- 🤖 **Agent 统计** - 各 Agent 的使用情况
- 📋 **最近记录** - 实时请求列表
- 🔢 **Token 估算** - API 不返回 usage 时自动估算
- 🔗 **Embedding 监控** - 追踪 Embedding API 调用
- 🔐 **Token 认证** - 支持多种认证方式

## 访问地址

**页面**: https://stxl117.top/token-monitor/?token=token2026
<img width="3840" height="1732" alt="image" src="https://github.com/user-attachments/assets/ef133e14-a7ea-43fb-8d4d-eabfb2818eca" />

## 使用方法

### 1. 查看统计

打开页面后自动显示：
- 总请求数
- 总 Token 数
- 今日/本周请求
- 每日趋势图

### 2. 同步数据

点击右上角「同步」按钮更新数据。

### 3. 认证方式

| 方式 | 说明 |
|------|------|
| URL 参数 | `?token=token2026` |
| 登录页面 | 输入 Token 登录 |
| API Header | `Authorization: Bearer token2026` |

## API 路由

遵循 API URI 规约：`/api/[项目名]/xxx`

### Token 监控 API

| 路由 | 说明 |
|------|------|
| `/api/token-monitor/stats` | 统计数据 |
| `/api/token-monitor/by-model` | 按模型分组 |
| `/api/token-monitor/by-agent` | 按 Agent 分组 |
| `/api/token-monitor/daily` | 每日使用量 |
| `/api/token-monitor/recent` | 最近记录 |
| `/api/token-monitor/sync` | 同步数据 |

### Embedding 监控 API

| 路由 | 说明 |
|------|------|
| `/api/token-monitor/embedding-stats` | Embedding 统计 |
| `/api/token-monitor/embedding-by-model` | 按模型分组的 Embedding 统计 |
| `/api/token-monitor/embedding-recent` | 最近 Embedding 调用 |

### API 示例

```bash
# 获取统计数据
curl "https://stxl117.top/api/token-monitor/stats?token=token2026"

# 同步数据
curl -X POST "https://stxl117.top/api/token-monitor/sync?token=token2026"

# 获取 Embedding 统计
curl "https://stxl117.top/api/token-monitor/embedding-stats?token=token2026"
```

## 部署

```bash
# 安装依赖
cd ~/openclaw-token-monitor
python3 -m venv venv
source venv/bin/activate
pip install flask gunicorn

# 启动服务
gunicorn --bind 0.0.0.0:5060 --workers 2 --daemon app:app
```

## 配置说明

### 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `TOKEN_MONITOR_TOKEN` | 访问 Token | `token2026` |

### Nginx 配置

```nginx
location /api/token-monitor/ {
    proxy_pass http://127.0.0.1:5060;
}

location /token-monitor/ {
    proxy_pass http://127.0.0.1:5060/;
}
```

## 目录结构

```
openclaw-token-monitor/
├── app.py                    # Flask 应用
├── token_monitor.db          # SQLite 数据库
├── templates/
│   ├── index.html            # 主页面
│   └── login.html            # 登录页面
└── start.sh                  # 启动脚本
```

## 数据来源

- **Token 数据**: 解析 `~/.openclaw/agents/*/sessions/*.jsonl` 中的 usage 字段
- **Embedding 数据**: 解析 `~/.openclaw/agents/*/memory/*.sqlite` 中的 embedding_cache 表

## Token 估算算法

当 API 不返回 usage 数据时，使用以下估算：

```python
# 中文为主：约 1.5 字符 = 1 token
# 英文/混合：约 3 字符 = 1 token

if chinese_chars > total_chars * 0.3:
    return int(total_chars / 1.5)
else:
    return int(total_chars / 3)
```

## GitHub 仓库

https://github.com/skystmm/token-monitor

## License

MIT
