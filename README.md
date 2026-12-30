# IPTV 直播源检测工具

从本地和远程直播源中收集频道，依次做黑名单过滤、按分类模板筛选、去重、404 检测、测速、画面变化检测，
按分类模板生成可直接订阅的播放列表（txt + m3u），最后看画面内容去掉台标不对、带扫码广告的源。整个流程由 GitHub Actions 定时运行，结果自动提交回仓库。

## 检测流程

流程拆成三个脚本，由工作流驱动，通过 `output/` 下的步骤文件衔接：

| 脚本 | 步骤 | 输入 | 输出 |
| --- | --- | --- | --- |
| `first.py` | Step1 加载资源 | `resources.m3u`、`resources.txt`、`resources_remote.txt`（远程源地址列表） | `output/step1_all_resources.csv` |
| | Step2 拆开 `url1#url2` 多源写法 + 黑名单过滤 + 去掉 URL 中 `$` 之后的注释 | `black.txt` | `output/step2_deblack_deAnnotation.csv` |
| | Step3 只保留模板会收录的频道 + URL 去重（每个 URL 只留一个名称） | `name_filtering_rules.txt` | `output/step3_unique_resources.csv` |
| | 增量：从中挑出存活的、新增的，加上抽查的一部分失效源 | `output/source_state.csv`（每个源以往的检测结果） | `output/step3_check_list.csv` |
| | Step4 可访问性检测（先 HEAD，出错或不是 2xx/3xx 时再用 GET 确认） | `step3_check_list.csv` | `output/step4_valid_resources.csv` |
| | Step5 测速，保留 >= 0.2 MB/s | | `output/step5_speed_resources.csv`，并更新 `output/source_state.csv` |
| `second.py` | Step6 画面变化检测（ffmpeg 取帧比较），分两部分运行；淘汰打不开的流和静止画面（有声音也淘汰） | `step5_speed_resources.csv` | `output/step6_part1.csv`、`output/step6_part2.csv` |
| `third.py` | Step7 合并 Step6 各部分，按模板分类，合并白名单 | `step6_part*.csv`、`name_filtering_rules.txt`、`white.txt` | `output/LE.txt`、`output/LU.txt` |
| | Step8 过滤成人内容（分类名以 🔞 开头的分类），转换成 m3u | | `output/LE.m3u`、`output/LU.m3u`；成人内容写到 `LX.txt`、`LX.m3u`，不提交到本仓库，推送到私有仓库 |
| | Step9 智能检测：看画面，去掉台标不对的、与同名源不一致的、一直显示扫码或加群等广告的 | `LE.txt`、`LU.txt` | 重写 `LE`、`LU`；去掉的记录在 `output/step9_removed.csv`，明显异常的加入 `black.txt` |

## 输出结果

最新结果都在 `output/` 目录下：

- `LE.txt` / `LE.m3u`：速度 >= 1.0 MB/s 的频道
- `LU.txt` / `LU.m3u`：速度 >= 0.2 MB/s 的频道

说明：

- 只收录频道名能匹配 `name_filtering_rules.txt` 中某个关键词的频道；分类顺序、分类内的频道顺序都按模板中关键词的顺序排列，CCTV 频道再按编号排序，同名频道按速度从快到慢排列。
- 英文关键词前面不能紧挨着字母，数字开头的关键词前面不能紧挨着数字（`HOT` 不会命中 `Schlosshotel`，`4k` 不会命中 `24KZ`）。
- 同一个 URL 只收录一次。
- 只差大小写的频道名统一成一种写法（`浙江卫视4k` 和 `浙江卫视4K` 合并为 `浙江卫视4K`，其他的取用得最多的写法），4k、8k 一律写成大写。
- 模板在 Step3 就生效：**新增关键词**要等下一次 `first.py` → `second.py` → `third.py` 跑完才会出现频道（推送模板会自动触发 `first.py`）；删除关键词在下一次 `third.py` 就生效。
- `white.txt` 中的白名单频道不做测速和画面检测，按 5 MB/s 计入，LE 和 LU 都会收录；只有确定失效的（两次都是 404/410，或域名无法解析）才不收录。
- 仓库根目录下的 `LE.*` / `LU.*` 是 2026 年 4 月的旧文件，已不再更新，请使用 `output/` 下的文件。
- 如果仓库开启了 GitHub Pages，可以直接订阅 `https://zqhtym.github.io/output/LE.m3u` 这样的地址。

