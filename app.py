#!/usr/bin/env python3
"""
OpenClaw Token Monitor - Token 使用监控系统
API 路由遵循规约: /api/[项目名]/xxx
支持机器监控数据获取
"""

import os
import json
import sqlite3
import platform
import subprocess
import re
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, render_template, jsonify, request, g, session, redirect, url_for
import secrets

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', secrets.token_hex(32))

# 配置
DB_PATH = Path(__file__).parent / 'token_monitor.db'
AGENTS_DIR = Path.home() / '.openclaw' / 'agents'
MEMORY_DIR = Path.home() / '.openclaw' / 'memory'
API_PREFIX = '/api/token-monitor'
TOKEN = os.environ.get('TOKEN_MONITOR_TOKEN', 'token2026')

# ========== 数据库 ==========

def init_db():
    """初始化数据库"""
    conn = sqlite3.connect(DB_PATH)
    conn.execute('''
        CREATE TABLE IF NOT EXISTS token_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME,
            session_id TEXT,
            agent TEXT,
            model TEXT,
            provider TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read INTEGER,
            cache_write INTEGER,
            total_tokens INTEGER,
            cost_input REAL,
            cost_output REAL,
            cost_cache_read REAL,
            cost_cache_write REAL,
            cost_total REAL,
            stop_reason TEXT,
            transcript_file TEXT
        )
    ''')
    
    # Embedding 使用表
    conn.execute('''
        CREATE TABLE IF NOT EXISTS embedding_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME,
            provider TEXT,
            model TEXT,
            provider_key TEXT,
            text_hash TEXT,
            dims INTEGER,
            estimated_tokens INTEGER,
            source TEXT
        )
    ''')
    
    conn.execute('CREATE INDEX IF NOT EXISTS idx_timestamp ON token_usage(timestamp)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_model ON token_usage(model)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_session ON token_usage(session_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_emb_timestamp ON embedding_usage(timestamp)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_emb_model ON embedding_usage(model)')
    conn.commit()
    conn.close()

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(error):
    db = g.pop('db', None)
    if db:
        db.close()

# ========== 数据采集 ==========

def estimate_tokens(text):
    """估算文本的 token 数量（兜底方案）"""
    if not text:
        return 0
    
    # 基础估算规则
    # 中文：约 1.5 字符 = 1 token
    # 英文：约 4 字符 = 1 token
    # 混合：取中间值约 2.5 字符 = 1 token
    
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    total_chars = len(text)
    
    if chinese_chars > total_chars * 0.3:
        # 中文为主
        return int(total_chars / 1.5)
    else:
        # 英文/混合
        return int(total_chars / 3)

def parse_transcript_files():
    """解析所有 transcript 文件"""
    records = []
    
    if not AGENTS_DIR.exists():
        return records
    
    for agent_dir in AGENTS_DIR.iterdir():
        if not agent_dir.is_dir():
            continue
        
        sessions_dir = agent_dir / 'sessions'
        if not sessions_dir.exists():
            continue
        
        for transcript_file in sessions_dir.glob('*.jsonl'):
            if transcript_file.suffix == '.lock':
                continue
            
            try:
                with open(transcript_file, 'r', encoding='utf-8') as f:
                    for line in f:
                        try:
                            event = json.loads(line)
                            if event.get('type') == 'message' and event.get('message', {}).get('role') == 'assistant':
                                msg = event['message']
                                usage = msg.get('usage', {})
                                cost = usage.get('cost', {})
                                
                                total_tokens = usage.get('totalTokens', 0)
                                input_tokens = usage.get('input', 0)
                                output_tokens = usage.get('output', 0)
                                
                                # 如果 API 没有返回 usage 数据，进行估算
                                if total_tokens == 0:
                                    # 从 content 估算
                                    content = msg.get('content', [])
                                    if isinstance(content, list):
                                        content_text = ''
                                        for item in content:
                                            if isinstance(item, dict):
                                                # 提取所有文本内容
                                                for key in ['text', 'thinking']:
                                                    if item.get(key):
                                                        content_text += str(item.get(key, ''))
                                                # toolCall 参数也算
                                                if item.get('arguments'):
                                                    content_text += json.dumps(item.get('arguments', {}))
                                        
                                        if content_text:
                                            estimated = estimate_tokens(content_text)
                                            input_tokens = estimated  # 假设大部分是输入
                                            output_tokens = int(estimated * 0.1)  # 输出约 10%
                                            total_tokens = input_tokens + output_tokens
                                            print(f"估算 tokens: {total_tokens} (session: {transcript_file.stem[:8]}...)")
                                
                                records.append({
                                    'timestamp': datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00')),
                                    'session_id': transcript_file.stem,
                                    'agent': agent_dir.name,
                                    'model': msg.get('model', 'unknown'),
                                    'provider': msg.get('provider', 'unknown'),
                                    'input_tokens': input_tokens,
                                    'output_tokens': output_tokens,
                                    'cache_read': usage.get('cacheRead', 0),
                                    'cache_write': usage.get('cacheWrite', 0),
                                    'total_tokens': total_tokens,
                                    'cost_input': cost.get('input', 0),
                                    'cost_output': cost.get('output', 0),
                                    'cost_cache_read': cost.get('cacheRead', 0),
                                    'cost_cache_write': cost.get('cacheWrite', 0),
                                    'cost_total': cost.get('total', 0),
                                    'stop_reason': msg.get('stopReason', ''),
                                    'transcript_file': str(transcript_file)
                                })
                        except (json.JSONDecodeError, KeyError):
                            continue
            except Exception as e:
                print(f"Error reading {transcript_file}: {e}")
    
    return records

