from pathlib import Path

SHUBAO_BRAND = (Path(__file__).parent / "static" / "brand-login.jpg").is_file()


def navigation(request):
    actor = getattr(request, "actor", None)
    if actor is None:
        return {"shubao_brand": SHUBAO_BRAND}
    groups = [
        ("控制面", [("overview", "概览", "⌂")]),
        ("智能体治理", [("agents", "企业 Agent", "◎")]),
    ]
    if actor.admin or actor.manager:
        groups[1][1].extend(
            [
                ("resources", "资源库", "✦"),
                ("grants", "分发与授权", "♙"),
                ("credentials", "连接器凭证", "▣"),
            ]
        )
        groups.append(
            (
                "平台治理",
                [("models", "模型与额度", "◈")],
            )
        )
        if actor.admin:
            groups[-1][1].append(("audit", "管理审计", "▤"))
    run_pages = [("runs", "Session / Trace", "≋")]
    if actor.admin or actor.manager:
        run_pages.insert(0, ("monitor", "运行监控", "◉"))
    groups.append(("智能体运行", run_pages))
    return {
        "nav": groups,
        "shubao_brand": SHUBAO_BRAND,
        "tabs": [
            ("config", "Agent 配置"),
            ("versions", "版本管理"),
            ("capabilities", "技能"),
            ("access", "员工授权"),
            ("runtime", "运行监控"),
        ],
    }
