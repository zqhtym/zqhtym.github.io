# -*- coding: utf-8 -*-
"""
Step9 智能检测：看画面内容，找出播放列表里名不副实的源。由 third.py 调用。

每个源取 FRAMES 帧画面，识别文字和二维码，再按三条规则判断：

1. 台标不对：台标位置识别出的是别的台（例如“湖南卫视”里播的是 CCTV5+）
2. 与同名源不一致：同名源够多时，用多数源的台标做样板，台标明显不同、也认不出本台名称的算异常
3. 扫码、加群、停播提示等字样或二维码。电视台的节目自己也会放二维码（CCTV2 的新闻角标就有），
   所以同名源里有不少也带着的，以及台标位置认得出是本台的，不算异常
   （盗播广告会盖掉整个画面，没有台标）

被判为异常的，过一会儿再取画面复查两次，每次都异常才去掉：有的台播广告时会隐藏台标、出现订购电话。
取不到画面、看不出问题的一律保留。
"""

import os
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from video_check_worker import HLS_ANY_SEGMENT, HLS_SEGMENT_REJECTED, USER_AGENT  # noqa: E402

FRAMES = 4                # 每个源取几帧
FRAME_INTERVAL = 4        # 两帧之间隔几秒（按流的时间戳）
WIDTH, HEIGHT = 1280, 720
GRAB_TIMEOUT = 30         # 单个源取帧的时长上限（秒）
RECHECK_GAPS = (600, 300) # 判为异常的，隔多少秒再查一次，每次都异常才去掉

MIN_GROUP = 5             # 同名源至少有几个能取到画面，才拿来互相比较；比对台标时还要来自这么多家服务器
MIN_AGREE = 0.6           # 至少这个比例的同名源台标一致，样板才可信
LOGO_SAME = 0.72          # 与样板的相似度：不低于它算台标一致
LOGO_OTHER = 0.6          # 低于它算台标不同；两者之间不下结论
LOGO_OBVIOUS = 0.5        # 低于它才可能进黑名单（有的官方源不带台标，得分在 0.6 上下）
MAX_PEERS_WITH_CODE = 0.25  # 同名源里超过这个比例也有二维码、扫码字样，就当作节目自带的
MAX_REMOVED = 0.3         # 去掉的超过这个比例，多半是检测环境有问题，全部不去掉

# 占位画面、盗播广告：正常节目里不会一直显示
_PLACEHOLDER_RE = re.compile(
    r'[QＱ]{1,2}群|加群|进群|入群|交流群|更新(?:直播)?列表|更新订阅|请在电视端|电视端收看|已停播|停止播出|暂停播出|频道(?:已)?(?:下线|关闭|失效)'
    r'|信号中断|暂无信号|无信号|测试源|(?:失效|异常).{0,6}更新|版权(?:原因|限制|问题)|TOKEN\s*无效|服务已停止', re.IGNORECASE)
# 其中不会自己恢复的，加入黑名单；“信号中断”“暂停播出”“版权原因”“TOKEN无效”可能是一时的，不加
_LASTING_RE = re.compile(r'群|列表|订阅|电视端|已停播|频道|测试源|更新', re.IGNORECASE)
# 扫码、推销：节目里也会有，要和同名源比较
_CODE_RE = re.compile(
    r'扫码|揭码|扫一扫|扫描.{0,4}码|二维码|公众号|加微信|微信(?:号|群|搜|扫)|(?:订购|抢购|咨询|购买|销售)(?:电话|热线)|400-?\d{3}-?\d{4}')

# 加在画面上的联系方式：台标对也算异常
_CONTACT_RE = re.compile(r'加微信|微信(?:号|群|搜)')

_SATELLITES = ('北京 天津 河北 山西 内蒙古 辽宁 吉林 黑龙江 东方 江苏 浙江 安徽 东南 江西 山东 河南 湖北 湖南 广东 广西 海南 重庆 四川 贵州 云南 '
               '西藏 陕西 甘肃 青海 宁夏 新疆 深圳 厦门 三沙 兵团 延边 康巴 农林 海峡 大湾区').split()
