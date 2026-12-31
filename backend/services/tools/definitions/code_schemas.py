"""
代码执行工具定义（行业标准:极简 system + 纯状态 attachments + tools 字段)

历史:之前用 OUTPUT_DIR/STAGING_DIR 变量层 + get_file 函数 + 业务流程教学
现状:相对路径直接写,LLM 看 tools + attachments 自主决策

适用范围:
  build_code_tools()                    → ERP Agent 用
  build_code_tools(include_workspace=True) → 主 Agent 用(同样描述,LLM 自己根据 attachments 决策)
"""

from typing import Any, Dict, List, Set

from config.message_presentation import PRESENTATION_COLORS_TEXT

CODE_INFO_TOOLS: Set[str] = {
    "code_execute",
}

CODE_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "code_execute": {
        "required": ["code", "description"],
        "properties": {
            "code": {"type": "string"},
            "description": {"type": "string"},
        },
    },
}

_DESCRIPTION = (
    "Python 计算与可视化沙盒。底层是 stateful Jupyter kernel,cwd=/workspace,可用执行时间受沙盒配置、单工具时限和本轮剩余预算共同限制，长任务请分步执行。\n"
    "已预置 pd，直接使用 pd.read_excel(path, nrows=5) 可快速检查表头。大表用原生 pandas 默认引擎逐行解析容易超时。直接 print(duckdb_excel_available) 查看 Excel 扩展状态，不能调用 globals()。openpyxl、pdfplumber、docx、pptx、PIL 等按需导入。\n"
    "\n"
    "同一内核中变量、import、DataFrame 跨调用保留。新建或重建后请从已有文件恢复所需数据，不要重复执行已交付的操作。\n"
    "支持计算/统计/聚合/排序/筛选、数据表格和导出 Excel/CSV/PDF。\n"
    "GRAPHICS — 职责边界\n"
    "数值、趋势、统计、分类比较和占比的交互数据图表（柱形图/折线图/饼图等） → emit_chart(option, title='') 输出 ECharts。\n"
    "流程、状态、调用关系、时序、类和系统关系图（流程图/时序图/状态图/类图/系统关系图/甘特图） → emit_diagram(source, title='', format='mermaid')。\n"
    "禁止用 Mermaid 做业务统计图，禁止用 ECharts 做时序图、状态图或类图。\n"
    "Plotly/Vega-Lite 仅供历史消息读取，新消息不得生成。\n"
    "\n"
    "数据图表范本:\n"
    "  emit_chart({\n"
    "    'xAxis': {'type': 'category', 'data': labels},\n"
    "    'yAxis': {'type': 'value'},\n"
    "    'series': [{'type': 'bar', 'data': values}],\n"
    "  }, title='2026-06-20 各平台订单数')\n"
    "\n"
    "关系图范本:\n"
    "  emit_diagram('flowchart TD\\nA[接单] --> B[审核]', title='订单处理流程')\n"
    "\n"
    "主题/字体/尺寸前端已注入,不要在 layout 里自定义 colorway/template/font/width/height。\n"
    "\n"
    "FILE / TABLE / IMAGE — 其他产物渲染\n"
    "  仅自动检测 '下载/' 第一层新增或修改的 .xlsx .xls .csv .tsv .png .jpg .jpeg .svg .pdf .docx .pptx 文件。\n"
    "  其他格式或子目录请显式调用 emit_file('下载/说明.txt')。交付状态以工具回执为准。仅有工作区路径不能声称已可下载。emit_table 最多展示 200 行，需要完整明细可另交付文件。\n"
    "     例: df.to_excel('下载/x.xlsx')  # 不需显式调 emit\n"
    "  cell 末尾的表达式 → 自动 display 富表示(Jupyter 风格)\n"
    "     例: df.head()  # 表格自动渲染\n"
    "  显式调 emit_* (可自定义 title/label):\n"
    "     以下 emit_* 是 code_execute 的 code 内置函数，已注入当前 kernel 的全局作用域，仅在 Python 代码中调用，无需 import，不是独立工具或 chat_tools 模块。\n"
    "     emit_chart(option: dict, title: str = '') -> None       # ECharts 数据图表\n"
    "     emit_diagram(source: str, title: str = '', format: str = 'mermaid') -> None\n"
    "     emit_file(path: str, label: str | None = None) -> None  # 下载卡片\n"
    "     emit_table(df, title: str = '', *, cell_styles=None) -> None  # 数据表格\n"
    "     emit_image(path: str, alt: str = '') -> None            # 静态图片(如 matplotlib 出的 PNG)\n"
    "  错误: 直接对 emit_xxx 发起 function_call (会报 Unknown sync tool)\n"
    "\n"
    "TABLE PRESENTATION — 可选展示契约\n"
    "rows/df 保留原始值，单元格不会解析 HTML/Markdown。\n"
    "cell_styles 是与数据行一一对应的 list[dict]，每行按列名指定样式；无样式的行用 {}。\n"
    f"样式仅支持 color（{PRESENTATION_COLORS_TEXT}）和 bold（bool），省略保持默认。\n"
    "用法：emit_table(df, cell_styles=[{'指标列': {'color': 'blue', 'bold': True}}, ...])。\n"
    "根据用户要求及指标含义选择颜色，前端不会从数值正负或箭头推断颜色；样式行数/列名必须匹配数据。\n"
    "\n"
    "PATHS — 全部相对字符串\n"
    "- 读用户上传: pd.read_excel('上传/2026-06/x.xlsx')    attachments 给 path 字段\n"
    "- 读 parquet: pd.read_parquet('staging/x.parquet')    attachments 给 parquet 字段\n"
    "- 读 ERP 结果: pd.read_parquet('staging/erp_xxx.parquet')\n"
    "- 写产物: df.to_excel('下载/x.xlsx')\n"
    "- 写缓存: df.to_parquet('staging/x.parquet')           复用前确认存在、版本和范围\n"
    "⚠ attachments 的 path/parquet 字段是字面字符串,**完整 copy 不要修改任何字符**\n"
    "  (尤其中英文混排的文件名:'4月销售-按订单' 不要美化为 '4 月销售 - 按订单',\n"
    "   文件名带空格/连字符也保留原样,否则路径不存在报 IOException)\n"
    "\n"
    "本轮获准执行代码、读取授权覆盖整个工作区且有真实可读路径时，可直接用 Python 读取原件分析。"
    "文件 ID 和资源引用不是路径，不得绕过局部读取限制。\n"
    "预注入的 pd.read_excel、pd.read_csv 省略 nrows 时默认最多读取 2000 行，恰好 2000 行不能判断是否读全。"
    "nrows=None 只取消此行数限制。Excel 原件限 100 MiB，多表按每表限行，核对工作表和表头。另行导入的 pandas 按原生规则读取。\n"
    "预置 pd.read_excel 默认用 calamine；重新 import pandas as pd 会覆盖预置 pd，原生读取可显式选 engine='calamine'。Excel 不支持 chunksize。第二行是表头时可用 pd.read_excel(path, sheet_name=0, header=1, nrows=None)，sheet_name=None 返回各表字典。可将核实范围的数据另存 Parquet 复用。\n"
    "仅当预置 duckdb_excel_available 为 True 时，duckdb.default_connection 已验证支持 read_xlsx。首行有标题时自动推断可能漏列，可按实测表头和列宽指定 range。中间可能有空行时用 stop_at_empty=false 并核实尾部；COUNT(*) 可能计入空行。扩展不可用时可选预置 pd。\n"
    "大型 CSV 可在同一次执行中用 for part in pd.read_csv(path, chunksize=50000): 分块累计至末尾，"
    "显式分块不受默认预览行数限制，支持 usecols、dtype、encoding、单字符 sep，要求各记录列数一致。"
    "大表全量聚合也可用预置受限连接 duckdb.default_connection.execute('SELECT count(*) FROM read_csv_auto(?)', [path]).fetchone()。分块节省内存，仍受单次执行时限约束。全量结论须覆盖至文件末尾，不跳过坏行，不将最大值当末行。解析报错时核对编码、分隔符、引号和换行；遇到超时或部分结果需说明未核实的范围。\n"
    "全量统计先核对工作表、覆盖范围和真实列名。已有同版本且范围足够的授权 Parquet 时，优先复用，"
    "大表可用 DuckDB 1.2.2 按需选列、筛选、聚合，不把样本当全量。路径用参数绑定，例如\n"
    "  con = duckdb.default_connection  # 使用预置的受限连接，path 取自可读回执\n"
    "  print(con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [path]).fetchall())\n"
    "  print(con.execute('SELECT count(*) AS \"行数\" FROM read_parquet(?)', [path]).fetchone())\n"
    "列名和别名用双引号，别名显式写 AS。不要写 SELECT sum(x) total 这类省略 AS 的形式，别名可能与关键字冲突。"
    "遇到错误按实际异常和行号修正，先确认依赖变量是否仍在，不重复执行已完成的写入。\n"
    "CLEAN DATA\n"
    "  按实际列检查数值类型、单位、日期和缺失值，保留编号前导零时指定 dtype=str。\n"
    "CAVEATS\n"
    "- DuckDB 方言: 中文列名双引号; 转日期 ts::DATE; 拼接 ||; DATE_TRUNC('month', ts)\n"
    "- Excel 导出: engine='xlsxwriter',自动处理 NaN/Timestamp\n"
    "- 代码语法全英文半角(中文 ,();: 会让 SQL 解析失败)\n"
    "- 大数据处理（SQL GROUP BY、LIMIT、merge/groupby/pivot/rename）受 4GB 内存限制，全量加载可能导致 OOM。\n"
    "- 无网络，勿尝试联网安装包或扩展 / 禁止 sys/subprocess / 删文件用 file_delete 工具"
)

def build_code_tools(
    include_workspace: bool = False,
) -> List[Dict[str, Any]]:
    """构建 code_execute 工具定义(行业标准 Function Calling 格式)。

    include_workspace 参数保留以兼容历史 API,新协议下两个版本描述相同。
    """
    return [
        {
            "type": "function",
            "function": {
                "name": "code_execute",
                "description": _DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "code": {
                            "type": "string",
                            "description": (
                                "请使用同步 Python 代码，不支持 await、async for 或 async with。"
                                "print() 可输出文本。"
                            ),
                        },
                        "description": {
                            "type": "string",
                            "description": (
                                "代码功能描述（如「统计各店铺今日成交额」），"
                                "用于执行日志审计。"
                            ),
                        },
                    },
                    "required": ["code", "description"],
                },
            },
        },
    ]