## 配置文件

| 文件 | 作用 | 格式 |
| --- | --- | --- |
| `resources.m3u` / `resources.txt` | 本地直播源 | m3u，或每行 `名称,URL` |
| `resources_remote.txt` | 远程直播源列表，Step1 会逐个下载 | 每行一个 URL |
| `black.txt` | URL 黑名单，Step2 和 Step7 都会过滤；Step9 会自动加入明显异常的 | 每行一个关键字，URL 包含它即被过滤；`=` 开头的只过滤这一个 URL；`#` 开头的是注释 |
| `white.txt` | 白名单频道，除非确定失效，否则直接收录 | 每行 `名称,URL` |
| `name_filtering_rules.txt` | 分类模板 | `分类名,#genre#` 行开始一个分类，下面每行一个频道名关键词；`url:xxx` 表示 URL 包含 xxx 的都归入该分类，优先于频道名关键词。分类名写成 `名称_密码` 时，影视（FongMi）、TVBox 等播放器会要求输入密码。分类名以 🔞 开头的是成人分类，它的关键词优先于其他分类，只进入 LX |

## 本地运行

```bash
pip install -r requirements.txt

python first.py          # Step1 ~ Step5（也可以用 --step1 ... --step5 单独运行某一步，--all 运行全部）
python second.py         # Step6，一次检测全部，写出 step6_part1.csv 和 step6_part2.csv
python second.py --part 1   # 只检测第 1 部分（GitHub Actions 上就是这样分开跑的）
pip install -r requirements-step9.txt   # Step9 的组件；不装时 third.py 跳过 Step9
python third.py              # Step7 ~ Step9
python third.py --no-step9   # 只做 Step7 ~ Step8
python third.py --step9      # 只做 Step9，用现有的 LE / LU
```

- Step6 需要 `ffmpeg`：Windows 下可以把 `ffmpeg.exe` 放在项目根目录（已在 `.gitignore` 中忽略），或者装到 PATH 里。
- Step6 怎样判断静止画面：按流的时间戳每 2 秒取一帧，任意两帧之间灰度变化超过 15 的像素达到 0.1%，就算画面在变；
  一直没变化就继续取，取到 10 帧（约 18 秒）都没变化才判为静止。“频道已停播”“流媒体测试源”之类的占位画面即使带着背景音乐也会被淘汰；
  网速太慢、不到 5 帧（约 8 秒）就超时的不下结论，予以保留。被判为静止的流会在日志里打印 URL，方便核对。
- 在终端里运行 `first.py` 时，Step1 会逐个询问是否处理远程源（回车处理、`skip` 跳过、`auto` 自动处理剩余、`quit` 退出）；非交互环境下自动全部处理。

### 增量检测

`first.py` 每周运行两次，汇集所有来源以后，只有下面这些源进入 Step4 和后面的检测，数量大约是全部的一半：

- **新增的**：以前没有检测过的。
- **存活的**：最近一次通过测速的；还有最近失败、但次数不多的（曾经通过的连续失败不到 4 次，从未通过的不到 2 次）。直播源时好时坏，失败一次就不再检测会误丢很多。
  最近一次通过、但来源列表里已经没有了的，也继续检测，直到有一次不通过；想马上去掉，把它写进 `black.txt`。
- **失效的**：每次只抽查最久没检测的 1/8，大约 4 周轮完一遍，恢复了的重新算作存活。

