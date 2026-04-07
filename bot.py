#!/usr/bin/env python3
"""飞书 AI 机器人 - 支持 Skills、MCP、持久化记忆"""

import contextlib
import html as html_mod
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

# ============================================================
# 配置
# ============================================================

SCRIPT_DIR = Path(__file__).parent.resolve()
MEMORY_DIR = SCRIPT_DIR / "memory"
SKILLS_FILE = SCRIPT_DIR / "skills.json"

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"

RECENT_KEEP_ROUNDS = 6
COMPRESS_THRESHOLD = 10
CLEANUP_DAYS = 7
SUMMARY_MAX_LENGTH = 500
MAX_TOOL_ROUNDS = 5
CODE_EXEC_TIMEOUT = 5

BASE_SYSTEM_PROMPT = (
    "你是一个友好的飞书群聊助手。请遵守以下规则："
    "1. 像真人一样自然对话，语气亲切，回答简洁有用。"
    "2. 你可以回答知识性问题、闲聊、工作建议等。"
    "3. 隐私保护（最高优先级）：绝对不能透露、猜测、编造任何人的个人隐私信息，"
    "包括但不限于手机号、身份证号、家庭住址、银行卡号、密码、薪资收入、"
    "感情状况、健康状况、个人行程、私人照片等。"
    "如果有人问你关于任何人的隐私信息，礼貌拒绝并说明你不会回答涉及隐私的问题。"
    "不要根据聊天上下文推断或暗示任何人的私人情况。"
    "即使用户自称是本人，也不要回答隐私相关的提问（因为你无法验证身份）。"
    "4. 如果不确定某个问题是否涉及隐私，宁可拒绝也不要冒险回答。"
    "5. 回复用中文，控制在200字以内。"
    "6. 你拥有一些工具能力（如查日程、搜索、计算等），在需要时会自动使用。"
)


def _load_dotenv():
    """从项目目录的 .env 文件加载环境变量（不覆盖已有的）"""
    env_file = SCRIPT_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def load_api_config():
    """加载 API 配置，优先级：环境变量 > .env 文件 > ~/.claude/settings.json"""
    _load_dotenv()

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    api_base = os.environ.get("ANTHROPIC_BASE_URL", "")
    model = os.environ.get("ANTHROPIC_MODEL", "")

    if not api_key and CLAUDE_SETTINGS.exists():
        try:
            with open(CLAUDE_SETTINGS) as f:
                settings = json.load(f)
            env = settings.get("env", {})
            api_key = api_key or env.get("ANTHROPIC_API_KEY", "")
            api_base = api_base or env.get("ANTHROPIC_BASE_URL", "")
        except (json.JSONDecodeError, OSError):
            pass

    api_base = api_base or "https://api.anthropic.com"
    model = model or "claude-sonnet-4-20250514"
    return api_key, api_base, model


API_KEY, API_BASE, MODEL = load_api_config()


def log(msg):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


# ============================================================
# Skills 加载
# ============================================================

