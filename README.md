# 游戏补档 MCP 服务器（game-pipeline-mcp）

把已经跑通的补档流水线（收求档 → 找资源 → 筛图 → 下载打包 → 双盘上传分享 → 发文章）封装成标准 **MCP（Model Context Protocol）服务器**。任何支持 MCP 的 AI 客户端（Claude Desktop、Cursor、Cherry Studio、Cline、自研 Agent 等）都能直接调用这 11 个工具，不用再手敲 Python。

- 传输方式：stdio + 换行分隔 JSON-RPC 2.0
- 零框架依赖：不需要 `pip install mcp`，只依赖 `requests` + `nudenet` 等业务库
- 所有危险操作（上传、发文）默认按编号幂等，重复调用不会重复上传/重复发文

---

## 一、目录结构

```
game-pipeline-mcp/
├─ server.py                  # MCP 服务端（initialize / tools/list / tools/call / ping）
├─ tools.py                   # 11 个工具的实现与注册
├─ pipeline_core.py           # 内置打包引擎（从 game-pipeline/pipeline.py 移植并修 bug）
├─ gpconfig.py                # 配置加载与校验
├─ gpstate.py                 # 批次状态 / 缓存 / 日志（幂等核心）
├─ gparticle.py               # Gutenberg 文章生成、简介抓取、链接加密
├─ gpimages.py                # 图片下载 + NudeNet 检测 + 媒体库上传
├─ gpmatch.py                 # 标题归一化、镜像索引、模糊匹配、页面解析
├─ providers/
│  ├─ base.py                 # CloudDrive / Site 抽象接口
│  ├─ baidu.py                # 百度网盘适配器
│  ├─ quark.py                # 夸克网盘适配器（调本机 CLI）
│  ├─ wordpress.py            # WordPress 适配器（bridge / REST 双模式）
│  └─ __init__.py             # 适配器注册表
├─ wordpress/
│  └─ game-pipeline-bridge.php  # 站点桥接插件（评论标记 / 媒体库 / 发文 / 区块）
├─ config.example.json        # 配置模板（复制成 config.json）
├─ config.json                # 本机实际配置（不含任何密钥）
├─ requirements.txt
└─ README.md
```

---

## 二、环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| Python | 3.9+（本机 3.12 验证） | 不要用 Windows 商店占位 `python.exe`，要用真实解释器 |
| Bandizip | `bz.exe` 命令行可用 | 解压 + 7z 分卷都靠它 |
| Node.js | 16+ | 只有夸克上传需要 |
| 夸克 CLI | `quark-drive.cjs` | 用本机已授权的夸克账号 |
| WordPress | 6.0+ / PHP 7.4+ | 建议装 bridge 插件；也可用 REST + 应用密码 |
| 磁盘 | 至少 3 倍游戏体积 | 下载 + 解压 + 压缩 + 分卷 + 解压目录副本 |

Python 依赖：

```bash
python -m pip install -r requirements.txt
# requests / nudenet / onnxruntime / Pillow / opencv-python-headless
```

`nudenet` 自带 `320n.onnx`，**首次检测不需要联网下模型**。

---

## 三、安装

### 1. 复制配置

```bash
cd game-pipeline-mcp
copy config.example.json config.json
```

然后按 **第八节「换环境要改什么」** 逐项填 `config.json`。凭证不要写进配置。

### 2. 配置凭证（只走环境变量 / creds 目录）

| 凭证 | 放哪 | 用途 |
|---|---|---|
| 百度登录态 | `creds_dir/baidu_cookies.json`（cookie 键值 JSON） | 列目录、下载、上传、分享 |
| 站点 bridge 密钥 | 环境变量 `GAME_PIPELINE_KEY` | 读未标记评论、传媒体、发文、读区块 |
| WordPress 应用密码 | 环境变量 `WP_APP_PASSWORD` + `wordpress.rest_user` | 仅 REST 模式需要 |
| 夸克授权 | 已在 `quark-drive.cjs` 所在账号目录里 | 上传/分享 |

