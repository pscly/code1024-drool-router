# SPDX-License-Identifier: LGPL-3.0-or-later

"""Produce an inert, self-contained SVG artwork document for a square sandboxed frame."""
import html
import math
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

CHILD_CSP = ("default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; "
             "img-src data:; connect-src 'none'; object-src 'none'; "
             "frame-src 'none'; base-uri 'none'; form-action 'none'")
SVG_TAGS = set("""svg g defs title desc path circle ellipse line polyline polygon rect text tspan textpath use symbol marker pattern clippath mask lineargradient radialgradient stop filter feblend fecolormatrix fecomponenttransfer fecomposite feconvolvematrix fediffuselighting fedisplacementmap fedistantlight fedropshadow feflood fefunca fefuncb fefuncg fefuncr fegaussianblur femerge femergenode femorphology feoffset fepointlight fespecularlighting fespotlight fetile feturbulence animate animatemotion animatetransform set mpath style""".split())
GRAPHICS = set('path circle ellipse line polyline polygon rect text use'.split())
DEFINITIONS = set('defs symbol marker pattern clippath mask filter'.split())
SUPPRESS = {'script', 'noscript', 'iframe', 'object', 'foreignobject', 'textarea', 'template', 'math'}
VOID = set('area base br col embed hr img input link meta param source track wbr'.split())
CONTROLS = {'button', 'select', 'nav', 'menu', 'audio', 'video'}
CONTROL_ROLES = {'button', 'toolbar', 'menu', 'menuitem', 'switch', 'slider'}
DISCARD_ATTRS = {'src', 'srcdoc', 'target', 'action', 'formaction', 'ping', 'tabindex', 'is',
                 'autofocus', 'contenteditable', 'xml:base', 'draggable'}
CSS_CHROME = ("margin:0!important;padding:0!important;border:0!important;"
              "min-width:0!important;min-height:0!important;max-width:none!important;max-height:none!important;")
WRAPPER = (CSS_CHROME + "position:fixed!important;inset:0!important;display:block!important;"
           "width:100%!important;height:100%!important;overflow:hidden!important;transform:none!important;")
BOX = (CSS_CHROME + "display:block!important;position:absolute!important;inset:0!important;"
       "width:100%!important;height:100%!important;overflow:hidden!important;"
       "transform:none!important;box-shadow:none!important;pointer-events:none!important;")
NUM = r'[+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)'


def number(text):
    match = re.fullmatch('(' + NUM + r')(?:px)?', (text or '').strip())
    if match:
        value = float(match.group(1))
        if math.isfinite(value) and abs(value) < 1e9:
            return value
    return None


def viewport(attrs):
    parts = re.split(r'[\s,]+', attrs.get('viewbox', '').strip())
    values = [number(v) for v in parts]
    if len(values) == 4 and None not in values and min(values[2:]) > 0:
        return tuple(values)
    w, h = number(attrs.get('width')), number(attrs.get('height'))
    return (0, 0, w, h) if w and h and w > 0 and h > 0 else None


def safe_attrs(attrs):
    clean = {}
    for key, value in attrs:
        if not value or key.startswith('on') or not re.fullmatch(r'[a-z][a-z0-9_.:-]*', key):
            continue
        if key in DISCARD_ATTRS:
            continue
        if key in ('href', 'xlink:href') and not re.fullmatch(r'#[\w:.\-]+', value):
            continue
        clean[key] = value
    return clean


def attributes(clean):
    return ''.join(' ' + k + '="' + html.escape(v, quote=True) + '"' for k, v in clean.items())


@dataclass
class Layer:
    attrs: dict
    controls: bool
    body: list = field(default_factory=list)
    graphics: int = 0
    defs: bool = False


@dataclass
class Frame:
    tag: str
    blocked: bool
    controls: bool
    layer: object
    in_defs: bool = False
    emitted: bool = False


