# Windows x64 构建依赖

从项目根目录运行 `prepare-wheels.bat -PythonVersion 3.15`，将该版本的 wheel 包下载到这里。每个 Python 小版本拥有自己的子目录。把对应子目录随项目复制到离线电脑后，可运行 `build.bat -Offline -PythonVersion 3.15`。