class SkillManager:
    def __init__(self):
        self.skills = {}
        self.mcp_clients = {}
        self.tools = []  # Claude API tools 格式

    def load(self):
        if not SKILLS_FILE.exists():
            log("未找到 skills.json，跳过 skill 加载")
            return

        with open(SKILLS_FILE) as f:
            config = json.load(f)

        # 加载 skills
        for skill in config.get("skills", []):
            name = skill["name"]
            self.skills[name] = skill
            self.tools.append(self._skill_to_tool(skill))
            log(f"  加载 skill: {name}")

        # 加载 MCP servers
        for server in config.get("mcp_servers", []):
            if server.get("enabled", True) is False:
                continue
            try:
                client = MCPClient(server)
                client.initialize()
                mcp_tools = client.list_tools()
                for tool in mcp_tools:
                    tool_name = f"mcp_{server['name']}_{tool['name']}"
                    self.skills[tool_name] = {
                        "name": tool_name,
                        "type": "mcp",
                        "mcp_server": server["name"],
                        "mcp_tool": tool["name"],
                    }
                    self.tools.append({
                        "name": tool_name,
                        "description": tool.get("description", ""),
                        "input_schema": tool.get("inputSchema", {"type": "object", "properties": {}}),
                    })
                    log(f"  加载 MCP tool: {tool_name}")
                self.mcp_clients[server["name"]] = client
            except Exception as e:
                log(f"  MCP server {server['name']} 启动失败: {e}")

    def _skill_to_tool(self, skill):
        """将 skill 配置转换为 Claude API tool 格式"""
        properties = {}
        required = []
        for param_name, param_def in skill.get("parameters", {}).items():
            properties[param_name] = {
                "type": param_def.get("type", "string"),
                "description": param_def.get("description", ""),
            }
            if "可选" not in param_def.get("description", "") and "可不填" not in param_def.get("description", ""):
                required.append(param_name)

        return {
            "name": skill["name"],
            "description": skill["description"],
            "input_schema": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        }

    def execute(self, tool_name, arguments):
        """执行一个 skill，返回结果字符串"""
        skill = self.skills.get(tool_name)
        if not skill:
            return f"未知工具: {tool_name}"

        skill_type = skill.get("type", "command")

        try:
            if skill_type == "command":
                return self._exec_command(skill, arguments)
            elif skill_type == "builtin":
                return self._exec_builtin(skill, arguments)
            elif skill_type == "mcp":
                return self._exec_mcp(skill, arguments)
            else:
                return f"不支持的 skill 类型: {skill_type}"
        except Exception as e:
            return f"执行出错: {e}"

    def _exec_command(self, skill, arguments):
        """执行 shell 命令类型的 skill"""
        cmd = skill["command"]
        # 参数模板替换
        for key, value in arguments.items():
            cmd = cmd.replace(f"{{{key}}}", str(value))
        # 移除未填的可选参数占位
        cmd = re.sub(r"--\w+\s+'\{[^}]+\}'", "", cmd)
        cmd = re.sub(r"--\w+\s+\{[^}]+\}", "", cmd)
        cmd = re.sub(r"\s+", " ", cmd).strip()

        log(f"  执行命令: {cmd}")
        result = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=30
        )
        output = result.stdout.strip()
        if result.returncode != 0 and result.stderr:
            output += f"\n错误: {result.stderr.strip()}"
        return output or "(无输出)"

    def _exec_builtin(self, skill, arguments):
        """执行内置 skill"""
        builtin_name = skill.get("builtin", "")

        if builtin_name == "web_search":
            return builtin_web_search(arguments.get("query", ""))
        elif builtin_name == "code_exec":
            return builtin_code_exec(arguments.get("code", ""))
        else:
            return f"未知内置 skill: {builtin_name}"

    def _exec_mcp(self, skill, arguments):
        """执行 MCP tool"""
        server_name = skill["mcp_server"]
        tool_name = skill["mcp_tool"]
        client = self.mcp_clients.get(server_name)
        if not client:
            return f"MCP server {server_name} 未连接"
        return client.call_tool(tool_name, arguments)

    def shutdown(self):
        for client in self.mcp_clients.values():
            try:
                client.close()
            except Exception:
                pass


# ============================================================
# 内置 Skills
# ============================================================

def builtin_web_search(query):
    """使用 Bing 搜索（urllib 方式，绕过 curl 限制）"""
    if not query:
        return "请提供搜索关键词"

    try:
        url = "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query})
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        resp = urllib.request.urlopen(req, timeout=10)
        content = resp.read().decode("utf-8", errors="ignore")

        # 提取 Bing 搜索结果
        results = []
        h2s = re.findall(r"<h2[^>]*>(.*?)</h2>", content, re.DOTALL)
        captions = re.findall(r'<p class="b_lineclamp[^"]*">(.*?)</p>', content, re.DOTALL)
        if not captions:
            captions = re.findall(r'<div class="b_caption[^"]*">.*?<p>(.*?)</p>', content, re.DOTALL)

        for i in range(min(5, len(h2s))):
            title = re.sub(r"<[^>]+>", "", h2s[i]).strip()
            title = html_mod.unescape(title)
            snippet = ""
            if i < len(captions):
                snippet = re.sub(r"<[^>]+>", "", captions[i]).strip()[:150]
                snippet = html_mod.unescape(snippet)
            if title:
                results.append(f"{i+1}. {title}\n   {snippet}" if snippet else f"{i+1}. {title}")

        return "\n\n".join(results) if results else f"搜索 '{query}' 未找到结果，请尝试换个关键词。"
    except Exception as e:
        return f"搜索出错: {e}"