> 百度 cookie 失效会报 `errno=-6`；重新扫码导出覆盖 `baidu_cookies.json` 即可。

### 3. 安装站点桥接（推荐）

标准 WP REST **读不到** `wp_commentmeta` 里的 `zibll_child_comment_mark`，所以「未标记」必须靠 PHP。把 `wordpress/game-pipeline-bridge.php` 上传到：

```
wp-content/mu-plugins/game-pipeline-bridge.php
```

在 `wp-config.php` 加一行（值换成你自己的长随机串）：

```php
define('GAME_PIPELINE_KEY', '这里是一串足够长的随机字符串');
```

本机环境变量用同一个值。装好后访问：

```
https://你的站点/wp-json/game-pipeline/v1/health
```

应返回 `{"ok":true,...}`（不带密钥会 401，属正常）。

> bridge 同时会为带 `gp_ai_generated=1` 的文章在 `wp_head` 输出 `<meta name="ai-generated" content="true">`，并把三个 AI 标识 meta 注册进 REST（`show_in_rest`）。

不想装插件时，把 `wordpress.mode` 改成 `rest` 并配 `rest_user` + 应用密码；代价是评论标记读不到（`marked=null`）、`titles_moshi` 等 meta 可能写不进去。

### 4. 自检

```bash
python server.py --check
python server.py --check --online   # 额外验证站点与百度登录态
```

`problems` 为空、`nudenet: ok`、`baidu_token: true` 即可开工。

---

## 四、接入 MCP 客户端

### Claude Desktop

编辑 `claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "game-pipeline": {
      "command": "C:\\Path\\To\\python.exe",
      "args": [
        "E:\\AI\\game-pipeline-mcp\\server.py",
        "--config",
        "E:\\AI\\game-pipeline-mcp\\config.json"
      ],
      "env": {
        "GAME_PIPELINE_KEY": "与站点 wp-config 相同的值",
        "WP_APP_PASSWORD": "abcd efgh ijkl mnop"
      }
    }
  }
}
```

### Cursor

项目根目录 `.cursor/mcp.json`（结构同上，键名同样是 `mcpServers`）：

```json
{
  "mcpServers": {
    "game-pipeline": {
      "command": "C:\\Path\\To\\python.exe",
      "args": ["E:\\AI\\game-pipeline-mcp\\server.py"],
      "env": { "GAME_PIPELINE_KEY": "..." }
    }
  }
}
```

### 其他兼容 MCP 的软件

只要支持 **stdio MCP** 就能接：命令 `python`，参数 `server.py --config config.json`，工作目录随意（服务端会自己解析路径）。不需要 `mcp` Python 包，也不需要 HTTP 端口。

> Windows 下建议在客户端配置里写 Python 的**绝对路径**；如果 `python` 指向应用商店占位程序，会直接失败。

---

## 五、完整链路（推荐调用顺序）

```
collect_requests      收未标记求档，抽游戏名
      ↓
dedupe_against_site   和站内标题 + 镜像索引查重
      ↓
search_sources        找文章页、封面、正文图、百度链接
      ↓
screen_images         NudeNet 筛图 + 上传媒体库（upload=true）
      ↓
build_package         下载 → 解压 → 删引流 → 重组 → 7z 分卷
      ↓
upload_baidu          分卷按 Z01/Z02 上传百度
upload_quark          分卷按 Z01/Z02 上传夸克
      ↓
share_links           双盘无码分享（各 2 条）
      ↓
create_article        生成 Gutenberg 文章并发布（draft/publish）
      ↓（可选，补标老文章）
mark_existing_articles 给已发布文章补 AI 标识（幂等）
```

每一步都把结果写进 `state/state.json`，下一步能自动复用。示例（MCP 客户端里的自然语言）：

> 先 `collect_requests` 扫最近 200 条；把候选交给 `dedupe_against_site`；对留下的每个名字 `search_sources`；命中后 `build_package`，再 `upload_baidu`、`upload_quark`、`share_links`，最后 `create_article` 存草稿。

