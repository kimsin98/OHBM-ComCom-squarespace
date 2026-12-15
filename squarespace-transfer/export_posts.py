#!/usr/bin/env python
"""
Turn archived Weebly posts into ready-to-enter Squarespace posts.

For each post: post.json (title, URL, date, excerpt, images, and the editor steps
in order) and an images folder. The steps follow the repo README.
Needs: lxml, pillow
"""
import argparse
import hashlib
import html as htmllib
import json
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

from lxml import html
from PIL import Image

ARCHIVE = 'www.ohbmbrainmappingblog.com'
NEW_SITE = 'https://www.ohbm-com.com'

SKIP = {'script', 'style', 'noscript'}
HEADINGS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
INLINE = {'a', 'span', 'font', 'strong', 'b', 'em', 'i', 'u', 'sup', 'sub', 'br'}
CONTAINERS = {'div', 'p', 'table', 'tbody', 'thead', 'tr', 'td', 'th', 'section', 'label'}


def esc(s):
    return htmllib.escape(s, quote=False)


def attr(s):
    return htmllib.escape(s, quote=True)


def clean(s):
    s = re.sub('[​﻿]', '', s).replace(' ', ' ')
    return re.sub(r'\s+', ' ', s)


# Spellings that plain title case would get wrong.
NAMES = {'amanpreet': 'AmanPreet', 'dupre': 'DuPre', 'ohbm': 'OHBM', 'sig': 'SIG', 'ii': 'II',
         'loc': 'LOC', 'and': 'and', 'the': 'the', 'of': 'of', 'in': 'in', 'with': 'with', 'for': 'for',
         'guest': 'guest', 'author': 'author', 'post': 'post', 'by': 'by', 'blog': 'Blog', 'team': 'team',
         'members': 'members', 'to': 'to', 'on': 'on', 'behalf': 'behalf', 'a': 'a'}


# Byline corrections Sin approved on 14 Dec 2026, applied after the case conversion.
BYLINE_FIX = {
    'the-interplay-between-neuroscience-and-art': [('the Neuro Bureau', 'The Neuro Bureau'),
                                                   ('Co-Organizers', 'co-organizers')],
    'keep-calm-and-scan-on': [('in Consultation with', 'in consultation with')],
    'ohbm-blog-2019-roundup': [('(Lead Editor)', '(lead editor)')],
}
DEFAULT_LOGO = 'OHBM Logo 400x400.jpg'   # in the Squarespace image library, for posts with no image


def split_credit(line):
    """Split "BY JEAN CHEN For some time now..." into the credit and the rest of the paragraph.
    The credit is "by", then words in capitals or inside a link, then an optional "(...)".
    Returns (credit, rest) or None."""
    parts = re.split(r'(<[^>]+>)', line)
    pos, in_link, started, paren = 0, 0, False, False
    for part in parts:
        if part.startswith('<'):
            if re.match(r'<a\b', part):
                in_link += 1
            elif part.startswith('</a'):
                in_link -= 1
            pos += len(part)
            continue
        for m in re.finditer(r'\S+', part):
            w = re.sub(r'&\w+;', '', m[0])
            if not started:
                ok = bool(re.match(r'(guest|post|by:?)$', w, re.I))
                started = w.lower().rstrip(':') == 'by'
            elif paren:
                ok, paren = True, ')' not in w
            elif w.startswith('(') and not in_link:
                ok, paren = True, ')' not in w
            else:
                ok = in_link or not re.search('[a-z]', w)
            if not ok:
                credit, rest = line[:pos + m.start()].rstrip(), line[pos + m.start():]
                balanced = all(credit.count(f'<{t}') == credit.count(f'</{t}>') for t in ('a', 'strong', 'em'))
                return (credit, rest) if started and balanced and plain(rest) else None
        pos += len(part)
    return None


