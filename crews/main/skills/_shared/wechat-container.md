# 微信模块共享配置

`wx-group-hunter` 与 `wx-mp-hunter posts-list` 使用同一套 `WECHAT_LINUX_CONTAINER_*` 环境变量，由 `_shared/wechat_container.py` 解析。无需为两个技能分别配置容器。

| 变量 | 用途 |
|---|---|
| `WECHAT_LINUX_CONTAINER_CONTAINER` | 指定容器名或 ID；默认自动发现运行中的微信模块容器 |
| `WECHAT_LINUX_CONTAINER_BASE_URL` | API HTTP(S) 地址，支持路径前缀；默认从容器的 `8899/tcp` 宿主机映射推导 |
| `WECHAT_LINUX_CONTAINER_TOKEN` | API Token；优先于配置文件和自动发现 |
| `WECHAT_LINUX_CONTAINER_CONFIG` | 显式指定宿主机 TOML 配置文件，读取 `[api] token` |

配置由 IT Engineer 按实例维护。Token 不写进命令参数、回复或技能目录。变量前缀、容器名与 API 地址约定沿用 OSBI-net；不再读取旧的 `WX_BIZ_CONTAINER` 和 `WECHAT_API_*` 变量。

## 自动发现

1. 优先使用显式指定的容器；否则通过当前 Docker context 读取运行中的容器。默认名称 `wechat-linux-container` 可直接识别，改名的容器按 API 端口及微信数据挂载识别，不依赖镜像私有名称。
2. 找到多个候选时停止，要求设置 `WECHAT_LINUX_CONTAINER_CONTAINER`。不自动挑选其中一个。
3. API 地址按实际端口映射推导，例如容器内 `8899` 映射到宿主机 `18899`，自动使用宿主机端口。远程 Docker context、未发布 API 端口或仅绑定特定网卡时，显式设置 `WECHAT_LINUX_CONTAINER_BASE_URL`。
4. 未显式配置 Token / TOML 时，从已选容器内挂载的 `config.toml` 或标准位置 `/home/wechat/config.toml` 读取 `[api] token`。不扫描宿主机其他项目目录，不打印配置原文。
5. 自定义 API 地址与已发现的本地端口不一致时，必须显式提供 Token 或 TOML；不把自动发现的本地凭据发往其他地址。
6. API 地址与 Token 均显式设置时，群聊读取无需 Docker。只有 Token / TOML 但没有地址时仍会尝试发现实际端口；未发现容器时默认 `http://127.0.0.1:8899`。

`wx-mp-hunter posts-list` 仅需容器选择，不要求 API Token。公众号账号数据目录保持在容器内自动定位；普通 `fetch`、图片下载和 `homepage` 不读取这套容器配置，也不触发 Docker 发现。

配置发现只检查 Docker 元数据和读取配置文件，不请求登录状态、聊天内容或 API 探活，不启动、重启或修改容器。执行具体业务命令时才调用相应 API 或读取文章推送。