单独重跑某一步：加 `"force": true`。例如 `build_package` 传 `force` 会重新下载打包；不传则检测到成品和分卷都在就跳过。

长任务可以中途取消：客户端发 MCP 标准 `notifications/cancelled`（`requestId` 用 `tools/call` 的 id）后，工具会在下一个检查点返回 `isError=true`、文本「失败：已被用户取消」。检查点是逐文件下载、逐层解压、百度逐个分片、双盘逐个上传；**Bandizip 子进程本身不可中断**，只能等当前这一层解压/压缩跑完。已完成的下载与上传进度按幂等规则保留。

> 已经发布、但没有 AI 标识的老文章，用 `mark_existing_articles` 传 `post_ids` 补；先 `dry_run:true` 看会改哪些，再实际执行。重复执行只会返回 `already_marked`。

---

## 六、工具参考

所有工具返回 JSON 文本；失败时 MCP 结果 `isError=true`，文本以「失败：」开头。

### 1. `collect_requests`

从留言板拉未标记评论，筛掉闲聊，抽候选游戏名。

| 输入 | 类型 | 说明 |
|---|---|---|
| `post_id` | int | 留言板文章 ID；`0`/不传 = 全站最近评论 |
| `limit` | int | 最多扫描条数，默认 `requests.max_scan`（500） |
| `since` | string | 只要该时间之后的评论（ISO8601） |
| `include_marked` | bool | 连已标记的也返回 |
| `extra_keywords` | string[] | 追加求档关键词 |

输出要点：`requests[]`（`comment_id / raw / game_names[{name,confidence}] / date`）、`unmarked_request_count`、`skipped[]`、`notes`。

### 2. `dedupe_against_site`

候选名与站内文章标题（REST 全量）+ 镜像站 `search-data.js` 索引比对。

| 输入 | 类型 | 说明 |
|---|---|---|
| `items` | object[] | `[{game, comment_id?}]` |
| `games` | string[] | 简写，直接传名字数组 |
| `use_last_scan` | bool | 不传 items 时用最近一次 `collect_requests` 结果（默认 true） |
| `threshold` | number | 相似度阈值，默认 0.82 |
| `use_mirror_index` | bool | 是否把镜像索引算进语料 |

输出：`kept[]`（未收录）、`duplicates[]`（含 `matches[{title,score,source,link}]`）、`corpus` 统计。

### 3. `search_sources`

在镜像站索引里找文章，抓封面、正文图、百度/夸克链接。索引本地缓存 6 小时。

| 输入 | 类型 | 说明 |
|---|---|---|
| `game` / `query` | string | 游戏名或标题关键词（必填） |
| `num` | string | 本站编号；传入则结果写入批次状态 |
| `limit` | int | 候选数，默认 5 |
| `fetch_pages` | int | 抓取前几个候选页，默认 3 |
| `refresh_index` | bool | 忽略缓存重下 `search-data.js` |
| `min_score` | number | 索引匹配下限，默认 0.45 |

输出：`best`（`title/page_url/cover/images/baidu_links/quark_links`）、`candidates[]`、`errors[]`。

### 4. `screen_images`

下载图片 → NudeNet 检测 → 剔除露点 → 封面排第一 → 最多 5 张 → 可上传媒体库。

| 输入 | 类型 | 说明 |
|---|---|---|
| `num` | string | 不传 `images` 时用该编号的 `search_sources` 结果 |
| `images` | string[] | 图片 URL 列表 |
| `cover` | string | 封面 URL，排第一 |
| `upload` | bool | 上传到 WordPress 媒体库（默认 false） |
| `post_id` | int | 媒体挂到哪篇文章（可空） |
| `threshold` | number | 检测阈值，默认 0.35 |
| `max` | int | 最多保留几张，默认 5 |
| `keep_local` | bool | 保留 ASCII 临时文件 |

输出：`kept[]`（`url/width/height/attachment_id/att_url`）、`removed[]`（含命中类别与分数）、`errors[]`。