def tidy_name(s):
    """Only touch bylines that are all caps or all lower case after "by"."""
    rest = re.sub(r'^\s*(guest post )?by:?\s*', '', s, flags=re.I)
    words = re.findall(r"[^\W\d_]+", re.sub(r'\(.*', '', rest))
    shout = sum(w.isupper() and len(w) > 1 for w in words) >= max(1, len(words) * .6)
    quiet = words and all(w.islower() for w in words)
    if shout or quiet:
        rest = re.sub(r"[^\W\d_]+", lambda m: NAMES.get(m[0].lower(), m[0].capitalize()), rest)
    lead = 'Guest post by ' if re.match(r'\s*guest post', s, re.I) else 'By '
    return lead + rest[:1].upper() * (rest[:5].lower() != 'guest' and rest[:3].lower() != 'the') + \
        rest[(rest[:5].lower() != 'guest' and rest[:3].lower() != 'the'):]


def recase(line):
    return ''.join(x if x.startswith(('<', '&')) else
                   re.sub(r"[^\W\d_]+", lambda m: NAMES.get(m[0].lower(), m[0].capitalize()), x)
                   for x in re.split(r'(<[^>]+>|&\w+;)', line))


def style_of(el):
    out = {}
    for part in (el.get('style') or '').split(';'):
        if ':' in part:
            k, v = part.split(':', 1)
            out[k.strip().lower()] = v.strip().lower()
    return out


class Fmt:
    """Inline formatting that applies to a piece of text."""
    __slots__ = ('href', 'bold', 'italic', 'script', 'size')

    def __init__(self, href=None, bold=False, italic=False, script=None, size=None):
        self.href, self.bold, self.italic = href, bold, italic
        self.script, self.size = script, size

    def key(self):
        return self.href, self.bold, self.italic, self.script

    def child(self, el, fix_link):
        f = Fmt(self.href, self.bold, self.italic, self.script, self.size)
        t = el.tag
        if t == 'a' and el.get('href'):
            f.href = fix_link(el.get('href'))
        elif t in ('strong', 'b'):
            f.bold = True
        elif t in ('em', 'i'):
            f.italic = True
        elif t in ('sup', 'sub'):
            f.script = t
        elif t == 'font' and (el.get('size') or '').isdigit():
            f.size = int(el.get('size'))
        st = style_of(el)
        w = st.get('font-weight')
        if w in ('bold', 'bolder', '700', '800', '900', '600'):
            f.bold = True
        elif w in ('normal', '400') and t not in ('strong', 'b'):
            f.bold = False
        if st.get('font-style') == 'italic':
            f.italic = True
        elif st.get('font-style') == 'normal':
            f.italic = False
        return f


