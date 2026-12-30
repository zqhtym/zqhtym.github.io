# -*- coding: utf-8 -*-
"""
增量检测：记住每个源以往的检测结果，每次只检测存活的源和新增的源。

记录在 output/source_state.csv，每个 URL 一行：
    resource_name,url,checked,last_ok,fails
    checked 最近一次检测的日期；last_ok 最近一次通过测速的日期（从未通过时为空）；
    fails   最近连续失败的次数，0 表示最近一次通过

每次检测：
1. 新增的源：记录里没有的。
2. 存活的源：最近一次通过的，以及连续失败还不到 ALIVE_FAILS / NEVER_FAILS 次的。
   直播源时好时坏：按 2026 年 8～12 月的结果，上次通过、这次失败的，下一次有 47% 又能通过。
   最近一次通过、但来源列表里已经没有了的，也继续检测，直到有一次不通过。
3. 失效的源：每次抽查其中最久没检测的 1/DEAD_ROTATION，恢复了的重新算作存活。
   完全不查的话，几周以后会漏掉四分之一以上能用的源；抽查以后漏 5%～7%。

没有记录文件，或者设置了环境变量 FULL_CHECK=1 时，检测全部。
"""

import os
import zlib
from datetime import date, timedelta
from pathlib import Path

from utils.step_io import read_csv_rows, write_csv_rows

STATE_FILE = Path("output/source_state.csv")
STATE_HEADER = ['resource_name', 'url', 'checked', 'last_ok', 'fails']

ALIVE_FAILS = 4       # 曾经通过的源，连续失败这么多次算失效
NEVER_FAILS = 2       # 从未通过的源，连续失败这么多次算失效
DEAD_ROTATION = 8     # 失效的源每次抽查 1/8，每周两次时约 4 周轮完一遍
FORGET_DAYS = 90      # 这么多天没检测过的，是来源里早已没有的失效源，删掉记录


def is_full_check():
    return os.environ.get('FULL_CHECK', '').strip().lower() in ('1', 'true', 'yes')


class SourceState:
    def __init__(self, records=None):
        self.records = records or {}  # {url: {'name', 'checked', 'last_ok', 'fails'}}

    @classmethod
    def load(cls, path=STATE_FILE):
        if not Path(path).exists():
            return cls()
        return cls({
            row[1]: {'name': row[0], 'checked': row[2], 'last_ok': row[3], 'fails': int(row[4])}
            for row in read_csv_rows(path) if len(row) >= 5
        })

    def save(self, path=STATE_FILE, today=None):
        oldest = str((today or date.today()) - timedelta(days=FORGET_DAYS))
        self.records = {u: r for u, r in self.records.items() if r['checked'] >= oldest}
        # 按 URL 排序，git 里每次只有变化的行不同
        write_csv_rows(path, STATE_HEADER, (
            [r['name'], u, r['checked'], r['last_ok'], r['fails']] for u, r in sorted(self.records.items())
        ))

    def passed_last_time(self, url):
        return url in self.records and self.records[url]['fails'] == 0

    def is_dead(self, url):
        r = self.records.get(url)
        return bool(r) and r['fails'] >= (ALIVE_FAILS if r['last_ok'] else NEVER_FAILS)

    def missing_alive(self, known_urls):
        """最近一次通过、但这次来源里没有的源：[(名称, url)]"""
        return [(r['name'], u) for u, r in self.records.items() if r['fails'] == 0 and u not in known_urls]

    def select(self, resources):
        """从 [(名称, url)] 里挑出这次要检测的，返回 (挑出的, 各类数量)"""
        dead = [url for _, url in resources if self.is_dead(url)]
        # 最久没检测的排在前面；同一天的按 CRC32 打散，不集中抽到同一个来源
        dead.sort(key=lambda u: (self.records[u]['checked'], zlib.crc32(u.encode('utf-8'))))
        quota = len(dead) if is_full_check() else -(-len(dead) // DEAD_ROTATION)
        skipped = set(dead[quota:])
        selected = [(name, url) for name, url in resources if url not in skipped]
        new = sum(url not in self.records for _, url in resources)
        return selected, {'新增': new, '存活': len(selected) - new - quota,
                          '抽查失效的': quota, '跳过失效的': len(skipped)}

    def update(self, tested, passed_urls, today=None):
        """记录这次的结果。tested 是 [(名称, url)]"""
        today = str(today or date.today())
        for name, url in tested:
            old = self.records.get(url, {'last_ok': '', 'fails': 0})
            ok = url in passed_urls
            self.records[url] = {'name': name, 'checked': today, 'last_ok': today if ok else old['last_ok'],
                                 'fails': 0 if ok else old['fails'] + 1}
