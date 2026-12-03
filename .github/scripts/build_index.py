# script version v2.58
# -*- coding: utf-8 -*-
"""Build the APT Packages index from debs/.
Shared by .github/workflows/release.yml (commits the result back to the repo)
and .github/workflows/deploy-pages.yml (deploys the freshly built site).
"""
import base64
import struct
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
CLEAN_NAME = re.compile(r'[（(]\s*免授权\s*[)）]')
BTN_TOKEN = re.compile(r'@@RCBTN\{.*?\}@@')


def strip_btn_tokens(s):
    """纯文本描述里不能出现 @@RCBTN{...}@@ 标记（列表页会原样显示）。
    摘要按 160 字截断时会把标记截成半截（没有结尾的 }@@），
    所以先删完整标记，再从残留的 @@RCBTN 处直接截断到行尾。"""
    t = BTN_TOKEN.sub('', str(s or '')).strip()
    cut = t.find('@@RCBTN')
    if cut >= 0:
        t = t[:cut].strip()
    return t
ICON_BASE = 'https://ynyy.xbcxbc.cn/icons/'
DEFAULT_ICON = 'https://ynyy.xbcxbc.cn/CydiaIcon.png'
META_FILE = ROOT / 'repo-meta.json'
SITE_BASE = ICON_BASE[:-len('/icons/')] if ICON_BASE.endswith('/icons/') else ICON_BASE

def load_meta():
    """完整读取管理台写入的元数据（plugins 覆盖 + 全局设置）。"""
    if not META_FILE.exists():
        return {}
    try:
        return json.loads(META_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}
def find_override(overrides, package):
    """精确匹配优先，再兼容 deb control 大小写差异。"""
    if package in overrides:
        return overrides[package]
    for key, value in overrides.items():
        if key.lower() == package.lower():
            return value
    return {}
def icon_version(path):
    """图标内容哈希：换图后 URL 变化，客户端不会拿旧缓存。"""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:8]
    except Exception:
        return '0'
def write_release():
    """重建 Release 的校验字段；头部（Origin/Label/Architectures 等）原样保留。"""
    release_file = ROOT / 'Release'
    header = []
    if release_file.is_file():
        for line in release_file.read_text(encoding='utf-8').splitlines():
            if line.rstrip() in ('MD5Sum:', 'SHA1:', 'SHA256:'):
                break
            header.append(line)
    def hash_section(title, algo):
        lines = [title + ':']
        for name in ('Packages', 'Packages.bz2', 'Packages.xz', 'Packages.zst'):
            f = ROOT / name
            if f.is_file():
                digest = hashlib.new(algo, f.read_bytes()).hexdigest()
                lines.append(' %s %d %s' % (digest, f.stat().st_size, name))
        return lines
    NL = chr(10)
    text = (NL.join(header).rstrip(NL) + NL + NL
            + NL.join(hash_section('MD5Sum', 'md5')) + NL + NL
            + NL.join(hash_section('SHA1', 'sha1')) + NL + NL
            + NL.join(hash_section('SHA256', 'sha256')) + NL)
    release_file.write_text(text, encoding='utf-8')