### 5. `build_package`

下载 → 逐层解压 → 删引流 → 重组 → 7z 分卷 → 出成品。

| 输入 | 类型 | 说明 |
|---|---|---|
| `num` | string | 本站编号（必填） |
| `folder` | string | 百度 `/游戏补档/<folder>`；不传按编号自动找 |
| `plat` | string | `PC` 或 `PC+PE` |
| `name` | string | 成品目录名，默认 folder 去掉编号 |
| `clean_raw` | bool | 完成后删原始下载与解压中间件 |
| `force` | bool | 忽略已完成状态重跑 |

输出：`dest`、`volumes[]`、`groups{Z01,Z02}`、`leaks_removed`、`elapsed_seconds`、`engine`、`log_tail`。

### 6. `upload_baidu`

分卷按 Z01（只放 `.001`）/ Z02（`.002` 起）上传到 `/游戏补档/<num>-Z01|Z02`，返回目录 `fid`。

| 输入 | 说明 |
|---|---|
| `num` | 编号（必填） |
| `dest_dir` | 成品目录，默认从状态推断 |
| `force` | 重传 |

输出：`dirs[{name,path,fid,files[]}]`；已存在同尺寸文件会跳过。

### 7. `upload_quark`

同上，调用本机 `quark-drive.cjs` 的 `create-folder` / `upload`。

输出：`dirs[{name,fid,files[]}]`。

### 8. `share_links`

给 Z01/Z02 生成百度无码分享 + 夸克永久无码分享。

| 输入 | 说明 |
|---|---|
| `num` | 编号（必填） |
| `force` | 重建分享 |

输出：`baidu[2]`、`quark[2]`（顺序固定 Z01、Z02）。

### 9. `create_article`

生成 Gutenberg 文章（区块 11380 的下载区结构）并创建到 WordPress。

| 输入 | 类型 | 说明 |
|---|---|---|
| `num` | string | 编号（必填） |
| `game` | string | 游戏名，默认取批次状态 |
| `plat` | string | `PC` / `PC+PE`（决定标题前缀和分类） |
| `source_url` | string | 源站文章页，用于抓简介 |
| `image_urls` | string[] | 已上传媒体库的图片 URL |
| `baidu_links` / `quark_links` | string[] | 各 2 条；默认取 `share_links` 结果 |
| `intro_lines` | string[] | 直接给简介，跳过抓取 |
| `title` | string | 覆盖默认标题 |
| `status` | string | `draft` / `publish` / `pending` / `private` |
| `categories` | int[] | 默认 `[PC 或 PE 分类]` |
| `topics` | int[] | 专题 term ID，默认 `[wordpress.topic_id]`（锁区游戏 93） |
| `tags` | string[] | 不传按标题自动打标签 |
| `meta` | object | 覆盖 `titles_moshi / text / text_bg_color` |
| `author` | int | 默认 1 |
| `dry_run` | bool | 只返回标题和 HTML，不调站点 |
| `ai_marker` | bool | 是否写 AI 标识，默认取 `article.ai_marker.enabled` |
| `ai_note` | string | 覆盖文首 AI 声明文案 |
| `auto_images` | bool | 缺图时自动搜图+检测+上传（默认 true） |
| `auto_share` | bool | 缺链接时自动调 `share_links` |
| `force` | bool | 已发过也再发一篇 |

输出：`post_id`、`link`、`status`、`title`、`images`、`baidu`、`quark`、`source_url`、`categories`、`topics`、`ai_generated`。

> 区块 11380 的内容如果含 `{{QUARK1}}` / `{{QUARK2}}` / `{{BAIDU1}}` / `{{BAIDU2}}` / `{{IMAGES}}` / `{{INTRO}}` 占位符，会直接套用站点区块；没有占位符时用内置的同结构模板（避免把区块里的旧链接带进新文章）。

### 10. `pipeline_status`

查批次：已完成阶段、成品分卷数、链接、文章、下一步。输入 `{num?, include_logs?}`。不传 `num` 列全部。