def parse_embedding_cache():
    """解析 embedding 缓存数据库"""
    records = []
    
    # 检查 ~/.openclaw/memory/ 目录下的数据库
    if MEMORY_DIR.exists():
        for db_file in MEMORY_DIR.glob('*.sqlite'):
            try:
                conn = sqlite3.connect(db_file)
                conn.row_factory = sqlite3.Row
                
                # 检查是否有 embedding_cache 表
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='embedding_cache'")
                if not cursor.fetchone():
                    conn.close()
                    continue
                
                # 读取 embedding_cache 表
                # 注意：dims 列可能为 NULL，需要从 embedding 计算
                rows = conn.execute('''
                    SELECT provider, model, provider_key, hash, dims, embedding
                    FROM embedding_cache
                ''').fetchall()
                
                for row in rows:
                    # 计算 embedding 维度
                    dims = row['dims']
                    if not dims and row['embedding']:
                        try:
                            # embedding 是 JSON 数组字符串
                            import json
                            emb = json.loads(row['embedding']) if isinstance(row['embedding'], str) else row['embedding']
                            dims = len(emb)
                        except:
                            dims = 768  # 默认维度
                    
                    # 估算 token 数量（基于 embedding 维度）
                    # 通常 embedding 维度 ≈ token 数量 * 某个因子
                    estimated_tokens = int(dims / 1.5) if dims else 0
                    
                    records.append({
                        'timestamp': datetime.now(),  # 没有时间戳，使用当前时间
                        'provider': row['provider'],
                        'model': row['model'],
                        'provider_key': row['provider_key'],
                        'text_hash': row['hash'],
                        'dims': dims,
                        'estimated_tokens': estimated_tokens,
                        'source': str(db_file)
                    })
                
                conn.close()
            except Exception as e:
                print(f"Error reading {db_file}: {e}")
    
    return records

def sync_embedding_cache():
    """同步 embedding 缓存数据到数据库"""
    records = parse_embedding_cache()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    new_count = 0
    for r in records:
        # 检查是否已存在
        cursor.execute('''
            SELECT 1 FROM embedding_usage 
            WHERE text_hash = ? AND model = ? AND provider = ?
        ''', (r['text_hash'], r['model'], r['provider']))
        
        if not cursor.fetchone():
            cursor.execute('''
                INSERT INTO embedding_usage 
                (timestamp, provider, model, provider_key, text_hash, dims, estimated_tokens, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                r['timestamp'].isoformat(), r['provider'], r['model'],
                r['provider_key'], r['text_hash'], r['dims'],
                r['estimated_tokens'], r['source']
            ))
            new_count += 1
    
    conn.commit()
    conn.close()
    return new_count

def sync_transcripts():
    """同步 transcript 数据到数据库"""
    records = parse_transcript_files()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    new_count = 0
    for r in records:
        # 检查是否已存在
        cursor.execute('''
            SELECT 1 FROM token_usage 
            WHERE session_id = ? AND timestamp = ? AND model = ?
        ''', (r['session_id'], r['timestamp'].isoformat(), r['model']))
        
        if not cursor.fetchone():
            cursor.execute('''
                INSERT INTO token_usage 
                (timestamp, session_id, agent, model, provider, input_tokens, output_tokens,
                 cache_read, cache_write, total_tokens, cost_input, cost_output,
                 cost_cache_read, cost_cache_write, cost_total, stop_reason, transcript_file)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                r['timestamp'].isoformat(), r['session_id'], r['agent'], r['model'],
                r['provider'], r['input_tokens'], r['output_tokens'], r['cache_read'],
                r['cache_write'], r['total_tokens'], r['cost_input'], r['cost_output'],
                r['cost_cache_read'], r['cost_cache_write'], r['cost_total'],
                r['stop_reason'], r['transcript_file']
            ))
            new_count += 1
    
    conn.commit()
    conn.close()
    return new_count

