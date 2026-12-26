# DLNA 音乐中控

把手机里找好的音乐，投到自己家的 DLNA 音箱上，**整单连播、可收藏、可定时、带歌词**。
一个 Python 文件 + 一个网页，零第三方依赖（纯标准库），Windows / 安卓 / 树莓派 / NAS / 路由器都能跑。

> 唯一可选依赖：**均衡器（调音）** 需要服务器上装 `ffmpeg`（`apk add ffmpeg` / `apt install ffmpeg` / 把 ffmpeg 放到程序目录）；没装时设置页会提示不可用，其余功能照常。

> A self-hosted web panel that pushes Bilibili / Douyin / NetEase / direct audio links to any
> DLNA speaker, with queue, favorites, trash, volume, sleep timer, synced lyrics, disk cache
> and conditional keep-alive. Pure Python standard library — no pip install required.

---

## 它解决什么问题

DLNA 音箱普遍**没有真正的播放队列**：控制器一次只能推一首，播完不会接下一首；B站/抖音 App 投屏也会在十几秒后断流。

本项目的做法：

1. 手机复制链接 → 粘进网页 → 服务端解析出真实音频地址
2. **先下载落盘**，再由本机 HTTP 服务把文件喂给音箱（直连平台 CDN 大概率中途断流）
3. 服务端自己计时，快播完时自动推下一首 → 得到「连播整个合集」的效果
4. 播完/暂停后自动**释放唤醒锁、按策略清理缓存**，不常驻占电占盘

## 功能一览

| 类别 | 内容 |
|---|---|
| 歌单 | 待播放 / 收藏，各自带回收站，可恢复、可彻底清空 |
| 操作 | 勾选批量删/收藏/播放、条目左右滑动、右侧惯性滑轨、搜索框 + 排序按钮（列表顶端右侧，两件挨着）；「全选」只作用于当前搜索结果里的条目 |
| 播放 | 进度拖动、点歌词跳句、上一首/下一首、读回真实音量；播放模式收在列表顶端的下拉里（点开选、选完自动收起） |
| 定时 | 分钟级定时停止，跑在服务端，关掉网页照样生效 |
| 歌词 | lrclib + 网易云双源，自动繁转简，可调字号/粗细/颜色，可手动切源；「校准」按一次丢掉这首的本地缓存重新拉，歌词对不上时用 |
| 投送方式 | 「设置」里可选 **下载投**（先存本机再放，稳、可任意跳转、断网也能放）或 **直投**（把平台直链直接交给音箱，几秒出声、不占磁盘）；直投前会先探一次「不带 Referer/Cookie 能不能拉到」，拉不到就自动退回下载并提示 |
| 缓存 | 四档策略：留最近 N 首 / 播完即删 / 容量上限 / 全部保留，当前+下一首永久保护（入口在「添加音乐」标题行右端的「设置」里） |
| 保活 | 三档：按需（推流或下载时才持有）/ 常开 / 关闭，Linux 写 `wake_lock`，Windows 用 `SetThreadExecutionState`（入口同上，在「设置」里） |
| 音源 | B站、抖音（免登录）、网易云、任意音频直链、`yt-dlp` 可扩展 |
| 调音 | 均衡器：低音/中音/高音 各 ±10 dB + 4 个预设（重低音 / 人声 / 流行 / 关闭）+ 自定义（设置抽屉里）；下载投时本机 ffmpeg 转码生效，直投会自动改走下载 |

---

## 需要几台设备

**核心只有两台：一台跑服务的机器 + 一台 DLNA 音箱。** 手机只是遥控器，可以有 0 台以上。

### Windows 端

| 角色 | 数量 | 说明 |
|---|---|---|
| Windows 电脑 | **1 台** | 跑服务。Win10/11 都行，8 年前的机器也够（只做转发和计时） |
| DLNA 音箱 | **1 台** | 小爱音箱、SoundX、Sonos、网络功放、支持 DLNA 的电视/盒子 |
| 手机/平板 | 0～N 台 | 只用来打开网页遥控；用电脑浏览器也行 |

> 两台必须在同一局域网（同一个路由器下即可，有线/无线都行）。

**怎么做（5 步）**

1. 装 Python：<https://www.python.org/downloads/windows/> 下 3.8 以上版本，安装第一步**必须勾选 `Add python.exe to PATH`**
2. 下载本项目：网页上 `Code → Download ZIP`，解压到比如 `D:\dlna-music\`
3. 双击 `start-windows.bat`
   - 第一次 Windows 会弹防火墙提示，点**允许访问**（不允许的话手机连不进来）
   - 浏览器会自动打开 `http://127.0.0.1:18085`