### 11. `mark_existing_articles`

给**已经发布**的文章补 AI 标识（开头标签 + 声明 + `AI生成` 标签 + meta），幂等；需要 bridge。旧文章里落在文末的声明也会被移到开头。

| 输入 | 类型 | 说明 |
|---|---|---|
| `post_ids` | int[] | 要补标的文章 ID（必填） |
| `note` | string | 覆盖文首声明文案 |
| `tag` | string | 标签名，默认 `AI生成` |
| `dry_run` | bool | 只预览会改哪些，不写站点 |

输出：`results[{id,status,move_to_front,add_badge,add_note,add_meta,add_tag}]`；`status` 为 `marked` / `already_marked` / `would_mark` / `not_found` / `update_failed`。

---

## 七、状态与幂等

状态文件：`<state_dir>/state.json`，日志：`<state_dir>/logs/<num>.log`，缓存：`<state_dir>/cache/`。

| 阶段键 | 写入工具 | 跳过条件 |
|---|---|---|
| `packaged` | build_package | `dest` 存在且有分卷 |
| `uploaded_baidu` | upload_baidu | 有 `dirs` 记录 |
| `uploaded_quark` | upload_quark | 有 `dirs` 记录 |
| `shared` | share_links | 百度+夸克链接都在 |
| `article` | create_article | 有 `post_id` |

想彻底重来：传 `force: true`；或删掉状态文件里对应编号（`paths.state_dir/state.json`，默认在 `config.json` 旁的 `state/`，别误删成品）。

`upload_quark` 额外用 `quark_progress` 记逐文件进度：中断后重跑只补没传完的分卷，全部完成时该字段会被清空。想整批重传就传 `force: true`。

---

## 八、换环境要改什么（迁移清单）

> **这是换机器/换站时唯一需要通读的章节。** 改完跑 `python server.py --check`。

### 8.1 `config.json` 必改项

| 配置键 | 改成什么 | 怎么查 |
|---|---|---|
| `paths.work_root` | 下载/解压/压缩的工作盘，留 3 倍游戏体积 | 自建空目录 |
| `paths.download_dir` | 成品输出目录 | 自建 |
| `paths.bandizip` | `bz.exe` 绝对路径 | Bandizip 安装目录 |
| `paths.creds_dir` | 凭证目录 | 放 `baidu_cookies.json` |
| `paths.state_dir` | 状态目录，默认相对 `state` | 可留空用默认 |
| `paths.ascii_tmp` | 筛图临时目录，必须纯 ASCII 路径 | 留空则用 `<work_root>/ascii_tmp`，再退化到系统临时目录 |
| `paths.pipeline_script` | 原版 `pipeline.py`；留空则用内置引擎 | 不想复用原实现就留空 |
| `paths.pipeline_mode` | `auto`（有脚本就调原版）/ `subprocess` / `internal` | 见 8.4 |
| `paths.node` | `node.exe` 绝对路径 | `where node` |
| `paths.quark_cli` | `quark-drive.cjs` 绝对路径 | 夸克账号目录 |
| `baidu.upload_root` | 网盘里的补档根目录，如 `/游戏补档` | 百度网盘网页 |
| `baidu.share_pwd` | `0000` = 无提取码（4 位且必须） | 一般不改 |
| `quark.parent_fid` | 夸克上传的父目录 fid | 夸克网页 URL 或 CLI `browse` |
| `wordpress.base_url` | 你的 WP 站点 | 浏览器 |
| `wordpress.mode` | `bridge`（推荐）/ `rest` / `auto` | 装没装桥接插件 |
| `wordpress.request_board_post_id` | 留言板文章 ID；`0` = 全站最近评论 | 后台文章 ID |
| `wordpress.pc_category_id` / `pe_category_id` | PC / 安卓分类 ID | 后台分类 URL 的 `tag_ID` |
| `wordpress.topic_id` / `topic_taxonomy` | 专题 term ID 与分类法名（锁区游戏 93 / `topics`） | 后台专题 / `/wp-json/wp/v2/topics` |
| `wordpress.author_id` | 发文作者 ID，默认 1 | 后台用户 |
| `wordpress.template_block_id` | 可重用区块 ID（11380） | 后台「可重用区块」 |
| `wordpress.link_encrypt_prefix` | 下载链接加密跳转前缀 | 你的加密服务 |
| `wordpress.titles_meta` | 标题前缀插件 meta | 站点插件约定 |
| `article.ai_marker` | AI 标识：`enabled`、`add_tag`、`tag`、`badge`、`note` | 默认开启，标签 `AI生成`、顶部标签 `AI 自动化整理发布` |
| `source.index_url` | 镜像站 `search-data.js` 完整 URL | 浏览器能打开 |
| `source.page_base` | 镜像文章页根地址 | 与索引同站 |
| `source.fallback_search` | 源站搜索 URL，`{q}` 占位 | 源站 `?s=` |
| `source.referer` | 图片防盗链 Referer | 一般同 page_base |
| `download_url_files` | 放进压缩包根目录的本站 `.url` 文件 | 自己准备 4 个 |
| `leak_rules.name_keywords` | 源站引流文件名/文件夹名关键词 | 遇到新引流名就加 |
| `requests.keywords` | 求档话术关键词 | 按站点语言调 |
| `images.blocked_classes` / `threshold` | 露点类别与阈值 | 默认即可 |