# ========== 认证 ==========

def check_auth():
    if session.get('authenticated'):
        return True
    token = request.args.get('token')
    if token and token == TOKEN:
        return True
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer ') and auth_header[7:] == TOKEN:
        return True
    return False

@app.before_request
def require_auth():
    path = request.path
    if path.startswith('/login') or path.startswith('/static'):
        return None
    if not check_auth():
        if path.startswith('/api/'):
            return jsonify({'error': 'Unauthorized'}), 401
        return redirect(url_for('login_page'))

# ========== 页面路由 ==========

@app.route('/')
def index():
    return render_template('index.html', token=request.args.get('token', ''))

@app.route('/login', methods=['GET', 'POST'])
def login_page():
    error = None
    if request.method == 'POST':
        if request.form.get('token') == TOKEN:
            session['authenticated'] = True
            return redirect(url_for('index'))
        error = 'Token 无效'
    return render_template('login.html', error=error)

@app.route('/logout')
def logout():
    session.pop('authenticated', None)
    return redirect(url_for('login_page'))

# ========== API 路由 ==========

@app.route(f'{API_PREFIX}/sync', methods=['POST'])
def api_sync():
    """同步 transcript 和 embedding 数据"""
    new_transcripts = sync_transcripts()
    new_embeddings = sync_embedding_cache()
    return jsonify({
        'status': 'ok',
        'new_transcripts': new_transcripts,
        'new_embeddings': new_embeddings
    })

@app.route(f'{API_PREFIX}/stats')
def api_stats():
    """获取统计数据"""
    db = get_db()
    
    # 总统计
    total = db.execute('SELECT COUNT(*) FROM token_usage').fetchone()[0]
    total_input = db.execute('SELECT COALESCE(SUM(input_tokens), 0) FROM token_usage').fetchone()[0]
    total_output = db.execute('SELECT COALESCE(SUM(output_tokens), 0) FROM token_usage').fetchone()[0]
    total_cache_read = db.execute('SELECT COALESCE(SUM(cache_read), 0) FROM token_usage').fetchone()[0]
    total_tokens = db.execute('SELECT COALESCE(SUM(total_tokens), 0) FROM token_usage').fetchone()[0]
    total_cost = db.execute('SELECT COALESCE(SUM(cost_total), 0) FROM token_usage').fetchone()[0]
    
    # 今日统计
    today = db.execute('''
        SELECT COUNT(*) as count, COALESCE(SUM(total_tokens), 0) as tokens
        FROM token_usage WHERE date(timestamp) = date('now')
    ''').fetchone()
    
    # 本周统计
    week = db.execute('''
        SELECT COUNT(*) as count, COALESCE(SUM(total_tokens), 0) as tokens
        FROM token_usage WHERE timestamp >= datetime('now', '-7 days')
    ''').fetchone()
    
    # 最近记录时间
    last_record = db.execute('SELECT MAX(timestamp) FROM token_usage').fetchone()[0]
    
    return jsonify({
        'total_requests': total,
        'total_input_tokens': total_input,
        'total_output_tokens': total_output,
        'total_cache_read': total_cache_read,
        'total_tokens': total_tokens,
        'total_cost': round(total_cost, 6),
        'today_requests': today['count'],
        'today_tokens': today['tokens'],
        'week_requests': week['count'],
        'week_tokens': week['tokens'],
        'last_record': last_record
    })