def image_size(path):
    """读取图片像素尺寸（PNG/GIF/JPEG），失败返回 None。
    DepictionImageView 必须给 width/height，所以这里从仓库里的实际文件读。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(26)
        if head[:8] == b'\x89PNG\r\n\x1a\n':
            return (int.from_bytes(head[16:20], 'big'),
                    int.from_bytes(head[20:24], 'big'))
        if head[:6] in (b'GIF87a', b'GIF89a'):
            return (int.from_bytes(head[6:8], 'little'),
                    int.from_bytes(head[8:10], 'little'))
        data = path.read_bytes()
    except Exception:
        return None
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    i = 2
    sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
           0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], 'big')
        if m in sof:
            h = int.from_bytes(data[i + 5:i + 7], 'big')
            w = int.from_bytes(data[i + 7:i + 9], 'big')
            return (w, h)
        i += 2 + seg
    return None


def sileo_text(s):
    """把 App 面板的纯文本行转成 Sileo DepictionMarkdownView 能等价显示的 Markdown。
    App 里一个回车就是换行；Markdown 里单换行会被合并成空格，所以行尾补两个空格
    （CommonMark 硬换行）。行首 '* ' 在 Markdown 里会变成无序列表符号，转义成字面星号。"""
    out = []
    for line in (s or '').split('\n'):
        line = line.rstrip()
        if line.startswith('* '):
            line = '\\* ' + line[2:]
        out.append(line + '  ' if line else '')
    return '\n'.join(out).rstrip()


def desc_views(md):
    """把含 ![alt](url) 的 Markdown 拆成 Sileo 视图列表：
    正文 -> DepictionMarkdownView；图片 -> 统一按 {370,456} 的卡片尺寸显示。
    单图用 DepictionImageView（同样 370×456），两张及以上用 DepictionScreenshotsView
    横向从左到右排列，不再上下堆叠。
    Sileo 的 DepictionMarkdownView 不渲染图片，也没有 DepictionScreenshotView 这个类。"""
    segs = re.split(r'(!\[[^\]]*\]\([^)]*\)|@@RCBTN\{.*?\}@@)', md or '')
    parts = []  # [(kind, value)]，kind = 'text' | 'img' | 'btn'
    for seg in segs:
        seg = seg.strip('\n').strip()
        if not seg:
            continue
        bm = re.match(r'@@RCBTN(\{.*\})@@$', seg, re.S)
        if bm:
            parts.append(('btn', bm.group(1)))
            continue
        m = re.match(r'!\[([^\]]*)\]\(([^)]+)\)', seg)
        if m:
            url = m.group(2).strip()
            if url:
                parts.append(('img', url))
        else:
            parts.append(('text', seg))
    imgs = [v for k, v in parts if k == 'img']

    # 与抖音Pro（com.hang.douyinclockdock）一致：不管 1 张还是多张，
    # 一律用 DepictionScreenshotsView + 固定竖屏尺寸 {160,315} + 圆角 8。
    IMG_W, IMG_H, IMG_R = 160, 315, 8
    carousel = {"class": "DepictionScreenshotsView",
                "itemCornerRadius": IMG_R,
                "itemSize": "{%d, %d}" % (IMG_W, IMG_H),
                "screenshots": [{"url": u, "accessibilityText": "Screenshot"}
                                for u in imgs]}

    views = []
    placed = False
    for kind, val in parts:
        if kind == 'text':
            views.append({"class": "DepictionMarkdownView",
                          "markdown": sileo_text(val), "useSpacing": True})
        elif kind == 'btn':
            try:
                sp = json.loads(val)
            except Exception:
                continue
            # 一律用 Sileo 原生按钮（DepictionButtonView + 内嵌 DepictionLabelView）。
            # PNG 方案文字发虚、每颗几百 KB、图一 404 整行消失；原生是矢量的，
            # 体积为 0、跟随系统主题，且与 App 面板用同一套字段。
            link = str(sp.get('url') or '').strip()
            txt = str(sp.get('text') or '按钮')
            bg = str(sp.get('color') or '#6366F1')
            tcolor = str(sp.get('textColor') or '')
            if not tcolor:
                try:
                    col = bg.lstrip('#')
                    r, g, b8 = (int(col[i:i+2], 16) for i in (0, 2, 4))
                    tcolor = '#000000' if (0.299*r + 0.587*g + 0.114*b8) > 158 else '#FFFFFF'
                except Exception:
                    tcolor = '#FFFFFF'
            try:
                fs = int(float(sp.get('fs') or 15))
            except Exception:
                fs = 15
            btn = {
                "class": "DepictionButtonView",
                "tintColor": bg,
                "yPadding": 8,
                "rcButton": val,
                "view": {"class": "DepictionLabelView", "text": txt,
                         "fontSize": max(12, min(20, fs)), "fontWeight": "medium",
                         "textColor": tcolor, "alignment": 1,
                         "useMargins": False, "usePadding": False},
            }
            if link:
                btn["action"] = link
                btn["openExternal"] = True
            views.append(btn)
            continue
        elif kind == 'img':
            if not placed:
                views.append(carousel)
                placed = True
    if not views:
        views.append({"class": "DepictionMarkdownView",
                      "markdown": sileo_text(md or ''), "useSpacing": True})
    # ---- 按钮行：一行只输出【一张整行 PNG】----
    # Sileo 的 DepictionStackView(landscape) 强制均分格子，一格一图表达不了自由间隙；
    # 逐格 PNG 只要有一张 404 整行就消失，原生 DepictionButtonView 带 view 还会被
    # 构造器丢弃（用户截图里「3 个按钮全没了 + 1 个被裁成半个」就是这两条）。
    # App 端为每个按钮行生成 rowimg，脚本端只声明这一张图 —— 两端必然同一份像素。
    ROW_W = 398.0
    avail = 398.0        # 整行画布宽，与 App rebuild() / rowFrames 完全一致

    def btn_spec(v):
        if not isinstance(v, dict) or not v.get('rcButton'):
            return None
        try:
            return json.loads(v['rcButton']) or {}
        except Exception:
            return None

    def btn_w(v):
        sp = btn_spec(v)
        if sp is None:
            return None
        try:
            return float(sp.get('w') or 402)
        except Exception:
            return None

    def is_native(sp):
        try:
            return bool(sp.get('textColor')) and float(sp.get('fs') or 16) <= 14                 and 24 <= float(sp.get('h') or 96) <= 30
        except Exception:
            return False

    def row_view_of(group):
        # 原生按钮：不再画整行 PNG，返回 None 让调用方用 StackView + 原生按钮
        return None
        specs = [btn_spec(v) for v in group]
        if any(sp is None for sp in specs):
            return None
        # 带链接优先：自建按钮只要填了链接，就必须走下面的「格图 + 点击层」。
        # 不能因为尺寸恰好落在 24~30 / 字号<=14 / 带 textColor 被 is_native 挡掉 ——
        # 那会让商店退回 Sileo 原生按钮，和 App 面板永远不一样。
        has_link = any(str(sp.get('url') or '').strip() for sp in specs)
        # 源原生按钮（碰一碰 3+2，无链接）不进整行图：保持 Sileo 原生 landscape
        if not has_link and any(is_native(sp) for sp in specs):
            return None
        # 路径由 App 随正文一起写进第一个 token，脚本读同一份 token。
        # 以前脚本自己按内容推导，本地 meta 与线上 meta 版本一差就找不到图，
        # 降级出的原生按钮 Sileo 又不渲染 —— 商店里整行按钮直接消失。
        parts = []
        for sp in specs:
            # cw 由 App 写 token 时改写，进 key 会导致路径每次重建都变 -> 图 404
            nums = [int(float(sp.get(k) or 0) * 100 + 0.5)
                    for k in ('w', 'h', 'r', 'fs', 'alpha', 'dx')]
            parts.append('|'.join([str(sp.get('text') or ''), str(sp.get('color') or ''),
                                   str(sp.get('textColor') or ''), str(sp.get('url') or ''),
                                   ','.join(str(n) for n in nums)]))
        key = '//'.join(parts)
        hh = 2166136261
        for b in key.encode('utf-8'):
            hh = ((hh ^ b) * 16777619) & 0xffffffff
        derived = 'depictions/img/rc-row-v2-%08x.png' % hh
        rel = str(specs[0].get('rowimg') or '') or derived
        try:
            row_h = max(20.0, max(float(s.get('h') or 40) for s in specs))
        except Exception:
            row_h = 40.0
        # ① 正常路径：整行一张图。声明宽高与 PNG 完全一致，Sileo 不会再裁字 / 缩放。
        #    rcRow 保存每个按钮的完整 spec，App 回拉时还原成可编辑、可拖动的按钮。
        # 图文件缺失时，用 token 里随正文提交的 PNG 数据自己还原一份。
        # 这样不论 App 有没有把图另传成功、什么时候传，详情页永远有图可显示。
        # 带链接的按钮行：一张整行图在 Sileo 里点不动，链接会失效。
        # 这类行跳过整行图，直接走下面的原生按钮（每颗 DepictionButtonView 自带
        # action），App 面板同样不贴整行图、改用原生绘制，两端显示一致。
        has_link = any(str(sp.get('url') or '').strip() for sp in specs)
        # 带链接的行：显示【每颗按钮自己的格子图】，外面套原生按钮只当点击层。
        # 这样商店画的是我们的像素（和 App 面板同一份 drawButton 输出），
        # 高度/圆角/颜色/行距不再由 Sileo 的按钮样式决定 —— 根治「两端不一样」。
        if has_link:
            cell_h = int(round(row_h))
            cells = []
            ok = True
            for sp in specs:
                irel = str(sp.get('img') or '')
                if not irel:
                    # 与 App / 部署补图同一算法：行内容 + 序号 + 格宽 + 行高
                    parts = []
                    for s2 in specs:
                        # 与 Swift 的 rowKey 逐字一致：只放影响像素的字段，cw 绝不进 key
                        nums = [int(float(s2.get(k) or 0) * 100 + 0.5)
                                for k in ('w', 'h', 'r', 'fs', 'alpha', 'dx')]
                        parts.append('|'.join([str(s2.get('text') or ''), str(s2.get('color') or ''),
                                               str(s2.get('textColor') or ''), str(s2.get('url') or ''),
                                               ','.join(str(n) for n in nums)]))
                    # 与 RCButtonRenderer.rowFrames / displaySpec 逐字一致：
                    # cellW = max(60, (398 - 16*(n-1)) / n)；链接/原生按钮行高固定 32。
                    n_cell = max(1, len(specs))
                    cell_w = max(60.0, (398.0 - 16.0 * (n_cell - 1)) / n_cell)
                    key = '//'.join(parts) + '|cell|%d|%d|%d' % (
                        specs.index(sp), int(round(cell_w)), 32)
                    hh2 = 2166136261
                    for b2 in key.encode('utf-8'):
                        hh2 = ((hh2 ^ b2) * 16777619) & 0xffffffff
                    irel = 'depictions/img/rc-cell-v3-%08x.png' % hh2
                raw = str(sp.get('imgdata') or '')
                p = ROOT / irel if irel else None
                if irel and not p.is_file() and raw:
                    try:
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_bytes(base64.b64decode(raw))
                    except Exception as exc:
                        print('cell image restore failed:', irel, exc)
                if not irel or not p.is_file():
                    ok = False
                    break
                # 声明尺寸必须等于 PNG 的真实像素/3，否则 Sileo 会按声明比例拉伸，
                # 图里的按钮就被拉高/压扁（上一版 32pt 的图按 48 声明，直接糊掉）。
                try:
                    raw_png = p.read_bytes()
                    wpx = struct.unpack('>I', raw_png[16:20])[0]
                    hpx = struct.unpack('>I', raw_png[20:24])[0]
                    w = max(20, int(round(wpx / 3.0)))
                    hh_pt = max(10, int(round(hpx / 3.0)))
                except Exception:
                    cw = float(sp.get('cw') or 0)
                    w = int(round(cw)) if cw > 0 else int(round(float(sp.get('w') or 112)))
                    hh_pt = cell_h
                inner = {"class": "DepictionImageView",
                         "URL": SITE_BASE + '/' + irel, "url": SITE_BASE + '/' + irel,
                         "width": w, "height": hh_pt,
                         "cornerRadius": 0, "alignment": 1}
                btn = {"class": "DepictionButtonView",
                       # 点击层底色用按钮自身的颜色：与图上的色块重合，肉眼看不到边缘
                       "tintColor": str(sp.get('color') or '#FFFFFF'),
                       "yPadding": 0,
                       "view": inner}
                link = str(sp.get('url') or '').strip()
                if link:
                    btn["action"] = link
                    btn["openExternal"] = True
                cells.append(btn)
            if ok and cells:
                if len(cells) == 1:
                    return cells[0]
                return {"class": "DepictionStackView", "orientation": "landscape",
                        "views": cells}
        path = ROOT / rel
        if rel and not has_link and not path.is_file():
            raw = str(specs[0].get('rowdata') or '')
            if raw:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(base64.b64decode(raw))
                except Exception as exc:
                    print('row image restore failed:', rel, exc)
        if rel and not has_link and path.is_file():
            url = SITE_BASE + '/' + rel
            return {"class": "DepictionImageView", "URL": url, "url": url,
                    "width": ROW_W, "height": row_h, "cornerRadius": 0, "alignment": 1,
                    "rcRow": [json.dumps(sp, ensure_ascii=False, separators=(',', ':'))
                              for sp in specs]}
        # ② 图还没上传（刚从源详情页拉回 / 历史 token）：降级成原生按钮，
        #    只用 text、不内嵌 view，至少按钮都在、文字完整，绝不会「一个都不显示」。
        # 降级保底：图还没上传时也要看得见按钮。Sileo 的 DepictionButtonView
        # 纯 text 会构造失败被丢弃（整行空白），必须用源详情页那种内嵌 LabelView。
        fallback = []
        for sp in specs:
            try:
                tc = str(sp.get('textColor') or '')
                if not tc:
                    col = str(sp.get('color') or '#6366F1').lstrip('#')
                    r, g, b8 = (int(col[i:i + 2], 16) for i in (0, 2, 4))
                    tc = '#000000' if (0.299 * r + 0.587 * g + 0.114 * b8) > 158 else '#FFFFFF'
            except Exception:
                tc = '#FFFFFF'
            b = {"class": "DepictionButtonView",
                 "tintColor": str(sp.get('color') or '#6366F1'),
                 "yPadding": 6,
                 "view": {"class": "DepictionLabelView",
                          "text": str(sp.get('text') or '按钮'),
                          "fontSize": 14, "fontWeight": "medium",
                          "textColor": tc, "alignment": 1,
                          "useMargins": False, "usePadding": False}}
            link = str(sp.get('url') or '').strip()
            if link:
                b["action"] = link
                b["openExternal"] = True
            fallback.append(b)
        if len(fallback) == 1:
            return fallback[0]
        return {"class": "DepictionStackView", "orientation": "landscape",
                "views": fallback}

    # 分组必须与 App 面板 rebuild() 逐字一致，否则 App 是 3+1、商店是 4：
    #   need = max(120, w) + 8(非首个)，avail = 394，宽按钮(>160)独占一行。
    merged = []
    k = 0
    while k < len(views):
        w0 = btn_w(views[k])
        if w0 is None:
            merged.append(views[k]); k += 1; continue
        if w0 > 160:
            rv = row_view_of([views[k]])
            merged.append(rv if rv is not None else views[k]); k += 1; continue
        group = []
        used = 0.0
        while k < len(views):
            w = btn_w(views[k])
            if w is None or w > 160:
                break
            need = max(72.0, float(w)) + (8.0 if group else 0.0)
            if group and used + need > avail:
                break
            group.append(views[k]); k += 1; used += need
        rv = row_view_of(group)
        merged.append(rv if rv is not None else {"class": "DepictionStackView",
                                                 "orientation": "landscape",
                                                 "views": group})
    views = merged

    # DepictionTabView 的内容从 y=40 起画，StackView 子视图紧挨排列，没有顶部内边距。
    # 统一按 App 面板 body.spacing = 12pt：页签与第一个块、块与块之间都是 12pt，
    # 只加一层不叠加，否则按钮会离页签太远。spacer 必须带 spacing，Sileo 才真正创建。
    spaced = []
    for v in views:
        spaced.append({"class": "DepictionSpacerView", "spacing": 12})
        spaced.append(v)
    return spaced


def control_field(text, key):
    """从 control 文本里取单字段（大小写不敏感）。"""
    m = re.search(r'^' + re.escape(key) + r':[ \t]*(.*)$', str(text or ''), re.I | re.M)
    return m.group(1).strip() if m else ''


def saved_control_for(overrides, rel_path, file_name):
    """App 上传 deb 时把整份 control 写进 repo-meta.plugins[路径键].deb_control。
    dpkg-scanpackages 解不开 control.tar.xz/zst 时直接用它补一个 stanza。"""
    plugins = overrides or {}
    candidates = [rel_path, file_name, rel_path.split('/')[-1]]
    for k in candidates:
        v = plugins.get(k)
        if isinstance(v, dict) and (v.get('deb_control') or v.get('control')):
            return v.get('deb_control') or v.get('control')
    low = {k.lower(): (k, v) for k, v in plugins.items()}
    for k in candidates:
        hit = low.get(k.lower())
        if hit and isinstance(hit[1], dict):
            raw = hit[1].get('deb_control') or hit[1].get('control')
            if raw:
                return raw
    for k, v in plugins.items():
        if not isinstance(v, dict):
            continue
        raw = v.get('deb_control') or v.get('control')
        if not raw:
            continue
        pkg = control_field(raw, 'Package')
        if pkg and (k.lower() == pkg.lower() or k.lower().endswith('/' + file_name.lower())):
            return raw
    return ''


def synthetic_stanza(raw_control, rel_path, deb_path):
    """从 App 保存的 control 造一个 dpkg-scanpackages 风格的 stanza。"""
    lines = [l.rstrip() for l in str(raw_control).replace('\r', '').split('\n') if l.strip()]
    file_name = deb_path.name
    parts = file_name[:-4].split('_') if file_name.lower().endswith('.deb') else [file_name]

    def put(key, val):
        if val in (None, ''):
            return
        val = str(val).strip()
        pat = re.compile(r'^' + re.escape(key) + r':[ \t]*.*$', re.I | re.M)
        repl = key + ': ' + val
        if pat.search('\n'.join(lines)):
            lines[:] = [pat.sub(repl, l, count=1) if pat.match(l) else l for l in lines]
        else:
            idx = next((i for i, l in enumerate(lines) if l.lower().startswith('package:')), -1)
            lines.insert(idx + 1, repl)

    put('Package', control_field(raw_control, 'Package') or parts[0])
    put('Version', control_field(raw_control, 'Version') or (parts[1] if len(parts) > 1 else '1.0'))
    arch = control_field(raw_control, 'Architecture')
    if not arch:
        arch = 'iphoneos-arm64e' if 'arm64e' in file_name.lower() else 'iphoneos-arm64'
    put('Architecture', arch)
    put('Name', control_field(raw_control, 'Name') or parts[0])
    put('Description', control_field(raw_control, 'Description') or parts[0])
    # 与 CF Worker 口径一致：control 里没 Section 就**不写**，绝不补 '未分类'。
    # Sileo 会把 '未分类' 当成一个真实分类，凭空多出一个「无分类」分组。
    lines += ['Filename: ' + rel_path,
              'Size: ' + str(deb_path.stat().st_size),
              'SHA256: ' + hashlib.sha256(deb_path.read_bytes()).hexdigest()]
    return '\n'.join(lines)


def main():
    meta = load_meta()
    overrides = meta.get('plugins', {}) or {}
    # 源图标内容哈希，用于单插件「使用源图标」和默认兜底图标的版本号
    source_icon_file = ROOT / 'CydiaIcon.png'
    source_v = icon_version(source_icon_file) if source_icon_file.is_file() else '0'
    # 固定 UTF-8 locale：runner 的 LANG=C 会让中文控制字段出现非 UTF-8 字节
    scan_env = dict(os.environ, LC_ALL='C.UTF-8', LANG='C.UTF-8')
    result = subprocess.run(
        ['dpkg-scanpackages', '-m', 'debs', '/dev/null'],
        cwd=ROOT, capture_output=True, check=False, env=scan_env,
        encoding='utf-8', errors='replace',
    )
    if result.returncode != 0:
        # 单个损坏的 deb 只会被跳过，不再导致整个部署失败
        print('dpkg-scanpackages reported issues (bad debs are skipped):')
        print(result.stderr.strip()[:2000])
    stanzas = [s for s in result.stdout.rstrip('\n').split('\n\n') if s.strip()]
    # dpkg-scanpackages 遇到 control.tar.xz/zst 会跳过整包：用 App 上传时存进
    # repo-meta.deb_control 的原文补回 stanza，文件名再怪也能按真实 Package 进索引。
    scanned = set()
    for stanza in stanzas:
        fm = re.search(r'^Filename:\s*(.+)$', stanza, re.M)
        if fm:
            scanned.add(fm.group(1).strip().lstrip('./'))
    deb_dir = ROOT / 'debs'
    if deb_dir.is_dir():
        for deb in sorted(deb_dir.glob('*.deb')):
            rel = 'debs/' + deb.name
            if rel in scanned:
                continue
            saved = saved_control_for(overrides, rel, deb.name)
            if not saved:
                continue
            stanzas.append(synthetic_stanza(saved, rel, deb))
            print('recovered from repo-meta.deb_control:', rel)
    updated = []
    for stanza in stanzas:
        lines = stanza.splitlines()
        # 去掉所有插件名称里残留的「（免授权）」标记
        lines = [
            'Name: ' + CLEAN_NAME.sub('', line[6:]).strip()
            if line.startswith('Name: ') else line
            for line in lines
        ]
        package = next(
            (line.split(':', 1)[1].strip() for line in lines
             if line.startswith('Package: ')),
            None,
        )
        filename = next(
            (line.split(':', 1)[1].strip().lstrip('./') for line in lines
             if line.startswith('Filename: ')),
            None,
        )
        if package:
            icon_path = ROOT / 'icons' / f'{package}.png'
            if not icon_path.is_file():
                # deb control 里的包名大小写可能与索引不一致
                matches = [p for p in (ROOT / 'icons').glob('*.png')
                           if p.stem.lower() == package.lower()]
                if matches:
                    icon_path = matches[0]
            if icon_path.is_file():
                lines = [line for line in lines if not line.startswith('Icon: ')]
                lines.append(f'Icon: {ICON_BASE}{icon_path.name}?v={icon_version(icon_path)}')
            elif not any(line.startswith('Icon: ') for line in lines):
                lines.append(f'Icon: {DEFAULT_ICON}?v={source_v}')
        if package == 'iya.banana.ios27animation':
            lines = [
                'Section: 公益插件' if line.startswith('Section: ') else line
                for line in lines
            ]
            lines = [
                'Description: 于你有源 / 已公益' if line.startswith('Description: ') else line
                for line in lines
            ]
            if not any(line.startswith('Section: ') for line in lines):
                lines.append('Section: 公益插件')
        # deb control 里没写 Section 时保持缺失（与 CF Worker 一致）。
        # 以前这里补 '未分类'，Sileo 会把它当真实分类显示成「无分类」分组；
        # 不写 Section 时 Sileo 归入默认分组，不产生多余标题。
        # 索引必须带 Architecture：管理台的架构兼容过滤（与 Sileo 同规则）依赖这个字段。
        # 与 CF reindex 对齐：不只看有没有，还要校验并修正错位值——源站 control 里常出现
        # Architecture 变成 "1.3.0"、Version 变成 "120Hz" 之类，Sileo 遇到不认识的架构
        # 会直接忽略整包（表现为「App 显示 47 个、商店只有 46 个」）。
        VALID_ARCH = {'iphoneos-arm', 'iphoneos-arm64', 'iphoneos-arm64e',
                      'darwin-arm64', 'all'}

        def norm_arch(raw, file_path):
            a = str(raw or '').strip()
            if a in VALID_ARCH:
                return a
            if a == 'arm64e':
                return 'iphoneos-arm64e'
            if a == 'arm64':
                return 'iphoneos-arm64'
            fn = str(file_path or '').split('/')[-1]
            if re.search(r'iphoneos-arm64e|(^|[_-])arm64e([_.\-]|$)', fn, re.I):
                return 'iphoneos-arm64e'
            return 'iphoneos-arm64'

        def norm_version(raw, file_path):
            v = str(raw or '').strip()
            if v and v[0].isdigit() and ' ' not in v:
                return v
            fn = str(file_path or '').split('/')[-1]
            parts = fn.replace('.deb', '').replace('.DEB', '').split('_')
            if len(parts) >= 2 and parts[1] and parts[1][0].isdigit():
                return parts[1]
            return v or '0.0'

        cur_arch = next((line.split(':', 1)[1].strip() for line in lines
                         if line.startswith('Architecture: ')), '')
        cur_ver = next((line.split(':', 1)[1].strip() for line in lines
                        if line.startswith('Version: ')), '')
        fixed_arch = norm_arch(cur_arch, filename)
        fixed_ver = norm_version(cur_ver, filename)
        if fixed_arch != cur_arch:
            lines = [line for line in lines if not line.startswith('Architecture: ')]
            lines.append('Architecture: ' + fixed_arch)
        if fixed_ver != cur_ver and cur_ver:
            lines = [line for line in lines if not line.startswith('Version: ')]
            lines.append('Version: ' + fixed_ver)
        # 管理台写入的显示名 / 描述 / 分类覆盖：
        # 路径键保存「同包名多变体」各自的设置，包名键是用户在管理台编辑后的最新意图。
        # 两者合并，同名字段由包名键覆盖——否则编辑分类/作者会被旧的路径键永久盖住。
        ov = {}
        if filename:
            ov = dict(find_override(overrides, filename) or {})
        name_ov = find_override(overrides, package) or {}
        if name_ov:
            ov.update(name_ov)
        if ov.get('name'):
            lines = [line for line in lines if not line.startswith('Name: ')]
            lines.append('Name: ' + str(ov['name']))
        if ov.get('description'):
            lines = [line for line in lines if not line.startswith('Description: ')]
            lines.append('Description: ' + strip_btn_tokens(ov['description']))
        if ov.get('author'):
            # 与 CF 一致：Author 和 Maintainer 都写，Sileo 详情页「维护者」才有值
            lines = [line for line in lines if not line.startswith('Author: ')]
            lines.append('Author: ' + str(ov['author']))
            lines = [line for line in lines if not line.startswith('Maintainer: ')]
            lines.append('Maintainer: ' + str(ov['author']))
        # 管理台里把插件移动到某个分类目录后，源索引的 Section 同步改成该分类。
        # 与 CF Worker 一致：section 缺省时退回 cats[0]，再缺省就保留 control 原值。
        cats_ov = ov.get('cats') or []
        if isinstance(cats_ov, str):
            try:
                cats_ov = json.loads(cats_ov.replace("'", '"'))
            except Exception:
                cats_ov = [cats_ov] if cats_ov.strip() else []
        sec_ov = ov.get('section') or (cats_ov[0] if cats_ov else '')
        if sec_ov:
            lines = [line for line in lines if not line.startswith('Section: ')]
            lines.append('Section: ' + str(sec_ov))

        # 兜底：早期版本把 @@RCBTN{...}@@ 按钮标记写进了纯文本摘要，索引里可能还残留一行。
        # 重建时统一清掉；清空后就是空描述，直接删掉该行，别让列表页显示一段 JSON。
        polished = []
        for line in lines:
            if line.startswith('Description: '):
                t = strip_btn_tokens(line[len('Description: '):])
                if not t:
                    continue
                line = 'Description: ' + t
            polished.append(line)
        lines = polished

        # 拉取时本地化的详情页（含截图）：Sileo 详情页直接显示截图
        # 本地详情页：不存在时自动生成（白菜背景头图 + 描述），任何方式进来的包全覆盖。
        # meta 里有 depiction（App 拉取的截图版）时使用已有文件，不覆盖。
        dep_name = package + '.json'
        dep_dir = ROOT / 'depictions'
        dep_dir.mkdir(exist_ok=True)
        dep_file = dep_dir / dep_name
        # App 改过的描述（富文本优先，其次普通描述）必须同步进详情页正文：
        # 列表页读 Packages 的 Description，详情页读这里的 markdown，是两份副本。
        rich = str(ov.get('rich_description') or '')
        plain = str(ov.get('description') or '')
        # 只有 App 里明确改过描述的包才同步详情页正文；
        # 否则 desc_line 会回退成索引里的一行摘要，把原有长介绍覆盖掉。
        override_desc = rich or plain
        if override_desc:
            override_desc = override_desc.replace('__RC_SITE__', SITE_BASE)
        desc_line = override_desc or next((l.split(':', 1)[1].strip() for l in lines
                                           if l.lower().startswith('description: ')), '')
        if dep_file.is_file():
            try:
                cur = json.loads(dep_file.read_text(encoding='utf-8'))
                changed = False
                for ti, tab in enumerate(cur.get('tabs', [])):
                    # 源详情页的页签名五花八门（详情/描述/插件简介…），
                    # 一律认「第一个页签 + 常见名」，否则用户的排序永远写不进去
                    if ti == 0 or tab.get('tabname') in ('详情', '描述', '插件简介'):
                        if tab['tabname'] != '插件简介':
                            tab['tabname'] = '插件简介'
                            changed = True
                        if override_desc:
                            new_views = desc_views(desc_line) + \
                                [{"class": "DepictionSpacerView", "spacing": 12},
                                 {"class": "DepictionSeparatorView"}]
                            if tab.get('views') != new_views:
                                tab['views'] = new_views
                                changed = True
                # 面板里增删/改名/改色后的页签结构：整份替换 tabs。
                # Sileo 的 DepictionTabControl 高亮色由根 tintColor 控制（全局），
                # 逐页签不同颜色原生不支持，这里取第一个自定义色作为整页高亮色。
                tabs_override = ov.get('panel_tabs') or []
                if isinstance(tabs_override, list) and tabs_override:
                    new_tabs = []
                    for j, t in enumerate(tabs_override):
                        title = str(t.get('title') or ('插件简介' if j == 0 else '第%d页' % (j + 1)))
                        content = str(t.get('content') or '').replace('__RC_SITE__', SITE_BASE).strip()
                        # 与 CF rebuild.js 一致：正文为空时不拿包名兜底（否则
                        # 「更新日志」这类空页签会显示一行包名）；只有第一个页签
                        # 完全没内容时才退回 description。
                        vs = []
                        if content:
                            vs = desc_views(content)
                        elif j == 0:
                            fb = str(ov.get('description') or '').strip()
                            if fb:
                                vs = desc_views(fb)
                        new_tabs.append({
                            "class": "DepictionStackView",
                            "tabname": title,
                            "views": vs + [
                                {"class": "DepictionSpacerView", "spacing": 12},
                                {"class": "DepictionSeparatorView"}]
                        })
                    if cur.get('tabs') != new_tabs:
                        cur['tabs'] = new_tabs
                        changed = True
                    # 页签高亮色由根 tintColor 全局控制（逐页签不同色做不到），
                    # 取 panel_tabs 里第一个非空 color（App 里改的页签色），没有才回退标准蓝。
                    tint = ''
                    for t in tabs_override:
                        c = str(t.get('color') or '').strip()
                        if re.fullmatch(r'#[0-9A-Fa-f]{6}', c):
                            tint = c
                            break
                    if not tint:
                        tint = '#27BEF5'
                    if cur.get('tintColor') != tint:
                        cur['tintColor'] = tint
                        changed = True
                if changed:
                    dep_file.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding='utf-8')
            except Exception:
                pass
        if not dep_file.is_file():
            bg = SITE_BASE + '/depiction-bg.jpg' if (ROOT / 'depiction-bg.jpg').is_file() \
                else ICON_BASE + 'CydiaIcon.png'
            auto = {
                "class": "DepictionTabView",
                "headerImage": bg,
                "minVersion": "0.3",
                "tabs": [{
                    "class": "DepictionStackView",
                    "tabname": "详情",
                    "views": desc_views(desc_line or package) + [
                        {"class": "DepictionSpacerView", "spacing": 12},
                        {"class": "DepictionSeparatorView"}
                    ]
                }, {
                    "class": "DepictionStackView",
                    "tabname": "更新日志",
                    "views": [
                        {"class": "DepictionMarkdownView", "markdown": "暂无更新日志",
                         "useSpacing": True},
                        {"class": "DepictionSpacerView", "spacing": 12},
                        {"class": "DepictionSeparatorView"}
                    ]
                }]
            }
            dep_file.write_text(json.dumps(auto, ensure_ascii=False, indent=2), encoding='utf-8')
        # 版本参数 = 内容哈希 + 全局修订号：修订号变了所有包的详情页地址都变，
        # Sileo 即使按 URL 缓存也必须重新拉取（一次性解决历史缓存残留）
        dep_url = SITE_BASE + '/depictions/' + dep_name + '?v=' + \
            hashlib.sha256(dep_file.read_bytes()).hexdigest()[:8] + 'r2'
        lines = [line for line in lines
                 if not line.lower().startswith(('sileodepiction: ', 'depiction: '))]
        lines.append('SileoDepiction: ' + dep_url)
        # 单插件「使用源图标」：只把这一个插件的 Icon 换成源图标
        if ov.get('icon'):
            icon_url = str(ov['icon'])
            if 'CydiaIcon.png' in icon_url:
                icon_url = f'{DEFAULT_ICON}?v={source_v}'
            lines = [line for line in lines if not line.startswith('Icon: ')]
            lines.append('Icon: ' + icon_url)
        updated.append('\n'.join(lines))
    if len(updated) < 5:
        # 重建结果异常（坏 deb 把扫描打挂/目录为空）：拒绝写空索引，
        # 保留上一版索引——否则整源插件名变包名、分组全乱
        print('ERROR: only %d packages parsed, refusing to overwrite the index' % len(updated))
        raise SystemExit(1)
    (ROOT / 'Packages').write_text('\n\n'.join(updated) + '\n\n', encoding='utf-8')
    # 主页由仓库直接维护，索引脚本不再改写其中的名称
    write_release()
    print(f'Indexed {len(updated)} packages')
if __name__ == '__main__':
    import sys
    if '--release-only' in sys.argv:
        write_release()
        print('Release hashes refreshed')
    else:
        main()