_SATELLITE_RE = re.compile(f"({'|'.join(sorted(_SATELLITES, key=len, reverse=True))})卫视")
_CCTV_RE = re.compile(r'CCTV[-\s·]*(4K|8K|1[0-7]|5\+|[1-9])(?!\d)', re.IGNORECASE)
_VARIANT_RE = re.compile(r'美洲|欧洲|America|Europe|US\b', re.IGNORECASE)  # CCTV4 美洲版等，节目和台标都不同
_NO_LOGO_RE = re.compile(r'春晚|周星驰|林正英')  # 点播录像、电影轮播，没有固定的台标，不做台标比对
_NOISE_RE = re.compile(r'\([^)]*\)|\[[^\]]*\]|超清|高清|超高清|咪咕|\bHD\b|\bSD\b|[\s\-_·]+', re.IGNORECASE)

# 台标在左上角，有的台在右上角。(x0, x1, y0, y1)，按 640x360 算
_CORNERS = ((16, 200, 8, 76), (440, 624, 8, 76))


# ---------------------------------------------------------------- 名称

def station_of(text: str) -> Optional[str]:
    """文字里的台：'CCTV5'、'浙江卫视'；不是央视数字频道或省级卫视时返回 None"""
    match = _CCTV_RE.search(text)
    if match:
        return 'CCTV' + match.group(1).upper()
    match = _SATELLITE_RE.search(text)
    return match.group(0) if match else None


def group_of(name: str) -> str:
    """同一个频道的不同写法归到一组：CCTV-10 (720p)、CCTV10科教 → CCTV10"""
    station = station_of(name)
    if station and not _VARIANT_RE.search(name) and not _NO_LOGO_RE.search(name):
        return station + ('4K' if re.search(r'4K', name, re.IGNORECASE) and not station.endswith('K') else '')
    return _NOISE_RE.sub('', name).lower() or name


def site_of(url: str) -> str:
    """网址属于哪一家：域名取注册的那一段，IP 取整个（不看端口）"""
    host = urlsplit(url).hostname or url
    if ':' in host or re.fullmatch(r'[\d.]+', host):
        return host
    return '.'.join(host.split('.')[-3 if re.search(r'\.(com|net|org|gov|edu)\.\w\w$', host) else -2:])


def same_station(seen: str, own: str) -> bool:
    """识别时可能少认最后一个字符：CCTV10 → CCTV1、CCTV4K → CCTV4，都不算不同"""
    return own.startswith(seen)


# ---------------------------------------------------------------- 单个源（在子进程里运行）

_ocr = None


def _init_worker():
    global _ocr
    import cv2
    from rapidocr_onnxruntime import RapidOCR
    cv2.setNumThreads(1)
    _ocr = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1, det_limit_type='max', det_limit_side_len=960)


def grab(url: str, any_segment: bool = False) -> List[np.ndarray]:
    """取画面；打不开时返回空列表"""
    cmd = ['ffmpeg', '-hide_banner', '-nostats', '-loglevel', 'error', '-threads', '1',
           '-user_agent', USER_AGENT, '-rw_timeout', '10000000', *(HLS_ANY_SEGMENT if any_segment else []),
           '-i', url, '-map', '0:v:0',
           '-vf', f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{FRAME_INTERVAL})',scale={WIDTH}:{HEIGHT}",
           '-fps_mode', 'passthrough', '-frames:v', str(FRAMES), '-f', 'rawvideo', '-pix_fmt', 'bgr24', 'pipe:1']
    size = WIDTH * HEIGHT * 3
    frames, errors = [], []
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
    reader.start()
    timer = threading.Timer(GRAB_TIMEOUT, proc.kill)
    timer.start()
    try:
        while len(frames) < FRAMES:
            data = proc.stdout.read(size)
            if len(data) < size:
                break
            frames.append(np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 3))
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        reader.join(5)
        proc.stdout.close()
    if not frames and not any_segment and HLS_SEGMENT_REJECTED in b''.join(errors).decode('utf-8', 'ignore'):
        return grab(url, True)
    return frames


def _corner_edges(frame: np.ndarray) -> np.ndarray:
    """两个角的边缘图，形状 (2, 68, 184)"""
    import cv2
    gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (640, 360), interpolation=cv2.INTER_AREA)
    out = []
    for x0, x1, y0, y1 in _CORNERS:
        part = gray[y0:y1, x0:x1].astype(np.float32)
        edge = np.hypot(cv2.Sobel(part, cv2.CV_32F, 1, 0), cv2.Sobel(part, cv2.CV_32F, 0, 1))
        out.append(cv2.GaussianBlur(np.minimum(edge, 200), (0, 0), 1.2))
    return np.stack(out).astype(np.uint8)


