# sandbox_runner.py
import sys
import json
import io
import contextlib
import ast

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


from _sandbox_builtins import get_safe_builtins

_SAFE_BUILTINS = get_safe_builtins()

def _restore_df(payload_df):
    if payload_df is None:
        return None
    import pandas as pd
    import sandbox_codec
    if isinstance(payload_df, dict) and payload_df.get(sandbox_codec.PIL_MARKER):
        img = sandbox_codec.decode_result(payload_df)
        if sandbox_codec.Image is None or not isinstance(img, sandbox_codec.Image.Image):
            raise RuntimeError("沙箱无法还原图片 df（PIL 缺失或 payload 损坏）")
        return img
    obj = sandbox_codec.decode_result(payload_df)
    if obj is not None:
        return obj
    df = sandbox_codec.decode_table(payload_df)
    if df is not None:
        return df
    df = pd.DataFrame(
        data=payload_df.get("data"),
        index=payload_df.get("index"),
        columns=payload_df.get("columns"),
    )
    for col, dt in (payload_df.get("dtypes") or {}).items():
        try:
            df[col] = df[col].astype(dt)
        except Exception:
            pass
    return df

def main():
    payload = json.loads(sys.stdin.read())
    code = payload["code"]

    try:
        from PIL import Image as _PILImage
        from PIL import ImageDraw as _PILImageDraw
        _orig_save = _PILImage.Image.save
        def _sandbox_disabled_save(self, fp, *args, **kwargs):
            if not isinstance(fp, io.BytesIO):
                raise RuntimeError(
                    "沙箱环境禁止 Image.save() 写磁盘。图片对象需保存到变量 result，"
                    "调用 export_result 工具导出图片文件。"
                )
            return _orig_save(self, fp, *args, **kwargs)
        _PILImage.Image.save = _sandbox_disabled_save
    except ImportError:
        _PILImage = None
        _PILImageDraw = None

    _DEFAULT_FONT = None
    try:
        from PIL import ImageFont as _PILImageFont
        for _fn in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"):
            try:
                _DEFAULT_FONT = _PILImageFont.truetype(_fn, 24)
                break
            except Exception:
                continue
    except Exception:
        _DEFAULT_FONT = None
        
    import pandas as pd
    import numpy as np
    import math, re, json as _json, datetime, collections, itertools, statistics

    df = _restore_df(payload.get("df"))
    dfs_raw = payload.get("dfs")
    dfs = [_restore_df(d) for d in dfs_raw] if dfs_raw else None

    namespace = {
        "pd": pd, "np": np, "math": math, "re": re,
        "json": _json, "datetime": datetime,
        "collections": collections, "itertools": itertools, "statistics": statistics,
        "df": df, "dfs": dfs, "result": None,
        "Image": _PILImage, "ImageDraw": _PILImageDraw,
        "_DEFAULT_FONT": _DEFAULT_FONT,
        "__builtins__": _SAFE_BUILTINS,
    }
    
    try:
        from PIL import Image as _PILImage
        from PIL import ImageDraw as _PILImageDraw
        from PIL import ImageFont as _PILImageFont
        namespace["Image"] = _PILImage
        namespace["ImageDraw"] = _PILImageDraw
        namespace["ImageFont"] = _PILImageFont
    except ImportError:
        pass    
    if dfs:
        for i, d in enumerate(dfs):
            namespace[f"df{i + 1}"] = d
    
    # 最后一个表达式赋值给 result
    try:
        tree = ast.parse(code)
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = tree.body[-1].value
            skip = (isinstance(last, ast.Call)
                    and isinstance(last.func, ast.Name)
                    and last.func.id == "print")
            if not skip:
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                        targets = (node.targets if isinstance(node, ast.Assign)
                                   else [node.target])
                        for t in targets:
                            if isinstance(t, ast.Name) and t.id == "result":
                                skip = True
                            if isinstance(t, (ast.Tuple, ast.List)):
                                for e in t.elts:
                                    if isinstance(e, ast.Name) and e.id == "result":
                                        skip = True
                    if skip:
                        break
            if not skip:
                tree.body[-1] = ast.Assign(
                    targets=[ast.Name(id="result", ctx=ast.Store())], value=last
                )
                ast.fix_missing_locations(tree)
                code = ast.unparse(tree)
    except Exception:
        pass
    
    output = ""
    try:
        f = io.StringIO()
        with contextlib.redirect_stdout(f):
            exec(code, namespace)
        output = f.getvalue().strip()
        result = namespace.get("result")
        import sandbox_codec
        result = sandbox_codec.encode_result(result)
        print(json.dumps({
            "success": True,
            "output": output,
            "result": result,
        }, ensure_ascii=False))        
    except Exception:
        import traceback
        print(json.dumps({
            "success": False,
            "output": f"代码执行错误:\n{traceback.format_exc()}",
            "result": None,
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
