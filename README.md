# RAC Speed Logger

赛车速度日志记录与分析工具 - 实时记录、显示和分析赛车遥测数据

## 功能特性

- **实时数据显示**: 速度、转速、档位、油门、刹车等数据实时图表显示
- **OutGauge协议支持**: 支持 Live for Speed、BeamNG.drive 等游戏的 OutGauge 数据协议
- **多程序共享**: 支持端口共享和数据转发，可同时运行 SimHub 等外接仪表软件
- **数据录制**: 支持热键触发录制，可设置录制时长
- **轨迹对比**: 导入历史数据与实时数据对比分析
- **曲线颜色管理**: 自定义对比曲线颜色和透明度
- **全局热键**: 支持系统级热键，即使窗口在后台也能触发录制

## 安装步骤

### 方式一：直接运行可执行文件

1. 下载 `dist/RAC_Speed_Logger.exe`
2. 双击运行即可

### 方式二：从源码运行

1. 克隆仓库
```bash
git clone https://github.com/your-username/rac-speed-logger.git
cd rac-speed-logger
```

2. 创建虚拟环境
```bash
python -m venv venv
# Windows
venv\Scripts\activate
# Linux/macOS
source venv/bin/activate
```

3. 安装依赖
```bash
pip install -r requirements.txt
```

4. 运行程序
```bash
python main.py
```

## 使用方法

### 连接游戏

1. 在游戏设置中启用 OutGauge 数据输出
2. 设置 OutGauge 端口（默认 4444）
3. 在本程序中点击"连接"按钮

### 多程序共享（与SimHub同时使用）

**方法一：端口共享**
- 本程序和 SimHub 连接同一端口即可

**方法二：数据转发**
1. 本程序连接 OutGauge 端口（如 4444）
2. 勾选"启用数据转发"
3. 设置转发端口（如 4445）
4. SimHub 连接到转发端口

### 录制数据

1. 设置录制时长
2. 设置热键组合（如 Ctrl+F11）
3. 可选择"使用全局热键"
4. 点击"开始录制"或按热键触发

### 轨迹对比

1. 切换到"轨迹对比"标签页
2. 点击"导入日志"导入历史数据
3. 右键点击导入的轨迹可设置颜色、时间对齐等

## 项目结构

```
rac-speed-logger/
├── main.py              # 主程序源码
├── requirements.txt     # Python依赖
├── RAC_Speed_Logger.spec # PyInstaller打包配置
├── CAR_converted.ico    # 应用图标
├── google note sans.ttf # 字体文件
├── VERSION_NOTES.md     # 版本说明
└── dist/                # 打包输出目录
    └── RAC_Speed_Logger.exe
```

## 技术栈

- **Python 3.14**
- **PyQt6** - GUI框架
- **pyqtgraph** - 实时图表绘制
- **PyInstaller** - 打包工具

## 开发指南

### 打包为可执行文件

```bash
# 激活虚拟环境后
pyinstaller --clean RAC_Speed_Logger.spec
```

### 热键功能测试

```python
# 在Python控制台中
window = MainWindow()
window.test_hotkey_functionality()
```

## 贡献指南

1. Fork 本仓库
2. 创建特性分支 (`git checkout -b feature/AmazingFeature`)
3. 提交更改 (`git commit -m 'Add some AmazingFeature'`)
4. 推送到分支 (`git push origin feature/AmazingFeature`)
5. 创建 Pull Request

## 许可证

MIT License

## 致谢

- OutGauge 协议由 Live for Speed 团队设计
- 感谢所有贡献者的支持