class Artwork(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.layers = []
        self.styles = []
        self.html_attrs = {}
        self.body_attrs = {}

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        if len(self.stack) > 512:
            raise ValueError('Nested markup depth exceeded')
        parent = self.stack[-1] if self.stack else None
        blocked = (parent and parent.blocked) or tag in SUPPRESS
        clean = {} if blocked else safe_attrs(attrs)
        control = bool((parent and parent.controls) or tag in CONTROLS or clean.get('role') in CONTROL_ROLES)
        layer = parent.layer if parent else None
        in_defs = bool((parent and parent.in_defs) or tag in DEFINITIONS)
        emitted = False
        if not blocked:
            if layer is None and tag == 'svg':
                layer = Layer(clean, control)
                self.layers.append(layer)
            elif layer is not None and not control and tag in SVG_TAGS:
                layer.body.append('<' + tag + attributes(clean) + '>')
                emitted = True
                if in_defs:
                    layer.defs = True
                elif tag in GRAPHICS:
                    layer.graphics += 1
            elif tag in ('html', 'body'):
                # Keep harmless styling hooks such as body.dark used by artwork CSS.
                saved = {k: clean[k] for k in ('class', 'id') if k in clean}
                if tag == 'html':
                    self.html_attrs = saved
                else:
                    self.body_attrs = saved
        self.stack.append(Frame(tag, blocked, control, layer, in_defs, emitted))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                for node in reversed(self.stack[i:]):
                    if node.emitted:
                        node.layer.body.append('</' + node.tag + '>')
                del self.stack[i:]
                break

    def handle_data(self, value):
        if not self.stack:
            return
        node = self.stack[-1]
        if node.blocked or node.controls:
            return
        if node.tag == 'style':
            css = value.replace('<', '')
            if node.layer is None:
                self.styles.append(css)
            else:
                node.layer.body.append(css)
        elif node.layer and node.tag in ('text', 'tspan', 'textpath', 'title', 'desc'):
            node.layer.body.append(html.escape(value))


def layer_markup(layer, box, single):
    attrs = dict(layer.attrs)
    if not layer.graphics:
        # Hidden symbol sheets may be referenced by <use> in a visible sibling.
        attrs['width'] = attrs['height'] = '0'
        attrs['style'] = 'width:0!important;height:0!important;overflow:hidden!important'
    elif single:
        attrs['viewbox'] = ' '.join(f'{n:g}' for n in box)
        attrs['preserveaspectratio'] = 'xMidYMid meet'
        attrs['style'] = attrs.get('style', '') + ';' + BOX
    else:
        # Nested SVG viewports keep each layer's coordinates and scaling in the
        # original drawing space. Top-level CSS sizing belongs to the outer frame.
        for k, offset in (('width', 2), ('height', 3)):
            size = attrs.get(k, '')
            if not re.fullmatch(NUM + r'(?:px|%)?', size) or number(size) == 0:
                size = f'{box[offset]:g}'
            css = size + ('px' if re.fullmatch(NUM, size) else '')
            attrs[k] = size
            attrs['style'] = attrs.get('style', '') + f';{k}:{css}!important'
    return '<svg' + attributes(attrs) + '>' + ''.join(layer.body) + '</svg>'


def artwork(source):
    if not isinstance(source, str) or not source:
        return None
    parser = Artwork()
    try:
        parser.feed(source[:500000])
        parser.close()
        if parser.stack:
            parser.handle_endtag(parser.stack[0].tag)
        layers = [layer for layer in parser.layers if not layer.controls and (layer.graphics or layer.defs)]
        visible = [layer for layer in layers if layer.graphics]
        if not visible:
            return None
        primary = max(visible, key=lambda layer: layer.graphics)
        box = viewport(primary.attrs) or (0, 0, 300, 150)
        individual = len(visible) == 1
        svg = ''.join(layer_markup(l, box, individual) for l in layers)
        if not individual:
            bounds = ' '.join(f'{n:g}' for n in box)
            svg = f'<svg viewBox="{bounds}" preserveAspectRatio="xMidYMid meet" style="{BOX}">' + svg + '</svg>'
        styles = ''.join('<style>' + css + '</style>' for css in parser.styles)
        parser.html_attrs['style'] = WRAPPER
        parser.body_attrs['style'] = WRAPPER
        return ('<!doctype html><html' + attributes(parser.html_attrs) + '><head><meta charset=utf-8>'
                '<meta http-equiv="Content-Security-Policy" content="' + CHILD_CSP + '">'
                '<meta name="referrer" content="no-referrer">' + styles +
                '<style>html:before,html:after,body:before,body:after{content:none!important}</style>'
                '</head><body' + attributes(parser.body_attrs) + '>' + svg + '</body></html>')
    except (ValueError, AssertionError, RecursionError):
        return None