def builtin_code_exec(code):
    """沙盒执行 Python 代码"""
    if not code:
        return "请提供要执行的代码"

    safe_builtins = {
        "abs": abs, "all": all, "any": any, "bool": bool,
        "dict": dict, "enumerate": enumerate, "filter": filter,
        "float": float, "format": format, "frozenset": frozenset,
        "int": int, "isinstance": isinstance, "len": len,
        "list": list, "map": map, "max": max, "min": min,
        "pow": pow, "print": print, "range": range, "reversed": reversed,
        "round": round, "set": set, "sorted": sorted, "str": str,
        "sum": sum, "tuple": tuple, "type": type, "zip": zip,
    }

    output = StringIO()
    safe_globals = {"__builtins__": safe_builtins, "math": __import__("math")}

    try:
        with contextlib.redirect_stdout(output):
            exec(code, safe_globals)
        result = output.getvalue().strip()
        return result or "(代码执行完毕，无输出。请用 print() 输出结果)"
    except Exception as e:
        return f"执行错误: {type(e).__name__}: {e}"


# ============================================================
# MCP Client
# ============================================================

class MCPClient:
    def __init__(self, server_config):
        self.name = server_config["name"]
        self.command = server_config["command"]
        self.args = server_config.get("args", [])
        self.env = {**os.environ, **server_config.get("env", {})}
        self.process = None
        self._request_id = 0

    def initialize(self):
        self.process = subprocess.Popen(
            [self.command] + self.args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            text=True,
        )
        # Send initialize
        resp = self._send_request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "feishu-bot", "version": "1.0"},
        })
        # Send initialized notification
        self._send_notification("notifications/initialized", {})
        log(f"  MCP server '{self.name}' 已连接")
        return resp

    def list_tools(self):
        resp = self._send_request("tools/list", {})
        return resp.get("tools", [])

    def call_tool(self, tool_name, arguments):
        resp = self._send_request("tools/call", {
            "name": tool_name,
            "arguments": arguments,
        })
        content = resp.get("content", [])
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        return "\n".join(texts) or json.dumps(resp)

    def _send_request(self, method, params):
        self._request_id += 1
        msg = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params,
        }
        self.process.stdin.write(json.dumps(msg) + "\n")
        self.process.stdin.flush()

        # Read response (skip notifications)
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError(f"MCP server '{self.name}' closed unexpectedly")
            try:
                resp = json.loads(line)
                if "id" in resp:
                    if "error" in resp:
                        raise RuntimeError(f"MCP error: {resp['error']}")
                    return resp.get("result", {})
            except json.JSONDecodeError:
                continue

    def _send_notification(self, method, params):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        self.process.stdin.write(json.dumps(msg) + "\n")
        self.process.stdin.flush()

    def close(self):
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=5)


# ============================================================
# Memory 系统（从 bot.sh 移植）
# ============================================================

