"""仅面向本机的审阅界面。无静态文件服务、无写路由、无外部资源。"""
import difflib
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

from .models import KINDS, HubError, compact

_STYLE = """
body {max-width: 68rem; margin: 3rem auto; padding: 0 1.4rem; color: #173632;
      background: #f4f6f3; font: 16px/1.65 system-ui, sans-serif}
h1,h2,h3 {line-height: 1.3} h2 {margin-top: 2rem} a {color: #08685d}
form,aside,article {background: white; border: 1px solid #dfE6df; border-radius: .7rem;
                    padding: 1rem 1.3rem; margin: .9rem 0; overflow-wrap: anywhere}
form {display: flex; gap: .7rem; align-items: end; flex-wrap: wrap}
input,select,button {display:block; font: inherit; padding: .4rem; border: 1px solid #9ab4ae;
                     border-radius: .3rem; background: white}
button {background: #095d54; padding-inline: 1.4rem; color: white; cursor: pointer}
small,summary {color: #44665f} pre {white-space: pre-wrap; overflow-wrap: anywhere}
details pre {background: #edf4ef; padding: 1rem; border-left: .2rem solid #1a7c70}
"""


def _diff(old, new):
    def lines(item):
        return [item["title"], "tags: " + ", ".join(item["tags"]),
                "importance: " + str(item["importance"]), "expires_at: " + str(item["expires_at"]),
                "", *item["body"].split("\n")]
    return "\n".join(difflib.unified_diff(lines(old), lines(new), fromfile=f"v{old['vid']}",
                                          tofile=f"v{new['vid']}", lineterm=""))


def _render(hub, token, args):
    scope = args.get("scope", "")
    kind = args.get("kind", "")
    query = args.get("query", "")
    mid = args.get("mid", "")
    with hub.db.read() as conn:
        scopes = [r[0] for r in conn.execute("SELECT DISTINCT scope FROM memory ORDER BY scope")]
        conflicts = [dict(r) for r in conn.execute(
            "SELECT id,mid,reason,created_at FROM md_conflict WHERE resolved_at IS NULL ORDER BY id")]
        pending = [dict(r) for r in conn.execute("SELECT mid,vid FROM md_outbox ORDER BY vid")]
    if not scope:
        scope = scopes[0] if scopes else "global"

    def link(**values):
        return escape("/?" + urlencode(dict(token=token, **values)))

    def options(values, selected):
        return "".join(f'<option value="{escape(v)}"{" selected" if v == selected else ""}>'
                       f'{escape(v)}</option>' for v in values)

    page = [f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MemHub · 记忆审阅</title><style>{_STYLE}</style><body>
<h1>共享记忆 <small>只读审阅</small></h1>
<form action="/" method="get"><input type="hidden" name="token" value="{escape(token)}">
<label>作用域<input name="scope" list="scopes" value="{escape(scope)}"></label>
<datalist id="scopes">{options(scopes, scope)}</datalist>
<label>类型<select name="kind"><option value="">全部</option>{options(KINDS, kind)}</select></label>
<label>关键词<input name="query" maxlength="512" value="{escape(query)}"></label>
<button>检索</button></form>
<aside><details><summary>冲突 {len(conflicts)} · 待同步 {len(pending)}</summary>
<h3>md_conflict</h3><pre>{escape(compact(conflicts))}</pre>
<h3>md_outbox</h3><pre>{escape(compact(pending))}</pre></details></aside>"""]
    if mid:
        rows = hub.timeline(mid=mid, limit=1000)["items"]
        page.append(f'<h2>版本时间线</h2><a href="{link(scope=scope, kind=kind, query=query)}">返回检索</a>')
    else:
        rows = hub.recall(scope, query, kinds=[kind] if kind else None,
                          token_budget=65536, limit=50)["items"]
        page.append("<h2>当前记忆</h2>")
    for i, row in enumerate(rows):
        href = link(scope=scope, kind=kind, query=query, mid=row["mid"])
        context = [row["scope"], row["kind"], row["slot"] or "", *row["tags"],
                   row["created_at"], row.get("actor"), row.get("reason")]
        page.append(f'<article><small>{escape(" · ".join(v for v in context if v))}</small>'
                    f'<h3><a href="{href}">{escape(row["title"])}</a> · v{row["vid"]}</h3>'
                    f'<pre>{escape(row["body"])}</pre>')
        if mid and i + 1 < len(rows):
            page.append("<details open><summary>与上版差异</summary>"
                        f"<pre>{escape(_diff(rows[i + 1], row))}</pre></details>")
        page.append("</article>")
    if not rows:
        page.append("<p>没有匹配的记忆。</p>")
    page.append("</body></html>")
    return "".join(page).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # 默认请求日志会记录 URL 中的令牌。
        pass

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (self.headers.get_all("Host") != [host]
                or self.headers.get_all("Origin") not in (None, ["http://" + host])):
            self.send_error(403)
            return
        try:
            url = urlsplit(self.path)
            args = parse_qs(url.query, max_num_fields=12, keep_blank_values=True,
                            encoding="utf-8", errors="strict")
            if (url.scheme or url.netloc or url.path != "/" or url.fragment
                    or any(len(values) != 1 for values in args.values())):
                self.send_error(400)
                return
            token = args.get("token", [""])[0]
            if not secrets.compare_digest(token.encode(), self.server.token.encode()):
                self.send_error(403)
                return
            content = _render(self.server.hub, token, {k: v[0] for k, v in args.items()})
        except (ValueError, HubError):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)


def make_server(hub, port=0):
    if not 0 <= port <= 65535:
        raise HubError("INVALID_ARGUMENT", "端口须在 0..65535")
    if not hub.db.path.is_file():
        raise HubError("NOT_FOUND", "请先执行 init")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    httpd.hub = hub
    httpd.token = secrets.token_urlsafe(32)
    httpd.url = f"http://127.0.0.1:{httpd.server_port}/?token={httpd.token}"
    return httpd


def serve(hub, port):
    with make_server(hub, port) as httpd:
        print(httpd.url, flush=True)
        httpd.serve_forever()
