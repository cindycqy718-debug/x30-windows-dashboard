# 协作开发

先阅读 [Windows 快速上手](README.md) 和 [实测记录](docs/实测记录.md)。没有机器狗也可以写解析器、修改网页和跑离线测试。实机接入先由设备负责人安排好使用时间和独占 IP。

## 参与方式

1. 在 GitHub 上 Fork 本仓库，克隆自己的副本。有写权限的同学可以直接从主仓库创建分支。
2. 在根目录运行 `git switch -c feature/imu-export`，按任务改分支名。安装环境后测试，提交一个主题的改动。
3. 用 `git status --short` 和 `git diff --cached` 核对待提交文件，推送自己的分支。向本仓库 `main` 发起 Pull Request，说明复现步骤、预期与实际结果、影响的接口和验证范围。
4. 涉及实机控制的改动，说明请求目标、动作、失败处理、是否会重发和现场验证情况。未实测请明确标注。离线测试中只使用构造报文、模拟传输或回环地址。

**公开仓库不收现场数据。** 不要提交 `x30.local.json`、热点名或密码、设备编号、铭牌、访问令牌、密钥、完整串口记录、地图、视频、截图、动作记录、原始日志、厂商安装包或授权材料。排障时使用已脱敏的最小样例。不要用 `git add -f` 绕过忽略规则。

## 本地检查

双击 `Test-X30.cmd` 会运行 Python 单元测试，有 Node.js 时也会运行网页逻辑测试。完整检查建议在项目根目录执行以下 PowerShell 命令。Node.js 仅用于开发测试，实测环境为 24.x。Wi-Fi 测试使用内存中的模拟数据，不修改网络。

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m unittest discover
node --check web/app.js
node --check web/cloud.js
node --test test_control_ui.cjs
powershell.exe -NoProfile -NonInteractive -File .\tests\Test-Wifi.ps1
git diff --check
```

## 离线安装

在一台可上网的 Windows x64 电脑上，进入同一版本的项目目录运行以下命令。

```powershell
py -3 -m pip download --only-binary=:all: --no-deps --require-hashes --no-cache-dir -r requirements.txt -d .wheels
```

将完整的 `.wheels` 文件夹复制到目标电脑的项目根目录。目标电脑需已有 64 位 Python 和 venv。`Setup-X30.cmd` 发现 `.wheels` 时只从该目录安装，缺少文件时需补齐或移走该目录再联网安装。安装器会核对依赖哈希。换电脑应重新填写配置。

## 从哪儿改起

| 任务 | 文件 |
|---|---|
| 电脑安装、网络配置、路由检查 | `setup_x30.py`、`x30_settings.py`、`X30-WiFi.ps1`、`check_wlan.py`、`guide_log.py`、`read_x30.py` |
| 本机网页服务、数据源调度 | `dashboard.py`、`telemetry.py` |
| 页面、点云渲染 | `web/index.html`、`web/app.js`、`web/cloud.js`、`web/style.css` |
| TCP 查询、姿态反馈 | `x30.py`、`posture.py` |
| ROS 1、相机、选装负载识别 | `ros_read.py`、`sensor_hub.py`、`camera_hub.py`、`payloads.py` |
| 测试机六气体 | `ms600_udp.py`。使用机载服务，普通同学无需打开串口 |
| 替代串口方案，仅供维护人员评估 | `ms600_rtu.py`、`ms600_reader.py`、`ms600_relay.py`、`ms600_link.py`、`build_ms600.py` |
| TCP 电脑手柄 | `motion.py` 处理开始运动、方向输入、清零和停步，`sensor_hub.py` 估计踏步时的净速度。相关测试见 `test_motion.py`、`test_sensor_hub.py`、`test_control_ui.cjs` |
| 独立 UDP 实验接口 | `manual.py`。单元测试与实机验证请分开记录 |

改动启动方式或运动逻辑时，请检查三个模式。直接运行 `dashboard.py` 默认为只读，`--tcp-posture` 仅开放单次起卧和软急停，`--dashboard` 启动统一看板。保留 `X30-Posture-Only.cmd` 作为仅起卧入口。测试持续踏步时应覆盖无方向输入、松键清零后恢复踏步、主动停止、页面失焦和通信异常。请勿在自动化测试中连接实机。

浏览器和后端在同一台电脑。用 `Invoke-RestMethod http://127.0.0.1:8765/api/status` 可在本机查看状态结构，其中可能含本地网卡、热点和实时数据，切勿整段贴到公开 Issue。`/api/health` 返回服务标识，响应头 `X-X30-Mode` 表示运行模式。不要将网页会话令牌写入日志。

维护人员仅在**没有机载采集服务、已核对串口独占和实际协议**时评估替代方案。运行 `.\.venv\Scripts\python.exe -B build_ms600.py` 可在本机生成审阅包，内含当前电脑的回传 IP。打包不会上传或部署到机器人。不要与机载采集程序同时轮询。

## 第三方组件

网页图标保留 [Lucide 许可](web/LUCIDE-LICENSE.txt)。串口组件附 [pySerial 许可](tools/LICENSE-pySerial.txt)。FFmpeg 由用户本机安装，见[摄像头依赖说明](tools/camera/README.md)。请勿把厂商的固件或私有协议文档直接加入仓库。
