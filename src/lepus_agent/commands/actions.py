"""First arguments offered by the terminal. Domain parsers still validate the line."""

from lepus_agent.skills.commands import READ_ONLY
from lepus_agent.skills.maintenance import ACTIONS

TUI_SKILLS = (
    READ_ONLY | ACTIONS.keys() | {"install", "update", "apply", "discard", "index"}
)

_SKILLS = {
    "list": "查看全部技能 [关键词]",
    "show": "查看技能原文 名称 [--version 版本]",
    "history": "查看版本历史 名称",
    "diff": "对比版本 名称 旧版 [新版]",
    "pending": "查看待发布差异 名称",
    "preview": "预览外部技能 来源 [--scope project|global]",
    "install": "导入技能 来源 [--scope project|global]",
    "update": "暂存更新 范围/名称 --version 当前版本",
    "apply": "发布更新 范围/名称 更新编号 --version 当前版本",
    "discard": "放弃更新 范围/名称 更新编号",
    "enable": "启用技能 范围/名称 版本",
    "disable": "停用技能 范围/名称 版本",
    "rollback": "恢复旧版 范围/名称 旧版 --version 当前版本",
    "scan": "扫描托管目录",
    "index": "建立本项目的技能简介索引 [--clear]",
    "check": "检查重复与依赖 [--limit 数量] [--after 起点]",
    "merge-preview": "对照规则 保留技能 参考技能",
    "archived": "查看归档技能",
    "audit": "查看维护记录 [编号]",
    **{
        name: f"{description} 范围/名称 版本"
        for name, description in ACTIONS.items()
        if name != "importance"
    },
    "importance": "标注重要性 范围/名称 版本 0～1|clear",
}

