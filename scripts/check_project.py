"""科研项目只读检查。只输出线索，不执行被检查的代码。"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import unquote
import zipfile


ALIASES = {
    "00_数据": {"数据", "data"},
    "01_运行": {"运行", "run", "runscripts"},
    "02_模型": {"模型", "models", "model"},
    "03_结果": {"结果", "results", "outputs"},
    "04_分析及绘图": {"分析", "分析及绘图", "analysis", "plots", "绘图"},
    "05_测试": {"测试", "test", "tests"},
    "98_归档": {"归档", "archive", "archives"},
}
CODE = {".py", ".m"}
SCRIPTS = CODE | {".ipynb", ".mlx"}
TASKS = {"04_分析及绘图", "05_测试"}
STAMP = re.compile(r"_\d{4}_\d{4}(?:_\d+)?$")
SKIP = {".git", ".venv", "venv", "node_modules", ".idea", ".vscode"}
LIMIT = 2 * 1024 * 1024


def role(name: str) -> str:
    base = re.sub(r"^\d+[_-]", "", name.casefold())
    return next((key for key, names in ALIASES.items() if base in names), "")


def is_link(path: Path) -> bool:
    """跳过符号链接及 Windows 目录联接，不沿链接进入其他项目。"""
    attrs = getattr(path.lstat(), "st_file_attributes", 0)
    return path.is_symlink() or bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def test_references(path: Path, text: str, note) -> list[tuple[Path, int, str]]:
    """仅检查明确的外部脚本路径和静态导入，不执行任何项目代码。"""
    refs = []
    if path.suffix.lower() == ".m":
        for n, line in enumerate(text.splitlines(), 1):
            if not line.lstrip().startswith("%") and re.search(
                r"""\brun\s*\(?\s*['"][^'"]*[/\\][^'"]+\.m['"]""", line, re.I
            ):
                note(path, f"第 {n} 行跨路径运行 MATLAB 脚本，核对测试隔离")
        return refs
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        note(path, "无法解析 Python 代码，需单独检查导入")
        return refs
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs.extend((path, node.lineno, part.name.split(".")[0]) for part in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 1:
                note(path, f"第 {node.lineno} 行从上级目录导入，核对测试隔离")
            elif node.module:
                refs.append((path, node.lineno, node.module.split(".")[0]))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in {"run_path", "run", "system", "Popen", "call", "spec_from_file_location"}:
                for arg in ast.walk(node):
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if re.search(r"[/\\][^/\\]*\.(py|m)\b", arg.value, re.I):
                            note(path, f"第 {node.lineno} 行引用脚本路径，核对是否使用本地副本")
                            break
    return refs


def check(root: Path) -> list[str]:
    root = root.resolve()
    seen, modules, folders = {}, {}, {}
    sources, refs = {}, []
    findings = []

    def note(path, reason):
        findings.append(f"{path.relative_to(root)}  {reason}")

    def error(exc):
        findings.append(f"未能检查 {exc.filename}  {exc.strerror}")

    def inspect_file(path, group):
        ext = path.suffix.lower()
        rel = path.relative_to(root)
        if group in TASKS and len(rel.parts) == 2:
            note(path, "顶层散件，应随对应任务存放")
        if group in TASKS and ext in SCRIPTS and STAMP.search(path.stem):
            note(path, "任务时间应放在文件夹名中")
        if ext == ".py":
            key = path.parent.name if path.stem == "__init__" else path.stem
            sources.setdefault(key, set()).add(path.parent)
        if group == "03_结果" and ext in SCRIPTS:
            note(path, "结果区含程序文件")
        if group == "03_结果" and ext == ".zip":
            with zipfile.ZipFile(path) as archive:
                match = next((p for p in archive.namelist() if Path(p).suffix.lower() in CODE), None)
                if match:
                    note(path, f"结果压缩包内含源码 {match}")
        if ext not in CODE | {".md"}:
            return
        if path.stat().st_size > LIMIT:
            note(path, "超过 2 MiB，跳过文本检查")
            return
        data = path.read_bytes()
        text = data.decode("utf-8-sig")
        if ext == ".md":
            for dest in re.findall(r"\]\(([^)\n]+)\)", text):
                target = unquote(dest.split("#")[0].strip("<> "))
                if not target or re.match(r"^(?:\w+:|[/\\])", target):
                    continue
                resolved = (path.parent / target).resolve()
                if root in resolved.parents and not resolved.exists():
                    note(path, f"本地链接目标不存在 {target}")
            return
        if group == "05_测试":
            refs.extend(test_references(path, text, note))
            return
        scope = rel.parts[:2] if group == "04_分析及绘图" else ()
        if data.strip():
            other = seen.setdefault((scope, hashlib.sha256(data).digest()), rel)
            if other != rel:
                note(path, f"与 {other} 内容相同，需核对用途")
        if group not in {"01_运行", "02_模型", "04_分析及绘图"} and len(rel.parts) > 1:
            return
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            note(path, "正式区疑似测试程序")
        if path.stem not in {"__init__", "__main__"}:
            other = modules.setdefault((scope, path.name.casefold()), rel)
            if other != rel:
                note(path, f"与 {other} 同名，核对导入")
        for n, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith(("#", "%")):
                continue
            if re.search(r"05_测试|98_归档|99_临时|(?:^|[/'\"\\])(?:tests|archive)[/'\"\\]", line):
                note(path, f"第 {n} 行出现测试、临时或归档路径，核对实际依赖")

    for base, dirs, names in os.walk(root, onerror=error):
        folder = Path(base)
        parts = folder.relative_to(root).parts
        group = role(parts[0]) if parts else ""
        if parts and not dirs and not names:
            note(folder, "空目录")
        if len(parts) == 2 and group in TASKS and names:
            stems = {Path(n).stem for n in names if Path(n).suffix.lower() in SCRIPTS}
            if STAMP.sub("", folder.name) not in stems:
                note(folder, "未找到与任务名对应的主脚本，核对入口")
        if len(parts) == 2 and group == "03_结果" and STAMP.search(folder.name):
            if "运行记录.json" not in names:
                note(folder, "未见运行记录.json，核对批次来源和运行状态")
            else:
                record = folder / "运行记录.json"
                try:
                    if is_link(record) or record.stat().st_size > LIMIT:
                        note(record, "未检查链接或超大记录")
                    else:
                        obj = json.loads(record.read_text(encoding="utf-8-sig"))
                        if not isinstance(obj, dict) or not obj:
                            note(record, "未见有效的记录字段")
                except (ValueError, OSError) as exc:
                    note(record, f"无法读取运行记录 {type(exc).__name__}")
        keep = []
        for name in sorted(dirs):
            path = folder / name
            if name in SKIP:
                continue
            try:
                if is_link(path):
                    note(path, "目录链接未展开，核对数据来源和依赖")
                    continue
            except OSError as exc:
                error(exc)
                continue
            if name in {"__pycache__", ".pytest_cache", "99_临时"}:
                note(path, "缓存或临时目录，核对是否仍需保留")
                continue
            if not parts and role(name):
                key = role(name)
                other = folders.setdefault(key, name)
                if other != name:
                    note(path, f"与 {other} 可能职责重复")
                if key == "98_归档":
                    continue
            if group in TASKS and len(parts) > 1:
                note(path, "任务内存在子目录，核对脚本与输出是否同层")
            elif group in {"01_运行", "02_模型"} and len(parts) > 1:
                note(path, "核对多层代码目录是否必要")
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = folder / name
            try:
                if is_link(path):
                    if group == "05_测试" and path.suffix.lower() in SCRIPTS:
                        note(path, "脚本为链接，核对是否应复制到本任务")
                elif path.is_file():
                    inspect_file(path, group)
            except (OSError, UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
                note(path, f"未能检查 {type(exc).__name__}")
    for path, line, module in refs:
        locations = sources.get(module)
        if locations and path.parent not in locations:
            note(path, f"第 {line} 行导入 {module}，项目内仅在任务外找到同名模块，需核实来源")
    return findings


def archive_inventory(root: Path) -> list[str]:
    """只列出归档入口和相对路径，不根据文件年龄或命名判断价值。"""
    rows = []
    for folder in sorted(root.iterdir()):
        if role(folder.name) != "98_归档" or is_link(folder) or not folder.is_dir():
            continue
        for item in sorted(folder.iterdir()):
            kind = "链接（未展开）" if is_link(item) else "目录" if item.is_dir() else "文件"
            rows.append(f"{item.relative_to(root)}  {kind}")
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="科研项目根目录")
    parser.add_argument("--archive", action="store_true", help="另列归档区顶层清单，只读")
    args = parser.parse_args()
    root = args.project.resolve()
    if not root.is_dir():
        parser.error("项目目录不存在")
    issues = check(root)
    for item in issues:
        print(item)
    print(f"发现 {len(issues)} 条待核对线索。静态检查不能验证运行时依赖和科学结论。")
    if args.archive:
        print("归档区顶层清单，仅供核对。删除前须另行取得用户同意。")
        try:
            for row in archive_inventory(root):
                print(row)
        except OSError as exc:
            parser.error(f"归档清单读取不完整 {exc.filename} {exc.strerror}")
