---
name: llm-gateway
version: 1.1.0
description: "公司 LLM 网关 (LLMBox / LLM Gateway) 的用法总入口。①不依赖 Agent 能力的单轮 LLM 调用直连网关, 不走 ttadk codex: 端点与鉴权 (运行时取 SSO token, Bearer at-<token>)、OpenAI 兼容的 /v1/responses 与 /v1/chat/completions、多模态附图 (必须 base64 内联)、严格 JSON schema 输出、可直接 import 的薄封装 scripts/llmgw.py (重试 / 退避 / 并发 / 结果缓存), 以及实测延迟 / 并发 / 限额数字。②LLM Gateway 上的 Application (应用, 如 bric_feed_zt): x-source 头的含义、个人 SSO 和应用 SK 两种鉴权的区别、ttadk 为什么走不了应用、用 scripts/llmgw-run 让 codex / agy (Antigravity) 用应用 SK 和应用额度跑 (§8)。当任务是『给定提示词 (可带图) 要一个结构化结论』、要把研判搬到 Dorado / Merlin / 无 codex 的机器、现有链路想从 ttadk codex exec 迁成直连, 或用户提到 LLM Gateway / LLMBox 的 Application / 应用 SK / x-source / 应用额度 / 让 codex 或 agy 走某个应用、报 not authorized for tenant 时使用。要读写文件、多步工具调用、委派 subagent 的仍然用 codex (见 §1)。"
metadata:
  requires:
    bins: ["ttadk"]
    siblings: ["sheet-parallel-labeling"]
---

# llm-gateway: LLM 网关直连与 Application 用法

**一句话**: `ttadk codex` 背后就是公司 LLM 网关 (LLMBox) 的 OpenAI 兼容接口, 鉴权是
`Authorization: Bearer at-<SSO access token>`。单轮任务直接发 HTTP 即可, 不需要起 codex 进程。

实测结论和原始数字见仓库外的调研报告
`/root/workspace/cc-relay-hub/reports/工具开发-LLM网关直连skill/01-调研.md` (2026-12-12)。

## 1. 直连还是 codex

| 任务形态 | 用什么 | 为什么 |
|---|---|---|
| 给定提示词 (可带图) 要一段文本或一个 JSON | 直连 | 单轮, 不需要 agent |
| 一批样本逐条分类 / 打标 / 研判 | 直连 | 同上, 并发和缓存自己控制 |
| 要模型自己读目录下的文件再判 | codex, 或改成把文件内容内联进提示词 | 直连没有文件工具 |
| 要模型运行脚本 (抽帧 / 查数 / 跑命令) | codex | 需要 shell 工具 |
| 多步推进 / 自己决定下一步调什么 | codex | 需要 agent 循环 |
| 要委派 subagent (`multi_agent_v2`) | codex | 直连没有这个概念 |

直连相比 codex 少掉的坑: 冷启动挂死、`-C` 工作目录、项目 trust_level、推理档位静默退回 none、
并发时模型静默退化成 `model=auto`、`~/.codex` 下共享 sqlite、单参数 128KB 上限、AGENTS.md 全局指令干扰。
直连多出来的事: 图要自己转 base64, 文件内容要自己拼进提示词, 以及**生产网 devbox 上必须先处理 IPv6 的坑 (§6.1)**。

## 2. 凭证 (运行时取, 不落盘)

```bash
ttadk auth token sso --format json    # -> {"type":"sso","token":"<40 字符>","expiresAt":"..."}
```

- 请求头: `Authorization: Bearer at-<token>` (**`at-` 前缀必须有**), 外加 `x-source: ttadk`。
  `x-source` 填的是网关上的 Application 名; 想用别的应用 (如 bric_feed_zt) 的额度, 见 §8 (要换成应用 SK)。
- 凭证实体在 `~/.ttadk/auth.json` 的 `credentials.BYTEDANCE_SSO_TOKEN`, **14 天有效、不自动续**
  (本盒上次 12-01 登录 -> 12-15 过期)。`ttadk auth status` 看剩余有效期。
