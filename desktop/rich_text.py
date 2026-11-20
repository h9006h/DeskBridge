"""将剪贴板和传输中的 HTML 限定为文案排版及链接。"""
import re
from html import escape
from html.parser import HTMLParser

TAGS = frozenset('a b blockquote br code del div em font h1 h2 h3 h4 h5 h6 hr i li ol p pre s span strike strong sub sup u ul'.split())
VOID_TAGS = {'br', 'hr'}
SKIP_CONTENT = {'head', 'script', 'style', 'iframe', 'object', 'svg', 'math', 'template', 'noscript'}
LINK = re.compile(r'(?:https?://|mailto:|tel:)[^\s\x00-\x1f\x7f]+', re.IGNORECASE)
LENGTH = r'-?\d{1,3}(?:\.\d{1,3})?(?:px|pt|em|rem|%)?'
COLOR = r'(?:#[0-9a-f]{3,8}|[a-z]{1,24}|rgba?\([\d\s.,%]+\))'
STYLES = {
    'color': COLOR, 'background-color': COLOR, 'font-family': r'[\w ,\-\'"]{1,100}',
    'font-size': LENGTH + r'|xx-small|x-small|small|medium|large|x-large|xx-large',
    'font-weight': r'normal|bold|bolder|lighter|[1-9]00',
    'font-style': r'normal|italic|oblique',
    'text-decoration': r'(?:none|underline|line-through|overline)(?: (?:underline|line-through|overline))*',
    'text-align': r'left|right|center|justify|start|end',
    'vertical-align': r'baseline|sub|super',
    'white-space': r'normal|pre|pre-wrap|pre-line|break-spaces',
    'line-height': LENGTH, 'text-indent': LENGTH,
    'margin-top': LENGTH, 'margin-bottom': LENGTH,
    'margin-left': LENGTH, 'margin-right': LENGTH,
    'list-style-type': r'disc|circle|square|decimal|lower-alpha|upper-alpha|lower-roman|upper-roman',
    '-qt-paragraph-type': r'empty',
}


def clean_style(value):
    declarations = []
    for declaration in value.split(';'):
        name, _, value = declaration.partition(':')
        name, value = name.strip().lower(), value.strip()
        if name in STYLES and re.fullmatch(STYLES[name], value, re.IGNORECASE):
            declarations.append(f'{name}: {value.lower() if name != "font-family" else value}')
    return '; '.join(declarations)


class RichTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.tags = []
        self.skip = None
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag in SKIP_CONTENT:
            self.skip = tag
            return
        if tag not in TAGS or len(self.tags) >= 64:
            return
        values = dict(attrs)
        attributes = {}
        href = (values.get('href') or '').strip()
        if tag == 'a' and LINK.fullmatch(href):
            attributes['href'] = href
        style = clean_style(values.get('style') or '')
        if style:
            attributes['style'] = style
        if tag == 'ol' and re.fullmatch(r'-?[0-9]{1,6}', values.get('start') or ''):
            attributes['start'] = values['start']
        if tag == 'font':
            for name, pattern in (('color', COLOR), ('size', r'[+-]?[1-7]'), ('face', STYLES['font-family'])):
                if re.fullmatch(pattern, values.get(name) or '', re.IGNORECASE):
                    attributes[name] = values[name]
        markup = ''.join(f' {name}="{escape(value, quote=True)}"' for name, value in attributes.items())
        self.parts.append(f'<{tag}{markup}>')
        if tag not in VOID_TAGS:
            self.tags.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip:
                self.skip = None
            return
        if tag in self.tags:
            while self.tags[-1] != tag:
                self.parts.append(f'</{self.tags.pop()}>')
            self.parts.append(f'</{self.tags.pop()}>')

    def handle_data(self, data):
        if not self.skip:
            self.has_text = self.has_text or bool(data.strip())
            self.parts.append(escape(data, quote=False))


def clean_html(html):
    parser = RichTextParser()
    parser.feed(html)
    parser.close()
    return ''.join(parser.parts + [f'</{tag}>' for tag in reversed(parser.tags)]) if parser.has_text else ''
