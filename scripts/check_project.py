"""科研项目只读检查。只输出线索，不执行被检查的代码。"""
import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from urllib.parse import unquote
import zipfile


ALIASES = {
    "00_数据": {"数据", "data"},
    "01_运行": {"运行", "run", "runscripts"},
    "02_模型": {"模型", "模型与正演", "models", "model"},
    "03_算法": {"算法", "反演算法", "algorithms", "algorithm"},
    "模型与算法": {"模型与算法"},
    "04_结果": {"结果", "results", "outputs"},
    "05_分析及绘图": {"分析", "分析及绘图", "analysis", "plots", "绘图"},
    "06_测试": {"测试", "test", "tests"},
    "98_归档": {"归档", "archive", "archives"},
}
CORE = {"02_模型", "03_算法", "模型与算法"}
CODE = {".py", ".m"}
SCRIPTS = CODE | {".ipynb", ".mlx"}
TASKS = {"05_分析及绘图", "06_测试"}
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
                            note(path, f"第 {node.lineno} 行引用脚本路径，核对实际加载版本及输出位置")
                            break
    return refs


STATUS_KEYS = ("运行状态", "状态", "status", "run_status")
SOURCE_KEYS = ("来源批次", "源批次", "输入批次", "批次", "source_batches", "source_batch")
INPUT_KEYS = ("输入数据", "输入文件", "输入摘要", "inputs", "input_data")
EXPERIMENT_FIELDS = {
    "命令": ("运行命令", "command"),
    "入口": ("入口脚本", "entry", "entrypoint"),
    "环境": ("运行环境", "environment"),
    "参数": ("生效参数", "配置", "parameters", "params"),
    "采用状态": ("是否采用", "adoption_status"),
}


def record_kind(obj: dict, params: dict) -> str:
    """优先使用明确类型。旧记录只用操作描述和来源证据推断，不依赖目录名。"""
    label = str(obj.get("类型") or obj.get("任务类型") or obj.get("type") or "").strip().lower()
    if label in {"正式实验", "实验", "重跑", "试跑", "experiment"}:
        return "正式实验" if label != "试跑" else "试跑"
    if label in {"历史结果整理", "结果整理", "历史整理", "整理", "整理历史结果", "reorganization"}:
        return "历史结果整理"
    if label in {"结果分析与对比", "已有结果分析与对比", "结果分析", "结果对比", "分析", "对比", "analysis", "comparison"}:
        return "结果分析与对比"
    entry = str(obj.get("入口") or obj.get("entry") or "")
    if any(obj.get(k) or params.get(k) for k in SOURCE_KEYS):
        if "整理" in label and ("历史" in label or "既有" in label or "已有" in label):
            return "历史结果整理"
        if not label and re.search(r"结果(分析|对比|比较)", entry):
            return "结果分析与对比"
    if not label and (params.get("方案") or obj.get("命令") or obj.get("command")):
        return "正式实验"
    return "未分类"


