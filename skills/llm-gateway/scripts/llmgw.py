"""LLM 网关 (LLMBox) 直连: 单轮研判用的薄封装。

和 `ttadk codex exec` 走同一个网关、同一份企业订阅额度, 但不起 codex 进程、不落盘、不要求 git 仓库,
因此能在 Dorado / Merlin / 任意机器上跑 (前提是那台机器能拿到凭证, 见 SKILL.md §2)。

用法:
    from llmgw import LlmGateway
    gw = LlmGateway()
    print(gw.ask("用一句话说明什么是刷单"))
    print(gw.ask("这张图有没有站外引流", images=["/path/a.jpg"], schema=SCHEMA))
    for r in gw.ask_many([{"prompt": p, "images": [f]} for p, f in jobs], workers=3):
        ...
"""
import base64
import json
import mimetypes
import os
import random
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

# 生产网 devbox 的坑: llmbox 域名的 A 记录全部不可达 (ENETUNREACH), 只有 AAAA 通。
# Python 的 getaddrinfo 把 IPv4 排在前面, urllib / requests 都是按顺序逐个试连, 于是每次请求
# 先白等一串连接失败 (本盒实测每次请求多花 10 秒以上, 并发时放大到几分钟)。curl 和 codex (Rust)
# 走 happy-eyeballs 所以没事。把 IPv6 排到前面, 等价于 Node 的 --dns-result-order=ipv6first。
# 其它环境 (IPv4 可达) 不受影响: 排序只改顺序, 不去掉任何地址。
_ORIG_GETADDRINFO = socket.getaddrinfo


def _getaddrinfo_v6_first(*args, **kwargs):
    return sorted(_ORIG_GETADDRINFO(*args, **kwargs),
                  key=lambda r: 0 if r[0] == socket.AF_INET6 else 1)


if os.environ.get("LLMGW_NO_V6_FIRST") != "1":
    socket.getaddrinfo = _getaddrinfo_v6_first

# ── 可调参数 ────────────────────────────────────────────────────────────────────
BASE_URL = os.environ.get("LLMGW_BASE_URL", "https://llmbox-global.byteintl.net")
DEFAULT_MODEL = "gpt-5.6-terra"     # 2026-11-19 周桐定的默认模型; `ttadk models` / GET /v1/models 看当前可用
DEFAULT_EFFORT = "medium"           # 推理档位 low / medium / high / xhigh / max; 网关默认 medium
REQUEST_TIMEOUT_S = 900             # 单次 HTTP 超时(秒): 带图 + 高推理档会很慢, 给足
MAX_TRIES = 4                       # 单条最多尝试几次(含首次)
BACKOFF_BASE_S = 20                 # 退避基数(秒): 第 k 次重试等 BACKOFF_BASE_S * k * (0.75~1.25)
TOKEN_TTL_S = 300                   # 进程内缓存 token 多久(秒); ttadk 侧 token 本身 14 天有效
DEFAULT_WORKERS = 8                 # ask_many 默认并发; 8 路实测吞吐线性, 更高没测过(见 SKILL.md §5)
PROGRESS_EVERY_S = 60               # 非 TTY 下进度打印的最小间隔(秒)
APP_SK_DIR = os.path.expanduser("~/.config/llmbox/apps")   # 应用 SK 存放处: <应用名>.env, 内容 LLMGW_APP_SK=sk-..., 权限 600

_RETRY_MARKS = ("exceed your limit", "rate limit", "too many requests",
                "overloaded", "timeout", "temporarily")


class LlmGatewayError(RuntimeError):
    pass