用 2026 年 11～12 月的结果推算，这样每次检测 9000 个左右（全部约 2 万个），漏掉的可用源在 5%～7%。

- 规则和次数在 `utils/source_state.py` 开头。
- 要检测全部时，设置环境变量 `FULL_CHECK=1`；在 GitHub Actions 上手动运行工作流并勾选“检测全部的源”。
- 删掉 `output/source_state.csv`，下一次会全部重新检测。

### Step9 智能检测

每个源取 4 帧画面（间隔 4 秒），识别文字、二维码和台标，符合下面任何一条就算可疑：

1. **台标不对**：台标位置认出的是别的央视频道或省级卫视。北京时间 19:00 前后各台转播新闻联播，这段时间卫视上出现央视台标不算。
2. **与同名源不一致**：同名源至少有 5 家服务器的能取到画面时（同一家的几个网址只算一家），用多数源的台标做样板比对，台标明显不同、也认不出本台名称的算异常。样板每次临时生成，不用准备台标图片。春晚录像和周星驰、林正英电影轮播没有固定台标，不比对。
3. **扫码、广告、占位画面**：一直显示二维码，或“扫码”“QQ群”“订购电话”“请在电视端收看”“停播”等字样。
   电视台的节目自己也会放二维码（例如 CCTV2 新闻的角标），所以同名源里超过 25% 也有的、台标位置认得出是本台的不算；
   只有二维码没有字样、又没有同名源可比的，也不算。

可疑的隔 10 分钟、5 分钟再各查一次，**三次都异常才去掉**：有的台播广告时会隐藏台标、出现订购电话。取不到画面、看不出问题的一律保留；
白名单和成人分类不检测；异常的超过 30% 时视为检测环境有问题，全部保留。

- 名称不是央视数字频道、省级卫视，同名源又不到 5 个的，没有可比的对象，只能检查第 3 条。
- **明显异常的自动加入 `black.txt`**，以后不再收录和检测，注释里写着日期、频道和原因：
  加群广告、“订阅已失效，请更新”“请在电视端收看”等不会自己恢复的占位画面；画面上认出是别的台的。
  只是台标不像、认不出是哪个台的（要差得多，相似度低于 0.5），以及卫视上出现央视台标的，隔天还是这样才加入。
  扫码推销广告、“信号中断”“暂停播出”之类可能是一时的，只从当天的列表里去掉，不加入。
- 被误删的，可以在 `output/step9_removed.csv` 或 `black.txt` 的注释里查到原因：从 `black.txt` 删掉那一行，再把它加进 `white.txt`，就不会再检测。
- 判断用的字样和阈值在 `utils/smart_check.py` 开头。
- Step9 失败或超时不影响 Step8 的结果。环境变量 `STEP9_MINUTES`（默认 180）是最长时间，`STEP9_WORKERS` 是并发数。

### 结果骤降保护

出现以下情况时脚本以非 0 状态退出（工作流显示失败），并保留上一次的结果不覆盖：

- Step1 加载的数量、Step7 的 LE / LU 条数不到上一次的一半
- Step4、Step5 通过率低于 20%，上次通过的源这次仍然通过的不到一半，Step6 通过率低于 35% 或不到上一次的一半

确认是正常变化时，设置环境变量 `SKIP_DROP_CHECK=1` 再运行；在 GitHub Actions 上手动运行工作流并勾选“跳过结果骤降检查”。

`second.py` 支持以下环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `VIDEO_CHECK_TIMEOUT` | 30 | 单次取帧的时长上限（秒），超时后用已经取到的帧判断 |
| `VIDEO_TOTAL_TIMEOUT` | 180 | 单个 URL 检测总超时（秒） |
| `GITHUB_ACTIONS_WORKERS` | 3 | GitHub Actions 上的并发数（本地按 CPU 核数自动决定） |