### 8.2 凭证（不进 config.json）

```powershell
$env:GAME_PIPELINE_KEY = "与站点 wp-config 的 GAME_PIPELINE_KEY 相同"
$env:WP_APP_PASSWORD   = "你的 WordPress 应用密码（只在 REST 模式用）"
```

> 本机部署把 bridge key 单独放在 `creds/game_pipeline_key.txt`（权限 600）；MCP 客户端的 `env` 必须填同一个值，不要把 key 写进 `config.json` 或 README。

MCP 客户端里放 `env`，不要写进 README/仓库。

### 8.3 站点侧要改的

1. 上传 `game-pipeline-bridge.php` 到 `wp-content/mu-plugins/`；
2. `wp-config.php` 定义 `GAME_PIPELINE_KEY`；
3. 确认分类 ID、作者 ID、可重用区块 ID；
4. 如果主题的评论标记键不是 `zibll_child_comment_mark`，改 `wordpress.comment_mark_key`；
5. 想用标题前缀，确认 `titles_moshi / text / text_bg_color` 三个 meta 键与插件一致。

### 8.4 打包引擎二选一

| 模式 | 行为 | 适合 |
|---|---|---|
| `auto` + 配了 `pipeline_script` | 调原版 `pipeline.py`（读到它自己的 config.json） | 本机已跑通的旧环境 |
| `internal` / `pipeline_script` 留空 | 用 `pipeline_core.py` | 换机器、没有原版脚本 |

内置引擎相对原版的差异：

1. 修了 `restructure` 里 `shutil.move` 目标已存在的崩溃（原版在 369 上炸过）；
2. 同名文件先比尺寸再比 md5，内容不同保留 `.dupN`，不静默覆盖；
3. 分卷不足 2 卷会报错而不是继续；
4. 每步都有结构化日志和跳过逻辑。

**注意**：`auto` 且配了脚本时，路径以原版 `pipeline.py` 旁边的 `config.json` 为准，不是 MCP 这份。两边不一致时把 `pipeline_mode` 改成 `internal`。

### 8.5 换网盘 / 换站点（写代码）

- 网盘：实现 `providers/base.py` 的 `CloudDrive`（`ensure_dir` / `upload_file` / `list_dir` / `share_dir` / 可选 `download_file`），在 `providers/__init__.py` 注册。
- 站点：实现 `Site`（`list_pending_comments` / `list_posts` / `upload_media` / `create_post` / `get_block`），注册即可。
- 工具层只依赖抽象接口，不需要改 `tools.py`。

---