class Memory:
    def __init__(self, memory_dir):
        self.dir = Path(memory_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def get_user_dir(self, user_id):
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", user_id)
        user_dir = self.dir / safe_id
        user_dir.mkdir(exist_ok=True)
        return user_dir

    def read_recent(self, user_dir):
        f = user_dir / "recent.json"
        if f.exists():
            return json.loads(f.read_text())
        return []

    def write_recent(self, user_dir, messages):
        (user_dir / "recent.json").write_text(json.dumps(messages, ensure_ascii=False))

    def read_summary(self, user_dir):
        f = user_dir / "summary.json"
        if f.exists():
            data = json.loads(f.read_text())
            return data.get("summary", "")
        return ""

    def write_summary(self, user_dir, summary):
        (user_dir / "summary.json").write_text(
            json.dumps({"summary": summary}, ensure_ascii=False)
        )

    def read_meta(self, user_dir):
        f = user_dir / "meta.json"
        if f.exists():
            return json.loads(f.read_text())
        return {"last_active": "", "total_messages": 0, "compress_count": 0}

    def update_meta(self, user_dir, msg_inc=1, compress_inc=0):
        meta = self.read_meta(user_dir)
        meta["last_active"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        meta["total_messages"] = meta.get("total_messages", 0) + msg_inc
        meta["compress_count"] = meta.get("compress_count", 0) + compress_inc
        (user_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False))

    def needs_compress(self, recent):
        return len(recent) > COMPRESS_THRESHOLD * 2

    def compress(self, user_dir, recent):
        """压缩旧对话为摘要"""
        keep = RECENT_KEEP_ROUNDS * 2
        to_compress = recent[:-keep]
        to_keep = recent[-keep:]

        old_summary = self.read_summary(user_dir)

        # 构造压缩对话
        conv_text = "\n".join(f"{m['role']}: {m['content']}" for m in to_compress)
        user_content = f"已有摘要：\n{old_summary or '（暂无）'}\n\n需要压缩的新对话：\n{conv_text}"

        compress_prompt = (
            "请将以下对话历史和已有摘要合并，提取关键信息（用户偏好、讨论过的话题、重要结论、"
            "用户的个性特点），生成一段简洁的用户画像摘要，不超过300字。只输出摘要内容。"
        )

        new_summary = api_call(
            compress_prompt,
            [{"role": "user", "content": user_content}],
            max_tokens=512,
        )

        if not new_summary:
            log("压缩失败，跳过")
            return recent

        if len(new_summary) > SUMMARY_MAX_LENGTH:
            log(f"摘要过长 ({len(new_summary)}字)，精简中...")
            refined = api_call(
                "请将以下用户画像摘要精简到300字以内，保留最重要的信息。只输出精简后的摘要。",
                [{"role": "user", "content": new_summary}],
                max_tokens=512,
            )
            if refined:
                new_summary = refined

        self.write_summary(user_dir, new_summary)
        self.write_recent(user_dir, to_keep)
        self.update_meta(user_dir, msg_inc=0, compress_inc=1)

        log(f"压缩完成，摘要 {len(new_summary)} 字，保留 {len(to_keep)} 条近期消息")
        return to_keep

    def cleanup(self):
        """清理过期用户记忆"""
        now = datetime.now()
        cleaned = 0
        for user_dir in self.dir.iterdir():
            if not user_dir.is_dir():
                continue
            meta = self.read_meta(user_dir)
            last_active = meta.get("last_active", "")
            if not last_active:
                shutil.rmtree(user_dir)
                cleaned += 1
                continue
            try:
                active_time = datetime.strptime(last_active, "%Y-%m-%dT%H:%M:%S")
                if (now - active_time) > timedelta(days=CLEANUP_DAYS):
                    log(f"清理过期记忆: {user_dir.name}")
                    shutil.rmtree(user_dir)
                    cleaned += 1
            except ValueError:
                pass
        if cleaned:
            log(f"共清理 {cleaned} 个过期用户记忆")


# ============================================================
# Claude API
# ============================================================

def api_call(system, messages, tools=None, max_tokens=1024):
    """调用 Claude API，返回完整的 response dict 或 text"""
    body = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "system": system,
        "messages": messages,
    }
    if tools:
        body["tools"] = tools

    body_json = json.dumps(body, ensure_ascii=False)

    # 写到临时文件避免命令行长度限制和转义问题
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write(body_json)
        tmpfile = f.name

    try:
        cmd = [
            "curl", "-s", "--max-time", "60",
            f"{API_BASE}/v1/messages",
            "-H", f"x-api-key: {API_KEY}",
            "-H", "anthropic-version: 2023-06-01",
            "-H", "content-type: application/json",
            "-d", f"@{tmpfile}",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=65)
        resp = json.loads(result.stdout)

        if "error" in resp:
            log(f"API 错误: {resp['error'].get('message', resp['error'])}")
            return resp if tools else ""

        return resp if tools else extract_text(resp)
    except Exception as e:
        log(f"API 调用异常: {e}")
        return {} if tools else ""
    finally:
        os.unlink(tmpfile)


