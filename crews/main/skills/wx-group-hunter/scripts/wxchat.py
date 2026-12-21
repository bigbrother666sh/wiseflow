#!/usr/bin/env python3
"""wx-group-hunter — 读取微信会话与实时消息的只读 CLI.

只使用微信模块的 /status /sessions /contacts /ws 四个接口.
刻意不使用 /messages/new: 该接口会推进全局高水位线, 调用后会抢走
主消息循环的消息, 导致 /ws 的其他消费者(适配器/采集)丢消息.

依赖: 项目自管 Python 与统一安装的 websocket-client.

配置 (按优先级):
  WECHAT_LINUX_CONTAINER_* 与 wx-mp-hunter 共用；未显式配置时发现本机容器。
"""

import argparse
import json
import re
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import websocket

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))
from wechat_container import (
    DEFAULT_URL, WeChatConfigError as ApiError, WeChatContainerRuntime,
)
MAX_SECONDS = 600
DEFAULT_SECONDS = 30


# ---------------------------------------------------------------- 配置

def load_config(*, require_token=True):
    return WeChatContainerRuntime().api_config(require_token=require_token)


# ---------------------------------------------------------------- HTTP

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_json(url, token, path):
    req = urllib.request.Request(url + path)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ApiError("401 鉴权失败: WECHAT_LINUX_CONTAINER_TOKEN 与 config.toml 的 [api] token 不一致")
        if e.code == 503:
            raise ApiError("503 服务不可用 (数据库未就绪或 actor 已停止), 请先运行 status")
        raise ApiError("微信模块返回 HTTP %d" % e.code) from None
    except (urllib.error.URLError, OSError):
        raise ApiError("无法连接微信模块，请检查 WECHAT_LINUX_CONTAINER_BASE_URL 与服务状态") from None
    except (ValueError, UnicodeError):
        raise ApiError("微信模块响应不是有效的 JSON") from None


# ---------------------------------------------------------------- WebSocket

