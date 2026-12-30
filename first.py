#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV Resource Processing Pipeline - Step1 ~ Step5
  Step1: 加载 resources.m3u / resources.txt / resources_remote.txt 中的所有资源
  Step2: 拆开“url1#url2”多源写法，按 black.txt 过滤，去掉 URL 中 $ 之后的注释
  Step3: 只保留名称能匹配 name_filtering_rules.txt 的频道，并按 URL 去重，
         再挑出这次要检测的：存活的源、新增的源，以及抽查一部分失效的源（规则见 utils/source_state.py）
  Step4: 404 检测
  Step5: 测速（>= 0.2 MB/s 保留）

任何一步出错或结果骤降都会以非 0 状态退出，不会用坏结果覆盖上一次的结果。
"""

import sys
import io
import time
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')

import asyncio
import aiohttp
import codecs
import multiprocessing
import re
import requests
from datetime import datetime
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor, TimeoutError as FutureTimeoutError
from multiprocessing import Manager
from functools import partial
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from utils.blacklist import BlackList
from utils.name_rules import NameRules
from utils.source_state import SourceState, is_full_check
from utils.step_io import (
    check_count_drop,
    check_pass_rate,
    format_duration,
    read_csv_rows,
    write_csv_rows,
)

CSV_HEADER = ['resource_name', 'url']

# 通过率下限，低于它视为检测环境异常（正常时 Step4、Step5 都在 50% 左右）
STEP4_MIN_PASS_RATE = 0.2
STEP5_MIN_PASS_RATE = 0.2
# 上次通过的源，这次仍然通过的比例下限（正常时在 87% 左右）
ALIVE_MIN_PASS_RATE = 0.5

# “http://a#http://b” 是一行写多个源
_MULTI_URL_RE = re.compile(r'#(?=https?://)', re.IGNORECASE)
# $ 后面出现这些字符时，$ 是 URL 的一部分（如 LIVE$BFM_LYON/index.m3u8），不是注释
_URL_TAIL_RE = re.compile(r'[/&=]')

CHECK_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': '*/*',
    'Accept-Language': 'en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1'
}

def decode_unicode_escapes(text):
    """
    Enhanced Unicode escape decoder with multiple fallback strategies
    Handles complex cases including nested escapes, partial decoding, and malformed sequences
    """
    if not text:
        return text

    # Step 1: Fix double backslash issues
    if '\\\\u' in text:
        text = text.replace('\\\\u', r'\u')

    # Step 2: Try multiple decoding strategies
    strategies = [
        # Strategy 1: Direct codecs.decode
        lambda t: codecs.decode(t, 'unicode_escape'),
        
        # Strategy 2: Manual regex with error handling
        lambda t: _manual_unicode_decode(t),
        
        # Strategy 3: Iterative decoding for nested cases
        lambda t: _iterative_unicode_decode(t),
        
        # Strategy 4: Aggressive pattern matching
        lambda t: _aggressive_unicode_decode(t)
    ]
    
    for strategy in strategies:
        try:
            decoded = strategy(text)
            if decoded != text:  # If something changed
                # Verify the result is reasonable
                if _is_valid_decoded_text(decoded):
                    return decoded
        except:
            continue
    
    # Step 3: If all strategies fail, try partial decoding
    return _partial_unicode_decode(text)

def _manual_unicode_decode(text):
    """Manual Unicode decoding with robust error handling"""
    unicode_pattern = re.compile(r'\\u([0-9a-fA-F]{4})')
    
    def replace_unicode(match):
        try:
            char_code = int(match.group(1), 16)
            return chr(char_code)
        except:
            return match.group(0)  # Keep original if invalid
    
    return unicode_pattern.sub(replace_unicode, text)

def _iterative_unicode_decode(text):
    """Iterative decoding for nested Unicode escapes"""
    max_iterations = 5
    current = text
    
    for i in range(max_iterations):
        if '\\u' not in current:
            break
        try:
            new_current = codecs.decode(current, 'unicode_escape')
            if new_current == current:  # No change, break
                break
            current = new_current
        except:
            # Try manual decode for this iteration
            current = _manual_unicode_decode(current)
    
    return current

def _aggressive_unicode_decode(text):
    """Aggressive pattern matching for various Unicode formats"""
    # Handle various Unicode escape patterns
    patterns = [
        (r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16))),  # Standard
        (r'\\U([0-9a-fA-F]{8})', lambda m: chr(int(m.group(1), 16))),  # Extended
        (r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16))),  # Hex
    ]
    
    result = text
    for pattern, converter in patterns:
        try:
            result = re.sub(pattern, converter, result)
        except:
            continue
    
    return result

def _is_valid_decoded_text(text):
    """Check if decoded text is valid and reasonable"""
    # Check for control characters (except common ones)
    control_chars = sum(1 for c in text if ord(c) < 32 and c not in '\t\n\r')
    if control_chars > len(text) * 0.1:  # More than 10% control chars
        return False
    
    # Check for excessive Unicode escapes remaining
    unicode_ratio = text.count('\\u') / max(len(text), 1)
    if unicode_ratio > 0.05:  # More than 5% Unicode escapes
        return False
    
    return True

def _partial_unicode_decode(text):
    """Partial decoding for problematic cases"""
    unicode_pattern = re.compile(r'\\u([0-9a-fA-F]{4})')
    
    def safe_replace(match):
        try:
            char_code = int(match.group(1), 16)
            char = chr(char_code)
            # Only replace if it's a printable character
            if char.isprintable() or ord(char) >= 0x4e00:  # Printable or Chinese
                return char
        except:
            pass
        return match.group(0)  # Keep original if problematic
    
    return unicode_pattern.sub(safe_replace, text)

def convert_to_simplified_chinese(text):
    """
    Convert Traditional Chinese to Simplified Chinese
    """
    if not text:
        return text
    
    # Traditional to Simplified Chinese mapping
    trad_to_simp = {
        'CCTV': 'CCTV',
        'CCTV': 'CCTV',
    }
    
    # Apply conversions
    for trad, simp in trad_to_simp.items():
        text = text.replace(trad, simp)
    
    return text

def validate_chinese_decoding(text, original_text):
    """
    Enhanced validation with tolerance for partial decoding
    Returns: (is_valid, fixed_text, validation_details)
    """
    if not text:
        return True, text, "Empty text"
    
    validation_details = []
    unicode_escapes_before = original_text.count('\\u')
    unicode_escapes_after = text.count('\\u')
    
    # ENHANCED: Allow partial decoding with tolerance
    if unicode_escapes_after > 0:
        # Calculate decoding success rate
        if unicode_escapes_before > 0:
            success_rate = (unicode_escapes_before - unicode_escapes_after) / unicode_escapes_before
            validation_details.append(f"Decoding success rate: {success_rate:.1%}")
            
            # Accept if more than 80% decoded OR reasonable number remaining
            if success_rate >= 0.8 or unicode_escapes_after <= 3:
                validation_details.append(f"Unicode escapes mostly decoded: {unicode_escapes_before - unicode_escapes_after}/{unicode_escapes_before}")
                # Don't fail immediately, continue to other checks
            else:
                validation_details.append(f"Unicode escapes remaining: {unicode_escapes_after}")
                return False, text, f"FAILED: Low decoding success rate: {success_rate:.1%}"
        else:
            # No Unicode escapes originally, but some appeared (shouldn't happen)
            return False, text, f"FAILED: Unexpected Unicode escapes: {unicode_escapes_after}"
    
    # Check if Unicode escapes were successfully decoded
    if unicode_escapes_before > 0 and unicode_escapes_after == 0:
        validation_details.append(f"Unicode escapes fully decoded: {unicode_escapes_before}")
    
    # Check for Chinese characters (this is good)
    chinese_chars = sum(1 for char in text if '\u4e00' <= char <= '\u9fff')
    if chinese_chars > 0:
        validation_details.append(f"Chinese chars found: {chinese_chars}")
    
    # Check for common encoding issues (these are bad)
    encoding_issues = ['å', 'ä', 'ö', 'Ã', 'Â', 'â', '¬', '¦', '§', '¨']
    found_issues = [char for char in encoding_issues if char in text]
    if found_issues:
        validation_details.append(f"Encoding issues found: {found_issues}")
        # Don't fail immediately, just log it
    
    # ENHANCED: More flexible validation
    # Consider it valid if:
    # 1. No Unicode escapes remaining, OR
    # 2. Some Unicode escapes but reasonable success rate AND Chinese chars present
    if unicode_escapes_after == 0:
        return True, text, "; ".join(validation_details) if validation_details else "Valid"
    elif unicode_escapes_after > 0 and chinese_chars > 0:
        # Has some Unicode escapes but also Chinese characters - partially successful
        validation_details.append("PARTIAL: Chinese chars present with some Unicode escapes remaining")
        return True, text, "; ".join(validation_details)
    else:
        # Has Unicode escapes but no Chinese chars - likely failed
        return False, text, f"FAILED: Unicode escapes remain without Chinese chars: {unicode_escapes_after}"

def fix_chinese_encoding(text):
    """
    Enhanced Chinese encoding fix with multiple fallback strategies
    Provides robust handling of complex Unicode escape sequences
    """
    if not text:
        return text
    
    original_text = text
    
    # Step 1: Fix double backslash issues
    if '\\\\u' in text:
        text = text.replace('\\\\u', r'\u')
    
    # Step 2: Enhanced Unicode decoding with multiple strategies
    if '\\u' in text:
        text = decode_unicode_escapes(text)
    
    # Step 3: Try to fix common encoding issues
    encoding_fixes = [
        # Latin-1 to UTF-8
        lambda t: t.encode('latin-1').decode('utf-8') if 'å' in t or 'ä' in t or 'ö' in t else t,
        # CP1252 to UTF-8
        lambda t: t.encode('cp1252').decode('utf-8'),
        # ISO-8859-1 to UTF-8
        lambda t: t.encode('iso-8859-1').decode('utf-8'),
        # Raw Unicode Escape
        lambda t: t.encode('raw_unicode_escape').decode('utf-8'),
        # UTF-8 with errors ignored
        lambda t: t.encode('utf-8', errors='ignore').decode('utf-8')
    ]
    
    for fix_func in encoding_fixes:
        try:
            fixed = fix_func(text)
            if fixed != text and _is_valid_decoded_text(fixed):
                text = fixed
                break
        except:
            continue
    
    # Step 4: Convert to Simplified Chinese
    text = convert_to_simplified_chinese(text)
    
    # Step 5: Enhanced validation with fallback
    is_valid, validated_text, details = validate_chinese_decoding(text, original_text)
    
    if not is_valid:
        # Try one more aggressive approach
        try:
            # Force decode remaining Unicode escapes
            validated_text = _aggressive_unicode_decode(validated_text)
            # Re-validate
            is_valid, final_text, final_details = validate_chinese_decoding(validated_text, original_text)
            if is_valid:
                return final_text
        except:
            pass
    
    return validated_text

def extract_extinf_name(line):
    """从 #EXTINF 行中取出频道名。

    格式：#EXTINF:-1 tvg-name="..." http-user-agent="..., like Gecko",频道名
    频道名在第一个“不在引号里”的逗号之后；属性值（如 User-Agent）里的逗号不算分隔符。
    引号不配对时退回到第一个逗号之后。
    """
    in_quotes = False
    for index, char in enumerate(line):
        if char == '"':
            in_quotes = not in_quotes
        elif char == ',' and not in_quotes:
            return line[index + 1:].strip()
    comma = line.find(',')
    return line[comma + 1:].strip() if comma != -1 else None

def split_urls(raw):
    """拆开“url1#http://url2”，并去掉每个 URL 中 $ 之后的注释，返回 [(原始URL, URL)]"""
    result = []
    for part in _MULTI_URL_RE.split(raw):
        part = part.strip()
        head, dollar, tail = part.partition('$')
        url = head if dollar and not _URL_TAIL_RE.search(tail) else part
        if url:
            result.append((part, url))
    return result

