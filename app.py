#!/usr/bin/env python3
"""
OpenClaw Token Monitor - Token 使用监控系统
API 路由遵循规约: /api/[项目名]/xxx
"""

import os
import json
import sqlite3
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
    # 不需要认证的路径
    if path.startswith('/login') or path.startswith('/static') or path.startswith('/v1/metrics'):
        return None
    if not check_auth():
        if path.startswith('/api/'):
            return jsonify({'error': 'Unauthorized'}), 401
        return redirect(url_for('login_page'))

# ========== 页面路由 ==========

@app.route('/')
def index():
    return render_template('index.html')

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

# ========== 系统基本信息监控 ==========

import platform
import subprocess
import re

def get_system_info():
    """获取系统基本信息"""
    info = {}
    
    try:
        # 基本信息
        info['hostname'] = platform.node()
        info['os'] = platform.system()
        info['os_version'] = platform.version()
        info['kernel'] = platform.release()
        info['arch'] = platform.machine()
        
        # 系统启动时间
        try:
            with open('/proc/stat', 'r') as f:
                for line in f:
                    if line.startswith('btime'):
                        btime = int(line.split()[1])
                        info['boot_time'] = datetime.fromtimestamp(btime).strftime('%Y-%m-%d %H:%M:%S')
                        break
        except:
            pass
        
        # 运行时间
        try:
            with open('/proc/uptime', 'r') as f:
                uptime_seconds = float(f.read().split()[0])
                days = int(uptime_seconds // 86400)
                hours = int((uptime_seconds % 86400) // 3600)
                minutes = int((uptime_seconds % 3600) // 60)
                info['uptime'] = f"{days} 天 {hours} 小时 {minutes} 分钟"
                info['uptime_seconds'] = int(uptime_seconds)
        except:
            pass
        
        # CPU 信息
        try:
            with open('/proc/cpuinfo', 'r') as f:
                cpuinfo = f.read()
            
            # CPU 型号
            model_match = re.search(r'model name\s*:\s*(.+)', cpuinfo)
            if model_match:
                info['cpu_model'] = model_match.group(1).strip()
            
            # CPU 核心数
            cores = cpuinfo.count('processor')
            info['cpu_cores'] = cores
            
            # CPU 频率
            freq_match = re.search(r'cpu MHz\s*:\s*(.+)', cpuinfo)
            if freq_match:
                info['cpu_freq'] = f"{float(freq_match.group(1)):.0f} MHz"
        except:
            pass
        
        # 内存信息
        try:
            with open('/proc/meminfo', 'r') as f:
                meminfo = f.read()
            
            def parse_mem(key):
                match = re.search(rf'{key}:\s+(\d+)', meminfo)
                return int(match.group(1)) if match else 0
            
            mem_total = parse_mem('MemTotal')
            mem_free = parse_mem('MemFree')
            mem_available = parse_mem('MemAvailable')
            mem_used = mem_total - mem_available
            
            info['memory_total'] = f"{mem_total / 1024 / 1024:.1f} GB"
            info['memory_used'] = f"{mem_used / 1024 / 1024:.1f} GB"
            info['memory_percent'] = f"{mem_used / mem_total * 100:.1f}%"
            info['memory_total_mb'] = int(mem_total / 1024)
        except:
            pass
        
        # 磁盘信息
        try:
            result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
            lines = result.stdout.strip().split('\n')
            if len(lines) >= 2:
                parts = lines[1].split()
                info['disk_total'] = parts[1]
                info['disk_used'] = parts[2]
                info['disk_percent'] = parts[4]
        except:
            pass
        
        # 网络信息
        try:
            result = subprocess.run(['ip', 'addr'], capture_output=True, text=True)
            ips = []
            for line in result.stdout.split('\n'):
                if 'inet ' in line and not '127.0.0.1' in line:
                    match = re.search(r'inet (\d+\.\d+\.\d+\.\d+)', line)
                    if match:
                        ips.append(match.group(1))
            info['ip_addresses'] = ips
            
            # 公网 IP
            try:
                result = subprocess.run(['curl', '-s', '--max-time', '3', 'ifconfig.me'], 
                                      capture_output=True, text=True)
                if result.returncode == 0 and result.stdout.strip():
                    info['public_ip'] = result.stdout.strip()
            except:
                pass
        except:
            pass
        
        # 系统负载
        try:
            with open('/proc/loadavg', 'r') as f:
                load = f.read().split()
                info['load_1m'] = load[0]
                info['load_5m'] = load[1]
                info['load_15m'] = load[2]
        except:
            pass
        
    except Exception as e:
        info['error'] = str(e)
    
    return info

@app.route(f'{API_PREFIX}/system-info')
def api_system_info():
    """系统基本信息"""
    return jsonify(get_system_info())

@app.route(f'{API_PREFIX}/system-health')
def api_system_health():
    """系统健康状态"""
    info = get_system_info()
    
    health = {
        'status': 'healthy',
        'checks': []
    }
    
    # CPU 负载检查
    if 'load_1m' in info and 'cpu_cores' in info:
        load = float(info['load_1m'])
        cores = info['cpu_cores']
        if load > cores * 2:
            health['checks'].append({
                'name': 'CPU 负载',
                'status': 'warning',
                'message': f"负载 {load} 超过核心数 {cores} 的 2 倍"
            })
        else:
            health['checks'].append({
                'name': 'CPU 负载',
                'status': 'ok',
                'message': f"负载 {load}，核心数 {cores}"
            })
    
    # 内存检查
    if 'memory_percent' in info:
        percent = float(info['memory_percent'].replace('%', ''))
        if percent > 90:
            health['checks'].append({
                'name': '内存使用',
                'status': 'critical',
                'message': f"内存使用率 {info['memory_percent']}，已超过 90%"
            })
            health['status'] = 'critical'
        elif percent > 80:
            health['checks'].append({
                'name': '内存使用',
                'status': 'warning',
                'message': f"内存使用率 {info['memory_percent']}，已超过 80%"
            })
            if health['status'] == 'healthy':
                health['status'] = 'warning'
        else:
            health['checks'].append({
                'name': '内存使用',
                'status': 'ok',
                'message': f"内存使用率 {info['memory_percent']}"
            })
    
    # 磁盘检查
    if 'disk_percent' in info:
        percent = int(info['disk_percent'].replace('%', ''))
        if percent > 90:
            health['checks'].append({
                'name': '磁盘使用',
                'status': 'critical',
                'message': f"磁盘使用率 {info['disk_percent']}，已超过 90%"
            })
            health['status'] = 'critical'
        elif percent > 80:
            health['checks'].append({
                'name': '磁盘使用',
                'status': 'warning',
                'message': f"磁盘使用率 {info['disk_percent']}，已超过 80%"
            })
            if health['status'] == 'healthy':
                health['status'] = 'warning'
        else:
            health['checks'].append({
                'name': '磁盘使用',
                'status': 'ok',
                'message': f"磁盘使用率 {info['disk_percent']}"
            })
    
    return jsonify(health)

# ========== OTLP Receiver (集成自 token-otel-collector) ==========

import gzip

OTEL_LOG_FILE = Path('/tmp/otel-collector.log')

def log_otel(msg):
    """写入 OTEL 日志"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{timestamp}] {msg}"
    try:
        with open(OTEL_LOG_FILE, 'a') as f:
            f.write(line + '\n')
    except:
        pass

def parse_otlp_protobuf(data):
    """解析 OTLP protobuf 格式的 ExportMetricsServiceRequest"""
    results = []
    
    try:
        pos = 0
        while pos < len(data):
            if pos >= len(data):
                break
            
            tag = data[pos]
            field_num = tag >> 3
            wire_type = tag & 0x07
            pos += 1
            
            if wire_type == 0:  # Varint
                value = 0
                shift = 0
                while pos < len(data):
                    b = data[pos]
                    pos += 1
                    value |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
            
            elif wire_type == 2:  # Length-delimited
                length = 0
                shift = 0
                while pos < len(data):
                    b = data[pos]
                    pos += 1
                    length |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                
                if pos + length > len(data):
                    break
                
                chunk = data[pos:pos + length]
                pos += length
                
                text = chunk.decode('utf-8', errors='ignore')
                
                if 'model.usage' in text or 'tokens' in text.lower():
                    result = extract_metrics_from_chunk(chunk)
                    if result:
                        results.extend(result)
            
            elif wire_type == 1:
                pos += 8
            elif wire_type == 5:
                pos += 4
            else:
                break
    
    except Exception as e:
        log_otel(f"Protobuf parse error: {e}")
    
    return results

def extract_metrics_from_chunk(data):
    """从数据块中提取 metrics"""
    results = []
    
    try:
        pos = 0
        metric_name = None
        metric_value = None
        attributes = {}
        
        while pos < len(data):
            if pos >= len(data):
                break
            
            tag = data[pos]
            field_num = tag >> 3
            wire_type = tag & 0x07
            pos += 1
            
            if wire_type == 0:
                value = 0
                shift = 0
                while pos < len(data):
                    b = data[pos]
                    pos += 1
                    value |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                if metric_name:
                    metric_value = value
            
            elif wire_type == 2:
                length = 0
                shift = 0
                while pos < len(data):
                    b = data[pos]
                    pos += 1
                    length |= (b & 0x7F) << shift
                    if not (b & 0x80):
                        break
                    shift += 7
                
                if pos + length > len(data):
                    break
                
                chunk = data[pos:pos + length]
                pos += length
                
                try:
                    text = chunk.decode('utf-8', errors='strict')
                    if text and len(text) < 100 and text.replace('_', '').replace('.', '').isalnum():
                        if not metric_name:
                            metric_name = text
                except:
                    nested = extract_metrics_from_chunk(chunk)
                    if nested:
                        results.extend(nested)
            
            elif wire_type == 1:
                pos += 8
            elif wire_type == 5:
                pos += 4
            else:
                break
        
        if metric_name and metric_value is not None:
            results.append({
                'name': metric_name,
                'value': metric_value,
                'attributes': attributes
            })
    
    except Exception as e:
        pass
    
    return results

def save_otlp_to_db(record):
    """保存 OTLP 记录到数据库"""
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO token_usage 
            (timestamp, session_id, agent, model, provider, input_tokens, output_tokens,
             cache_read, cache_write, total_tokens, cost_input, cost_output,
             cost_cache_read, cost_cache_write, cost_total, stop_reason, transcript_file)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            record.get('timestamp', datetime.now().isoformat()),
            record.get('session_id', ''),
            record.get('agent', ''),
            record.get('model', 'unknown'),
            record.get('provider', ''),
            record.get('input_tokens', 0),
            record.get('output_tokens', 0),
            record.get('cache_read', 0),
            record.get('cache_write', 0),
            record.get('total_tokens', 0),
            record.get('cost_input', 0),
            record.get('cost_output', 0),
            record.get('cost_cache_read', 0),
            record.get('cost_cache_write', 0),
            record.get('cost_total', 0),
            record.get('stop_reason', ''),
            'otel'
        ))
        
        conn.commit()
        conn.close()
        return True
    
    except Exception as e:
        log_otel(f"保存数据库失败: {e}")
        return False

@app.route('/v1/metrics', methods=['POST'])
def otlp_metrics():
    """接收 OTLP metrics（OpenTelemetry 协议）- 无需认证"""
    try:
        content_length = int(request.headers.get('Content-Length', 0))
        content_encoding = request.headers.get('Content-Encoding', '')
        
        raw_data = request.get_data()
        
        # 解压
        if content_encoding == 'gzip':
            raw_data = gzip.decompress(raw_data)
        
        log_otel(f"OTLP 请求: {len(raw_data)} bytes")
        
        # 解析 protobuf
        metrics = parse_otlp_protobuf(raw_data)
        
        if metrics:
            log_otel(f"解析到 {len(metrics)} 个指标")
            for m in metrics:
                log_otel(f"  - {m.get('name')}: {m.get('value')}")
        
        # 保存原始数据供调试
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        debug_file = Path(f'/tmp/otlp_{timestamp}.bin')
        with open(debug_file, 'wb') as f:
            f.write(raw_data)
        
        return jsonify({'status': 'ok'})
    
    except Exception as e:
        log_otel(f"处理请求失败: {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

@app.route('/v1/metrics', methods=['GET'])
def otlp_metrics_health():
    """OTLP 健康检查"""
    return jsonify({
        'status': 'ok',
        'service': 'token-monitor-otlp',
        'endpoint': '/v1/metrics'
    })

@app.route(f'{API_PREFIX}/otel/status')
def otel_status():
    """OTEL Collector 状态"""
    return jsonify({
        'status': 'integrated',
        'message': 'OTLP receiver 已集成到 Token Monitor',
        'endpoint': '/v1/metrics',
        'log_file': str(OTEL_LOG_FILE)
    })

# ========== 初始化 ==========

init_db()

if __name__ == '__main__':
    # 首次同步
    sync_transcripts()
    app.run(host='0.0.0.0', port=5060, debug=True)