class WsClient:
    """Use the shared websocket-client dependency for framing and handshakes."""

    def __init__(self, url, token):
        parsed = urllib.parse.urlsplit(url)
        self.url = urllib.parse.urlunsplit((
            "wss" if parsed.scheme == "https" else "ws",
            parsed.netloc, parsed.path.rstrip("/") + "/ws", "", ""))
        self.token = token
        self.sock = None

    def connect(self):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        try:
            self.sock = websocket.create_connection(
                self.url, header=headers, timeout=10,
                enable_multithread=False, redirect_limit=0)
        except websocket.WebSocketBadStatusException as exc:
            if exc.status_code == 401:
                raise ApiError("401 鉴权失败: WECHAT_LINUX_CONTAINER_TOKEN 与服务端 [api] token 不一致") from None
            raise ApiError("WebSocket 握手失败，请检查微信模块服务") from None
        except (OSError, ValueError, websocket.WebSocketException):
            raise ApiError("WebSocket 连接失败，请检查微信模块地址与服务") from None

    def recv_text(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.sock.settimeout(remaining)
            try:
                opcode, payload = self.sock.recv_data(control_frame=True)
            except websocket.WebSocketTimeoutException:
                return None
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                raise ApiError("微信模块提前关闭监听连接；本次采集可能不完整")
            if opcode == websocket.ABNF.OPCODE_TEXT:
                return payload.decode("utf-8") if isinstance(payload, bytes) else payload
            # Ping/pong and binary frames are not chat messages. Recheck the deadline.

    def close(self):
        if self.sock:
            try:
                self.sock.close(timeout=0)
            except (OSError, websocket.WebSocketException):
                pass


# ---------------------------------------------------------------- 数据整理

SYSTEM_IDS = {"brandsessionholder", "weixin", "filehelper", "fmessage", "medianote", "floatbottle"}


def chat_kind(chat_id):
    """会话类型提示. 仅作提示用, 不要据此拒绝按名称查询."""
    if not chat_id:
        return "未知"
    if "@chatroom" in chat_id:
        return "群聊"
    if chat_id.startswith("gh_"):
        return "公众号"
    if chat_id in SYSTEM_IDS:
        return "系统"
    return "私聊"


def render_content(msg):
    """把 db_message 的 parsed/content 转成一行可读文本."""
    parsed = msg.get("parsed") or {}
    ptype, data = parsed.get("type"), parsed.get("data") or {}
    if ptype == "Text":
        return data.get("text") or msg.get("content") or ""
    if ptype == "Image":
        size = data.get("length")
        return "[图片 %dKB]" % (size // 1024) if size else "[图片]"
    if ptype == "Voice":
        ms = data.get("duration_ms") or 0
        return "[语音 %ds]" % (ms // 1000) if ms >= 1000 else "[语音]"
    if ptype == "Video":
        secs = (data.get("play_length") or 0)
        return "[视频 %d秒]" % secs if secs else "[视频]"
    if ptype == "Emoji":
        # 默认表情与自定义表情的区分规则尚未用原始数据确认, 统一显示为表情
        return "[表情]"
    if ptype == "App":
        # app_type 取值来自实测, 详见 references/message-types.md
        label = {3: "音乐", 5: "链接", 19: "聊天记录", 33: "小程序", 36: "小程序", 51: "视频号",
                 57: "引用", 62: "拍一拍", 2000: "转账", 2001: "红包"}.get(data.get("app_type") or 0, "链接")
        text = data.get("title") or data.get("desc") or ""
        if (data.get("app_type") or 0) == 57:
            text = "%s → %s" % (quoted_summary(msg.get("content") or ""), text)
        # 链接类卡片附上网址, 红包/转账/聊天记录的 url 没有阅读价值, 不附
        if data.get("url") and (data.get("app_type") or 0) not in (19, 57, 62, 2000, 2001):
            text = "%s %s" % (text, data["url"]) if text else data["url"]
        return "[%s] %s" % (label, text)
    if ptype == "File":
        text = data.get("title") or "未知文件"
        size = data.get("file_size")
        if size:
            text += " (%.0fKB)" % (size / 1024.0)
        return "[文件] %s" % text
    if ptype == "ContactCard":
        return "[名片] %s" % (data.get("nickname") or data.get("username") or "未知")
    if ptype == "Location":
        return "[位置] %s" % (data.get("poiname") or data.get("label") or "")
    if ptype == "System":
        return "[系统] %s" % (data.get("text") or msg.get("content") or "")
    return msg.get("content") or "[%s]" % (ptype or "未知")


def fmt_time(epoch):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(epoch)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def quoted_summary(raw):
    """引用消息的 <refermsg> 摘要: '发言人: 被引用内容' (只对实测过的文本/语音可靠)."""
    block = re.search(r"<refermsg>(.*?)</refermsg>", raw or "", re.S)
    if not block:
        return "未知消息"
    b = block.group(1)

    def tag(name):
        m = re.search(r"<%s>(.*?)</%s>" % (name, name), b, re.S)
        return (m.group(1).strip() if m else "")

    kind, body = tag("type"), tag("content")
    if kind == "1":
        quoted = body
    elif kind == "34":
        quoted = "[语音]"
    elif kind == "3":
        quoted = "[图片]"
    elif kind == "43":
        quoted = "[视频]"
    else:
        quoted = "[%s类消息]" % (kind or "未知")
    return "%s: %s" % (tag("displayname") or "某人", quoted or "[空]")


def one_line(text, limit=200):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + "…"


def name_matches(chat_id, display, query):
    q = query.strip().lower()
    if not q:
        return True
    return q in (display or "").lower() or q == (chat_id or "").lower()


# ---------------------------------------------------------------- 子命令

def cmd_status(args, url, token):
    d = http_json(url, token, "/status")
    lines = [
        "微信状态: %s" % d.get("status"),
        "数据库: %s | 联系人: %s | 监听窗口: %s | 版本: %s | 运行: %.1f 小时" % (
            "可用" if d.get("db_available") else "不可用", d.get("contacts"),
            d.get("listen_count"), d.get("version"), (d.get("uptime_secs") or 0) / 3600),
    ]
    if d.get("status") != "已登录":
        lines.append("提示: 微信未登录, 需先在 noVNC 里扫码登录后才有消息")
    if not d.get("db_available"):
        lines.append("提示: 数据库不可用, sessions/search/watch 都会失败")
    print("\n".join(lines))
    return 0 if d.get("status") == "已登录" and d.get("db_available") else 3


def cmd_sessions(args, url, token):
    data = http_json(url, token, "/sessions")
    rows = []
    for s in data:
        if args.filter and not name_matches(s.get("username"), s.get("display_name"), args.filter):
            continue
        if args.groups and "@chatroom" not in (s.get("username") or ""):
            continue
        rows.append(s)
    rows.sort(key=lambda s: s.get("last_timestamp") or 0, reverse=True)
    total = len(rows)
    rows = rows[: args.limit]
    if not rows:
        print("没有匹配的会话")
        return 0
    # 群聊的最后发言人只是微信号, 用联系人表换成昵称
    names = {}
    if any("@chatroom" in (s.get("username") or "") for s in rows):
        names = {c.get("username"): c.get("display_name") or c.get("nick_name")
                 for c in http_json(url, token, "/contacts").get("contacts", [])}
    print("共 %d 个会话%s, 显示最近 %d 个" % (total, ("(筛选: %s)" % args.filter) if args.filter else "", len(rows)))
    for s in rows:
        line = "%s | %s | %s | 未读 %s" % (
            one_line(s.get("display_name") or s.get("username"), 40),
            chat_kind(s.get("username")),
            fmt_time(s.get("last_timestamp")),
            s.get("unread_count", 0))
        sender = s.get("last_msg_sender") or ""
        if "@chatroom" in (s.get("username") or "") and sender:
            line += " | 最后发言: %s" % one_line(names.get(sender) or sender, 30)
        print(line + " | " + one_line(s.get("summary"), 60))
    return 0


def cmd_search(args, url, token):
    q = args.query.strip()
    found, seen = [], set()

    def add(source, chat_id, display, extra):
        if chat_id and chat_id not in seen:
            seen.add(chat_id)
            found.append((source, chat_id, display, extra))

    for s in http_json(url, token, "/sessions"):
        if name_matches(s.get("username"), s.get("display_name"), q):
            add("会话", s.get("username"), s.get("display_name"),
                "最新: %s (%s)" % (one_line(s.get("summary"), 40), fmt_time(s.get("last_timestamp"))))
    for c in http_json(url, token, "/contacts").get("contacts", []):
        if name_matches(c.get("username"), c.get("display_name") or c.get("nick_name"), q):
            add("联系人", c.get("username"), c.get("display_name") or c.get("nick_name"), "")
    if not found:
        print("没有找到名称包含「%s」的会话或联系人" % q)
        return 0
    print("找到 %d 个候选:" % len(found))
    for source, chat_id, display, extra in found[: args.limit]:
        print("%s | %s | %s | %s%s" % (
            source, one_line(display or chat_id, 40), chat_kind(chat_id), chat_id,
            (" | " + extra) if extra else ""))
    if len(found) == 1:
        print("唯一匹配, 可使用 wx-group-hunter watch --chat-id 指定: %s" % found[0][1])
    else:
        print("多个候选: 请向用户确认目标, 或在 watch 时用 --chat-id 指定 username")
    return 0


def cmd_watch(args, url, token):
    seconds = max(1, min(args.seconds, MAX_SECONDS))
    if not args.all and not args.chat and not args.chat_id:
        print("watch 需要 --chat <名称>、--chat-id <username> 或 --all", file=sys.stderr)
        return 2
    if args.chat_id:
        rule = lambda m: (m.get("chat") or "").lower() == args.chat_id.lower()
        target = args.chat_id
    elif args.all:
        rule = lambda m: True
        target = "全部会话"
    else:
        rule = lambda m: name_matches(m.get("chat"), m.get("chat_display"), args.chat)
        target = args.chat
    rule_all = rule
    rule = lambda m: rule_all(m) and (args.include_self or not m.get("is_self"))

    ws = WsClient(url, token)
    ws.connect()
    if not args.json:
        print("监听「%s」 %d 秒 (实时新消息, 不含历史)…" % (target, seconds))
        sys.stdout.flush()

    msgs, deadline = [], time.monotonic() + seconds
    failed = False
    try:
        while time.monotonic() < deadline:
            text = ws.recv_text(deadline)
            if text is None:
                break
            try:
                m = json.loads(text)
            except ValueError:
                continue
            if not isinstance(m, dict) or m.get("type") != "db_message" or not rule(m):
                continue
            msgs.append(m)
            if args.limit and len(msgs) >= args.limit:
                break
    except (ApiError, OSError, UnicodeError, websocket.WebSocketException):
        failed = True
        print("监听连接中断；已收到的消息仅为部分结果，不能据此认定没有新消息", file=sys.stderr)
    finally:
        ws.close()

    if args.json:
        print(json.dumps(msgs, ensure_ascii=False, indent=1))
        return 3 if failed else 0
    if not msgs:
        if failed:
            return 3
        print("结束: 这段时间内没有新消息 (只能实时监听, 无法读取历史记录)")
        return 0
    print("共 %d 条消息:" % len(msgs))
    for m in msgs:
        speaker = m.get("talker_display") or m.get("talker") or "?"
        if m.get("is_self"):
            speaker = "[自己] " + speaker
        where = m.get("chat_display") or m.get("chat") or ""
        line = "[%s] %s | %s: %s" % (fmt_time(m.get("create_time")), where, speaker,
                                     one_line(render_content(m), args.width))
        if m.get("is_at_me"):
            line += "  ← @了我"
        print(line)
    return 3 if failed else 0


# ---------------------------------------------------------------- 入口

def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("必须大于 0")
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("不能小于 0")
    return number


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("查询或监听目标不能为空")
    return value


def build_parser():
    p = argparse.ArgumentParser(prog="wx-group-hunter", description="读取微信会话与实时消息 (只读)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="服务/登录/数据库状态")

    s = sub.add_parser("sessions", help="列出会话及每个会话的最新一条消息")
    s.add_argument("--filter", default="", help="按名称关键字筛选")
    s.add_argument("--groups", action="store_true", help="只看群聊")
    s.add_argument("--limit", type=positive_int, default=30)

    s = sub.add_parser("search", help="按名称查找会话/联系人, 得到可用作监听目标的名称")
    s.add_argument("query", type=nonempty)
    s.add_argument("--limit", type=positive_int, default=20)

    w = sub.add_parser("watch", help="实时监听新消息并输出文字记录 (最长 %d 秒)" % MAX_SECONDS)
    g = w.add_mutually_exclusive_group(required=True)
    g.add_argument("--chat", type=nonempty, help="聊天显示名 (支持部分匹配)")
    g.add_argument("--chat-id", type=nonempty, help="会话 username (精确)")
    g.add_argument("--all", action="store_true", help="监听全部会话")
    w.add_argument("--seconds", type=positive_int, default=DEFAULT_SECONDS)
    w.add_argument("--limit", type=nonnegative_int, default=0, help="收到 N 条后提前结束 (0=不限制)")
    w.add_argument("--width", type=positive_int, default=200, help="每条消息最大字符数")
    w.add_argument("--include-self", action="store_true", help="包含自己在别的窗口发出的消息")
    w.add_argument("--json", action="store_true", help="输出原始 JSON")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    handler = {"status": cmd_status, "sessions": cmd_sessions, "search": cmd_search, "watch": cmd_watch}[args.cmd]
    try:
        url, token = load_config(require_token=args.cmd != "status")
        return handler(args, url, token)
    except ApiError as e:
        print("错误: %s" % e, file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