## 九、已知坑（换环境会再踩一遍）

1. **百度 create 必须 `a=commit` 且数据放表单 body**：放 query 会 `errno=2`。
2. **superfile2 必须带 `app_id=250528&channel=chunlei&clienttype=0&web=1`**，少一个就可能 403。
3. **precreate 的 `block_list` 是每个 4MB 分片的 md5 列表**，不是整文件 md5；尺寸不符会 commit 失败。
4. **百度分享 `pwd` 必须 4 位**；`0000` 实测等于无提取码，`period=0` 永久，`eflag=0`。
5. **百度下载 dlink 要带 `User-Agent: pan.baidu.com`**，否则可能 403；dlink 有时效，别缓存太久。
6. **解压必须按文件魔数判断类型**（`Rar!` / `PK\x03\x04` / `7z\xbc\xaf\x27\x1c`），源站常把 RAR 改名成 `.jpg`。
7. **分卷副文件（`.z01/.r00/.002`）不要单独解**，只解主文件，Bandizip 会自动带出分卷。
8. **最多 8 层套娃**；每层解完只有「单个文件/单个目录里的单个压缩包」才继续往下钻。
9. **引流规则要同时匹配文件名和文件夹名**；删完必须二次校验，有残留直接中止，不能带病打包。
10. **压缩后不足 2 卷要按总量均分重压**；Z01 只放 `.001`，Z02 放 `.002` 及之后，顺序不能乱。
11. **Bandizip 命令**：`bz c -fmt:7z -v:2048MB -l:5 -y <输出.7z> <目录>`；`bz x -y -o:<目录> <压缩包>`。
12. **OpenCV/NudeNet 读不了中文路径**：下载后先复制/落到 ASCII 临时目录、ASCII 文件名再检测。本实现全程如此。
13. **NudeNet 只认这 5 类露点**：`FEMALE_GENITALIA_EXPOSED`、`MALE_GENITALIA_EXPOSED`、`FEMALE_BREAST_EXPOSED`、`BUTTOCKS_EXPOSED`、`ANUS_EXPOSED`，阈值 0.35；`*_COVERED` 不剔除。
14. **镜像站封面排第一，每篇最多 5 张**；封面也要过检测，命中同样剔除。
15. **媒体库必须走 `media_handle_sideload`**（bridge 内），这样才会落到 OSS；直接 REST 上传也走 `/wp/v2/media`。
16. **评论「未标记」= `wp_commentmeta` 里没有 `zibll_child_comment_mark` 或值为空**；标准 REST 读不到这个 meta，必须用 bridge 或直连数据库。
17. **文章标题前缀是插件 meta**：`titles_moshi=text`、`text=站友求档`、`text_bg_color=jb-green`；用 REST 时这些键可能被忽略。
18. **发文参数**：`post_status=publish|draft`、`post_author=1`、分类 PC(5)/PE(9)、专题用 `topics` 分类法的 93（`锁区游戏`，不是 category）；站点不同 ID 必须自己查。
19. **下载链接要包成** `https://enc.<你的域名>/netdisk/<base64url(原始链接)>`，base64url **去掉 `=` 填充**。
20. **文章简介抓取要截断到「百度网盘：」之前**，否则把源站下载区文字也抄进来。
21. **夸克 CLI 输出是 NDJSON**，要逐行 `json.loads`，从 `data.fid` / `data.share_url` 取；上传成功判定看 `上传成功` 或 `successCount`。
22. **夸克 `create-folder` 对已存在目录可能不返回 fid**；本实现会退化为 `search --search-type dir` 找同名目录。
23. **夸克分享参数**：`--url-type 1 --expired-type 1` 才是永久无码。
24. **百度 cookie 失效的典型错误是 `errno=-6`**；重新导出 `baidu_cookies.json`，不要改代码。
25. **bridge 返回 404** = 插件没装/路径不对；**403** = `X-Pipeline-Key` 与站点不一致。
26. **Windows 下 MCP 客户端要写 Python 绝对路径**；`python` 可能指向应用商店占位程序（0 字节）。
27. **原版 `pipeline.py` 的 `restructure` 有崩溃 bug**（同名目录已存在），内置引擎已修；继续用原版时要留意。
28. **图片下载会偶发超时**：单张失败只记入 `errors`，不会让整批失败；重跑 `screen_images` 即可补。
29. **幂等靠状态 + 文件校验，不靠时间**：`force=true` 才重跑；状态文件坏了会自动备份为 `.broken` 并从空状态继续。
30. **下载/压缩很占盘**：`clean_raw` 会删原始下载和解压中间件，但保留成品与解压目录副本。
31. **bridge 上传大图受 PHP 限制**：`post_max_size` / `upload_max_filesize` 建议 ≥ 16M；不够时 `media-sideload` 会失败（工具会在 `errors` 里报，不会中断整批）。
32. **简介抓取会去掉 h1 和发布日期**：镜像页从 `<main>` 开始取，源站页从 `article-content` 开始取，都截断到下载区之前。
33. **AI 标识是五层**：① 标题前缀（bridge 在 `the_title` 过滤器加的「AI整理」胶囊 `gp-ai-title-prefix`，只在装了 bridge 时出现）② 正文开头的 `gp-ai-badge` 胶囊 + `gp-ai-note` 声明 ③ `AI生成` 标签 ④ post meta（`gp_ai_generated` / `gp_ai_tool` / `gp_ai_at`）⑤ `wp_head` 里的 `<meta name="ai-generated" content="true">`。新文章自动写在开头；已发布文章用 `mark_existing_articles` 补/挪到开头，幂等。REST 模式没有 ① 和 ⑤，但 ②③④ 仍在；`ai_marker:false` 可整体关闭。
34. **专题不是分类**：`topics` 是独立分类法（锁区游戏 = term 93），要传给 `wp_set_object_terms`；塞进 `categories` 会被 WP 静默丢弃（不报错也不生效）。
35. **取消只能停在检查点**：`notifications/cancelled` 不会杀 Bandizip / 夸克 CLI 子进程，只会让工具在下一轮循环前退出。