4. 页面顶部会显示有没有搜到音箱。没搜到 → 把 `config.example.json` 复制成 `config.json`，填音箱 IP（音箱 IP 在路由器后台的设备列表里看）
5. 粘贴 B站/抖音/网易云链接 → 加入待播放 → 点播放

**怎么用**：手机浏览器打开 `http://<电脑的局域网IP>:18085`（电脑上 `ipconfig` 看 IPv4 地址），页面和电脑上完全一样，可以当遥控器；关网页不影响播放。

**Windows 端的两个必须注意**

- **启动窗口不能关**：关掉窗口 = 停服务。想开机自启用「任务计划程序」加一条「登录时运行 `start-windows.bat`」，本项目不自带开机任务
- **电脑不能睡**：默认电源计划里「睡眠」会让服务断流。把电源设置改成「从不睡眠」，或者把页面里的**保活**设成「按需」——推流期间它会让系统不进入睡眠（Windows 走 `SetThreadExecutionState`）

### 安卓端

| 角色 | 数量 | 说明 |
|---|---|---|
| 安卓手机/旧手机 | **1 台** | Android 7+，装 Termux 跑服务；建议插电常开 |
| DLNA 音箱 | **1 台** | 同上 |
| 遥控手机 | 0～N 台 | 同机自控也可以（浏览器开 `127.0.0.1:18085`） |

**怎么安装（Termux，无需 root）**

```bash
# 1. 装 Termux（从 F-Droid 或 GitHub Releases 装，不要用应用商店的旧版）
# 2. 装依赖
pkg update -y && pkg install -y python git
# 3. 拿代码
git clone https://github.com/tianyahechu77/dlna-music-controller.git ~/dlna-music
# 4. 启动
cd ~/dlna-music && python dlna_music.py
```

然后用手机浏览器打开 `http://127.0.0.1:18085`，和 Windows 端界面、用法完全一致。

**怎么用**：别的设备（平板/另一台手机/电脑）访问 `http://<这台手机的局域网IP>:18085`。
手机 IP 在「设置 → WLAN → 当前网络」里看。

**安卓端保活（关键，不设会播到一半断）**

| 你的手机 | 做法 | 效果 |
|---|---|---|
| 有 root | 页面「保活」设成**按需**，服务直接写 `/sys/power/wake_lock` | 推流/下载时才持有，停播自动释放，最省电 |
| 没有 root（多数机型） | 跑 `tools/termux-keepalive.sh auto 180` 再启动服务 | 循环播放一段静音音频 + `termux-wake-lock`；**只在服务推流时保活**，停播闲 180 秒自动退出，不白耗电 |
| 想随时能 ssh 进 Termux | `tools/termux-keepalive.sh start 30m` | 固定保活 30 分钟，到点自停；保活一关、屏幕一灭，Termux 会被系统冻住（ssh 连不上），只能亮屏解锁恢复 |
| 厂商 ROM（MIUI/HyperOS/EMUI/ColorOS） | 上面两条之外，还要在「设置 → 应用 → Termux → 电池」里设为**无限制/允许后台**，并允许自启 | 否则再好的保活都会被系统杀 |

**保活按需启停的判据**（脚本和服务都按这个来）：

- **该开**：开始推流、正在下载大文件（几百 MB 的抖音视频）
- **该关**：播完 / 暂停超过 2 分钟 / 手动停止 → 立刻 `termux-keepalive.sh stop`（服务内「按需」档会自动做这件事）
- **不要开**：「常开」只在你要连续放几小时时用，长期常开明显耗电

### Linux 小盒子（树莓派 / NAS / 老路由器）

```bash
python3 dlna_music.py            # 前台试跑
./ctl.sh start | stop | status | log   # 后台跑（Alpine/BusyBox 也能用）
```

盒子一直开着最省事——手机只是遥控器，算力都在盒子上。

---

## 为什么必须有后台服务（不是设计选择）

- DLNA/SSDP 是局域网 **UDP 组播 + SOAP**，浏览器发不出去，纯网页做不了设备发现和控制
- 音箱拉 CDN 直链会中途断流，必须先落盘再由本地 HTTP 喂流——网页没有本地文件系统
- 所以「纯网站」「微信小程序」都做不了：小程序只能请求备案过的 HTTPS 域名，访问不了 `http://192.168.x.x`；云服务器不在你的局域网里，看不见音箱

## 支持哪些音源

| 来源 | 支持 | 说明 |
|---|---|---|
| B站 | 视频 / 合集 / BV号 | 主力通道；登录后可取高音质（扫码或贴 Cookie，存在本机 `auth.json`） |
| 抖音 | 分享链接 / 长链 / 短链 | **免登录免 Cookie**：抓 `iesdouyin.com/share/video/<id>/` 的 `_ROUTER_DATA`，`playwm` → `play` 得无水印 mp4 |
| 网易云 | 单曲 / 歌单（≤100 首） | VIP/无版权曲目取不到流，会失败 |
| 音频直链 | `.mp3 .m4a .flac .aac` | 直接粘 URL |
| 其他站点 | 装了 `yt-dlp` 就行 | 快手等平台多数要 Cookie；境外站国内直连不通 |

