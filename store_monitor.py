#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Chrome Hearts 官网监控。

监控信号：
  1. 新商品   —— 出现没见过的商品 SKU
  2. 到货     —— 之前售罄的商品重新有货（RESTOCK）
  3. 新页面   —— 冒出新的分类/系列页
  4. banner   —— 首页主视觉换图（默认关闭，WATCH_BANNER=1 打开）

分类发现（三路合并，避免漏掉不在首页导航里的分类）：
  a) 首页导航
  b) /shop 页面（含 cgid=XXX 形式，转换成 /xxx 规范地址）
  c) 网站自己的 sitemap

商品链接兼容两种形状：
  /分类/名字/SKU.html   和   /名字/SKU.html

售罄判定：<a class="soldout" href=".../SKU.html">

遵守 robots.txt：不抓 /on/demandware.store/... 这类被禁止的地址，
改用其规范别名（cgid=SWEATPANTS -> /sweatpants）。

可靠性：
  - 抓取失败自动重试；分类页没抓到时沿用该分类商品上次的售罄状态，不误报到货
  - 推送失败的条目不记入状态，下次运行会重新推送
  - 分类页自动翻页（show more），不再只看每个分类的前 12 个商品
  - 状态文件原子写入，并保留 .bak 备份
  - 首页连续抓不到 BLIND_ALERT_AFTER 次会推一条"监控失明"提醒，恢复后再推一条
  - 首页抓不到 / 没抓到商品时退出码为 1

推送范围：推服装和饰品（含眼镜）。baccarat / scents / slippers 等其他分类静默记录，
不推送（MUTE_CATS 可改）。

推送内容：带价格和有货尺码；设置 PREF_SIZE（如 M）后，该尺码有货时链接会直接选好它。
同一件商品的多个尺码链接合并成一条推送。

交给 Muse（可选）：MUSE_CONF 指向一个本机 JSON 文件时启用，请 Muse 加购并填好地址，付款前
由用户在 Muse 里确认。文件只放本机，不要放进仓库；不存在就不启用。三种方式：
  {"muse_email": "...@muse.ai"}
      提醒里多一个"交给 Muse"按钮，点开是写好的邮件，用户自己点发送
  {"muse_email": "...", "shortcut": "MuseBuy"}
      同样是按钮，但运行 iPhone 上这个名字的快捷指令，把写好的话传给它（比邮件快）
  {"muse_email": "...", "smtp_user": "...@gmail.com", "smtp_pass": "应用专用密码"}
      推送之后自动发邮件，不用点

环境变量：NTFY_TOPIC / NTFY_SERVER / PROXY_URL / WATCH_BANNER / STATE_PATH / MUTE_CATS / PREF_SIZE / MUSE_CONF
用法：python store_monitor.py [run|quick|testpush|testmuse 商品链接]
  run    完整检查：所有分类，约 20 秒
  quick  快查：只看首页和首页菜单里会推送的分类，约 5 秒，适合每分钟一次。
         官网把空分类跳回首页，分类开张时菜单会多出链接，所以上新基本都能看到；
         菜单里没有的分类、下架和"失明"的判断仍由 run 负责，两者要搭配使用。
