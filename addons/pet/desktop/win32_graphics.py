"""在预乘 BGRA 的 DIB 中绘制整帧，再通过 UpdateLayeredWindow 发布。"""
from contextlib import contextmanager, ExitStack
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import struct
import time
from math import ceil, sin, tau

from ..collectors import _quota_windows
from .wic_loader import MINI_FRAME_SIZE, MINI_FRAMES, load_bitmap, load_mini_sheet


P, I, U, F = ct.c_void_p, ct.c_int32, ct.c_uint32, ct.c_float
PARGB = 0x000e200b  # PixelFormat32bppPARGB


def _glyph_width(char):
    if char in " .,:;!'|ijlI":
        return .38
    return .73 if char.isascii() and char not in "MW@%" else 1.05


def _fit_line(value, width, font_size, suffix=""):
    """给字形边距留空间，超宽时保留完整字符与省略号。"""
    value = " ".join(str(value).split())
    limit = width - 4 - font_size * sum(map(_glyph_width, suffix))
    end = 0
    used = 0
    for i, char in enumerate(value):
        used += font_size * _glyph_width(char)
        if used <= limit - font_size:
            end = i + 1
        if used > limit:
            return value[:end] + "…" + suffix
    return value + suffix


def _quota_rows(quota, platform, now, family=None):
    if not isinstance(quota, dict):
        return
    if isinstance(quota.get("items"), list):
        for item in quota["items"]:
            if not isinstance(item, dict):
                continue
            reset = item.get("resets_at")
            if type(reset) in (int, float) and reset <= now:
                continue
            label = str(item.get("label") or "").strip()
            remaining = item.get("remaining_percent")
            value = item.get("text") if isinstance(item.get("text"), str) else ""
            value = value.strip()
            if type(remaining) in (int, float) and 0 <= remaining <= 100:
                yield "quota", label, remaining
                if value:
                    yield "quota", value, None
            elif value:
                yield "quota", value if value.startswith(label) else f"{label} {value}", None
        return
    for key, entry in _quota_windows(quota).items():
        if entry.get("resets_at", now + 1) > now:
            default = "主窗口" if key == "primary" else "次窗口"
            label = {300: "5小时", 10080: "本周"}.get(entry.get("window_minutes"), default)
            if platform == "antigravity":
                prefix = {None: "Gemini ", "gemini": "Gemini ", "claude": "Claude "}.get(family, "")
                label = prefix + label
            yield "quota", label, round(100 - entry["used_percent"], 2)


_ROW_HEIGHT = {"source": 20, "quota": 17, "body": 18, "summary": 20}


@dataclass
class _BubbleLayout:
    width: int
    rows: list

    @property
    def height(self):
        return 29 + sum(_ROW_HEIGHT[kind] for kind, _, _ in self.rows)