`yt-dlp` 可选，免 pip 装法：

```bash
python3 -c "import zipfile;zipfile.ZipFile('yt_dlp-xxx-py3-none-any.whl').extractall('pylibs')"
```

## 缓存与磁盘

下载的音频放在 `cache/`，页面「缓存（本机文件）」卡片四档策略：

| 档位 | 行为 |
|---|---|
| 留最近 N 首（默认，N=12） | 只保留最近用过的 N 个文件 |
| 播完即删 | 播完立刻删，只留当前和下一首 |
| 容量上限 | 超过设定 MB 就按最旧删（下限 200MB，防误设） |
| 全部保留 | 不自动删，手动「保存并清理」 |

**当前正在播的 + 下一首永远不删**（否则音箱 Range 请求会 404 直接断音）。

抖音长视频单条能到 400～800MB，实测两个样本 834MB / 420MB——所以默认不是「全部保留」。

## 保活是怎么判定的

判据只用真实信号，不猜：

| 信号 | 含义 | 动作 |
|---|---|---|
| `/f/` 有请求 | 音箱正在拉流 | 持锁 |
| `dl` 非空 | 正在下载文件 | 持锁 |
| 播放中但 120 秒无拉流 | 音箱已停（软暂停/断连） | **释放** |
| 没在播放 | 空闲 | **释放** |

平台实现：Linux/Android 写 `/sys/power/wake_lock`（需 root 或该节点可写）；Windows 用 `SetThreadExecutionState(ES_SYSTEM_REQUIRED)`。

相关接口：

```bash
curl http://127.0.0.1:18085/api/keepalive
curl -X POST -H 'Content-Type: application/json' -d '{"mode":"auto"}'   http://127.0.0.1:18085/api/keepalive
curl -X POST -H 'Content-Type: application/json' -d '{"mode":"off"}'    http://127.0.0.1:18085/api/keepalive
sh keepalive.sh start|auto|stop|status      # 同一份状态的命令行开关
```

## 主要 HTTP 接口

| 方法 | 路径 | 参数 / 用途 |
|---|---|---|
| GET | `/api/state` | 队列、收藏、播放状态、缓存与保活配置、下载进度 |
| GET | `/api/keepalive` | 保活状态：是否持有、持有多久、上次拉流、是否可用 |
| POST | `/api/keepalive` | `{"mode":"auto|always|off","idle":120}` |
| GET/POST | `/api/cache` | 缓存统计 / `{"mode":"lru|after|keep|cap","n":12,"cap":3000}` |
| POST | `/api/add` | `{"text":"链接或分享文本","target":"queue|favs"}` |
| POST | `/api/play` | `{"index":0}` 播第几首；不带 index = 继续当前 |
| POST | `/api/pause` `/api/resume` `/api/stop` | 暂停 / 继续 / 停止 |
| POST | `/api/next` `/api/prev` | 下一首 / 上一首 |
| POST | `/api/seek` | `{"pos":秒}` |
| POST | `/api/vol` | `{"v":0-100}` |
| POST | `/api/sleep` | `{"min":30}` 定时停止（0 = 取消） |
| POST | `/api/mode` | `{"mode":"list|single|shuffle|once"}` |
| POST | `/api/find` | 重新搜索局域网里的 DLNA 设备 |
| GET | `/f/<文件名>` | 给音箱喂音频（支持 Range） |

## 常见问题

**Q：抖音客户端里点「投屏」也能放到音箱，它跟我这套有什么区别？**
抖音 App 的投屏走的是它自己的投屏协议（把播放地址交给设备，或让设备从它的 CDN 拉流），**不是先下载到你电脑再转发**。所以它不需要你这台机器，但也受它的限制：只能一首一首来、断流就断、不能排队、不能跨平台混排、不能定时。
本项目是"先落盘再喂流 + 自己计时推进"，换来的是队列/收藏/定时/歌词/断流重试。两者是不同路线，不是谁替代谁。【抖音客户端的具体协议未抓包验证，此段为推断】

**Q：抖音的长视频（几十首歌的合集）能自动切成单曲吗？**
目前不能自动切。实测分享页只给整条视频，`item_list` 只有 1 条、`has_mix_info=False`——平台没暴露任何章节/曲目边界。【已验证：两个样本】
可行的路只有三条：① 音频分析（静音段/响度突变）猜边界，误差大；② 手动把时间点记下来做成"虚拟切分"，播放时按段落 seek；③ 让用户自己剪好再投。都不属于"接上就能用"，本项目暂不内置。