- 过期后要人工走 SSO 设备授权, 本盒有两个网络坑 (IPv4 不通 + 内置超时太短), 用这条:
  ```bash
  NODE_OPTIONS="--dns-result-order=ipv6first --no-network-family-autoselection --require <预加载脚本>" \
    ttadk auth login sso
  ```
  细节见 memory `ttadk-codex-batch-labeling` 的「登录」一节; 让用户自己在会话里 `! <命令>` 最省事。
- **代码里一律运行时调 `ttadk auth token sso` 取**, 不要把 token 写进配置、仓库、日志或报告。
  `scripts/llmgw.py` 已经这么做 (进程内缓存 5 分钟)。
- **无 ttadk / 无 SSO 的机器** (Dorado、Merlin、调度容器): 网关支持服务密钥, 环境变量
  `LLMGW_SERVICE_SECRET`, 同样包成 `at-<secret>` 发 (abox 的 `~/.llmbox/lib/_common.sh` 里就是这个口子)。
  **这个密钥怎么申请还没确认, 要先找人**; 在拿到之前, Dorado 上只能把本机取到的 token 当参数传进去,
  那样 14 天就得换一次, 不适合常驻任务。`scripts/llmgw.py` 认 `LLMGW_SERVICE_SECRET` / `LLMGW_TOKEN`。

## 3. 端点

基址按优先级 (ttadk 自己也是并行探这四个, 取先返回的):

| 基址 | 场景 |
|---|---|
| `https://llmbox-global.byteintl.net` | 第一优先, 本盒 (生产网 SG) 实测可直连 |
| `https://llmbox.tiktok-row.net` | TikTok ROW |
| `https://llmbox.bytedance.net` | CN |
| `https://llmbox.byteintl.net` | ByteIntl |

| 路径 | 协议 | 实测 |
|---|---|---|
| `GET /v1/models` | - | 可用模型 + 实时健康度 + 支持的推理档位 |
| `POST /v1/responses` | openai-responses (网关原生, codex 走这个) | 文本 / 多模态 / json_schema / SSE 流式都通 |
| `POST /v1/chat/completions` | openai-chat-completions 兼容层 | 文本 / 多模态 / json_schema 都通, 推荐 (OpenAI SDK 直接能用) |

模型 (2026-12-12 本盒可见 11 个): `gpt-5.6-terra` (默认, 周桐 11-19 定)、`gpt-6.1-sol`、`gpt-6.2-sol`、
`gemini-4-neon`、`gemini-4-hydrogen`、`glm-5.3`、`glm-5.3-flash`、`kimi-k3`、`kimi-k2.5`、
`deepseek-v4.1-flash`、`gpt-5.4`。清单会变, 用前跑 `GET /v1/models` 或 `ttadk models`。
`gpt-5.6-terra` 支持档位 low / medium / high / xhigh / max, **网关默认 medium**
(注意: 走 codex 时默认是 none, 两边默认不一样, 迁移时要显式写档位才对得上)。

## 4. 最小示例

### 4.1 薄封装 (推荐)

```python
import sys; sys.path.insert(0, "/root/.agents/skills/llm-gateway/scripts")   # 本机挂载点
from llmgw import LlmGateway

SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["label", "reason"],
          "properties": {"label": {"type": "string", "enum": ["risk", "normal"]},
                         "reason": {"type": "string"}}}

gw = LlmGateway()                               # 默认 gpt-5.6-terra + effort medium
print(gw.ask("用一句中文说明什么是刷单"))         # 纯文本
print(gw.ask("这几张图有没有站外引流? 给结论和理由",
             images=["/abs/a.jpg", "/abs/b.jpg"], schema=SCHEMA))   # 多模态 + 严格 JSON

# 一批样本: 单条失败不拖垮整批, cache_dir 让中断后可续跑
rows = gw.ask_many([{"prompt": p, "images": imgs, "schema": SCHEMA, "key": cid}
                    for cid, p, imgs in jobs],
                   workers=3, cache_dir="/path/cache")
print(gw.stats)   # {'calls':..,'retries':..,'input_tokens':..,'output_tokens':..}
```