def _bubble_layout(line, quota, platform, sources, width, max_height):
    rows = []
    if line:
        # 台词最多两行，第一行按实际可用宽度拆分，末行保留省略号。
        value = " ".join(str(line).split())
        first = _fit_line(value, width - 20, 12)
        if first != value:
            first = first[:-1]
            rows.append(("body", first, None))
            value = value[len(first):].lstrip()
        rows.append(("body", value, None))
    now = time.time()
    sources = [s for s in (sources or ()) if isinstance(s, dict)]
    total = 0
    for source in sources:
        label = source.get("label") or source.get("platform") or ""
        count = source.get("active_tasks")
        count = count if type(count) is int and count > 0 else 0
        total += count
        rows.append(("source", f"{label} · {count} 个任务", None))
        # 直接读取 Cockpit 的旧窗口没有池名，来源所属的角色就是所取额度池。
        rows.extend(_quota_rows(source.get("quota"), source.get("platform"), now, platform))
    if not sources:
        rows.extend(_quota_rows(quota, platform, now))
    summary = [("summary", f"正在处理 {total} 个任务……", None)] if len(sources) > 1 and total else []
    layout = _BubbleLayout(width, rows + summary)
    if layout.height <= max_height:
        return layout

    # 特小工作区或大量自定义额度时分屏轮播，跨页保留来源名与并发汇总。
    available = max(40, max_height - 29 - 18 - len(summary) * _ROW_HEIGHT["summary"])
    pages, page, used, group = [], [], 0, None
    for row in rows:
        row_height = _ROW_HEIGHT[row[0]]
        if page and used + row_height > available:
            pages.append(page)
            page = [group] if group and row[0] == "quota" else []
            used = _ROW_HEIGHT["source"] if page else 0
        if row[0] == "source":
            group = row
        page.append(row)
        used += row_height
    if page:
        pages.append(page)
    index = int(time.monotonic() // 5) % len(pages)
    return _BubbleLayout(width, pages[index] + [("body", f"{index + 1} / {len(pages)}", None)] + summary)


class _Startup(ct.Structure):
    _fields_ = [("version", U), ("debug", P), ("no_thread", I), ("no_codecs", I)]


class _RectF(ct.Structure):
    _fields_ = [(key, F) for key in ("x", "y", "width", "height")]


class _PointF(ct.Structure):
    _fields_ = [("x", F), ("y", F)]


def _bind(lib, name, result, *arguments):
    func = getattr(lib, name)
    func.argtypes = arguments
    func.restype = result
    return func


def _check_status(result, func, args):
    if result:
        raise OSError(f"{func.__name__} GDI+ status {result}")
    return result


def _handle(value):
    if not value or value == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    return value


class Graphics:
    """每个渲染线程持有一个实例。同尺寸角色共用一张离屏画布。"""

    def __init__(self):
        self._resources = ExitStack()
        self._surface = ExitStack()
        self.size = None
        self.brushes = {}
        self.gdi = ct.WinDLL("gdi32", use_last_error=True)
        user = ct.WinDLL("user32", use_last_error=True)
        self.gp = ct.WinDLL("gdiplus")
        _bind(self.gdi, "CreateCompatibleDC", P, P)
        _bind(self.gdi, "DeleteDC", I, P)
        _bind(self.gdi, "SelectObject", P, P, P)
        _bind(self.gdi, "DeleteObject", I, P)
        _bind(self.gdi, "CreateDIBSection", P, P, P, U, P, P, U)
        self._update = _bind(user, "UpdateLayeredWindow", I, P, P, P, P, P, P, U, P, U)
        _bind(self.gp, "GdiplusShutdown", None, ct.c_size_t)
        signatures = {
            "GdiplusStartup": (P, P, P),
            "GdipCreateBitmapFromScan0": (I, I, I, I, P, P),
            "GdipGetImageGraphicsContext": (P, P),
            "GdipDisposeImage": (P,), "GdipDeleteGraphics": (P,),
            "GdipSetSmoothingMode": (P, I), "GdipSetTextRenderingHint": (P, I),
            "GdipSetInterpolationMode": (P, I), "GdipSetPixelOffsetMode": (P, I),
            "GdipSetCompositingQuality": (P, I),
            "GdipSetPageUnit": (P, I), "GdipScaleWorldTransform": (P, F, F, I),
            "GdipTranslateWorldTransform": (P, F, F, I), "GdipRotateWorldTransform": (P, F, I),
            "GdipResetWorldTransform": (P,),
            "GdipSetClipRectI": (P, I, I, I, I, I), "GdipResetClip": (P,),
            "GdipGraphicsClear": (P, U), "GdipFlush": (P, I),
            "GdipCreateSolidFill": (U, P), "GdipDeleteBrush": (P,),
            "GdipFillEllipse": (P, P, F, F, F, F), "GdipFillPolygon": (P, P, P, I, I),
            "GdipCreatePath": (I, P), "GdipDeletePath": (P,),
            "GdipAddPathArc": (P, F, F, F, F, F, F), "GdipClosePathFigure": (P,),
            "GdipFillPath": (P, P, P), "GdipDrawImageRect": (P, P, F, F, F, F),
            "GdipDrawImageRectRectI": (P, P, I, I, I, I, I, I, I, I, I, P, P, P),
            "GdipCreateFontFamilyFromName": (ct.c_wchar_p, P, P),
            "GdipGetGenericFontFamilySansSerif": (P,), "GdipDeleteFontFamily": (P,),
            "GdipCreateFont": (P, F, I, I, P), "GdipDeleteFont": (P,),
            "GdipDrawString": (P, ct.c_wchar_p, I, P, P, P, P),
        }
        for name, args in signatures.items():
            _bind(self.gp, name, I, *args).errcheck = _check_status
        try:
            token = ct.c_size_t()
            self.gp.GdiplusStartup(ct.byref(token), ct.byref(_Startup(1)), None)
            self._resources.callback(self.gp.GdiplusShutdown, token)
            family = P()
            try:
                self.gp.GdipCreateFontFamilyFromName("Microsoft YaHei UI", None, ct.byref(family))
            except OSError:
                self.gp.GdipGetGenericFontFamilySansSerif(ct.byref(family))
            self._resources.callback(self.gp.GdipDeleteFontFamily, family)
            self.fonts = {}
            for key, size, style in (("title", 13, 1), ("body", 12, 0), ("quota", 10, 0)):
                font = P()
                self.gp.GdipCreateFont(family, size, style, 2, ct.byref(font))
                self._resources.callback(self.gp.GdipDeleteFont, font)
                self.fonts[key] = font
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            self.release_surface()
        finally:
            self._resources.close()

    def release_surface(self):
        self.size = None
        self._surface.close()

    def _resize(self, width, height, dw, dh):
        if self.size == (width, height) and self.surface_size == (dw, dh):
            return
        self.release_surface()
        with ExitStack() as stack:
            dc = _handle(self.gdi.CreateCompatibleDC(None))
            stack.callback(self.gdi.DeleteDC, dc)
            bits = P()
            # 负高度声明顶行在先。32bpp BI_RGB 行距天然按 DWORD 对齐。
            info = struct.pack("<IiiHHIIiiII4x", 40, dw, -dh, 1, 32, 0, 0, 0, 0, 0, 0)
            dib = _handle(self.gdi.CreateDIBSection(dc, info, 0, ct.byref(bits), None, 0))
            stack.callback(self.gdi.DeleteObject, dib)
            old = _handle(self.gdi.SelectObject(dc, dib))
            stack.callback(self.gdi.SelectObject, dc, old)
            image, graphics = P(), P()
            self.gp.GdipCreateBitmapFromScan0(dw, dh, dw * 4, PARGB, bits, ct.byref(image))
            stack.callback(self.gp.GdipDisposeImage, image)
            self.gp.GdipGetImageGraphicsContext(image, ct.byref(graphics))
            stack.callback(self.gp.GdipDeleteGraphics, graphics)
            self.gp.GdipSetPageUnit(graphics, 2)
            self.gp.GdipSetSmoothingMode(graphics, 4)
            self.gp.GdipSetInterpolationMode(graphics, 7)  # HighQualityBicubic
            self.gp.GdipSetPixelOffsetMode(graphics, 4)  # Half
            self.gp.GdipSetCompositingQuality(graphics, 2)  # HighQuality
            self.gp.GdipSetTextRenderingHint(graphics, 4)
            self.dc, self.graphics = dc, graphics
            self.surface_size = dw, dh
            self.size = width, height
            self._surface = stack.pop_all()

    def _brush(self, color):
        if color not in self.brushes:
            brush = P()
            self.gp.GdipCreateSolidFill(color, ct.byref(brush))
            self._resources.callback(self.gp.GdipDeleteBrush, brush)
            self.brushes[color] = brush
        return self.brushes[color]

    def _ellipse(self, color, x, y, w, h):
        self.gp.GdipFillEllipse(self.graphics, self._brush(color), x, y, w, h)

    def _polygon(self, color, points):
        coords = (_PointF * len(points))(*(_PointF(*point) for point in points))
        self.gp.GdipFillPolygon(self.graphics, self._brush(color), coords, len(coords), 0)

    def _rounded(self, color, x, y, w, h, radius):
        if w <= 0:
            return
        d = min(2 * radius, w, h)
        path = P()
        self.gp.GdipCreatePath(0, ct.byref(path))
        try:
            for dx, dy, start in ((0, 0, 180), (w - d, 0, 270),
                                  (w - d, h - d, 0), (0, h - d, 90)):
                self.gp.GdipAddPathArc(path, x + dx, y + dy, d, d, start, 90)
            self.gp.GdipClosePathFigure(path)
            self.gp.GdipFillPath(self.graphics, self._brush(color), path)
        finally:
            self.gp.GdipDeletePath(path)

    def _text(self, value, key, color, x, y, width, height):
        rect = _RectF(x, y, width, height)
        self.gp.GdipDrawString(self.graphics, value, -1, self.fonts[key], ct.byref(rect),
                               None, self._brush(color))

    def _badge(self, platform, pose, bob):
        """无位图素材时画带耳朵、领巾和高光的角色徽章。"""
        palettes = [(0xff435b84, 0xff94c8ec), (0xff665387, 0xffc8b0eb),
                    (0xff895d53, 0xfff0bca2), (0xff43786e, 0xff9edaca)]
        index = {"codex": 0, "antigravity": 1, "claude": 2}.get(platform, sum(map(ord, platform)) % 4)
        ink, coat = palettes[index]
        y = 106 + bob
        self._ellipse(0x28292b4b, 55, 235, 112, 10)
        self._ellipse(ink, 77, y + 81, 70, 53)
        self._ellipse(coat, 80, y + 83, 64, 48)
        for x in (77, 120):
            self._ellipse(ink, x, y + 119, 26, 16)
            self._ellipse(0xffffeee5, x + 2, y + 119, 22, 13)
        self._polygon(ink, [(56, y+45), (64, y+1), (97, y+26)])
        self._polygon(ink, [(126, y+26), (159, y+1), (167, y+45)])
        self._polygon(0xffedb5bc, [(62, y+38), (66, y+9), (87, y+28)])
        self._polygon(0xffedb5bc, [(136, y+28), (157, y+9), (162, y+38)])
        self._ellipse(ink, 52, y+15, 120, 91)
        self._ellipse(coat, 55, y+17, 114, 86)
        self._ellipse(0xfffff3ea, 61, y+38, 102, 63)
        for x in (85, 130):
            if pose in ("idle-blink", "idle_blink", "yawn", "happy", "pat"):
                self._ellipse(ink, x, y+59, 10, 3)
            else:
                self._ellipse(ink, x, y+54, 10, 14)
                self._ellipse(0xffffffff, x+2, y+55, 4, 5)
        self._ellipse(0xfff3bdc3, 70, y+69, 14, 6)
        self._ellipse(0xfff3bdc3, 141, y+69, 14, 6)
        self._ellipse(ink, 108, y+69, 8, 5)
        self._polygon(0xffed93a4, [(94,y+99), (112,y+105), (130,y+98), (126,y+114),
                                   (111,y+108), (96,y+114)])
        self._ellipse(0xffffdb97, 107, y+101, 9, 8)
        self._ellipse(0xaaffffff, 76, y+28, 16, 5)

    def _base_transform(self, origin):
        graphics = self.graphics
        self.gp.GdipResetWorldTransform(graphics)
        self.gp.GdipTranslateWorldTransform(graphics, *origin, 0)
        self.gp.GdipScaleWorldTransform(graphics, self.size[0] / 224, self.size[1] / 250, 0)

    @contextmanager
    def _image(self, bitmap):
        handle = P()
        self.gp.GdipCreateBitmapFromScan0(bitmap.width, bitmap.height, bitmap.width * 4,
                                          PARGB, bitmap.pixels, ct.byref(handle))
        try:
            yield handle
        finally:
            self.gp.GdipDisposeImage(handle)

    def _layers(self, layers, bob, snap):
        painted = False
        width, height = self.size
        sx, sy = width / 224, height / 250
        for path, (x, y, w, h) in layers:
            # 将各部位放入底部公共的 144 × 144 角色坐标系。
            x, y, w, h = 40 + x * 144, 101 + y * 144 + bob, w * 144, h * 144
            image = load_bitmap(path, max(1, min(2048, round(w * sx * 2))),
                                max(1, min(2048, round(h * sy * 2))))
            if image is None:
                continue
            with self._image(image) as handle:
                fit = min(w / image.width, h / image.height)
                dw, dh = image.width * fit, image.height * fit
                x, y = x + (w-dw)/2, y + (h-dh)/2
                if snap:
                    x, y = round(x * sx) / sx, round(y * sy) / sy
                self.gp.GdipDrawImageRect(self.graphics, handle, x, y, dw, dh)
            painted = True
        return painted

    def _mini(self, path, index, left):
        if not 0 <= index < MINI_FRAMES or (sheet := load_mini_sheet(path)) is None:
            return
        fw, fh = MINI_FRAME_SIZE
        height = 52
        width = round(height * fw / fh)
        x = 4 if left else 224 - 4 - width
        with self._image(sheet) as image:
            self.gp.GdipDrawImageRectRectI(self.graphics, image, x, 245-height, width, height,
                                           index*fw, 0, fw, fh, 2, None, None, None)

    def _sweat(self, now):
        # 沿额角向外滑落，水滴末端收小，避免遮挡脸部。
        for i, (x, side) in enumerate(((166, 1), (58, -1))):
            t = (now * 1.45 + i * .5) % 1
            x += side * 14 * t
            y = 123 + 28 * t * t
            r = 5 * sin(t * tau / 2)
            self._polygon(0xff8acdef, [(x-side*r, y), (x-side*r, y-2.4*r), (x+side*r, y)])
            self._ellipse(0xff8acdef, x-r, y-r, 2*r, 2*r)
            self._ellipse(0xecffffff, x-r*.55, y-r*.45, r*.65, r*.8)

    def _task_icons(self, now):
        # 三张错落的小清单，留出气泡尖角和立绘顶部。
        for i, color in enumerate((0xff5284aa, 0xffb37550, 0xff658f80)):
            x = 74 + i * 30
            y = 77 - (i % 2) * 6 + 2 * sin(now * 5 + i)
            self._rounded(color, x, y, 16, 19, 4)
            self._rounded(0xfffffcf3, x+1.5, y+1.5, 13, 16, 3)
            self._rounded(color, x+4, y-1, 8, 5, 2)
            for dy in (7, 12):
                self._ellipse(color, x+3, y+dy, 2, 2)
                self._rounded(color, x+7, y+dy, 6, 2, 1)

    def _steam(self, now):
        for i in range(5):
            t = (now * .88 + i / 5) % 1
            x = 83 + i*12 + 5*sin(t*tau + i)
            d = 4 + 10*t
            color = (0xbaef9a8a, 0x96ffcdc4, 0x68fff3ec)[int(t*3)]
            self._ellipse(color, x-d/2, 103-t*41-d/2, d, d*1.22)

    def _hearts(self, now):
        shape = ((0, 1), (-1, -.1), (-.9, -.65), (-.45, -.85), (0, -.48),
                 (.45, -.85), (.9, -.65), (1, -.1))
        for i in range(5):
            t = (now * .95 + i / 5) % 1
            x = 67 + i*22 + 4*sin(t*tau)
            y = 110 - t*47
            r = 5 - 2*t
            self._polygon(0xd9ef789b, [(x+u*r, y+v*r) for u, v in shape])

    def _bubble(self, title, state, line="", quota=None, platform="", sources=None, *, layout=None):
        if layout is None:
            layout = _bubble_layout(line, quota, platform, sources, 270 if sources or quota else 214, 700)
        width, height = layout.width, layout.height
        self._rounded(0x242c3052, 0, 3, width, height+2, 15)
        tip = width / 2
        self._polygon(0xf4fffaf4, [(tip-9,height-3), (tip+8,height-3), (tip,height+7)])
        self._rounded(0xf4fffaf4, 0, 0, width, height, 15)
        self._ellipse(0xff729f94, 12, 11, 6, 6)
        state = {"idle": "空闲", "working": "工作中", "done": "已完成", "error": "出错",
                 "waiting_input": "等待输入", "offline": "离线"}.get(state, state)
        self._text(_fit_line(title, width-90, 13), "title", 0xff373647, 21, 3, width-90, 21)
        self._text(str(state), "body", 0xff655f74, width-64, 4, 61, 20)
        row_y = 24
        for kind, value, remaining in layout.rows:
            text_width = width - 20
            if remaining is not None:
                text_width -= 62
                suffix = f"{'' if '剩余' in value else '剩余'} {remaining:g}%"
                value = _fit_line(value, text_width, 10, suffix)
                self._rounded(0xffdfdce3, width-64, row_y+6, 54, 5, 3)
                if remaining:
                    color = 0xffc7534d if remaining <= 10 else 0xffcc852d if remaining <= 25 else 0xff408d79
                    self._rounded(color, width-64, row_y+6, 54 * remaining / 100, 5, 3)
            font = "quota" if kind == "quota" else "body"
            if remaining is None:
                value = _fit_line(value, text_width, 10 if kind == "quota" else 12)
            color = 0xff356e65 if kind in ("source", "summary") else 0xff545365
            self._text(value, font, color, 10, row_y, text_width, _ROW_HEIGHT[kind])
            row_y += _ROW_HEIGHT[kind]

    def present(self, hwnd, x, y, width, height, *, layers, title, state, line, quota,
                bubble, pose, platform, bob, alternates=(), tilt_deg=0., scale_x=1., scale_y=1.,
                steam=False, hearts=False, phase=0., mini_path=None, mini_index=0, mini_left=False,
                work_area=None, dock_side=None, flip_x: bool = False, quota_platform=None, sources=None,
                pressure_pose="", logical_pose=None):
        x, y = round(x), round(y)
        viewport_x, viewport_y = x, y
        sx, sy = width / 224, height / 250
        sweat = pressure_pose in ("sprint_sweat", "hectic") and (logical_pose or pose) != pressure_pose
        task_icons = sweat and pressure_pose == "hectic"
        if work_area is not None:
            left, top, right, bottom = work_area
            viewport_x = max(left, min(x, right-width))
            viewport_y = max(top, min(y, bottom-height))
        px, py = round(48 * sx), round(48 * sy)
        dest_x, dest_y = viewport_x-px, viewport_y-py
        surface_right, surface_bottom = viewport_x+width+px, viewport_y+height+py
        if bubble:
            bubble_width, max_height = (270 if sources or quota else 214), 700
            if work_area is not None:
                bubble_width = min(bubble_width, int((right-left) / sx))
                max_height = int((bottom-top) / sy) - 8
            layout = _bubble_layout(line, quota, quota_platform or platform, sources, bubble_width, max_height)
            bw = ceil(layout.width * sx)
            bh = ceil((layout.height + 8) * sy)
            bx = viewport_x + (width-bw)//2
            headroom = 45 if steam or hearts else 38 if task_icons else 0
            by = round(y + (97 - layout.height - headroom) * sy)
            if work_area is not None:
                bx = max(left, min(bx, right-bw))
                by = max(top, min(by, bottom-bh))
            dest_x, dest_y = min(dest_x, bx), min(dest_y, by)
            surface_right = max(surface_right, bx+bw)
            surface_bottom = max(surface_bottom, by+bh)
        # 仅扩展气泡需要的方向，角色锚点仍使用原来的屏幕坐标。
        self._resize(width, height, surface_right-dest_x, surface_bottom-dest_y)
        self.padding = viewport_x-dest_x, viewport_y-dest_y
        origin = x-dest_x, y-dest_y
        self.gp.GdipResetClip(self.graphics)
        self.gp.GdipGraphicsClear(self.graphics, 0)
        if work_area is not None and dock_side:
            self.gp.GdipResetWorldTransform(self.graphics)
            self.gp.GdipSetClipRectI(self.graphics, left-dest_x, top-dest_y, right-left, bottom-top, 0)
        self._base_transform(origin)
        # Prepend 顺序从外向内：先移至支点原点、缩放旋转，最后回到画布坐标。
        snap = abs(tilt_deg) < .05 and abs(scale_x - 1) < .002 and abs(scale_y - 1) < .002
        if flip_x or not snap:
            pivot_y = 101 + bob
            self.gp.GdipTranslateWorldTransform(self.graphics, 112, pivot_y, 0)
            self.gp.GdipRotateWorldTransform(self.graphics, tilt_deg, 0)
            self.gp.GdipScaleWorldTransform(self.graphics, -scale_x if flip_x else scale_x, scale_y, 0)
            self.gp.GdipTranslateWorldTransform(self.graphics, -112, -pivot_y, 0)
        try:
            if not self._layers(layers, bob, snap) and not any(
                    self._layers(group, bob, snap) for group in alternates):
                self._badge(platform, pose, bob)
        finally:
            self._base_transform(origin)
        if sweat:
            self._sweat(phase)
        if task_icons:
            self._task_icons(phase)
        if mini_path is not None:
            self._mini(mini_path, mini_index, mini_left)
        if steam:
            self._steam(phase)
        if hearts:
            self._hearts(phase)
        if bubble:
            self._base_transform((bx-dest_x, by-dest_y))
            self._bubble(title, state, layout=layout)
        self.gp.GdipFlush(self.graphics, 1)
        position, dimensions, origin = wt.POINT(dest_x, dest_y), wt.SIZE(*self.surface_size), wt.POINT()
        blend = (ct.c_ubyte * 4)(0, 0, 255, 1)  # AC_SRC_OVER | AC_SRC_ALPHA
        if not self._update(hwnd, None, ct.byref(position), ct.byref(dimensions),
                            self.dc, ct.byref(origin), 0, blend, 2):
            raise ct.WinError(ct.get_last_error())
