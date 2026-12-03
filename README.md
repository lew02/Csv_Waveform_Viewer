# 信号波形查看器

把 `PixelTables/*.csv`（`WelcomeLight.Record()` / `Compare` 用的那种宽表）画成逻辑分析仪式的波形图：
每个信号一栏，时间轴是**真实时间的等间隔线性刻度**，缩放改变的是坐标尺的量程与刻度密度，波形位置随尺子走。

## 三种用法

**1. 一键启动**（推荐）— 双击 **`WaveformViewer.bat`**，支持CSV和BLF

**2. 临时网页** — 双击 `waveform_viewer.html`，**只能开 CSV**。

**3. 命令启动**：

```bat
python csv2wave.py                      :: 空界面，文件在页面里自己选（同双击 bat）
python csv2wave.py 路径\xxx.csv          :: 指定 CSV
python csv2wave.py 路径\xxx.blf          :: 直接给 CANoe 日志，见下「打开 BLF」
python csv2wave.py a.csv -c b.blf       :: 两张表叠在一起对比，两侧都可以是 blf
```

## 打开 BLF

首先会转换为CSV文件，位于当前目录的Converted文件夹

## 可配置常量
位于`csv2wave.py`和`WaveformViewer.bat`

| 常量 | 环境变量 | 说明 |
| --- | --- | --- |
| `DUST_PYTHON` | `CSV2WAVE_DUST_PYTHON` | 带 can/cantools 的解释器 |
| `BLF2CSV` | `CSV2WAVE_BLF2CSV` | blf2csv.py 的位置，缺省同目录 |
| `DBC_SPECS` | `CSV2WAVE_DBC` | 解码用的 DBC，多个用 `;` 分隔 |
| `DEFAULT_CSV_DIR` | `CSV2WAVE_CSV_DIR` | 缺省表目录，缺省 `PixelTables`；目录不在就退回本目录 |
| `CONVERTED_DIR` | `CSV2WAVE_CONVERTED` | 解码产物的去处，缺省表目录下的 `Converted/` |

DBC 要用 **`@通道号`** 绑定（`internal.dbc@1`、`exposed.dbc@2`）：这条总线上不同网络会复用同一个frame id

## 两张表对比

工具栏「打开 CSV」旁边的**「对比 CSV」**再叠一张表：同名信号画在同一行，主表是蓝/绿实线，对比表是**橙色虚线**。
只在一张表里出现的信号也会列出来并标「只在主表 / 只在对比表」

| 控件 | 作用 |
| --- | --- |
| **对齐** | 选一路信号，按它的**首次跳变**把对比表整体平移过来对齐；默认自动挑一路两边都跳变过的 enable（下拉里带 ● ）。选「不对齐」则按各自的原始时刻叠加。挑法同 `LightFunction._pickAnchor`，见下 |
| **容差** | 时间容差 [ms] / 数值容差，默认 `20` / `5` |
| **跳帧** | 一段漏帧 / 多帧最多允许几个采样点，默认 `1`。同 `LightFunction` 的 `max_dropped_frames` / `max_stepped_frames`（那边是分开的两个参数，这里合成一个） |
| **只看差异** | 只留下两张表对不上的信号 |

**「对得上」的判定**参照 `LightFunction.Compare`，比的是跳变而不是逐点数值