class LlmGateway:
    """一个实例 = 一套默认模型 / 档位 / 重试策略; 线程安全, 多线程共用一个实例即可。"""

    def __init__(self, model=DEFAULT_MODEL, effort=DEFAULT_EFFORT, base_url=BASE_URL,
                 timeout_s=REQUEST_TIMEOUT_S, max_tries=MAX_TRIES, verbose=True, app=None):
        """app: 网关上的 Application 名 (如 "bric_feed_zt")。给了就用该应用的 SK 鉴权、
        x-source 填应用名, 用量记在应用上; 不给则走个人 SSO + x-source: ttadk (见 SKILL.md §8)。"""
        self.app = app or os.environ.get("LLMGW_APP") or None
        self.source = self.app or "ttadk"
        self.model = model
        self.effort = effort
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.max_tries = max_tries
        self.verbose = verbose
        self.stats = {"calls": 0, "retries": 0, "input_tokens": 0, "output_tokens": 0}
        self._tok = (None, 0.0)
        self._tok_lock = threading.Lock()
        self._stats_lock = threading.Lock()

    # ── 凭证 ───────────────────────────────────────────────────────────────────
    def _token(self):
        """运行时取 bearer; 不落盘。优先环境变量, 否则问 ttadk。"""
        with self._tok_lock:
            tok, until = self._tok
            if tok and time.time() < until:
                return tok
            secret = os.environ.get("LLMGW_SERVICE_SECRET") or os.environ.get("LLMGW_TOKEN")
            if self.app:
                tok = _app_sk(self.app)
            elif secret:
                tok = secret if secret.startswith(("at-", "sk-")) else "at-" + secret
            else:
                out = subprocess.run(["ttadk", "auth", "token", "sso", "--format", "json"],
                                     capture_output=True, text=True, timeout=120)
                if out.returncode != 0:
                    raise LlmGatewayError(
                        "拿不到网关凭证: ttadk auth token sso 失败 (%s)。本机登录态可能过期, "
                        "见 skill §2 重新 SSO 登录; 无 ttadk 的机器请设 LLMGW_SERVICE_SECRET。"
                        % (out.stderr or "").strip()[-200:])
                tok = "at-" + json.loads(out.stdout)["token"]
            self._tok = (tok, time.time() + TOKEN_TTL_S)
            return tok

    # ── HTTP ──────────────────────────────────────────────────────────────────
    def _post(self, path, payload):
        req = urllib.request.Request(self.base_url + path,
                                     data=json.dumps(payload).encode(), method="POST")
        req.add_header("Authorization", "Bearer " + self._token())
        req.add_header("Content-Type", "application/json")
        req.add_header("x-source", self.source)
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                return r.status, r.read().decode("utf-8", "replace"), time.time() - t0
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace"), time.time() - t0
        except Exception as e:
            return None, repr(e), time.time() - t0

    def _call(self, path, payload, what):
        for k in range(self.max_tries):
            status, body, took = self._post(path, payload)
            with self._stats_lock:
                self.stats["calls"] += 1
            if status == 200:
                return json.loads(body), took
            retryable = status is None or status == 429 or (status or 0) >= 500 \
                or any(m in body.lower() for m in _RETRY_MARKS)
            last = k == self.max_tries - 1
            if not retryable or last:
                raise LlmGatewayError("%s 失败 status=%s 第 %d 次: %s" % (what, status, k + 1, body[:500]))
            wait = BACKOFF_BASE_S * (k + 1) * (0.75 + random.random() * 0.5)
            with self._stats_lock:
                self.stats["retries"] += 1
            self._log("%s status=%s, %.0f 秒后重试(第 %d 次): %s" % (what, status, wait, k + 1, body[:200]))
            time.sleep(wait)

    def _log(self, msg):
        if self.verbose:
            print("  [llmgw] " + msg, flush=True)

    # ── 单轮问答 ───────────────────────────────────────────────────────────────
    def ask(self, prompt, images=(), schema=None, system=None, effort=None, model=None,
            max_output_tokens=None, what="ask"):
        """一次单轮请求。schema 给了就返回 dict(网关按 json_schema 严格约束), 否则返回文本。

        images: 本地文件路径或 data URL; 网关下载不了公司内网 URL, 一律转 base64 内联。
        """
        content = [{"type": "text", "text": prompt}]
        for p in images:
            content.append({"type": "image_url", "image_url": {"url": _image_url(p)}})
        messages = ([{"role": "system", "content": system}] if system else []) \
            + [{"role": "user", "content": content}]
        payload = {"model": model or self.model, "messages": messages,
                   "reasoning_effort": effort or self.effort}
        if max_output_tokens:
            payload["max_completion_tokens"] = max_output_tokens
        if schema is not None:
            payload["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "out", "strict": True, "schema": schema}}
        d, took = self._call("/v1/chat/completions", payload, what)
        u = d.get("usage") or {}
        with self._stats_lock:
            self.stats["input_tokens"] += u.get("prompt_tokens", 0)
            self.stats["output_tokens"] += u.get("completion_tokens", 0)
        text = d["choices"][0]["message"]["content"]
        if schema is None:
            return text
        try:
            return json.loads(text)
        except ValueError as e:
            raise LlmGatewayError("%s 返回的不是合法 JSON: %r / %s" % (what, e, text[:500]))

    # ── 批量 ───────────────────────────────────────────────────────────────────
    def ask_many(self, jobs, workers=DEFAULT_WORKERS, cache_dir=None):
        """并发跑一批 ask。jobs 是 ask 的 kwargs 列表; 返回和 jobs 同序的结果列表。

        cache_dir 给了就按 job 的 key(或内容哈希)把结果缓存成 <key>.json, 已有则跳过: 为重跑而写。
        单条失败不拖垮整批, 结果里放 {"_error": "..."}。
        """
        from concurrent.futures import ThreadPoolExecutor
        import hashlib
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)
        done = [0]
        t0 = time.time()
        last = [t0]
        lock = threading.Lock()

        def run(i_job):
            i, job = i_job
            job = dict(job)
            key = job.pop("key", None) or hashlib.md5(
                json.dumps(job, sort_keys=True, default=str).encode()).hexdigest()[:12]
            path = os.path.join(cache_dir, key + ".json") if cache_dir else None
            if path and os.path.exists(path):
                with open(path) as f:
                    return json.load(f)
            try:
                r = self.ask(what="job %s" % key, **job)
            except Exception as e:
                r = {"_error": repr(e)}
            if path and "_error" not in (r if isinstance(r, dict) else {}):
                with open(path + ".part", "w") as f:
                    json.dump(r, f, ensure_ascii=False, indent=1)
                os.replace(path + ".part", path)
            with lock:
                done[0] += 1
                el = time.time() - t0
                if time.time() - last[0] >= PROGRESS_EVERY_S or done[0] == len(jobs):
                    last[0] = time.time()
                    self._log("%d/%d 条, 已用 %.0f 秒, %.1f 条/分" % (
                        done[0], len(jobs), el, done[0] / max(el, 1) * 60))
            return r

        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(run, enumerate(jobs)))

    # ── 杂项 ───────────────────────────────────────────────────────────────────
    def models(self):
        """当前凭证能用的模型 id 列表(顺带验证凭证是否有效)。"""
        req = urllib.request.Request(self.base_url + "/v1/models")
        req.add_header("Authorization", "Bearer " + self._token())
        req.add_header("x-source", self.source)
        with urllib.request.urlopen(req, timeout=60) as r:
            return [m["id"] for m in json.load(r).get("data", [])]


def _app_sk(app):
    """读应用 SK: 先看环境变量 LLMGW_APP_SK, 再读 APP_SK_DIR/<app>.env。SK 不进代码 / 仓库 / 日志。"""
    sk = os.environ.get("LLMGW_APP_SK")
    if not sk:
        path = os.path.join(APP_SK_DIR, app + ".env")
        try:
            for line in open(path):
                if line.strip().startswith("LLMGW_APP_SK="):
                    sk = line.split("=", 1)[1].strip().strip("'\"")
        except FileNotFoundError:
            pass
        if not sk:
            raise LlmGatewayError("应用 %s 没有 SK: 请在 LLM Gateway 应用页「SK 管理」复制 SK, 写入 %s "
                                  "(一行 LLMGW_APP_SK=sk-..., chmod 600), 见 SKILL.md §8" % (app, path))
    return sk


def _image_url(p):
    """本地图片转 data URL; 已经是 data: / http(s): 的原样返回(远端 URL 网关大概率下不下来)。"""
    if p.startswith(("data:", "http://", "https://")):
        return p
    mt = mimetypes.guess_type(p)[0] or "image/jpeg"
    with open(p, "rb") as f:
        return "data:%s;base64,%s" % (mt, base64.b64encode(f.read()).decode())
