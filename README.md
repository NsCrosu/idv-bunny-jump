# 第五人格"跳一跳"自动化工具

PC 原生客户端 / Windows 窗口捕获 + 模拟鼠标长按的全自动化工具。


## 架构

```
src/
├── main.py                 # 入口：selftest / phase-a / calibrate / run / debug-vision
├── vision.py               # 视觉识别（HSV草地排除 + 连通域 + 顶面提取 + 方向推断）
├── planner.py              # 路径规划（最远距离约束 + 转向约束）
├── ocr.py                  # OCR 后端（PaddleOCR / Tesseract）
├── calibration.py          # 全自动标定模块
├── core/
│   └── state_machine.py    # 状态机（A→B→C→循环）
└── game_io/
    ├── capture.py          # mss 窗口截图
    └── input.py            # Win32 SendInput 毫秒级长按
```

## 安装

```powershell
python -m pip install -r requirements.txt
```

OCR 二选一：

```powershell
# 推荐：中文识别准确
python -m pip install paddlepaddle paddleocr

# 或：轻量方案
python -m pip install pytesseract
```

## 使用流程

### 启动 GUI

```powershell
python src/main.py gui --config config.yaml
```

鼠标右键可在预览画面上进行目标标定。

## 视觉识别原理

1. **HSV 草地排除**：游戏背景是均匀绿色草地（H=30-65），排除草地+纯白+极暗像素得到前景。
2. **UI 遮蔽**：屏蔽顶部 8%（标题栏）和左上角 15%x35%（积分/记录 UI）。
3. **连通域分析**：对前景 mask 做形态学清理后提取连通域，按面积和宽高比过滤格子。
4. **顶面提取**：每个格子 blob 取上部 55% + 亮度过滤，得到落脚面中心坐标。
5. **角色定位**：above_ratio（blob 重心以上高度占比最大的格子 = 有角色站在上面）。
6. **方向推断**：从角色格出发，最近邻链排序所有格子，推断跳跃方向向量。
7. **转向检测**：连续格子间方向向量夹角 > 40 度即为转向点。
8. **织梦兔检测**：粉色+白色 HSV 范围，面积过滤，映射到最近格子。

## 配置说明

`config.yaml` 中的关键参数：

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `window.title_keyword` | 游戏窗口标题子串 | `"第五人格"` |
| `input.tap_point_norm` | 点触位置（归一化） | `{x: 0.5, y: 0.62}` |
| `phase_a.jump_count` | 原地跳次数 | `10` |
| `calibration.k/b` | 标定参数（自动填充） | `null` |
| `vision.tile_detect.min_tile_area` | 格子最小面积 | `5000` |

运行前确保 `window.title_keyword` 匹配实际游戏窗口标题。

## 注意事项

- 运行环境为 PC 客户端，不支持 Android。
- 首次使用必须先运行 `calibrate` 获取标定参数。
- 视觉识别参数基于 1336x782 分辨率验证，其他分辨率可能需要调整 `min_tile_area` / `max_tile_area`。
- `debug-vision` 命令可用于排查识别问题。