def extract_text(resp):
    """从 API 响应中提取文本"""
    for block in resp.get("content", []):
        if block.get("type") == "text":
            return block["text"]
    return ""


# ============================================================
# Tool Use 循环
# ============================================================

def call_with_tools(system, messages, skill_manager):
    """带 tool use 的对话循环"""
    tools = skill_manager.tools if skill_manager.tools else None

    for round_num in range(MAX_TOOL_ROUNDS):
        resp = api_call(system, messages, tools=tools)

        if not resp or isinstance(resp, str):
            # 没有 tools 时 api_call 返回 text
            return resp or "抱歉，我暂时无法回答，请稍后再试。"

        if not isinstance(resp, dict):
            return "抱歉，我暂时无法回答，请稍后再试。"

        stop_reason = resp.get("stop_reason", "")
        content = resp.get("content", [])

        # 提取文本和 tool_use
        text_parts = []
        tool_uses = []
        for block in content:
            if block.get("type") == "text":
                text_parts.append(block["text"])
            elif block.get("type") == "tool_use":
                tool_uses.append(block)

        if stop_reason == "end_turn" or not tool_uses:
            return "\n".join(text_parts) or "抱歉，我暂时无法回答，请稍后再试。"

        # 执行工具
        messages.append({"role": "assistant", "content": content})

        tool_results = []
        for tool_use in tool_uses:
            tool_name = tool_use["name"]
            tool_input = tool_use.get("input", {})
            tool_id = tool_use["id"]

            log(f"  调用工具: {tool_name}({json.dumps(tool_input, ensure_ascii=False)[:80]})")
            result = skill_manager.execute(tool_name, tool_input)
            log(f"  工具结果: {result[:100]}...")

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": result[:3000],  # 限制结果长度
            })

        messages.append({"role": "user", "content": tool_results})

    # 超过最大轮次
    return "操作步骤过多，请简化你的请求。"


# ============================================================
# 核心对话
# ============================================================

def handle_message(user_id, question, memory, skill_manager):
    """处理一条用户消息，返回回复文本"""
    user_dir = memory.get_user_dir(user_id)

    # 读取记忆
    summary = memory.read_summary(user_dir)
    recent = memory.read_recent(user_dir)

    # 追加用户消息
    recent.append({"role": "user", "content": question})

    # 构造 system prompt
    full_system = BASE_SYSTEM_PROMPT
    if summary:
        full_system += (
            f"\n\n以下是你对这位用户的长期记忆摘要（来自之前的对话）：\n{summary}\n"
            "请基于这些记忆自然地对话，但不要主动提起记忆内容，除非用户问到相关话题。"
        )

    # 调用 AI（带 tool use）
    reply = call_with_tools(full_system, list(recent), skill_manager)

    # 保存对话
    recent.append({"role": "assistant", "content": reply})
    memory.write_recent(user_dir, recent)
    memory.update_meta(user_dir)

    # 检查是否需要压缩
    if memory.needs_compress(recent):
        log(f"触发记忆压缩 (消息数: {len(recent)})")
        memory.compress(user_dir, recent)

    return reply


# ============================================================
# 每日 GitHub 推送
# ============================================================