`ask` 的参数: `prompt, images=(), schema=None, system=None, effort=None, model=None, max_output_tokens=None`。
`schema` 给了就返回 dict (网关 strict 模式保证形状), 不给返回字符串。

### 4.2 裸 HTTP (别的语言 / 想看原始形状时)

```python
# chat/completions: 多模态 + 严格 JSON
payload = {
  "model": "gpt-5.6-terra",
  "messages": [{"role": "user", "content": [
      {"type": "text", "text": "判断这张图有没有站外引流"},
      {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,...."}}]}],
  "reasoning_effort": "low",
  "response_format": {"type": "json_schema",
                      "json_schema": {"name": "v", "strict": True, "schema": SCHEMA}},
}
# -> POST https://llmbox-global.byteintl.net/v1/chat/completions
#    Authorization: Bearer at-<token>;  x-source: ttadk
#    返回 choices[0].message.content 是 JSON 字符串, usage.{prompt,completion}_tokens
```

```python
# responses (网关原生): 字段名不一样, 注意别混
payload = {
  "model": "gpt-5.6-terra",
  "input": [{"role": "user", "content": [
      {"type": "input_text", "text": "..."},
      {"type": "input_image", "image_url": "data:image/jpeg;base64,...."}]}],
  "reasoning": {"effort": "low"},
  "text": {"format": {"type": "json_schema", "name": "v", "strict": True, "schema": SCHEMA}},
  "stream": False,
}
# -> 返回 output[] 里 type=="message" 的 content[].text; usage.{input,output}_tokens
```

流式: `"stream": true`, 返回 `text/event-stream`, 事件类型 `response.created` /
`response.output_text.delta` / `response.completed` (usage 在最后一个事件的 `response.usage`)。

## 5. 实测数字 (2026-12-12, 本盒 -> llmbox-global, gpt-5.6-terra, effort low)

**前提: 必须先解决 IPv6 的坑 (§6.1), 否则每次请求白等 10 秒以上。下面是解决之后的数。**

| 场景 | 耗时 | 备注 |
|---|---|---|
| 纯文本单轮 (输出约 100 token) | 2.4 - 3.0 秒 | `/v1/chat/completions` 与 `/v1/responses` 差不多 |
| 带 1 张图 (约 1300 token) | 3.0 - 4.4 秒 | base64 内联 |
| 带 2 张图 (输入 2600 token) | 4.0 秒 | - |
| 流式 | 首个事件 1.45 秒, 全程 1.67 秒 | 是真流式, 能拿到增量 |
| 4 条串行 | 整批 10.2 秒 | 24 条/分 |
| 4 条并发 (2 条带图) | 整批 4.2 秒 | 57 条/分 |
| 8 条并发 (4 条带图) | 整批 4.5 秒 | 108 条/分 |
| 同一条提示词走 `ttadk codex exec` | 6 秒 | 直连约 2.5 秒; 差的是 codex 的进程启动和 agent 循环 |

并发 8 路时单条延迟没有变差 (2.0 - 4.4 秒), 吞吐基本线性涨。**但别据此直接开几十路**:
这是 8 路的数, 更高并发没测; 并且 codex 侧的经验是 terra 并发高时会报 `exceed your limit`。
放量前自己量一遍 N=1 / 8 / 想用的并发数的整批耗时, 比完再定。

输入缓存: 重复发同样前缀 (相同图 / 相同规则文本) 时 `usage.input_tokens_details.cached_tokens`
会命中 (实测两张图第二次发命中 2048)。批量任务把不变的部分放在提示词前面更省。

