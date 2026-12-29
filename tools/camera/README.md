# 前摄解码器

本机通过 RTSP over TCP 从 `rtsp://192.168.1.105:8554/test` 接收 H.264。实测为 640 × 480，约 30 帧/秒。此次设备对 `/test_hd` 返回 404。所有网页共用一个拉流进程，只保留最新 JPEG，不写入照片或视频文件。

请先在项目根目录双击 `Setup-X30.cmd`，向导会将带哈希校验的依赖安装在项目下的 `.venv`，并调用 FFmpeg 做自检。只重装环境、保留原网络配置可以执行以下命令。

```powershell
py -3 -B -X utf8 setup_x30.py --install-only
```

模块优先调用本目录下的 `imageio_ffmpeg/binaries/ffmpeg*.exe`。常规安装从虚拟环境的 imageio-ffmpeg 取解码器。也可使用系统 PATH 中支持 `-fps_mode passthrough`、RTSP 和 H.264 的 FFmpeg。启动看板不需要运行 pip 或联网下载。

本地安装来自 [imageio-ffmpeg 0.8.2](https://pypi.org/project/imageio-ffmpeg/0.8.2/) 的 Windows x64 wheel，包含 [Gyan.dev](https://www.gyan.dev/ffmpeg/builds/) 编译的 FFmpeg 9.0.2 Essentials（GPL v3 或更高版本）。若向他人传递项目，推荐仅提供项目源文件和依赖清单，由接收方在本机安装。重新分发二进制时请遵守 [FFmpeg 许可条款](https://ffmpeg.org/legal.html)。