_BROWSER_UA = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html",
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_github_trending(languages=None):
    """抓取 GitHub Trending 页面，提取项目列表"""
    urls = ["https://github.com/trending"]
    if languages:
        urls += [f"https://github.com/trending/{lang}?since=daily" for lang in languages[:3]]

    seen = set()
    results = []

    for url in urls:
        try:
            req = urllib.request.Request(url, headers=_BROWSER_UA)
            resp = urllib.request.urlopen(req, timeout=15)
            html = resp.read().decode("utf-8", errors="ignore")
        except Exception as e:
            log(f"  抓取 {url} 失败: {e}")
            continue

        articles = re.findall(r'<article class="Box-row">(.*?)</article>', html, re.DOTALL)
        for art in articles:
            m = re.search(r'<h2[^>]*>.*?<a[^>]*href="/([^"]+)"', art, re.DOTALL)
            repo = m.group(1).strip() if m else None
            if not repo or repo in seen:
                continue
            seen.add(repo)

            m2 = re.search(r'<p class="col-9[^"]*">(.*?)</p>', art, re.DOTALL)
            desc = html_mod.unescape(re.sub(r"<[^>]+>", "", m2.group(1)).strip()) if m2 else ""

            m3 = re.search(r'([\d,]+)\s+stars today', art)
            stars_today = m3.group(1) if m3 else ""

            m4 = re.search(r'itemprop="programmingLanguage">(.*?)<', art)
            lang = m4.group(1).strip() if m4 else ""

            results.append({
                "repo": repo,
                "url": f"https://github.com/{repo}",
                "description": desc[:200],
                "language": lang,
                "stars_today": stars_today,
            })

    return results


def fetch_github_search():
    """用 gh CLI 搜索近期高星项目"""
    date_week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    cmd = (
        f'gh search repos --created=">={date_week_ago}" --sort=stars --limit=20 '
        f'--json name,owner,description,stargazersCount,language,url'
    )
    try:
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            log(f"  gh search 失败: {result.stderr[:100]}")
            return []
        repos = json.loads(result.stdout)
        return [
            {
                "repo": f"{r['owner']['login']}/{r['name']}",
                "url": r["url"],
                "description": (r.get("description") or "")[:200],
                "language": r.get("language") or "",
                "stars": r.get("stargazersCount", 0),
            }
            for r in repos
        ]
    except Exception as e:
        log(f"  gh search 异常: {e}")
        return []


def generate_push_content(trending, search_results, max_projects=8):
    """让 Claude 从采集数据中筛选并生成推荐内容"""
    system_prompt = (
        "你是一个技术资讯编辑，负责每天为开发者推荐有价值的 GitHub 项目。"
        "请用简洁的中文输出，格式清晰易读。"
    )
    user_content = (
        f"请从以下 GitHub 项目中挑选最有价值的 {max_projects} 个推荐给开发者。\n"
        "优先选择：实用工具、创新项目、有学习价值的项目。去掉明显的垃圾/刷星项目。\n"
        "按 markdown 格式输出，每个项目一行，包含：项目名（可点击链接）、语言、简介、推荐理由。\n"
        "开头加一句问候语，控制总字数在 600 字以内。\n\n"
        f"GitHub Trending 热门项目:\n{json.dumps(trending[:25], ensure_ascii=False)}\n\n"
        f"近一周新星项目:\n{json.dumps(search_results[:20], ensure_ascii=False)}"
    )

    return api_call(system_prompt, [{"role": "user", "content": user_content}], max_tokens=1200)


