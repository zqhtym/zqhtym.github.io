# -*- coding: utf-8 -*-
"""
URL 黑名单 black.txt，每行一条，不区分大小写：
    http://a.com/live    URL 里包含这段文字的都过滤（可以只写域名）
    =http://a.com/1.m3u8 只过滤这一个 URL。Step9 自动加入的是这种，不会误伤 http://a.com/1.m3u8?id=2 之类
    # 开头的是注释
"""

from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List

BLACK_FILE = Path("black.txt")


class BlackList:
    def __init__(self, lines: Iterable[str]):
        lines = [line.strip().lower() for line in lines]
        lines = [line for line in lines if line and not line.startswith('#')]
        self.exact = {line[1:].strip() for line in lines if line.startswith('=')}
        self.parts = [line for line in lines if not line.startswith('=')]

    @classmethod
    def load(cls, path=BLACK_FILE) -> 'BlackList':
        if not Path(path).exists():
            print(f"  Warning: {path} not found, skipping black filtering")
            return cls([])
        with open(path, 'r', encoding='utf-8-sig') as f:
            return cls(f)

    def __len__(self) -> int:
        return len(self.exact) + len(self.parts)

    def blocks(self, *urls: str) -> bool:
        """urls 是同一个源的几种写法（例如去掉 $ 注释之前和之后）"""
        return any(url.lower() in self.exact or any(part in url.lower() for part in self.parts) for url in urls)


def add_to_blacklist(items: List[Dict], path=BLACK_FILE) -> List[Dict]:
    """把 [{'name', 'url', 'reason', 'detail'}] 加到黑名单末尾，已经在里面的跳过。返回新加的"""
    path = Path(path)
    data = path.read_bytes().decode('utf-8') if path.exists() else ''
    newline = '\r\n' if '\r\n' in data else '\n'
    current = BlackList(data.lstrip('\ufeff').splitlines())
    added = [item for item in items if not current.blocks(item['url'])]
    if added:
        text = '' if not data or data.endswith('\n') else newline
        for item in added:
            text += f"# {date.today()} Step9 {item['name']}：{item['reason']}（{item['detail']}）{newline}={item['url']}{newline}"
        with open(path, 'ab') as f:
            f.write(text.encode('utf-8'))
    return added
