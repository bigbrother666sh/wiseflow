---
name: youtube-publish
description: 上传并提交 YouTube 视频，设置标题简介、标签、封面、公开或私享及定时发布，并保存防重收据与发布记录；按明确授权删除自己的视频。
---

# YouTube 视频发布

复用 `youtube-hunter login/export` 保存的账号及其原 `youtube` 专属 profile、指纹与 UA，通过 Xiaobei Browser 执行网页部分；不新增 Chromium、依赖包或浏览器安装。原 profile 或导出身份缺失/变化时停止，按原登录入口重新导出，不创建新身份承接旧 Cookie。

先核对用户的发布授权、账号、视频最终版本、标题简介、标签、封面、可见范围与时间。默认预览；已有对应动作授权时加 `--confirm` 执行。不要额外重复征求已有授权。需要核对已确认的视频成品时传 `--video-approval`。

```bash
youtube-publish publish --account default --source-folder /绝对路径/youtube/outputs/作品 --video /绝对路径/final.mp4 --title '标题' --text '简介' --visibility private
youtube-publish publish --account default --source-folder /绝对路径/youtube/outputs/作品 --video /绝对路径/final.mp4 --title '标题' --text '简介' --visibility private --confirm
youtube-publish methods
youtube-publish delete 'https://www.youtube.com/watch?v=视频ID' --account default
```

执行发布时使用与预览相同的作品目录和参数。每个 `--tag` 提供一个标签；`--cover` 接受本地图片，频道须先开通自定义封面。`--schedule` 使用含时区的未来 ISO 时间，先建成私享，按计划转公开。未设置定时时可见范围为 `public` 或 `private`，默认 `public`。媒体使用现有本地文件，不自动改剪成片。AI 声明未接入；任务要求平台 AI 声明时交用户在 Studio 完成，不能宣称脚本已设置。

登录、上传与会话在客户端完成，账号鉴权继续使用 Relay；Xiaobei Browser 页面运行 Google 提供的网页环境校验。该浏览器适配尚待真实账号验证；遇到平台不接受时明确停止，不宣称已验证可用。人工验证码或重新输入密码按平台要求交用户完成，不自动求解、不切账号或出口重试。

浏览器与 API 使用相同出口和已导出的 UA。专属窗口正被其他任务或登录流程使用时等待，不接管、关闭或切换已有窗口。发布在原 profile 中以无头模式启动自有任务并持有 lease，完成后关闭本任务启动的 session，保留 profile 和登录态。

`publish-result.youtube.json` 保存提交结果。创建请求无确定结果时先用 `youtube-engagement list` 或 Studio 核对，禁止删收据、换目录或自动重发。已返回 ID 而封面/标签/定时设置失败时，按该 ID 补设置，不重新上传；重复执行同目录保留并返回原结果。收据已有结果但记录入库失败时，重跑只补记录。

返回 `created=true` 表示视频记录已创建；公开处理、可播放状态仍可能未知，不能向用户报告已公开可播。私享视频与定时作品分别说明实际范围和计划时间。删除只有在用户明确授权对应视频后加 `--confirm`，删除请求结果未知时先在 Studio 核查，不能自动重试。删除不会清理历史发布记录。
