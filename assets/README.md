<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/logo-white.svg">
    <img src="brand/logo-black.svg" width="128" alt="Lepus 星轨标识">
  </picture>
</p>

# Lepus · 星轨

Lepus 是天兔座的拉丁名。从左下的圆点出发，沿两段断线，越过中间的四角星，到达右上方的另一个点。图形外侧的弧线勾出兔耳，落下的一笔写成 L。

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
| README 终端预览 | [CLI](terminal/cli-ink.png) · [新会话](terminal/start-ink.png) · [TUI 对话](terminal/chat-ink.png) · [工具摘录](terminal/excerpt-ink.png) |

缩放时保持宽高比，在四周至少留出一颗四角星的宽度。修改轮廓时从 `brand/` 下的 SVG 开始，同时更新反白版本。小图标单独调整了笔画和间距。

## 终端预览

首页按系统配色显示[墨黑](terminal/chat-ink.png)或[素白](terminal/chat-paper.png)主题。[CLI](terminal/cli-ink.png) 保留原生滚动记录。TUI 将输入框固定在底部，按 `Ctrl+O` 展开[工具摘录](terminal/excerpt-ink.png)。

截图按 96 列终端排版，来自 CLI 的终端输出和 Textual 的渲染结果。Atlas 项目和模型回复为固定测试数据，工具内容来自 `read_file` 实际读取的 README。更新截图时请同时检查浅色和深色主题，去除个人路径、会话内容和凭据。

仓库中保留了 v1.0.0 的[薄荷](terminal/chat-mint.png)与[石墨](terminal/chat-graphite.png)界面，便于与已发布版本核对。

## 终端标识

CLI 和 TUI 共用[三行星轨标识](../src/lepus_agent/branding/__init__.py)和[开场排版](../src/lepus_agent/commands/welcome.py)。[新会话](terminal/start-ink.png)显示模型和工作目录。窄窗口省去点阵，优先保留文字。点阵依赖等宽字体的盲文字符支持。

完整的终端标识仍随 Python 包安装，包括[完整点阵](../src/lepus_agent/branding/mark.txt)、[紧凑点阵](../src/lepus_agent/branding/compact.txt)和 [ASCII 版](../src/lepus_agent/branding/ascii.txt)。

## GitHub 展示

[项目首页](../README.md)用 `<picture>` 跟随背景切换字标。下面的分享图需要在仓库的 [Settings → Social preview](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/customizing-your-repositorys-social-media-preview) 中单独上传。

![Lepus 字标居中，两段星轨分别延伸至左下和右上角](social-preview.png)