class Post:
    def __init__(self, repo, name):
        self.repo, self.name = repo, name
        self.warnings, self.images, self.blocks, self.missing = [], {}, [], []
        self.lines = []          # current paragraph: list of lines of (text, Fmt)
        page = repo / ARCHIVE / 'blog' / f'{name}.html'
        self.tree = html.parse(str(page), html.HTMLParser(encoding='utf-8'))
        folder = [p.parent for p in (repo / 'squarespace/blog').glob(f'*/*/{name}/metadata.json')]
        if len(folder) != 1:
            raise SystemExit(f'{name}: expected 1 metadata.json, found {len(folder)}')
        self.folder = folder[0]
        self.meta = json.loads((self.folder / 'metadata.json').read_text(encoding='utf-8'))
        self.byline = ''
        self.convert()

    def warn(self, msg):
        if msg not in self.warnings:
            self.warnings.append(msg)

    # ---------- links and images ----------
    def fix_link(self, href):
        href = href.strip()
        if re.search(r'editmysite\.com/editor', href):
            self.warn(f'dropped a link to the old Weebly editor (text kept): {href}')
            return None
        m = re.match(r'(?:https?://(?:www\.)?ohbmbrainmappingblog\.com)?/?(.*)$', href)
        internal = not re.match(r'[a-z][a-z0-9+.-]*:|//|#', href, re.I) or \
            re.match(r'https?://(www\.)?ohbmbrainmappingblog\.com', href)
        if not internal:
            return href
        path = re.sub(r'^(\.\./)+', '', m.group(1))
        target = path.split('#')[0].split('?')[0]
        slug = re.sub(r'\.html$', '', target.split('/')[-1])
        if target in ('', 'index.html', 'blog', 'blog.html'):
            return f'{NEW_SITE}/blog'
        if (self.repo / ARCHIVE / 'blog' / f'{slug}.html').exists():
            return f'{NEW_SITE}/blog/{slug}'
        self.warn(f'old-site link with no new address: {href}')
        return f'http://{ARCHIVE}/{path}'

    def image(self, src, alt='', layout=None, push=0):
        path = re.sub(r'^https?://(www\.)?ohbmbrainmappingblog\.com/', '../', unquote(src))
        if re.match(r'https?://', path):
            self.warn(f'image hosted elsewhere, left as a link: {src}')
            self.flush()
            self.blocks.append(('img', src, '', None, layout, push))
            return
        base = self.repo / ARCHIVE / re.sub(r'^/|^(\.\./)+', '', path)
        file = base if base.exists() else base.with_name(base.name.split('?')[0])
        if not file.exists():
            self.missing.append(file.relative_to(self.repo / ARCHIVE).as_posix())
            return
        with Image.open(file) as im:
            size, kind = im.size, im.format.lower()
        alt = '' if alt.strip().lower() == 'picture' else alt.strip()
        digest = hashlib.md5(file.read_bytes()).hexdigest()
        if digest not in self.images:
            n = len(self.images) + 1
            ext = {'jpeg': 'jpg'}.get(kind, kind)
            self.images[digest] = {'token': f'{{{{IMG_{n:02d}}}}}',
                                   'file': f'{self.name.strip("-")}-{n:02d}.{ext}',
                                   'width': size[0], 'height': size[1], 'source': file}
        self.flush()
        self.blocks.append(('img', self.images[digest]['token'], alt, size, layout, push))

    # ---------- text ----------
    def text(self, s, fmt):
        s = clean(s or '')
        if not s:
            return
        if not self.lines:
            self.lines = [[]]
        self.lines[-1].append((s, fmt))

    def br(self):
        if not self.lines:
            self.lines = [[]]
        self.lines.append([])

    @staticmethod
    def trim(line):
        """Merge neighbouring runs with equal formatting and strip the ends."""
        out = []
        for s, f in line:
            if out and out[-1][1].key() == f.key():
                out[-1] = (out[-1][0] + s, f)
            elif out and not s.strip():
                out[-1] = (out[-1][0] + s, out[-1][1])
            else:
                out.append((s, f))
        while out and not out[0][0].strip():
            out.pop(0)
        while out and not out[-1][0].strip():
            out.pop()
        if out:
            out[0] = (out[0][0].lstrip(), out[0][1])
            out[-1] = (out[-1][0].rstrip(), out[-1][1])
        return [(re.sub(' +', ' ', s), f) for s, f in out]

    @staticmethod
    def render(line, drop_bold=False):
        out = ''
        for s, f in line:
            lead, core, tail = re.match(r'(\s*)(.*?)(\s*)$', s, re.S).groups()
            if not core:
                out += s
                continue
            h = esc(core)
            if f.script:
                h = f'<{f.script}>{h}</{f.script}>'
            if f.italic:
                h = f'<em>{h}</em>'
            if f.bold and not drop_bold:
                h = f'<strong>{h}</strong>'
            if f.href:
                h = f'<a href="{attr(f.href)}">{h}</a>'
            out += lead + h + tail
        return re.sub(' +', ' ', out)

    @staticmethod
    def is_heading(line):
        txt = ''.join(s for s, _ in line).strip()
        if not txt or len(txt) > 160 or txt[-1] in '.?!,;':
            return False
        solid = [f for s, f in line if s.strip()]
        # bold+italic or labels such as "When:" stay ordinary text
        return txt[-1] != ':' and all((f.bold and not f.italic) or (f.size or 0) >= 5
                                      for f in solid)

    def flush(self):
        lines = [self.trim(x) for x in self.lines]
        self.lines = []
        group = []

        def end():
            if group:
                self.blocks.append(('p', '<br />'.join(self.render(x) for x in group)))
                group.clear()

        for line in lines:
            if not line:
                end()
            elif self.is_heading(line):
                end()
                self.blocks.append(('h4', self.render(line, drop_bold=True)))
            elif (not group and len(''.join(s for s, _ in line)) < 80
                  and all(f.italic for s, f in line if s.strip())
                  and not ''.join(s for s, _ in line).rstrip().endswith(('.', '?', '!'))):
                # italic run-in title on its own line
                self.blocks.append(('p', '<strong>' + self.render(line, True) + '</strong>'))
            else:
                group.append(line)
        end()

    # ---------- structure ----------
    def cell(self, el):
        """Contents of a table cell / list item / quote, as inline HTML."""
        saved, self.lines = self.lines, []
        self.walk_children(el, Fmt())
        lines = [self.trim(x) for x in self.lines]
        self.lines = saved
        while lines and not lines[0]:
            lines.pop(0)
        while lines and not lines[-1]:
            lines.pop()
        out = []
        for x in lines:
            if x or (out and out[-1]):
                out.append(self.render(x) if x else '')
        return '<br />'.join(out)

    def data_table(self, el):
        self.flush()
        cls = el.get('class') or ''
        rows = [[self.cell(c) for c in tr if c.tag in ('td', 'th')] for tr in el.iter('tr')]
        head = 'style-top' in cls or bool(el.xpath('.//thead'))
        side = 'style-side' in cls or (len(rows[0]) == 2 and all(r[0].endswith(':') for r in rows))
        out = ['<table style="width:100%">']
        for i, r in enumerate(rows):
            tds = []
            for j, c in enumerate(r):
                tag = 'th' if (head and i == 0) or (side and j == 0) else 'td'
                tds.append(f'<{tag}>{c}</{tag}>')
            row = '<tr>' + ''.join(tds) + '</tr>'
            if head and i == 0:
                out += ['<thead>', row, '</thead>', '<tbody>']
            else:
                if i == 0:
                    out.append('<tbody>')
                out.append(row)
        self.blocks.append(('table', ''.join(out + ['</tbody>', '</table>'])))

    def walk(self, el, fmt):
        tag = el.tag
        if tag == 'script':
            self.script(el)
        if not isinstance(tag, str) or tag in SKIP:
            return
        cls = el.get('class') or ''
        st = style_of(el)
        if tag == 'br':
            self.br()
        elif tag == 'img':
            side, push = None, 0
            for a in el.iterancestors():
                if a.tag == 'span' and style_of(a).get('float') in ('left', 'right'):
                    side = style_of(a)['float']
                    # Weebly's "imgPusher" spacer moves a floated picture down this many pixels.
                    prev = a.getprevious()
                    if prev is not None and 'imgPusher' in (prev.get('class') or ''):
                        m = re.match(r'(\d+)', style_of(prev).get('height', ''))
                        push = int(m[1]) if m else 0
                        if push > 20:
                            self.warn(f'a picture is pushed {push}px down in the original: '
                                      'check which text sits beside it')
                    break
            self.image(el.get('src') or '', el.get('alt') or '', side, push)
        elif tag == 'hr':
            self.flush()
            if 'styled-hr' in cls and st.get('visibility') != 'hidden':
                self.blocks.append(('hr',))
            elif st.get('clear') == 'both':
                self.blocks.append(('clear',))
        elif 'imageGallery' in cls:
            self.flush()
            links = el.xpath('.//a[img]')
            for a in links:
                self.image(a.get('href') or a.find('img').get('src'), layout='gallery')
            if len(links) != len(el.xpath('.//img')):
                self.warn('gallery holds images without a full-size link')
        elif 'wsite-caption' in cls or (tag == 'div' and st.get('font-size') == '90%'):
            cap = self.cell(el)
            if cap:
                self.flush()
                self.blocks.append(('caption', cap))
        elif tag == 'iframe':
            self.flush()
            src = el.get('src') or ''
            src = 'https:' + src if src.startswith('//') else src
            self.blocks.append(('embed', src))
            self.warn(f'embed: {src}')
        elif tag in ('ul', 'ol'):
            self.flush()
            items = [f'<li>{self.cell(li)}</li>' for li in el if li.tag == 'li']
            self.blocks.append(('list', f'<{tag}>' + ''.join(items) + f'</{tag}>'))
        elif tag == 'blockquote':
            self.flush()
            self.blocks.append(('quote', f'<blockquote><p>{self.cell(el)}</p></blockquote>'))
        elif tag in HEADINGS:
            self.flush()
            txt = re.sub('</?strong>', '', self.cell(el)).replace('<br />', ' ')
            if txt:
                self.blocks.append(('h4', txt))
        elif tag == 'table' and 'wsite-multicol-table' not in cls:
            self.data_table(el)
        elif tag == 'table':
            self.flush()
            cols = el.xpath('./tbody/tr/td|./tr/td')
            self.blocks.append(('cols',))
            for td in cols:
                self.blocks.append(('col', style_of(td).get('width', '50%')))
                self.walk_children(td, fmt)
                self.flush()
                self.blocks.append(('endcol',))
            self.blocks.append(('endcols',))
        elif tag in INLINE:
            self.walk_children(el, fmt.child(el, self.fix_link))
        elif tag in CONTAINERS:
            own = tag in ('div', 'p', 'td')
            in_cell = any(a.tag in ('li', 'blockquote') or
                          (a.tag in ('td', 'th') and 'multicol' not in (a.get('class') or ''))
                          for a in el.iterancestors())
            if own and not in_cell:
                self.flush()
            self.walk_children(el, fmt.child(el, self.fix_link))
            if own and not in_cell:
                self.flush()
        else:
            self.warn('DO BY HAND: contains an interactive form that cannot be converted')
            self.walk_children(el, fmt)

    def script(self, el):
        """Weebly slideshows become galleries; other outside scripts are reported."""
        src = el.get('src') or ''
        if src and not re.search('editmysite|weebly', src):
            self.warn(f'DO BY HAND: content loaded by an outside script was left out: {src}')
        for m in re.finditer(r'wSlideshow\.render\(.*?images:(\[.*?\])\s*\}\)', el.text or '', re.S):
            self.flush()
            slides = json.loads(m[1])
            for slide in slides:
                self.image('../uploads/' + slide['url'], layout='gallery')
            captions = [slide['caption'] for slide in slides if slide.get('caption')]
            self.warn(f'slideshow of {len(slides)} images (shown as a gallery)'
                      + (f'; captions to add by hand: {captions}' if captions else ''))

    def walk_children(self, el, fmt):
        self.text(el.text, fmt)
        for ch in el:
            self.walk(ch, fmt)
            self.text(ch.tail, fmt)

    def convert(self):
        blog = self.tree.find(".//div[@class='blog-content']")
        author = blog.find("./h2[@class='blog-author-title']")
        if author is not None:
            text = self.cell(author).replace('<br />', ' ').strip()
            plain = html.fromstring(f'<p>{text}</p>').text_content().strip()
            if plain and not re.match(r'(by|authors?)\b', plain, re.I):
                text, plain = 'By ' + text, 'By ' + plain
            self.byline = plain
            if plain:
                self.blocks.append(('author', text))
            sub = author.getnext()
            parent = author.getparent()
            parent.remove(author)
            if sub is not None and sub.tag == 'p':
                subtitle = self.cell(sub)
                if subtitle:
                    self.blocks.append(('subtitle', subtitle))
                parent.remove(sub)
        self.walk_children(blog, Fmt())
        self.flush()
        if not self.byline:
            self.find_byline()
        if not self.byline:
            self.warn('no byline found: set the excerpt by hand if there is an author')

    def find_byline(self):
        """Older posts open with "By NAME" as ordinary text: style it as the author line."""
        for i, b in enumerate(self.blocks[:3]):
            if b[0] not in ('p', 'h4'):
                continue
            lines = b[1].split('<br />')
            for j, line in enumerate(lines[:2]):
                plain = html.fromstring(f'<p>{line}</p>').text_content().strip()
                if not re.match(r'(guest post )?by\b', plain, re.I):
                    continue
                glued = ''
                if len(plain) > 250 or (len(plain) > 110 and re.search(r'[a-z]{3,}\. [A-Z]', plain)):
                    split = split_credit(line)
                    if not split:
                        self.warn('byline runs into the first paragraph: split it by hand')
                        return
                    line, glued = split
                    plain = html.fromstring(f'<p>{line}</p>').text_content().strip()
                    self.warn(f'check byline split: "{plain}" was taken from the start of the first paragraph')
                fixed = tidy_name(plain)
                if fixed != plain:
                    self.warn(f'byline capitalisation changed, please check: "{plain}" -> "{fixed}"')
                    line = esc(fixed) if '<a ' not in line else recase(line)
                for old, new in BYLINE_FIX.get(self.name, []):
                    fixed, line = fixed.replace(old, new), line.replace(old, new)
                line = re.sub('</?(strong|em)>', '', line)
                line = re.sub(r'^((?:<[^>]+>)*)by\b', r'\1By', line)
                new = [('author', line)]
                before, after = '<br />'.join(lines[:j]), '<br />'.join(([glued] if glued else []) + lines[j + 1:])
                if before.strip():
                    new.insert(0, (b[0], before))
                if after.strip():
                    new.append(('p', after))
                self.blocks[i:i + 1] = new
                self.byline = fixed
                return

    # ---------- output ----------
    def steps(self):
        """The post as editor steps, following the repo README: text in code blocks,
        pictures in Image blocks between them, side-by-side blocks where text sits
        next to a picture."""
        return build_steps(self.blocks)