class IPTVResourceProcessor:
    """ IPTV Resource Processing Pipeline """
    
    def __init__(self):
        self.output_dir = Path("output")
        self.output_dir.mkdir(exist_ok=True)
        self.untested_urls = set()  # Step5 没来得及测速的

    @staticmethod
    def _merge_resources(target, source):
        """把 {名称: [url, ...]} 合并进 target，同名频道追加 URL（重复的在 Step3 去重）"""
        for name, urls in source.items():
            target.setdefault(name, []).extend(urls)

    async def run_step1_only(self):
        """ Run Step1 only: Load all IPTV resources """
        print("="*80)
        print(f"IPTV Resource Processing - Step1 Only: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("="*80)
        
        start_time = time.time()
        
        # Load resources from all sources with smart merging
        all_resources = {}
        
        # Load local M3U resources
        print("\n Step1: Loading all IPTV resources...")
        local_m3u_resources = await self._load_local_m3u("resources.m3u")
        self._merge_resources(all_resources, local_m3u_resources)
        print(f"  Loaded {len(local_m3u_resources)} resources from resources.m3u")

        # Load local TXT resources（同名频道追加 URL，不覆盖 m3u 里的）
        local_txt_resources = await self._load_local_txt("resources.txt")
        self._merge_resources(all_resources, local_txt_resources)
        print(f"  Loaded {len(local_txt_resources)} resources from resources.txt")
        
        # Load remote resources with interactive processing
        remote_resources = await self._load_local_remote_resources("resources_remote.txt")
        
        # SMART MERGE: Prevent Unicode sequences from overwriting decoded data
        print("  Smart merging remote resources...")
        merged_count = 0

        # FINAL PROTECTION: Create a set of decoded channel names to protect
        protected_names = set()
        for name in all_resources.keys():
            if '\\u' not in name:
                # This is a properly decoded name, protect it
                protected_names.add(name)
        
        print(f"  Protected {len(protected_names)} decoded channel names")
        
        for name, urls in remote_resources.items():
            # CRITICAL FIX: Check if this remote entry would overwrite decoded local data
            if '\\u' in name:
                # Try to decode this name to see what it should be
                try:
                    decoded_name = fix_chinese_encoding(name)
                    if '\\u' not in decoded_name:
                        # Check if the decoded version already exists in protected names
                        if decoded_name in protected_names:
                            print(f"    PROTECTED: Adding Unicode entry to existing decoded data: {name} -> {decoded_name}")
                            # Instead of skipping, append to existing decoded name
                            name = decoded_name
                        else:
                            print(f"    Safe to add decoded: {name} -> {decoded_name}")
                            # Use decoded name for merging
                            name = decoded_name
                    else:
                        # Still has Unicode escapes, keep original but log it
                        print(f"    Keeping entry with unresolved Unicode escapes: {name}")
                        # Keep original name - don't skip
                except:
                    # If decoding fails, keep original but log it
                    print(f"    Keeping entry with decoding error: {name}")
                    # Keep original name - don't skip
            
            # Normal merge logic - keep all URLs including duplicates
            if name in all_resources:
                # Instead of extending (which merges), append all URLs to keep duplicates
                all_resources[name].extend(urls)
            else:
                all_resources[name] = urls
            merged_count += 1
        
        print(f"  Merged {merged_count} remote resources")
        
        # FINAL CLEANUP: Force decode all Unicode sequences before saving
        print("  Final cleanup: Force decoding all remaining Unicode sequences...")
        cleanup_count = 0
        final_resources = {}
        
        for name, urls in all_resources.items():
            # Check if this name has Unicode sequences
            if '\\u' in name:
                try:
                    # Force decode using multiple methods
                    decoded_name = fix_chinese_encoding(name)
                    
                    # If still has Unicode, try more aggressive decoding
                    if '\\u' in decoded_name:
                        try:
                            decoded_name = codecs.decode(decoded_name, 'unicode_escape')
                        except Exception:
                            decoded_name = _manual_unicode_decode(decoded_name)
                    
                    # Use the decoded name
                    if decoded_name in final_resources:
                        final_resources[decoded_name].extend(urls)
                    else:
                        final_resources[decoded_name] = urls
                    cleanup_count += 1
                    print(f"    Force decoded: {name} -> {decoded_name}")
                    
                except Exception as e:
                    # If all decoding fails, use original but log it
                    print(f"    WARNING: Could not decode {name}: {e}")
                    if name in final_resources:
                        final_resources[name].extend(urls)
                    else:
                        final_resources[name] = urls
            else:
                # Normal name, keep as is
                if name in final_resources:
                    final_resources[name].extend(urls)
                else:
                    final_resources[name] = urls
        
        print(f"  Force decoded {cleanup_count} entries with Unicode sequences")
        print(f"  Final total: {len(final_resources)} channels")
        
        # Replace all_resources with cleaned version
        all_resources = final_resources
        
        # Save all resources to CSV
        csv_path = self.output_dir / "step1_all_resources.csv"
        previous = len(read_csv_rows(csv_path)) if csv_path.exists() else 0
        check_count_drop("Step1 加载资源", sum(len(urls) for urls in all_resources.values()), previous)
        await self._save_resources_to_csv(all_resources, csv_path)
        
        # Print completion summary
        await self._print_step1_summary(all_resources, start_time)
        
        print(f"\n Step1 completed! Total time: {format_duration(time.time() - start_time)}")
    
    async def _load_local_m3u(self, filepath):
        """ Load resources from local M3U file """
        resources = {}
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            
            current_name = ""
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                
                if line.startswith('#EXTINF:'):
                    # Extract channel name from M3U format
                    original_name = extract_extinf_name(line)
                    if original_name is not None:
                        fixed_name = fix_chinese_encoding(original_name)
                        current_name = fixed_name
                        
                elif line.startswith('http') and current_name:
                    # This is a URL line following #EXTINF
                    if current_name not in resources:
                        resources[current_name] = []
                    resources[current_name].append(line)
                    current_name = ""
                    
                elif line.startswith('http') and not current_name:
                    # Format: pure URL
                    name = f"Local_M3U_{len(resources)+1}"
                    if name not in resources:
                        resources[name] = []
                    resources[name].append(line)
        
        except FileNotFoundError:
            print(f"  Warning: {filepath} not found")
        except Exception as e:
            print(f"  Error loading {filepath}: {e}")
        
        return resources
    
    async def _load_local_txt(self, filepath):
        """ Load resources from local TXT file """
        resources = {}
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            
            for line in lines:
                line = line.strip()
                if not line or line.startswith('#genre#'):
                    continue
                
                if ',' in line:
                    # Format: name,url
                    parts = line.split(',', 1)
                    if len(parts) == 2:
                        original_name = parts[0].strip()
                        fixed_name = fix_chinese_encoding(original_name)
                        url = parts[1].strip()
                        if url.startswith('http'):
                            if fixed_name not in resources:
                                resources[fixed_name] = []
                            resources[fixed_name].append(url)
                            
                elif line.startswith('http'):
                    # Format: pure URL
                    name = f"Local_TXT_{len(resources)+1}"
                    if name not in resources:
                        resources[name] = []
                    resources[name].append(line)
        
        except FileNotFoundError:
            print(f"  Warning: {filepath} not found")
        except Exception as e:
            print(f"  Error loading {filepath}: {e}")
        
        return resources
    
    async def _load_local_remote_resources(self, filepath):
        """ Load resources from local file containing remote URLs to download """
        resources = {}
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            
            # Check if we're in interactive mode
            interactive_mode = sys.stdin.isatty()
            
            print(f"\n===  Step1  -   Remote URL Processing  ===")
            print(f"Found {len([l for l in lines if l.strip().startswith('http')])} remote URLs to process")
            
            if interactive_mode:
                print(f"Each URL will be processed individually with your confirmation\n")
                print("Commands: Enter=process, skip=skip URL, quit=exit, auto=auto-mode")
            else:
                print("Non-interactive mode detected: Processing all URLs automatically")
                auto_mode = True
            
            url_count = 0
            auto_mode = not interactive_mode
            
            for line in lines:
                line = line.strip()
                if line.startswith('http'):
                    url_count += 1
                    
                    # Display URL information and wait for user confirmation
                    print(f"\n{'='*60}")
                    print(f"URL #{url_count}: {line}")
                    print(f"{'='*60}")
                    
                    # Extract resource name from URL for better identification
                    resource_name = self._extract_resource_name_from_url(line)
                    print(f"Resource Name: {resource_name}")
                    
                    # Wait for user confirmation (if in interactive mode)
                    user_input = ''
                    if not auto_mode:
                        try:
                            while True:
                                user_input = input(f"\nPress Enter to process, 'skip' to skip, 'quit' to exit, 'auto' for auto-mode: ").strip().lower()
                                if user_input == '':
                                    break
                                elif user_input == 'skip':
                                    print(f"    Skipped {line} (user skipped)")
                                    auto_mode = False  # Continue to next URL
                                    break
                                elif user_input == 'quit':
                                    print(f"    User requested to quit after processing {url_count-1} URLs")
                                    return resources
                                elif user_input == 'auto':
                                    print("    Switching to auto-mode: Processing remaining URLs automatically")
                                    auto_mode = True
                                    break
                                else:
                                    print("Invalid input. Press Enter to process, 'skip' to skip, 'quit' to exit, 'auto' for auto-mode.")
                        except (EOFError, KeyboardInterrupt):
                            print("\n    Input interrupted. Switching to auto-mode...")
                            auto_mode = True
                    
                    # Skip to next URL if user chose to skip
                    if not auto_mode and user_input == 'skip':
                        continue
                    
                    # Process the URL
                    try:
                        print(f"\n    Processing URL: {line}")
                        
                        # Download the remote URL file with proper headers
                        headers = {
                            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
                        }
                        response = requests.get(line, headers=headers, timeout=30)
                        response.raise_for_status()
                        
                        # Check content type to skip non-playlist files
                        content_type = response.headers.get('content-type', '').lower()
                        if 'video/' in content_type or 'audio/' in content_type:
                            print(f"    Including {line} (binary media file - keeping as requested)")
                            # Don't skip - keep all URLs as requested
                        
                        # Parse the downloaded content with enhanced encoding handling
                        try:
                            text_content = None
                            remote_lines = []
                            best_encoding = None
                            
                            # Try different encodings with comprehensive detection
                            for encoding in ['utf-8', 'gbk', 'gb2312', 'big5', 'gb18030']:
                                try:
                                    candidate_content = response.content.decode(encoding)
                                    candidate_lines = candidate_content.split('\n')
                                    
                                    # Test if this encoding worked by multiple criteria
                                    test_sample = candidate_lines[:5] if candidate_lines else []
                                    chinese_char_count = 0
                                    unicode_escape_count = 0
                                    
                                    for test_line in test_sample:
                                        # Count Chinese characters
                                        chinese_char_count += sum(1 for char in test_line if '\u4e00' <= char <= '\u9fff')
                                        # Count Unicode escape sequences
                                        unicode_escape_count += test_line.count('\\u')
                                    
                                    # Score this encoding (higher is better)
                                    score = chinese_char_count * 10 + unicode_escape_count * 5
                                    
                                    if score > 0:  # Found Chinese or Unicode escapes
                                        if text_content is None or score > best_encoding.get('score', 0):
                                            text_content = candidate_content
                                            remote_lines = candidate_lines
                                            best_encoding = {'encoding': encoding, 'score': score}
                                            
                                except UnicodeDecodeError:
                                    print(f"    Including {line} despite Unicode decode error - keeping as requested")
                                    # Don't skip - keep all URLs as requested
                            
                            # If no good encoding found, try with error handling
                            if text_content is None:
                                text_content = response.content.decode('utf-8', errors='ignore')
                                remote_lines = text_content.split('\n')
                                best_encoding = {'encoding': 'utf-8', 'score': 0}
                            
                            print(f"    Using encoding: {best_encoding['encoding']} (score: {best_encoding.get('score', 0)})")
                            
                        except Exception as e:
                            print(f"    Including {line} despite encoding error: {e} - keeping as requested")
                            # Don't skip - keep all URLs as requested
                        
                        # Check if content is actually a playlist (M3U or TXT format)
                        is_playlist = False
                        for check_line in remote_lines[:50]:  # Check first 50 lines
                            check_line = check_line.strip()
                            if check_line.startswith('#EXTM3U') or check_line.startswith('#EXTINF:'):
                                is_playlist = True
                                break
                            elif check_line.startswith('http') and ',' in check_line:
                                is_playlist = True
                                break
                            elif ',' in check_line and not check_line.startswith('#') and not check_line.startswith('http'):
                                # Check if it's name,url format
                                parts = check_line.split(',', 1)
                                if len(parts) == 2 and parts[1].strip().startswith('http'):
                                    is_playlist = True
                                    break
                        
                        if not is_playlist and 'text/html' in content_type:
                            print(f"    Including {line} (HTML page - keeping as requested)")
                            # Don't skip - keep all URLs as requested
                        elif not is_playlist:
                            print(f"    Including {line} (not a playlist format - keeping as requested)")
                            # Don't skip - keep all URLs as requested
                        
                        # Process each line with strict validation
                        channel_count = 0
                        current_name = ""
                        decoded_channels = 0
                        unicode_fixed = 0
                        trad_to_simp = 0
                        validation_errors = 0
                        validation_success = 0
                        
                        print(f"    Processing {len(remote_lines)} lines with strict validation...")
                        
                        for line_num, remote_line in enumerate(remote_lines, 1):
                            remote_line = remote_line.strip()
                            if not remote_line or remote_line.startswith('#genre#'):
                                continue
                            
                            original_name = ""
                            fixed_name = ""
                            
                            if remote_line.startswith('#EXTINF:'):
                                # Extract channel name from M3U format
                                name = extract_extinf_name(remote_line)
                                if name is not None:
                                    original_name = name
                                    fixed_name = fix_chinese_encoding(original_name)
                                    current_name = fixed_name
                                    
                                    # Validate decoding for this channel name
                                    is_valid, validated_name, validation_details = validate_chinese_decoding(fixed_name, original_name)
                                    
                                    if is_valid:
                                        validation_success += 1
                                        current_name = validated_name  # Use validated name
                                        if original_name != fixed_name:
                                            if '\\u' in original_name:
                                                unicode_fixed += 1
                                            else:
                                                trad_to_simp += 1
                                    else:
                                        validation_errors += 1
                                        print(f"      Line {line_num}: Decoding validation failed - {validation_details}")
                                        # CRITICAL: Do NOT use any name that has Unicode escapes
                                        if '\\u' in original_name:
                                            print(f"      Line {line_num}: SKIPPING channel with Unicode escapes: {original_name}")
                                            current_name = None  # Skip this channel entirely
                                        else:
                                            current_name = original_name  # Use original if no Unicode escapes
                                            
                            elif remote_line.startswith('http') and current_name:
                                # This is a URL line following #EXTINF
                                # Only process if current_name is valid (not None)
                                if current_name is not None:
                                    if current_name not in resources:
                                        resources[current_name] = []
                                    resources[current_name].append(remote_line)
                                    channel_count += 1
                                    decoded_channels += 1
                                current_name = ""
                            elif ',' in remote_line and not remote_line.startswith('http') and not remote_line.startswith('#'):
                                # Format: name,url
                                parts = remote_line.split(',', 1)
                                if len(parts) == 2:
                                    original_name = parts[0].strip()
                                    fixed_name = fix_chinese_encoding(original_name)
                                    url = parts[1].strip()
                                    if url.startswith('http'):
                                        # Validate decoding for this channel name
                                        is_valid, validated_name, validation_details = validate_chinese_decoding(fixed_name, original_name)
                                        
                                        if is_valid:
                                            validation_success += 1
                                            if validated_name not in resources:
                                                resources[validated_name] = []
                                            resources[validated_name].append(url)
                                            channel_count += 1
                                            decoded_channels += 1
                                            
                                            # Track decoding statistics
                                            if original_name != fixed_name:
                                                if '\\u' in original_name:
                                                    unicode_fixed += 1
                                                else:
                                                    trad_to_simp += 1
                                        else:
                                            validation_errors += 1
                                            print(f"      Line {line_num}: Decoding validation failed - {validation_details}")
                                            # CRITICAL: Do NOT use any name that has Unicode escapes
                                            if '\\u' in original_name:
                                                print(f"      Line {line_num}: SKIPPING channel with Unicode escapes: {original_name}")
                                                # Skip this channel entirely - do not add to resources
                                            else:
                                                # Use original name if no Unicode escapes
                                                if original_name not in resources:
                                                    resources[original_name] = []
                                                resources[original_name].append(url)
                                                channel_count += 1
                                                decoded_channels += 1
                                            
                            elif remote_line.startswith('http') and not current_name:
                                # Format: pure URL
                                name = f"Remote_{len(resources)+1}"
                                if name not in resources:
                                    resources[name] = []
                                resources[name].append(remote_line)
                                channel_count += 1
                                decoded_channels += 1
                                validation_success += 1  # No decoding needed for pure URLs
                        
                        # Print detailed decoding statistics with validation results
                        stats_msg = f"    Downloaded {channel_count} resources from {line}"
                        if unicode_fixed > 0:
                            stats_msg += f" (Unicode fixed: {unicode_fixed})"
                        if trad_to_simp > 0:
                            stats_msg += f" (Trad->Simp: {trad_to_simp})"
                        
                        # Add validation results
                        total_validations = validation_success + validation_errors
                        if total_validations > 0:
                            validation_rate = (validation_success / total_validations) * 100
                            stats_msg += f" (Validation: {validation_success}/{total_validations} = {validation_rate:.1f}%)"
                            if validation_errors > 0:
                                stats_msg += f" [ERRORS: {validation_errors}]"
                        
                        print(stats_msg)
                        
                        # Critical validation check - if too many errors, warn user
                        if total_validations > 0 and validation_errors > 0:
                            error_rate = (validation_errors / total_validations) * 100
                            if error_rate > 10:  # More than 10% validation errors
                                print(f"    WARNING: High validation error rate ({error_rate:.1f}%) - decoding may be incomplete")
                        
                        # Show sample decoded channels
                        if decoded_channels > 0:
                            print(f"    Sample decoded channels:")
                            sample_count = 0
                            for channel_name in list(resources.keys())[-3:]:
                                if sample_count >= 3:
                                    break
                                try:
                                    print(f"      - {channel_name}")
                                    sample_count += 1
                                except UnicodeEncodeError:
                                    print(f"      - [Chinese channel name]")
                                    sample_count += 1
                    
                    except Exception as e:
                        print(f"    Including {line} despite download failure: {e} - keeping as requested")
                        # Don't skip - keep all URLs as requested
                    
                    print(f"    Completed processing URL #{url_count}")
                    print(f"    Total resources collected so far: {len(resources)}")
                    
                    # Brief pause in interactive mode to let user see results
                    if not auto_mode and interactive_mode:
                        time.sleep(1)
        
        except Exception as e:
            print(f"  Error loading local remote resources file {filepath}: {e}")
        
        return resources
    
    def _extract_resource_name_from_url(self, url):
        """Extract a descriptive name from URL for user identification"""
        try:
            # Remove protocol and www
            clean_url = url.replace('https://', '').replace('http://', '').replace('www.', '')
            
            # Extract domain
            if '/' in clean_url:
                domain = clean_url.split('/')[0]
            else:
                domain = clean_url
            
            # Extract filename or path
            if '/' in clean_url:
                path_parts = clean_url.split('/')
                filename = path_parts[-1] if path_parts[-1] else path_parts[-2]
            else:
                filename = 'root'
            
            # Clean up common patterns
            if 'github' in domain:
                if 'raw' in url:
                    return f"GitHub: {filename}"
                else:
                    return f"GitHub Repository"
            elif 'gitee' in domain:
                return f"Gitee: {filename}"
            elif 'live' in domain:
                return f"Live Source: {domain}"
            elif 'tv' in domain:
                return f"TV Source: {domain}"
            elif 'iptv' in domain:
                return f"IPTV: {filename}"
            else:
                return f"Remote: {domain}/{filename}"
                
        except:
            return f"Remote Source"
    
    @staticmethod
    def _save_csv(filepath, rows, label):
        """保存步骤 CSV（resource_name,url）"""
        rows = list(rows)
        write_csv_rows(filepath, CSV_HEADER, rows)
        print(f"  Saved {label} file: {filepath}")
        print(f"  Valid URLs: {len(rows)}")

    @staticmethod
    def _rows_from_dict(resources):
        """{名称: [url, ...]} -> [[名称, url], ...]"""
        return [[name, url] for name, urls in resources.items() for url in urls]

    @staticmethod
    def _rows_from_list(resources):
        """[{'name', 'url'}, ...] -> [[名称, url], ...]"""
        return [[r['name'], r['url']] for r in resources]

    @staticmethod
    def _load_checked_resources(filepath):
        """读取 Step3/Step4 的输出，供 Step4/Step5 检测使用"""
        return [
            {'name': row[0].strip(), 'url': row[1].strip(), 'category': 'Default'}
            for row in read_csv_rows(filepath)
            if len(row) >= 2 and row[1].strip().startswith('http')
        ]

    async def _save_resources_to_csv(self, resources, csv_path):
        """ Save resources to CSV file """
        self._save_csv(csv_path, self._rows_from_dict(resources), "Step1")

    async def _print_step1_summary(self, resources, start_time):
        """ Print Step1 completion summary """
        print("\n" + "="*60)
        print("Step1 Resource Loading - Completion Summary")
        print("="*60)
        
        total_channels = len(resources)
        total_urls = sum(len(urls) for urls in resources.values())
        
        print(f"Total Categories: {total_channels}")
        print(f"Total Channels: {total_channels}")
        print(f"Total URLs: {total_urls}")
        
        # Show sample channels
        if resources:
            print("\nSample channels:")
            sample_channels = list(resources.keys())[:5]
            for i, channel in enumerate(sample_channels, 1):
                try:
                    url_count = len(resources[channel])
                    print(f"  {i}. {channel} ({url_count} URLs)")
                except UnicodeEncodeError:
                    print(f"  {i}. [Chinese channel] ({len(resources[channel])} URLs)")
    
    async def run_step2_deblack_deannotation(self):
        """Step2: 过滤black.txt网址特征和按IPTV规则去掉URL注释部分"""
        try:
            print("=" * 80)
            print(f" IPTV Resource Processing - Step2: De-black & De-annotation")
            print("=" * 80)
            
            print("\n[Step2] Loading Step1 output and performing de-black & de-annotation...")
            
            # 读取Step1的输出文件
            step1_file = self.output_dir / "step1_all_resources.csv"
            if not step1_file.exists():
                print("  Please run Step1 first using: python first.py --step1")
                raise FileNotFoundError(step1_file)
            
            # 加载black.txt文件
            blacklist = BlackList.load()
            print(f"  Loaded {len(blacklist)} black patterns")
            
            # 加载所有资源
            all_resources = []
            total_urls_before = 0
            black_filtered = 0
            annotation_removed = 0
            
            print(f"  Loading Step1 output: {step1_file}")
            for row in read_csv_rows(step1_file):
                if len(row) < 2:
                    continue
                total_urls_before += 1

                # 1. 拆开多源写法，按IPTV规则去掉URL注释部分（$及以后内容）
                for original_url, url in split_urls(row[1]):
                    # 2. 过滤black.txt网址特征
                    if blacklist.blocks(original_url, url):
                        black_filtered += 1
                        continue

                    if url != original_url:
                        annotation_removed += 1
                    all_resources.append({
                        'name': row[0],
                        'url': url,
                        'original_url': original_url
                    })

            print(f"  Loaded {len(all_resources)} channels")
            print(f"  Total URLs before filtering: {total_urls_before}")
            print(f"  Black-list filtered: {black_filtered}")
            print(f"  Annotations removed: {annotation_removed}")
            
            # 保存Step2结果
            step2_file = self.output_dir / "step2_deblack_deAnnotation.csv"
            self._save_csv(step2_file, self._rows_from_list(all_resources), "Step2")

            # 打印摘要
            self._print_step2_summary(all_resources, total_urls_before, black_filtered, annotation_removed)
            
        except Exception as e:
            print(f"  Error in Step2: {e}")
            raise
    
    def _print_step2_summary(self, resources, urls_before, black_filtered, annotation_removed):
        """打印Step2完成摘要"""
        print("\n" + "="*60)
        print("Step2 De-black & De-annotation - Completion Summary")
        print("="*60)
        
        total_channels = len(resources)
        total_urls_after = len(resources)
        
        print(f"Total Channels: {total_channels}")
        print(f"URLs Before Filtering: {urls_before}")
        print(f"URLs After Filtering: {total_urls_after}")
        print(f"Black-list Filtered: {black_filtered}")
        print(f"Annotations Removed: {annotation_removed}")
        
        if urls_before > 0:
            black_rate = (black_filtered / urls_before * 100)
            annotation_rate = (annotation_removed / urls_before * 100)
            total_removed = black_filtered + annotation_removed
            total_rate = (total_removed / urls_before * 100)
            
            print(f"Black-filter Rate: {black_rate:.2f}%")
            print(f"Annotation Rate: {annotation_rate:.2f}%")
            print(f"Total Filter Rate: {total_rate:.2f}%")
        
        # Show sample channels
        if resources:
            print("\nSample channels:")
            sample_channels = resources[:5]
            for i, channel in enumerate(sample_channels, 1):
                try:
                    name = channel['name']
                    url = channel['url']
                    print(f"  {i}. {name}")
                    print(f"     URL: {url[:80]}{'...' if len(url) > 80 else ''}")
                except UnicodeEncodeError:
                    print(f"  {i}. [Chinese channel]")
    
    async def run_step3_deduplicate(self):
        """Step3: 只保留模板会收录的频道，并按 URL 去重（每个 URL 只留一个名称）"""
        try:
            print("=" * 80)
            print(f" IPTV Resource Processing - Step3: URL Deduplication")
            print("=" * 80)
            
            print("\n[Step3] Loading Step2 output and performing URL deduplication...")
            
            # 读取Step2的输出文件
            step2_file = self.output_dir / "step2_deblack_deAnnotation.csv"
            if not step2_file.exists():
                print("  Please run Step2 first using: python first.py --step2")
                raise FileNotFoundError(step2_file)
            
            # 先按名称筛选：Step7 不会收录的频道不必再做 404 检测、测速和画面检测
            rules = NameRules.load()
            names_by_url = {}  # {url: {名称: 出现次数}}
            total_urls_before = 0
            forbidden_urls = set()
            source_urls = set()
            unmatched = 0

            print(f"  Loading Step2 output: {step2_file}")
            for row in read_csv_rows(step2_file):
                if len(row) < 2:
                    continue
                name, url = row[0].strip(), row[1].strip()
                source_urls.add(url)
                if rules.is_forbidden(name, url):
                    forbidden_urls.add(url)
                    continue
                if not rules.matches(name, url):
                    unmatched += 1
                    continue
                total_urls_before += 1
                names = names_by_url.setdefault(url, {})
                names[name] = names.get(name, 0) + 1

            # 同一个 URL 只要有一个名称不允许收录，整个 URL 都不收录
            for url in forbidden_urls:
                names_by_url.pop(url, None)

            print(f"  Skipped (name not in name_filtering_rules.txt): {unmatched}")
            print(f"  Skipped (forbidden): {len(forbidden_urls)}")
            print(f"  Total URLs before deduplication: {total_urls_before}")

            # 同一个 URL 有多个名称时，取出现次数最多的；次数相同取模板中靠前的
            unique_resources = {}
            for url, names in names_by_url.items():
                best = min(names, key=lambda n: (-names[n], rules.rank(n, url)))
                unique_resources.setdefault(best, []).append(url)

            total_urls_after = len(names_by_url)
            removed_urls = total_urls_before - total_urls_after
            if not total_urls_after:
                raise ValueError("Step3 筛选后没有任何资源")
            print(f"  Total URLs after deduplication: {total_urls_after}")
            print(f"  URLs removed: {removed_urls}")
            print(f"  Deduplication rate: {(removed_urls/total_urls_before*100):.2f}%")
            
            # 保存去重后的结果
            step3_file = self.output_dir / "step3_unique_resources.csv"
            self._save_csv(step3_file, self._rows_from_dict(unique_resources), "Step3")
            
            # 打印摘要
            self._print_step3_summary(unique_resources, total_urls_before, total_urls_after, removed_urls)

            self._select_incremental(unique_resources, source_urls, rules)
            
        except Exception as e:
            print(f"  Error in Step3: {e}")
            raise
    
    def _select_incremental(self, unique_resources, source_urls, rules):
        """挑出这次要检测的源，写到 step3_check_list.csv，供 Step4、Step5 使用"""
        state = SourceState.load()
        resources = [(name, url) for name, urls in unique_resources.items() for url in urls]

        # 来源里已经没有、但上次还能用的源；黑名单和模板改过以后不再收录的除外
        blacklist = BlackList.load()
        kept = [
            (name, url) for name, url in state.missing_alive(source_urls)
            if not blacklist.blocks(url)
            and not rules.is_forbidden(name, url) and rules.matches(name, url)
        ]
        selected, counts = state.select(resources + kept)

        print(f"\n[Step3] 增量检测{'（FULL_CHECK：检测全部）' if is_full_check() else ''}")
        print("  " + "，".join(f"{label} {count}" for label, count in counts.items()))
        print(f"  存活的源里，来源列表已经没有的: {len(kept)}")
        print(f"  这次检测 {len(selected)} / {len(resources) + len(kept)}")
        self._save_csv(self.output_dir / "step3_check_list.csv", selected, "check list")

    def _print_step3_summary(self, resources, urls_before, urls_after, removed_urls):
        """打印Step3完成摘要"""
        print("\n" + "="*60)
        print("Step3 URL Deduplication - Completion Summary")
        print("="*60)
        
        total_channels = len(resources)
        
        print(f"Total Channels: {total_channels}")
        print(f"URLs Before Deduplication: {urls_before}")
        print(f"URLs After Deduplication: {urls_after}")
        print(f"Duplicate URLs Removed: {removed_urls}")
        print(f"Deduplication Rate: {(removed_urls/urls_before*100):.2f}%")
        
        # Show sample channels with URL counts
        if resources:
            print("\nSample channels:")
            sample_channels = list(resources.keys())[:5]
            for i, channel in enumerate(sample_channels, 1):
                try:
                    url_count = len(resources[channel])
                    print(f"  {i}. {channel} ({url_count} URLs)")
                except UnicodeEncodeError:
                    print(f"  {i}. [Chinese channel] ({len(resources[channel])} URLs)")

    async def run_step4_404_check(self):
        """Step4: URL可用性检测"""
        try:
            print("=" * 80)
            print(f" IPTV Resource Processing - Step4: 404 Detection")
            print("=" * 80)
            
            print("\n[Step4] Loading Step3 output and performing 404 detection...")
            
            # 读取Step3挑出的这次要检测的源
            step3_file = self.output_dir / "step3_check_list.csv"
            if not step3_file.exists():
                print("  Please run Step3 first using: python first.py --step3")
                raise FileNotFoundError(step3_file)
            
            # 加载所有资源
            unique_resources = self._load_checked_resources(step3_file)
            print(f"  Loaded {len(unique_resources)} unique resources from Step3")

            # Step4: 404 Detection
            print(f"  Performing 404 detection...")
            valid_resources = await self._step4_check_404(unique_resources)
            
            print(f"  Step4 completed, valid resources: {len(valid_resources)}")
            check_pass_rate("Step4 可访问性检测", len(valid_resources), len(unique_resources), STEP4_MIN_PASS_RATE)
            self._save_csv(self.output_dir / "step4_valid_resources.csv",
                           self._rows_from_list(valid_resources), "Step4")
            await self._print_step4_summary(valid_resources, len(unique_resources))
            
        except Exception as e:
            print(f"  Error in Step4: {e}")
            raise
    
    async def _step4_check_404(self, resources):
        """Step4: 使用异步HTTP请求检测URL可访问性（非404）"""
        if not resources:
            return []
        
        print(f"  Checking {len(resources)} URLs for 404 status...")
        print(f"  Using async HTTP requests with concurrent connections...")
        
        total = len(resources)
        if total == 0:
            return []
        
        valid_resources = []
        
        # 创建连接限制的会话
        connector = aiohttp.TCPConnector(
            limit=200,  # 总连接限制
            limit_per_host=50,  # 每主机连接限制
            ttl_dns_cache=300,
            use_dns_cache=True,
            keepalive_timeout=30,
            enable_cleanup_closed=True,
        )
        
        timeout = aiohttp.ClientTimeout(
            total=15,  # 总超时15秒
            connect=5,  # 连接超时5秒
            sock_read=10  # 读取超时10秒
        )
        
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            # 分批处理以避免系统过载
            batch_size = 100  # 增加批次大小
            for batch_start in range(0, total, batch_size):
                batch_end = min(batch_start + batch_size, total)
                batch = resources[batch_start:batch_end]
                
                # 为当前批次创建任务
                tasks = [self._check_url_async(session, resource.copy()) for resource in batch]
                
                # 并发执行批次
                results = await asyncio.gather(*tasks, return_exceptions=True)
                
                # 处理结果
                for result in results:
                    if isinstance(result, Exception):
                        continue
                    
                    if result.get('passed_404', False):
                        valid_resources.append(result)
                
                # 进度更新
                if batch_end % 100 == 0 or batch_end == total:
                    print(f"\r  404 detection progress: {batch_end}/{total}", end='', flush=True)
        
        print(f"\n  404 detection completed: {total} checked, {len(valid_resources)} valid")
        
        return valid_resources
    
    async def _check_url_async(self, session, resource):
        """使用异步HTTP请求检查URL是否可访问：2xx/3xx 视为可访问。

        先用 HEAD（更快）；HEAD 出错或返回其他状态码时再用 GET 确认，
        因为不少直播服务器不支持 HEAD（返回 405/403/404 等），但 GET 能正常播放。
        """
        def mark(status):
            resource['passed_404'] = 200 <= status < 400
            resource['status_code'] = status
            return resource

        url = resource['url']
        try:
            try:
                async with session.head(url, headers=CHECK_HEADERS, allow_redirects=True) as response:
                    if 200 <= response.status < 400:
                        return mark(response.status)
            except Exception:
                pass  # HEAD 失败，回退到 GET

            async with session.get(url, headers=CHECK_HEADERS, allow_redirects=True) as response:
                return mark(response.status)

        except Exception as e:
            resource['passed_404'] = False
            resource['status_code'] = 0
            resource['error'] = str(e)
            return resource

    async def _print_step4_summary(self, resources, total_checked):
        """打印Step4完成摘要"""
        print("\n" + "="*60)
        print("Step4 404 Detection - Completion Summary")
        print("="*60)
        
        total_channels = len(set(r['name'] for r in resources))
        total_valid_urls = len(resources)
        
        print(f"Total Channels: {total_channels}")
        print(f"URLs Checked: {total_checked}")
        print(f"Valid URLs: {total_valid_urls}")
        print(f"Valid Rate: {(total_valid_urls/total_checked*100):.2f}%")
        
        # Show sample channels
        if resources:
            print("\nSample valid channels:")
            sample_channels = list(set(r['name'] for r in resources))[:5]
            for i, channel in enumerate(sample_channels, 1):
                try:
                    url_count = len([r for r in resources if r['name'] == channel])
                    print(f"  {i}. {channel} ({url_count} URLs)")
                except UnicodeEncodeError:
                    print(f"  {i}. [Chinese channel] ({len([r for r in resources if r['name'] == channel])} URLs)")

    async def run_step5_speed_test(self):
        """Step5: URL速度测试 - 使用url-check-v-pro.py风格实现"""
        try:
            print("=" * 80)
            print("IPTV Resource Processing - Step5 Speed Test (FINAL VERSION)")
            print("=" * 80)
            
            # 读取Step4的输出文件
            step4_file = self.output_dir / "step4_valid_resources.csv"
            if not step4_file.exists():
                print("  please run Step4 first: python first.py --step4")
                raise FileNotFoundError(step4_file)
            
            print(f"\n Step5: speed testing...")
            print(f" loading Step4 results from {step4_file}...")
            
            # 加载所有有效资源
            valid_resources = self._load_checked_resources(step4_file)
            print(f" loaded {len(valid_resources)} valid resources from Step4")

            # 使用url-check-v-pro.py风格的速度测试
            speed_resources = await self._step5_test_speed_url_check_style(valid_resources)
            
            # 保存结果
            check_pass_rate("Step5 测速", len(speed_resources), len(valid_resources), STEP5_MIN_PASS_RATE)
            state, tested, passed = self._check_alive_sources(speed_resources)
            await self._save_step5_output_url_check_style(speed_resources, len(valid_resources))
            state.update(tested, passed)
            state.save()
            print(f" updated source state: {len(state.records)} sources")
            
        except KeyboardInterrupt:
            print("\n  Step5 interrupted by user")
            raise
        except Exception as e:
            print(f"  Error in Step5: {e}")
            raise
    
    def _check_alive_sources(self, speed_resources):
        """上次通过的源大面积失败时，多半是检测环境有问题：不保存结果，也不记成失败"""
        state = SourceState.load()
        passed = {r['url'] for r in speed_resources}
        tested = [(r['name'], r['url'])
                  for r in self._load_checked_resources(self.output_dir / "step3_check_list.csv")
                  if r['url'] not in self.untested_urls]
        alive = [url for _, url in tested if state.passed_last_time(url)]
        if alive:
            still = sum(url in passed for url in alive)
            print(f" sources alive last time: {len(alive)}, still alive: {still} ({still / len(alive):.1%})")
            check_pass_rate("上次通过的源", still, len(alive), ALIVE_MIN_PASS_RATE)
        return state, tested, passed

    async def _step5_test_speed_url_check_style(self, valid_resources):
        """使用url-check-v-pro.py风格的速度测试"""
        print(f" performing speed testing using url-check-v-pro.py method...")
        
        total = len(valid_resources)
        if total == 0:
            print(" no resources to test")
            return []

        # 使用与url-check-v-pro.py相同的进程数
        max_workers = max(6, multiprocessing.cpu_count())
        print(f" starting {max_workers} processes for speed testing...")
        
        manager = Manager()
        progress_dict = manager.dict()
        progress_dict['processed'] = 0
        progress_dict['total'] = total
        
        speed_resources = []
        
        try:
            with ProcessPoolExecutor(max_workers=max_workers) as executor:
                futures = []
                worker_func = partial(self._test_speed_worker_url_check_style, progress_dict=progress_dict)
                
                for resource in valid_resources:
                    future = executor.submit(worker_func, resource)
                    futures.append(future)
                
                for future in futures:
                    try:
                        res = future.result(timeout=1800)  # 30 minutes timeout
                        speed_resources.append(res)
                    except FutureTimeoutError:
                        print(f"\n speed test timeout, forcing termination")
                        executor.shutdown(wait=False, cancel_futures=True)
                        break
                    except Exception as e:
                        print(f"\n individual speed test task error: {e}")
                        continue
        
        except Exception as e:
            print(f"\n speed test process pool error: {e}")
        
        # 超时中断时没测到的，不能记成失败
        self.untested_urls = {r['url'] for r in valid_resources} - {r['url'] for r in speed_resources}

        # 过滤成功的速度测试，阈值 >= 0.2 MB/s
        successful_resources = [r for r in speed_resources if r.get('speed', -1) > 0]
        threshold_resources = [r for r in successful_resources if r.get('speed', -1) >= 0.2]
        
        print(f"\n speed test completed: {total} tested, {len(successful_resources)} successful")
        print(f" speed threshold >= 0.2 MB/s: {len(threshold_resources)} resources pass")
        
        return threshold_resources
    
    def _test_speed_worker_url_check_style(self, resource, progress_dict):
        """url-check-v-pro.py风格的速度测试工作进程"""
        try:
            # 解析流URL
            stream_urls = []
            url = resource.get('url', '')
            
            if url.lower().endswith(('.flv', '.mp4', '.ts', '.mkv', '.avi', '.mov')):
                stream_urls.append(url)
            else:
                stream_urls = self._get_stream_url(url)
            
            if not stream_urls:
                raise Exception('failed to parse valid stream URL')
            
            # 测试第一个流URL
            downloader = self._Downloader(stream_urls[0])
            self._download_tester(downloader)
            speed = downloader.getSpeed()
            
            # 转换为MB/s和KB/s
            if speed > 0:
                speed_mb = speed / (1024 * 1024)
                speed_kb = speed / 1024
            else:
                speed_mb = -1
                speed_kb = -1
            
            # 存储所有速度值
            resource['speed'] = speed_mb  # 主要速度（MB/s）
            resource['speed_kb'] = speed_kb
            resource['speed_bytes'] = speed
            resource['downloaded'] = downloader.recive
            
        except Exception as e:
            resource['speed'] = -1
            resource['speed_kb'] = -1
            resource['speed_bytes'] = -1
            resource['downloaded'] = 0
            resource['error'] = str(e)
        
        progress_dict['processed'] += 1
        processed = progress_dict['processed']
        total = progress_dict['total']
        if processed % 10 == 0:
            print(f"\r speed test progress: {processed}/{total}", end='', flush=True)
        
        return resource
    
    class _Downloader:
        """url-check-v-pro.py风格的下载器类"""
        def __init__(self, url):
            self.url = url
            self.startTime = time.time()
            self.recive = 0
            self.endTime = None
        
        def getSpeed(self):
            """计算速度（字节/秒）"""
            if self.endTime and self.recive != -1 and (self.endTime - self.startTime) > 0:
                return self.recive / (self.endTime - self.startTime)
            else:
                return -1
    
    def _get_stream_url(self, m3u8, depth=1):
        """解析 m3u8，返回可以直接下载的分片地址（最多 3 个）；不是 m3u8 时返回地址本身"""

        MAX_RECURSION_DEPTH = 3
        MAX_LINES = 200
        MAX_VARIANTS = 3
        urls = []

        if depth > MAX_RECURSION_DEPTH:
            return urls

        try:
            req = Request(m3u8, headers={'User-Agent': 'Mozilla/5.0'})
            with urlopen(req, timeout=5) as resp:
                # 相对地址要以跳转之后的地址为基准，不能用原地址
                base_url = resp.geturl()
                first_line = True
                expecting = None  # 上一个标签要求接下来的地址是 'variant' 还是 'segment'
                variants = 0
                lines_processed = 0

                for line in resp:
                    lines_processed += 1
                    if lines_processed > MAX_LINES:
                        break

                    line = line.decode('utf-8', errors='ignore').strip().lstrip('\ufeff')
                    if not line:
                        continue

                    if first_line:
                        # 后面可以带属性，例如 #EXTM3U x-tvg-url="..."
                        if not line.startswith('#EXTM3U'):
                            urls.append(m3u8)
                            break
                        first_line = False
                    elif line.startswith('#EXT-X-STREAM-INF:'):
                        expecting = 'variant'
                    elif line.startswith('#EXTINF:'):
                        expecting = 'segment'
                    elif line.startswith('#'):
                        continue  # 地址前面可能还有其他标签，例如 #EXT-X-PROGRAM-DATE-TIME
                    elif expecting == 'variant':
                        expecting = None
                        variants += 1
                        urls = self._get_stream_url(urljoin(base_url, line), depth + 1)
                        if urls or variants >= MAX_VARIANTS:
                            break
                    elif expecting == 'segment':
                        expecting = None
                        urls.append(urljoin(base_url, line))
                        if len(urls) >= 3:
                            break

                urls = list(dict.fromkeys(urls))

        except Exception:
            pass

        return urls

    def _download_tester(self, downloader):
        """下载速度测试器 - url-check-v-pro.py风格"""
        
        chunk_size = 10240  # 10KB块
        
        try:
            req = Request(downloader.url, headers={'User-Agent': 'Mozilla/5.0'})
            with urlopen(req, timeout=5) as resp:
                while time.time() - downloader.startTime < 3:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    downloader.recive += len(chunk)
                    if downloader.recive // chunk_size >= 10:
                        if time.time() - downloader.startTime >= 3:
                            break
        
        except Exception:
            downloader.recive = -1
        finally:
            downloader.endTime = time.time()
    
    async def _save_step5_output_url_check_style(self, threshold_resources, total_valid):
        """保存Step5输出文件 - url-check-v-pro.py风格"""
        
        # 确保输出目录存在
        Path("output").mkdir(exist_ok=True)
        
        def speed_text(resource):
            speed = resource.get('speed', -1)
            return f"{speed:.5f}" if speed > 0 else "-1"

        try:
            output_file = "output/step5_speed_resources.csv"
            write_csv_rows(output_file, CSV_HEADER + ['speed_mb'], (
                [r.get('name', ''), r.get('url', ''), speed_text(r)] for r in threshold_resources
            ))

            print(f" saved file: {output_file}")
            print(f" saved {len(threshold_resources)} resources with speed >= 0.2 MB/s")
            
            # 验证文件是否创建
            if Path(output_file).exists():
                file_size = Path(output_file).stat().st_size
                print(f" file size: {file_size:,} bytes")
            else:
                print(f" warning: file was not created properly")
            
            # 统计信息
            if threshold_resources:
                avg_speed_mb = sum(r.get('speed', 0) for r in threshold_resources if r.get('speed', 0) > 0) / len(threshold_resources)
                max_speed_mb = max(r.get('speed', 0) for r in threshold_resources)
                
                print("\n" + "=" * 60)
                print("Step5 speed test completed - summary (FINAL VERSION)")
                print("=" * 60)
                print(f"average speed: {avg_speed_mb:.5f} MB/s")
                print(f"max speed: {max_speed_mb:.5f} MB/s")
                print(f"threshold pass rate: {len(threshold_resources)}/{total_valid} ({len(threshold_resources)/total_valid*100:.1f}%)")
                print(f"resources >= 0.2 MB/s: {len(threshold_resources)}")
                print("=" * 60)
        
        except Exception as e:
            print(f" error saving file: {e}")
            raise
    
    async def run_complete_pipeline(self):
        """执行完整的IPTV资源处理流程：Step1 → Step2 → Step3 → Step4 → Step5"""
        try:
            main_start_time = time.time()
            
            print("=" * 80)
            print(f" IPTV Resource Processing - Complete Pipeline")
            print("=" * 80)
            
            # Step1: 资源加载
            print("\n" + "="*60)
            print("STEP 1: Resource Loading (No Deduplication)")
            print("="*60)
            await self.run_step1_only()
            
            # Step2: 去黑名单和去注释
            print("\n" + "="*60)
            print("STEP 2: De-black & De-annotation")
            print("="*60)
            await self.run_step2_deblack_deannotation()
            
            # Step3: URL去重
            print("\n" + "="*60)
            print("STEP 3: URL Deduplication")
            print("="*60)
            await self.run_step3_deduplicate()
            
            # Step4: 404检测
            print("\n" + "="*60)
            print("STEP 4: 404 Detection")
            print("="*60)
            await self.run_step4_404_check()
            
            # Step5: 速度测试
            print("\n" + "="*60)
            print("STEP 5: Speed Testing")
            print("="*60)
            await self.run_step5_speed_test()
            
            # 完成摘要
            total_time = time.time() - main_start_time
            print("\n" + "="*80)
            print(" COMPLETE PIPELINE - FINAL SUMMARY")
            print("="*80)
            print(f"Total processing time: {format_duration(total_time)}")
            print("All steps completed successfully!")
            print("="*80)
            
        except Exception as e:
            print(f"  Error in complete pipeline: {e}")
            raise

USAGE = """Usage:
  python first.py --step1    # Run Step1: Resource loading (no deduplication)
  python first.py --step2    # Run Step2: De-black & De-annotation
  python first.py --step3    # Run Step3: URL deduplication
  python first.py --step4    # Run Step4: 404 detection
  python first.py --step5    # Run Step5: Speed testing
  python first.py --all      # Run complete pipeline: Step1 → Step2 → Step3 → Step4 → Step5

Note: Steps must be run in order: Step1 -> Step2 -> Step3 -> Step4 -> Step5"""


async def main():
    """ Main function - Step1 ~ Step5 """
    processor = IPTVResourceProcessor()
    steps = {
        "--step1": processor.run_step1_only,
        "--step2": processor.run_step2_deblack_deannotation,
        "--step3": processor.run_step3_deduplicate,
        "--step4": processor.run_step4_404_check,
        "--step5": processor.run_step5_speed_test,
        "--all": processor.run_complete_pipeline,
    }

    if len(sys.argv) > 1:
        step = steps.get(sys.argv[1])
        if step:
            await step()
        else:
            print(USAGE)
    else:
        print(USAGE)
        print("Running complete pipeline by default...")
        await processor.run_complete_pipeline()

if __name__ == "__main__":
    asyncio.run(main())
