"""桌面像素坐标。RECT 的右、下边界不包含在工作区内。"""
from math import ceil


def clamp_position(x, y, work_area, size):
    left, top, right, bottom = work_area
    width, height = size
    return (max(left, min(round(x), right - width)),
            max(top, min(round(y), bottom - height)))


def window_size(scale, dpi, work_area, count=1):
    """按 DPI 换算逻辑尺寸；空间紧张时按整排窗口等比缩小。"""
    left, top, right, bottom = work_area
    available_w, available_h = max(1, right-left), max(1, bottom-top)
    count = max(1, count)
    factor = min(2, max(.6, scale)) * dpi / 96
    fit = max(min((available_w - 8 * (cols-1)) / (224 * cols),
                  (available_h - 8 * (ceil(count/cols)-1)) / (250 * ceil(count/cols)))
              for cols in range(1, count + 1))
    factor = min(factor, fit)
    return max(1, int(224 * factor)), max(1, int(250 * factor))


def seat_positions(ids, work_area, size, *, gap=8, saved=None):
    left, top, right, bottom = work_area
    width, height = size
    columns = max(1, (right-left+gap) // (width+gap))
    positions = {}
    for i, key in enumerate(ids):
        row, col = divmod(i, columns)
        position = (saved or {}).get(key, {})
        x = position.get("x", right - width - col * (width+gap))
        y = position.get("y", bottom - height - row * (height+gap))
        positions[key] = clamp_position(x, y, work_area, size)
    return positions


def edge_pose(x, work_area, width, threshold=12):
    if x <= work_area[0] + threshold:
        return "edge_left_peek"
    if x + width >= work_area[2] - threshold:
        return "edge_right_peek"
    return None