TEXT = {'p': '<p>{}</p>', 'h4': '<h4>{}</h4>', 'author': '<p class="sqsrte-large">{}</p>',
        'subtitle': '<p class="sqsrte-text-color--accent">{}</p>',
        'list': '{}', 'quote': '{}', 'table': '{}'}
PAGE_WIDTH = 800     # rough width of the post column, to judge how much text fits beside a picture


def plain(markup):
    return html.fromstring(f'<div>{markup}</div>').text_content().strip() if markup else ''


def text_height(markup, width):
    """Rough height in pixels of a text block in a column `width` pixels wide."""
    return 45 + 26 * (len(plain(markup)) * 8 // width)


def build_steps(blocks):
    out, text = [], []

    def flush():
        if text:
            out.append({'type': 'code', 'html': '\n'.join(text)})
            text.clear()

    def picture(b, caption):
        return {'type': 'image', 'image': b[1], 'caption': caption, 'alt': b[2]}

    i = 0
    while i < len(blocks):
        b = blocks[i]
        kind = b[0]
        i += 1
        if kind in TEXT:
            text.append(TEXT[kind].format(b[1]))
        elif kind == 'img' and b[4] == 'gallery':
            run = [b[1]]
            while i < len(blocks) and blocks[i][0] == 'img' and blocks[i][4] == 'gallery':
                run.append(blocks[i][1])
                i += 1
            flush()
            out.append({'type': 'gallery', 'images': run} if len(run) > 1 else picture(b, ''))
        elif kind == 'img':
            flush()
            caption = ''
            if i < len(blocks) and blocks[i][0] == 'caption':
                caption = blocks[i][1]
                i += 1
            pic, beside = picture(b, caption), []
            if b[4] in ('left', 'right') and b[3]:
                width = min(b[3][0], PAGE_WIDTH * .45)
                # Text that Weebly showed above a pushed-down picture stays full width above it.
                push, above = b[5], 0
                while push and i < len(blocks) and blocks[i][0] in TEXT and blocks[i][0] != 'table':
                    h = text_height(blocks[i][1], PAGE_WIDTH)
                    if above + h / 2 > push:
                        break
                    text.append(TEXT[blocks[i][0]].format(blocks[i][1]))
                    above += h
                    i += 1
                flush()
                height = b[3][1] * width / b[3][0] + (30 if caption else 0)
                used = 0
                # Blocks can't wrap under a picture: keep beside it only what fits.
                while i < len(blocks) and blocks[i][0] in TEXT and blocks[i][0] != 'table' and used < height:
                    used += text_height(blocks[i][1], PAGE_WIDTH - width)
                    beside.append(TEXT[blocks[i][0]].format(blocks[i][1]))
                    i += 1
            if beside:
                share = max(15, round(100 * width / PAGE_WIDTH))
                cols = [{'width_percent': share, 'steps': [pic]},
                        {'width_percent': 100 - share, 'steps': [{'type': 'code', 'html': '\n'.join(beside)}]}]
                out.append({'type': 'side_by_side', 'columns': cols if b[4] == 'left' else cols[::-1]})
            else:
                out.append(pic)
        elif kind == 'caption':
            if not text and out and out[-1]['type'] == 'embed':
                out[-1]['caption'] = b[1]
            else:
                text.append(f'<p class="sqsrte-small">{b[1]}</p>')
        elif kind == 'embed':
            flush()
            m = re.search(r'youtube(?:-nocookie)?\.com/embed/([\w-]{6,})', b[1])
            out.append({'type': 'embed', 'url': f'https://www.youtube.com/watch?v={m[1]}' if m else b[1],
                        'caption': ''})
        elif kind == 'hr':
            flush()
            if out and out[-1]['type'] != 'line':
                out.append({'type': 'line'})
        elif kind == 'cols':
            flush()
            cols, depth, part, width = [], 1, None, None
            while depth:
                c = blocks[i]
                i += 1
                if c[0] == 'cols':
                    depth += 1
                elif c[0] == 'endcols':
                    depth -= 1
                    if not depth:
                        break
                if depth == 1 and c[0] == 'col':
                    part, width = [], c[1]
                elif depth == 1 and c[0] == 'endcol':
                    inner = build_steps(part)
                    if inner:
                        pct = float(width.rstrip('%')) if width.endswith('%') else 50
                        cols.append({'width_percent': round(pct), 'steps': inner})
                else:
                    part.append(c)
            if len(cols) == 1:
                out += cols[0]['steps']
            elif cols:
                out.append({'type': 'side_by_side', 'columns': cols})
    flush()
    return out


def export(post, out, shared):
    folder = out / post.name.strip('-')
    if folder.exists():
        shutil.rmtree(folder)
    (folder / 'images').mkdir(parents=True)
    images = list(post.images.values())
    for im in images:
        shutil.copy2(im['source'], folder / 'images' / im['file'])
    title = clean(post.meta['title']).strip()
    if title.isupper():
        post.warn('title is all caps')
    featured = next((im['file'] for im in images if min(im['width'], im['height']) >= 200),
                    images[0]['file'] if images else None)
    if post.missing:
        post.warn(f'{len(post.missing)} image(s) missing from the repo, see missing_images.txt')
    if not featured:
        post.warn(f'no image: featured image is "{DEFAULT_LOGO}" from the library')
    info = {
        'title': title,
        'url_slug': post.name,
        'date': post.meta['date'],
        'excerpt': post.byline,
        'featured_image': featured,
        'featured_from_library': None if featured else DEFAULT_LOGO,
        'images': [dict({k: v for k, v in im.items() if k != 'source'}, **shared(post, im))
                   for im in images],
        'steps': post.steps(),
        'original': post.meta['url'],
        'check_by_hand': post.warnings,
    }
    (folder / 'post.json').write_text(json.dumps(info, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('repo', type=Path, help='OHBM-ComCom-squarespace checkout')
    ap.add_argument('todo', type=Path, help='text file with one post name per line')
    ap.add_argument('out', type=Path, help='output folder')
    args = ap.parse_args()
    names = args.todo.read_text(encoding='utf-8').split()
    missing = []
    posts = [Post(args.repo.resolve(), n) for n in names]

    # Pictures used in several posts (logos) should be uploaded only once.
    first = {}
    for post in posts:
        for digest, im in post.images.items():
            im['digest'] = digest
            first.setdefault(digest, (post.name, im['file']))

    def shared(post, im):
        owner, file = first[im.pop('digest')]
        return {} if owner == post.name else {'reuse_from_library': file}

    for post in posts:
        export(post, args.out, shared)
        missing += post.missing
        for w in post.warnings:
            print(f'{post.name}: {w}', file=sys.stderr)
    # One path per line, below both the old site's address and the repo's archive folder.
    (args.out / 'missing_images.txt').write_text(''.join(m + '\n' for m in missing), encoding='utf-8')
    print(f'{len(names)} posts exported to {args.out}, {len(missing)} images missing')


if __name__ == '__main__':
    main()