def check_record(record: Path, obj: object, root: Path, note) -> None:
    """核对可识别的字段，保留旧项目采用等效记录格式的可能性。"""
    if not isinstance(obj, dict) or not obj:
        note(record, "未见有效的记录字段")
        return

    def present(value: object) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        return value is not None and value not in ([], {})

    params = next((obj[k] for k in ("参数", *EXPERIMENT_FIELDS["参数"])
                   if isinstance(obj.get(k), dict) and obj[k]), {})
    kind = record_kind(obj, params)
    status = next((obj[k] for k in STATUS_KEYS if present(obj.get(k))), None)
    missing = [] if status is not None else ["运行状态"]

    def require(title: str, keys: tuple, *, nested: bool = True) -> None:
        sources = (obj, params) if nested else (obj,)
        if not any(present(src.get(k)) for src in sources for k in keys):
            missing.append(title)

    if kind in {"正式实验", "试跑"}:
        for key, aliases in EXPERIMENT_FIELDS.items():
            if kind == "试跑" and key == "采用状态":
                continue
            require(key, (key, *aliases), nested=False)
        require("输入数据", INPUT_KEYS)
        if obj.get("含随机性", params.get("含随机性")) is not False:
            require("种子（若适用）", ("种子", "随机种子", "seed", "seeds"))
    elif kind == "历史结果整理":
        require("来源批次", SOURCE_KEYS)
        require("整理方式", ("整理方式", "处理方式", "整理说明", "操作说明", "说明", "operation"))
    elif kind == "结果分析与对比":
        require("来源批次或输入数据", SOURCE_KEYS + INPUT_KEYS)
        require("分析方法或评价口径", ("分析方法", "评价口径", "统计口径", "评价指标", "评价标准",
                                    "分析依据", "计算方法", "指标", "analysis_method", "metrics"))
    else:
        note(record, "类型未识别，核对是正式实验、历史结果整理还是结果分析与对比")
    if kind in {"历史结果整理", "结果分析与对比"} and str(status).strip().lower() in {
        "完成", "已完成", "成功", "已成功", "completed", "success", "done"
    }:
        require("输出文件", ("输出文件", "文件", "输出清单", "结果文件", "outputs", "output_files"))
    if missing:
        note(record, f"{kind}，未识别以下信息，核对等效字段或适用性：" + "、".join(missing))

    counts = ("计划数", "完成数", "失败数", "中断数", "未运行数")
    if all(key in obj for key in counts):
        if any(type(obj[key]) is not int or obj[key] < 0 for key in counts):
            note(record, "计划和各状态数量应为非负整数")
        elif obj["计划数"] != sum(obj[key] for key in counts[1:]):
            note(record, "各状态数量之和与计划数不一致")

    for key in ("输入文件", "输出文件"):
        if key not in obj:
            continue
        paths = obj[key] if isinstance(obj[key], list) else [obj[key]]
        for value in paths:
            if not isinstance(value, str) or not value.strip() or ":" in value or "\x00" in value:
                note(record, f"{key}未检查，请使用本地相对路径")
                continue
            path = Path(value)
            if path.anchor:
                note(record, f"{key}非相对路径，未检查")
                continue
            target = record.parent
            try:
                for part in path.parts:
                    if part == "..":
                        if target == root:
                            note(record, f"{key}超出项目，未检查")
                            break
                        target = target.parent
                    else:
                        target = target / part
                        if is_link(target):
                            note(record, f"{key}含链接，未展开")
                            break
                else:
                    if not target.is_file():
                        note(record, f"{key}未定位到普通文件 {value}")
            except FileNotFoundError:
                note(record, f"当前未找到{key} {value}，核对路径与运行进度")
            except (OSError, ValueError) as exc:
                note(record, f"{key}路径未检查 {type(exc).__name__}")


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
        shared_candidate = group == "05_分析及绘图" and ext in SCRIPTS
        if group in TASKS and len(rel.parts) == 2 and not shared_candidate:
            note(path, "顶层散件，应随对应任务存放")
        if group in TASKS and ext in SCRIPTS and STAMP.search(path.stem):
            note(path, "任务时间应放在文件夹名中")
        if ext == ".py":
            key = path.parent.name if path.stem == "__init__" else path.stem
            sources.setdefault(key, set()).add(path.parent)
        if group == "04_结果" and ext in SCRIPTS:
            note(path, "结果区含程序文件")
        if group == "04_结果" and ext == ".zip":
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
        if group == "06_测试":
            refs.extend(test_references(path, text, note))
            return
        scope = rel.parts[:2] if group == "05_分析及绘图" and len(rel.parts) > 2 else ()
        if data.strip():
            other = seen.setdefault((scope, hashlib.sha256(data).digest()), rel)
            if other != rel:
                note(path, f"与 {other} 内容相同，需核对用途")
        if group not in {"01_运行", "05_分析及绘图", *CORE} and len(rel.parts) > 1:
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
            if re.search(r"0[56]_测试|98_归档|99_临时|(?:^|[/'\"\\])(?:tests|archive)[/'\"\\]", line):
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
        if len(parts) == 2 and group == "04_结果" and STAMP.search(folder.name):
            if "运行记录.json" not in names:
                note(folder, "未见运行记录.json，核对批次来源和运行状态")
            else:
                record = folder / "运行记录.json"
                try:
                    if is_link(record) or record.stat().st_size > LIMIT:
                        note(record, "未检查链接或超大记录")
                    else:
                        obj = json.loads(record.read_text(encoding="utf-8-sig"))
                        check_record(record, obj, root, note)
                except (ValueError, OSError, RecursionError) as exc:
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
            elif group in {"01_运行", *CORE} and len(parts) > 1:
                note(path, "核对多层代码目录是否必要")
            keep.append(name)
        dirs[:] = keep
        for name in sorted(names):
            path = folder / name
            try:
                if is_link(path):
                    if group == "06_测试" and path.suffix.lower() in SCRIPTS:
                        note(path, "脚本为链接，核对只读复用及输出隔离")
                elif path.is_file():
                    inspect_file(path, group)
            except (OSError, UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
                note(path, f"未能检查 {type(exc).__name__}")
    for path, line, module in refs:
        locations = sources.get(module)
        if locations and path.parent not in locations:
            note(path, f"第 {line} 行导入 {module}，仅在任务外找到同名模块，核对是否只读复用及输出隔离")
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


@dataclass
class Architecture:
    files: set = field(default_factory=set)
    edges: dict = field(default_factory=dict)
    paths: set = field(default_factory=set)
    alerts: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    cycles: list = field(default_factory=list)


def active_python(path):
    if path.is_absolute() or ".." in path.parts or path.suffix.lower() != ".py":
        return False
    if set(path.parts) & (SKIP | {"__pycache__", ".pytest_cache", "99_临时"}):
        return False
    return role(path.parts[0]) not in {"06_测试", "98_归档", "04_结果", "00_数据"}


def python_sources(source, skipped):
    """两种来源均只读，压缩包不解压到磁盘。"""
    if source.is_file():
        with zipfile.ZipFile(source) as archive:
            members = [(PurePosixPath(i.filename.replace("\\", "/")), i)
                       for i in archive.infolist() if i.filename.lower().endswith(".py")]
            # 允许 ZIP 额外包一层项目目录，保留有明确用途的源码目录。
            tops = {p.parts[0] for p, _ in members}
            wrapper = next(iter(tops)) if len(tops) == 1 else ""
            strip = (wrapper and not role(wrapper) and wrapper not in SKIP | {"src", "99_临时"}
                     and any(len(p.parts) > 2 and role(p.parts[1]) for p, _ in members)
                     and not any(p.parts[1:] == ("__init__.py",) for p, _ in members))
            total = 0
            for path, info in members:
                if path.is_absolute() or ".." in path.parts or stat.S_ISLNK(info.external_attr >> 16):
                    skipped.append(str(path))
                    continue
                if strip:
                    path = PurePosixPath(*path.parts[1:])
                if not active_python(path):
                    continue
                if info.file_size > LIMIT:
                    skipped.append(str(path))
                    continue
                total += info.file_size
                if total > 128 * 1024 * 1024:
                    raise ValueError("ZIP 中的活动 Python 源码合计超过 128 MiB")
                yield path, archive.read(info)
        return
    for base, dirs, files in os.walk(source, onerror=lambda e: skipped.append(str(e))):
        folder = Path(base)
        for name in sorted(dirs):
            sub = folder / name
            rel = PurePosixPath(sub.relative_to(source))
            if not active_python(rel / "probe.py"):
                dirs.remove(name)
            elif is_link(sub):
                skipped.append(f"{rel} 目录链接")
                dirs.remove(name)
        dirs.sort()
        for name in sorted(files):
            path = folder / name
            rel = PurePosixPath(path.relative_to(source))
            if not active_python(rel):
                continue
            try:
                if is_link(path) or path.stat().st_size > LIMIT:
                    skipped.append(str(rel))
                else:
                    yield rel, path.read_bytes()
            except OSError as exc:
                skipped.append(f"{rel} {exc}")


def imports(node, package):
    """每个导入先尝试子模块，再尝试提供该符号的模块。"""
    if isinstance(node, ast.Import):
        for item in node.names:
            yield (item.name,)
    elif isinstance(node, ast.ImportFrom):
        prefix = []
        if node.level:
            if node.level > len(package):
                return
            prefix = list(package[:len(package) + 1 - node.level])
        if node.module:
            prefix.extend(node.module.split("."))
        for item in node.names:
            yield (".".join(prefix + [item.name]), ".".join(prefix))


def find_cycles(edges):
    """迭代深搜给出闭环示例，避免枚举指数级数量的所有环。"""
    graph = defaultdict(set)
    for src, dst in edges:
        graph[src].add(dst)
    seen = set()
    for start in sorted(graph):
        if start in seen:
            continue
        active = {}
        stack = [(start, iter(sorted(graph[start])))]
        while stack:
            node, children = stack[-1]
            active[node] = len(stack) - 1
            seen.add(node)
            child = next(children, None)
            if child is None:
                del active[node]
                stack.pop()
            elif child in active:
                yield [k for k, _ in stack[active[child]:]] + [child]
            elif child not in seen:
                stack.append((child, iter(sorted(graph[child]))))


def architecture(source: Path) -> Architecture:
    report = Architecture()
    index = defaultdict(set)
    requests = []
    functions = {}
    virtual = set()
    for path, raw in python_sources(source, report.skipped):
        if path in report.files:
            raise ValueError(f"源码路径重复：{path}")
        try:
            tree = ast.parse(raw.decode("utf-8-sig"), filename=str(path))
        except (SyntaxError, ValueError, RecursionError) as exc:
            report.skipped.append(f"{path} {type(exc).__name__}")
            continue
        report.files.add(path)
        package = path.parent.parts
        parts = package if path.stem == "__init__" else (*package, path.stem)
        if parts:
            index[".".join(parts)].add(path)
            index[parts[-1]].add(path)
            if parts[0] == "src" and len(parts) > 1:
                index[".".join(parts[1:])].add(path)
        sys_names = {"sys"} | {a.asname for n in ast.walk(tree) if isinstance(n, ast.Import)
                               for a in n.names if a.name == "sys" and a.asname}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for names in imports(node, package):
                    requests.append((path, node.lineno, names))
            elif isinstance(node, ast.Assign) and not package:
                if any(isinstance(t, ast.Name) and t.id == "__path__" for t in node.targets):
                    virtual.add(path.stem)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                obj = node.func.value
                if (node.func.attr in {"insert", "append", "extend"} and isinstance(obj, ast.Attribute)
                        and obj.attr == "path" and isinstance(obj.value, ast.Name) and obj.value.id in sys_names):
                    report.paths.add(path)
                    report.alerts.append(f"{path}:{node.lineno} 修改 sys.path，核对统一入口")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if not any(c in node.value for c in "\r\n") and re.search(
                    r"(?:^|[/\\])(0[56]_测试|98_归档|99_临时|tests?|archive)(?:$|[/\\])", node.value, re.I
                ):
                    report.alerts.append(f"{path}:{node.lineno} 含测试、归档或临时路径，核对实际用途")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(node.body) >= 3:
                try:
                    body = ast.dump(ast.Module(body=node.body, type_ignores=[]))
                except RecursionError:
                    report.skipped.append(f"{path}:{node.lineno} 函数体过深，未核对重复")
                    continue
                site = f"{path}:{node.lineno} {node.name}"
                other = functions.setdefault(hashlib.sha256(body.encode()).digest(), site)
                if other != site:
                    report.alerts.append(f"{site} 与 {other} 函数体相同，核对独立验证需求")

    for src, line, names in requests:
        for name in names:
            head, _, rest = name.partition(".")
            if not name:
                continue
            if role(head) in {"06_测试", "98_归档"}:
                report.alerts.append(f"{src}:{line} 导入测试或归档模块 {name}")
                break
            # 自定义 __path__ 只按唯一模块名推断，不执行入口文件。
            key = rest if head in virtual and rest else name
            targets = index.get(key)
            if not targets:
                continue
            if len(targets) > 1:
                report.skipped.append(f"{src}:{line} {name} 同名歧义，未计入依赖")
                break
            dst = next(iter(targets))
            if src == dst:
                break
            report.edges.setdefault((src, dst), line)
            origin, target = src.parts[0], dst.parts[0]
            if ((role(origin) in CORE and role(target) == "01_运行")
                    or (role(origin) in {"01_运行", *CORE} and role(target) == "05_分析及绘图")
                    or (role(origin) == "02_模型" and role(target) == "03_算法")
                    or (any("正演" in part or part == "模型" for part in src.parent.parts)
                        and any("反演" in part for part in dst.parent.parts))):
                report.alerts.append(f"{src}:{line} → {dst} 疑似反向依赖，核对职责")
            break
    report.cycles = list(find_cycles(report.edges))
    return report


def show_architecture(report, title, details=False):
    print(f"{title}：Python 文件 {len(report.files)}，内部导入关系 {len(report.edges)}，"
          f"闭环示例 {len(report.cycles)}，修改 sys.path 的文件 {len(report.paths)}")
    if not report.files:
        print("未找到可解析的活动 Python 源码")
    for msg in report.skipped:
        print("未计入", msg)
    if details:
        for cycle in report.cycles:
            chain = [f"{a}:{report.edges[a,b]}" for a, b in zip(cycle, cycle[1:])]
            print("循环导入", " → ".join(chain + [str(cycle[-1])]))
        for msg in dict.fromkeys(report.alerts):
            print(msg)


def show_edges(report, pairs, label):
    for a, b in sorted(pairs):
        print(f"{label} {a}:{report.edges[a,b]} → {b}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="科研项目根目录")
    parser.add_argument("--archive", action="store_true", help="另列归档区顶层清单，只读")
    parser.add_argument("--architecture", action="store_true", help="只读分析 Python 模块依赖和代码组织")
    parser.add_argument("--edges", action="store_true", help="列出全部内部导入关系，含架构检查")
    parser.add_argument("--compare", type=Path, help="对比旧项目目录或源码 ZIP，含架构检查")
    args = parser.parse_args()
    root = args.project.resolve()
    if not root.is_dir():
        parser.error("项目目录不存在")
    if args.architecture or args.edges or args.compare:
        try:
            current = architecture(root)
            show_architecture(current, "当前", True)
            if args.edges:
                show_edges(current, current.edges, "依赖")
            if args.compare:
                before = architecture(args.compare.resolve(strict=True))
                show_architecture(before, "基线")
                if not before.files or not current.files:
                    parser.error("任一侧无可比较源码，跳过差异")
                added = current.edges.keys() - before.edges.keys()
                removed = before.edges.keys() - current.edges.keys()
                print(f"按相对路径比较：新增 {len(added)}，移除 {len(removed)}，改名和移动也会计入")
                show_edges(current, added, "+")
                show_edges(before, removed, "-")
            print("静态导入含条件和延迟导入，不能证明运行时行为。依赖数量不代表质量。")
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
            parser.error(f"架构检查未完成：{exc}")
    else:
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