_GROUPS = {
    "/login": {"new": "添加订阅账户或工作区"},
    "/model": {
        "api": "切换到已配置的 API Key",
        "background": "后台模型 [off|same]，或从当前账户选择",
    },
    "/profile": {"edit": "编辑 USER.md 中的个人偏好"},
    "/memory": {
        "index": "查看当前项目的长期索引",
        "notes": "查看 USER.md 和 MEMORY.md",
        "forget": "移除摘要及关联原文索引 编号",
    },
    "/task": {
        "start": "开始可恢复任务 问题",
        "impact": "查看关联的摘要、技能和工作流 编号",
        "feedback": "评价任务结果 编号 helpful|unhelpful|clear",
        "pause": "暂停任务 编号",
        "resume": "恢复任务 编号",
        "resolve": "核对操作 编号 done|skip",
        "discard": "放弃暂存 编号",
    },
    "/inbox": {"all": "包括已读的通知", "pending": "仍需本人确认的计划任务"},
    "/runtime": {
        "status": "当前项目的运行状态",
        "start": "在后台处理计划，退出终端后继续",
        "sleep": "暂停领取任务，可指定时长，如 2h",
        "wake": "唤醒助理，处理到期计划",
        "stop": "本项结束后停止后台运行",
        "serve": "在当前终端持续运行",
    },
    "/notify": {
        "status": "查看本项目的桌面通知设置",
        "test": "发送一条系统测试提示，不改变开关",
        "on": "开启数量提醒，需要调度器运行",
        "off": "关闭桌面通知，保留收件箱",
        "quiet": "设置免打扰 HH:MM HH:MM [时区] 或 off",
    },
    "/event": {
        "send": "提交本机事件 来源 唯一标识 正文",
        "status": "查看处理结果 事件编号",
    },
    "/remind": {
        "in": "延迟提醒 时长 内容",
        "at": "定时提醒 带时区的时间 内容",
        "every": "周期提醒 间隔 内容",
        "daily": "每日提醒 HH:MM [--tz 时区] 内容",
        "weekdays": "周一至周五提醒 HH:MM [--tz 时区] 内容",
    },
    "/schedule": {
        "on-event": "登记本机事件 来源 [--runs 次数] [--then 分析要求]",
        "on-change": "文件变化时通知或分析 间隔 路径 [--then 问题]",
        "daily": "每天 HH:MM [--tz 时区] 问题",
        "weekdays": "周一到周五 HH:MM [--tz 时区] 问题",
        "list": "查看项目计划",
        "at": "定时执行 带时区的时间 [--review] 问题",
        "in": "延迟执行 时长 [--review] 问题",
        "every": "周期执行 间隔 [--at 首次时间] [--runs 次数] 问题",
        "show": "查看执行记录 编号",
        "result": "查看已保存回答 编号 [任务编号]",
        "pause": "暂停计划 编号",
        "resume": "恢复计划 编号",
        "cancel": "取消计划 编号",
        "run": "执行到期计划",
        "watch": "持续检查并执行到期计划",
    },
    "/plugin": {
        "list": "查看项目插件",
        "show": "查看插件详情 编号",
        "add": "安装插件 相对路径.py",
        "enable": "启用插件 编号",
        "disable": "停用插件 编号",
        "remove": "移除插件 编号",
    },
    "/workflow": {
        "discover": "查看可复用的只读操作",
        "list": "查看工作流候选",
        "show": "查看详情 候选编号",
        "propose": "提出候选 名称 任务编号 任务编号 --authorize",
        "approve": "审核通过 候选编号",
        "reject": "拒绝候选 编号",
        "revoke": "撤销候选 编号",
        "evaluate": "对照评测 候选编号",
        "publish": "发布 候选编号 评测编号 --confirm",
        "active": "查看已发布工作流",
        "rollback": "预览回退 发布编号 [--confirm]",
    },
    "/sandbox": {
        "diff": "预览工作区变更",
        "apply": "确认写回",
        "discard": "放弃待审变更",
        "undo": "撤回上次写回",
        "check": "核对中断的写入",
        "reconcile": "确认核对结果",
    },
    "/skills": _SKILLS,
    "/learn": {
        "inbox": "查看记忆、技能与工作流的待审项",
        "turns": "查看最近会话轮次",
        "observations": "查看学习观察",
        "proposals": "查看学习建议",
        "proposal": "查看提案 标识",
        "review": "审核提案",
        "generate": "生成候选 标识或技能",
        "candidates": "列出全部候选",
        "candidate": "查看候选 编号",
        "evaluate": "评估候选 编号 --file 样例",
        "evaluations": "查看评估报告列表",
        "evaluation": "复核评估 编号",
        "judge": "判定发布资格 候选编号",
        "decisions": "列出发布判定",
        "decision": "复核发布判定 编号",
        "maintain": "变更维护权限 项目技能 版本 agent|user",
        "rollout": "复核代批发布 判定编号",
        "rollouts": "列出代批记录",
        "rollout-info": "查看代批记录 发布编号",
        "pause": "紧急停用 发布编号 原因",
        "restore": "恢复发布前内容 发布编号 原因",
        "mark": "标记轮次 轮次 verified|priority|clear",
        "feedback": "评价技能 轮次 helpful|unhelpful|clear",
        "list": "查看技能草稿",
        "show": "查看草稿 编号",
        "discard": "删除草稿 编号",
        "rules": "查看规则 目标",
        "edit": "编辑规则 目标 修改要求",
        "patches": "列出补丁",
        "patch": "查看补丁 编号",
        "revise": "修订补丁 编号 新正文",
        "approve": "批准补丁 编号",
        "reject": "拒绝补丁 编号",
        "publish": "预览并发布 draft/编号、patch/编号 或 decision/编号",
        "releases": "查看发布记录",
    },
}


def actions(name: str, surface: str) -> dict[str, str]:
    if name == "/open":
        from lepus_agent.tools.desktop import APPS

        return APPS.copy()
    group = _GROUPS.get(name, {})
    if name in {"/login", "/logout", "/model"}:
        from lepus_agent.provider.subscriptions import providers

        verb = {"/login": "登录", "/logout": "退出", "/model": "选择模型"}[name]
        return {s.key: f"{s.name} · {verb}" for s in providers()} | group
    if surface == "tui" and name == "/skills":
        return {key: label for key, label in group.items() if key in TUI_SKILLS}
    return group
