#!/usr/bin/env bash
# 启动脚本：把环境文件加载进环境变量后运行 python3 -m gm001。
# - 环境文件路径由 GM001_ENV_FILE 指定（operator-maintained; path is set in the environment）。不设则不加载。
# - 只解析 KEY=VALUE 行，不 source、不执行文件内容；不打印任何值；不开 set -x。
# - 只导出白名单里的变量名（02 定稿第 5.3 节的厂商标准名），其余行忽略。
# - 只读 GM001_ENV_FILE 指向的那一个文件；不碰 .env.bak* 等任何其他文件。
# - 环境文件权限必须是 600，否则拒绝启动。
set -euo pipefail
set +x
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "${GM001_ENV_FILE:-}" ]; then
  if [ ! -f "$GM001_ENV_FILE" ]; then
    echo "环境文件不存在：$GM001_ENV_FILE" >&2; exit 3
  fi
  perm="$(stat -c %a "$GM001_ENV_FILE")"
  if [ "$perm" != "600" ]; then
    echo "环境文件权限须为 600（当前 $perm），拒绝加载" >&2; exit 3
  fi
  ALLOW="DEEPSEEK_API_KEY MOONSHOT_API_KEY ARK_API_KEY QIANFAN_API_KEY HUNYUAN_API_KEY OPENAI_API_KEY PERPLEXITY_API_KEY GEMINI_API_KEY DASHSCOPE_API_KEY GM001_SESSION_SECRET"
  n=0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
    line="${line#export }"
    if [[ "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      k="${BASH_REMATCH[1]}"; v="${BASH_REMATCH[2]}"
      case " $ALLOW " in *" $k "*) ;; *) continue ;; esac
      if [[ "$v" =~ ^\"(.*)\"$ ]] || [[ "$v" =~ ^\'(.*)\'$ ]]; then v="${BASH_REMATCH[1]}"; fi
      export "$k=$v"; n=$((n+1))
    else
      :  # 非 KEY=VALUE 行忽略，不显示内容
    fi
  done < "$GM001_ENV_FILE"
  unset line k v
  echo "已从环境文件加载白名单内的 $n 个变量（不显示值）" >&2
fi
cd "$HERE"
exec python3 -m gm001 "$@"
