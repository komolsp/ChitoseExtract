# 千岁解压 · ChitoseExtract 2.0

面向 **DLsite 同人音声** 的 Windows 桌面批处理工具。

把压缩包拖进窗口，千岁解压可以一路完成解压、归档、过滤和重命名。已经整理好的音声也可以直接拖进来，只转 FLAC、转换字幕，或给音轨写入封面和歌词。

2.0 使用 Rust GPUI 重写了桌面界面，保留 Python 处理引擎。项目基于 [prekikoeru](https://github.com/Sakyoriii/prekikoeru) 和 [dlsite-doujin-renamer](https://github.com/yodhcn/dlsite-doujin-renamer) 扩展而来。

[下载发行版](https://github.com/komolsp/ChitoseExtract/releases) · [从旧版迁移](#从旧版迁移) · [从源码构建](#从源码构建) · [详细操作说明](prototype-gpui/README.md)

![千岁解压 2.0 主窗口，任务队列显示 ZIP、7z、后缀不符的压缩包和文件夹](assets/screenshots/main.png)

上图使用演示文件。即使扩展名是 `.bin`，千岁解压也能识别出其中的 ZIP 压缩包，并提示「后缀不符」。

## 快速开始

适用于 Windows 10 / 11（64 位）。使用发行版时无需另装 Python 或 Rust。解压和字幕转换可以离线使用，在线获取作品信息需要访问 DLsite。

1. 完整解压 2.0 发行包，保持 `千岁解压.exe` 和 `chitose-engine` 文件夹在同一目录，双击主程序。
2. 打开 **设置 → 路径**，确认音声库、资源库和回收站的位置。首次运行会在当前用户的配置目录下创建默认文件夹，大批量处理前建议先选好空间充足的磁盘。
3. 拖入文件或文件夹。双击任务行可以补填 RJ 号或一次性密码，按 Enter 保存。
4. 选择起始步骤，确认 **自动后续** 的开关状态，点击 **启动**。运行中可以暂停和继续。

> **第一次使用**，建议拿一份副本试跑。关闭「自动后续」，选择「文件识别」，就能先查看识别结果。确认无误后，可在同一队列中选择「解压」继续。

## 功能概览

| 步骤 | 可以做什么 |
| --- | --- |
| **文件识别** | 根据文件内容判断格式，识别改过后缀的压缩包、分卷和部分内嵌压缩包，在任务行显示结果 |
| **解压** | 尝试密码库中的候选密码，处理多层嵌套压缩包，可逐层移除只含一个子目录的外层文件夹，保留作品内部结构 |
| **归档** | 按社团或 CV 分类，支持多人 CV 目录联接，也可选「不分类」移回音声库根目录。未识别的作品可分流到资源库 |
| **过滤** | 按需过滤无 SE 版、宣传文件和重复的 MP3，可给预设追加关键词，也可自定义规则 |
| **重命名** | 从 DLsite 获取作品信息，按模板命名文件夹，并可将文件夹图标换成作品封面 |
| **转 FLAC** | 将 WAV 转成无损 FLAC，支持设置压缩等级和并行线程数 |
| **字幕转换** | 在 LRC、SRT、WebVTT 之间转换，可单独进行简繁转换 |
| **写入元数据** | 给 FLAC、MP3、WAV 写入作品信息和封面，可选内嵌同目录下的同名歌词 |

### 怎么只运行想要的步骤？

关闭 **自动后续** 时，只运行当前选择的步骤。开启后，从所选步骤开始，再按顺序执行 **设置 → 工作流** 中勾选的后续步骤。默认勾选前五步，转 FLAC、字幕转换和写入元数据需要按需开启。

| 想做的事 | 操作 |
| --- | --- |
| 从压缩包一路整理到作品入库 | 保持默认工作流，开启「自动后续」，从「文件识别」启动 |
| 先解压，检查后再归档 | 关闭「自动后续」，执行「解压」。检查产物后保留队列，选择「归档」再次启动 |
| 只把 SRT 转为 LRC | 在「设置 → 音频」选择来源 SRT、目标 LRC，关闭「自动后续」，执行「字幕转换」 |
| 给已有音频内嵌歌词 | 将同名字幕放在音频旁，开启内嵌歌词，关闭「自动后续」，执行「写入元数据」 |

**分类归档**可在主页选中「归档」后直接设置。多人 CV 默认只存一份实体，其他入口共享文件，删除联接内的文件会影响实体。升级时请保留程序旁的隐藏数据库 `.chitose-library.sqlite3`。[查看分类、迁移与联接说明](prototype-gpui/README.md#分类归档)

手动分步执行时，队列会记住上一步的实际输出。清空队列或手动搬走产物后，请重新添加文件。要整理整部作品，请拖入作品文件夹，单独添加一个文件不会连带处理整个父目录。

## 从旧版迁移

打开 **设置 → 路径**，在 **配置管理** 中点击 **导入旧版配置…**，选择旧程序目录，即可导入配置、密码库和刮削缓存。程序会先备份新版配置。导入后请重新确认路径、过滤规则和解压后删除选项。

2.0 的默认配置目录为 `%LOCALAPPDATA%\ChitoseExtract-GPUI\Profile`。将这段路径粘贴到资源管理器地址栏即可打开。需要修改高级选项时，在同一栏点击 **打开 config.yaml**。底部的 **保存设置** 用于保存界面中所做的修改。

![路径设置与配置管理，导入旧版配置和打开 config.yaml 位于路径页内，保存设置单独放在底部](assets/screenshots/paths.png)

## 常用设置

- **右键添加任务**　在「设置 → 路径」开启「用千岁解压打开」。Windows 11 可在「显示更多选项」中找到它。文件加入队列后仍需手动启动。
- **密码库**　支持批量粘贴、编辑和排序。只用一次的密码可以直接填在任务行，清空备注即可撤销。密码首尾空格会保留。
- **重命名模板**　拖动 RJ 号、作品名、社团名、声优、发售日等字段调整顺序，切换括号并预览结果。例如 `[RJ01990001] [示例社团] 作品名`。
- **字幕与简繁转换**　格式转换和简繁转换可分别开启。简繁转换会处理音频已有的标题（Title），还可选择转换字幕正文、字幕和音频文件名。使用本地 OpenCC 词典时，日文汉字也可能被转换。

![设置中的音频页面，可选择字幕来源、目标格式、繁简转换和歌词内嵌](assets/screenshots/audio.png)

### 关于千岁解压

打开 **设置 → 关于**，可以查看当前版本、开发者署名和主窗口的放大动画。点击署名下方左侧的 GitHub 图标可打开项目仓库，右侧的南+ 图标可打开开发者的论坛主页。

![千岁解压关于页，显示版本号、开发者署名及两个网站图标](assets/screenshots/about.png)

## 文件保护与注意事项

- 建议开启「逻辑删除」，初次使用时保留原始压缩包。程序的回收站是设置中指定的文件夹，确认结果后再清理。
- 部分解压失败时会保留源包。若有可抢救的文件，请检查带 `_partial` 后缀的目录，其中的内容不会自动归档或过滤。
- MP3 去重会检查同版本、同名且非空的无损音轨。对应关系有歧义时会保留 MP3。
- 已有同名 FLAC 时保留双方。转码后删除源音频前只检查音频头和文件状态，重要音轨建议另留备份。
- 字幕格式转换会跳过已有同名目标。**简繁转换可能直接修改已有文件**，包括已经存在的目标字幕。批量处理前请先检查转换范围。

## 从源码构建

GitHub 的 Source code 压缩包只含源码。开发环境需要 Windows、Python 3.12（已验证）、Rust MSVC 工具链和 Visual Studio C++ x64 构建工具。

在项目根目录准备以下工具。使用 7-Zip 25.01 时，构建脚本会通过 Git 拉取固定版本的上游源码并编译支持暂停的 `7z-pause.exe`，首次构建需要联网。

```text
ChitoseExtract/
├─ 7zip/              7z.exe、7z.dll
├─ flac/              flac.exe 及其依赖的 DLL
├─ ffmpeg-minimal/    ffmpeg.exe（可选，用于浮点 WAV 等情况）
├─ prototype-gpui/    Rust 界面、Python 引擎入口和打包脚本
├─ scripts/           FFmpeg 和图标构建工具
└─ tests/             Python 回归测试
```

在项目根目录打开 PowerShell，执行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
.\build.bat
.\launch.bat --check
.\launch.bat
```

构建产物位于 `prototype-gpui\dist\`。如需复制到其他电脑，请一起复制主程序和整个 `chitose-engine` 目录。已有工具环境可参考[自定义构建路径](prototype-gpui/README.md#windows-构建)。

### 运行测试

Python 测试需要有效的 `config.yaml`。建议在独立源码副本中参照 [CI 配置](.github/workflows/tests.yml) 准备临时输出目录和回收站。创建 RAR 样本的用例需要 WinRAR 或 PATH 中的 `rar.exe`。

```powershell
.\.venv\Scripts\python.exe -W ignore::ResourceWarning -m unittest discover -s tests -q
cargo test --release --locked --manifest-path prototype-gpui/Cargo.toml
```

构建完成后，可运行 `.\.venv\Scripts\python.exe prototype-gpui/smoke_filter.py --gui`，用临时配置验证过滤流程和实际窗口。

## 常见问题

**缺少分卷，补齐后怎么继续？**

将缺少的卷放回原组所在目录，保持分卷命名一致，再重试解压。不要只把其中一卷改成普通压缩包后缀。

**为什么重命名或写入元数据很慢？**

先检查能否访问 DLsite，再确认刮削代理和读取超时设置。若作品没有识别出 RJ 号，可以双击任务行手动补填。

**浮点 WAV 转 FLAC 失败怎么办？**

检查构建时是否包含 `ffmpeg-minimal\ffmpeg.exe`，或在配置中通过 `audio_convert.ffmpeg_fallback_path` 指定 FFmpeg 路径。

**移动程序后右键菜单打不开了？**

在新位置运行千岁解压，到「设置 → 路径」关闭再开启右键菜单，即可更新程序路径。

---

## 参考项目

- [prekikoeru](https://github.com/Sakyoriii/prekikoeru)
- [dlsite-doujin-renamer](https://github.com/yodhcn/dlsite-doujin-renamer)
- [SteganographierGUI](https://github.com/cenglin123/SteganographierGUI)
- [dlonsei-formatter](https://github.com/somebelly/dlonsei-formatter)
