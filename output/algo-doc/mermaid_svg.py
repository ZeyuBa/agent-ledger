#!/usr/bin/env python3
"""mermaid flowchart(TD/LR) → 内联 SVG 轻量渲染器（零依赖，中文友好）。

支持语法子集：
- 节点: A[矩形文本] B{判断} C((圆形)) D[含<br/>多行]
- 边:   A --> B ; A -- label --> B ; A -->|label| B
布局：按 BFS 分层；TD 层纵向排列，LR 层横向排列。
"""
import re
import sys
from pathlib import Path

# ---- business-modern 配色 ----
C_PRIMARY = "#1565C0"
C_SECONDARY = "#0288D1"
C_TEXT = "#212121"
C_SURFACE = "#F5F7FA"
C_DIVIDER = "#E0E0E0"
C_HEADING = "#1A237E"
FONT = '"PingFang SC","Microsoft YaHei",sans-serif'

# 节点定义: ID[文本] / ID{文本} / ID((文本))
NODE_DEF_RE = re.compile(
    r"([A-Za-z0-9_]+)\s*"
    r"(\[[^\]]*\]|\{[^{}]*\}|\(\([^()]*\)\))"
)
# 边: ID -- label --> ID 或 ID --> ID 或 ID -->|label| ID
EDGE_RE = re.compile(
    r"([A-Za-z0-9_]+)\s*--(?:\|([^|]*)\||([^>-]*))?-->\s*([A-Za-z0-9_]+)"
)


def parse(text: str) -> tuple[dict, list]:
    """返回 (nodes: {id: {shape,label}}, edges: [(src,dst,label)])。

    支持"节点与边同行"写法（A[文本] --> B{判断}）。
    两遍扫描：先全局收集节点定义；再逐行按箭头左右最近"已定义节点"归属源/目标。
    """
    nodes: dict[str, dict] = {}
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and not ln.strip().startswith(("flowchart", "graph"))]

    # 第一遍：全部节点定义
    for line in lines:
        for m in NODE_DEF_RE.finditer(line):
            nid, body = m.group(1), m.group(2)
            if nid in nodes:
                continue
            if body.startswith("{"):
                nodes[nid] = {"shape": "diamond", "label": body[1:-1]}
            elif body.startswith("(("):
                nodes[nid] = {"shape": "circle", "label": body[2:-2]}
            else:
                nodes[nid] = {"shape": "rect", "label": body[1:-1]}

    # 第二遍：边（箭头左右找最近已定义节点）
    id_re = re.compile(r"[A-Za-z0-9_]+")
    arrow_re = re.compile(r"--\|([^|]*)\|-->|--([^-]*?)-->|-->")
    edges: list[tuple[str, str, str]] = []
    for line in lines:
        for am in arrow_re.finditer(line):
            label = (am.group(1) or am.group(2) or "").strip()
            left_toks = id_re.findall(line[: am.start()])
            right_toks = id_re.findall(line[am.end():])
            src = next((t for t in reversed(left_toks) if t in nodes), None)
            dst = next((t for t in right_toks if t in nodes), None)
            if src and dst:
                edges.append((src, dst, label))
    return nodes, edges


def layout(nodes: dict, edges: list, direction: str):
    """BFS 分层：返回 {nid: (layer_idx, order_in_layer)}；未连通节点放第 0 层末尾。"""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for s, d, _ in edges:
        if s in adj:
            adj[s].append(d)
    layer: dict[str, int] = {}
    order: dict[str, int] = {}
    # 根 = 无入边的节点
    indeg = {n: 0 for n in nodes}
    for s, d, _ in edges:
        indeg[d] = indeg.get(d, 0) + 1
    roots = [n for n in nodes if indeg[n] == 0] or list(nodes)
    # BFS
    queue = [(r, 0) for r in roots]
    for n in roots:
        layer.setdefault(n, 0)
    visited = set(roots)
    qi = 0
    while qi < len(queue):
        n, l = queue[qi]; qi += 1
        for nb in adj.get(n, []):
            if nb not in visited:
                visited.add(nb)
                layer[nb] = l + 1
                queue.append((nb, l + 1))
    # 未达节点兜底
    for n in nodes:
        if n not in layer:
            layer[n] = 0
    # 层内排序（按原始出现顺序）
    by_layer: dict[int, list[str]] = {}
    for n in nodes:
        by_layer.setdefault(layer[n], []).append(n)
    for l in by_layer:
        for i, n in enumerate(by_layer[l]):
            order[n] = i
    return layer, order


def text_width(label: str) -> float:
    """估算文本像素宽（中文按 14px/字，ASCII 按 8px/字）。"""
    w = 0.0
    for ch in label:
        w += 14.0 if ord(ch) > 0x2E80 else 8.0
    return w