限额: 撞到吞吐限额时报文里有 `exceed your limit` (codex 侧也是认这个串重试)。
`llmgw.py` 对 429 / 5xx / 含 `exceed your limit` 等字样的报文退避重试 (基数 20 秒 x 次数, 带抖动, 最多 4 次)。

## 6. 已知坑

### 6.1 生产网 devbox: 必须 IPv6 优先, 否则每次请求白等 10 秒以上

`llmbox-global.byteintl.net` 同时有 A 和 AAAA 记录, 但本盒上**四个 IPv4 地址全部 ENETUNREACH,
只有 IPv6 通**。Python 的 `getaddrinfo` 把 IPv4 排在前面, `urllib` / `requests` / `httpx` 都是
按顺序逐个试连, 于是每次请求先串行撞完 4 个死地址再走 IPv6。实测代价:

- 单条请求 2.5 秒 -> 13 - 24 秒; 并发时放大到 100 - 460 秒 (一开始误以为是网关限流, 查了半天)。
- `curl` 和 `codex` (Rust) 走 happy-eyeballs 并行试两族, 所以它们没事 —— 这也是「codex 比直连快」
  的唯一原因; 修好之后直连比 codex 快一倍以上。

`scripts/llmgw.py` 已经在 import 时把 `socket.getaddrinfo` 的结果按 IPv6 优先重排 (只改顺序,
不丢地址, 别的环境无副作用; `LLMGW_NO_V6_FIRST=1` 可关)。自己写请求代码时记得照做:

```python
_orig = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_orig(*a, **k),
                                            key=lambda r: 0 if r[0] == socket.AF_INET6 else 1)
```

**延迟不对劲时第一个怀疑这条**: `python3 -c "import socket;print(socket.getaddrinfo('llmbox-global.byteintl.net',443,type=socket.SOCK_STREAM))"`
看顺序, 再逐个 IP `connect` 试通不通。

### 6.2 其它

1. **图不能给内网 URL**。给 `https://tosv-sg.tiktok-row.org/...` 这类办公网 TOS 链接会 400:
   `code: invalid_value; message: Error while downloading file.` (`param: url`) —— 网关是在服务端下载,
   下不到公司内网。**一律读成 base64 data URL 内联**。
2. **`at-` 前缀**。`Authorization: Bearer <token>` 不加 `at-` 直接 401。
3. **两套协议字段名不通用**。`responses` 用 `input` / `reasoning.effort` / `text.format`;
   `chat/completions` 用 `messages` / `reasoning_effort` / `response_format`。混着写会被静默忽略或报 400。
4. **默认推理档位不一样**: 网关默认 medium, 走 codex 时是 none。从 codex 迁过来要显式写档位,
   否则「同一条提示词结果不一样」会白查半天。
5. **json_schema strict 的要求和 codex `--output-schema` 一样**: 每层 object 都要
   `additionalProperties: false` + `required` 列全字段, 否则报 400。
6. `response.model` 返回的是网关内部的 ptu 编号 (如 `ptu_2015`), 不是请求里的模型名, 不要拿它核对模型。
7. 输出很长 (几百条映射) 时照样会撞 `max_completion_tokens` 断流, 和 codex 一样要拆批。
8. SSO token 14 天到期前没人续, 所有直连链路一起停。常驻 / 调度任务上线前先把服务密钥的事解决 (§2)。

## 7. 从 `ttadk codex exec` 迁过来的对照

| codex 写法 | 直连写法 |
|---|---|
| `-m gpt-5.6-terra` | `model="gpt-5.6-terra"` |
| `-c model_reasoning_effort=medium` | `effort="medium"` (不写则网关默认 medium) |
| 提示词走命令行参数 / stdin | `prompt=` 字符串, 没有 128KB 上限 |
| `-i 图1 -i 图2` | `images=[路径...]` (自动 base64) |
| `--output-schema s.json -o out.json` | `schema=<dict>`, 直接拿到 dict |
| `timeout 1800` 包一层 | `timeout_s=` (默认 900) |
| 并发错开 6 秒防模型退化 | 不需要; 8 路并发实测吞吐线性 (§5), 但更高并发自己量过再放 |
| 从 log / rollout grep `model:` 核对实际模型 | 不需要, 模型是请求参数, 不会被静默换掉 |
| 结果缓存成 `<name>.json`, 存在就跳过 | `ask_many(cache_dir=...)` 同样语义 |
| 提示词里写「读 X.json」 | 把 X.json 的内容拼进 `prompt` |
| 提示词里写「跑脚本抽帧」 | 不支持, 要么脚本先备好图, 要么这步留给 codex |