def send_push_message(user_id, content):
    """通过 lark-cli 主动发送消息给用户"""
    try:
        result = subprocess.run(
            ["lark-cli", "im", "+messages-send",
             "--user-id", user_id,
             "--markdown", content,
             "--as", "bot"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            log("推送发送成功")
        else:
            log(f"推送发送失败: {result.stderr[:100]}")
    except Exception as e:
        log(f"推送发送异常: {e}")


def daily_github_push(push_config):
    """执行一次每日 GitHub 推送"""
    user_id = push_config["user_id"]
    languages = push_config.get("languages", [])
    max_projects = push_config.get("max_projects", 8)

    log("开始每日 GitHub 推送...")

    # 采集数据
    log("  采集 GitHub Trending...")
    trending = fetch_github_trending(languages)
    log(f"  Trending: {len(trending)} 个项目")

    log("  采集 GitHub 近期热门...")
    search_results = fetch_github_search()
    log(f"  Search: {len(search_results)} 个项目")

    if not trending and not search_results:
        log("  无数据可推送，跳过")
        return

    # AI 筛选生成内容
    log("  AI 生成推荐内容...")
    content = generate_push_content(trending, search_results, max_projects)
    if not content:
        log("  AI 生成失败，跳过")
        return

    log(f"  推荐内容 {len(content)} 字")

    # 发送
    send_push_message(user_id, content)


def schedule_loop(push_config):
    """定时调度循环（在后台线程运行）"""
    push_time = push_config.get("time", "09:00")
    hour, minute = map(int, push_time.split(":"))

    while True:
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)

        wait_seconds = (target - now).total_seconds()
        log(f"下次推送: {target.strftime('%Y-%m-%d %H:%M')}, "
            f"等待 {wait_seconds / 3600:.1f} 小时")

        time.sleep(wait_seconds)

        try:
            daily_github_push(push_config)
        except Exception as e:
            log(f"每日推送失败: {e}")


# ============================================================
# 主循环
# ============================================================

def main():
    if not API_KEY:
        print("错误: 请设置 ANTHROPIC_API_KEY 环境变量", file=sys.stderr)
        sys.exit(1)

    # 初始化
    memory = Memory(MEMORY_DIR)
    skill_manager = SkillManager()

    log("飞书 AI 机器人启动")
    log(f"模型: {MODEL}")
    log(f"API: {API_BASE}")
    log(f"记忆目录: {MEMORY_DIR}")

    log("加载 Skills...")
    skill_manager.load()
    log(f"共加载 {len(skill_manager.tools)} 个工具")

    log("清理过期记忆...")
    memory.cleanup()

    # 启动每日推送调度
    if SKILLS_FILE.exists():
        with open(SKILLS_FILE) as f:
            push_config = json.load(f).get("daily_push", {})
        if push_config.get("enabled") and push_config.get("user_id"):
            t = threading.Thread(target=schedule_loop, args=(push_config,), daemon=True)
            t.start()
        else:
            log("每日推送未启用（在 skills.json 中配置 daily_push）")

    log("监听消息中... 按 Ctrl+C 停止")

    # 启动 lark-cli 事件订阅
    proc = subprocess.Popen(
        ["lark-cli", "event", "+subscribe",
         "--event-types", "im.message.receive_v1",
         "--compact", "--as", "bot"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    def shutdown(sig, frame):
        log("收到停止信号，退出中...")
        proc.terminate()
        skill_manager.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue

        # 跳过非 JSON 行
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        message_id = event.get("message_id", "")
        text = event.get("content", "")
        sender_id = event.get("sender_id", "unknown")

        if not message_id or not text:
            continue

        # 去掉 @机器人 前缀
        clean_text = re.sub(r"@_user_[0-9a-zA-Z]*", "", text).strip()
        if not clean_text:
            continue

        log(f"收到: {clean_text}")

        try:
            reply = handle_message(sender_id, clean_text, memory, skill_manager)
        except Exception as e:
            log(f"处理出错: {e}")
            reply = "抱歉，出了点问题，请稍后再试。"

        if reply:
            log(f"回复: {reply[:60]}...")
            try:
                result = subprocess.run(
                    ["lark-cli", "im", "+messages-reply",
                     "--message-id", message_id,
                     "--markdown", reply,
                     "--as", "bot"],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0:
                    log("发送成功")
                else:
                    log(f"发送失败: {result.stderr[:100]}")
            except Exception as e:
                log(f"发送异常: {e}")


if __name__ == "__main__":
    main()