def render_svg(nodes, edges, direction="TD") -> str:
    layer, order = layout(nodes, edges, direction)
    max_layer = max(layer.values()) + 1
    max_order = max(order.values()) + 1 if order else 1

    PAD_X, PAD_Y = 26, 18
    W, H = 240.0, 44.0
    DX, DY = 60.0, 70.0
    DIA_W, DIA_H = 260.0, 64.0
    CIRC_R = 22.0

    pos: dict[str, tuple[float, float]] = {}
    sizes: dict[str, tuple[float, float]] = {}
    for n in nodes:
        shape = nodes[n]["shape"]
        label = nodes[n]["label"]
        if "<br/>" in label:
            lines = label.split("<br/>")
            tw = max(text_width(ln) for ln in lines)
            th = len(lines) * 18 + 12
        else:
            tw = text_width(label)
            th = 32
        if shape == "diamond":
            w, h = max(tw + 60, DIA_W), max(th + 26, DIA_H)
        elif shape == "circle":
            w = h = max(tw + 24, CIRC_R * 2)
        else:
            w, h = max(tw + PAD_X * 2, W), max(th + PAD_Y, H)
        sizes[n] = (w, h)
        # 位置：TD 时 x 按层内序、y 按层；LR 时反之
        if direction == "LR":
            x = layer[n] * (W + DX)
            y = order[n] * (H + DY)
        else:
            x = order[n] * (W + DX)
            y = layer[n] * (H + DY)
        pos[n] = (x, y)

    # 画布尺寸
    max_x = max(pos[n][0] + sizes[n][0] for n in nodes)
    max_y = max(pos[n][1] + sizes[n][1] for n in nodes)
    W_ = max_x + 40
    H_ = max_y + 40

    parts = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W_:.0f} {H_:.0f}" '
        f'width="100%" style="max-width:{min(W_, 900):.0f}px;height:auto;font-family:{FONT};">'
    )
    parts.append(f'<rect x="0" y="0" width="{W_:.0f}" height="{H_:.0f}" fill="#FFFFFF"/>')

    # 边（先画，节点压上）
    for s, d, label in edges:
        if s not in pos or d not in pos:
            continue
        x1, y1 = pos[s]; w1, h1 = sizes[s]
        x2, y2 = pos[d]; w2, h2 = sizes[d]
        if direction == "LR":
            sx, sy = x1 + w1, y1 + h1 / 2
            ex, ey = x2, y2 + h2 / 2
            mx = (sx + ex) / 2
            path = f"M{sx:.1f},{sy:.1f} C {mx:.1f},{sy:.1f} {mx:.1f},{ey:.1f} {ex:.1f},{ey:.1f}"
            ang = 0
        else:
            sx, sy = x1 + w1 / 2, y1 + h1
            ex, ey = x2 + w2 / 2, y2
            my = (sy + ey) / 2
            path = f"M{sx:.1f},{sy:.1f} C {sx:.1f},{my:.1f} {ex:.1f},{my:.1f} {ex:.1f},{ey:.1f}"
            ang = 90
        parts.append(
            f'<path d="{path}" fill="none" stroke="{C_DIVIDER}" stroke-width="1.6"/>'
        )
        # 箭头
        if direction == "LR":
            parts.append(
                f'<polygon points="{ex:.1f},{ey:.1f} {ex-9:.1f},{ey-4.5:.1f} {ex-9:.1f},{ey+4.5:.1f}" fill="{C_DIVIDER}"/>'
            )
        else:
            parts.append(
                f'<polygon points="{ex:.1f},{ey:.1f} {ex-4.5:.1f},{ey-9:.1f} {ex+4.5:.1f},{ey-9:.1f}" fill="{C_DIVIDER}"/>'
            )
        if label:
            lx, ly = (mx, sy - 8) if direction == "LR" else (sx + 8, my)
            parts.append(
                f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="11" fill="{C_SECONDARY}" '
                f'text-anchor="middle">{label}</text>'
            )

    # 节点
    for n in nodes:
        x, y = pos[n]; w, h = sizes[n]
        shape = nodes[n]["shape"]
        label = nodes[n]["label"]
        if shape == "diamond":
            cx, cy = x + w / 2, y + h / 2
            pts = f"{cx},{y} {x + w},{cy} {cx},{y + h} {x},{cy}"
            parts.append(
                f'<polygon points="{pts}" fill="{C_SURFACE}" stroke="{C_PRIMARY}" stroke-width="1.6"/>'
            )
        elif shape == "circle":
            cx, cy = x + w / 2, y + h / 2
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{w/2:.1f}" fill="{C_SURFACE}" '
                f'stroke="{C_PRIMARY}" stroke-width="1.6"/>'
            )
        else:
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="8" '
                f'fill="{C_SURFACE}" stroke="{C_PRIMARY}" stroke-width="1.6"/>'
            )
        # 文本（支持 <br/> 多行）
        lines = label.split("<br/>")
        if shape == "diamond":
            cx = x + w / 2
            start_y = y + h / 2 - (len(lines) - 1) * 9
        else:
            cx = x + w / 2
            start_y = y + h / 2 - (len(lines) - 1) * 9
        for i, ln in enumerate(lines):
            parts.append(
                f'<text x="{cx:.1f}" y="{start_y + i * 18:.1f}" font-size="12.5" fill="{C_TEXT}" '
                f'text-anchor="middle" font-weight="500">{ln}</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts)


def main():
    src = Path(sys.argv[1])
    out = Path(sys.argv[2])
    text = src.read_text(encoding="utf-8")
    # 取全部 mermaid 块
    blocks = re.findall(r"```mermaid\n(.*?)```", text, re.S)
    svgs = []
    for i, b in enumerate(blocks, 1):
        direction = "LR" if re.match(r"^\s*flowchart\s+LR", b) else "TD"
        nodes, edges = parse(b)
        svgs.append(render_svg(nodes, edges, direction))
    out.write_text("\n<!-- MERMAID_SVG_SPLIT -->\n".join(svgs), encoding="utf-8")
    print(f"渲染 {len(svgs)} 张图 → {out}")


if __name__ == "__main__":
    main()
