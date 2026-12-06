"""平台代码表（02 定稿 md5 fd39ea89 第 5.3 节）。

answer.platform 存代码（小写）；展示和 E-EN2 导出用中文名。
有官方 API 的平台各一把密钥，用厂商标准环境变量名（主管 22:19／22:20 更正）；
qianwen（千问人工 App／网页记录，含 E-EN2 样本）、yuanbao（元宝人工记录）没有 API，不需密钥。
yuanbao 与 hunyuan、qianwen 与 dashscope 不混用。
"""

# 代码 → (展示名, 密钥环境变量名或 None, 说明)
PLATFORMS = {
    "deepseek": ("DeepSeek", "DEEPSEEK_API_KEY", "DeepSeek API"),
    "kimi": ("Kimi", "MOONSHOT_API_KEY", "Moonshot API"),
    "doubao": ("豆包", "ARK_API_KEY", "火山方舟 API"),
    "qianfan": ("百度千帆", "QIANFAN_API_KEY", "只做内部小量试跑"),
    "hunyuan": ("腾讯混元", "HUNYUAN_API_KEY", "混元 API 记录"),
    "openai": ("OpenAI", "OPENAI_API_KEY", "P4"),
    "perplexity": ("Perplexity", "PERPLEXITY_API_KEY", "Agent API web_search"),
    "gemini": ("Gemini", "GEMINI_API_KEY", "联网字段一律关闭；D8 批准启用后才有"),
    "dashscope": ("千问API", "DASHSCOPE_API_KEY", "百炼，等 API 接通后"),
    "qianwen": ("千问", None, "人工 App／网页记录，含 E-EN2 样本"),
    "yuanbao": ("元宝", None, "人工 App／网页记录"),
}

_ALIASES = {"百度": "qianfan", "千帆": "qianfan", "混元": "hunyuan", "Google": "gemini", "百炼": "dashscope"}
_BY_NAME = {v[0]: k for k, v in PLATFORMS.items()}
_BY_NAME.update(_ALIASES)


def code_of(name_or_code: str) -> str:
    s = (name_or_code or "").strip()
    if s.lower() in PLATFORMS:
        return s.lower()
    c = _BY_NAME.get(s) or {k.lower(): v for k, v in _BY_NAME.items()}.get(s.lower())
    if c:
        return c
    raise KeyError(s)


def display(code: str) -> str:
    return PLATFORMS.get(code, (code,))[0]


def key_env(code: str) -> str | None:
    return PLATFORMS[code][1]


def keyed_platforms() -> list[str]:
    return [c for c, v in PLATFORMS.items() if v[1]]