## 8. Application (应用): 用应用 SK 和应用额度跑

LLM Gateway 网页 (`gdp.tiktok-row.net/llmbox/config/applications/<id>`) 上的 Application, 比如
`bric_feed_zt` (ID 1493), 有自己的可用模型、每分钟请求数 (QPM) 和每日 token 限额。
下面这些规则是 2026-12-14 在本盒上实测确认的。

### 8.1 网关怎么认应用

- **`x-source` 请求头填应用名**, 不是用户名。网关把它当租户 (tenant); 默认的 `ttadk` 本身也是一个应用。
- **鉴权和 x-source 是两件事**, 组合起来有三种情况:

| Authorization | x-source | 结果 | 用量记在 |
|---|---|---|---|
| at-<个人 SSO> | ttadk (默认) | 通 | ttadk 应用 / 个人 |
| at-<个人 SSO> | bric_feed_zt | 401 not authorized for tenant | - |
| sk-<应用 SK> | bric_feed_zt | 通 | bric_feed_zt 应用 |

- 第二行的完整报错: `unauthorized: user "tong.zhou1" is not authorized for tenant "bric_feed_zt"`。
  12-14 实测: 即使是应用管理员, 而且把自己加进了 UserGroup, 两个网关域名都还是 401。
  个人身份怎样才能被应用授权, 目前还没查清; **要用应用额度就用应用 SK**。
- 应用 SK 不会像 SSO 那样 14 天过期, 适合 cron / 告警这类无人值守的任务。代价是网关只看到应用, 看不到具体是谁调的。

### 8.2 ttadk 走不了应用

- `~/.ttadk/setting.json` 的 `llm_request_headers.<工具>` 可以覆盖 `X-Source` (用户配置优先于系统默认),
  但 ttadk 会把**自己的 SSO token** 强塞进 `TTADK_OPENAI_API_KEY`
  (`@byted/ttadk/dist/core/ai-tools/profiles/codex.js:57`), 用户配置的 `Authorization` 头盖不掉它,
  结果就是上表第二行的 401。
- 这个 setting.json **只有全局一份** (不支持项目级)。改了它, 本机所有 `ttadk codex` (cron、告警) 都会切过去,
  别为了测试去改全局文件。要测就用临时 HOME: 把 `~/.ttadk/*` 软链过去, 只放一份改过的 setting.json。
- 环境变量 `TTADK_X_SOURCE` 只影响 ttadk 查额度和拉模型列表, 不影响 codex 发出去的请求。

### 8.3 SK 放哪

```bash
umask 077; mkdir -p ~/.config/llmbox/apps
printf 'LLMGW_APP_SK=%s\n' 'sk-...' > ~/.config/llmbox/apps/<应用名>.env   # 从应用页「SK 管理」复制
chmod 600 ~/.config/llmbox/apps/<应用名>.env
```

- 本盒已放好 `bric_feed_zt.env`。SK 是共享密钥, 拿到就能花应用额度: 不进代码、仓库、日志、报告、截图。
- 环境变量 `LLMGW_APP_SK` 优先于文件 (适合 Dorado / Merlin 这类靠密钥注入的环境)。

### 8.4 三种用法

**Python 单轮 (llmgw.py)**: 只多一个 `app=` 参数, 其余用法同 §4。也可以设环境变量 `LLMGW_APP=<应用名>`。