## 成人内容（LX）

`third-only.yml` 会把 `LX.txt`、`LX.m3u` 推送到私有仓库 `zqhtym/translate`，需要在本仓库的 Actions secrets 里配置 `LX_DEPLOY_KEY`（`translate` 仓库里一个有写权限的 Deploy Key 的私钥）；没有配置时跳过推送。名称指向未成年人或非自愿内容的条目不会收录到任何列表。

## GitHub Actions

| 工作流 | 运行脚本 | 定时（UTC / 北京时间） | push 触发文件 |
| --- | --- | --- | --- |
| `first-only.yml` | `first.py` | 每周一、周四 22:00 / 周二、周五 06:00 | `first.py`、`utils/step_io.py`、`utils/name_rules.py`、`utils/source_state.py`、`utils/blacklist.py`、`resources.*`、`resources_remote.txt`、`black.txt`、`name_filtering_rules.txt`、`requirements.txt` |
| `second-part1.yml` | `second.py --part 1` | 每天 15:00 / 23:00 | `second.py`、`iptv_checker.py`、`utils/video_check_worker.py`、`utils/step_io.py`、`utils/name_rules.py`、`requirements.txt` |
| `second-part2.yml` | `second.py --part 2` | 每天 21:00 / 次日 05:00 | 同上 |
| `third-only.yml` | `third.py` | 每天 04:00 / 12:00 | `third.py`、`utils/step_io.py`、`utils/name_rules.py`、`utils/blacklist.py`、`utils/smart_check.py`、`white.txt`、`requirements.txt`、`requirements-step9.txt` |

所有工作流都支持在 Actions 页面手动运行（workflow_dispatch），运行完会把结果文件提交回 `main` 分支；
推送前会先 `git pull --rebase`，失败时重试 3 次，仍失败则该次运行标记为失败。如果另一次运行改过同一个结果文件，整份以本次运行为准，不逐行合并。

**Step6 为什么分两部分**：GitHub Actions 单个 job 最长运行 6 小时。Step6 按 URL 的 CRC32 分成两半
（规则见 `utils/step_io.py` 的 `step6_part_of`，与 step5 文件中的顺序无关），两个工作流错开 6 小时启动，
各自只检测一半，各自写自己的部分文件；third.py 合并所有部分。某一部分某天没跑完，third.py 会用该部分上一次的结果。
如果以后一半也跑不完，把 `STEP6_PARTS` 改成 3，并照着 `second-part2.yml` 加一个 `second-part3.yml` 即可。

## 项目结构

```
├── first.py                    # Step1 ~ Step5
├── second.py                   # Step6（--part N 只检测第 N 部分）
├── third.py                    # Step7 ~ Step9
├── iptv_checker.py             # Step6 画面检测的调度（并发、分批、结果解析）
├── utils/
│   ├── step_io.py              # 步骤文件读写等公共函数
│   ├── blacklist.py            # 读写 black.txt
│   ├── source_state.py         # 增量检测：记录每个源的检测结果，挑出这次要检测的
│   ├── video_check_worker.py   # 单个 URL 的画面变化检测（每个 URL 一个独立进程）
│   ├── smart_check.py          # Step9 智能检测（台标、同名源比较、扫码广告）
│   └── txt_to_m3u8b.py         # txt 转 m3u
├── name_filtering_rules.txt    # 分类模板
├── black.txt / white.txt       # 黑名单 / 白名单
├── resources.m3u / resources.txt / resources_remote.txt   # 直播源
├── output/                     # 各步骤输出和最终播放列表
└── .github/workflows/          # 定时工作流（first / second-part1 / second-part2 / third）
```

## 许可证

本项目基于 MIT 许可证开源。

## 致谢

- [IPTV-API](https://github.com/Guovin/iptv-api) - 提供框架基础
- [FFmpeg](https://ffmpeg.org/) - 多媒体处理工具