@app.route(f'{API_PREFIX}/by-model')
def api_by_model():
    """按模型分组统计"""
    db = get_db()
    rows = db.execute('''
        SELECT model, provider,
               COUNT(*) as requests,
               SUM(input_tokens) as input_tokens,
               SUM(output_tokens) as output_tokens,
               SUM(cache_read) as cache_read,
               SUM(total_tokens) as total_tokens,
               SUM(cost_total) as cost
        FROM token_usage
        GROUP BY model, provider
        ORDER BY total_tokens DESC
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/by-agent')
def api_by_agent():
    """按 Agent 分组统计"""
    db = get_db()
    rows = db.execute('''
        SELECT agent,
               COUNT(*) as requests,
               SUM(total_tokens) as total_tokens,
               SUM(cost_total) as cost
        FROM token_usage
        GROUP BY agent
        ORDER BY total_tokens DESC
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/daily')
def api_daily():
    """每日使用量"""
    db = get_db()
    days = request.args.get('days', 30, type=int)
    
    rows = db.execute(f'''
        SELECT date(timestamp) as date,
               COUNT(*) as requests,
               SUM(input_tokens) as input_tokens,
               SUM(output_tokens) as output_tokens,
               SUM(total_tokens) as total_tokens,
               SUM(cost_total) as cost
        FROM token_usage
        WHERE timestamp >= datetime('now', '-{days} days')
        GROUP BY date(timestamp)
        ORDER BY date DESC
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/hourly')
def api_hourly():
    """每小时使用量（今日）"""
    db = get_db()
    rows = db.execute('''
        SELECT strftime('%H', timestamp) as hour,
               COUNT(*) as requests,
               SUM(total_tokens) as total_tokens
        FROM token_usage
        WHERE date(timestamp) = date('now')
        GROUP BY hour
        ORDER BY hour
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/recent')
def api_recent():
    """最近的使用记录"""
    db = get_db()
    limit = request.args.get('limit', 50, type=int)
    
    rows = db.execute('''
        SELECT timestamp, session_id, agent, model, provider,
               input_tokens, output_tokens, total_tokens, cost_total, stop_reason
        FROM token_usage
        ORDER BY timestamp DESC
        LIMIT ?
    ''', (limit,)).fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/sessions')
def api_sessions():
    """按 session 分组"""
    db = get_db()
    rows = db.execute('''
        SELECT session_id, agent,
               COUNT(*) as requests,
               SUM(total_tokens) as total_tokens,
               SUM(cost_total) as cost,
               MIN(timestamp) as first_request,
               MAX(timestamp) as last_request
        FROM token_usage
        GROUP BY session_id
        ORDER BY last_request DESC
        LIMIT 100
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/embedding-stats')
def api_embedding_stats():
    """Embedding 使用统计"""
    db = get_db()
    
    # 总计
    total = db.execute('SELECT COUNT(*) FROM embedding_usage').fetchone()[0]
    total_tokens = db.execute('SELECT COALESCE(SUM(estimated_tokens), 0) FROM embedding_usage').fetchone()[0]
    total_dims = db.execute('SELECT COALESCE(SUM(dims), 0) FROM embedding_usage').fetchone()[0]
    
    return jsonify({
        'total_embeddings': total,
        'total_estimated_tokens': total_tokens,
        'total_dims': total_dims
    })

@app.route(f'{API_PREFIX}/embedding-by-model')
def api_embedding_by_model():
    """按模型分组的 Embedding 统计"""
    db = get_db()
    rows = db.execute('''
        SELECT model, provider,
               COUNT(*) as count,
               SUM(dims) as total_dims,
               SUM(estimated_tokens) as estimated_tokens
        FROM embedding_usage
        GROUP BY model, provider
        ORDER BY count DESC
    ''').fetchall()
    
    return jsonify([dict(r) for r in rows])

@app.route(f'{API_PREFIX}/embedding-recent')
def api_embedding_recent():
    """最近的 Embedding 调用"""
    db = get_db()
    limit = request.args.get('limit', 50, type=int)
    
    rows = db.execute('''
        SELECT timestamp, provider, model, dims, estimated_tokens, source
        FROM embedding_usage
        ORDER BY timestamp DESC
        LIMIT ?
    ''', (limit,)).fetchall()
    
    return jsonify([dict(r) for r in rows])

# ========== 机器监控 ==========

class MachineMonitor:
    """机器监控数据收集器"""
    
    def __init__(self):
        self.thresholds = {
            "cpu_percent": 80,
            "cpu_critical": 95,
            "memory_percent": 85,
            "memory_critical": 95,
            "disk_percent": 85,
            "disk_critical": 95,
            "load_average": 4,
            "load_critical": 8,
        }
        self.partitions = ["/", "/home"]
    
    def get_system_info(self) -> dict:
        """获取系统基本信息"""
        info = {
            "hostname": platform.node(),
            "os": platform.system(),
            "kernel": platform.release(),
            "arch": platform.machine(),
            "python_version": platform.python_version(),
        }
        
        try:
            if os.path.exists("/etc/os-release"):
                with open("/etc/os-release", "r") as f:
                    for line in f:
                        if line.startswith("PRETTY_NAME="):
                            info["distro"] = line.split("=", 1)[1].strip('"')
                            break
        except:
            pass
        
        return info
    
    def get_cpu_info(self) -> dict:
        """获取 CPU 信息"""
        cpu_info = {
            "percent": 0,
            "count": 0,
            "load_average": [0, 0, 0],
            "temperature": None,
        }
        
        try:
            # CPU 使用率 - 使用 top -bn2 获取第二次采样的实时值
            result = subprocess.run(
                ["top", "-bn2", "-d", "1"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                lines = result.stdout.split("\n")
                # 找第二个 %Cpu 行
                cpu_lines = [l for l in lines if "%Cpu" in l]
                if len(cpu_lines) >= 2:
                    line = cpu_lines[1]  # 第二次采样
                    match = re.search(r'(\d+\.?\d*)\s*id', line)
                    if match:
                        idle = float(match.group(1))
                        cpu_info["percent"] = round(100 - idle, 1)
                elif len(cpu_lines) == 1:
                    # 如果只有一个，也尝试解析
                    match = re.search(r'(\d+\.?\d*)\s*id', cpu_lines[0])
                    if match:
                        idle = float(match.group(1))
                        cpu_info["percent"] = round(100 - idle, 1)
            
            cpu_info["count"] = os.cpu_count() or 1
            cpu_info["load_average"] = [round(l, 2) for l in os.getloadavg()]
            
            # CPU 温度
            temp_file = "/sys/class/thermal/thermal_zone0/temp"
            if os.path.exists(temp_file):
                try:
                    with open(temp_file, "r") as f:
                        temp = int(f.read().strip()) / 1000
                        cpu_info["temperature"] = round(temp, 1)
                except:
                    pass
        except Exception as e:
            print(f"⚠️ CPU 信息获取失败: {e}")
        
        return cpu_info
    
    def get_memory_info(self) -> dict:
        """获取内存信息"""
        memory_info = {
            "total": 0,
            "used": 0,
            "free": 0,
            "percent": 0,
            "swap_total": 0,
            "swap_used": 0,
            "swap_percent": 0,
        }
        
        try:
            result = subprocess.run(
                ["cat", "/proc/meminfo"],
                capture_output=True, text=True, timeout=5
            )
            
            if result.returncode == 0:
                mem_data = {}
                for line in result.stdout.strip().split("\n"):
                    if ":" in line:
                        key, value = line.split(":", 1)
                        value = value.strip().split()[0]
                        mem_data[key] = int(value) * 1024  # KB to Bytes
                
                total = mem_data.get("MemTotal", 0)
                free = mem_data.get("MemFree", 0)
                buffers = mem_data.get("Buffers", 0)
                cached = mem_data.get("Cached", 0)
                available = mem_data.get("MemAvailable", free + buffers + cached)
                
                memory_info["total"] = total
                memory_info["used"] = total - available
                memory_info["free"] = available
                memory_info["percent"] = round((total - available) / total * 100, 1) if total > 0 else 0
                
                swap_total = mem_data.get("SwapTotal", 0)
                swap_free = mem_data.get("SwapFree", 0)
                memory_info["swap_total"] = swap_total
                memory_info["swap_used"] = swap_total - swap_free
                memory_info["swap_percent"] = round((swap_total - swap_free) / swap_total * 100, 1) if swap_total > 0 else 0
        except Exception as e:
            print(f"⚠️ 内存信息获取失败: {e}")
        
        return memory_info
    
    def get_disk_info(self) -> list:
        """获取磁盘信息"""
        disk_info = []
        
        try:
            result = subprocess.run(
                ["df", "-B1"],
                capture_output=True, text=True, timeout=10
            )
            
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")[1:]
                
                for line in lines:
                    parts = line.split()
                    if len(parts) >= 6:
                        filesystem = parts[0]
                        total = int(parts[1])
                        used = int(parts[2])
                        available = int(parts[3])
                        percent_str = parts[4].rstrip("%")
                        mount = parts[5]
                        
                        if mount in self.partitions:
                            disk_info.append({
                                "filesystem": filesystem,
                                "mount": mount,
                                "total": total,
                                "used": used,
                                "available": available,
                                "percent": int(percent_str) if percent_str.isdigit() else 0,
                            })
        except Exception as e:
            print(f"⚠️ 磁盘信息获取失败: {e}")
        
        return disk_info
    
    def get_network_info(self) -> dict:
        """获取网络信息"""
        network_info = {
            "interfaces": [],
            "connections": 0,
        }
        
        try:
            result = subprocess.run(
                ["cat", "/proc/net/dev"],
                capture_output=True, text=True, timeout=5
            )
            
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")[2:]
                
                for line in lines:
                    parts = line.split()
                    if len(parts) >= 17:
                        iface = parts[0].rstrip(":")
                        rx_bytes = int(parts[1])
                        tx_bytes = int(parts[9])
                        
                        if not iface.startswith(("lo", "docker", "veth", "br-")):
                            network_info["interfaces"].append({
                                "name": iface,
                                "rx_bytes": rx_bytes,
                                "tx_bytes": tx_bytes,
                            })
            
            result = subprocess.run(
                ["ss", "-s"],
                capture_output=True, text=True, timeout=5
            )
            
            if result.returncode == 0:
                match = re.search(r"estab (\d+)", result.stdout)
                if match:
                    network_info["connections"] = int(match.group(1))
        except Exception as e:
            print(f"⚠️ 网络信息获取失败: {e}")
        
        return network_info
    
    def get_process_info(self, limit: int = 20) -> list:
        """获取进程信息"""
        process_info = []
        
        try:
            result = subprocess.run(
                ["ps", "aux", "--sort=-pcpu"],
                capture_output=True, text=True, timeout=10
            )
            
            if result.returncode == 0:
                lines = result.stdout.strip().split("\n")[1:]
                
                for line in lines[:limit]:
                    parts = line.split(None, 10)
                    if len(parts) >= 11:
                        process_info.append({
                            "user": parts[0],
                            "pid": int(parts[1]),
                            "cpu": float(parts[2]),
                            "mem": float(parts[3]),
                            "command": parts[10][:50],
                        })
        except Exception as e:
            print(f"⚠️ 进程信息获取失败: {e}")
        
        return process_info
    
    def get_uptime(self) -> dict:
        """获取运行时间"""
        uptime_info = {
            "seconds": 0,
            "human": "",
            "boot_time": "",
        }
        
        try:
            with open("/proc/uptime", "r") as f:
                uptime_seconds = float(f.read().split()[0])
            
            uptime_info["seconds"] = int(uptime_seconds)
            
            days = int(uptime_seconds // 86400)
            hours = int((uptime_seconds % 86400) // 3600)
            minutes = int((uptime_seconds % 3600) // 60)
            
            if days > 0:
                uptime_info["human"] = f"{days}天 {hours}小时"
            elif hours > 0:
                uptime_info["human"] = f"{hours}小时 {minutes}分钟"
            else:
                uptime_info["human"] = f"{minutes}分钟"
            
            result = subprocess.run(
                ["who", "-b"],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                uptime_info["boot_time"] = result.stdout.strip().split(None, 2)[-1] if result.stdout.strip() else ""
        except Exception as e:
            print(f"⚠️ 运行时间获取失败: {e}")
        
        return uptime_info
    
    def collect_all(self) -> dict:
        """收集所有监控指标"""
        return {
            "timestamp": datetime.now().isoformat(),
            "system": self.get_system_info(),
            "cpu": self.get_cpu_info(),
            "memory": self.get_memory_info(),
            "disk": self.get_disk_info(),
            "network": self.get_network_info(),
            "processes": self.get_process_info(),
            "uptime": self.get_uptime(),
        }
    
    def check_alerts(self, metrics: dict) -> list:
        """检查告警"""
        alerts = []
        
        # CPU 检查
        if "cpu" in metrics:
            cpu_percent = metrics["cpu"].get("percent", 0)
            load_avg = metrics["cpu"].get("load_average", [0])[0]
            
            if cpu_percent >= self.thresholds["cpu_critical"]:
                alerts.append({
                    "level": "critical",
                    "type": "cpu",
                    "message": f"CPU 使用率严重过高: {cpu_percent}%",
                    "value": cpu_percent,
                    "threshold": self.thresholds["cpu_critical"],
                })
            elif cpu_percent >= self.thresholds["cpu_percent"]:
                alerts.append({
                    "level": "warning",
                    "type": "cpu",
                    "message": f"CPU 使用率过高: {cpu_percent}%",
                    "value": cpu_percent,
                    "threshold": self.thresholds["cpu_percent"],
                })
            
            if load_avg >= self.thresholds["load_critical"]:
                alerts.append({
                    "level": "critical",
                    "type": "load",
                    "message": f"系统负载严重过高: {load_avg}",
                    "value": load_avg,
                    "threshold": self.thresholds["load_critical"],
                })
            elif load_avg >= self.thresholds["load_average"]:
                alerts.append({
                    "level": "warning",
                    "type": "load",
                    "message": f"系统负载过高: {load_avg}",
                    "value": load_avg,
                    "threshold": self.thresholds["load_average"],
                })
        
        # 内存检查
        if "memory" in metrics:
            mem_percent = metrics["memory"].get("percent", 0)
            
            if mem_percent >= self.thresholds["memory_critical"]:
                alerts.append({
                    "level": "critical",
                    "type": "memory",
                    "message": f"内存使用率严重过高: {mem_percent}%",
                    "value": mem_percent,
                    "threshold": self.thresholds["memory_critical"],
                })
            elif mem_percent >= self.thresholds["memory_percent"]:
                alerts.append({
                    "level": "warning",
                    "type": "memory",
                    "message": f"内存使用率过高: {mem_percent}%",
                    "value": mem_percent,
                    "threshold": self.thresholds["memory_percent"],
                })
        
        # 磁盘检查
        if "disk" in metrics:
            for disk in metrics["disk"]:
                disk_percent = disk.get("percent", 0)
                mount = disk.get("mount", "/")
                
                if disk_percent >= self.thresholds["disk_critical"]:
                    alerts.append({
                        "level": "critical",
                        "type": "disk",
                        "message": f"磁盘 {mount} 使用率严重过高: {disk_percent}%",
                        "value": disk_percent,
                        "threshold": self.thresholds["disk_critical"],
                        "mount": mount,
                    })
                elif disk_percent >= self.thresholds["disk_percent"]:
                    alerts.append({
                        "level": "warning",
                        "type": "disk",
                        "message": f"磁盘 {mount} 使用率过高: {disk_percent}%",
                        "value": disk_percent,
                        "threshold": self.thresholds["disk_percent"],
                        "mount": mount,
                    })
        
        return alerts


def format_bytes(bytes_value: int) -> str:
    """格式化字节数"""
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(bytes_value) < 1024:
            return f"{bytes_value:.1f}{unit}"
        bytes_value /= 1024
    return f"{bytes_value:.1f}PB"


# 全局监控实例
_machine_monitor = None

def get_machine_monitor():
    global _machine_monitor
    if _machine_monitor is None:
        _machine_monitor = MachineMonitor()
    return _machine_monitor


@app.route(f'{API_PREFIX}/machine')
def api_machine():
    """获取机器监控数据"""
    monitor = get_machine_monitor()
    metrics = monitor.collect_all()
    alerts = monitor.check_alerts(metrics)
    
    # 添加格式化字段
    if "memory" in metrics:
        mem = metrics["memory"]
        mem["total_gb"] = round(mem["total"] / (1024**3), 2)
        mem["used_gb"] = round(mem["used"] / (1024**3), 2)
        mem["free_gb"] = round(mem["free"] / (1024**3), 2)
    
    if "disk" in metrics:
        for disk in metrics["disk"]:
            disk["total_gb"] = round(disk["total"] / (1024**3), 2)
            disk["used_gb"] = round(disk["used"] / (1024**3), 2)
            disk["available_gb"] = round(disk["available"] / (1024**3), 2)
    
    if "network" in metrics:
        for iface in metrics["network"].get("interfaces", []):
            iface["rx_human"] = format_bytes(iface["rx_bytes"])
            iface["tx_human"] = format_bytes(iface["tx_bytes"])
    
    return jsonify({
        "metrics": metrics,
        "alerts": alerts,
        "alert_count": len(alerts),
    })


@app.route(f'{API_PREFIX}/machine/alerts')
def api_machine_alerts():
    """仅获取告警信息"""
    monitor = get_machine_monitor()
    metrics = monitor.collect_all()
    alerts = monitor.check_alerts(metrics)
    
    return jsonify({
        "alerts": alerts,
        "alert_count": len(alerts),
        "has_critical": any(a["level"] == "critical" for a in alerts),
        "timestamp": datetime.now().isoformat(),
    })


@app.route(f'{API_PREFIX}/machine/cpu')
def api_machine_cpu():
    """仅获取 CPU 信息"""
    monitor = get_machine_monitor()
    return jsonify(monitor.get_cpu_info())


@app.route(f'{API_PREFIX}/machine/memory')
def api_machine_memory():
    """仅获取内存信息"""
    monitor = get_machine_monitor()
    mem = monitor.get_memory_info()
    mem["total_gb"] = round(mem["total"] / (1024**3), 2)
    mem["used_gb"] = round(mem["used"] / (1024**3), 2)
    mem["free_gb"] = round(mem["free"] / (1024**3), 2)
    return jsonify(mem)


@app.route(f'{API_PREFIX}/machine/disk')
def api_machine_disk():
    """仅获取磁盘信息"""
    monitor = get_machine_monitor()
    disks = monitor.get_disk_info()
    for disk in disks:
        disk["total_gb"] = round(disk["total"] / (1024**3), 2)
        disk["used_gb"] = round(disk["used"] / (1024**3), 2)
        disk["available_gb"] = round(disk["available"] / (1024**3), 2)
    return jsonify(disks)


@app.route(f'{API_PREFIX}/machine/network')
def api_machine_network():
    """仅获取网络信息"""
    monitor = get_machine_monitor()
    net = monitor.get_network_info()
    for iface in net.get("interfaces", []):
        iface["rx_human"] = format_bytes(iface["rx_bytes"])
        iface["tx_human"] = format_bytes(iface["tx_bytes"])
    return jsonify(net)


@app.route(f'{API_PREFIX}/machine/processes')
def api_machine_processes():
    """获取进程信息"""
    monitor = get_machine_monitor()
    limit = request.args.get('limit', 20, type=int)
    return jsonify(monitor.get_process_info(limit))


@app.route(f'{API_PREFIX}/machine/summary')
def api_machine_summary():
    """获取机器监控摘要（用于仪表盘展示）"""
    monitor = get_machine_monitor()
    metrics = monitor.collect_all()
    alerts = monitor.check_alerts(metrics)
    
    # 提取关键数据
    summary = {
        "timestamp": metrics["timestamp"],
        "hostname": metrics["system"]["hostname"],
        "uptime": metrics["uptime"]["human"],
        
        "cpu": {
            "percent": metrics["cpu"]["percent"],
            "count": metrics["cpu"]["count"],
            "load_1m": metrics["cpu"]["load_average"][0],
            "load_5m": metrics["cpu"]["load_average"][1],
            "load_15m": metrics["cpu"]["load_average"][2],
            "temperature": metrics["cpu"].get("temperature"),
        },
        
        "memory": {
            "percent": metrics["memory"]["percent"],
            "used_gb": round(metrics["memory"]["used"] / (1024**3), 2),
            "total_gb": round(metrics["memory"]["total"] / (1024**3), 2),
            "swap_percent": metrics["memory"]["swap_percent"],
        },
        
        "disk": [],
        "network": {
            "connections": metrics["network"]["connections"],
            "interfaces": len(metrics["network"]["interfaces"]),
        },
        
        "alerts": {
            "count": len(alerts),
            "critical": sum(1 for a in alerts if a["level"] == "critical"),
            "warning": sum(1 for a in alerts if a["level"] == "warning"),
        },
    }
    
    # 磁盘摘要
    for disk in metrics["disk"]:
        summary["disk"].append({
            "mount": disk["mount"],
            "percent": disk["percent"],
            "used_gb": round(disk["used"] / (1024**3), 2),
            "total_gb": round(disk["total"] / (1024**3), 2),
        })
    
    return jsonify(summary)

# ========== 初始化 ==========

init_db()

if __name__ == '__main__':
    # 首次同步
    sync_transcripts()
    app.run(host='0.0.0.0', port=5060, debug=True)