---

## 十、故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动即 `配置加载失败` | 没复制 config.json / 必填项空 | `python server.py --check` 看 problems |
| `bridge 未安装或路径不对（404）` | mu-plugin 没放对 | 放到 `wp-content/mu-plugins/` |
| `X-Pipeline-Key 不正确（403）` | 环境变量与 wp-config 不一致 | 改成同一个值，重启客户端 |
| `百度 bdstoken 获取失败` | cookie 过期 | 重新导出 `baidu_cookies.json` |
| `百度 errno=-6` | 未登录/风控 | 同上；换网络或稍后重试 |
| 夸克 `未授权` | 授权过期 | 对该账号重新 `login` |
| `找不到编号 X 的成品目录` | 还没打包 / 目录名不含编号 | 先 `build_package`，或传 `dest_dir` |
| `分卷不足 2 个` | 压缩失败或被手动删 | 重跑 `build_package`（force） |
| 图片全被剔除 | 阈值太低/封面本身露点 | 调 `images.threshold` 或换封面 |
| `nudenet 未安装` | 缺依赖 | `pip install nudenet onnxruntime` |
| 文章 meta 没生效 | 用了 REST 模式 | 装 bridge，或把 meta 注册到 REST |

日志：`state/logs/<num>.log`（业务）、`state/logs/<num>.pipeline.log`（外部 pipeline 完整输出）。

---

## 十一、安全

- 本仓库**不含任何 cookie、密码、密钥**；`config.json` 只有路径和站点参数。
- 百度 cookie、bridge 密钥、应用密码都等于账号权限，不要提交、不要贴聊天记录。
- bridge 只监听站内 REST，密钥错误直接 401/403；生产环境建议再加 IP 白名单或仅内网。
- 上传/发文是真实写操作；先在测试站跑 `dry_run` 和 `draft`，确认结构后再 `publish`。