**Q：页面显示「保活：不可用」？**
说明这台机器既不是 Windows，也写不了 `/sys/power/wake_lock`（Termux 没 root）。用 `tools/termux-keepalive.sh` 的静音保活路线。

**Q：搜不到音箱？**
路由器屏蔽了组播（IGMP Snooping / AP 隔离），或者设备在访客网络。用 `config.json` 里的 `device_ip` 直接指定音箱 IP。

**Q：播到一半突然停？**
先看页面「缓存」卡里当前文件还在不在（可能被容量上限清掉了）；再看保活是否开着（设备休眠会断流）；最后看音箱自己是不是有"待机"策略。

**Q：能同时投多台音箱吗？**
不支持，一次投一台（DLNA 渲染器的队列语义本来就单台）。

## 省资源：闲置休眠（按需唤醒）

不常用的话可以让它"平时歇着，要有访问才醒"：

| 状态 | 内存 RSS | 空闲 CPU |
|---|---|---|
| 休眠监听器（只占端口） | 22.7 MB | 实测 30 秒 **0 tick** |
| 主服务（正常服务） | 25.8 MB | 约单核 1%（30 秒 0.31 s） |

首访唤醒耗时 **1.8~3.3 秒**（含引擎初始化），之后每屏 <100 ms。

原理：休眠期只有一个小监听器握着监听 socket，**不 accept、不代理**。浏览器一连进来，它把这个 socket 原样传给主服务（fd 继承），自己退出——所以端口全程不中断，唤醒后就是原生服务，没有"中转代理"的性能损失和并发问题。主服务闲置超过设定分钟数后，再把 socket 交回监听器并退出。

- 页面「设置 → 闲置休眠」开关控制是否启用；分钟数可填 1~240（默认 15）。
- 正在放歌、正在下载、正在给音箱吐 `/f/` 文件时**不会休眠**（实测：慢速拉流 70 秒、阈值 60 秒，不误睡；断开后再按阈值休眠）。
- 命令行：`./ctl.sh auto` 以按需模式启动，`./ctl.sh start` 以常驻模式启动，`./ctl.sh status` 会显示当前是「待命中（休眠监听器）」还是「主服务常驻」。

注意：这里省的主要是 **CPU 和后台线程活动**，不是内存——CPython 解释器本身就要 22 MB，两种状态只差 3 MB。

## 播放列表排序

列表工具条右侧是「搜歌名」紧挨着「排序 ▾」：点排序按钮弹出五种排法，选完立刻重排当前列表（待播放或收藏）并写进 `data.json`，下次打开保持这个顺序。

| 排序项 | 规则 |
|---|---|
| 歌名 A→Z | 剥掉标题开头的序号/页码（`47`、`1.01`、`3.` 之类）后按拼音排 |
| 歌手 A→Z | 取标题末尾「 - 」之后的歌手名，同歌手再按歌名 |
| 时长 短→长 / 长→短 | 按秒数排 |
| 倒序（首尾对调） | 当前顺序整体反转 |

- 排序是**真实改队列顺序**：播完当前这首，下一首按新顺序走。
- 正在播放的那首会跟着移动到新位置（`index` 按 id 重定位），不会串台。
- 回收站视图里排序按钮自动隐藏（回收站不排序）。
- 搜索框只过滤显示，排序作用于整个列表而不是过滤后的结果。

## 目录结构

```
dlna_music.py           主程序（纯标准库，单文件）
qrcode.js               扫码登录用的二维码库（离线）
t2s.json                繁→简字表（歌词转换，可缺）
ctl.sh                  Linux/alpine 启停脚本（start 常驻 / auto 按需 / status / log）
start-windows.bat       Windows 一键启动
keepalive.sh            保活命令行开关
tools/termux-keepalive.sh  Termux 静音保活（无 root 时用）
config.example.json     可选配置样例
data.json / cache/      运行时生成（不进 git）
auth.json               B站 Cookie（不进 git，勿外传）
```

## 第三方组件

| 组件 | 用途 | 许可 |
|---|---|---|
| [qrcode.js](https://github.com/davidshimjs/qrcodejs)（Kazuhiko Arase） | 离线生成登录二维码 | MIT |
| `t2s.json`（取自 [OpenCC](https://github.com/BYVoid/OpenCC) 的 TSCharacters 表） | 歌词繁转简 | Apache-2.0 |

两者都只是数据/单文件，没有构建步骤。

## 许可与免责

MIT。**仅供个人自用**：音源来自各平台，请遵守对应平台服务条款，不要用于分发或商业用途。