def _read_text(frame: np.ndarray) -> Tuple[List[str], str]:
    """返回 (所有文字, 台标位置的文字)。台标常被认成几块（“CCTV”“5”），同一行挨着的拼起来"""
    result, _ = _ocr(frame, use_cls=False)
    boxes = [(b[0][0], b[0][1], b[2][0], b[2][1], text) for b, text, _ in (result or [])]
    top = sorted((b for b in boxes if b[3] < HEIGHT * 0.2 and (b[2] < WIDTH * 0.4 or b[0] > WIDTH * 0.65)), key=lambda b: b[0])
    logo, last = '', None
    for b in top:
        near = last is not None and b[0] - last[2] < 40 and abs(b[1] - last[1]) < 30
        logo += ('' if near or not logo else ' | ') + b[4]
        last = b
    return [b[4] for b in boxes], logo


def _qr_count(frame: np.ndarray) -> int:
    """能解出内容的二维码个数（只看形状会误报）"""
    import cv2
    try:
        ok, texts, _, _ = cv2.QRCodeDetector().detectAndDecodeMulti(frame)
        return sum(bool(t) for t in texts) if ok else 0
    except cv2.error:
        return 0


def inspect(url: str, keep_edges: bool) -> Dict:
    """看一个源的画面"""
    frames = grab(url)
    info = {'frames': len(frames), 'time': time.time(), 'texts': [], 'logos': [], 'codes': 0, 'edges': None}
    if not frames:
        return info
    # 识字较慢：先看最后一帧，有可疑内容才看第一帧
    picked = [frames[-1]] + ([frames[0]] if len(frames) > 1 else [])
    for frame in picked:
        texts, logo = _read_text(frame)
        code = _qr_count(frame)
        info['texts'].append(texts)
        info['logos'].append(logo)
        info['codes'] += bool(code)
        joined = ' '.join(texts)
        if not (keep_edges or code or _PLACEHOLDER_RE.search(joined) or _CODE_RE.search(joined) or station_of(logo)):
            break
    if keep_edges:
        info['edges'] = [_corner_edges(f) for f in frames]
    return info


# ---------------------------------------------------------------- 判断

def _in_every_frame(info: Dict, pattern) -> Optional[str]:
    """每一帧看过的画面里都有这类字样时，返回找到的字样"""
    found = [pattern.search(' '.join(texts)) for texts in info['texts']]
    return found[0].group(0) if found and all(found) else None


def has_code(info: Dict) -> Optional[str]:
    """画面上一直有二维码或扫码、推销字样"""
    text = _in_every_frame(info, _CODE_RE)
    if text:
        return text
    return '二维码' if info['texts'] and info['codes'] == len(info['texts']) else None


def _is_relay_time(when: float) -> bool:
    """北京时间 19:00 前后各台转播新闻联播，画面上是央视的台标"""
    beijing = datetime.fromtimestamp(when, timezone.utc) + timedelta(hours=8)
    return 18 * 60 + 55 <= beijing.hour * 60 + beijing.minute <= 19 * 60 + 40


class LogoTemplate:
    """用同名源的多数做出的台标样板"""

    def __init__(self, infos: List[Dict]):
        self.valid = False
        usable = [i for i in infos if i['edges'] and len(i['edges']) >= 2]
        if len(usable) < MIN_GROUP:
            return
        best = 0.0
        for corner in range(len(_CORNERS)):
            # 一个源里每帧都在的边缘才是台标；各源取中位数，个别异常的源不影响样板
            steady = [np.min([e[corner] for e in i['edges']], axis=0).astype(np.float32) for i in usable]
            median = np.median([(s - s.mean()) / (s.std() + 3) for s in steady], axis=0)
            ys, xs = np.where(median > max(0.8, median.max() * 0.35))
            if len(xs) < 30:
                continue
            y0, y1 = max(ys.min() - 3, 0), ys.max() + 4
            x0, x1 = max(xs.min() - 3, 0), xs.max() + 4
            patch = median[y0:y1, x0:x1].astype(np.float32)
            if min(patch.shape) < 12:
                continue
            agree = np.mean([self._match(i, corner, patch) >= LOGO_SAME for i in usable])
            if agree >= MIN_AGREE and agree > best:
                best, self.corner, self.patch, self.valid = agree, corner, patch, True

    @staticmethod
    def _match(info: Dict, corner: int, patch: np.ndarray) -> float:
        import cv2
        scores = []
        for edges in info['edges']:
            image = cv2.copyMakeBorder(edges[corner].astype(np.float32), 8, 8, 8, 8, cv2.BORDER_REPLICATE)
            scores.append(float(cv2.matchTemplate(image, patch, cv2.TM_CCOEFF_NORMED).max()))
        return max(scores)

    def score(self, info: Dict) -> Optional[float]:
        """与样板的相似度；没有可信的样板或画面不够时返回 None"""
        if not self.valid or not info['edges'] or len(info['edges']) < 2:
            return None
        return self._match(info, self.corner, self.patch)


