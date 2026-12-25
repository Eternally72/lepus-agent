<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/logo-white.svg">
    <img src="brand/logo-black.svg" width="128" alt="Lepus 星轨标识">
  </picture>
</p>

# Lepus · 星轨

Lepus 是天兔座的拉丁名。从左下的圆点出发，沿两段断线，越过中间的四角星，到达右上方的另一个点。视线会补上空隙。图形外侧的弧线勾出兔耳，落下的一笔写成 L。

标识只用黑与白。文件名中的 `black` 和 `white` 指图形本身的颜色。独立标识和组合字标均为透明底，文字已转成路径。

## 选择素材

| 场景 | 文件 |
| --- | --- |
| 仓库首页、文档标题 | 组合字标 [黑](brand/wordmark-black.svg) · [白](brand/wordmark-white.svg) |
| 独立标识，建议 48 px 以上 | 矢量 [黑](brand/logo-black.svg) · [白](brand/logo-white.svg) |
| 需要透明位图的应用 | 1024 × 1024 PNG [黑](brand/logo-black.png) · [白](brand/logo-white.png) |
| 项目头像 | [黑底白标](icons/avatar.png) · 512 × 512，四角留出圆形裁切空间 |
| 标签页和小图标 | [SVG](icons/icon.svg) · [32 px](icons/icon-32.png) · [16 px](icons/icon-16.png)，省去断线并放大星点 |
| GitHub 链接分享 | [社交预览图](social-preview.png) · 1280 × 640 |
| README 终端预览 | [欢迎页](terminal/start-mint.png) · [对话](terminal/chat-mint.png) · [工具记录](terminal/tools-mint.png) |

缩放时保持宽高比，在四周至少留出一颗四角星的宽度。修改轮廓时从 `brand/` 下的 SVG 开始，同时更新反白版本。小图标单独调整了笔画和间距。

## 终端预览

`terminal/` 中的图片来自 Textual 的 88 × 23 终端画面，外加展示用窗口边框和星轨背景。首页在浅色模式使用薄荷主题，在深色模式使用[石墨欢迎页](terminal/start-graphite.png)、[对话](terminal/chat-graphite.png)和[工具记录](terminal/tools-graphite.png)。实际启动主题由用户选择。

演示在临时工作区中使用虚构项目 Atlas。模型回答和调用请求由测试替身提供，`read_file` 读取示例文件，`Ctrl+T` 展示本次调用。更新预览时请保留两套主题，避免带入个人路径、真实对话或凭据。

## 终端标识

[终端资源](../src/lepus_agent/branding/)随 Python 包一起安装。CLI 和 TUI 共用一份排版逻辑，终端直接读取文本文件。

- [完整点阵](../src/lepus_agent/branding/mark.txt)用于较宽的 TUI 欢迎页。
- [紧凑点阵](../src/lepus_agent/branding/compact.txt)用于交互式 CLI 和较小的 TUI 窗口。
- [ASCII 版](../src/lepus_agent/branding/ascii.txt)供 CLI 在简易终端或非 UTF-8 输出环境下使用。

点阵依赖等宽字体的盲文字符支持。窗口过小时，TUI 只显示名称。TUI 恢复已有会话时直接展示历史，CLI 在单次问答和管道输入时跳过标识。

## GitHub 展示

[项目首页](../README.md)用 `<picture>` 跟随背景切换字标。下面的分享图需要在仓库的 [Settings → Social preview](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/customizing-your-repositorys-social-media-preview) 中单独上传。

![Lepus 字标居中，两段星轨分别延伸至左下和右上角](social-preview.png)