```python
gw = LlmGateway(app="bric_feed_zt")     # 用应用 SK 鉴权, x-source=bric_feed_zt
gw.models()                              # ['gpt-5.6', 'gpt-5.6-sol', 'gpt-5.6-terra']
```

**codex / agy (scripts/llmgw-run, 已软链到 `~/.local/bin/llmgw-run`)**:

```bash
llmgw-run bric_feed_zt models                                   # 应用能用哪些模型, 顺带验 SK
llmgw-run bric_feed_zt codex exec --skip-git-repo-check -C <dir> -i g1.jpg \
    --output-schema schema.json -o out.json - < prompt.md       # 等价于 ttadk codex ... exec ...
llmgw-run bric_feed_zt agy -p "总结一下当前目录"                 # Antigravity, 工具调用正常
```

- 默认模型 `gpt-5.6-terra`, 用 `LLMGW_MODEL=...` 改, 或者在参数里自己写 `-m` / `--model`。
- 迁移现有脚本: 把 `ttadk codex --skip-check -m gpt-5.6-terra` 换成 `llmgw-run bric_feed_zt codex -m gpt-5.6-terra`,
  后面的 `-c ...` / `exec ...` 参数都不用动。不再经过 ttadk 的登录检查, 也就不会出现「ttadk 登录过期」这类失败。
- 应用的 QPM 是所有用这个 SK 的脚本共享的 (bric_feed_zt 是 120), 多条链路一起切过来前先算总量。

### 8.5 agy (Antigravity) 接网关的细节

agy 内置了一套网关模式 (`ttadk agy --no-native` 用的就是它), 靠这些环境变量驱动:

| 变量 | 含义 |
|---|---|
| AGY_LLM_GATEWAY_URL | 网关基址, 不带 /v1 |
| AGY_LLM_GATEWAY_API_KEY | bearer: 应用 SK, 或 at-<SSO> |
| AGY_LLM_GATEWAY_HEADERS | JSON, 放 {"X-Source":"<应用名>"} |
| AGY_LLM_GATEWAY_MODELS | 逗号分隔的可选模型 |
| AGY_LLM_GATEWAY_TIER_PRO / _FLASH / _FLASH_LITE | 各档位用的模型 (子代理用 FLASH) |
| AGY_LLM_GATEWAY_WIRE_PROTOCOL | google-genai (默认) 或 openai |

- **应用 SK 路由（含 `gemini-4-neon` 与 `gpt-*`）均需设 `WIRE_PROTOCOL=openai`**。实测 `bric_feed_zt` 下的 `gemini-4-neon` 在 `/v1/chat/completions` 与 `/v1/responses` 正常响应，而在 `/v1beta/models/...` 返回 `404: no deployment found`；因此 `llmgw-run <app> agy` 默认设 `WIRE_PROTOCOL=openai`（如某应用单独开通了 Google GenAI `/v1beta` 部署，可显式设 `AGY_LLM_GATEWAY_WIRE_PROTOCOL=""` 覆盖）。
- **WIRE_PROTOCOL 取值非法时** (比如 `google-genai`、`responses`、`openai-responses`), agy 不会报错, 而是静默退回 Google 账号登录,
  报 `You are not logged into Antigravity`, 看起来像登录问题。
- 要同时传 `--model`, 否则模型选择也可能落回账号模式；`llmgw-run` 已自动解析命令行 `--model` / `-m` 并为 `gemini-4-neon` 等系列展开 `-high/-xhigh/-medium/-low` effort 变体（保证 `/effort` 与 `--model gemini-4-neon-medium` 可用），同时自动 `unset GEMINI_API_KEY / GOOGLE_GEMINI_BASE_URL / GOOGLE_API_KEY`。
- 交互式 agy (含 agy-hub 拉起的对话) 也能按单会话进程级隔离接入：个人模式与网关模式共用本地 SQLite，可通过 `agy -r <conv_id> --model <target>` 在个人额度与 LLM-Gateway 之间切换并完整保留上下文。