def _shows_own_name(name: str, info: Dict) -> bool:
    """每一帧的台标位置都认得出是本台"""
    station, plain = station_of(name), _NOISE_RE.sub('', name).lower()

    def shows(logo: str) -> bool:
        if station:
            seen = station_of(logo)
            return bool(seen) and same_station(seen, station)
        text, size = _NOISE_RE.sub('', logo).lower(), len(plain)
        # 识别时常认错一个字（睛彩篮球 → 晴彩篮球）
        return size >= 3 and any(sum(a != b for a, b in zip(plain, text[i:i + size])) <= (size >= 4)
                                 for i in range(len(text) - size + 1))
    return bool(info['logos']) and all(shows(logo) for logo in info['logos'])


def judge(name: str, info: Dict, template: Optional[LogoTemplate], peers_with_code: Optional[float]) -> Optional[Tuple[str, str]]:
    """返回 (原因, 说明)；没有问题或看不出来时返回 None。peers_with_code 是同名源里也带着扫码内容的比例，同名源太少时为 None"""
    if not info['frames']:
        return None
    text = _in_every_frame(info, _PLACEHOLDER_RE)
    if text:
        return '占位或广告画面', text
    own = station_of(name)
    seen = [station_of(logo) for logo in info['logos']]
    is_own = bool(own) and any(s and same_station(s, own) for s in seen)
    score = template.score(info) if template else None
    if own and not is_own and len(seen) >= 2 and seen[0] and seen[0] == seen[1] and (score is None or score < LOGO_SAME):
        relay = seen[0].startswith('CCTV') and own.endswith('卫视') and _is_relay_time(info['time'])
        if not relay:
            return '台标不对', f'画面是 {seen[0]}'
    code = has_code(info)
    if code and (peers_with_code or 0) <= MAX_PEERS_WITH_CODE:
        # 只有二维码、没有字样的，没有同名源可比时看不出是不是节目自带的
        unsure = code == '二维码' and peers_with_code is None
        own_logo = (score is not None and score >= LOGO_SAME) or _shows_own_name(name, info)
        if not unsure and (_in_every_frame(info, _CONTACT_RE) or not own_logo):
            return '扫码或推销', code
    if score is not None and score < LOGO_OTHER and not is_own:
        return '与同名源不一致', f'台标相似度 {score:.2f}'
    return None


def is_obvious(item: Dict, removed_before: bool) -> bool:
    """明显异常，可以加入黑名单。item 是 find_abnormal 返回的一项；removed_before 表示前几天也因为台标被去掉过"""
    reason, detail = item['reason'], item['detail']
    if reason == '占位或广告画面':
        return bool(_LASTING_RE.search(detail))
    if reason == '台标不对':
        # 遇到大事，卫视会长时间转播央视：隔天还是这样才算
        relay = 'CCTV' in detail and group_of(item['name']).endswith('卫视')
        return removed_before or not relay
    # 只是台标不像、认不出是哪个台的，差得多、隔天还是这样才算；推销广告每天同一时间都可能播，不算
    return reason == '与同名源不一致' and removed_before and float(detail.split()[-1]) < LOGO_OBVIOUS


# ---------------------------------------------------------------- 调度

