# Agent 编码规范

## 规则

- 项目内所有 `*.py` 文件头部**固定标注** `#coding:gbk`，作为第一行。
- 文件实际内容统一使用 **UTF-8 编码**（无 BOM）保存。
- 编辑器/IDE 保存时保持 UTF-8，不要按 GBK 重新保存，也不要移除首行标注。

## 说明

- `#coding:gbk` 仅为固定标注，不代表文件真实编码。文件内容一律按 UTF-8 读取。
- 运行环境（量化平台等）按 UTF-8 解析脚本内容；该标注在环境中被忽略或仅作标识。
- 若需用原生 CPython 直接编译运行（`python -m py_compile`），UTF-8 内容配合 `#coding:gbk` 会报编码错误，属预期行为——平台内运行不受影响。

## 示例

```python
#coding:gbk
"""
脚本说明
"""

import datetime as _dt
...
```

## 检查项

新增或修改 `.py` 文件时：

1. 第一行固定为 `#coding:gbk`；
2. 文件以 UTF-8（无 BOM）保存；
3. 不要按 GBK 编码重新保存文件。
