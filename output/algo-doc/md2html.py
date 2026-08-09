#!/usr/bin/env python3
"""算法说明书增强版 md → 最终自包含 HTML（business-report 版式 + SVG 图 + 示例框）。"""
import re
import sys

md = open('/Users/a1-6/Documents/projects/agent-ledger/output/algo-doc/算法说明书-技术正文-增强版.md').read()
svgs = open('/tmp/algosvgs.html').read().split('<!-- MERMAID_SVG_SPLIT -->')

# ---------- 0. 预处理：mermaid → 占位 ----------
blocks = re.findall(r'```mermaid\n(.*?)```', md, re.S)
for i, b in enumerate(blocks):
    md = md.replace(f'```mermaid\n{b}```', f'@@MERMAID_{i}@@', 1)

# ---------- 1. 行内样式 ----------
def inline(s: str) -> str:
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    return s

# ---------- 2. 块级转换 ----------
def convert_block(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # 代码块
        if stripped.startswith('```'):
            buf = []
            i += 1
            while i < n and not lines[i].strip().startswith('```'):
                buf.append(lines[i]); i += 1
            i += 1
            out.append('<pre>' + '\n'.join(buf) + '</pre>')
            continue

        # 标题
        m = re.match(r'^(#{1,4})\s+(.*)$', line)
        if m:
            lvl = len(m.group(1))
            title = inline(m.group(2).strip())
            # 【真实示例】【流程示意】已在预处理中转为占位，不会到这里
            out.append(f'<h{lvl}>{title}</h{lvl}>')
            i += 1
            continue

        # 表格
        if stripped.startswith('|'):
            rows = []
            while i < n and lines[i].strip().startswith('|'):
                rows.append(lines[i].strip()); i += 1
            # rows[1] 是分隔行
            head = [inline(c.strip()) for c in rows[0].strip('|').split('|')]
            body_rows = []
            for r in rows[2:]:
                cells = [inline(c.strip()) for c in r.strip('|').split('|')]
                body_rows.append(cells)
            h = '<thead><tr>' + ''.join(f'<th>{c}</th>' for c in head) + '</tr></thead>'
            b = '<tbody>' + ''.join(
                '<tr>' + ''.join(f'<td>{c}</td>' for c in row) + '</tr>' for row in body_rows
            ) + '</tbody>'
            out.append(f'<table>{h}{b}</table>')
            continue

        # 引用
        if stripped.startswith('>'):
            buf = []
            while i < n and lines[i].strip().startswith('>'):
                buf.append(inline(lines[i].strip().lstrip('>').strip())); i += 1
            out.append('<div class="note-box"><p>&nbsp;&nbsp;' + '<br>'.join(buf) + '</p></div>')
            continue

        # 列表（无序/有序，支持嵌套缩进简化为同层）
        if re.match(r'^\s*[-*]\s+', line):
            buf = []
            while i < n and re.match(r'^\s*[-*]\s+', lines[i]):
                buf.append('<li>' + inline(re.sub(r'^\s*[-*]\s+', '', lines[i])) + '</li>'); i += 1
            out.append('<ul>' + ''.join(buf) + '</ul>')
            continue
        if re.match(r'^\s*\d+[\.、]\s+', line):
            buf = []
            while i < n and re.match(r'^\s*\d+[\.、]\s+', lines[i]):
                buf.append('<li>' + inline(re.sub(r'^\s*\d+[\.、]\s+', '', lines[i])) + '</li>'); i += 1
            out.append('<ol>' + ''.join(buf) + '</ol>')
            continue

        # 空行
        if not stripped:
            i += 1
            continue

        # 段落（合并连续行）
        buf = [inline(line.strip())]
        i += 1
        while i < n and lines[i].strip() and not lines[i].strip().startswith(('#', '|', '```', '>', '-', '*')) \
              and not re.match(r'^\s*\d+[\.、]\s+', lines[i]):
            buf.append(inline(lines[i].strip())); i += 1
        out.append('<p>' + ' '.join(buf) + '</p>')

    return '\n'.join(out)

# ---------- 3. 特殊框：真实示例 / 流程示意 ----------
def exbox(m):
    return (f'<div class="example-box"><div class="example-title">'
            f'真实示例 · {m.group(1).strip()}</div>'
            f'{convert_block(m.group(2).strip())}</div>')
md = re.sub(r'####\s*【真实示例】\s*(.*?)\n(.*?)(?=\n####|\n##|\Z)', exbox, md, flags=re.S)

def flowbox(m):
    return (f'<div class="figure-box"><div class="figure-title">'
            f'流程示意 · {m.group(1).strip()}</div>'
            f'{convert_block(m.group(2).strip())}</div>')
md = re.sub(r'####\s*【流程示意】\s*(.*?)\n(.*?)(?=\n####|\n##|\Z)', flowbox, md, flags=re.S)

# ---------- 4. 恢复 mermaid SVG ----------
for i, svg in enumerate(svgs):
    md = md.replace(f'@@MERMAID_{i}@@', f'<div class="figure-svg">{svg}</div>', 1)

# ---------- 5. 剩余正文转换 ----------
body = convert_block(md)

# ---------- 6. 目录（从 h2 提取） ----------
toc_items = re.findall(r'<h2>(.*?)</h2>', body)
toc = '<nav class="doc-toc" aria-label="文档目录"><p class="toc-title">目 录</p><ol class="toc-list">'
for idx, t in enumerate(toc_items, 1):
    clean = re.sub(r'<[^>]+>', '', t)
    toc += f'<li><a href="#sec-{idx}">{clean}</a></li>'
toc += '</ol></nav>'

# 给 h2 加 id
body = re.sub(r'<h2>', lambda m: '<h2 id="sec-%d">' % (len(re.findall(r'<h2>', body[:m.start()])) + 1), body)

open('/tmp/final_body.html', 'w').write(body)
print('目录项:', len(toc_items), '| body 长度:', len(body))