def _inspect_all(tasks: List[Tuple[str, bool]], workers: int, deadline: float, label: str) -> Dict[str, Dict]:
    """并发看画面。到 deadline 就不再开始新的；返回 {url: info}"""
    results: Dict[str, Dict] = {}
    batch_size = workers * 25
    for start in range(0, len(tasks), batch_size):
        if time.time() > deadline:
            print(f"⏱️ {label}: 时间到，剩下 {len(tasks) - start} 个不检测，予以保留", flush=True)
            break
        batch = tasks[start:start + batch_size]
        if start == 0:
            pool = ProcessPoolExecutor(workers, initializer=_init_worker)
        futures = {pool.submit(inspect, url, keep): url for url, keep in batch}
        broken = False
        for future in as_completed(futures):
            try:
                results[futures[future]] = future.result()
            except BrokenProcessPool:
                broken = True
            except Exception as e:
                print(f"⚠️ 看不了 {futures[future]}: {e}")
        if broken:  # 个别画面让子进程崩溃：换一批新的子进程接着做，这一批没有结果的保留
            pool.shutdown(wait=False, cancel_futures=True)
            pool = ProcessPoolExecutor(workers, initializer=_init_worker)
        done = min(start + batch_size, len(tasks))
        print(f"🔎 {label}: {done}/{len(tasks)}，取到画面 {sum(i['frames'] > 0 for i in results.values())} 个", flush=True)
    if tasks and results:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def find_abnormal(channels: List[Dict], workers: int, minutes: float) -> List[Dict]:
    """channels: [{'name', 'url'}]，排在前面的先检测。返回要去掉的 [{'name', 'url', 'reason', 'detail'}]"""
    started = time.time()
    names = {c['url']: c['name'] for c in channels}
    groups: Dict[str, List[str]] = defaultdict(list)
    for c in channels:
        groups[group_of(c['name'])].append(c['url'])
    group_name = {url: key for key, urls in groups.items() for url in urls}

    def needs_edges(url: str) -> bool:
        return len(groups[group_name[url]]) >= MIN_GROUP

    first = _inspect_all([(c['url'], needs_edges(c['url'])) for c in channels], workers, started + minutes * 60 * 0.8, '第一次')

    templates: Dict[str, LogoTemplate] = {}
    with_code: Dict[str, Optional[float]] = {}
    for key, urls in groups.items():
        infos = [first[u] for u in urls if u in first and first[u]['frames']]
        # 一家服务器常有好几个网址，至少要有 MIN_GROUP 家，否则等于它一家说了算
        sites = {site_of(u) for u in urls if u in first and first[u]['frames']}
        templates[key] = LogoTemplate(infos if len(sites) >= MIN_GROUP and not _NO_LOGO_RE.search(key) else [])
        with_code[key] = sum(has_code(i) is not None for i in infos) / len(infos) if len(infos) >= MIN_GROUP else None

    def verdict(url: str, info: Dict):
        key = group_name[url]
        return judge(names[url], info, templates[key], with_code[key])

    suspects = [(url, v) for url, v in ((u, verdict(u, i)) for u, i in first.items()) if v]
    seen_frames = sum(i['frames'] > 0 for i in first.values())
    print(f"📋 第一次: 取到画面 {seen_frames} / {len(channels)} 个，可疑 {len(suspects)} 个，"
          f"有台标样板的频道 {sum(t.valid for t in templates.values())} 个")
    if not suspects:
        return []

    last = first
    for gap in RECHECK_GAPS:
        wait = max(last[url]['time'] for url, _ in suspects) + gap - time.time()
        if wait > 0:
            print(f"⏱️ 等 {wait:.0f} 秒后复查，排除正好在播广告的", flush=True)
            time.sleep(wait)
        last = _inspect_all([(url, needs_edges(url)) for url, _ in suspects], workers, started + minutes * 60, '复查')
        suspects = [(url, v) for url, v in ((u, verdict(u, i)) for u, i in last.items()) if v]
        print(f"📋 复查后仍然异常 {len(suspects)} 个", flush=True)
        if not suspects:
            return []
    removed = [{'name': names[url], 'url': url, 'reason': v[0], 'detail': v[1]} for url, v in suspects]
    if len(removed) > seen_frames * MAX_REMOVED:
        print(f"⚠️ 异常的超过 {MAX_REMOVED:.0%}，多半是检测环境有问题，本次全部保留")
        return []
    return removed


def worker_count() -> int:
    default = 12 if os.environ.get('GITHUB_ACTIONS') else max(2, (os.cpu_count() or 4) // 2)
    return int(os.environ.get('STEP9_WORKERS', default))
