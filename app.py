from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from pathlib import Path
from io import BytesIO
import re
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader

BASE = Path(__file__).resolve().parent
PDF_PATH = BASE / 'assets' / 'Patrika_Vishva_Original.pdf'
FONT_PATH = BASE / 'assets' / 'NotoSerifGujarati-Medium.ttf'
# Latin fallback (the Gujarati font has no English letters); ships with reportlab
import reportlab
LATIN_FONT_PATH = Path(reportlab.__file__).resolve().parent / 'fonts' / 'Vera.ttf'
HTML_PATH = BASE / 'index.html'
HOST, PORT = '0.0.0.0', 5000

# ── Coordinate map ────────────────────────────────────────────────────────────
# Units are PDF points (A4 page = 595 x 842 pt), measured from the top-left.
# x        = left edge of the text
# baseline = y of the text baseline (sits just above the printed blank line)
# max_w    = available width on the line; text shrinks to fit
# size     = maximum font size in points
PLACEMENTS = {
    # Page 1 (index 0): "સ્નેહી સ્વજન શ્રી, ----" dashed line and the dashed line below it
    'name_p0': dict(page=0, x=566, baseline=992, max_w=620, size=45, angle=0),
    'city_p0': dict(page=0, x=404, baseline=1060, max_w=782, size=45, angle=0),
    # Page 3 (index 2): "સ્નેહી શ્રી, ____" line (scanned page, line tilts down ~0.8°)
    'name_p2': dict(page=2, x=312, baseline=370, max_w=1016, size=43, angle=-0.8),
}
TEXT_COLOR = (130, 18, 50, 255)   # same maroon as the invitation text
SCALE = 6                          # render resolution multiplier for crisp text
# ─────────────────────────────────────────────────────────────────────────────


def clean_name(value):
    value = re.sub(r'[\x00-\x1f\x7f]', '', value or '')
    return value.strip()[:120]


def split_runs(text):
    """Split text into (is_gujarati, chunk) runs so each uses a font that has its glyphs."""
    runs = []
    for ch in text:
        guj = '\u0A80' <= ch <= '\u0AFF' or (ch.isspace() and runs and runs[-1][0])
        if runs and runs[-1][0] == guj:
            runs[-1][1] += ch
        else:
            runs.append([guj, ch])
    return runs


def render_text_png(text, font_pt):
    """Render *text* as a high-res transparent PNG. Returns (img, descent_pt)."""
    px = int(font_pt * SCALE)
    guj_font = ImageFont.truetype(str(FONT_PATH), px)
    lat_font = ImageFont.truetype(str(LATIN_FONT_PATH), int(px * 0.85))
    ascent, descent = guj_font.getmetrics()
    runs = [(guj_font if g else lat_font, t) for g, t in split_runs(text)]
    width = int(sum(f.getlength(t) for f, t in runs)) + 4 * SCALE
    img = Image.new('RGBA', (max(1, width), ascent + descent), (255, 255, 255, 0))
    draw = ImageDraw.Draw(img)
    x = 2 * SCALE
    for f, t in runs:
        draw.text((x, ascent), t, font=f, fill=TEXT_COLOR, anchor='ls')
        x += f.getlength(t)
    return img, descent / SCALE


def fit_text_image(text, max_width, max_pt):
    """Shrink font size (in 0.5 pt steps) until the text fits within max_width points."""
    size = max_pt
    while True:
        img, descent = render_text_png(text, size)
        if img.width / SCALE <= max_width or size <= 8:
            return img, descent
        size -= 0.5


def stamp_page(writer, pl, text):
    """Stamp *text* onto the page described by placement dict *pl*."""
    page = writer.pages[pl['page']]
    pw = float(page.mediabox.width)
    ph = float(page.mediabox.height)
    img, descent = fit_text_image(text, pl['max_w'], pl['size'])
    w, h = img.width / SCALE, img.height / SCALE

    buf = BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    packet = BytesIO()
    c = canvas.Canvas(packet, pagesize=(pw, ph))
    # Rotate around the start of the baseline so the text follows tilted lines
    c.translate(pl['x'], ph - pl['baseline'])
    c.rotate(pl.get('angle', 0))
    # -2 compensates for the 2 pt left padding in the image
    c.drawImage(ImageReader(buf), -2, -descent, width=w, height=h, mask='auto')
    c.save()
    packet.seek(0)
    page.merge_page(PdfReader(packet).pages[0])


def make_pdf(name, city=''):
    name = clean_name(name)
    city = clean_name(city)
    if not name:
        raise ValueError('Guest name is required')

    reader = PdfReader(str(PDF_PATH))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)

    # Stamp name on page 1 and page 3
    stamp_page(writer, PLACEMENTS['name_p0'], name)
    stamp_page(writer, PLACEMENTS['name_p2'], name)

    # Stamp city on cover page only when provided
    if city:
        stamp_page(writer, PLACEMENTS['city_p0'], city)

    out = BytesIO()
    writer.write(out)
    out.seek(0)
    return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, data, content_type, status=200, download_name=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        if download_name:
            self.send_header('Content-Disposition', f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path == '/':
                self.send_bytes(HTML_PATH.read_bytes(), 'text/html; charset=utf-8')
                return

            if path in ('/preview', '/download'):
                name = clean_name(qs.get('name', [''])[0])
                city = clean_name(qs.get('city', [''])[0])
                if not name:
                    self.send_bytes(b'Please enter the guest name.', 'text/plain; charset=utf-8', 400)
                    return
                pdf = make_pdf(name, city)
                safe = re.sub(r'[^A-Za-z0-9_\-]+', '_', name).strip('_') or 'Guest'
                filename = f'Patrika_Vishva_{safe}.pdf'
                self.send_bytes(pdf, 'application/pdf', 200,
                                filename if path == '/download' else None)
                return

            if path.startswith('/assets/'):
                rel = path[len('/assets/'):]
                if '/' in rel or '\\' in rel or rel.startswith('.'):
                    self.send_bytes(b'Not found', 'text/plain', 404)
                    return
                file = BASE / 'assets' / rel
                if not file.exists() or not file.is_file():
                    self.send_bytes(b'Not found', 'text/plain', 404)
                    return
                types = {'.pdf': 'application/pdf', '.ttf': 'font/ttf'}
                self.send_bytes(file.read_bytes(),
                                types.get(file.suffix.lower(), 'application/octet-stream'))
                return

            if path.startswith('/static/'):
                rel = path[len('/static/'):]
                if '/' in rel or '\\' in rel or rel.startswith('.'):
                    self.send_bytes(b'Not found', 'text/plain', 404)
                    return
                file = BASE / 'static' / rel
                if not file.exists() or not file.is_file():
                    self.send_bytes(b'Not found', 'text/plain', 404)
                    return
                self.send_bytes(file.read_bytes(), 'application/octet-stream')
                return

            self.send_bytes(b'Not found', 'text/plain; charset=utf-8', 404)

        except Exception as exc:
            self.send_bytes(('Server error: ' + str(exc)).encode('utf-8'),
                            'text/plain; charset=utf-8', 500)

    def log_message(self, fmt, *args):
        print(fmt % args)


if __name__ == '__main__':
    print(f'Patrika Vishva website running at http://127.0.0.1:{PORT}')
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