"""
import json
import os
import random
import re
import shutil
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

BASE = "https://www.chromehearts.com"
HOST = "www.chromehearts.com"

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/") or "https://ntfy.sh"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
WATCH_BANNER = os.environ.get("WATCH_BANNER", "").strip() == "1"
STATE_PATH = Path(os.environ.get("STATE_PATH", "state/store_seen.json"))
PREF_SIZE = os.environ.get("PREF_SIZE", "").strip().upper()
MUSE_CONF = os.environ.get("MUSE_CONF", "").strip()
MUSE_MAX_ITEMS = 5           # 一封邮件最多交给 Muse 几件

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15")

MAX_PUSH = 8
RELIST_AFTER = 3             # 商品连续这么多次运行不在官网上，就算下架；之后再出现按到货推送
RETRY_DELAYS = (2, 5)        # 直连失败后的重试间隔（秒），共 1+2 次尝试
RETRY_BUDGET = 150           # 本次运行超过这么多秒后不再重试，避免拖过下一个 5 分钟
HARD_DEADLINE = 240          # 超过这么多秒后不再发起新的抓取，保证一轮在 5 分钟内结束
REQUEST_TIMEOUT = 25         # 单次请求超时（秒）
QUICK_TIMEOUT = 10           # 快查时单次请求超时（秒）；失败不重试，等下一分钟
QUICK_DEADLINE = 40          # 快查超过这么多秒后不再发起新的抓取
QUICK_PAUSE = 1800           # 官网拒绝访问（403/429）后，快查停这么多秒
DETAIL_TIMEOUT = 10          # 推送前读商品页（价格/尺码）的超时；读不到就照常推，不耽误提醒
PUSH_RETRY_DELAYS = (2, 5, 10)
BLIND_ALERT_AFTER = 6        # 连续这么多次运行抓不到数据就推提醒（5 分钟一次 ≈ 30 分钟）

STATIC_SKIP = {
    "/", "/login", "/cart", "/checkout", "/contact", "/account", "/search",
    "/terms.html", "/privacy.html", "/disclosure.html",
    "/general.html", "/locations.html", "/magazine.html", "/shop",
}

RE_HREF = re.compile(r'href=["\']([^"\']+)["\']', re.I)
RE_IMG = re.compile(r'(?:src|data-src)=["\']([^"\']*demandware\.static[^"\']*)["\']', re.I)
RE_A_TAG = re.compile(r'<a\b[^>]*>', re.I)
RE_CGID = re.compile(r'cgid=([A-Za-z0-9_\-]+)', re.I)
RE_LOC = re.compile(r'<loc>\s*([^<\s]+)\s*</loc>', re.I)
# 商品：1~2 段目录 + SKU.html（SKU 至少 9 位、含数字）
RE_PRODUCT = re.compile(r'^/(?:[A-Za-z0-9\-]+/){1,2}([A-Za-z0-9]{9,})\.html$')
# 分类/页面：1~2 段、不带扩展名
RE_PAGE = re.compile(r'^/[a-z0-9\-]{2,}(?:/[a-z0-9\-]{2,})?$')
RE_CATEGORY = re.compile(r'^/[a-z0-9\-]{2,}$')
# "show more" 按钮里的下一页参数：...Search-UpdateGrid?cgid=xxx&start=12&sz=12
RE_NEXT = re.compile(r'Search-UpdateGrid\?[^"\']*?start=(\d+)(?:&amp;|&)sz=(\d+)', re.I)
MAX_PAGES = 10               # 单个分类最多翻几页，防止死循环
# 商品页上的颜色/尺码选项：class 里 selectable = 有货，unselectable = 没货
RE_SWATCH = re.compile(r'<span\b[^>]*data-attr-value="([^"]+)"[^>]*'
                       r'class="([^"]*\b(color|size)-value\b[^"]*)"[^>]*>([^<]*)', re.I)
RE_MASTER = re.compile(r'dwvar_([A-Za-z0-9]+)_size=', re.I)
RE_PRICE = re.compile(r'<span class="value" content="\$?([\d.,]+)"', re.I)

# 只关心服装和饰品：这些分类的上新/到货/新页面只记录、不推送。
# 其余（包括没见过的新分类）一律推送，避免漏掉新 drop。
# 可用环境变量 MUTE_CATS（逗号分隔）覆盖；设为空字符串表示全部都推。
MUTE_CATS = {c.strip().lower() for c in
             os.environ.get("MUTE_CATS", "baccarat,scents,slippers").split(",") if c.strip()}
MUTE_WORDS = ("PERFUME", "CANDLE", "INCENSE", "SOAP", "MATCHSTICK", "ASHTRAY", "DECANTER",
              "TUMBLER", "SHOT GLASS", "FLUTE", "MARTINI", "SLIPPER")

START = time.time()
FAILED = set()   # 本次运行中重试后仍然抓不到的路径（404 不算）
BLOCKED = set()  # 本次运行中被官网拒绝访问（403/429）的路径
QUICK = False    # 本次是不是快查


def is_muted(pr):
    """不关心的商品：所在分类在 MUTE_CATS 里，或名称含 MUTE_WORDS 里的词。"""
    if pr.get("cat") in MUTE_CATS:
        return True
    name = (pr.get("name") or "").upper()
    return any(w in name for w in MUTE_WORDS)


def link_muted(path):
    return path.strip("/").split("/")[0] in MUTE_CATS


def sku_from_path(p):
    m = RE_PRODUCT.match(p or "")
    if not m:
        return None
    sku = m.group(1)
    if not re.search(r'\d', sku):
        return None
    return sku


# ---------- 抓取 ----------

def _proxy_with_session(base, sessid):
    if not base:
        return base
    pr = urllib.parse.urlsplit(base)
    user = (pr.username or "").split(";sessid.")[0]
    pwd = pr.password or ""
    host = pr.hostname or ""
    port = (":%d" % pr.port) if pr.port else ""
    return "%s://%s;sessid.%s:%s@%s%s" % (pr.scheme, user, sessid, pwd, host, port)


def _opener(proxy_url=""):
    ctx = ssl.create_default_context()
    handlers = [urllib.request.HTTPSHandler(context=ctx)]
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    return urllib.request.build_opener(*handlers)


def _get(url, opener, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with opener.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def fetch(path):
    url = BASE + path if path.startswith("/") else path
    err = None
    limit = QUICK_DEADLINE if QUICK else HARD_DEADLINE
    delays = () if QUICK else RETRY_DELAYS
    if time.time() - START > limit:
        print("[info] %s 超过本次运行时限(%d 秒)，放弃" % (path, limit), file=sys.stderr)
        FAILED.add(path)
        return None
    for i in range(len(delays) + 1):
        try:
            return _get(url, _opener(""), QUICK_TIMEOUT if QUICK else REQUEST_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429):
                BLOCKED.add(path)
            err = "HTTP %s" % e.code
        except Exception as e:
            err = str(e)
        if i < len(delays) and time.time() - START < RETRY_BUDGET:
            time.sleep(delays[i])
        else:
            break
    print("[info] %s 直连失败(%s)%s" % (path, err, "，改走代理" if PROXY_URL else ""),
          file=sys.stderr)
    if PROXY_URL:
        for _ in range(2):
            try:
                sessid = str(random.randint(10 ** 6, 10 ** 9))
                return _get(url, _opener(_proxy_with_session(PROXY_URL, sessid)))
            except Exception as e:
                print("[retry] %s 代理抓取失败: %s" % (path, e), file=sys.stderr)
                time.sleep(3)
    FAILED.add(path)
    return None


# ---------- 解析 ----------

def _norm_path(href):
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    if href.startswith("http"):
        pr = urllib.parse.urlsplit(href)
        if pr.netloc and pr.netloc.lower() != HOST:
            return None
        path = pr.path
    elif href.startswith("/"):
        path = urllib.parse.urlsplit(href).path
    else:
        return None
    path = re.sub(r"/+$", "", path) or "/"
    return path if path.startswith("/") else None


def internal_paths(html):
    out = set()
    for href in RE_HREF.findall(html or ""):
        p = _norm_path(href)
        if p:
            out.add(p)
    return out


def cgid_categories(html):
    """把 cgid=SWEATPANTS 这类转成规范地址 /sweatpants（避开 robots 禁止的原始链接）。"""
    out = set()
    for cg in RE_CGID.findall(html or ""):
        slug = cg.strip().lower().replace("_", "-")
        if slug:
            out.add("/" + slug)
    return out


def soldout_skus(html):
    out = set()
    for tag in RE_A_TAG.findall(html or ""):
        if not re.search(r'class=["\'][^"\']*\bsoldout\b', tag, re.I):
            continue
        m = re.search(r'href=["\']([^"\']+)["\']', tag, re.I)
        if not m:
            continue
        sku = sku_from_path(_norm_path(m.group(1)) or "")
        if sku:
            out.add(sku)
    return out


def products_from(paths):
    found = {}
    for p in paths:
        sku = sku_from_path(p)
        if not sku:
            continue
        parts = p.strip("/").split("/")
        found[sku] = {
            "cat": parts[0] if len(parts) > 2 else "shop",
            "name": parts[-2].replace("-", " ").upper(),
            "url": BASE + p,
        }
    return found


def sitemap_categories():
    """从网站自己的 sitemap 里取分类页。"""
    cats = set()
    idx = fetch("/sitemap_index.xml")
    maps = []
    if idx:
        maps = [u for u in RE_LOC.findall(idx) if u.lower().endswith(".xml")]
    if not maps:
        maps = [BASE + "/sitemap_0.xml"]
    for mu in maps[:5]:
        p = _norm_path(mu) or "/sitemap_0.xml"
        body = fetch(p)
        if not body:
            continue
        for loc in RE_LOC.findall(body):
            lp = _norm_path(loc)
            if lp and RE_CATEGORY.match(lp) and lp not in STATIC_SKIP:
                cats.add(lp)
        # sitemap 里有些分类只以 Search-Show?cgid=XXX 的形式出现（如 SWEATPANTS），
        # 转成规范地址 /xxx，这样没被首页链接的分类也会被检查
        cats |= cgid_categories(body)
    return cats


def images_from(html):
    return set(RE_IMG.findall(html or ""))


def fetch_category(cat):
    """抓取一个分类的所有分页，返回 html 列表；第一页打不开返回 None。

    分类页只带前 12 个商品，其余靠"show more"按钮加载。按钮指向的接口在
    /on/demandware.store/ 下（robots.txt 禁止），改用同样有效的规范地址
    /分类?start=N&sz=M 翻页。后续页抓失败时把该分类记为不完整（FAILED）。
    """
    first = fetch(cat)
    if first is None:
        return None
    pages = [first]
    seen = set()
    html = first
    while len(pages) < MAX_PAGES:
        m = RE_NEXT.search(html)
        if not m:
            break
        start, size = int(m.group(1)), int(m.group(2))
        if start in seen:
            break
        seen.add(start)
        time.sleep(1)
        html = fetch("%s?start=%d&sz=%d" % (cat, start, size))
        if html is None:
            FAILED.add(cat)
            break
        pages.append(html)
    return pages


# ---------- 推送内容 ----------

def same_item(sku, pr):
    """同一件商品的不同尺码/颜色链接归为一组（款号和尾号相同，中间是颜色尺码）。"""
    return (pr["cat"], pr["name"], sku[:6], sku[-3:])


def grouped(skus, products):
    groups = {}
    for sku in sorted(skus):
        groups.setdefault(same_item(sku, products[sku]), []).append(sku)
    return list(groups.values())


def preselected(link, size):
    """确认选码链接打得开、而且确实选中了该尺码（拼错时官网会报 500）。"""
    try:
        html = _get(link, _opener(""), DETAIL_TIMEOUT)
    except Exception as e:
        print("[info] 选码链接不可用(%s)，改用普通链接: %s" % (e, link), file=sys.stderr)
        return False
    return any(v == size and k.lower() == "size" and "selected" in c.split()
               for v, c, k, _ in RE_SWATCH.findall(html))


def describe(pr):
    """读一次商品页，返回 (推送里的说明文字, 点开的链接, 能不能交给 Muse 买)。

    读不到页面就只给名字和原链接，仍然交给 Muse（由它打开确认）。
    """
    name, url = pr["name"], pr["url"]
    try:
        html = _get(url, _opener(""), DETAIL_TIMEOUT)
    except Exception as e:
        print("[info] 商品页读取失败(%s)，推送不带尺码: %s" % (e, url), file=sys.stderr)
        return "%s\n%s" % (name, url), url, True

    m = RE_PRICE.search(html)
    lines = ["%s  $%s" % (name, re.sub(r"\.00$", "", m.group(1))) if m else name]
    sizes, colors = [], []
    for value, cls, kind, label in RE_SWATCH.findall(html):
        if "selectable" in cls.split():
            (sizes if kind.lower() == "size" else colors).append((value, label.strip() or value))
    has_sizes = any(k.lower() == "size" for _, _, k, _ in RE_SWATCH.findall(html))
    names = "、".join(label for _, label in sizes)
    pref = next((v for v, label in sizes if PREF_SIZE and label.upper() == PREF_SIZE), None)
    master = RE_MASTER.search(html)
    if pref and master:
        mid = master.group(1)
        link = "%s/%s.html?dwvar_%s_size=%s" % (url.rsplit("/", 1)[0], mid, mid, pref)
        if len(colors) == 1:
            link += "&dwvar_%s_color=%s" % (mid, colors[0][0])
        if preselected(link, pref):
            url = link
            lines.append("%s 码有货，点开已选好%s" % (PREF_SIZE, "，颜色要自己选" if len(colors) > 1 else ""))
        else:
            lines.append("%s 码有货，点开后自己选" % PREF_SIZE)
    elif sizes and PREF_SIZE and any(re.match(r"(XS|S|M|L|X+L)$", n.upper()) for _, n in sizes):
        lines.append("%s 码没货" % PREF_SIZE)
    if sizes:
        lines.append("有货尺码：%s" % names)
    elif has_sizes:
        lines.append("所有尺码暂时都没货")
    lines.append(url)
    # 想要的尺码有货，或者是没有尺码的商品（帽子、饰品等）才交给 Muse
    sold_out = re.search(r'class="add-to-cart[^"]*\bsold-out\b', html) is not None
    buy = not sold_out and (bool(pref) if has_sizes else m is not None)
    return "\n".join(lines), url, buy


# ---------- 状态 / 推送 ----------

def _bak_path():
    return STATE_PATH.with_name(STATE_PATH.name + ".bak")


def load_state():
    for p in (STATE_PATH, _bak_path()):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                print("[warn] 状态文件 %s 读取失败: %s" % (p, e), file=sys.stderr)
    return {}


def save_state(state):
    """原子写入：先写临时文件再替换；替换前把当前完好的状态备份成 .bak。"""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if STATE_PATH.exists():
        try:
            json.loads(STATE_PATH.read_text(encoding="utf-8"))
            shutil.copyfile(STATE_PATH, _bak_path())
        except Exception:
            pass
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def push(title, body, click=None, priority="high", tags="shopping_bags", actions=None):
    """推送成功返回 True；失败（重试后仍失败）返回 False。未配置 topic 视为无需推送。"""
    if not NTFY_TOPIC:
        print("[warn] 未设置 NTFY_TOPIC，跳过推送", file=sys.stderr)
        return True
    for i in range(len(PUSH_RETRY_DELAYS) + 1):
        req = urllib.request.Request("%s/%s" % (NTFY_SERVER, NTFY_TOPIC),
                                     data=body.encode("utf-8"), method="POST")
        req.add_header("Title", title)
        req.add_header("Priority", priority)
        req.add_header("Tags", tags)
        if click:
            req.add_header("Click", click)
        if actions:
            req.add_header("Actions", json.dumps(actions))
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
            print("[push] 已推送: %s" % title)
            return True
        except Exception as e:
            print("[error] 推送失败(第 %d 次): %s" % (i + 1, e), file=sys.stderr)
            if actions:
                actions = None      # 按钮不能耽误提醒：重试时去掉按钮
                continue
            if i < len(PUSH_RETRY_DELAYS):
                time.sleep(PUSH_RETRY_DELAYS[i])
    return False


# ---------- 交给 Muse ----------

def muse_conf():
    """读取本机的 Muse 设置；没配置或不完整返回 None。"""
    if not MUSE_CONF or not Path(MUSE_CONF).exists():
        return None
    try:
        conf = json.loads(Path(MUSE_CONF).read_text(encoding="utf-8-sig"))
        if conf.get("muse_email"):
            conf["auto"] = bool(conf.get("smtp_user") and conf.get("smtp_pass"))
            return conf
        print("[warn] Muse 设置不完整，跳过", file=sys.stderr)
    except Exception as e:
        print("[warn] Muse 设置读取失败(%s)，跳过" % type(e).__name__, file=sys.stderr)
    return None


def muse_button(urls):
    """提醒里的"交给 Muse"按钮：运行快捷指令，或打开一封写好的邮件。

    没配置、或已设成自动发送时返回 None。

    内容要短：整条通知太大时，手机推送服务可能不送达。
    """
    conf = muse_conf()
    if not conf or conf["auto"] or not urls:
        return None
    size = "%s 码" % PREF_SIZE if PREF_SIZE else "我平时穿的尺码"
    body = ("请帮我准备下单，每件 1 件，要 %s（没有尺码就不选）：\r\n%s\r\n"
            "用游客结账，不要登录。姓名、地址、电话、邮箱用你记住的，不要再问。付款前先问我。" % (size, "\r\n".join(urls)))
    q = urllib.parse.quote
    if conf.get("shortcut"):
        link = "shortcuts://run-shortcut?name=%s&input=text&text=%s" % (q(conf["shortcut"], safe=""), q(body, safe=""))
    else:
        link = "mailto:%s?subject=%s&body=%s" % (q(conf["muse_email"], safe="@"),
                                                 q("克罗心上新，请帮我下单"), q(body, safe=""))
    return [{"action": "view", "label": "交给 Muse", "url": link}]


def muse_mail(infos, test=False):
    size = "%s 码" % PREF_SIZE if PREF_SIZE else "我平时穿的尺码"
    items = "\n\n".join("%d) %s" % (i, t) for i, t in enumerate(infos, 1))
    head = "这是一次测试，走到付款那一步就停下，不要付款。\n\n" if test else ""
    return (("[测试] " if test else "") + "克罗心官网上新，请帮我准备下单",
            head + "请现在打开下面的链接，帮我准备下单，每件只要 1 件：\n\n" + items + "\n\n"
            "做法：\n"
            "- 尺码选 %s；商品没有尺码选项就不用选。有好几个颜色时先问我要哪个。\n"
            "- 加入购物袋，用 Checkout as Guest 结账，填我的收货地址。\n"
            "- 付款之前必须先问我，告诉我总价，我同意了才能付款。\n"
            "- 不止一件时，每件单独结账、单独问我。\n"
            "- 没货、遇到验证码或者卡住了，马上停下来告诉我。\n" % size)


def send_muse(conf, infos, test=False):
    """发邮件给 Muse，成功返回 True。日志里不打印邮箱和密码。"""
    subject, body = muse_mail(infos, test)
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = conf["smtp_user"], conf["muse_email"], subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid(domain="localhost")
    msg.set_content(body)
    for i in range(2):
        try:
            with smtplib.SMTP_SSL(conf.get("smtp_host", "smtp.gmail.com"), 465, timeout=15,
                                  context=ssl.create_default_context()) as s:
                s.login(conf["smtp_user"], conf["smtp_pass"])
                s.send_message(msg)
            print("[muse] 已交给 Muse：%d 件" % len(infos))
            return True
        except smtplib.SMTPAuthenticationError:
            print("[error] 邮箱登录失败：邮箱地址或应用专用密码不对", file=sys.stderr)
            return False
        except Exception as e:
            print("[error] 发给 Muse 失败(第 %d 次): %s" % (i + 1, type(e).__name__), file=sys.stderr)
            time.sleep(3)
    return False


def hand_to_muse(infos):
    """推送之后调用；失败只提醒用户自己买，不影响监控和状态。"""
    conf = muse_conf()
    if not conf or not conf["auto"] or not infos:
        return
    if not send_muse(conf, infos[:MUSE_MAX_ITEMS]):
        push("Chrome Hearts: Muse not reached",
             "这次没能交给 Muse，请点开刚才的上新提醒自己买。", tags="warning")


# ---------- 主流程 ----------

def pause_until(state):
    """快查暂停到什么时候。官网拒绝访问时先停一阵，免得被彻底拉黑；完整检查不受影响。"""
    if not BLOCKED:
        return state.get("pause_until", 0)
    print("[warn] 官网拒绝访问，快查暂停 %d 分钟" % (QUICK_PAUSE // 60), file=sys.stderr)
    return int(time.time()) + QUICK_PAUSE


def quick_failed(state):
    """快查没抓到：不计入"失明"次数（由完整检查负责），下一分钟再试。"""
    print("[quick] 没抓到数据，下次再试", file=sys.stderr)
    if BLOCKED:
        state["pause_until"] = pause_until(state)
        save_state(state)
    return 1


def blind(state, reason):
    """本次没抓到有效数据：累计连续失败次数，达到阈值推一次提醒。返回退出码 1。"""
    print("[error] %s，本次不更新状态" % reason, file=sys.stderr)
    streak = int(state.get("fail_streak", 0)) + 1
    state["fail_streak"] = streak
    state["pause_until"] = pause_until(state)
    if streak == BLIND_ALERT_AFTER:
        ok = push("Chrome Hearts monitor: blind",
                  "监控已连续 %d 次抓不到官网数据（%s），期间的上新/到货可能漏掉。"
                  % (streak, reason), priority="default", tags="warning")
        if not ok:
            state["fail_streak"] = streak - 1   # 提醒没发出去，下次再试
    save_state(state)
    return 1


def main():
    global QUICK
    if len(sys.argv) > 1 and sys.argv[1] == "testpush":
        ok = push("Chrome Hearts store monitor - test",
                  "测试成功！上新 / 到货都会这样推给你，点开直达商品页。",
                  click=BASE, priority="default")
        return 0 if ok else 1

    if len(sys.argv) > 2 and sys.argv[1] == "testmuse":
        conf = muse_conf()
        if not conf:
            print("[error] 还没有设置 Muse", file=sys.stderr)
            return 1
        path = _norm_path(sys.argv[2]) or ""
        item = products_from([path]).get(sku_from_path(path))
        if not item:
            print("[error] 不是官网商品链接", file=sys.stderr)
            return 1
        info, url, _ = describe(item)
        if conf["auto"]:
            return 0 if send_muse(conf, [info], test=True) else 1
        ok = NTFY_TOPIC and push("Chrome Hearts TEST: Muse button", "【测试，不是真的上新】\n" + info,
                                 click=url, actions=muse_button([url]))
        return 0 if ok else 1

    state = load_state()
    known_products = state.get("products") or state.get("skus") or {}
    known_links = set(state.get("links") or [])
    links_known = bool(state.get("links"))
    known_images = set(state.get("images") or [])
    prev_streak = int(state.get("fail_streak", 0))

    # 还没有基线时必须完整检查，否则没看到的商品之后会被当成上新
    QUICK = len(sys.argv) > 1 and sys.argv[1] == "quick" and bool(known_products) and links_known
    if QUICK and time.time() < state.get("pause_until", 0):
        print("[quick] 官网刚拒绝过访问，快查暂停中")
        return 0

    home = fetch("/")
    if home is None:
        return quick_failed(state) if QUICK else blind(state, "首页抓不到")

    # --- 分类发现：首页 + /shop + sitemap ---
    cats = {p for p in internal_paths(home) if RE_CATEGORY.match(p) and p not in STATIC_SKIP}
    cats |= cgid_categories(home)

    shop_pages = [] if QUICK else fetch_category("/shop") or []
    for shop in shop_pages:
        cats |= {p for p in internal_paths(shop) if RE_CATEGORY.match(p) and p not in STATIC_SKIP}
        cats |= cgid_categories(shop)

    if QUICK:
        cats = {c for c in cats if not link_muted(c)}
    else:
        cats |= sitemap_categories()
    cats = {c for c in cats if c not in STATIC_SKIP}
    print("[quick] 快查: %s" % ", ".join(sorted(cats)) if QUICK else
          "[info] 共发现 %d 个分类: %s" % (len(cats), ", ".join(sorted(cats))))

    htmls = [home] + shop_pages
    listed = set()              # 在分类页上看到的商品，只有它们的售罄标记可靠
    for cat in sorted(cats):
        pages = fetch_category(cat)
        if pages is None:
            print("[info] %s: 打不开，跳过" % cat)
            continue
        htmls.extend(pages)
        cp = set()
        sold = set()
        for h in pages:
            cp |= internal_paths(h)
            sold |= soldout_skus(h)
        listed |= set(products_from(cp))
        if not QUICK:
            print("[info] %s: 商品 %d 个，售罄 %d 个%s"
                  % (cat, len(products_from(cp)), len(sold),
                     "（共 %d 页）" % len(pages) if len(pages) > 1 else ""))
        time.sleep(1)

    all_paths = set()
    soldout_all = set()
    for h in htmls:
        all_paths |= internal_paths(h)
        soldout_all |= soldout_skus(h)

    # 售罄标记只在分类页上可靠；分类页没抓到时，沿用上次的状态，避免误报到货
    failed_pages = {p for p in FAILED if not p.startswith("/sitemap")}

    products = products_from(all_paths)
    for sku, pr in products.items():
        pr["sold_out"] = sku in soldout_all
        prev = known_products.get(sku)
        cat_failed = (("/" + pr["cat"]) in failed_pages or (pr["cat"] == "shop" and bool(failed_pages))
                      or (QUICK and sku not in listed))
        if prev and cat_failed and "sold_out" in prev:
            pr["sold_out"] = prev["sold_out"]

    page_paths = {p for p in all_paths
                  if RE_PAGE.match(p) and p not in STATIC_SKIP and "/on/" not in p}
    print("[info] 合计商品 %d 个（售罄 %d），页面 %d 个"
          % (len(products), len(soldout_all), len(page_paths)))
    if failed_pages:
        print("[info] 本次有 %d 个页面抓取失败，相关商品沿用上次售罄状态: %s"
              % (len(failed_pages), ", ".join(sorted(failed_pages))))

    if QUICK and failed_pages and not products:
        return quick_failed(state)
    if not products and not QUICK:
        return blind(state, "没抓到任何商品")

    # 数据恢复正常：之前发过"失明"提醒的话，告知一声
    if prev_streak >= BLIND_ALERT_AFTER and not QUICK:
        push("Chrome Hearts monitor: recovered",
             "监控已恢复正常（此前连续 %d 次抓不到数据）。" % prev_streak,
             priority="default", tags="white_check_mark")

    images = images_from(home) if WATCH_BANNER else set()

    if not known_products and not links_known:
        save_state({"products": products, "links": sorted(page_paths),
                    "images": sorted(images), "updated": int(time.time()),
                    "fail_streak": 0})
        print("[seed] 已记录 %d 个商品，首次不推送。" % len(products))
        return 0

    new_skus = [k for k in products if k not in known_products]

    restocked = []
    for sku, pr in products.items():
        prev = known_products.get(sku)
        if not prev or pr["sold_out"]:
            continue
        # 售罄 -> 有货，或者下架过一段时间后又重新上架
        if prev.get("sold_out") is True or prev.get("miss", 0) >= RELIST_AFTER:
            restocked.append(sku)

    if links_known:
        new_links = [p for p in page_paths if p not in known_links]
    else:
        new_links = []

    # 不关心的分类（香水、杯具、拖鞋等）只记录、不推送
    for sku in new_skus + restocked:
        if is_muted(products[sku]):
            print("[mute] %s %s（不推送）" % (sku, products[sku]["name"]))
    new_skus = [s for s in new_skus if not is_muted(products[s])]
    restocked = [s for s in restocked if not is_muted(products[s])]
    for pp in new_links:
        if link_muted(pp):
            print("[mute] 新页面 %s（不推送）" % pp)
    new_links = [p for p in new_links if not link_muted(p)]

    new_images = []
    if WATCH_BANNER and known_images:
        new_images = [i for i in images if i not in known_images]

    new_groups, restock_groups = grouped(new_skus, products), grouped(restocked, products)
    total = len(new_groups) + len(restock_groups) + len(new_links)

    # 没推送成功的条目不记入状态，下次运行会再推一次
    unsent_new, unsent_restock, unsent_links = set(), set(), set()
    for_muse = []

    if total == 0:
        print("[ok] 没有变化（已知商品 %d 个，其中售罄 %d）"
              % (len(known_products), len(soldout_all)))
    elif total > MAX_PUSH:
        print("[WARN] 一次出现 %d 处变化，合并成一条推送" % total)
        urls, began = [], time.time()
        if muse_conf():
            for skus in new_groups + restock_groups:
                if len(urls) >= MUSE_MAX_ITEMS or time.time() - began > 15:
                    break
                info, url, buy = describe(products[skus[0]])
                if buy:
                    for_muse.append(info)
                    urls.append(url)
        if not push("Chrome Hearts: %d changes" % total,
                    "官网出现 %d 处变化（新品 %d、到货 %d、新页面 %d）：\n%s"
                    % (total, len(new_groups), len(restock_groups), len(new_links), BASE),
                    click=BASE, actions=muse_button(urls)):
            unsent_new, unsent_restock, unsent_links = set(new_skus), set(restocked), set(new_links)
            for_muse = []
    else:
        for skus in new_groups:
            pr = products[skus[0]]
            tag = "（已售罄）" if all(products[k]["sold_out"] for k in skus) else ""
            for sku in skus:
                print("[NEW-PRODUCT] %s %s %s" % (sku, pr["name"], products[sku]["url"]))
            info, url, buy = describe(pr)
            if not push("Chrome Hearts NEW: %s" % pr["cat"],
                        "上新了！%s\n%s" % (tag, info), click=url,
                        actions=muse_button([url]) if buy else None):
                unsent_new.update(skus)
            elif buy:
                for_muse.append(info)
        for skus in restock_groups:
            pr = products[skus[0]]
            for sku in skus:
                print("[RESTOCK] %s %s %s" % (sku, pr["name"], products[sku]["url"]))
            why = ("之前售罄的这件重新有货" if any(known_products[k].get("sold_out") for k in skus)
                   else "下架过的这件重新上架")
            info, url, buy = describe(pr)
            if not push("Chrome Hearts RESTOCK: %s" % pr["cat"],
                        "到货了！%s：\n%s" % (why, info), click=url, tags="rotating_light",
                        actions=muse_button([url]) if buy else None):
                unsent_restock.update(skus)
            elif buy:
                for_muse.append(info)
        for pp in sorted(new_links):
            print("[NEW-PAGE] %s" % pp)
            if not push("Chrome Hearts NEW PAGE",
                        "官网出现新页面（可能是新系列/新 drop）：\n%s%s" % (BASE, pp),
                        click=BASE + pp):
                unsent_links.add(pp)

    if unsent_new or unsent_restock or unsent_links:
        print("[warn] 有 %d 条推送失败，不记入状态，下次运行重试"
              % (len(unsent_new) + len(unsent_restock) + len(unsent_links)), file=sys.stderr)

    if new_images:
        push("Chrome Hearts homepage changed",
             "官网首页主视觉换了：\n%s" % BASE, click=BASE, priority="default")

    to_save = dict(products)
    for sku in unsent_new:
        to_save.pop(sku, None)
    for sku in unsent_restock:
        to_save[sku] = known_products[sku]      # 保持原状态，下次仍判定为到货
    # 累计已知商品连续多少次不在官网上；有页面没抓到、或只是快查时不算，避免误判下架
    if not FAILED and not QUICK:
        for sku, pr in known_products.items():
            if sku not in products:
                pr["miss"] = min(pr.get("miss", 0) + 1, RELIST_AFTER)
    known_products.update(to_save)
    save_state({"products": known_products,
                "links": sorted((known_links | page_paths) - unsent_links),
                "images": sorted(set(known_images) | images),
                "updated": int(time.time()),
                "pause_until": pause_until(state),
                "fail_streak": prev_streak if QUICK else 0})
    hand_to_muse(for_muse)      # 状态已存好，发邮件再慢或失败也不会重复推送
    return 0


if __name__ == "__main__":
    rc = main() or 0
    print("[done] 用时 %.1f 秒，抓取失败页面 %d 个" % (time.time() - START, len(FAILED)))
    sys.exit(rc)
