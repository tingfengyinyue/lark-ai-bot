# Feishu Bot - 飞书 AI 聊天机器人

基于 Claude API + [lark-cli](https://github.com/nicoxiang/lark-cli) 的飞书智能聊天机器人。支持自然对话、工具调用（日程/任务/文档/搜索/计算）、MCP 协议扩展和持久化记忆。

## 功能

- **自然对话** — 像真人一样聊天，自动保护用户隐私
- **持久化记忆** — 自动记住对话上下文，长期对话会压缩为用户画像摘要
- **Skills 工具调用** — 通过 Claude function calling 自动调用工具：
  - 飞书日程查询/创建
  - 飞书任务管理
  - 飞书文档搜索
  - 联网搜索（Bing）
  - Python 代码执行
- **MCP 协议** — 支持接入任意 MCP Server 扩展能力
- **配置化** — 所有 Skills 和 MCP Server 通过 `skills.json` 配置，无需改代码

## 前置条件

- Python 3.8+
- [lark-cli](https://github.com/nicoxiang/lark-cli) — 已安装并配置好飞书应用
- Claude API Key（Anthropic 官方或兼容的代理服务）

## 快速开始

### 1. 克隆项目

```bash
git clone https://github.com/YOUR_USERNAME/feishu-bot.git
cd feishu-bot
```

### 2. 配置 lark-cli

参考 [lark-cli 文档](https://github.com/nicoxiang/lark-cli) 完成飞书应用配置：

```bash
lark-cli config set --app-id YOUR_APP_ID --app-secret YOUR_APP_SECRET
```

飞书应用需要开启以下权限：
- 接收消息事件 (`im.message.receive_v1`)
- 发送消息
- 日历读写（如需日程功能）
- 任务读写（如需任务功能）

### 3. 配置 API Key

复制 `.env.example` 为 `.env` 并填写你的 API Key：

```bash
cp .env.example .env
# 编辑 .env，填入你的 ANTHROPIC_API_KEY
```

也支持通过环境变量设置：

```bash
export ANTHROPIC_API_KEY=your-key-here
export ANTHROPIC_BASE_URL=https://api.anthropic.com  # 可选，默认官方地址
export ANTHROPIC_MODEL=claude-sonnet-4-20250514       # 可选，默认 claude-sonnet-4-20250514
```

### 4. 启动

```bash
python3 bot.py
```

## Skills 配置

编辑 `skills.json` 来添加/修改工具。支持三种类型：

### command 类型 — 执行 shell 命令

```json
{
  "name": "lark_calendar_agenda",
  "description": "查询用户今天或指定日期的日程安排",
  "parameters": {
    "start": { "type": "string", "description": "查询日期，格式 YYYY-MM-DD，默认今天，可不填" }
  },
  "type": "command",
  "command": "lark-cli calendar +agenda --start {start} --as user"
}
```

参数通过 `{param}` 模板替换。描述中包含"可选"或"可不填"的参数不会被标记为 required。

### builtin 类型 — 内置功能

```json
{
  "name": "web_search",
  "description": "联网搜索实时信息",
  "parameters": { "query": { "type": "string", "description": "搜索关键词" } },
  "type": "builtin",
  "builtin": "web_search"
}
```

内置 builtin：`web_search`（Bing 搜索）、`code_exec`（Python 沙盒执行）

### MCP Server

在 `skills.json` 的 `mcp_servers` 中配置：

```json
{
  "mcp_servers": [
    {
      "name": "my-server",
      "command": "npx",
      "args": ["-y", "@anthropic/mcp-server-example"],
      "enabled": true
    }
  ]
}
```

## 每日 GitHub 推送

每天定时推送 GitHub 热门项目推荐到飞书，数据来自 GitHub Trending + GitHub Search API，由 Claude AI 筛选总结。

在 `skills.json` 中配置 `daily_push`：

```json
{
  "daily_push": {
    "enabled": true,
    "time": "09:00",
    "user_id": "ou_your_open_id_here",
    "languages": ["python", "go", "typescript", "rust"],
    "max_projects": 8
  }
}
```

- `user_id`: 你的飞书 open_id（发消息给 bot 后在 `memory/` 目录中可找到）
- `languages`: 关注的编程语言（用于 Trending 过滤）
- `max_projects`: 每次推荐的项目数量
- `time`: 推送时间（HH:MM 格式）

需要安装 [gh CLI](https://cli.github.com/) 并登录（`gh auth login`），用于搜索近期热门项目。

## 记忆系统

- 每个用户独立存储在 `memory/<user_id>/` 目录
- `recent.json` — 最近对话（保留最近 6 轮）
- `summary.json` — 压缩后的用户画像摘要
- `meta.json` — 元数据（最后活跃时间等）
- 超过 10 轮自动触发压缩，7 天无活动自动清理

## 项目结构

```
feishu-bot/
├── bot.py          # 主程序
├── skills.json     # Skills + MCP 配置
├── .env.example    # 环境变量模板
├── .gitignore
└── memory/         # 运行时记忆数据（自动创建，已 gitignore）
```

## License

MIT
